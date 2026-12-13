"""SQLite 存储层。"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Iterable

from .config import DB_PATH

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (
    k TEXT PRIMARY KEY,
    v TEXT
);

CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    market TEXT,
    status TEXT,
    started TEXT,
    finished TEXT,
    n INTEGER DEFAULT 0,
    msg TEXT
);

CREATE TABLE IF NOT EXISTS results (
    market TEXT,
    symbol TEXT,
    run_id TEXT,
    name TEXT,
    currency TEXT,
    sector TEXT,
    trade_date TEXT,
    close REAL,
    ema144 REAL,
    mktcap_cny REAL,
    pe REAL, pe_pctl REAL,
    pb REAL, pb_pctl REAL,
    ps REAL, ps_pctl REAL,
    n_points INTEGER,
    confidence TEXT,
    source TEXT,
    updated_at TEXT,
    PRIMARY KEY (market, symbol)
);

CREATE TABLE IF NOT EXISTS securities (
    market TEXT,
    symbol TEXT,
    name TEXT,
    currency TEXT,
    sector TEXT,
    mktcap_cny REAL,
    fetched_at TEXT,
    updated_at TEXT,
    PRIMARY KEY (market, symbol)
);

CREATE TABLE IF NOT EXISTS series (
    market TEXT,
    symbol TEXT,
    date TEXT,
    close REAL,
    pe REAL,
    pb REAL,
    ps REAL,
    PRIMARY KEY (market, symbol, date)
);

CREATE TABLE IF NOT EXISTS bars (
    market TEXT,
    symbol TEXT,
    date TEXT,
    open REAL,
    high REAL,
    low REAL,
    close REAL,
    volume REAL,
    amount REAL,
    PRIMARY KEY (market, symbol, date)
);

CREATE TABLE IF NOT EXISTS rejects (
    market TEXT,
    symbol TEXT,
    name TEXT,
    rejected_on TEXT,
    created_at TEXT,
    PRIMARY KEY (market, symbol)
);

CREATE TABLE IF NOT EXISTS fund (
    market TEXT,
    symbol TEXT,
    kind TEXT,
    payload TEXT,
    updated_at TEXT,
    PRIMARY KEY (market, symbol, kind)
);

-- 基本面评分已删除（2026-12-01）：启动时清掉旧表
DROP TABLE IF EXISTS scores;

-- 低估值筛选（5 年四分位）当前截面数据，由 scripts/build_lv.py 生成灌入
CREATE TABLE IF NOT EXISTS lv_rows (
    symbol TEXT PRIMARY KEY,
    name TEXT, asof TEXT, close REAL,
    pep REAL, pbp REAL, psp REAL, pp REAL,
    pe REAL, pb REAL, ps REAL,
    mc REAL, fcf REAL, r60 REAL
);

"""

# results 表新增列（老库自动补）
RESULT_EXTRA = {
    "fcf_cny": "REAL",
    "kdj_j": "REAL",
    "ema7": "REAL", "ema30": "REAL", "ma30": "REAL", "bias": "REAL", "chg": "REAL",
    "open": "REAL",
    "amp30": "REAL", "amount_cny": "REAL",
    "pe_pctl5": "REAL", "pb_pctl5": "REAL", "ps_pctl5": "REAL",
}


RESULT_COLS = [
    "market", "symbol", "run_id", "name", "currency", "sector", "trade_date",
    "close", "open", "ema144", "ema7", "ema30", "ma30", "bias", "chg", "amp30", "amount_cny",
    "mktcap_cny", "pe", "pe_pctl", "pb", "pb_pctl",
    "ps", "ps_pctl", "n_points", "confidence", "source", "updated_at",
    "fcf_cny", "kdj_j", "pe_pctl5", "pb_pctl5", "ps_pctl5",
]


@contextmanager
def conn():
    c = sqlite3.connect(DB_PATH, timeout=90)
    c.row_factory = sqlite3.Row
    try:
        yield c
        c.commit()
    finally:
        c.close()


def init_db() -> None:
    with conn() as c:
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
        c.executescript(SCHEMA)
        cols = {r[1] for r in c.execute("PRAGMA table_info(results)")}
        for name, typ in RESULT_EXTRA.items():
            if name not in cols:
                c.execute(f"ALTER TABLE results ADD COLUMN {name} {typ}")


def kv_get(key: str, default: Any = None) -> Any:
    with conn() as c:
        row = c.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
    if row is None:
        return default
    try:
        return json.loads(row["v"])
    except Exception:  # noqa: BLE001
        return default


def kv_set(key: str, value: Any) -> None:
    with conn() as c:
        c.execute(
            "INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
            (key, json.dumps(value, ensure_ascii=False)),
        )


