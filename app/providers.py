"""数据源适配层。

- A股            : 东方财富「估值分析」(PE_TTM / PB_MRQ / PS_TTM / 总市值 / 收盘价，日频三年)
- 港股 / 美股     : 百度股市通 (PE_TTM / 市净率 / 总市值，日频三年) + Yahoo 营业收入TTM 推算 PS
- 日股 / 韩股     : Yahoo 行情 + 财报复算 TTM（并用 TradingView 当前值做置信度校验）
- Universe       : 东财(A股) / TradingView screener(海外)
"""
from __future__ import annotations

import json
import math
import threading
import re
import time
from datetime import date, datetime, timedelta
from typing import Any

import pandas as pd
import requests

from .config import FX_FALLBACK, HTTP_TIMEOUT, MIN_MKT_CAP_CNY, USER_AGENT

HDRS = {
    "User-Agent": USER_AGENT,
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}
_tls = threading.local()


def _sess() -> requests.Session:
    """每线程独立 Session，避免共享连接池导致并发退化为串行。"""
    s = getattr(_tls, "s", None)
    if s is None:
        s = requests.Session()
        s.headers.update(HDRS)
        adapter = requests.adapters.HTTPAdapter(pool_connections=4, pool_maxsize=4, max_retries=0)
        s.mount("https://", adapter)
        s.mount("http://", adapter)
        _tls.s = s
    return s


def _get(url: str, params: dict | None = None, retries: int = 3, timeout: int = HTTP_TIMEOUT,
         referer: str | None = None) -> Any:
    headers = {"Referer": referer} if referer else None
    last: Exception | None = None
    for i in range(retries):
        try:
            r = _sess().get(url, params=params, headers=headers, timeout=timeout)
            r.raise_for_status()
            return r.json()
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(0.5 * (i + 1))
    raise last  # type: ignore[misc]


# ============================================================================
# 汇率
# ============================================================================
def get_fx() -> dict[str, float]:
    """1 单位外币 -> 人民币（Yahoo 直连行情）。"""
    fx = dict(FX_FALLBACK)
    for cur in ("USD", "HKD", "JPY", "KRW"):
        try:
            s = yahoo_chart(f"{cur}CNY=X", rng="5d")
            if len(s):
                fx[cur] = round(float(s.iloc[-1]), 8)
        except Exception:  # noqa: BLE001
            pass
    fx["CNY"] = 1.0
    return fx


# ============================================================================
# 东方财富 —— A股
# ============================================================================
EM_DC = "https://datacenter-web.eastmoney.com/api/data/v1/get"
EM_PUSH = "https://push2.eastmoney.com/api/qt"


def cn_latest_trade_date() -> str:
    j = _get(EM_DC, {
        "reportName": "RPT_VALUEANALYSIS_DET", "columns": "TRADE_DATE",
        "filter": "", "pageNumber": 1, "pageSize": 1,
        "sortColumns": "TRADE_DATE", "sortTypes": -1,
    }, retries=3, referer="https://data.eastmoney.com/")
    rows = ((j.get("result") or {}).get("data")) or []
    return pd.to_datetime(rows[0]["TRADE_DATE"]).strftime("%Y-%m-%d")


def cn_universe(min_cap_cny: float = MIN_MKT_CAP_CNY) -> list[dict]:
    """A股 universe（沪深京），按最新交易日总市值筛选，含当日估值。"""
    trade_date = cn_latest_trade_date()
    out: list[dict] = []
    page = 1
    while True:
        j = _get(EM_DC, {
            "reportName": "RPT_VALUEANALYSIS_DET",
            "columns": "SECURITY_CODE,SECURITY_NAME_ABBR,PE_TTM,PB_MRQ,PS_TTM,TOTAL_MARKET_CAP,CLOSE_PRICE",
            "filter": f"(TRADE_DATE='{trade_date}')",
            "pageNumber": page, "pageSize": 500,
            "sortColumns": "TOTAL_MARKET_CAP", "sortTypes": -1,
        }, retries=3, referer="https://data.eastmoney.com/")
        res = j.get("result") or {}
        rows = res.get("data") or []
        if not rows:
            break
        for d in rows:
            cap = d.get("TOTAL_MARKET_CAP")
            if not isinstance(cap, (int, float)) or cap < min_cap_cny:
                continue
            code = str(d.get("SECURITY_CODE") or "")
            if not code:
                continue
            out.append({
                "symbol": code,
                "name": d.get("SECURITY_NAME_ABBR") or code,
                "mktcap_cny": float(cap), "mktcap_local": float(cap),
                "currency": "CNY", "sector": "",
                "pe": d.get("PE_TTM"), "pb": d.get("PB_MRQ"), "ps": d.get("PS_TTM"),
            })
        if page >= (res.get("pages") or 1):
            break
        page += 1
    return out


def cn_valuation(symbol: str, page_size: int = 1000, days: int | None = None) -> pd.DataFrame:
    """A股逐日估值 -> DataFrame[date, close, pe, pb, ps, mktcap(元)]"""
    j = _get(EM_DC, {
        "reportName": "RPT_VALUEANALYSIS_DET",
        "columns": "TRADE_DATE,PE_TTM,PB_MRQ,PS_TTM,TOTAL_MARKET_CAP,CLOSE_PRICE",
        "filter": f'(SECURITY_CODE="{symbol}")',
        "pageNumber": 1, "pageSize": page_size,
        "sortColumns": "TRADE_DATE", "sortTypes": -1,
    }, retries=3, referer="https://data.eastmoney.com/")
    rows = ((j.get("result") or {}).get("data")) or []
    if not rows:
        return pd.DataFrame(columns=["date", "close", "pe", "pb", "ps", "mktcap"])
    df = pd.DataFrame(rows)
    out = pd.DataFrame({
        "date": pd.to_datetime(df["TRADE_DATE"]).dt.strftime("%Y-%m-%d"),
        "close": pd.to_numeric(df["CLOSE_PRICE"], errors="coerce"),
        "pe": pd.to_numeric(df["PE_TTM"], errors="coerce"),
        "pb": pd.to_numeric(df["PB_MRQ"], errors="coerce"),
        "ps": pd.to_numeric(df["PS_TTM"], errors="coerce"),
        "mktcap": pd.to_numeric(df["TOTAL_MARKET_CAP"], errors="coerce"),
    })
    out = out.sort_values("date").reset_index(drop=True)
    # 日常只留 3.1 年；五年回填传 days=2000 取全量（东财此报表历史可达 2016 年前后）
    cutoff = (date.today() - timedelta(days=days if days else int(365 * 3.1))).isoformat()
    return out[out["date"] >= cutoff].reset_index(drop=True)


# ============================================================================
# TradingView —— 海外 universe 与交叉校验快照
# ============================================================================
TV_MARKETS = {
    "HK": {"tv": "hongkong", "currency": "HKD"},
    "US": {"tv": "america", "currency": "USD"},
    "JP": {"tv": "japan", "currency": "JPY"},
    "KR": {"tv": "korea", "currency": "KRW"},
}
_TV_COLS = ["name", "description", "close", "market_cap_basic", "sector", "exchange", "type"]

_SECTOR_CN = {
    "Technology": "信息技术", "Technology Services": "科技服务", "Electronic Technology": "电子", "Finance": "金融",
    "Health Technology": "医疗科技", "Health Services": "医疗服务",
    "Consumer Non-Durables": "日常消费", "Consumer Durables": "可选消费",
    "Consumer Services": "消费服务", "Retail Trade": "零售",
    "Energy Minerals": "能源", "Non-Energy Minerals": "金属矿产",
    "Producer Manufacturing": "工业制造", "Industrial Services": "工业服务",
    "Transportation": "运输", "Utilities": "公用事业", "Communications": "通信",
    "Process Industries": "流程工业", "Distribution Services": "分销服务",
    "Commercial Services": "商业服务", "Miscellaneous": "其他",
}


def _cn_sector(sector: str) -> str:
    return _SECTOR_CN.get((sector or "").strip(), sector or "")


# 同一股票可能在多个交易所重复上市代码（如日本 TSE/NAG），保留主交易所
_PRIMARY_EXCH = {"JP": {"TSE", "JPX"}, "KR": {"KRX", "KOSPI"}, "US": {"NYSE", "NASDAQ", "AMEX", "NYSEARCA"},
                 "HK": {"HKEX"}}


def _tv_post(market: str, body: dict, timeout: int = 90) -> dict:
    conf = TV_MARKETS[market]
    r = _sess().post(
        f"https://scanner.tradingview.com/{conf['tv']}/scan", json=body,
        headers={"Content-Type": "application/json", "Referer": "https://www.tradingview.com/"},
        timeout=timeout,
    )
    r.raise_for_status()
    return r.json()


def tv_scan(market: str, min_cap_cny: float = MIN_MKT_CAP_CNY, fx: dict | None = None) -> list[dict]:
    fx = fx or get_fx()
    conf = TV_MARKETS[market]
    rate = fx.get(conf["currency"], 1.0)
    body = {
        "filter": [
            {"left": "market_cap_basic", "operation": "greater", "right": min_cap_cny / rate},
            # DR = 存托凭证（中概股等 ADR 在 TradingView 归为 dr），与普通股一并纳入
            {"left": "type", "operation": "in_range", "right": ["stock", "dr"]},
        ],
        "columns": _TV_COLS,
        "sort": {"sortBy": "market_cap_basic", "sortOrder": "desc"},
        "range": [0, 12000],
    }
    payload = _tv_post(market, body, timeout=60)
    rows: list[dict] = []
    seen: dict[str, dict] = {}
    primary = _PRIMARY_EXCH.get(market, set())
    for item in payload.get("data", []):
        sym = item["s"]
        rec = dict(zip(_TV_COLS, item.get("d") or []))
        ticker = str(rec.get("name") or "").strip()
        if not ticker:
            continue
        desc = rec.get("description") or ticker
        # 港股人民币柜台(SZ 808xx)与优先股、韩股优先股等非普通股剔除
        if market == "HK" and len(ticker) == 5 and ticker.startswith("8"):
            continue
        if re.search(r"\bPfd\b|Preferred|优先股|Non-Voting", desc, re.I):
            continue
        exch = sym.split(":")[0]
        # ADR 只保留主板/主要交易所，过滤 OTC 场外存托凭证
        if str(rec.get("type") or "") == "dr" and exch not in primary:
            continue
        cap = rec.get("market_cap_basic") or 0
        row = {
            "tv_symbol": sym, "exchange": exch, "symbol": ticker,
            "name": rec.get("description") or ticker,
            "close": rec.get("close"),
            "mktcap_local": cap, "mktcap_cny": cap * rate,
            "currency": conf["currency"], "sector": _cn_sector(rec.get("sector") or ""),
        }
        old = seen.get(ticker)
        if old is None or (exch in primary and old["exchange"] not in primary):
            seen[ticker] = row
    rows = list(seen.values())
    rows.sort(key=lambda x: -(x["mktcap_local"] or 0))
    return rows


def tv_snapshot(market: str) -> dict[str, dict]:
    """ticker -> 当前 PE/PB/PS（校验复算精度用）。"""
    if market not in TV_MARKETS:
        return {}
    try:
        payload = _tv_post(market, {
            "filter": [{"left": "type", "operation": "in_range", "right": ["stock", "dr"]}],
            "columns": ["name", "price_earnings_ttm", "price_book_ratio", "price_sales_ratio"],
            "range": [0, 20000],
        }, timeout=120)
        out = {}
        for item in payload.get("data", []):
            d = dict(zip(["name", "pe", "pb", "ps"], item.get("d") or []))
            if d.get("name"):
                out[str(d["name"]).strip()] = d
        return out
    except Exception:  # noqa: BLE001
        return {}


