"""多市场指标引擎：估值序列增量更新 + 指标计算落库。

阶段 A  估值序列增量更新（A股按日期批量 / 港美按股票 / 日韩用缓存基本面）
阶段 B  基础指标：估值分位、EMA7/30/144、乖离率
阶段 C  给数据充足的股票抓日线 OHLCV（成交额、振幅、涨跌幅）
阶段 D  日线指标补齐并落库（results 表，供搜索/收藏/图表使用）
"""
from __future__ import annotations

import gc
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime
from typing import Callable

import numpy as np
import pandas as pd

from . import db, providers
from .config import (AMP_DAYS, BAR_DAYS, EMA_FAST, EMA_LEN, EMA_MID,
                     FUND_TTL_DAYS, HEAVY_DAILY_CAP, LOOKBACK_DAYS, MARKETS,
                     MAX_WORKERS, MIN_PCTL_POINTS, PCT3_SPAN_DAYS, STORE_DAYS)

PROGRESS: dict = {"status": "idle", "market": None, "phase": "", "done": 0, "total": 0,
                  "message": "", "started": None, "finished": None}
_lock = threading.Lock()

FUND_KIND = {"HK": "rev", "US": "rev", "JP": "ttm", "KR": "ttm"}
SRC_LABEL = {"CN": "东财", "HK": "百度+东财", "US": "百度+东财", "JP": "Yahoo", "KR": "Yahoo"}


def _set_progress(**kw) -> None:
    with _lock:
        PROGRESS.update(kw)


# ---------------------------------------------------------------------------
# 指标
# ---------------------------------------------------------------------------
def ema(values: pd.Series, span: int) -> pd.Series:
    return values.ewm(span=span, adjust=False, min_periods=max(5, min(span, 20))).mean()


def pctl_of(series: pd.Series, value: float | None) -> float | None:
    s = series.dropna()
    if value is None or pd.isna(value) or len(s) < MIN_PCTL_POINTS:
        return None
    return float((s <= value).sum()) / len(s) * 100.0


def _ratio(num, den):
    with np.errstate(divide="ignore", invalid="ignore"):
        out = np.asarray(num, dtype=float) / np.asarray(den, dtype=float)
    out = out.astype(float)
    out[~np.isfinite(out)] = np.nan
    return out


def _yahoo_symbol(market: str, ticker: str) -> list[str]:
    t = ticker.strip().upper().replace(".", "-") if market == "US" else ticker.strip()
    if market == "HK":
        return [f"{t.lstrip('0').zfill(4)}.HK"]
    if market == "JP":
        return [f"{t}.T"]
    if market == "KR":
        return [f"{t}.KS", f"{t}.KQ"]
    return [t]


def build_val_df(market: str, symbol: str) -> pd.DataFrame | None:
    """统一的估值序列 view：date, close, pe, pb, ps"""
    cutoff = (date.today() - pd.Timedelta(days=STORE_DAYS)).strftime("%Y-%m-%d")
    ser = db.load_series(market, symbol, limit=2000, since=cutoff)
    if not ser:
        return None
    df = pd.DataFrame(ser)
    df["date"] = df["date"].astype(str)
    if market in ("JP", "KR"):
        payload, _ = db.load_fund(market, symbol, "ttm")
        if not payload:
            return None
        if "annual" in payload:
            tl = providers.build_ttm(payload.get("annual") or {}, payload.get("quarter") or {})
        else:
            tl = providers.build_ttm(payload, {})
        if tl is None or tl.empty:
            return None
        idx = pd.to_datetime(df["date"])
        f = {}
        for k in ("shares", "ni", "eq", "rev"):
            s = tl[k].dropna() if k in tl.columns else pd.Series(dtype=float)
            f[k] = (s.reindex(s.index.union(idx)).ffill().reindex(idx)
                    if len(s) else pd.Series(np.nan, index=idx))
        px_sh = df["close"].values * f["shares"].values
        df["pe"] = _ratio(px_sh, f["ni"].values)
        df["pb"] = _ratio(px_sh, f["eq"].values)
        df["ps"] = _ratio(px_sh, f["rev"].values)
    return df