def start_run(run_id: str, market: str) -> None:
    with conn() as c:
        c.execute(
            "INSERT OR REPLACE INTO runs(id,market,status,started,finished,n,msg) "
            "VALUES(?,?,?,?,?,?,?)",
            (run_id, market, "running", datetime.now().isoformat(timespec="seconds"), None, 0, ""),
        )


def finish_run(run_id: str, status: str, n: int = 0, msg: str = "") -> None:
    with conn() as c:
        c.execute(
            "UPDATE runs SET status=?, finished=?, n=?, msg=? WHERE id=?",
            (status, datetime.now().isoformat(timespec="seconds"), n, msg[:500], run_id),
        )


def last_run(market: str) -> dict | None:
    with conn() as c:
        row = c.execute(
            "SELECT * FROM runs WHERE market=? ORDER BY started DESC LIMIT 1", (market,)
        ).fetchone()
    return dict(row) if row else None


def upsert_results(rows: Iterable[dict]) -> None:
    rows = list(rows)
    if not rows:
        return
    sql = (
        f"INSERT OR REPLACE INTO results({','.join(RESULT_COLS)}) "
        f"VALUES({','.join('?' * len(RESULT_COLS))})"
    )
    with conn() as c:
        c.executemany(sql, [tuple(r.get(k) for k in RESULT_COLS) for r in rows])


def _has_cjk(s: str | None) -> bool:
    return bool(s) and any("\u4e00" <= ch <= "\u9fff" for ch in s)


def upsert_securities(market: str, rows: list[dict]) -> None:
    if not rows:
        return
    now = datetime.now().isoformat(timespec="seconds")
    old = {r["symbol"]: (r["name"] or "") for r in load_securities(market)}
    payload = []
    for r in rows:
        name = r.get("name") or ""
        prev = old.get(r["symbol"], "")
        # 已有中文名时不要被 TradingView 的英文名覆盖
        if _has_cjk(prev) and not _has_cjk(name):
            name = prev
        payload.append((market, r["symbol"], name, r.get("currency"),
                        r.get("sector"), r.get("mktcap_cny"), now))
    with conn() as c:
        c.executemany(
            "INSERT INTO securities(market,symbol,name,currency,sector,mktcap_cny,updated_at) "
            "VALUES(?,?,?,?,?,?,?) ON CONFLICT(market,symbol) DO UPDATE SET "
            "name=excluded.name, currency=excluded.currency, sector=excluded.sector, "
            "mktcap_cny=excluded.mktcap_cny, updated_at=excluded.updated_at",
            payload,
        )


def load_securities(market: str) -> list[dict]:
    with conn() as c:
        return [dict(r) for r in c.execute(
            "SELECT * FROM securities WHERE market=? ORDER BY mktcap_cny DESC", (market,))]


def mark_fetched(market: str, symbols: list[str]) -> None:
    if not symbols:
        return
    now = datetime.now().isoformat(timespec="seconds")
    with conn() as c:
        c.executemany(
            "UPDATE securities SET fetched_at=? WHERE market=? AND symbol=?",
            [(now, market, s) for s in symbols],
        )


def clear_fetched(market: str) -> None:
    """清掉当日已抓标记（修复跑批用：让增量刷新不再跳过这些标的）。"""
    with conn() as c:
        c.execute("UPDATE securities SET fetched_at=NULL WHERE market=?",
                  (market,))


def fetched_today(market: str) -> set[str]:
    today = datetime.now().strftime("%Y-%m-%d")
    with conn() as c:
        return {r[0] for r in c.execute(
            "SELECT symbol FROM securities WHERE market=? AND fetched_at LIKE ?",
            (market, f"{today}%"))}


def save_bars(market: str, symbol: str, rows: list[tuple]) -> None:
    """rows: (date, open, high, low, close, volume, amount)"""
    if not rows:
        return
    with conn() as c:
        c.executemany(
            "INSERT INTO bars(market,symbol,date,open,high,low,close,volume,amount) "
            "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(market,symbol,date) DO UPDATE SET "
            "open=COALESCE(excluded.open, bars.open), high=COALESCE(excluded.high, bars.high), "
            "low=COALESCE(excluded.low, bars.low), close=COALESCE(excluded.close, bars.close), "
            "volume=COALESCE(excluded.volume, bars.volume), amount=COALESCE(excluded.amount, bars.amount)",
            [(market, symbol, *r) for r in rows],
        )


def load_bars(market: str, symbol: str, days: int = 90) -> list[dict]:
    with conn() as c:
        rows = c.execute(
            "SELECT date,open,high,low,close,volume,amount FROM bars "
            "WHERE market=? AND symbol=? ORDER BY date DESC LIMIT ?",
            (market, symbol, days),
        ).fetchall()
    return [dict(r) for r in reversed(rows)]