# ============================================================================
# ETF universe —— 名单与规模（AUM）
# 名单与规模主源 TradingView scanner（subtype=etf，aum 列即基金净资产，
# 2026-11-30 实测 SPY/VOO/1306/2800/069500 均与公开规模吻合）。
# TV 缺口：韩股新上市单一个股 ETF 等用 Naver 시가총액 补；A股约半数无 aum，
# 成交活跃的缺口用天天基金 pingzhongdata 的期末净资产补。
# 规模变动慢，engine 侧按周刷新（kv etf_uni_at_v2），不进每日跑批。
# ============================================================================
_ETF_TV = {"CN": ("china", "CNY"), "HK": ("hongkong", "HKD"), "US": ("america", "USD"),
           "JP": ("japan", "JPY"), "KR": ("korea", "KRW")}
# ETF 入池门槛：定为规模 200 亿（与其筛选参数下限一致），
# 不套用股票数据池的 100 亿门槛。
ETF_MIN_CNY = 200e8
_ETF_COLS = ["name", "description", "close", "aum", "Value.Traded", "exchange", "subtype"]


def tv_etf_scan(market: str, fx: dict | None = None) -> list[dict]:
    """全市场 ETF 名单（subtype=etf）。aum 缺失的行保留（mktcap 为 None），
    由 etf_universe 按市场补缺口；这里只做交易所去重与港股人民币柜台剔除。"""
    fx = fx or get_fx()
    tv_name, cur = _ETF_TV[market]
    rate = fx.get(cur, 1.0)
    body = {
        "filter": [{"left": "subtype", "operation": "in_range", "right": ["etf"]}],
        "columns": _ETF_COLS,
        "sort": {"sortBy": "aum", "sortOrder": "desc"},
        "range": [0, 15000],
    }
    r = _sess().post(
        f"https://scanner.tradingview.com/{tv_name}/scan", json=body,
        headers={"Content-Type": "application/json", "Referer": "https://www.tradingview.com/"},
        timeout=90,
    )
    r.raise_for_status()
    payload = r.json()
    primary = _PRIMARY_EXCH.get(market, set())
    seen: dict[str, dict] = {}
    for item in payload.get("data", []):
        rec = dict(zip(_ETF_COLS, item.get("d") or []))
        ticker = str(rec.get("name") or "").strip()
        if not ticker:
            continue
        if market == "HK" and len(ticker) == 5 and ticker.startswith("8"):
            continue  # 港股人民币柜台与 HKD 柜台是同一只基金
        if market == "CN" and not ticker.isdigit():
            continue
        aum = rec.get("aum")
        exch = item["s"].split(":")[0]
        traded = float(rec.get("Value.Traded") or 0)
        row = {
            "symbol": ticker,
            "name": rec.get("description") or ticker,
            "mktcap_local": float(aum) if aum else None,
            "mktcap_cny": float(aum) * rate if aum else None,
            "currency": cur, "sector": "ETF", "exchange": exch,
            "_traded": traded, "_traded_cny": traded * rate,
        }
        old = seen.get(ticker)
        if old is None:
            seen[ticker] = row
        elif exch in primary and old["exchange"] not in primary:
            seen[ticker] = row
        elif (row["mktcap_cny"] or 0) > (old["mktcap_cny"] or 0):
            seen[ticker] = row
    return list(seen.values())


def kr_etf_aum() -> dict[str, float]:
    """Naver 全量韩股 ETF：itemcode -> 순자산 近似（시가총액，单位 억원）。"""
    try:
        j = _get("https://finance.naver.com/api/sise/etfItemList.nhn", retries=2, timeout=30)
        items = ((j.get("result") or {}).get("etfItemList")) or []
        return {str(i["itemcode"]): float(i["marketSum"]) * 1e8
                for i in items if i.get("itemcode") and i.get("marketSum")}
    except Exception:  # noqa: BLE001
        return {}


def cn_etf_scale(symbol: str) -> float | None:
    """天天基金 pingzhongdata 的期末净资产（最新一期，亿元 -> 元）。季度数据，
    只用来补 TV 无 aum 的 A股 ETF 缺口。"""
    try:
        r = _sess().get(
            f"https://fund.eastmoney.com/pingzhongdata/{symbol}.js",
            headers={"Referer": f"https://fund.eastmoney.com/{symbol}.html"},
            timeout=20,
        )
        m = re.search(r"Data_fluctuationScale\s*=\s*(\{.*?\});", r.text, re.S)
        if not m:
            return None
        series = (json.loads(m.group(1)) or {}).get("series") or []
        if not series:
            return None
        last = series[-1]
        y = last.get("y") if isinstance(last, dict) else None
        if y is None and isinstance(last, dict):
            data = last.get("data") or []
            y = data[-1] if data else None
        return float(y) * 1e8 if y else None
    except Exception:  # noqa: BLE001
        return None


def etf_universe(market: str, fx: dict | None = None) -> list[dict]:
    """单市场 ETF 池：规模（AUM）>= 200 亿（ ETF 入池门槛）。"""
    fx = fx or get_fx()
    rows = tv_etf_scan(market, fx)
    if market == "KR":
        naver = kr_etf_aum()
        rate = fx.get("KRW", 0.005)
        for r in rows:
            if not r["mktcap_cny"] and r["symbol"] in naver:
                r["mktcap_local"] = naver[r["symbol"]]
                r["mktcap_cny"] = naver[r["symbol"]] * rate
    if market == "CN":
        cands = [r for r in rows if not r["mktcap_cny"] and r["_traded"] >= 2e8]
        cands.sort(key=lambda r: -r["_traded"])
        cands = cands[:200]
        if cands:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=8) as pool:
                scales = list(pool.map(lambda r: cn_etf_scale(r["symbol"]), cands))
            for r, sc in zip(cands, scales):
                if sc:
                    r["mktcap_local"] = sc
                    r["mktcap_cny"] = sc
    out = []
    for r in rows:
        if r["mktcap_cny"] and r["mktcap_cny"] >= ETF_MIN_CNY:
            out.append(r)
    out.sort(key=lambda x: -(x["mktcap_cny"] or 0))
    return out


def etf_universe_all(fx: dict | None = None) -> dict[str, list[dict]]:
    """五市场 ETF 池 + 跨市场去重。同一只基金在多个市场挂牌时（东京/香港
    上市的 SPY、QQQ 等），TV 给每个挂牌地都标母基金的全球规模，只有主
    上市地（成交额显著占优）保留，其余挂牌地剔除，避免规模虚增入池。"""
    fx = fx or get_fx()
    by_market: dict[str, list[dict]] = {}
    for m in ("CN", "HK", "US", "JP", "KR"):
        try:
            by_market[m] = etf_universe(m, fx)
        except Exception:  # noqa: BLE001
            by_market[m] = []
    by_name: dict[str, list[tuple[str, dict]]] = {}
    for m, rows in by_market.items():
        for r in rows:
            by_name.setdefault(str(r["name"]).strip().lower(), []).append((m, r))
    drop: set[tuple[str, str]] = set()
    for members in by_name.values():
        if len(members) < 2:
            continue
        # 同名基金按规模聚类（跨市场快照的规模差在 3% 内视为同一只）
        members.sort(key=lambda mr: -(mr[1]["mktcap_cny"] or 0))
        clusters: list[list[tuple[str, dict]]] = []
        for mr in members:
            for cl in clusters:
                if (mr[1]["mktcap_cny"] or 0) >= 0.97 * (cl[0][1]["mktcap_cny"] or 0):
                    cl.append(mr)
                    break
            else:
                clusters.append([mr])
        for cl in clusters:
            if len(cl) < 2:
                continue
            cl.sort(key=lambda mr: -(mr[1].get("_traded_cny") or 0))
            top_traded = cl[0][1].get("_traded_cny") or 0
            for m, r in cl[1:]:
                if top_traded >= 5 * max(r.get("_traded_cny") or 0, 1):
                    drop.add((m, r["symbol"]))
    out: dict[str, list[dict]] = {}
    for m, rows in by_market.items():
        kept = []
        for r in rows:
            if (m, r["symbol"]) in drop:
                continue
            kept.append({k: r[k] for k in
                         ("symbol", "name", "mktcap_local", "mktcap_cny", "currency", "sector")})
        out[m] = kept
    return out


# ============================================================================
# 百度股市通 —— 港股 / 美股 估值序列
# ============================================================================
class NoDataError(Exception):
    """数据源明确表示没有这只股票的数据，不应重试。"""


_BD_URL = {"CN": "https://gushitong.baidu.com/opendata", "HK": "https://finance.baidu.com/opendata",
           "US": "https://finance.baidu.com/opendata"}
_BD_MARKET = {"CN": "ab", "HK": "hk", "US": "us"}


def baidu_series(market: str, code: str, indicator: str, period: str = "近三年") -> pd.Series:
    """返回以日期字符串为索引的数值序列。"""
    params = {
        "openapi": "1", "dspName": "iphone", "tn": "tangram", "client": "app",
        "query": indicator, "code": code, "word": "", "resource_id": "51171",
        "market": _BD_MARKET[market], "tag": indicator, "chart_select": period,
        "industry_select": "", "skip_industry": "1", "finClientType": "pc",
    }
    last: Exception | None = None
    for i in range(3):
        try:
            j = _sess().get(_BD_URL[market], params=params,
                             headers={"Referer": "https://gushitong.baidu.com/"}, timeout=15).json()
            res = j.get("Result")
            if not res:  # 明确无数据：不重试
                raise NoDataError(f"{market} {code} {indicator}")
            try:
                body = res[0]["DisplayData"]["resultData"]["tplData"]["result"]["chartInfo"][0]["body"]
                s = pd.Series({str(r[0]): float(r[1]) for r in body if r[1] is not None},
                              dtype="float64")
            except (KeyError, IndexError, TypeError) as e:
                raise NoDataError(f"{market} {code} {indicator}") from e
            if len(s) >= 20:
                return s.sort_index()
            raise NoDataError(f"{market} {code} {indicator} short")
        except NoDataError:
            raise
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(0.4 * (i + 1))
    raise last  # type: ignore[misc]


def baidu_valuation(market: str, code: str, period: str = "近三年") -> pd.DataFrame:
    """-> DataFrame[date, pe, pb, mktcap_local]（mktcap 单位：元/港币/美元）"""
    pe = baidu_series(market, code, "市盈率(TTM)", period)
    pb = baidu_series(market, code, "市净率", period)
    mc = baidu_series(market, code, "总市值", period)
    df = pd.DataFrame({"pe": pe, "pb": pb, "mktcap": mc * 1e8})  # 百度单位为「亿」
    df.index.name = "date"
    df = df.sort_index()
    df[["pe", "pb", "mktcap"]] = df[["pe", "pb", "mktcap"]].ffill()
    return df.reset_index()


# ============================================================================
# Yahoo Finance —— 行情 + 财报（直连原始接口，绕开 yfinance 的 crumb 限流）
# ============================================================================
_YH = "https://query1.finance.yahoo.com"