def _compute_base_etf(row: dict, fx: dict) -> dict | None:
    """ETF 阶段 B：没有财报，市盈率/估值分位/自由现金流为空，
    其余价格类指标与股票完全一致。"""
    market, symbol, cur = row["market"], row["symbol"], row["currency"]
    cutoff = (date.today() - pd.Timedelta(days=LOOKBACK_DAYS)).strftime("%Y-%m-%d")
    ser = db.load_series(market, symbol, since=cutoff)
    if not ser:
        return None
    df = pd.DataFrame(ser).sort_values("date")
    cs = pd.Series(df["close"].values, index=pd.to_datetime(df["date"])).dropna()
    if len(cs) <= EMA_MID:
        return None
    close_now = float(cs.iloc[-1])
    e7, e30 = (float(ema(cs, n).iloc[-1]) for n in (EMA_FAST, EMA_MID))
    m30 = float(cs.rolling(30).mean().iloc[-1]) if len(cs) >= 30 else None
    e144s = ema(cs, EMA_LEN)
    e144 = float(e144s.iloc[-1])
    bias = (close_now / e144 - 1) * 100 if e144 else None
    cap_cny = row.get("mktcap_cny") or None
    return {
        "market": market, "symbol": symbol,
        "name": row.get("name") or symbol,
        "currency": cur, "sector": "ETF",
        "trade_date": str(df["date"].iloc[-1]),
        "close": close_now, "ema144": e144, "ema7": e7, "ema30": e30, "ma30": m30, "bias": bias,
        "mktcap_cny": cap_cny, "fcf_cny": None,
        "pe": None, "pe_pctl": None,
        "pb": None, "pb_pctl": None,
        "ps": None, "ps_pctl": None,
        "pe_pctl5": None, "pb_pctl5": None, "ps_pctl5": None,
        "n_points": int(len(cs)),
        "confidence": "中",
        "source": SRC_LABEL.get(market, ""),
        "pre_pass": bool(len(cs) >= 200),
    }


def compute_base(row: dict, fx: dict, sectors: dict, fcf_map: dict | None = None) -> dict | None:
    """阶段 B：分位 + 均线 + 乖离率 + 预筛。"""
    market, symbol, cur = row["market"], row["symbol"], row["currency"]
    if (row.get("sector") or "") == "ETF":
        return _compute_base_etf(row, fx)
    df = build_val_df(market, symbol)
    if df is None or df.empty:
        return None
    df = df.sort_values("date")
    cutoff = (date.today() - pd.Timedelta(days=STORE_DAYS)).strftime("%Y-%m-%d")
    df = df[df["date"] >= cutoff]
    if df.empty:
        return None

    def last(col: str):
        s = df[col].dropna() if col in df.columns else pd.Series(dtype=float)
        return float(s.iloc[-1]) if len(s) else None

    pe, pb, ps = last("pe"), last("pb"), last("ps")
    # 分位只看最近 LOOKBACK_DAYS（3 年）子窗口（5 年分位已于 2026-12-03 删除）
    cut3 = (date.today() - pd.Timedelta(days=LOOKBACK_DAYS)).strftime("%Y-%m-%d")
    df3 = df[df["date"] >= cut3]

    def pctl3(col: str, val):
        # 硬门槛：该指标在 3 年窗口内的有效样本跨度须 ≥ PCT3_SPAN_DAYS，
        # 否则不给分位——上市未满约 3 年、或我方数据不全的股票，宁可不
        # 通过，也不拿一年数据冒充三年分位。
        if col not in df3.columns:
            return None
        s = df3[col].dropna()
        if len(s) < MIN_PCTL_POINTS:
            return None
        idx = pd.to_datetime(df3.loc[s.index, "date"])
        if len(idx) and (idx.max() - idx.min()).days < PCT3_SPAN_DAYS:
            return None
        return pctl_of(df3[col], val)

    pe_p = pctl3("pe", pe)
    pb_p = pctl3("pb", pb)
    ps_p = pctl3("ps", ps)
    # 分位只是展示字段：算不出（历史跨度不足）留 None。


    cs = pd.Series(df["close"].values, index=pd.to_datetime(df["date"])).dropna()
    if len(cs) <= EMA_MID:
        return None
    close_now = float(cs.iloc[-1])
    e7, e30 = (float(ema(cs, n).iloc[-1]) for n in (EMA_FAST, EMA_MID))
    m30 = float(cs.rolling(30).mean().iloc[-1]) if len(cs) >= 30 else None
    e144s = ema(cs, EMA_LEN)
    e144 = float(e144s.iloc[-1])
    bias = (close_now / e144 - 1) * 100 if e144 else None
    cap_cny = row.get("mktcap_cny") or None   # 市值由 securities 快照提供
    fcf = None
    if fcf_map:
        fp = fcf_map.get(symbol)
        if fp:
            fcf = fp.get("fcf")
    fcf_cny = fcf * fx.get(cur, 1.0) if fcf is not None else None

    # pre_pass 只看数据充足性（收盘历史 ≥200 根，EMA169 预热），
    # 决定是否进阶段 C 抓日线；不做任何筛选判定。
    pre = bool(len(cs) >= 200)

    return {
        "market": market, "symbol": symbol,
        "name": row.get("name") or symbol,
        "currency": cur, "sector": row.get("sector") or sectors.get(symbol, ""),
        "trade_date": df["date"].iloc[-1],
        "close": close_now, "ema144": e144, "ema7": e7, "ema30": e30, "ma30": m30, "bias": bias,
        "mktcap_cny": cap_cny, "fcf_cny": fcf_cny,
        "pe": pe, "pe_pctl": round(pe_p, 1) if pe_p is not None else None,
        "pb": pb, "pb_pctl": round(pb_p, 1) if pb_p is not None else None,
        "ps": ps, "ps_pctl": round(ps_p, 1) if ps_p is not None else None,
        "pe_pctl5": None, "pb_pctl5": None, "ps_pctl5": None,
        "n_points": int(df["pe"].notna().sum()),
        "confidence": "高" if market in ("CN", "HK", "US") else "中",
        "source": SRC_LABEL.get(market, ""),
        "pre_pass": pre,
    }


