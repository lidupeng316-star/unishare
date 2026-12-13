"""手机本地数据包：市值 ≥200亿公司的估值序列 + K 线日线。

服务器把这批数据打包成一个 gzip JSON 供 App 下载到本地（IndexedDB），
之后 K 线与估值图优先读本地、只拉增量。K 线（OHLCV）服务器原本不存，
由 backfill 分片从行情源回填进 bars 表（按市值从大到小），跑批不参与。
增量口径：客户端给出其数据最新日期（回退 2 天重叠防漏），服务端返回
该日期之后的行，客户端按日期合并覆盖，陈旧改写靠重叠窗兜底。
"""
from __future__ import annotations

import gzip
import hashlib
import json
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

from . import db, providers
from .config import DATA_DIR

CAP_MIN = 1e10  # 100 亿元（engine._covered_set 的 SQL 阈值与此保持一致）
EPOCH = 3  # 全量包代次：回填补齐等「增量同步拿不到的历史」变化时 +1，客户端代次不一致自动重下全量包
# 2000 天长历史回填：
# 回填目标集先按 BACKFILL_MIN 推进，全部补完后把 CAP_MIN 降到 1e10 并
# EPOCH+1 一次性切换，避免中途触发手机整包重下。engine 的日线捕获集
# 已先行扩到 1e10，保证回填后尾巴每天有新根接上。
BACKFILL_MIN = 1e10  # 100 亿元
TARGET_BARS = 1900  # 视为「已补满 2000 天」的根数门槛（留停牌/新股余量）
PACK_PATH = DATA_DIR / "datapack.json.gz"
META_PATH = DATA_DIR / "datapack_meta.json"

_state = {"backfilling": False, "building": False, "last_backfill": None}
_thread_lock = threading.Lock()


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def covered() -> list[dict]:
    """市值达标公司，按市值降序。"""
    with db.conn() as c:
        rows = c.execute(
            "SELECT market,symbol,name,sector,currency,mktcap_cny "
            "FROM securities WHERE mktcap_cny>=? ORDER BY mktcap_cny DESC",
            (CAP_MIN,)).fetchall()
    return [dict(r) for r in rows]


def _r3(x):
    return None if x is None else round(float(x), 3)


def _series_payload(market: str, symbol: str, since: str | None = None):
    rows = db.load_series(market, symbol, limit=4000, since=since)
    if not rows:
        return None
    return {"d": [r["date"] for r in rows],
            "c": [_r3(r["close"]) for r in rows],
            "pe": [_r3(r["pe"]) for r in rows],
            "pb": [_r3(r["pb"]) for r in rows],
            "ps": [_r3(r["ps"]) for r in rows]}


def _bars_payload(market: str, symbol: str, since: str | None = None):
    q = ("SELECT date,open,high,low,close,volume FROM bars "
         "WHERE market=? AND symbol=?")
    args: list = [market, symbol]
    if since:
        q += " AND date>=?"
        args.append(since)
    q += " ORDER BY date"
    with db.conn() as c:
        rows = c.execute(q, args).fetchall()
    if not rows:
        return None
    return {"d": [r["date"] for r in rows],
            "o": [_r3(r["open"]) for r in rows],
            "h": [_r3(r["high"]) for r in rows],
            "l": [_r3(r["low"]) for r in rows],
            "c": [_r3(r["close"]) for r in rows],
            "v": [_r3(r["volume"]) for r in rows]}


def _sec_row(s: dict) -> list:
    return [s["market"], s["symbol"], s["name"], s["sector"],
            s["currency"], round(float(s["mktcap_cny"] or 0))]


class _CountingWriter:
    """包一层计数 + 哈希，避免整包进内存（512MB 小机器上整包 dict 必爆）。"""

    def __init__(self, raw):
        self.raw = raw
        self.n = 0
        self.h = hashlib.sha256()

    def write(self, data: bytes):
        self.n += len(data)
        self.h.update(data)
        return self.raw.write(data)