_YH_TYPES = {
    "rev": ("annualTotalRevenue", "quarterlyTotalRevenue"),
    "ni": ("annualNetIncome", "quarterlyNetIncome"),
    "eq": ("annualStockholdersEquity", "quarterlyStockholdersEquity"),
    "shares": ("annualOrdinarySharesNumber", "quarterlyOrdinarySharesNumber"),
    "eps": ("annualDilutedEPS", "quarterlyDilutedEPS"),
    "fcf": ("annualFreeCashFlow", "quarterlyFreeCashFlow"),
}


def yahoo_chart(symbol: str, rng: str = "3y") -> pd.Series:
    """日线收盘价。"""
    j = _get(f"{_YH}/v8/finance/chart/{symbol}", {"range": rng, "interval": "1d"}, retries=3)
    res = (j.get("chart") or {}).get("result") or []
    if not res:
        return pd.Series(dtype=float)
    r = res[0]
    ts = r.get("timestamp") or []
    quote = ((r.get("indicators") or {}).get("quote") or [{}])[0]
    closes = quote.get("close") or []
    n = min(len(ts), len(closes))
    if n == 0:
        return pd.Series(dtype=float)
    idx = pd.to_datetime(ts[:n], unit="s").normalize()
    return pd.Series(closes[:n], index=idx, dtype="float64").dropna()


def yahoo_fundamentals(symbol: str) -> dict:
    """年报 + 季报时间线。返回 {'annual': {date: {...}}, 'quarter': {date: {...}}}"""
    all_types = [t for pair in _YH_TYPES.values() for t in pair]
    j = _get(f"{_YH}/ws/fundamentals-timeseries/v1/finance/timeseries/{symbol}", {
        "symbol": symbol, "type": ",".join(all_types),
        "period1": 1451606400, "period2": int(time.time()) + 86400 * 7,
        "merge": "false", "padTimeSeries": "false",
    }, retries=3, timeout=30)
    res = (j.get("timeseries") or {}).get("result") or []
    by_type: dict[str, list] = {}
    for item in res:
        typ = (item.get("meta") or {}).get("type", [None])[0]
        if not typ:
            continue
        key = next((k for k in item if k not in ("meta", "timestamp")), None)
        if not key:
            continue
        by_type[typ] = item[key] or []

    annual: dict[str, dict] = {}
    quarter: dict[str, dict] = {}
    for field, (a_type, q_type) in _YH_TYPES.items():
        for tgt, typ in ((annual, a_type), (quarter, q_type)):
            for v in by_type.get(typ, []):
                d = v.get("asOfDate")
                raw = (v.get("reportedValue") or {}).get("raw")
                if d and raw is not None:
                    tgt.setdefault(d, {})[field] = float(raw)
    return {"annual": annual, "quarter": quarter}


# 评分用的完整年报字段（Yahoo annual）。顺序即回退优先级，先到先得。
_YH_FIN_TYPES: list[tuple[str, str]] = [
    ("rev", "TotalRevenue"),
    ("cost", "CostOfRevenue"),
    ("gross", "GrossProfit"),
    ("op_income", "OperatingIncome"),
    ("ebitda", "EBITDA"),
    ("net_income", "NetIncome"),
    ("net_income_common", "NetIncomeCommonStockholders"),
    ("eps_diluted", "DilutedEPS"),
    ("eps_basic", "BasicEPS"),
    ("shares_diluted", "DilutedAverageShares"),
    ("shares_basic", "BasicAverageShares"),
    ("shares", "OrdinarySharesNumber"),
    ("assets", "TotalAssets"),
    ("current_assets", "CurrentAssets"),
    ("current_liabilities", "CurrentLiabilities"),
    ("inventory", "Inventory"),
    ("receivables", "AccountsReceivable"),
    ("cash", "CashAndCashEquivalents"),
    ("cash_sti", "CashCashEquivalentsAndShortTermInvestments"),
    ("total_debt", "TotalDebt"),
    ("long_term_debt", "LongTermDebt"),
    ("current_debt", "CurrentDebt"),
    ("current_debt_lease", "CurrentDebtAndCapitalLeaseObligation"),
    ("net_debt", "NetDebt"),
    ("equity", "StockholdersEquity"),
    ("minority", "MinorityInterest"),
    ("liabilities", "TotalLiabilitiesNetMinorityInterest"),
    ("goodwill", "Goodwill"),
    ("intangibles", "GoodwillAndIntangibleAssets"),
    ("ocf", "OperatingCashFlow"),
    ("capex", "CapitalExpenditure"),
    ("fcf", "FreeCashFlow"),
    ("interest", "InterestExpense"),
    ("pretax", "PretaxIncome"),
    ("tax", "TaxProvision"),
    ("rnd", "ResearchAndDevelopment"),
    ("dividends", "CashDividendsPaid"),
    ("buyback", "RepurchaseOfCapitalStock"),
    ("ppe", "NetPPE"),
    ("depreciation", "ReconciledDepreciation"),
    ("depreciation2", "DepreciationAndAmortization"),
]


def yahoo_full_financials(symbol: str) -> dict:
    """评分专用：一次抓取全部年报字段。

    返回 {'symbol':.., 'annual': {date: {short_field: value}}, 'fetched_at': iso}
    只使用年报口径，不混用季报；窗口通常为最近 4 个会计年度。
    """
    types = ",".join("annual" + yt for _, yt in _YH_FIN_TYPES)
    j = _get(f"{_YH}/ws/fundamentals-timeseries/v1/finance/timeseries/{symbol}", {
        "symbol": symbol, "type": types,
        "period1": 1451606400, "period2": int(time.time()) + 86400 * 7,
        "merge": "false", "padTimeSeries": "false",
    }, retries=3, timeout=40)
    res = (j.get("timeseries") or {}).get("result") or []
    by_type: dict[str, list] = {}
    for item in res:
        typ = (item.get("meta") or {}).get("type", [None])[0]
        if not typ:
            continue
        key = next((k for k in item if k not in ("meta", "timestamp")), None)
        if not key:
            continue
        by_type[typ] = item[key] or []

    annual: dict[str, dict] = {}
    for short, yt in _YH_FIN_TYPES:
        if short == "depreciation2":
            continue
        for v in by_type.get("annual" + yt, []):
            d = v.get("asOfDate")
            raw = (v.get("reportedValue") or {}).get("raw")
            if d and raw is not None:
                annual.setdefault(d, {}).setdefault(short, float(raw))
    # 折旧回退
    for v in by_type.get("annualDepreciationAndAmortization", []):
        d = v.get("asOfDate")
        raw = (v.get("reportedValue") or {}).get("raw")
        if d and raw is not None:
            annual.setdefault(d, {}).setdefault("depreciation", float(raw))
    if not annual:
        raise RuntimeError(f"Yahoo 未返回 {symbol} 的年报数据")
    return {
        "symbol": symbol,
        "annual": annual,
        "fetched_at": datetime.now().isoformat(timespec="seconds"),
        "source": "Yahoo Finance fundamentals-timeseries",
    }


def yahoo_timeline(symbol: str) -> tuple[pd.Series, pd.DataFrame]:
    """返回 (收盘价序列, TTM 基本面时间线[rev,ni,eq,shares])。"""
    close = yahoo_chart(symbol)
    fund = yahoo_fundamentals(symbol)
    annual, quarter = fund["annual"], fund["quarter"]

    # 单季 -> TTM（4 季滚动）
    qdates = sorted(quarter)
    qttm: dict[str, dict] = {}
    for i in range(3, len(qdates)):
        span = (pd.Timestamp(qdates[i]) - pd.Timestamp(qdates[i - 3])).days
        if not (200 <= span <= 430):
            continue
        rec = {}
        for key in ("rev", "ni"):
            vals = [quarter[x].get(key) for x in qdates[i - 3: i + 1]]
            if all(v is not None for v in vals):
                rec[key] = float(sum(vals))  # type: ignore[arg-type]
        if rec:
            qttm[qdates[i]] = rec

    dates = sorted(set(annual) | set(quarter) | set(qttm))
    rows, cur = [], {}
    for d in dates:
        rec = dict(cur)
        for src in (annual.get(d, {}), quarter.get(d, {})):
            for k in ("eq", "shares"):
                if k in src:
                    rec[k] = src[k]
        a = annual.get(d, {})
        if "rev" in a and "ni" in a:
            rec["rev"], rec["ni"] = a["rev"], a["ni"]
        elif d in qttm:
            for k in ("rev", "ni"):
                if k in qttm[d]:
                    rec[k] = qttm[d][k]
        cur = rec
        rows.append((d, rec.get("rev"), rec.get("ni"), rec.get("eq"), rec.get("shares")))

    tl = pd.DataFrame(rows, columns=["date", "rev", "ni", "eq", "shares"])
    if tl.empty:
        return close, tl
    tl["date"] = pd.to_datetime(tl["date"])
    return close, tl.set_index("date").sort_index()


def _align(close: pd.Series, tl: pd.DataFrame) -> pd.DataFrame:
    idx = close.index
    out = pd.DataFrame(index=idx)
    if tl is None or tl.empty:
        for c in ("rev", "ni", "eq", "shares"):
            out[c] = float("nan")
        return out
    for col in ("rev", "ni", "eq", "shares"):
        s = tl[col].dropna() if col in tl.columns else pd.Series(dtype=float)
        out[col] = s.reindex(s.index.union(idx)).ffill().reindex(idx) if len(s) else float("nan")
    return out


def _ratio(num: pd.Series, den: pd.Series) -> pd.Series:
    return (num / den).replace([math.inf, -math.inf], float("nan"))


def yahoo_valuation(symbol: str) -> tuple[pd.DataFrame, dict]:
    """由行情 + 财报复算逐日 PE/PB/PS。"""
    close = yahoo_chart(symbol)
    if close.empty:
        return pd.DataFrame(columns=["date", "close", "pe", "pb", "ps", "mktcap"]), {"error": "no price"}
    _, tl = yahoo_timeline(symbol)
    fund = _align(close, tl)
    sh = fund["shares"]
    pe = _ratio(close * sh, fund["ni"])
    pb = _ratio(close * sh, fund["eq"])
    ps = _ratio(close * sh, fund["rev"])
    df = pd.DataFrame({
        "date": close.index.strftime("%Y-%m-%d"),
        "close": close.values, "pe": pe.values, "pb": pb.values,
        "ps": ps.values, "mktcap": (close * sh).values,
    }).reset_index(drop=True)
    return df, {}


def yahoo_revenue(symbol: str) -> tuple[pd.Series, pd.Series]:
    """收盘价 + 营业收入TTM 序列（港股/美股推导 PS 用）。"""
    close = yahoo_chart(symbol)
    if close.empty:
        return pd.Series(dtype=float), pd.Series(dtype=float)
    _, tl = yahoo_timeline(symbol)
    if tl is None or tl.empty or "rev" not in tl.columns:
        return close, pd.Series(dtype=float)
    s = tl["rev"].dropna()
    if not len(s):
        return close, pd.Series(dtype=float)
    rev = s.reindex(s.index.union(close.index)).ffill().reindex(close.index)
    return close, rev


# ============================================================================
# 东方财富 —— 港股/美股 K线 与 营业收入TTM
# ============================================================================
def _em_secid(market: str, code: str) -> list[str]:
    if market == "HK":
        return [f"116.{code.zfill(5)}"]
    return [f"105.{code}", f"105.{code.replace('.', '_')}", f"105.{code.replace('.', '-')}"]