# ---------------------------------------------------------------------------
# 阶段 C：日线 OHLCV
# ---------------------------------------------------------------------------
def fetch_bars(market: str, symbol: str) -> list[tuple]:
    """-> [(date, open, high, low, close, volume, amount_local)]"""
    vmul = 1.0
    if market == "CN":
        # 前复权链（2026-12-06 patch329 同款）：腾讯 → 东财 → 新浪。
        # 腾讯/东财的成交量单位是「手」，换算成股与新浪对齐。
        df = providers.tx_cn_bars(symbol, BAR_DAYS)
        if df is None or df.empty:
            df = providers.em_cn_bars(symbol, BAR_DAYS)
        if df is None or df.empty:
            df = providers.sina_bars(market, symbol, BAR_DAYS)
        else:
            vmul = 100.0
    elif market == "US":
        df = providers.em_us_bars(symbol, BAR_DAYS)
        if df is None or df.empty:
            df = providers.yahoo_ohlcv(symbol, "3mo")
        if df is None or df.empty:
            df = providers.nasdaq_bars(symbol, BAR_DAYS)
    else:  # HK / JP / KR
        df = providers.yahoo_ohlcv(_yahoo_symbol(market, symbol)[0], "3mo")
    if df is None or df.empty:
        return []
    rows = []
    for r in df.itertuples(index=False):
        close = float(r.close)
        vol = float(r.volume) if r.volume is not None and not pd.isna(r.volume) else 0.0
        vol *= vmul
        rows.append((str(r.date)[:10], float(r.open), float(r.high), float(r.low),
                     close, vol, vol * close))
    return rows


def _save_fcf_from_fund(market: str, symbol: str, fund: dict) -> None:
    annual = (fund or {}).get("annual") or {}
    best = None
    for d in sorted(annual):
        v = annual[d].get("fcf")
        if v is not None:
            best = {"fcf": float(v), "date": d}
    if best:
        db.save_fund(market, symbol, "fcf", best)


def _save_fcf_yahoo(market: str, symbol: str) -> None:
    for sx in _yahoo_symbol(market, symbol):
        try:
            f = providers.yahoo_fundamentals(sx)
        except Exception:  # noqa: BLE001
            continue
        if f and (f.get("annual") or {}):
            _save_fcf_from_fund(market, symbol, f)
            return


def kdj_j(bars: list[dict], n: int = 9, km: int = 3, dm: int = 3) -> float | None:
    """日线 KDJ 的 J 值（默认 9,3,3）。"""
    if len(bars) < n + 2:
        return None
    k = d = 50.0
    for i in range(n - 1, len(bars)):
        win = bars[i - n + 1: i + 1]
        hi = max(b["high"] for b in win if b["high"] is not None)
        lo = min(b["low"] for b in win if b["low"] is not None)
        c = bars[i]["close"]
        rsv = (c - lo) / (hi - lo) * 100 if (hi is not None and lo is not None and hi > lo) else 50.0
        k = (k * (km - 1) + rsv) / km
        d = (d * (dm - 1) + k) / dm
    return 3 * k - 2 * d


def _apply_latest_bar(row: dict, bars: list[dict]) -> dict:
    """把日线里比估值序列更新的收盘并入序列，重算均线与乖离。

    估值序列（series）偶尔比日线（bars）晚一个交易日；若只用 series 算
    close/EMA/bias，会出现「图上是今天、结果里还是昨天」的错位。
    """
    if not bars or len(bars) < 3:
        return row
    latest_bar = str(bars[-1]["date"])
    ser = db.load_series(row["market"], row["symbol"])
    if not ser:
        return row
    closes = {str(s["date"]): float(s["close"]) for s in ser
              if s.get("close") is not None}
    if not closes:
        return row
    last_ser = max(closes)
    if latest_bar <= last_ser:
        return row
    for b in bars:
        d = str(b["date"])
        if d > last_ser and b.get("close") is not None:
            closes[d] = float(b["close"])
    dates = sorted(closes)
    vals = pd.Series([closes[d] for d in dates], index=pd.to_datetime(dates))
    if len(vals) <= EMA_LEN:
        return row
    e7, e30, e144 = (float(ema(vals, n).iloc[-1]) for n in (EMA_FAST, EMA_MID, EMA_LEN))
    close_now = float(vals.iloc[-1])
    row["trade_date"] = dates[-1]
    row["close"] = close_now
    row["ema7"], row["ema30"], row["ema144"] = e7, e30, e144
    row["ma30"] = float(vals.rolling(30).mean().iloc[-1]) if len(vals) >= 30 else None
    row["bias"] = (close_now / e144 - 1) * 100 if e144 else None
    return row