def bars_last_date(market: str) -> str | None:
    with conn() as c:
        row = c.execute("SELECT MAX(date) FROM bars WHERE market=?", (market,)).fetchone()
    return row[0] if row and row[0] else None


def series_last_date(market: str) -> str | None:
    with conn() as c:
        row = c.execute("SELECT MAX(date) FROM series WHERE market=?", (market,)).fetchone()
    return row[0] if row and row[0] else None


def series_counts(market: str) -> dict[str, int]:
    with conn() as c:
        rows = c.execute(
            "SELECT symbol, COUNT(*) n FROM series WHERE market=? GROUP BY symbol", (market,)
        ).fetchall()
    return {r[0]: r[1] for r in rows}


def save_fund(market: str, symbol: str, kind: str, payload: dict) -> None:
    with conn() as c:
        c.execute(
            "INSERT OR REPLACE INTO fund(market,symbol,kind,payload,updated_at) VALUES(?,?,?,?,?)",
            (market, symbol, kind, json.dumps(payload, ensure_ascii=False),
             datetime.now().isoformat(timespec="seconds")),
        )


def save_fund_bulk(market: str, kind: str, items: dict) -> None:
    """items: {symbol: payload}"""
    if not items:
        return
    now = datetime.now().isoformat(timespec="seconds")
    with conn() as c:
        c.executemany(
            "INSERT OR REPLACE INTO fund(market,symbol,kind,payload,updated_at) VALUES(?,?,?,?,?)",
            [(market, sym, kind, json.dumps(v, ensure_ascii=False), now)
             for sym, v in items.items()],
        )


def load_fund_map(market: str, kind: str) -> dict:
    out = {}
    with conn() as c:
        for r in c.execute("SELECT symbol, payload FROM fund WHERE market=? AND kind=?", (market, kind)):
            try:
                out[r["symbol"]] = json.loads(r["payload"])
            except Exception:  # noqa: BLE001
                pass
    return out


def load_fund(market: str, symbol: str, kind: str) -> tuple[dict | None, str | None]:
    with conn() as c:
        row = c.execute(
            "SELECT payload, updated_at FROM fund WHERE market=? AND symbol=? AND kind=?",
            (market, symbol, kind),
        ).fetchone()
    if not row:
        return None, None
    try:
        return json.loads(row["payload"]), row["updated_at"]
    except Exception:  # noqa: BLE001
        return None, None


def load_result(market: str, symbol: str) -> dict | None:
    with conn() as c:
        row = c.execute(
            "SELECT * FROM results WHERE market=? AND symbol=?", (market, symbol)
        ).fetchone()
    return dict(row) if row else None


def trim_series(market: str, keep_days: int = 1125) -> None:
    """只保留最近约 3 年（5 年分位已删），避免库无限增长。"""
    with conn() as c:
        c.execute(
            "DELETE FROM series WHERE market=? AND date < (SELECT MAX(date) FROM series WHERE market=?) "
            "AND julianday((SELECT MAX(date) FROM series WHERE market=?)) - julianday(date) > ?",
            (market, market, market, keep_days),
        )
        c.execute(
            "DELETE FROM bars WHERE market=? AND date < (SELECT MAX(date) FROM bars WHERE market=?) "
            "AND julianday((SELECT MAX(date) FROM bars WHERE market=?)) - julianday(date) > 200",
            (market, market, market),
        )


def market_last_date(market: str) -> str | None:
    with conn() as c:
        row = c.execute("SELECT MAX(date) FROM series WHERE market=?", (market,)).fetchone()
    return row[0] if row and row[0] else None


def add_reject(market: str, symbol: str, name: str, rejected_on: str) -> None:
    with conn() as c:
        c.execute(
            "INSERT OR REPLACE INTO rejects(market,symbol,name,rejected_on,created_at) "
            "VALUES(?,?,?,?,?)",
            (market, symbol, name, rejected_on, datetime.now().isoformat(timespec="seconds")),
        )


def remove_reject(market: str, symbol: str) -> None:
    with conn() as c:
        c.execute("DELETE FROM rejects WHERE market=? AND symbol=?", (market, symbol))


def hidden_pairs(keep_days: int = 1) -> list[str]:
    """仍在隐藏期内的标的（拒绝后不足 keep_days 个交易日的）。"""
    with conn() as c:
        rows = c.execute(
            "SELECT market, symbol FROM rejects "
            "WHERE rejected_on IS NOT NULL AND ("
            "  SELECT COUNT(DISTINCT s.date) FROM series s "
            "  WHERE s.market = rejects.market AND s.date > rejects.rejected_on"
            ") <= ?",
            (keep_days,),
        ).fetchall()
    return [f"{r['market']}/{r['symbol']}" for r in rows]