def em_kline(market: str, code: str, limit: int = 800) -> tuple[pd.Series, str]:
    """东财日线收盘价（前复权）+ 中文名称。"""
    for secid in _em_secid(market, code):
        try:
            j = _get("https://push2his.eastmoney.com/api/qt/stock/kline/get", {
                "secid": secid, "fields1": "f1,f2,f3", "fields2": "f51,f53",
                "klt": "101", "fqt": "1", "end": "20500101", "lmt": str(limit),
            }, retries=2, referer="https://quote.eastmoney.com/")
        except Exception:  # noqa: BLE001
            continue
        d = j.get("data") or {}
        klines = d.get("klines") or []
        if not klines:
            continue
        rows = [k.split(",") for k in klines]
        s = pd.Series({r[0]: float(r[1]) for r in rows if len(r) >= 2})
        s.index = pd.to_datetime(s.index)
        return s.sort_index(), (d.get("name") or "")
    return pd.Series(dtype=float), ""


_EM_REV_CODES = {"US": "004001001", "HK": "004001001"}
_EM_REV_NAMES = ("主营收入", "营业总收入", "营业额", "营业收入", "总营收")


def cn_fcf_annual(years: tuple[str, ...] = ("2025-12-31", "2024-12-31", "2023-12-31")) -> dict:
    """A股最新年报自由现金流 = 经营活动现金流净额 - 购建长期资产支付的现金。"""
    base = "https://datacenter-web.eastmoney.com/api/data/v1/get"
    out: dict[str, dict] = {}
    for d in years:
        page = 1
        while page <= 20:
            try:
                j = _get(base, {
                    "reportName": "RPT_DMSK_FN_CASHFLOW", "source": "WEB", "client": "WEB",
                    "columns": "ALL", "filter": f"(REPORT_DATE='{d}')",
                    "pageNumber": page, "pageSize": 500, "sortColumns": "SECURITY_CODE",
                }, retries=2, timeout=30)
            except Exception:  # noqa: BLE001
                break
            res = j.get("result") or {}
            data = res.get("data") or []
            if not data:
                break
            for r in data:
                code = str(r.get("SECURITY_CODE") or "")
                if not code or code in out:
                    continue
                nc = r.get("NETCASH_OPERATE")
                if nc is None:
                    continue
                cx = r.get("CONSTRUCT_LONG_ASSET") or 0.0
                out[code] = {"fcf": float(nc) - float(cx),
                             "date": str(r.get("REPORT_DATE") or d)[:10]}
            pages = res.get("pages") or 1
            if page >= pages:
                break
            page += 1
    return out


def em_revenue_ttm(market: str, code: str) -> tuple[pd.Series, str]:
    """东财财报推算营业收入 TTM 序列，并返回中文简称。"""
    import akshare as ak
    empty = (pd.Series(dtype=float), "")

    df = None
    keycol, datecol = "项目名称", "报告期"
    if market == "US":
        for cand in (code, code.replace(".", "_"), code.replace(".", "-")):
            try:
                d = ak.stock_financial_us_report_em(symbol=cand, indicator="综合损益表", period="单季报")
                if d is not None and not d.empty:
                    df = d
                    break
            except Exception:  # noqa: BLE001
                continue
    else:
        try:
            df = ak.stock_financial_hk_report_em(symbol=code.zfill(5), indicator="利润表", period="报告期")
        except Exception:  # noqa: BLE001
            df = None
    if df is None or df.empty:
        return empty
    cn_name = ""
    if "股票简称" in df.columns and len(df):
        try:
            cn_name = str(df["股票简称"].iloc[0] or "")
        except Exception:  # noqa: BLE001
            cn_name = ""

    code_col = "项目代码" if "项目代码" in df.columns else None
    sub = df[df[keycol].astype(str).isin(_EM_REV_NAMES)]
    if sub.empty and code_col:
        sub = df[df[code_col].astype(str) == _EM_REV_CODES.get(market, "")]
    if sub.empty:
        return (pd.Series(dtype=float), cn_name)

    sub = sub.copy()
    sub["d"] = pd.to_datetime(sub[datecol])
    sub = sub.dropna(subset=["d"]).sort_values("d")
    sub = sub.drop_duplicates("d", keep="first")
    cum = {r["d"]: float(r["金额"]) for _, r in sub.iterrows() if pd.notna(r["金额"])}
    if not cum:
        return (pd.Series(dtype=float), cn_name)

    out: dict[pd.Timestamp, float] = {}
    if market == "US":
        dates = sorted(cum)
        for i in range(3, len(dates)):
            span = (dates[i] - dates[i - 3]).days
            if 200 <= span <= 430:
                out[dates[i]] = sum(cum[x] for x in dates[i - 3: i + 1])
    else:
        # 港股为累计口径：TTM = 本期累计 + 上年年报 - 上年同期累计
        fy = set()
        if "财年截止日" in sub.columns:
            for r in sub.drop_duplicates("d").itertuples():
                raw = str(getattr(r, "财年截止日") or "")
                d = r.d
                try:
                    m, dd = raw.split("-")
                    mmdd = f"{int(m):02d}-{int(dd):02d}"
                except Exception:  # noqa: BLE001
                    mmdd = ""
                if mmdd and f"{d.month:02d}-{d.day:02d}" == mmdd:
                    fy.add(d)
        dates = sorted(cum)
        for d in dates:
            if d in fy:
                out[d] = cum[d]
                continue
            prev_fy = max((x for x in fy if x < d), default=None)
            same_last = next((x for x in dates if x.year == d.year - 1
                              and x.month == d.month and x.day == d.day), None)
            if prev_fy and same_last:
                out[d] = cum[d] + cum[prev_fy] - cum[same_last]
    if not out:
        return (pd.Series(dtype=float), cn_name)
    return (pd.Series(out).sort_index(), cn_name)


def nasdaq_chart(ticker: str, days: int = 1100) -> pd.Series:
    """纳斯达克官方历史收盘价（美股兜底/主用）。"""
    from datetime import date, timedelta
    end = date.today()
    start = end - timedelta(days=days)
    try:
        j = _get(f"https://api.nasdaq.com/api/quote/{ticker}/historical", {
            "assetclass": "stocks", "fromdate": start.isoformat(),
            "todate": end.isoformat(), "limit": 9999,
        }, retries=2, timeout=30)
    except Exception:  # noqa: BLE001
        return pd.Series(dtype=float)
    rows = (((j or {}).get("data") or {}).get("tradesTable") or {}).get("rows") or []
    if not rows:
        return pd.Series(dtype=float)
    vals = {}
    for r in rows:
        try:
            d = pd.to_datetime(r["date"], format="%m/%d/%Y")
            vals[d] = float(str(r["close"]).replace("$", "").replace(",", ""))
        except Exception:  # noqa: BLE001
            continue
    if not vals:
        return pd.Series(dtype=float)
    return pd.Series(vals).sort_index()


def tv_sectors(market: str = "china") -> dict[str, str]:
    """一次拿到全市场 代码->行业 映射（A股补行业用）。"""
    try:
        r = _sess().post(
            f"https://scanner.tradingview.com/{market}/scan",
            json={"filter": [{"left": "type", "operation": "equal", "right": "stock"}],
                  "columns": ["name", "sector"], "range": [0, 8000]},
            headers={"Content-Type": "application/json", "Referer": "https://www.tradingview.com/"},
            timeout=90,
        )
        out = {}
        for item in (r.json().get("data") or []):
            d = dict(zip(["name", "sector"], item.get("d") or []))
            if d.get("name"):
                out[str(d["name"]).strip()] = _cn_sector(d.get("sector") or "")
        return out
    except Exception:  # noqa: BLE001
        return {}


# ============================================================================
# 日线 OHLCV（振幅/涨跌幅/成交额用）
# ============================================================================
def _tx_code(market: str, symbol: str) -> str:
    if market == "CN":
        s = symbol
        if s.startswith(("6", "9")):
            return "sh" + s
        if s.startswith(("0", "3", "1")):
            return "sz" + s
        if s.startswith(("4", "8")):
            return "bj" + s
        return "sh" + s
    if market == "HK":
        return "hk" + symbol.zfill(5)
    if market == "US":
        return "us" + symbol.replace(".", "")
    if market == "JP":
        return "jp" + symbol
    return "kr" + symbol


def tencent_bars(market: str, symbol: str, days: int = 90) -> pd.DataFrame:
    """腾讯日线（A股/港股有效，含复权）。返回 date,open,high,low,close,volume（股）"""
    code = _tx_code(market, symbol)
    try:
        j = _get("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get",
                 {"param": f"{code},day,,,{days},qfq"}, retries=1, timeout=12)
    except Exception:  # noqa: BLE001
        return pd.DataFrame()
    node = ((j.get("data") or {}).get(code) or {})
    klines = node.get("qfqday") or node.get("day") or []
    rows = []
    for r in klines:
        try:
            d, o, c, h, l, v = r[0], float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])
        except Exception:  # noqa: BLE001
            continue
        if market == "CN":
            v *= 100.0  # 手 -> 股
        rows.append((d, o, h, l, c, v))
    if not rows:
        return pd.DataFrame()
    return pd.DataFrame(rows, columns=["date", "open", "high", "low", "close", "volume"])


# ---------- 比特币清算热力图（估算模型，非 CoinGlass 官方数据） ----------
# 思路：把每根 K 线的成交视为新开仓，按杠杆梯队 (5/10/25/50/100x) 推算多/空清算价，
# 强度随时间衰减，价格真正触及清算价后该仓位消失。数据源为币安现货 K 线（量价）。
_LIQ_RANGES = {
    "24h": ("15m", 96, 0.08, 240),
    "48h": ("15m", 192, 0.09, 240),
    "1w": ("1h", 168, 0.12, 900),
    "1M": ("4h", 180, 0.16, 1800),
    "3M": ("12h", 180, 0.22, 1800),
}
_LIQ_TIERS = [(10, 0.30), (25, 0.30), (50, 0.22), (100, 0.18)]
_liq_cache: dict = {}


def _liq_klines(interval: str, limit: int):
    """热力图数据源：币安合约 K 线（带成交额 quote）；取不到时退现货（成交额=量×价）。"""
    try:
        j = _get("https://fapi.binance.com/fapi/v1/klines",
                 {"symbol": "BTCUSDT", "interval": interval, "limit": limit},
                 retries=2, timeout=15)
        rows = []
        fmt = "%Y-%m-%d" if interval.endswith("d") else "%Y-%m-%d %H:%M"
        for k in j or []:
            try:
                ts = pd.to_datetime(int(k[0]), unit="ms", utc=True)
                if not interval.endswith("d"):
                    ts = ts.tz_convert("Asia/Tokyo")
                rows.append((ts.strftime(fmt), float(k[1]), float(k[2]), float(k[3]),
                             float(k[4]), float(k[5]), float(k[7])))
            except Exception:  # noqa: BLE001
                continue
        if len(rows) >= 10:
            return pd.DataFrame(rows, columns=["date", "open", "high", "low",
                                               "close", "volume", "quote"])
    except Exception:  # noqa: BLE001
        pass
    df = binance_klines("BTCUSDT", interval, limit)
    if df is not None and not df.empty:
        df = df.copy()
        df["quote"] = df["volume"].astype(float) * df["close"].astype(float)
    return df