def add_bar_metrics(row: dict, fx: dict) -> dict:
    """阶段 D：由日线算涨跌幅、N 日平均振幅、成交额、KDJ。"""
    bars = db.load_bars(row["market"], row["symbol"], BAR_DAYS)
    if len(bars) < 3:
        row["amp30"] = row["chg"] = row["amount_cny"] = row["kdj_j"] = None
        row["open"] = None
        return row
    _apply_latest_bar(row, bars)
    row["open"] = bars[-1].get("open")
    closes = [b["close"] for b in bars]
    chg = (closes[-1] / closes[-2] - 1) * 100 if closes[-2] else None
    amps = []
    for i in range(1, len(bars)):
        prev = bars[i - 1]["close"]
        hi, lo = bars[i]["high"], bars[i]["low"]
        if prev and hi is not None and lo is not None:
            amps.append((hi - lo) / prev * 100)
    amp30 = float(np.mean(amps[-AMP_DAYS:])) if len(amps) >= min(AMP_DAYS, 10) else None
    amount = bars[-1]["amount"]
    if not amount:
        # 存量 bar 可能没带 amount（旧抓取路径只存了量价）：用末根量×收盘补算，
        # 与 fetch_bars 的 amount 口径一致。
        vol = bars[-1].get("volume") or 0.0
        amount = vol * (bars[-1].get("close") or 0.0)
    row["chg"] = chg
    row["amp30"] = amp30
    row["kdj_j"] = kdj_j(bars)
    row["amount_cny"] = amount * fx.get(row["currency"], 1.0)
    return row


# ---------------------------------------------------------------------------
# 阶段 A：估值序列刷新
# ---------------------------------------------------------------------------
def _upsert_series(market: str, symbol: str, df: pd.DataFrame, cols: list[str]) -> int:
    if df is None or df.empty:
        return 0
    rows = []
    for r in df[cols].itertuples(index=False):
        d = str(r[0])[:10]
        vals = [None if (v is None or (isinstance(v, float) and pd.isna(v))) else float(v)
                for v in r[1:]]
        rows.append((d, *vals))
    db.save_series(market, symbol, rows)
    return len(rows)


def refresh_cn(full: bool, progress: Callable | None = None,
               missing: set[str] | None = None) -> int:
    """A股：全量按股票抓 3 年；增量按交易日批量补（新标的单独补全量）。"""
    last = db.series_last_date("CN")
    missing = missing or set()
    if full or not last or missing:
        secs = db.load_securities("CN")
        if not full and last:
            secs = [x for x in secs if x["symbol"] in missing]
        total = len(secs)
        n = 0
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            futs = {pool.submit(providers.cn_valuation, s["symbol"]): s for s in secs}
            for i, f in enumerate(as_completed(futs), 1):
                s = futs[f]
                try:
                    v = f.result()
                    if not v.empty:
                        n += _upsert_series("CN", s["symbol"], v,
                                            ["date", "close", "pe", "pb", "ps"])
                except Exception:  # noqa: BLE001
                    pass
                if i % 50 == 0 and progress:
                    progress(i, total)
        if total:
            return n

    start = pd.Timestamp(last) + pd.Timedelta(days=1)
    n, tried = 0, 0
    for d in pd.date_range(start, pd.Timestamp(date.today())):
        if d.dayofweek >= 5:
            continue
        key = d.strftime("%Y-%m-%d")
        snap = providers.cn_valuation_by_date(key)
        tried += 1
        if snap:
            for code, v in snap.items():
                db.save_series("CN", code, [(key, v["close"], v["pe"], v["pb"], v["ps"])])
                n += 1
        if tried >= 8:
            break
    return n


def _fund_stale(market: str, symbol: str) -> bool:
    _, ts = db.load_fund(market, symbol, FUND_KIND[market])
    if not ts:
        return True
    try:
        return (datetime.now() - datetime.fromisoformat(ts)).days > FUND_TTL_DAYS
    except Exception:  # noqa: BLE001
        return True


_covered_cache: dict = {"date": None, "set": set()}