def list_active_rejects(keep_days: int = 1) -> list[dict]:
    """隐藏期内的标的明细（名称、拒绝日、剩余交易日），供「还原」面板使用。"""
    with conn() as c:
        rows = c.execute(
            "SELECT r.market, r.symbol, r.name, r.rejected_on, "
            "  (SELECT COUNT(DISTINCT s.date) FROM series s "
            "   WHERE s.market = r.market AND s.date > r.rejected_on) AS elapsed "
            "FROM rejects r WHERE r.rejected_on IS NOT NULL "
            "ORDER BY r.rejected_on DESC, r.created_at DESC"
        ).fetchall()
    out = []
    for r in rows:
        elapsed = int(r["elapsed"] or 0)
        if elapsed > keep_days:
            continue
        out.append(
            {
                "market": r["market"],
                "symbol": r["symbol"],
                "name": r["name"] or "",
                "rejected_on": r["rejected_on"],
                "days_left": max(0, keep_days - elapsed),
            }
        )
    return out


def set_security_name(market: str, symbol: str, name: str) -> None:
    if not name:
        return
    with conn() as c:
        c.execute("UPDATE securities SET name=? WHERE market=? AND symbol=?", (name, market, symbol))


def replace_market_results(market: str, rows: Iterable[dict]) -> None:
    """整体替换某市场的筛选结果（避免退市/失效股票残留）。"""
    rows = list(rows)
    sql = (
        f"INSERT OR REPLACE INTO results({','.join(RESULT_COLS)}) "
        f"VALUES({','.join('?' * len(RESULT_COLS))})"
    )
    with conn() as c:
        c.execute("DELETE FROM results WHERE market=?", (market,))
        if rows:
            c.executemany(sql, [tuple(r.get(k) for k in RESULT_COLS) for r in rows])


LV_COLS = ["symbol", "name", "asof", "close", "pep", "pbp", "psp", "pp",
           "pe", "pb", "ps", "mc", "fcf", "r60"]


def replace_lv_rows(rows: Iterable[dict], idx_r60: Any = None) -> None:
    """整体替换低估值筛选截面数据；idx_r60 为截面 asof 日沪深300 近60日涨幅（%，仅展示用）。"""
    rows = list(rows)
    sql = (f"INSERT OR REPLACE INTO lv_rows({','.join(LV_COLS)}) "
           f"VALUES({','.join('?' * len(LV_COLS))})")
    with conn() as c:
        c.execute("DELETE FROM lv_rows")
        if rows:
            c.executemany(sql, [tuple(r.get(k) for k in LV_COLS) for r in rows])
    if idx_r60 is not None:
        kv_set("lv_idx_r60", idx_r60)


def get_lv_rows() -> list[dict]:
    with conn() as c:
        cur = c.execute(f"SELECT {','.join(LV_COLS)} FROM lv_rows ORDER BY symbol")
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


def save_series(market: str, symbol: str, rows: list[tuple]) -> None:
    """rows: (date, close, pe, pb, ps)"""
    if not rows:
        return
    with conn() as c:
        c.executemany(
            "INSERT INTO series(market,symbol,date,close,pe,pb,ps) VALUES(?,?,?,?,?,?,?) "
            "ON CONFLICT(market,symbol,date) DO UPDATE SET "
            "close=COALESCE(excluded.close, series.close), "
            "pe=COALESCE(excluded.pe, series.pe), "
            "pb=COALESCE(excluded.pb, series.pb), "
            "ps=COALESCE(excluded.ps, series.ps)",
            [(market, symbol, *r) for r in rows],
        )


def load_series(market: str, symbol: str, limit: int = 1300,
                since: str | None = None) -> list[dict]:
    q = ("SELECT date,close,pe,pb,ps FROM series "
         "WHERE market=? AND symbol=?")
    args: list = [market, symbol]
    if since:
        q += " AND date>=?"
        args.append(since)
    q += " ORDER BY date DESC LIMIT ?"
    args.append(limit)
    with conn() as c:
        rows = c.execute(q, args).fetchall()
    return [dict(r) for r in reversed(rows)]


def latest_stamp(market: str | None = None) -> str | None:
    with conn() as c:
        if market:
            row = c.execute("SELECT MAX(updated_at) FROM results WHERE market=?",
                            (market,)).fetchone()
        else:
            row = c.execute("SELECT MAX(updated_at) FROM results").fetchone()
    return row[0] if row and row[0] else None