def btc_liq_heatmap(range_key: str = "24h") -> dict:
    import math
    import time as _time
    interval, limit, pad, ttl = _LIQ_RANGES.get(range_key) or _LIQ_RANGES["24h"]
    now = _time.time()
    hit = _liq_cache.get(range_key)
    if hit and now - hit[0] < ttl:
        return hit[1]
    df = _liq_klines(interval, limit)
    if df is None or df.empty or len(df) < 10:
        return {"error": "no data"}
    o = df["open"].astype(float).tolist()
    h = df["high"].astype(float).tolist()
    lw = df["low"].astype(float).tolist()
    c = df["close"].astype(float).tolist()
    v = df["volume"].astype(float).tolist()
    quote = df["quote"].astype(float).tolist() if "quote" in df else \
        [vi * ci for vi, ci in zip(v, c)]
    d = [str(x) for x in df["date"].tolist()]
    n = len(c)
    rows = 130
    pmin = min(lw) * (1 - pad)
    pmax = max(h) * (1 + pad)
    step = (pmax - pmin) / rows

    def row_of(price: float) -> int:
        r = int((price - pmin) / step)
        return 0 if r < 0 else (rows - 1 if r >= rows else r)

    grid = [[0.0] * n for _ in range(rows)]
    tau = max(8.0, n / 3.0)
    decay_base = math.exp(-1.0 / tau)
    OPEN_FRAC = 0.30   # 估算口径：每根 K 线成交额中约 30% 视为新开的杠杆仓
    for i in range(n):
        w = quote[i] * OPEN_FRAC
        long_share = 0.55 if c[i] >= o[i] else 0.45
        for lev, share in _LIQ_TIERS:
            for is_long, s_share in ((True, long_share), (False, 1.0 - long_share)):
                liq = c[i] * (1 - 1.0 / lev) if is_long else c[i] * (1 + 1.0 / lev)
                if liq < pmin or liq > pmax:
                    continue   # 超出图幅的清算位不画（钳到边缘行会虚增边缘强度）
                r0 = row_of(liq)
                amp = w * share * s_share
                dec = 1.0
                for t in range(i, n):
                    grid[r0][t] += amp * dec * 0.6
                    if r0 > 0:
                        grid[r0 - 1][t] += amp * dec * 0.2
                    if r0 < rows - 1:
                        grid[r0 + 1][t] += amp * dec * 0.2
                    dec *= decay_base
                    if is_long and lw[t] <= liq:
                        break
                    if not is_long and h[t] >= liq:
                        break
    flat = sorted(val for row in grid for val in row if val > 0)
    if not flat:
        return {"error": "no data"}
    cap = flat[int(len(flat) * 0.99)] or flat[-1]
    cells = []
    for r in range(rows):
        grow = grid[r]
        for t in range(n):
            val = grow[t]
            if val > cap * 0.01:
                cells.append([t, r, round(min(1.0, val / cap), 2), int(round(val))])
    out = {"range": range_key, "cols": n, "rows": rows, "max_usd": int(round(flat[-1])),
           "pmin": round(pmin, 1), "pmax": round(pmax, 1),
           "times": d, "line": [round(x, 1) for x in c],
           "o": [round(x, 1) for x in o], "h": [round(x, 1) for x in h],
           "l": [round(x, 1) for x in lw],
           "last": round(c[-1], 1), "cells": cells}
    _liq_cache[range_key] = (now, out)
    return out


def nasdaq_bars(ticker: str, days: int = 90) -> pd.DataFrame:
    """纳斯达克官方日线。返回 date,open,high,low,close,volume"""
    from datetime import date, timedelta

    end = date.today()
    start = end - timedelta(days=days * 2 + 30)
    try:
        j = _get(f"https://api.nasdaq.com/api/quote/{ticker}/historical", {
            "assetclass": "stocks", "fromdate": start.isoformat(),
            "todate": end.isoformat(), "limit": 9999,
        }, retries=2, timeout=30)
    except Exception:  # noqa: BLE001
        return pd.DataFrame()
    rows = (((j or {}).get("data") or {}).get("tradesTable") or {}).get("rows") or []
    out = []
    for r in rows:
        try:
            d = pd.to_datetime(r["date"], format="%m/%d/%Y").strftime("%Y-%m-%d")
            num = lambda x: float(str(x).replace("$", "").replace(",", ""))  # noqa: E731
            out.append((d, num(r["open"]), num(r["high"]), num(r["low"]), num(r["close"]),
                        num(r["volume"] or 0)))
        except Exception:  # noqa: BLE001
            continue
    if not out:
        return pd.DataFrame()
    return pd.DataFrame(out, columns=["date", "open", "high", "low", "close", "volume"]).sort_values("date")


def yahoo_ohlcv(symbol: str, rng: str = "3mo") -> pd.DataFrame:
    """Yahoo 日线 OHLCV。"""
    try:
        j = _get(f"{_YH}/v8/finance/chart/{symbol}", {"range": rng, "interval": "1d"}, retries=2)
    except Exception:  # noqa: BLE001
        return pd.DataFrame()
    res = (j.get("chart") or {}).get("result") or []
    if not res:
        return pd.DataFrame()
    r = res[0]
    ts = r.get("timestamp") or []
    q = ((r.get("indicators") or {}).get("quote") or [{}])[0]
    n = min(len(ts), len(q.get("close") or []))
    if n == 0:
        return pd.DataFrame()
    df = pd.DataFrame({
        "date": pd.to_datetime(ts[:n], unit="s").strftime("%Y-%m-%d"),
        "open": q["open"][:n], "high": q["high"][:n], "low": q["low"][:n],
        "close": q["close"][:n], "volume": q["volume"][:n],
    })
    return df.dropna(subset=["close"]).reset_index(drop=True)


def cn_valuation_by_date(trade_date: str) -> dict[str, dict]:
    """某交易日全市场估值快照：{code: {pe,pb,ps,mktcap,close}}（约 12 页）。"""
    out: dict[str, dict] = {}
    page = 1
    while True:
        try:
            j = _get(EM_DC, {
                "reportName": "RPT_VALUEANALYSIS_DET",
                "columns": "SECURITY_CODE,PE_TTM,PB_MRQ,PS_TTM,TOTAL_MARKET_CAP,CLOSE_PRICE",
                "filter": f"(TRADE_DATE='{trade_date}')",
                "pageNumber": page, "pageSize": 500,
                "sortColumns": "TOTAL_MARKET_CAP", "sortTypes": -1,
            }, retries=3, referer="https://data.eastmoney.com/")
        except Exception:  # noqa: BLE001
            break
        res = j.get("result") or {}
        rows = res.get("data") or []
        if not rows:
            break
        for d in rows:
            code = str(d.get("SECURITY_CODE") or "")
            if not code:
                continue
            out[code] = {
                "pe": d.get("PE_TTM"), "pb": d.get("PB_MRQ"), "ps": d.get("PS_TTM"),
                "mktcap": d.get("TOTAL_MARKET_CAP"), "close": d.get("CLOSE_PRICE"),
            }
        if page >= (res.get("pages") or 1):
            break
        page += 1
    return out


def build_ttm(annual: dict, quarter: dict) -> pd.DataFrame:
    """由年报/单季报字典构造 TTM 时间线（rev/ni/eq/shares）。"""
    qdates = sorted(quarter)
    qttm: dict[str, dict] = {}
    for i in range(3, len(qdates)):
        span = (pd.Timestamp(qdates[i]) - pd.Timestamp(qdates[i - 3])).days
        if not (200 <= span <= 430):
            continue
        rec = {}
        for key in ("rev", "ni"):
            vals = [quarter[x].get(key) for x in qdates[i - 3: i + 1]]
            if all(v is not None for v in vals):
                rec[key] = float(sum(vals))
        if rec:
            qttm[qdates[i]] = rec
    dates = sorted(set(annual) | set(quarter) | set(qttm))
    rows, cur = [], {}
    for d in dates:
        rec = dict(cur)
        for src in (annual.get(d, {}), quarter.get(d, {})):
            for k in ("eq", "shares"):
                if k in src:
                    rec[k] = src[k]
        a = annual.get(d, {})
        if "rev" in a and "ni" in a:
            rec["rev"], rec["ni"] = a["rev"], a["ni"]
        elif d in qttm:
            for k in ("rev", "ni"):
                if k in qttm[d]:
                    rec[k] = qttm[d][k]
        cur = rec
        rows.append((d, rec.get("rev"), rec.get("ni"), rec.get("eq"), rec.get("shares")))
    tl = pd.DataFrame(rows, columns=["date", "rev", "ni", "eq", "shares"])
    if tl.empty:
        return tl
    tl["date"] = pd.to_datetime(tl["date"])
    return tl.set_index("date").sort_index()


def nasdaq_bulk_quotes() -> dict[str, dict]:
    """纳斯达克全市场快照（一次请求覆盖全部美股）：{symbol: {close, chg, volume}}。"""
    try:
        j = _get("https://api.nasdaq.com/api/screener/stocks",
                 {"tableonly": "true", "limit": "10000", "offset": "0", "download": "true"},
                 retries=2, timeout=45)
    except Exception:  # noqa: BLE001
        return {}
    out: dict[str, dict] = {}
    for r in (((j or {}).get("data") or {}).get("rows") or []):
        sym = str(r.get("symbol") or "").strip().upper()
        if not sym:
            continue
        try:
            close = float(str(r.get("lastsale") or "").replace("$", "").replace(",", ""))
        except Exception:  # noqa: BLE001
            continue
        try:
            chg = float(str(r.get("pctchange") or "").replace("%", ""))
        except Exception:  # noqa: BLE001
            chg = None
        try:
            vol = float(str(r.get("volume") or "0").replace(",", ""))
        except Exception:  # noqa: BLE001
            vol = 0.0
        out[sym] = {"close": close, "chg": chg, "volume": vol}
    return out


def sina_bars(market: str, symbol: str, days: int = 90) -> pd.DataFrame:
    """新浪日线（A股，腾讯被反爬后的替代）。"""
    if market != "CN":
        return pd.DataFrame()
    s = symbol
    if s.startswith(("6", "9")):
        code = "sh" + s
    elif s.startswith(("0", "3", "1")):   # 1 开头是深市基金/ETF（股票无 1 开头）
        code = "sz" + s
    elif s.startswith(("4", "8")):
        code = "bj" + s
    else:
        code = "sh" + s
    try:
        r = _sess().get(
            "https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData",
            params={"symbol": code, "scale": "240", "ma": "no", "datalen": str(days)},
            headers={"Referer": "https://finance.sina.com.cn/"}, timeout=20,
        )
        data = r.json()
    except Exception:  # noqa: BLE001
        return pd.DataFrame()
    if not data:
        return pd.DataFrame()
    rows = []
    for d in data:
        try:
            rows.append((str(d["day"])[:10], float(d["open"]), float(d["high"]),
                         float(d["low"]), float(d["close"]), float(d["volume"])))
        except Exception:  # noqa: BLE001
            continue
    if not rows:
        return pd.DataFrame()
    return pd.DataFrame(rows, columns=["date", "open", "high", "low", "close", "volume"])


# ============================================================================
# 大盘指数 & K 线
# ============================================================================
INDICES = [
    {"code": "000001.SS", "name": "上证指数", "mk": "CN", "sina": "sh000001", "rt": "s_sh000001"},
    {"code": "399001.SZ", "name": "深证成指", "mk": "CN", "sina": "sz399001", "rt": "s_sz399001"},
    {"code": "399006.SZ", "name": "创业板指", "mk": "CN", "sina": "sz399006", "rt": "s_sz399006"},
    {"code": "^HSI", "name": "恒生指数", "mk": "HK", "rt": "rt_hkHSI"},
    {"code": "^N225", "name": "日经225", "mk": "JP"},
    {"code": "^KS11", "name": "韩国综合", "mk": "KR"},
    {"code": "^GSPC", "name": "标普500", "mk": "US"},
    {"code": "^IXIC", "name": "纳斯达克指数", "mk": "US"},
    {"code": "NQ=F", "name": "纳指100期货", "mk": "US", "rt": "hf_NQ", "yh": "NQ=F"},
    {"code": "^DJI", "name": "道琼斯", "mk": "US"},
    {"code": "BTCUSDT", "name": "比特币", "mk": "CR", "binance": "BTCUSDT", "yh": "BTC-USD"},
    {"code": "GC=F", "name": "黄金", "mk": "CM", "rt": "hf_GC", "yh": "GC=F"},
    {"code": "CL=F", "name": "WTI原油", "mk": "CM", "rt": "hf_CL", "yh": "CL=F"},
]