def _covered_set() -> set:
    """市值 ≥100亿（手机本地数据包回填目标集 datapack.BACKFILL_MIN），按日缓存。
    2026-11-27 起从 200亿扩到 100亿：跑批顺手捕获的 bars 尾巴要覆盖
    2000 天长历史回填的全部公司，包的正式门槛 datapack.CAP_MIN 在回填
    完成后同步降到 1e10。"""
    today = datetime.now().strftime("%Y-%m-%d")
    if _covered_cache["date"] != today:
        try:
            with db.conn() as c:
                rows = c.execute(
                    "SELECT market, symbol FROM securities "
                    "WHERE mktcap_cny>=1e10").fetchall()
            _covered_cache["set"] = {(r[0], r[1]) for r in rows}
            _covered_cache["date"] = today
        except Exception:  # noqa: BLE001
            pass
    return _covered_cache["set"]


def _capture_bars(market: str, symbol: str, df) -> None:
    """跑批顺手把达标公司的 OHLCV 存进 bars 表（供手机数据包）。
    纯增量动作，全程吞异常，绝不影响跑批本身。"""
    try:
        if df is None or df.empty or (market, symbol) not in _covered_set():
            return
        rows = [(str(r.date)[:10], float(r.open), float(r.high),
                 float(r.low), float(r.close),
                 float(r.volume) if r.volume == r.volume else 0.0,
                 (float(r.volume) if r.volume == r.volume else 0.0)
                 * float(r.close))
                for r in df.itertuples(index=False)
                if r.close == r.close]
        db.save_bars(market, symbol, rows)
    except Exception:  # noqa: BLE001
        pass


def _recent_close(market: str, symbol: str, full: bool) -> pd.Series:
    """取近期收盘序列。US 以东财为主源：纳斯达克日线在收盘后数小时
    才结算落库，Yahoo 偶发空响应或末根无收盘（2026-11-24 事故）；
    东财收盘后很快结算，Yahoo、纳斯达克依次兜底。"""
    if market == "US":
        df = providers.em_us_bars(symbol, 1400 if full else 40)
        if df is None or df.empty:
            df = providers.yahoo_ohlcv(symbol, "5y" if full else "1mo")
        if df is None or df.empty:
            df = providers.nasdaq_bars(symbol, 1100 if full else 10)
    else:
        df = providers.yahoo_ohlcv(_yahoo_symbol(market, symbol)[0], "3y" if full else "1mo")
    if df is None or df.empty:
        return pd.Series(dtype=float)
    _capture_bars(market, symbol, df)
    return pd.Series(df["close"].values, index=pd.to_datetime(df["date"]))


def _refresh_one_daily(market: str, symbol: str, code: str) -> int | None:
    """日常增量（US/HK）：只补锚点日之后的新交易日。

    PE/PB/PS 都与市值成正比，市值与收盘价成正比；股本与 TTM 业绩在
    两次基本面刷新之间不变，故新一天的估值 = 锚点行估值 × 收盘涨跌比。
    锚点 = 已存序列最后一个有收盘价的行（由百度全量路径写入）。
    基本面过期（_fund_stale，TTL 7 天）或全量重抓时不走这里，仍走
    百度路径重新锚定。无可用锚点时返回 None，调用方回退百度路径。
    每只外部调用只剩近期收盘一次（原日常路径为百度 3 次 + 收盘）。"""
    hist = db.load_series(market, symbol, limit=60)
    anchor = None
    for r in reversed(hist):
        if r.get("close") and r["close"] > 0:
            anchor = r
            break
    if anchor is None:
        return None
    cl = _recent_close(market, symbol, False)
    if not len(cl):
        return 0
    cl = cl[~cl.index.duplicated()].sort_index()
    base_close = float(anchor["close"])

    def _sc(x, ratio):
        return float(x) * ratio if x is not None and pd.notna(x) else None

    rows = []
    for dt, v in cl.items():
        d = dt.strftime("%Y-%m-%d")
        if d <= str(anchor["date"]):
            continue
        ratio = float(v) / base_close
        rows.append((d, float(v), _sc(anchor.get("pe"), ratio),
                     _sc(anchor.get("pb"), ratio), _sc(anchor.get("ps"), ratio)))
    if rows:
        db.save_series(market, symbol, rows)
    return len(rows)


def _refresh_etf(market: str, symbol: str, full: bool) -> int:
    """ETF 无财报：序列只存收盘价（估值列留空），其余与日韩股票的
    closes-only 路径一致。CN 走新浪日线，其余走 _recent_close。"""
    if market == "CN":
        df = providers.sina_bars(market, symbol, 1400 if full else 60)
        if df is None or df.empty:
            return 0
        _capture_bars(market, symbol, df)
        rows = [(str(r.date)[:10], float(r.close), None, None, None)
                for r in df.itertuples(index=False)
                if r.close is not None and r.close == r.close]
    else:
        cl = _recent_close(market, symbol, full)
        if not len(cl):
            return 0
        cl = cl[~cl.index.duplicated()].sort_index()
        rows = [(i.strftime("%Y-%m-%d"), float(v), None, None, None)
                for i, v in cl.items()]
    db.save_series(market, symbol, rows)
    return len(rows)