def build_full() -> dict:
    """流式生成全量包（gzip JSON）+ meta：逐只写出，峰值内存只留一只
    股票的载荷。2026-11-25 首版整包 dict 在线上把机器拖死，已改流式。"""
    if _state["building"]:
        return meta()
    _state["building"] = True
    try:
        built_at = _now()
        secs = covered()
        tmp = PACK_PATH.with_suffix(".tmp")
        n_series = n_bars = 0
        with open(tmp, "wb") as fh:
            counter = _CountingWriter(fh)
            gz = gzip.GzipFile(fileobj=counter, mode="wb", compresslevel=3)
            raw_n = [0]

            def w(s: str):
                b = s.encode("utf-8")
                raw_n[0] += len(b)
                gz.write(b)

            w('{"v":1,"built_at":' + json.dumps(built_at)
              + ',"cap_min":' + json.dumps(CAP_MIN)
              + ',"epoch":' + json.dumps(EPOCH) + ',"securities":')
            w(json.dumps([_sec_row(s) for s in secs], ensure_ascii=False,
                         separators=(",", ":")))
            for field, maker in (("series", _series_payload),
                                 ("bars", _bars_payload)):
                w(f',"{field}":{{')
                first = True
                for s in secs:
                    payload = maker(s["market"], s["symbol"])
                    if not payload:
                        continue
                    if not first:
                        w(",")
                    first = False
                    k = f'{s["market"]}|{s["symbol"]}'
                    w(json.dumps(k) + ":"
                      + json.dumps(payload, separators=(",", ":")))
                    if field == "series":
                        n_series += 1
                    else:
                        n_bars += 1
                w("}")
            w("}")
            gz.close()
        tmp.replace(PACK_PATH)
        m = {"built_at": built_at, "cap_min": CAP_MIN, "epoch": EPOCH,
             "securities": len(secs), "series_symbols": n_series,
             "bars_symbols": n_bars, "raw_bytes": raw_n[0],
             "gz_bytes": counter.n, "sha256": counter.h.hexdigest()}
        META_PATH.write_text(json.dumps(m, ensure_ascii=False),
                             encoding="utf-8")
        return m
    finally:
        _state["building"] = False