INDEX_BY_CODE = {it["code"]: it for it in INDICES}


# ---------------------------------------------------------------------------
# 美股财报日历（Nasdaq 官方日历，按日期缓存 6 小时）
# ---------------------------------------------------------------------------
import time as _time_mod

_earn_cal_cache: dict = {}
_EARN_TTL = 6 * 3600


def _nasdaq_earnings_symbols(date_str: str) -> set:
    now = _time_mod.time()
    hit = _earn_cal_cache.get(date_str)
    if hit and now - hit[0] < _EARN_TTL:
        return hit[1]
    syms: set = set()
    try:
        import requests as _rq
        r = _rq.get("https://api.nasdaq.com/api/calendar/earnings",
                    params={"date": date_str},
                    headers={"User-Agent": USER_AGENT,
                             "Accept": "application/json"}, timeout=12)
        rows = ((r.json().get("data") or {}).get("rows")) or []
        syms = {str(x.get("symbol") or "").strip().upper() for x in rows}
        syms.discard("")
    except Exception:  # noqa: BLE001
        return hit[1] if hit else set()
    _earn_cal_cache[date_str] = (now, syms)
    return syms


def next_us_earnings(symbol: str, days: int = 9):
    """未来 days 天内（含今天，美东日期）该美股的财报日；无则 None。"""
    import datetime as _dt
    try:
        from zoneinfo import ZoneInfo
        today = _dt.datetime.now(ZoneInfo("America/New_York")).date()
    except Exception:  # noqa: BLE001
        today = (_dt.datetime.utcnow() - _dt.timedelta(hours=5)).date()
    sym = str(symbol or "").strip().upper()
    for i in range(days + 1):
        d = today + _dt.timedelta(days=i)
        if sym in _nasdaq_earnings_symbols(d.isoformat()):
            return d.isoformat()
    return None


def index_item(code: str, sina: str = "") -> dict:
    """按 code 找指数配置，找不到就现造一个（兼容旧链接）。"""
    it = INDEX_BY_CODE.get(code)
    if it:
        return it
    return {"code": code, "name": code, "mk": "", "sina": sina}


SINA_RT = "https://hq.sinajs.cn/list="


def sina_rt(codes: list[str]) -> dict[str, list[str]]:
    """新浪实时行情（A股指数/港股/全球指数/期货），返回 {code: [字段...]}。"""
    if not codes:
        return {}
    try:
        r = _sess().get(SINA_RT + ",".join(codes),
                        headers={"Referer": "https://finance.sina.com.cn/"}, timeout=10)
        r.encoding = "gbk"
        txt = r.text
    except Exception:  # noqa: BLE001
        return {}
    out: dict[str, list[str]] = {}
    for m in re.finditer(r'hq_str_([A-Za-z0-9_]+)="([^"]*)"', txt):
        body = m.group(2)
        if body:
            out[m.group(1)] = body.split(",")
    return out


def _rt_quote(fields: list[str], code: str) -> dict | None:
    """把新浪不同品类（s_/rt_hk/int_/hf_）的字段解析成 {value, chg}。"""
    try:
        if code.startswith("s_"):          # 名称, 值, 涨跌, 涨跌幅%, 量, 额
            return {"value": float(fields[1]), "chg": float(fields[3])}
        if code.startswith("rt_hk"):       # code, name, open, prev, high, low, last, chg, chg%
            return {"value": float(fields[6]), "chg": float(fields[8])}
        if code.startswith("int_"):        # 名称, 值, 涨跌, 涨跌幅%
            return {"value": float(fields[1]), "chg": float(fields[3])}
        if code.startswith("hf_"):         # 现价, ..., 买, 卖, 高, 低, 时间, 昨收, 开盘
            last, prev = float(fields[0]), float(fields[7])
            return {"value": last, "chg": (last / prev - 1) * 100 if prev else None}
    except (IndexError, ValueError):
        return None
    return None


_BINANCE = "https://api.binance.com/api/v3"


def binance_quote(symbol: str = "BTCUSDT") -> dict | None:
    try:
        j = _get(f"{_BINANCE}/ticker/24hr", {"symbol": symbol}, retries=2, timeout=10)
        return {"value": float(j["lastPrice"]), "chg": float(j["priceChangePercent"])}
    except Exception:  # noqa: BLE001
        return None


def binance_klines(symbol: str = "BTCUSDT", interval: str = "1d", limit: int = 400) -> pd.DataFrame:
    try:
        j = _get(f"{_BINANCE}/klines",
                 {"symbol": symbol, "interval": interval, "limit": limit}, retries=2, timeout=15)
    except Exception:  # noqa: BLE001
        return pd.DataFrame()
    fmt = "%Y-%m-%d" if interval.endswith("d") else "%Y-%m-%d %H:%M"
    rows = []
    for k in j or []:
        try:
            ts = pd.to_datetime(int(k[0]), unit="ms", utc=True)
            if not interval.endswith("d"):
                ts = ts.tz_convert("Asia/Tokyo")   # 统一按东京时间显示
            rows.append((ts.strftime(fmt), float(k[1]), float(k[2]), float(k[3]),
                         float(k[4]), float(k[5])))
        except Exception:  # noqa: BLE001
            continue
    return pd.DataFrame(rows, columns=["date", "open", "high", "low", "close", "volume"])


def _daily_frame(item: dict, n: int = 700) -> pd.DataFrame:
    """指数日线。n 大（要算周线 EMA）时取 5 年历史。"""
    if item.get("binance") and n <= 400:
        return binance_klines(item["binance"], "1d", min(n, 1000))
    if item.get("sina"):
        df = sina_bars_raw(item["sina"], min(n, 1023))
        if df is not None and not df.empty:
            return df
    rng = "5y" if n > 900 else ("6mo" if n <= 120 else "2y")
    df = yahoo_ohlcv(item.get("yh") or item["code"], rng)
    return df if df is not None else pd.DataFrame()


def yahoo_quote(symbol: str) -> dict | None:
    """Yahoo 实时价（延后 15 分钟量级），昨收取 chartPreviousClose。"""
    try:
        j = _get(f"{_YH}/v8/finance/chart/{symbol}",
                 {"range": "1d", "interval": "5m"}, retries=2, timeout=15)
    except Exception:  # noqa: BLE001
        return None
    res = (j.get("chart") or {}).get("result") or []
    if not res:
        return None
    m = res[0].get("meta") or {}
    price = m.get("regularMarketPrice")
    prev = m.get("chartPreviousClose") or m.get("previousClose")
    if price is None:
        return None
    return {"value": float(price),
            "chg": (float(price) / float(prev) - 1) * 100 if prev else None}


# ---------------------------------------------------------- 富途指数实时快照
# 美股/港股现金指数走富途批量快照（秒级实时），一张签名请求取全部，
# 共享 15 秒缓存；拿不到时 index_quote 自动回落原有源。
# NQ=F 走富途期货主连 US.NQmain（富途 App 实时）。
_FUTU_IDX = {"^GSPC": "US..SPX", "^DJI": "US..DJI", "^HSI": "HK.800000",
             "^IXIC": "US..IXIC", "NQ=F": "US.NQmain", "GC=F": "US.XAUUSD"}
# 同一品种的其他候选代码形式，一并请求，命中哪个用哪个
_FUTU_IDX_EXTRA = {"GC=F": ["XAUUSD", "GL.XAUUSD"]}
_FUTU_SNAP_LOCK = threading.Lock()
_FUTU_SNAP = {"ts": 0.0, "data": {}}


def _futu_index_quotes() -> dict:
    now = time.time()
    if _FUTU_SNAP["data"] and now - _FUTU_SNAP["ts"] < 15:
        return _FUTU_SNAP["data"]
    with _FUTU_SNAP_LOCK:
        if _FUTU_SNAP["data"] and time.time() - _FUTU_SNAP["ts"] < 15:
            return _FUTU_SNAP["data"]
        try:
            from . import indexval
            codes = list(_FUTU_IDX.values())
            for extra in _FUTU_IDX_EXTRA.values():
                codes.extend(extra)
            data = indexval.futu_post(
                "/api/v1.0/quote/snapshot",
                {"code_list": codes})
            by_sym = {s.get("code"): s
                      for s in data.get("snapshot_list") or []}
            # 富途返回代码形式可能与请求不一致（前缀差异），再按裸代码兜底匹配
            by_bare = {}
            for c, s in by_sym.items():
                if c:
                    by_bare.setdefault(c.split(".")[-1], s)
            out = {}
            for app_code, sym in _FUTU_IDX.items():
                s = by_sym.get(sym) or by_bare.get(sym.split(".")[-1])
                if not s or not s.get("last_price"):
                    continue
                last = float(s["last_price"])
                prev = float(s.get("prev_close_price") or 0)
                out[app_code] = {
                    "value": last,
                    "chg": (last / prev - 1) * 100 if prev else None,
                }
            if out:
                _FUTU_SNAP.update(ts=time.time(), data=out)
            return out
        except Exception:  # noqa: BLE001
            return _FUTU_SNAP["data"]


def index_quote(item: dict) -> dict | None:
    """指数实时报价：富途（美/港现金指数）→ 新浪 → Binance → Yahoo → 日线收盘。"""
    q = None
    if item["code"] in _FUTU_IDX:
        q = _futu_index_quotes().get(item["code"])
    if q is None and item.get("binance"):
        q = binance_quote(item["binance"])
    elif q is None and item.get("rt"):
        d = sina_rt([item["rt"]])
        if d.get(item["rt"]):
            q = _rt_quote(d[item["rt"]], item["rt"])
    if q is None:
        q = yahoo_quote(item.get("yh") or item["code"])
    if q is None:
        df = _daily_frame(item, 40)
        if df is None or len(df) < 2:
            return None
        closes = [float(v) for v in df["close"].tolist()]
        q = {"value": closes[-1],
             "chg": (closes[-1] / closes[-2] - 1) * 100 if closes[-2] else None}
    return {
        "name": item["name"], "mk": item["mk"], "code": item["code"],
        "sina": item.get("sina") or "",
        "value": q["value"], "chg": q["chg"],
    }