def refresh_one(market: str, sec: dict, full: bool, extra: dict | None = None,
                heavy_ok: bool = True) -> int:
    """港股/美股/日股/韩股 单只估值序列更新。"""
    symbol = sec["symbol"]
    extra = extra or {}
    if (sec.get("sector") or "") == "ETF":
        return _refresh_etf(market, symbol, full)

    if market in ("HK", "US"):
        code = symbol.zfill(5) if market == "HK" else symbol
        if not full and (not heavy_ok or not _fund_stale(market, symbol)):
            n = _refresh_one_daily(market, symbol, code)
            if n is not None:
                return n
            if not heavy_ok:
                return 0  # 今日重锚定名额已满且无可用锚点，留待后续批次
        if full or _fund_stale(market, symbol):
            rev_s, cn_name = providers.em_revenue_ttm(market, code)
            if cn_name:
                db.set_security_name(market, symbol, cn_name)
            if len(rev_s):
                db.save_fund(market, symbol, "rev", {
                    "dates": [d.strftime("%Y-%m-%d") for d in rev_s.index],
                    "values": [float(v) for v in rev_s.values],
                })
            _save_fcf_yahoo(market, symbol)
        payload, _ = db.load_fund(market, symbol, "rev")
        rev = None
        if payload and payload.get("dates"):
            rev = pd.Series(payload["values"], index=pd.to_datetime(payload["dates"])).sort_index()
        try:
            bv = providers.baidu_valuation(market, code, "近五年" if full else "近一年")
        except Exception:  # noqa: BLE001
            return 0
        if market == "HK":   # 百度为日历日网格，去掉周末重复行
            bv = bv[pd.to_datetime(bv["date"]).dt.dayofweek < 5].reset_index(drop=True)
        d = pd.to_datetime(bv["date"])
        if rev is not None and len(rev):
            f = rev.reindex(rev.index.union(d)).ffill().reindex(d)
            bv["ps"] = _ratio(bv["mktcap"].values, f.values)
        else:
            bv["ps"] = np.nan

        bv["close"] = np.nan  # 缺价不写空（DB 侧 COALESCE 保护）
        if market == "US" and not full:
            # 收盘一律以日线按日期对齐（已结算价）。批量快照的 lastsale
            # 不再用来补最新日期：快照在美股收盘后数小时仍是旧值，曾把
            # 周五收盘贴到周一日期上（NXPI 与 2026-11-24 批次两次教训）；
            # 日线缺当日 bar 时宁可日期停在上一交易日，也不贴错价。
            cl = _recent_close(market, symbol, full)
            if len(cl):
                cl = cl[~cl.index.duplicated()].sort_index()
                bv["close"] = cl.reindex(d).values
        else:
            cl = _recent_close(market, symbol, full)
            if len(cl):
                cl = cl[~cl.index.duplicated()].sort_index()
                bv["close"] = cl.reindex(d).values
        return _upsert_series(market, symbol, bv, ["date", "close", "pe", "pb", "ps"])

    # JP / KR：基本面缓存在 fund，序列只存 close
    syms = _yahoo_symbol(market, symbol)
    if full or _fund_stale(market, symbol):
        fund = None
        for sx in syms:
            try:
                f = providers.yahoo_fundamentals(sx)
            except Exception:  # noqa: BLE001
                f = None
            if f and (f.get("annual") or f.get("quarter")):
                fund = f
                break
        if fund:
            db.save_fund(market, symbol, "ttm", fund)
            _save_fcf_from_fund(market, symbol, fund)
    cl = _recent_close(market, symbol, full)
    if not len(cl):
        return 0
    cl = cl[~cl.index.duplicated()].sort_index()
    rows = [(i.strftime("%Y-%m-%d"), float(v), None, None, None) for i, v in cl.items()]
    db.save_series(market, symbol, rows)
    return len(rows)


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
_ETF_UNI_TTL_DAYS = 6