def meta() -> dict:
    m = {}
    if META_PATH.exists():
        try:
            m = json.loads(META_PATH.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            m = {}
    cov = db.kv_get("datapack_coverage") or {}
    m["epoch"] = EPOCH
    m["state"] = {"backfilling": _state["backfilling"],
                  "building": _state["building"],
                  "last_backfill": _state["last_backfill"],
                  "coverage": cov}
    return m


def _bulk_add(table: str, cols: list[str], since: str) -> dict:
    """一条 SQL 取全部达标公司 since 之后的行，按公司分组。"""
    out: dict = {}
    q = (f"SELECT s.market, s.symbol, s.date, {', '.join('s.' + c for c in cols)} "
         f"FROM {table} s JOIN securities sec "
         "ON sec.market=s.market AND sec.symbol=s.symbol "
         "WHERE sec.mktcap_cny>=? AND s.date>=? "
         "ORDER BY s.market, s.symbol, s.date")
    with db.conn() as c:
        rows = c.execute(q, (CAP_MIN, since)).fetchall()
    for r in rows:
        k = f'{r["market"]}|{r["symbol"]}'
        ent = out.get(k)
        if ent is None:
            ent = out[k] = {"d": [], **{c: [] for c in cols}}
        ent["d"].append(r["date"])
        for col in cols:
            ent[col].append(_r3(r[col]))
    return out


def build_inc(since: str) -> dict:
    """since（含）之后的行级增量；客户端按日期合并。since 取客户端
    最新数据日期回退 2 天后的日期，由客户端负责回退，这里原样用。"""
    secs = covered()
    keys = {f'{s["market"]}|{s["symbol"]}' for s in secs}
    series_add = _bulk_add("series", ["close", "pe", "pb", "ps"], since)
    # series 的列名与包内键名对齐（close -> c）
    for ent in series_add.values():
        ent["c"] = ent.pop("close")
    bars_add = _bulk_add("bars", ["open", "high", "low", "close", "volume"],
                         since)
    for ent in bars_add.values():
        ent["o"] = ent.pop("open")
        ent["h"] = ent.pop("high")
        ent["l"] = ent.pop("low")
        ent["c"] = ent.pop("close")
        ent["v"] = ent.pop("volume")
    prev = db.kv_get("datapack_keys") or []
    removed = [k for k in prev if k not in keys]
    db.kv_set("datapack_keys", sorted(keys))
    return {"v": 1, "built_at": _now(), "since": since,
            "securities": [_sec_row(s) for s in secs],
            "series_add": series_add, "bars_add": bars_add,
            "removed": removed}


def gzip_bytes(obj: dict) -> bytes:
    raw = json.dumps(obj, ensure_ascii=False,
                     separators=(",", ":")).encode("utf-8")
    return gzip.compress(raw, compresslevel=6)


# ---------------------------------------------------------------- 回填
def _bars_count(market: str, symbol: str) -> int:
    with db.conn() as c:
        row = c.execute("SELECT COUNT(*) FROM bars WHERE market=? AND symbol=?",
                        (market, symbol)).fetchone()
    return int(row[0]) if row else 0


def backfill_covered() -> list[dict]:
    """长历史回填目标集：市值 ≥100亿，按市值降序。"""
    with db.conn() as c:
        rows = c.execute(
            "SELECT market,symbol,name,sector,currency,mktcap_cny "
            "FROM securities WHERE mktcap_cny>=? ORDER BY mktcap_cny DESC",
            (BACKFILL_MIN,)).fetchall()
    return [dict(r) for r in rows]


def _all_bars_counts() -> dict:
    with db.conn() as c:
        rows = c.execute("SELECT market, symbol, COUNT(*) FROM bars "
                         "GROUP BY market, symbol").fetchall()
    return {f"{r[0]}|{r[1]}": int(r[2]) for r in rows}


def backfill_chunk(limit: int = 250) -> dict:
    """长历史回填一片：给 bars 不足 TARGET_BARS 的回填目标公司拉 2000 天
    日线（providers.kline_bars_long），按市值降序。同步执行版（调用方
    决定是否放线程）。上市太晚拿不满的，抓到末日已达该市场最新日即
    标记完成（kv datapack_long_done）；反复失败的计数到 6 次也标记，
    避免每片都在同一批坏股上空转。"""
    done = fail = saved = skip = 0
    counts = _all_bars_counts()
    done_map = db.kv_get("datapack_long_done") or {}
    tries = db.kv_get("datapack_long_tries") or {}
    todo = []
    for s in backfill_covered():
        k = f'{s["market"]}|{s["symbol"]}'
        if counts.get(k, 0) >= TARGET_BARS or k in done_map:
            skip += 1
            continue
        todo.append(s)
        if len(todo) >= limit:
            break
    last_by_market: dict = {}
    for s in todo:
        m, sym = s["market"], s["symbol"]
        k = f"{m}|{sym}"
        try:
            df = providers.kline_bars_long(m, sym, 2000)
            if df is None or df.empty:
                raise ValueError("empty")
            rows = [(str(r.date)[:10], float(r.open), float(r.high),
                     float(r.low), float(r.close),
                     float(r.volume) if r.volume == r.volume else 0.0, None)
                    for r in df.itertuples(index=False)]
            db.save_bars(m, sym, rows)
            saved += 1
            cnt = _bars_count(m, sym)
            counts[k] = cnt
            if cnt >= TARGET_BARS:
                done_map[k] = _now()[:10]
                done += 1
            else:
                if m not in last_by_market:
                    last_by_market[m] = db.series_last_date(m)
                lastd = str(df["date"].iloc[-1])[:10]
                if last_by_market[m] and lastd >= last_by_market[m]:
                    done_map[k] = _now()[:10]
                    done += 1
                else:
                    tries[k] = int(tries.get(k, 0)) + 1
                    if tries[k] >= 6:
                        done_map[k] = _now()[:10]
                        done += 1
        except Exception:  # noqa: BLE001
            fail += 1
            tries[k] = int(tries.get(k, 0)) + 1
            if tries[k] >= 6 and k not in done_map:
                done_map[k] = _now()[:10]
                done += 1
        time.sleep(0.15)
    db.kv_set("datapack_long_done", done_map)
    db.kv_set("datapack_long_tries", tries)
    cov = backfill_covered()
    total_cov = sum(1 for s in cov
                    if counts.get(f'{s["market"]}|{s["symbol"]}', 0) >= 100)
    long_cov = sum(1 for s in cov
                   if counts.get(f'{s["market"]}|{s["symbol"]}', 0) >= TARGET_BARS
                   or f'{s["market"]}|{s["symbol"]}' in done_map)
    db.kv_set("datapack_coverage",
              {"bars_covered": total_cov, "bars_long": long_cov,
               "target": len(cov), "at": _now()})
    _state["last_backfill"] = {"done": done, "fail": fail, "saved": saved,
                               "skip": skip, "long_covered": long_cov,
                               "target": len(cov), "at": _now()}
    return _state["last_backfill"]


def start_backfill(limit: int = 250, rebuild: bool = True) -> bool:
    """后台线程跑一片回填，完成后重建全量包。已在跑则返回 False。"""
    with _thread_lock:
        if _state["backfilling"]:
            return False
        _state["backfilling"] = True

    def _run():
        try:
            backfill_chunk(limit)
            if rebuild:
                build_full()
        finally:
            _state["backfilling"] = False

    threading.Thread(target=_run, daemon=True).start()
    return True


def overlap_since(max_date: str | None) -> str:
    """客户端最新日期回退 2 天，作为增量起点（防漏改写）。"""
    if not max_date:
        return "0000-01-01"
    try:
        d = datetime.strptime(max_date[:10], "%Y-%m-%d") - timedelta(days=2)
        return d.strftime("%Y-%m-%d")
    except Exception:  # noqa: BLE001
        return "0000-01-01"