def index_series(item: dict) -> list[float]:
    """迷你走势：最近一周（5 个交易日）的 15 分钟收盘，看清近期波动；
    取不到分钟线时退回最近 5 根日线收盘（调用方另加缓存）。"""
    try:
        if item.get("binance"):
            df = binance_klines(item["binance"], "15m", 500)
            if (df is None or df.empty) and item.get("yh"):
                df = yahoo_intraday(item["yh"], "15m", "5d")
        elif item["code"] in ("NQ=F", "GC=F", "CL=F"):
            # 期货迷你走势同样优先富途主连（Yahoo 期货分钟线严重滞后）
            _fm = {"NQ=F": "NQmain", "GC=F": "GCmain", "CL=F": "CLmain"}[item["code"]]
            df = futu_bars("US", _fm, 370, ktype=7, pool="idx")
            if df is None or df.empty:
                df = yahoo_intraday(item["yh"], "15m", "5d")
        else:
            df = yahoo_intraday(item.get("yh") or item["code"], "15m", "5d")
        if df is not None and not df.empty and "close" in df:
            vals = [round(float(v), 2) for v in df["close"].dropna().tolist()]
            if len(vals) >= 3:
                return vals
    except Exception:  # noqa: BLE001
        pass
    if item.get("binance"):
        df = binance_klines(item["binance"], "1d", 70)
        if (df is None or df.empty) and item.get("yh"):
            df = yahoo_ohlcv(item["yh"], "6mo")
    elif item.get("sina"):
        df = sina_bars_raw(item["sina"], 70)
    else:
        df = yahoo_ohlcv(item.get("yh") or item["code"], "6mo")
    if df is None or df.empty:
        return []
    return [round(float(v), 2) for v in df["close"].tolist()][-5:]


def yahoo_intraday(symbol: str, interval: str = "15m", rng: str = "1mo") -> pd.DataFrame:
    """Yahoo 分钟线，时间按该交易所所在时区格式化。"""
    try:
        j = _get(f"{_YH}/v8/finance/chart/{symbol}",
                 {"range": rng, "interval": interval}, retries=2, timeout=20)
    except Exception:  # noqa: BLE001
        return pd.DataFrame()
    res = (j.get("chart") or {}).get("result") or []
    if not res:
        return pd.DataFrame()
    r = res[0]
    tz = (r.get("meta") or {}).get("exchangeTimezoneName") or "UTC"
    ts = r.get("timestamp") or []
    q = ((r.get("indicators") or {}).get("quote") or [{}])[0]
    n = min(len(ts), len(q.get("close") or []))
    if n == 0:
        return pd.DataFrame()
    idx = pd.to_datetime(ts[:n], unit="s", utc=True)
    try:
        idx = idx.tz_convert("Asia/Tokyo")   # 统一按东京时间显示
    except Exception:  # noqa: BLE001
        pass
    df = pd.DataFrame({
        "date": idx.strftime("%Y-%m-%d %H:%M"),
        "open": q["open"][:n], "high": q["high"][:n], "low": q["low"][:n],
        "close": q["close"][:n], "volume": q["volume"][:n],
    })
    return df.dropna(subset=["close"]).reset_index(drop=True)


def _agg_bars(df: pd.DataFrame, k: int) -> pd.DataFrame:
    """把 k 根合成一根（用于 1h → 4h）。"""
    if df is None or df.empty:
        return pd.DataFrame()
    ts = pd.to_datetime(df["date"])
    groups, cur, prev = [], [], None
    for i in range(len(df)):
        t = ts.iloc[i]
        # 每 k 根一组；遇到跨交易时段的大空档也断开（按交易时段对齐，而不是按自然整点）
        if cur and (len(cur) >= k or (prev is not None and (t - prev) > pd.Timedelta(hours=2))):
            groups.append(cur)
            cur = []
        cur.append(i)
        prev = t
    if cur:
        groups.append(cur)
    rows = []
    for idx in groups:
        part = df.iloc[idx]
        rows.append((str(part["date"].iloc[0]),
                     float(part["open"].iloc[0]), float(part["high"].max()),
                     float(part["low"].min()), float(part["close"].iloc[-1]),
                     float(part["volume"].sum())))
    return pd.DataFrame(rows, columns=["date", "open", "high", "low", "close", "volume"])


_STK_INTRA_CACHE: dict = {}


def stock_intraday(market: str, symbol: str) -> pd.DataFrame:
    """个股 1 小时线（Yahoo），时间统一东京时区，120 秒缓存。"""
    import time
    key = (market, symbol)
    now = time.time()
    hit = _STK_INTRA_CACHE.get(key)
    if hit and now - hit[0] < 120:
        return hit[1]
    code = str(symbol).strip()
    if market == "CN":
        ysym = code + (".SS" if code[:1] in ("6", "9") else ".SZ")
    else:
        ysym = _y_symbol(market, code)
    df = yahoo_intraday(ysym, "1h", "6mo")
    if df is None or df.empty:
        df = futu_bars(market, code, 370, ktype=9)
    _STK_INTRA_CACHE[key] = (now, df)
    return df


def index_intraday(item: dict, interval: str = "15m") -> pd.DataFrame:
    """指数分钟线：15m / 60m / 4h（Yahoo 无 4h，用 1h 聚合）。
    NQ=F 的 Yahoo 期货分钟线严重滞后（2026-11-26 实测停滞约 9 小时），
    优先走富途主连 US.NQmain，拿不到再回落 Yahoo。"""
    if item.get("binance"):
        iv = {"15m": "15m", "60m": "1h", "4h": "4h"}.get(interval, "15m")
        return binance_klines(item["binance"], iv, 400)
    _futu_main = {"NQ=F": "NQmain", "GC=F": "GCmain", "CL=F": "CLmain"}.get(item["code"])
    if _futu_main:
        kt = {"15m": 7, "60m": 9, "4h": 15}.get(interval)
        if kt:
            df = futu_bars("US", _futu_main, 370, ktype=kt, pool="idx")
            if df is not None and not df.empty:
                return df
    sym = item.get("yh") or item["code"]
    if interval == "15m":
        return yahoo_intraday(sym, "15m", "1mo")
    if interval == "60m":
        return yahoo_intraday(sym, "1h", "3mo")
    if interval == "4h":
        return _agg_bars(yahoo_intraday(sym, "1h", "6mo"), 4)
    return pd.DataFrame()


def sina_bars_raw(code: str, days: int = 120) -> pd.DataFrame:
    """新浪日线（code 形如 sh000001 / sz399001）。"""
    try:
        r = _sess().get(
            "https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData",
            params={"symbol": code, "scale": "240", "ma": "no", "datalen": str(days)},
            headers={"Referer": "https://finance.sina.com.cn/"}, timeout=20,
        )
        data = r.json()
    except Exception:  # noqa: BLE001
        return pd.DataFrame()
    if not data:
        return pd.DataFrame()
    rows = []
    for d in data:
        try:
            rows.append((str(d["day"])[:10], float(d["open"]), float(d["high"]),
                         float(d["low"]), float(d["close"]), float(d["volume"])))
        except Exception:  # noqa: BLE001
            continue
    return pd.DataFrame(rows, columns=["date", "open", "high", "low", "close", "volume"]) if rows else pd.DataFrame()


def _y_symbol(market: str, ticker: str) -> str:
    if market == "HK":
        return f"{ticker.strip().lstrip('0').zfill(4)}.HK"
    if market == "JP":
        return f"{ticker.strip()}.T"
    if market == "KR":
        return f"{ticker.strip()}.KS"
    return ticker.strip().upper().replace(".", "-")


_EM_US_PREFIX: dict[str, str] = {}
_EM_US_DEAD_UNTIL = 0.0  # 东财熔断：全部前缀失败后一段时间内直接跳过，避免每次请求都烧重试


def em_us_bars(symbol: str, lmt: int = 800) -> pd.DataFrame:
    """东财美股日线（前复权）：按交易所前缀 105/106/107 试探，命中后缓存。
    东财在美股收盘后很快结算；纳斯达克历史接口常滞后数小时、Yahoo 偶发
    空响应或末根无收盘（2026-11-24 事故），故美股日线以东财为主源。"""
    global _EM_US_DEAD_UNTIL
    if time.time() < _EM_US_DEAD_UNTIL:
        return pd.DataFrame()
    sym = symbol.replace("/", ".").replace("-", ".")
    prefixes = ([_EM_US_PREFIX[symbol]] if symbol in _EM_US_PREFIX
                else ["105", "106", "107"])
    for px in prefixes:
        try:
            j = _get("https://push2his.eastmoney.com/api/qt/stock/kline/get", {
                "secid": f"{px}.{sym}", "fields1": "f1,f2,f3",
                "fields2": "f51,f52,f53,f54,f55,f56", "klt": "101", "fqt": "1",
                "end": "20500101", "lmt": str(lmt),
            }, retries=1, timeout=6, referer="https://quote.eastmoney.com/")
        except Exception:  # noqa: BLE001
            # 网络层失败（超时/空回复）说明东财此刻不可达：立即熔断，
            # 不再逐个前缀烧超时；返回了 JSON 只是前缀不对时才试下一个。
            _EM_US_DEAD_UNTIL = time.time() + 600
            return pd.DataFrame()
        kl = ((j or {}).get("data") or {}).get("klines") or []
        rows = []
        for line in kl:
            parts = line.split(",")
            if len(parts) >= 6:
                try:
                    rows.append((parts[0], float(parts[1]), float(parts[2]),
                                 float(parts[3]), float(parts[4]),
                                 float(parts[5])))
                except ValueError:
                    pass
        if rows:
            _EM_US_PREFIX[symbol] = px
            _EM_US_DEAD_UNTIL = 0.0
            return pd.DataFrame(rows, columns=["date", "open", "close",
                                               "high", "low", "volume"])
    _EM_US_DEAD_UNTIL = time.time() + 600
    return pd.DataFrame()


def em_cn_bars(symbol: str, lmt: int = 800) -> pd.DataFrame:
    """东财 A 股日线（前复权），腾讯源不可用时的兜底（东财从部分网络
    电脑连不上、从服务器可达，故排在腾讯之后）。成交量东财为手，
    ×100 换成股，与新浪/Yahoo 同单位。"""
    s = str(symbol).strip()
    if s.startswith(("6", "9", "5")):
        secids = [f"1.{s}"]
    elif s.startswith(("4", "8")):
        secids = [f"0.{s}", f"1.{s}"]
    else:
        secids = [f"0.{s}"]
    for secid in secids:
        try:
            j = _get("https://push2his.eastmoney.com/api/qt/stock/kline/get", {
                "secid": secid, "fields1": "f1,f2,f3",
                "fields2": "f51,f52,f53,f54,f55,f56", "klt": "101", "fqt": "1",
                "end": "20500101", "lmt": str(lmt),
            }, retries=1, timeout=6, referer="https://quote.eastmoney.com/")
        except Exception:  # noqa: BLE001
            continue
        kl = ((j or {}).get("data") or {}).get("klines") or []
        rows = []
        for line in kl:
            parts = line.split(",")
            if len(parts) >= 6:
                try:
                    rows.append((parts[0], float(parts[1]), float(parts[2]),
                                 float(parts[3]), float(parts[4]),
                                 float(parts[5]) * 100))
                except ValueError:
                    pass
        if rows:
            return pd.DataFrame(rows, columns=["date", "open", "close",
                                               "high", "low", "volume"])
    return pd.DataFrame()


def _tx_code(symbol: str) -> str:
    s = str(symbol).strip()
    if s.startswith(("6", "9", "5")):
        return "sh" + s
    if s.startswith(("4", "8")):
        return "bj" + s
    return "sz" + s