def _etf_rows(market: str, fx: dict) -> list[dict]:
    """ETF 已于 2026-12-04 整体删除：恒返回空，跑批不再
    拉取或计算任何 ETF。原逻辑保留备查。
    ETF 池（sector='ETF'）：规模（AUM）变动慢，按周刷新五市场名单，
    平时直接读 securities 存量。刷新源整体不可用时保留存量、不打时间戳。"""
    return []
    stamp = db.kv_get("etf_uni_at_v2") or ""
    fresh = False
    if stamp:
        try:
            fresh = (datetime.now() - datetime.fromisoformat(stamp)).days < _ETF_UNI_TTL_DAYS
        except Exception:  # noqa: BLE001
            fresh = False
    if not fresh:
        try:
            allu = providers.etf_universe_all(fx)
        except Exception:  # noqa: BLE001
            allu = {}
        if sum(len(v) for v in allu.values()) >= 100:
            for m, rows in allu.items():
                keep = {r["symbol"] for r in rows}
                with db.conn() as c:
                    stale = [r[0] for r in c.execute(
                        "SELECT symbol FROM securities WHERE market=? AND sector='ETF'",
                        (m,)).fetchall() if r[0] not in keep]
                if stale:
                    with db.conn() as c:
                        c.executemany(
                            "UPDATE securities SET mktcap_cny=0 WHERE market=? AND symbol=?",
                            [(m, s) for s in stale])
                db.upsert_securities(m, rows)
            db.kv_set("etf_uni_at_v2", datetime.now().isoformat(timespec="seconds"))
    return [s for s in db.load_securities(market)
            if (s.get("sector") or "") == "ETF"
            and (s.get("mktcap_cny") or 0) >= providers.ETF_MIN_CNY]


def _refresh_universe(market: str, fx: dict) -> list[dict]:
    if market == "CN":
        uni = providers.cn_universe()
    else:
        uni = providers.tv_scan(market, fx=fx)
        for r in uni:
            r["currency"] = MARKETS[market]["currency"]
    try:
        etfs = _etf_rows(market, fx)
    except Exception:  # noqa: BLE001
        etfs = []
    if etfs:
        stock_syms = {r["symbol"] for r in uni}
        uni += [r for r in etfs if r["symbol"] not in stock_syms]
    return uni