def tx_cn_bars(symbol: str, lmt: int = 800) -> pd.DataFrame:
    """腾讯 A 股日线（前复权 fqkline）。单次上限约 640 根，向前翻页
    拼到 lmt；除权日无假跳空，口径与选股池的 Yahoo 复权一致。"""
    code = _tx_code(symbol)
    end = date.today() + timedelta(days=1)
    rows: list[tuple] = []
    seen: set[str] = set()
    for _ in range(4):
        start = end - timedelta(days=1500)
        try:
            r = _sess().get(
                "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get",
                params={"param": f"{code},day,{start.isoformat()},"
                                 f"{end.isoformat()},800,qfq"},
                headers={"User-Agent": "Mozilla/5.0"}, timeout=12)
            jj = r.json()
        except Exception:  # noqa: BLE001
            break
        node = ((jj.get("data") or {}).get(code) or {})
        page = node.get("qfqday") or node.get("day") or []
        if not page:
            break
        new = []
        for row in page:
            try:
                d = str(row[0])[:10]
                if d in seen:
                    continue
                seen.add(d)
                new.append((d, float(row[1]), float(row[2]), float(row[3]),
                            float(row[4]), float(row[5])))
            except Exception:  # noqa: BLE001
                continue
        if not new:
            break
        rows = new + rows
        if len(rows) >= lmt:
            break
        end = (datetime.strptime(new[0][0], "%Y-%m-%d").date()
               - timedelta(days=1))
    if not rows:
        return pd.DataFrame()
    rows.sort()
    df = pd.DataFrame(rows, columns=["date", "open", "close", "high",
                                     "low", "volume"])
    if len(df) > lmt:
        df = df.iloc[-lmt:].reset_index(drop=True)
    return df


# ---------------------------------------------------------- 富途 K 线兜底
# 仅当现有源全部返回空时才调。历史 K 线有 7 天标的额度，全进程每日限量，
# 防止批量任务在主源故障时把额度烧光。签名/取数复用 indexval 的富途通道。
_FUTU_BARS_LOCK = threading.Lock()
_FUTU_BARS_STATE = {"day": "", "count_stock": 0, "count_idx": 0}
_FUTU_BARS_DAILY_CAP = 40
_FUTU_BARS_CAPS = {"stock": 40, "idx": 96}
_FUTU_TZ = {"US": "America/New_York", "HK": "Asia/Shanghai",
            "CN": "Asia/Shanghai", "JP": "Asia/Tokyo", "KR": "Asia/Seoul"}


def _futu_symbol(market: str, symbol: str) -> str | None:
    code = str(symbol).strip()
    if market == "US":
        return f"US.{code}"
    if market == "HK":
        return f"HK.{code.zfill(5)}"
    if market == "JP":
        return f"JP.{code}"
    if market == "KR":
        return f"KR.{code.zfill(6)}"
    if market == "CN":
        return ("SH." if code[:1] in ("5", "6", "9") else "SZ.") + code
    return None


def futu_bars(market: str, symbol: str, n: int = 370,
              ktype: int = 2, pool: str = "stock") -> pd.DataFrame:
    """富途历史 K 线（前复权）：ktype 2=日线、9=60 分钟（东京时间字符串）。
    未配密钥、超每日上限或接口失败一律返回空表，绝不向上抛。
    pool 分账：stock=个股兜底（40/日），idx=指数期货（96/日），互不挤占。"""
    sym = _futu_symbol(market, symbol)
    if not sym:
        return pd.DataFrame()
    today = date.today().isoformat()
    cap = _FUTU_BARS_CAPS.get(pool, _FUTU_BARS_DAILY_CAP)
    key = f"count_{pool}"
    with _FUTU_BARS_LOCK:
        if _FUTU_BARS_STATE["day"] != today:
            _FUTU_BARS_STATE.update(day=today, count_stock=0, count_idx=0)
        if _FUTU_BARS_STATE.get(key, 0) >= cap:
            return pd.DataFrame()
        _FUTU_BARS_STATE[key] = _FUTU_BARS_STATE.get(key, 0) + 1
    try:
        from zoneinfo import ZoneInfo

        from . import indexval
        end = (date.today() + timedelta(days=1)).isoformat()
        query = (f"ktype={ktype}&autype=1"
                 f"&num={max(1, min(int(n), 370))}&end={end}")
        data = indexval.futu_get(f"/api/v1.0/quote/{sym}/history-kline",
                                 query)
        items = data.get("kline_list") or []
        tz = ZoneInfo(_FUTU_TZ.get(market, "Asia/Tokyo"))
        rows = []
        for it in items:
            if it.get("close") is None:
                continue
            if ktype == 2:
                d = str(it.get("date") or "")
                if len(d) != 8:
                    continue
                dstr = f"{d[:4]}-{d[4:6]}-{d[6:]}"
            else:
                tk = it.get("time_key")
                if tk is None:
                    continue
                dstr = (datetime.fromtimestamp(tk / 1000, tz=tz)
                        .astimezone(ZoneInfo("Asia/Tokyo"))
                        .strftime("%Y-%m-%d %H:%M"))
            rows.append({"date": dstr, "open": it.get("open"),
                         "high": it.get("high"), "low": it.get("low"),
                         "close": it.get("close"),
                         "volume": it.get("volume") or 0})
        df = pd.DataFrame(rows)
        if df.empty:
            return df
        return (df.dropna(subset=["close"]).sort_values("date")
                .reset_index(drop=True))
    except Exception:  # noqa: BLE001
        return pd.DataFrame()


def _tail_fallback(market: str, symbol: str) -> pd.DataFrame:
    """富途不可用时（本地版无密钥等）的尾部兜底源：只需补上主链
    缺失的最近几日，口径差异只影响尾巴几根（最新一根在各口径下一致）。"""
    try:
        if market == "CN":
            cands = (lambda: sina_bars(market, symbol, 60),
                     lambda: em_cn_bars(symbol, 60))
        elif market == "US":
            cands = (lambda: nasdaq_bars(symbol, 90),
                     lambda: yahoo_ohlcv(symbol, "1mo"))
        else:
            cands = (lambda: yahoo_ohlcv(_y_symbol(market, symbol), "1mo"),)
        for fn in cands:
            d = fn()
            if d is not None and not d.empty:
                return d
    except Exception:  # noqa: BLE001
        pass
    return pd.DataFrame()


def _freshest(market: str, symbol: str, df: pd.DataFrame) -> pd.DataFrame:
    """日线新鲜度兜底：主链返回的末根若比已存估值序列的最后日期还旧
    （源未结算——Yahoo/纳斯达克的美股日线常滞后数小时，而跑批已从
    更快的源拿到当天收盘），用富途补上缺失的尾部日期。序列本身
    不领先时不触发，不额外烧富途额度；任何异常都原样返回。"""
    try:
        if df is None or df.empty or "date" not in df.columns:
            return df
        from . import db
        ser = db.load_series(market, symbol, limit=1)
        if not ser:
            return df
        target = str(ser[-1]["date"])[:10]
        last = str(df["date"].iloc[-1])[:10]
        if last >= target:
            return df
        fdf = futu_bars(market, symbol)
        if fdf is None or fdf.empty:
            fdf = _tail_fallback(market, symbol)
        if fdf is None or fdf.empty:
            return df
        newer = fdf[fdf["date"].astype(str).str[:10] > last]
        if newer.empty:
            return df
        out = pd.concat([df, newer], ignore_index=True)
        return out.sort_values("date").reset_index(drop=True)
    except Exception:  # noqa: BLE001
        return df


def kline_bars(market: str, symbol: str, n: int = 400) -> pd.DataFrame:
    """足够长的日线（画 K 线 + EMA 用）。现有源全空时富途兜底。"""
    if market == "CN":
        df = tx_cn_bars(symbol, n + 50)
        if df is not None and not df.empty:
            return _freshest(market, symbol, df)
        df = em_cn_bars(symbol, n + 50)
        if df is not None and not df.empty:
            return _freshest(market, symbol, df)
        df = sina_bars(market, symbol, n)
        if df is not None and not df.empty:
            return _freshest(market, symbol, df)
        return futu_bars(market, symbol)
    if market == "US":
        df = em_us_bars(symbol, 800)
        if df is not None and not df.empty:
            return _freshest(market, symbol, df)
        df = yahoo_ohlcv(symbol, "3y")
        if df is not None and not df.empty:
            return _freshest(market, symbol, df)
        df = nasdaq_bars(symbol, int(n * 1.45))
        if df is not None and not df.empty:
            return _freshest(market, symbol, df)
        return futu_bars(market, symbol)
    df = yahoo_ohlcv(_y_symbol(market, symbol), "2y")
    if df is not None and not df.empty:
        return _freshest(market, symbol, df)
    return futu_bars(market, symbol)


def _y_symbol_cn(symbol: str) -> str:
    s = symbol.strip()
    if s.startswith(("0", "3")):
        return f"{s}.SZ"
    if s.startswith(("4", "8")):
        return f"{s}.BJ"
    return f"{s}.SS"


def kline_bars_long(market: str, symbol: str, n: int = 2000) -> pd.DataFrame:
    """2000 天长历史日线（手机数据包回填专用）。与 kline_bars 同源同口径：
    美股东财前复权、A股腾讯前复权（东财兜底）、港日韩 Yahoo；主源不足 300 根时用 Yahoo
    10 年补（取更长者）。历史数据不做 _freshest 尾巴拼接，上游即全量。"""
    df = pd.DataFrame()
    if market == "US":
        df = em_us_bars(symbol, n + 100)
        if df is None or len(df) < 300:
            y = yahoo_ohlcv(_y_symbol(market, symbol), "10y")
            if y is not None and (df is None or len(y) > len(df)):
                df = y
    elif market == "CN":
        df = tx_cn_bars(symbol, n + 100)
        if df is None or len(df) < 300:
            e = em_cn_bars(symbol, n + 100)
            if e is not None and (df is None or len(e) > len(df)):
                df = e
        if df is None or len(df) < 300:
            y = yahoo_ohlcv(_y_symbol_cn(symbol), "10y")
            if y is not None and (df is None or len(y) > len(df)):
                df = y
        if df is None or df.empty:
            df = sina_bars(market, symbol, n + 50)
    else:
        df = yahoo_ohlcv(_y_symbol(market, symbol), "10y")
        if (df is None or df.empty) and market == "HK":
            df = futu_bars(market, symbol)
    if df is None or df.empty:
        return pd.DataFrame()
    df = df.dropna(subset=["close"]).reset_index(drop=True)
    if len(df) > n:
        df = df.iloc[-n:].reset_index(drop=True)
    return df


def index_bars(code: str, sina_code: str = "", n: int = 500, yh: str = "") -> pd.DataFrame:
    """指数日线。n>900 时把 Yahoo 10 年历史垫在新浪数据前面，
    这样前端重采样出的周线有 400+ 根，EMA144/169 才是收敛值。"""
    long = n > 900
    sina_df = pd.DataFrame()
    if sina_code:
        got = sina_bars_raw(sina_code, min(n, 1023))
        if got is not None and not got.empty:
            sina_df = got
    if not long:
        if not sina_df.empty:
            return sina_df
        df = yahoo_ohlcv(yh or code, "2y")
        return df if df is not None else pd.DataFrame()

    yh_df = yahoo_ohlcv(yh or code, "10y")
    if yh_df is None:
        yh_df = pd.DataFrame()
    if sina_df.empty:
        return yh_df
    if yh_df.empty:
        return sina_df
    cutoff = str(sina_df["date"].min())
    old = yh_df[yh_df["date"] < cutoff]
    out = pd.concat([old, sina_df], ignore_index=True)
    out = out.drop_duplicates(subset=["date"], keep="last").sort_values("date").reset_index(drop=True)
    out = out.tail(2600).reset_index(drop=True)
    for c in ("open", "high", "low", "close"):
        out[c] = out[c].astype(float).round(2)      # Yahoo 会给 3279.169921875 这类浮点尾巴
    return out