def run_market(market: str, progress: Callable | None = None, refetch: bool = False,
               max_stocks: int | None = None) -> dict:
    fx = providers.get_fx()
    db.kv_set("fx", fx)
    run_id = f"{market}-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
    db.start_run(run_id, market)
    name_mk = MARKETS[market]["name"]

    universe = _refresh_universe(market, fx)
    db.upsert_securities(market, universe)
    uni_syms = {x["symbol"] for x in universe}
    secs = [x for x in db.load_securities(market) if x["symbol"] in uni_syms]
    if max_stocks:
        keep = {s["symbol"] for s in universe[:max_stocks]}
        secs = [s for s in secs if s["symbol"] in keep]

    # ---------- 阶段 A ----------
    _set_progress(status="running", market=market, phase="valuation", done=0, total=len(secs),
                  message=f"{name_mk} 更新估值序列…", started=datetime.now().isoformat(timespec="seconds"))
    errors = 0
    counts = db.series_counts(market)
    missing = {x["symbol"] for x in secs if counts.get(x["symbol"], 0) == 0}
    etf_secs = [s for s in secs if (s.get("sector") or "") == "ETF"]
    etf_syms = {s["symbol"] for s in etf_secs}
    if market == "CN":
        try:
            stamp = db.kv_get("cn_fcf_at") or ""
            fresh = bool(stamp) and (datetime.now() - datetime.fromisoformat(stamp)).days < 3
            if refetch or not fresh:
                cf = providers.cn_fcf_annual()
                if cf:
                    db.save_fund_bulk("CN", "fcf", cf)
                    db.kv_set("cn_fcf_at", datetime.now().isoformat(timespec="seconds"))
                    _set_progress(message=f"{name_mk} 年报自由现金流 {len(cf)} 只")
        except Exception:  # noqa: BLE001
            errors += 1
        try:
            refresh_cn(full=refetch, progress=progress, missing=missing - etf_syms)
        except Exception:  # noqa: BLE001
            errors += 1
        if etf_secs:
            with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
                futs = {pool.submit(_refresh_etf, "CN", s["symbol"],
                                    refetch or s["symbol"] in missing): s
                        for s in etf_secs}
                for f in as_completed(futs):
                    try:
                        f.result()
                    except Exception:  # noqa: BLE001
                        errors += 1
    else:
        extra: dict = {}
        if market == "US" and not refetch:
            extra["us"] = providers.nasdaq_bulk_quotes()
        done_today = set() if refetch else db.fetched_today(market)
        # 当日已抓过且基本面缓存新鲜的才跳过；缓存缺失/过期仍需刷新。
        # ETF 没有基本面缓存，只看当日已抓标记，避免天天全量重抓收盘。
        pending = [s for s in secs
                   if s["symbol"] not in done_today
                   or ((s.get("sector") or "") != "ETF" and _fund_stale(market, s["symbol"]))]
        # 重锚定平滑：基本面过期的股票按缓存时间先后、每天最多放行
        # HEAVY_DAILY_CAP 只走百度全量，其余先走增量，避免过期扎堆压垮小机器
        heavy_ok_set = set(missing)
        if market in ("HK", "US") and not refetch:
            stale = []
            for s in pending:
                sym = s["symbol"]
                if sym in missing:
                    continue
                _, ts = db.load_fund(market, sym, FUND_KIND[market])
                if _fund_stale(market, sym):
                    stale.append((ts or "", sym))
            stale.sort()
            heavy_ok_set |= {sym for _, sym in stale[:HEAVY_DAILY_CAP]}
        total = len(pending)
        _set_progress(done=0, total=total)
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            futs = {pool.submit(refresh_one, market, s,
                                refetch or s["symbol"] in missing, extra,
                                s["symbol"] in heavy_ok_set): s for s in pending}
            batch: list[str] = []
            for n, f in enumerate(as_completed(futs), 1):
                s = futs[f]
                try:
                    f.result()
                    batch.append(s["symbol"])
                except Exception:  # noqa: BLE001
                    errors += 1
                if len(batch) >= 25:
                    db.mark_fetched(market, batch)
                    batch = []
                if n % 25 == 0 or n == total:
                    _set_progress(done=n, total=total, message=f"{name_mk} 估值 {n}/{total}")
                    if progress:
                        progress(n, total)
            db.mark_fetched(market, batch)

    gc.collect()
    # ---------- 阶段 B ----------
    _set_progress(phase="base", message=f"{name_mk} 计算分位与均线…")
    sectors = providers.tv_sectors("china") if market == "CN" else {}
    fcf_map = db.load_fund_map(market, "fcf")
    rows: list[dict] = []
    for s in secs:
        try:
            r = compute_base(s, fx, sectors, fcf_map)
        except Exception:  # noqa: BLE001
            r = None
        if r:
            rows.append(r)
    pre = [r for r in rows if r["pre_pass"]]
    _set_progress(phase="bars", message=f"{name_mk} 数据充足 {len(pre)} 只，抓日线…",
                  done=0, total=len(pre))

    # ---------- 阶段 C ----------
    if pre:
        # ETF 的日线已在阶段 A 随序列一并抓存（_capture_bars，覆盖集含全部
        # ETF），阶段 C 再走网络重抓纯属重复且慢（小众 ETF 常退到 Yahoo/
        # Nasdaq 慢链路，曾把美股批拖住 20 分钟以上）：库里 bar 够数就跳过。
        def _need_fetch(r):
            bars = db.load_bars(market, r["symbol"], BAR_DAYS)
            if (r.get("sector") or "") == "ETF":
                return len(bars) < BAR_DAYS
            # 库里日线已追到估值序列的最新日就不用再走网络，
            # 靠这条把每批的实际抓取压到增量。
            return not (len(bars) >= 60
                        and str(bars[-1]["date"]) >= str(r["trade_date"]))
        todo = [r for r in pre if _need_fetch(r)]
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            futs = {pool.submit(fetch_bars, market, r["symbol"]): r for r in todo}
            for n, f in enumerate(as_completed(futs), 1):
                r = futs[f]
                try:
                    bars = f.result()
                    if bars:
                        db.save_bars(market, r["symbol"], bars)
                except Exception:  # noqa: BLE001
                    errors += 1
                if n % 20 == 0 or n == len(pre):
                    _set_progress(done=n, message=f"{name_mk} 日线 {n}/{len(pre)}")

    gc.collect()
    # ---------- 阶段 D ----------
    snap = providers.tv_snapshot(market) if market in ("HK", "US", "JP", "KR") else {}
    for r in rows:
        if not r["pre_pass"]:
            r["chg"] = r["amp30"] = r["amount_cny"] = None
            continue
        add_bar_metrics(r, fx)
        if snap:
            tv = snap.get(r["symbol"]) or {}
            for k in ("pe", "pb", "ps"):
                ref, mine = tv.get(k), r.get(k)
                if ref and mine is not None and (mine <= 0 or abs(mine / ref - 1) > 0.6):
                    r["confidence"] = "低"
                    break

    now = datetime.now().isoformat(timespec="seconds")
    for r in rows:
        r["run_id"] = run_id
        r["updated_at"] = now
    db.replace_market_results(market, rows)
    try:
        db.trim_series(market)
    except Exception:  # noqa: BLE001
        pass

    db.finish_run(run_id, "done", len(rows),
                  f"覆盖 {len(rows)}/{len(secs)}，数据充足 {len(pre)}，异常 {errors}")
    _set_progress(status="idle", phase="", message=f"{name_mk} 完成：覆盖 {len(rows)} 只")
    return {"market": market, "total": len(secs), "covered": len(rows),
            "pre": len(pre), "errors": errors}
