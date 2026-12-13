"""本地 Web 服务：FastAPI。"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import random
import secrets
import threading
import time
from datetime import datetime
from pathlib import Path
import pandas as pd
from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from . import db, providers
from .config import MARKETS, MIN_MKT_CAP_CNY, WEB_DIR

app = FastAPI(title="UniShare")
db.init_db()


_ASSETS = Path(os.environ.get("UNISHARE_ASSETS_DIR") or WEB_DIR.parent / "assets")
if _ASSETS.exists():
    app.mount("/assets", StaticFiles(directory=str(_ASSETS)), name="assets")

_idx_cache: dict = {"ts": 0.0, "data": None}
_idx_lock = threading.Lock()


# ---------------------------------------------------------------- 静态页
@app.get("/")
def index():
    # 页面壳必须 no-store：镜像里 index.html 的 mtime 停在打包时刻，
    # 无缓存头时 WebView 会按启发式新鲜度把旧页面缓存数周。API 本就不缓存，壳文件也一律不许缓存。
    return FileResponse(WEB_DIR / "index.html",
                        headers={"Cache-Control": "no-store"})


@app.get("/app.apk")
def apk():
    path = WEB_DIR.parent / "UniShare.apk"
    if not path.exists():
        raise HTTPException(status_code=404, detail="APK 还没生成")
    return FileResponse(path, media_type="application/vnd.android.package-archive",
                        filename="UniShare.apk")


@app.get("/sw.js")
def service_worker():
    return FileResponse(WEB_DIR / "sw.js", media_type="application/javascript",
                        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})


@app.get("/manifest.webmanifest")
def manifest():
    return FileResponse(WEB_DIR / "manifest.webmanifest", media_type="application/manifest+json")


@app.get("/lab")
def lab_page():
    return FileResponse(WEB_DIR / "lab.html",
                        headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------- 访问锁（可选）
# 默认关闭：本地/内网使用打开即用。需要把服务暴露到公网时，设置环境变量
# UNISHARE_PASSWORD 后启用：新设备输一次密码，之后凭 cookie 一年免输。
# 密码只从环境变量读取，不落盘；cookie 为密码的 HMAC，改密码即失效。
_ACCESS_PASSWORD = os.environ.get("UNISHARE_PASSWORD", "")
_PUBLIC_PREFIXES = (
    "/unlock", "/assets/", "/sw.js", "/manifest.webmanifest", "/api/health",
)

_UNLOCK_HTML = """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>UniShare</title>
<style>body{margin:0;font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;background:#f6f6f8;display:flex;align-items:center;justify-content:center;min-height:100vh}
.c{background:#fff;border:1px solid #e7e7ec;border-radius:16px;padding:28px 24px;width:min(320px,88vw);text-align:center}
.b{font-size:22px;font-weight:800;margin-bottom:18px}.b i{color:#fc72ff;font-style:normal}
input{width:100%;box-sizing:border-box;padding:11px 12px;font-size:16px;border:1px solid #ddd;border-radius:10px;text-align:center}
button{width:100%;margin-top:12px;padding:11px;font-size:15px;border:0;border-radius:10px;background:#111;color:#fff;cursor:pointer}
.e{color:#f04438;font-size:13px;margin-top:10px;min-height:16px}</style></head>
<body><form class="c" id="f"><div class="b">Uni<i>Share</i></div>
<input type="password" id="pw" autocomplete="current-password" autofocus>
<div class="e" id="err"></div><button type="submit">进入</button></form>
<script>
document.getElementById("f").addEventListener("submit", async function(ev){
  ev.preventDefault();
  const r = await fetch("/unlock", {method:"POST", headers:{"Content-Type":"application/json"},
    body: JSON.stringify({password: document.getElementById("pw").value})});
  if(r.ok){ location.href = "/"; }
  else{ document.getElementById("err").textContent = "密码不正确"; }
});
</script></body></html>"""


def _trust_token() -> str:
    return hmac.new(_ACCESS_PASSWORD.encode(), b"unishare-trust",
                    hashlib.sha256).hexdigest()


def _trusted(request: Request) -> bool:
    if not _ACCESS_PASSWORD:
        return True
    ck = request.cookies.get("us_trust")
    return bool(ck) and hmac.compare_digest(ck, _trust_token())


@app.middleware("http")
async def access_lock(request: Request, call_next):
    path = request.url.path
    if _trusted(request) or path.startswith(_PUBLIC_PREFIXES):
        return await call_next(request)
    if path.startswith("/api/"):
        return JSONResponse({"detail": "locked"}, status_code=403)
    return HTMLResponse(_UNLOCK_HTML)


@app.get("/unlock")
def unlock_page():
    return HTMLResponse(_UNLOCK_HTML)


@app.post("/unlock")
async def unlock_submit(request: Request):
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    pw = str((body or {}).get("password") or "")
    if not _ACCESS_PASSWORD or not hmac.compare_digest(pw, _ACCESS_PASSWORD):
        return JSONResponse({"ok": False}, status_code=401)
    resp = JSONResponse({"ok": True})
    resp.set_cookie("us_trust", _trust_token(), max_age=365 * 24 * 3600,
                    httponly=True, samesite="lax")
    return resp


# ---------------------------------------------------------------- 大盘指数
_spark_cache: dict = {}
_spark_lock = threading.Lock()
IDX_QUOTE_TTL = 10      # 实时报价缓存（秒）
IDX_SPARK_TTL = 900     # 一周分钟线迷你走势缓存（秒）
IDX_FAST_TTL = 5        # 纳指期货/比特币/黄金的快速刷新缓存（秒）
IDX_FAST_CODES = {"NQ=F", "BTCUSDT", "GC=F", "CL=F"}
_idx_fast_cache: dict = {"ts": 0.0, "data": []}
_idx_fast_lock = threading.Lock()


def _spark(item: dict) -> list:
    code = item["code"]
    now = time.time()
    with _spark_lock:
        hit = _spark_cache.get(code)
        if hit and now - hit[0] < IDX_SPARK_TTL:
            return hit[1]
    try:
        vals = providers.index_series(item)
    except Exception:  # noqa: BLE001
        vals = []
    with _spark_lock:
        _spark_cache[code] = (now, vals)
    return vals


@app.get("/api/indices")
def indices(fast: int = 0):
    if fast:
        with _idx_fast_lock:
            if _idx_fast_cache["data"] and time.time() - _idx_fast_cache["ts"] < IDX_FAST_TTL:
                return {"items": _idx_fast_cache["data"], "ts": _idx_fast_cache["ts"]}
        out = []
        for item in providers.INDICES:
            if item["code"] not in IDX_FAST_CODES:
                continue
            try:
                q = providers.index_quote(item)
            except Exception:  # noqa: BLE001
                q = None
            if q:
                out.append(q)
        with _idx_fast_lock:
            _idx_fast_cache.update({"ts": time.time(), "data": out})
        return {"items": out, "ts": _idx_fast_cache["ts"]}
    with _idx_lock:
        if _idx_cache["data"] and time.time() - _idx_cache["ts"] < IDX_QUOTE_TTL:
            return {"items": _idx_cache["data"], "ts": _idx_cache["ts"]}
    out = []
    for item in providers.INDICES:
        try:
            q = providers.index_quote(item)
        except Exception:  # noqa: BLE001
            q = None
        if q:
            q["series"] = _spark(item)
            out.append(q)
    with _idx_lock:
        _idx_cache.update({"ts": time.time(), "data": out})
    return {"items": out, "ts": _idx_cache["ts"]}



# ---------------------------------------------------------------- 回测池过滤
def _limitup_conds(p: dict) -> list[str]:
    """只显示涨停（仅回测池 daily_pass_lab 口径）：开关打开时仅保留 A 股
    主板且信号日涨幅 ≥9.8% 的行。主板前缀 = 沪 600/601/603/605 + 深
    000/001/002/003；创业板/科创与其他市场一律排除。chg 为百分数
    （信号日收盘/昨收 −1 ×100，池行实测口径）。en_limitup 缺省关
    （与 _on 的缺省开不同：缺省值由客户端默认设置 true 提供，服务端
    只在参数明确开启时才加条件，旧客户端不传参 = 不过滤）。"""
    if str(p.get("en_limitup")).lower() not in ("1", "true", "yes", "on"):
        return []
    return ["market = 'CN'",
            "substr(symbol, 1, 3) IN ('600','601','603','605',"
            "'000','001','002','003')",
            "chg >= 9.8"]


@app.post("/api/stars")
def stars(payload: dict = Body(...)):
    """按收藏的 (market, symbol) 取结果行，不受隐藏限制。"""
    raw = payload.get("items") or []
    pairs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    count_keys: set[tuple[str, str]] = set()  # 收藏数快照用（港股去零归一）
    for it in raw[:500]:
        if not isinstance(it, dict):
            continue
        mk = str(it.get("m") or "").strip().upper()
        sym = str(it.get("s") or "").strip()
        if mk not in MARKETS or not sym or (mk, sym) in seen:
            continue
        seen.add((mk, sym))
        pairs.append((mk, sym))
        count_keys.add((mk, sym.lstrip("0") if mk == "HK" else sym))
    if not pairs:
        return {"count": 0, "rows": [], "stamp": db.latest_stamp()}
    where = " OR ".join(["(market=? AND symbol=?)"] * len(pairs))
    args = [v for pair in pairs for v in pair]
    sort = str(payload.get("sort") or "mktcap_cny")
    order = "ASC" if str(payload.get("order") or "desc").lower() == "asc" else "DESC"
    safe_cols = {"pe_pctl", "pb_pctl", "ps_pctl", "mktcap_cny", "pe", "pb", "ps",
                 "symbol", "name", "close", "market", "trade_date", "ema144",
                 "bias", "chg", "amp30", "amount_cny", "fcf_cny", "kdj_j", "n_points"}
    sort_col = sort if sort in safe_cols else "mktcap_cny"
    with db.conn() as c:
        rows = [dict(r) for r in c.execute(
            f"SELECT * FROM results WHERE {where} ORDER BY {sort_col} {order}", args).fetchall()]
    for r in rows:
        r["mktcap_yi"] = round((r["mktcap_cny"] or 0) / 1e8, 1)
        r["amount_yi"] = round((r["amount_cny"] or 0) / 1e8, 2) if r.get("amount_cny") else None
    return {"count": len(rows), "rows": rows, "stamp": db.latest_stamp()}


@app.get("/api/search")
def search(q: str = Query("", max_length=40), limit: int = Query(12, ge=1, le=50)):
    """全市场代码 / 名称搜索：只看市值 ≥100 亿，不受隐藏限制。"""
    text = (q or "").strip()
    if not text:
        return {"q": text, "rows": []}
    up, low = text.upper(), text.lower()
    digits = text.lstrip("0") if text.isdigit() else ""   # HK 代码库里不带前导 0
    where = ["mktcap_cny >= ?",
             "(instr(upper(symbol), ?) > 0 OR instr(lower(name), ?) > 0"]
    args = [MIN_MKT_CAP_CNY, up, low]
    if digits:
        where[-1] += " OR symbol = ?"
        args.append(digits)
    where[-1] += ")"
    sql = ("SELECT market, symbol, name, currency, sector, trade_date, close,"
           " ema7, ema30, ema144, bias, chg, amp30, amount_cny, mktcap_cny,"
           " pe, pe_pctl, pb, pb_pctl, ps, ps_pctl, n_points, confidence"
           " FROM results WHERE " + " AND ".join(where) +
           " ORDER BY CASE"
           " WHEN upper(symbol) = ? THEN 0"
           " WHEN symbol = ? THEN 0"
           " WHEN substr(upper(symbol), 1, ?) = ? THEN 1"
           " WHEN instr(lower(name), ?) = 1 THEN 2"
           " ELSE 3 END, mktcap_cny DESC LIMIT ?")
    args += [up, digits, len(up), up, low, limit]
    with db.conn() as c:
        rows = [dict(r) for r in c.execute(sql, args).fetchall()]
    for r in rows:
        r["mktcap_yi"] = round((r["mktcap_cny"] or 0) / 1e8, 1)
        r["amount_yi"] = round(r["amount_cny"] / 1e8, 2) if r.get("amount_cny") else None
    if len(rows) < limit:
        # 兜底：不在指标表里的股票（新股历史不足等）从 securities 快照补，
        # 标记 watch=1，前端只展示 K 线，不带分位。
        seen = {(r["market"], r["symbol"]) for r in rows}
        wsql = ("SELECT market, symbol, name, currency, sector, mktcap_cny"
                " FROM securities WHERE mktcap_cny >= ?"
                " AND (instr(upper(symbol), ?) > 0 OR instr(lower(name), ?) > 0")
        wargs = [MIN_MKT_CAP_CNY, up, low]
        if digits:
            wsql += " OR symbol = ?"
            wargs.append(digits)
        wsql += ") ORDER BY mktcap_cny DESC LIMIT ?"
        wargs.append(limit)
        with db.conn() as c:
            extra = [dict(x) for x in c.execute(wsql, wargs).fetchall()]
        for s2 in extra:
            if (s2["market"], s2["symbol"]) in seen:
                continue
            rows.append({
                "market": s2["market"], "symbol": s2["symbol"],
                "name": s2["name"], "currency": s2["currency"],
                "sector": s2["sector"] or "", "trade_date": None,
                "close": None, "ema7": None, "ema30": None, "ema144": None,
                "bias": None, "chg": None, "amp30": None, "amount_cny": None,
                "mktcap_cny": s2["mktcap_cny"],
                "pe": None, "pe_pctl": None, "pb": None, "pb_pctl": None,
                "ps": None, "ps_pctl": None, "n_points": None,
                "confidence": None, "watch": 1,
                "mktcap_yi": round((s2["mktcap_cny"] or 0) / 1e8, 1),
                "amount_yi": None,
            })
            if len(rows) >= limit:
                break
    return {"q": text, "rows": rows}


_news_cache: dict = {"ts": 0.0, "items": []}
_news_pool: list = []
_news_pool_loaded = False
_news_lock = threading.Lock()


def _news_load_pool() -> None:
    global _news_pool, _news_pool_loaded
    if _news_pool_loaded:
        return
    try:
        _news_pool = db.kv_get("news_pool_v1", []) or []
    except Exception:  # noqa: BLE001
        _news_pool = []
    _news_pool_loaded = True


def _news_fetch_merge() -> None:
    """拉一次金十最新快讯并入滚动池：池中只留近 12 小时的「重要/爆」
    中文短快讯（≤120 字），按 id 去重。单次快讯接口只覆盖最近
    十几分钟，10 小时的量全靠这样持续攒。"""
    import re as _re
    import urllib.request as _rq
    from datetime import timedelta as _td
    from datetime import timezone as _tz

    from .config import USER_AGENT
    req = _rq.Request("https://www.jin10.com/flash_newest.js",
                      headers={"User-Agent": USER_AGENT,
                               "Referer": "https://www.jin10.com/"})
    raw = _rq.urlopen(req, timeout=10).read().decode("utf-8", "ignore")
    arr = json.loads(raw[raw.index("["):raw.rindex("]") + 1])
    bj = _tz(_td(hours=8))
    # 先整批解析（不限语种/重要性），供「双语同发」热度判定用：
    # 金十对国际电讯稿会中英文几乎同时各推一条，这是源里唯一能把
    # 「大新闻」和普通重要快讯区分开的信号（网页源没有阅读量，
    # tags 恒为空、所谓「爆」从这个源根本取不到）。
    parsed = []
    for x in arr:
        _text = _re.sub(r"<[^>]+>", "",
                        ((x.get("data") or {}).get("content") or "")).strip()
        if not _text:
            continue
        try:
            _ts = datetime.strptime(str(x.get("time") or ""),
                                    "%Y-%m-%d %H:%M:%S") \
                .replace(tzinfo=bj).timestamp()
        except Exception:  # noqa: BLE001
            continue
        parsed.append({"text": _text, "ts": _ts,
                       "cjk": 1 if _re.search(r"[\u4e00-\u9fff]", _text) else 0,
                       "important": 1 if x.get("important") else 0,
                       "raw": x})
    fresh = []
    for p0 in parsed:
        x = p0["raw"]
        text = p0["text"]
        if len(text) > 120 or not p0["cjk"]:
            continue
        wire = 1 if any((not q["cjk"]) and abs(q["ts"] - p0["ts"]) <= 10
                        for q in parsed) else 0
        hot = p0["important"]
        _tag = str((x.get("data") or {}).get("tag") or "")
        _tags = x.get("tags") or []
        bao = 1 if ("爆" in _tag
                    or any("爆" in str(_t) for _t in _tags)) else 0
        if not bao:
            for _k in ("hot", "is_hot", "level", "grade"):
                _v = x.get(_k)
                if isinstance(_v, (int, float)) and _v >= 2:
                    bao = 1
                    break
        if not (hot or bao):
            continue
        fresh.append({"id": str(x.get("id") or ""), "ts": p0["ts"],
                      "text": text, "hot": hot, "bao": bao, "wire": wire})
    if not fresh:
        return
    with _news_lock:
        _news_load_pool()
        seen = {p["id"] for p in _news_pool if p.get("id")}
        for p in fresh:
            key = p["id"] or f'{p["ts"]}|{p["text"][:20]}'
            if key not in seen:
                p["id"] = key
                _news_pool.append(p)
                seen.add(key)
        cutoff = time.time() - 12 * 3600
        _news_pool[:] = [p for p in _news_pool if p["ts"] >= cutoff]
        try:
            db.kv_set("news_pool_v1", _news_pool)
        except Exception:  # noqa: BLE001
            pass


def _news_loop() -> None:
    while True:
        try:
            _news_fetch_merge()
        except Exception:  # noqa: BLE001
            pass
        time.sleep(120)


def _news_start() -> None:
    threading.Thread(target=_news_loop, daemon=True).start()


@app.get("/api/news")
def news():
    """金十快讯 digest：过去 10 小时（东京时间整点分桶），每小时只
    保留热度最高的一条。热度口径：金十网页源没有阅读
    量、tags 恒空，「爆」取不到；能用的信号只有两个——①wire：
    国际电讯稿中英文 10 秒内同发（抓取时判定，见 _news_fetch_merge），
    ②follow：同一事件在同小时内被后续跟进推送（清洗稿头后前 8 字
    相同计一次）。排序键 =（爆， wire*2+follow， 重要， 时间）。
    只要中文简短快讯（≤120 字）。池子由后台线程每 120 秒攒。
    前端把这批精选整条标红。"""
    import re as _re
    from datetime import timedelta as _td
    from datetime import timezone as _tz

    def _pfx(t):
        t = _re.sub(r"^【[^】]*】", "", t or "")
        t = _re.sub(r"^金十数据\d+月\d+日讯[，、]?", "", t)
        return t[:8]

    now = time.time()
    if _news_cache["items"] and now - _news_cache["ts"] < 120:
        return {"items": _news_cache["items"]}
    with _news_lock:
        _news_load_pool()
        pool = list(_news_pool)
    jst = _tz(_td(hours=9))
    cur = datetime.fromtimestamp(now, jst).replace(minute=0, second=0,
                                                   microsecond=0)
    items = []
    for h in range(10):
        b0 = (cur - _td(hours=h)).timestamp()
        b1 = b0 + 3600
        cand = [p for p in pool if b0 <= p["ts"] < b1]
        if not cand:
            continue

        def _heat(q):
            fol = sum(1 for o in cand
                      if o is not q and _pfx(o["text"]) == _pfx(q["text"]))
            return (q.get("bao", 0), q.get("wire", 0) * 2 + min(fol, 2),
                    q.get("hot", 0), q["ts"])

        p = max(cand, key=_heat)
        items.append({
            "t": datetime.fromtimestamp(p["ts"], jst).strftime("%H:%M"),
            "text": p["text"], "hot": p["hot"], "bao": p["bao"]})
    if items:
        _news_cache.update({"ts": now, "items": items})
        return {"items": items}
    return {"items": _news_cache["items"]}


# 大事日历：只收四类真大事，统一 ★5。日期为官方日程（美联储 FOMC
# 会议日历 + BLS 发布日程，2026-11-24 核对，覆盖至 2027 年底）；
# 时刻为美东时间（BLS 08:30、FOMC 声明 14:00），接口内换算东京时间。
_BIG_EVENTS: list = []
for _d in ("2026-12-04",
           "2027-01-08", "2027-02-05", "2027-03-05", "2027-04-02",
           "2027-05-07", "2027-06-04", "2027-07-02", "2027-08-06",
           "2027-09-03", "2027-10-08", "2027-11-05", "2027-12-03"):
    _BIG_EVENTS.append((_d, "08:30", "美国非农就业人口变动"))
    _BIG_EVENTS.append((_d, "08:30", "美国失业率"))
for _d in ("2026-12-10",
           "2027-01-13", "2027-02-11", "2027-03-10", "2027-04-13",
           "2027-05-12", "2027-06-10", "2027-07-14", "2027-08-11",
           "2027-09-14", "2027-10-14", "2027-11-10", "2027-12-10"):
    _BIG_EVENTS.append((_d, "08:30", "美国CPI"))
for _d in ("2026-12-09",
           "2027-01-27", "2027-03-17", "2027-04-28", "2027-06-09",
           "2027-07-28", "2027-09-15", "2027-11-17"):
    _BIG_EVENTS.append((_d, "14:00", "美联储议息会议"))


def _et_to_tokyo(d, hh: int, mm: int):
    """美东日期+时刻 -> 东京 datetime。夏令时按美国规则推算
    （3 月第二个周日开始、11 月第一个周日结束），不依赖 tzdata。"""
    import datetime as _dt

    def nth_sunday(year: int, month: int, n: int) -> int:
        first = _dt.date(year, month, 1)
        return 1 + (6 - first.weekday()) % 7 + 7 * (n - 1)

    dst = _dt.date(d.year, 3, nth_sunday(d.year, 3, 2)) <= d < \
        _dt.date(d.year, 11, nth_sunday(d.year, 11, 1))
    et = _dt.datetime(d.year, d.month, d.day, hh, mm,
                      tzinfo=_dt.timezone(_dt.timedelta(hours=-4 if dst else -5)))
    return et.astimezone(_dt.timezone(_dt.timedelta(hours=9)))


@app.get("/api/calendar")
def calendar():
    """未来 42 天大事日历：非农、失业率、CPI、美联储议息会议，统一 ★5，
    时间为东京时间。数据为内置官方日程表，不依赖外部接口。"""
    import datetime as _dt

    tyo = _dt.timezone(_dt.timedelta(hours=9))
    today = _dt.datetime.now(tyo).date()
    last = today + _dt.timedelta(days=41)
    days_map: dict = {}
    for ds, hm, title in _BIG_EVENTS:
        d = _dt.date.fromisoformat(ds)
        hh, mm = int(hm[:2]), int(hm[3:])
        t = _et_to_tokyo(d, hh, mm)
        if today <= t.date() <= last:
            days_map.setdefault(t.strftime("%Y-%m-%d"), []).append({
                "t": t.strftime("%H:%M"), "star": 5,
                "title": title, "country": "美国",
            })
    for v in days_map.values():
        v.sort(key=lambda e: e["t"])
    return {"today": today.isoformat(), "days": days_map}


# ---------------------------------------------------------------- 回测名单
# 回测样本池 daily_pass_lab：历史信号行（日期/市场/代码 + 信号日特征），
# 经 /api/admin/import-labpass 导入；回测页随机抽取、逐日播放。


def _bt_ensure():
    with db.conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS daily_pass_lab "
                  "(date TEXT NOT NULL, market TEXT NOT NULL, symbol TEXT NOT NULL, "
                  "name TEXT, PRIMARY KEY (date, market, symbol))")
        c.execute("CREATE TABLE IF NOT EXISTS bt_ban "
                  "(market TEXT NOT NULL, symbol TEXT NOT NULL, date TEXT NOT NULL, "
                  "PRIMARY KEY (market, symbol, date))")
        c.execute("CREATE TABLE IF NOT EXISTS bt_drawn "
                  "(market TEXT NOT NULL, symbol TEXT NOT NULL, "
                  "n INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (market, symbol))")
        _lab_cols = [r[1] for r in c.execute(
            "PRAGMA table_info(daily_pass_lab)")]
        for _col in ("chg", "pe", "pe_pctl", "pb_pctl", "ps_pctl", "mktcap_cny", "amount_cny", "kdj_j", "fcf_cny"):
            if _col not in _lab_cols:
                c.execute(f"ALTER TABLE daily_pass_lab ADD COLUMN {_col} REAL")
        c.execute("CREATE INDEX IF NOT EXISTS idx_lab_date "
                  "ON daily_pass_lab(date)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_lab_mkt_date "
                  "ON daily_pass_lab(market, date)")


@app.post("/api/admin/import-labpass")
def import_labpass(payload = Body(...)):
    """回测信号池（daily_pass_lab）导入：回测页专用。
    整表替换（规则一改就重导，旧行不留）。
    2026-12-07 v318：payload 可为 {"rows": [...], "append": true} 分片追加，
    首片不带 append（整表替换），后续片带 append 只插入，避免大池子
    一次性传 20 万行把小内存服务器撑爆。"""
    if isinstance(payload, dict):
        rows = payload.get("rows") or []
        append = bool(payload.get("append"))
    else:
        rows = payload or []
        append = False
    _bt_ensure()
    _mcols = ("chg", "pe", "pe_pctl", "pb_pctl", "ps_pctl", "mktcap_cny", "amount_cny", "kdj_j", "fcf_cny")

    def _mf(v):
        try:
            f = float(v)
        except (TypeError, ValueError):
            return None
        return None if f != f else f

    n = 0
    with db.conn() as c:
        if not append:
            c.execute("DELETE FROM daily_pass_lab")
        for r in rows:
            cur = c.execute(
                "INSERT OR IGNORE INTO daily_pass_lab(date, market, symbol, name, "
                + ", ".join(_mcols) + ") VALUES(?,?,?,?"
                + ",?" * len(_mcols) + ")",
                (str(r["date"]), str(r["market"]), str(r["symbol"]),
                 str(r.get("name") or r["symbol"]))
                + tuple(_mf(r.get(k)) for k in _mcols))
            n += cur.rowcount
        total = c.execute("SELECT COUNT(*) FROM daily_pass_lab").fetchone()[0]
    return {"ok": True, "inserted": n, "pool_total": total}


@app.get("/api/admin/db-export")
def db_export():
    """整库导出（本地跑批用）：流式返回 screener.db 当前文件。"""
    from .config import DB_PATH as _DBP
    return FileResponse(_DBP, media_type="application/octet-stream",
                        filename="screener.db")


@app.post("/api/admin/import-lv")
def import_lv(payload: dict = Body(...)):
    """低估值策略截面数据回传：整表替换 lv_rows。"""
    rows = payload.get("rows") or []
    if not isinstance(rows, list):
        raise HTTPException(400, "bad payload")
    idx_r60 = payload.get("idx_r60")
    db.replace_lv_rows(rows, idx_r60=idx_r60)
    return {"ok": True, "rows": len(rows), "idx_r60": idx_r60}


@app.get("/api/lv")
def lv_list():
    rows = db.get_lv_rows()
    asof = max((r.get("asof") or "" for r in rows), default="")
    return {"asof": asof, "idx_r60": db.kv_get("lv_idx_r60"), "rows": rows}


@app.get("/api/admin/labpass")
def labpass_list():
    _bt_ensure()
    with db.conn() as c:
        rows = c.execute(
            "SELECT date, market, symbol, name FROM daily_pass_lab "
            "ORDER BY date, market, symbol").fetchall()
    return {"rows": [{"date": d, "market": m, "symbol": s, "name": n}
                     for d, m, s, n in rows]}


@app.get("/api/backtest/random")
def backtest_random(request: Request, pool: str = Query("main"),
                    tier: str = Query("")):
    """加权抽取：同一只股票每被抽中一次，之后权重 ×1/5（按股票计，
    bt_drawn 持久计数），刷过的越来越难再刷到，但不会彻底消失。
    pool=lab 时从回测信号池抽（手机单股模式用）。
    flt=1 时按请求里的面板设置先过滤再抽（2026-12-07 v305：旧版靠
    客户端重抽 25 次 + 兜底接受，设置一严约半数抽到不符合的股）。"""
    _bt_ensure()
    table = "daily_pass_lab"
    _flt_sql = ""
    if request.query_params.get("flt") == "1":
        _conds = _limitup_conds(dict(request.query_params))
        if _conds:
            _flt_sql = " AND " + " AND ".join(_conds)
    with db.conn() as c:
        if not c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]:
            # 池表本身为空（如云端：回测池在 PC 本地）与过滤后为 0 区分开
            return {"ok": False, "pool_empty": True}
        latest = c.execute(f"SELECT MAX(date) FROM {table}").fetchone()[0]
        if not latest:
            return {"ok": False}
        cutoff = (datetime.strptime(latest, "%Y-%m-%d")
                  - pd.Timedelta(days=1460)).strftime("%Y-%m-%d")
        upper = (datetime.strptime(latest, "%Y-%m-%d")
                 - pd.Timedelta(days=30)).strftime("%Y-%m-%d")
        _tier_sql = (" AND market = 'CN'" if tier == "cn"
                     else " AND market <> 'CN'" if tier == "other" else "")
        _mcols = ("chg", "pe", "pe_pctl", "pb_pctl", "ps_pctl", "mktcap_cny", "amount_cny", "kdj_j", "fcf_cny")
        rows = c.execute(
            f"SELECT date, market, symbol, name, {', '.join(_mcols)} FROM {table} "
            f"WHERE date >= ? AND date <= ?{_tier_sql}{_flt_sql} AND NOT EXISTS (SELECT 1 FROM bt_ban b "
            f"WHERE b.market = {table}.market "
            f"AND b.symbol = {table}.symbol AND b.date = {table}.date) "
            f"ORDER BY RANDOM() LIMIT 400",
            (cutoff, upper)).fetchall()
        if not rows:
            return {"ok": False}
        drawn = {(m, s): n for m, s, n in
                 c.execute("SELECT market, symbol, n FROM bt_drawn")}
        weights = [0.2 ** drawn.get((r[1], r[2]), 0) for r in rows]
        row = random.choices(rows, weights=weights, k=1)[0]
        c.execute("INSERT INTO bt_drawn(market, symbol, n) VALUES(?,?,1) "
                  "ON CONFLICT(market, symbol) DO UPDATE SET n = n + 1",
                  (row[1], row[2]))
    _pt = _ps = None
    with db.conn() as c:
        _pt = c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        _ps = c.execute(
            f"SELECT COUNT(DISTINCT market || '|' || symbol) FROM {table}"
        ).fetchone()[0]
    _out = {"ok": True, "date": row[0], "market": row[1],
            "symbol": row[2], "name": row[3],
            "pool_total": _pt, "pool_symbols": _ps}
    for _k, _v in zip(_mcols, row[4:]):
        _out[_k] = _v
    return _out


@app.post("/api/backtest/ban")
async def backtest_ban(request: Request):
    _bt_ensure()
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    m = str((body or {}).get("market") or "")
    sym = str((body or {}).get("symbol") or "")
    d = str((body or {}).get("date") or "")
    if not (m and sym and d):
        return {"ok": False}
    with db.conn() as c:
        c.execute("INSERT OR IGNORE INTO bt_ban (market, symbol, date) "
                  "VALUES (?,?,?)", (m, sym, d))
    return {"ok": True}


@app.get("/api/backtest/session")
def backtest_session(tier: str = Query("")):
    """按日多股回测：随机抽一个起始日（池内
    最近 30 天不抽、回溯 1460 天），返回从起始日起全部有选股的日期
    及每日名单（已剔除拉黑）。客户端逐日推进、名单刷新、持仓跨日
    保留，股票一律用随机代码显示。tier=cn 只 A 股、other 只其他市场。"""
    return _bt_session("daily_pass_lab", tier)


@app.get("/api/lab/session")
def lab_session(request: Request, tier: str = Query("")):
    """回测名单：来自 daily_pass_lab；透传回测设置，服务端先过滤再回传
    （大池子下客户端全量拉取不可行）。"""
    return _bt_session("daily_pass_lab", tier, dict(request.query_params))


@app.get("/api/lab/count")
def lab_count(en_limitup: bool = Query(False)):
    """回测池按当前回测设置过滤后的条数（v338 起回测设置与实盘分开，
    只剩「只显示涨停」一项；旧面板参数一律不再受理）。"""
    _bt_ensure()
    conds = _limitup_conds({"en_limitup": en_limitup})
    where = " AND ".join(conds) if conds else "1=1"
    with db.conn() as c:
        total = c.execute("SELECT COUNT(*) FROM daily_pass_lab").fetchone()[0]
        n = c.execute(
            f"SELECT COUNT(*) FROM daily_pass_lab WHERE {where}").fetchone()[0]
        syms = c.execute(
            "SELECT COUNT(DISTINCT market || '/' || symbol) "
            f"FROM daily_pass_lab WHERE {where}").fetchone()[0]
    return {"ok": True, "pool_total": total, "pool_filtered": n,
            "pool_symbols": syms, "pool_empty": total == 0}


@app.post("/api/lab/pack")
def lab_pack(body: dict):
    """实验回测数据包：按名单批量返回日线（裁到 since 之后），
    客户端开局一次取齐，之后看图/推进全走本地缓存，不再逐只请求。"""
    import gzip as _gzip
    items = (body or {}).get("items") or []
    since = str((body or {}).get("since") or "")

    def _one(it):
        m, s = str(it.get("market")), str(it.get("symbol"))
        try:
            bars = kline(m, s, n=2000, interval="1d").get("bars") or []
        except Exception:  # noqa: BLE001
            bars = []
        if since:
            cut = [b for b in bars if b["d"] >= since]
            bars = cut or bars[-60:]
        return f"{m}|{s}", bars

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=8) as ex:
        out = dict(ex.map(_one, items[:400]))
    raw = json.dumps({"pack": out}).encode()
    return Response(content=_gzip.compress(raw, 6),
                    media_type="application/json",
                    headers={"Content-Encoding": "gzip"})


def _bt_session(table: str, tier: str = "", params: dict | None = None):
    _bt_ensure()
    _mcols = ("chg", "pe", "pe_pctl", "pb_pctl", "ps_pctl", "mktcap_cny", "amount_cny", "kdj_j", "fcf_cny")
    _conds = []
    if params is not None:
        # v338 起回测设置与实盘分开，服务端过滤只认「只显示涨停」一项
        _conds = _limitup_conds(params)
    _tier_sql = ("market = 'CN'" if tier == "cn"
                 else "market <> 'CN'" if tier == "other" else "")
    _where = " AND ".join([x for x in [_tier_sql] + _conds if x]) or "1=1"
    with db.conn() as c:
        pool_total = c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        pool_symbols = c.execute(
            f"SELECT COUNT(DISTINCT market || '|' || symbol) FROM {table}"
        ).fetchone()[0]
        dates = [r[0] for r in c.execute(
            f"SELECT DISTINCT date FROM {table} WHERE {_where} ORDER BY date")]
        bans = {(b[0], b[1], b[2]) for b in c.execute(
            "SELECT market, symbol, date FROM bt_ban").fetchall()}
    if not dates:
        if not pool_total:
            return {"ok": False, "pool_empty": True}
        return {"ok": False}
    latest = dates[-1]
    cutoff = (datetime.strptime(latest, "%Y-%m-%d")
              - pd.Timedelta(days=1460)).strftime("%Y-%m-%d")
    upper = (datetime.strptime(latest, "%Y-%m-%d")
             - pd.Timedelta(days=30)).strftime("%Y-%m-%d")
    starts = [d for d in dates if cutoff <= d <= upper and d < latest]
    if not starts:
        return {"ok": False}
    start = random.choice(starts)
    with db.conn() as c:
        rows = c.execute(
            f"SELECT date, market, symbol, name, {', '.join(_mcols)} "
            f"FROM {table} WHERE {_where} AND date >= ? ORDER BY date",
            (start,)).fetchall()
    _CAP = 50000  # 体量护栏：整日为单位截断，防客户端/服务器被撑爆
    by = {}
    _n = 0
    for r in rows:
        d, m, s2, n = r[0], r[1], r[2], r[3]
        if (m, s2, d) in bans:
            continue
        if d not in by and _n >= _CAP:
            break
        _row = {"market": m, "symbol": s2, "name": n}
        for _k, _v in zip(_mcols, r[4:]):
            _row[_k] = _v
        by.setdefault(d, []).append(_row)
        _n += 1
    days = [{"date": d, "rows": by[d]} for d in dates
            if d >= start and d in by]
    if not days:
        return {"ok": False}
    return {"ok": True, "start": start, "days": days,
            "pool_total": pool_total, "pool_symbols": pool_symbols}


# ---------------------------------------------------------------- K 线
# K 线服务端缓存：日线数据盘中变化慢，没必要每次点开都现拉上游（新浪/东财/Yahoo）。
# 缓存整段（取数恒为 420 根），按请求 n 切片返回；空结果不缓存。
_KCACHE: dict = {}


def _kcache_get(key, ttl):
    ent = _KCACHE.get(key)
    if ent and time.time() - ent[0] < ttl:
        return ent[1]
    return None


def _kcache_put(key, val):
    if len(_KCACHE) > 300:
        _KCACHE.clear()
    _KCACHE[key] = (time.time(), val)


@app.get("/api/kline/{market}/{symbol}")
def kline(market: str, symbol: str, n: int = Query(180, ge=30, le=2100),
          interval: str = Query("1d")):
    key = ("K", market, symbol, interval)
    full = _kcache_get(key, 120 if interval == "60m" else 300)
    if full is None:
        try:
            df = (providers.stock_intraday(market, symbol) if interval == "60m"
                  else providers.kline_bars(market, symbol, 420))
        except Exception:  # noqa: BLE001
            df = None
        if df is None or df.empty:
            return {"market": market, "symbol": symbol, "bars": [], "ema": {}}
        df = df.dropna(subset=["close"]).reset_index(drop=True)
        bars = [{
            "d": str(r.date)[:16] if interval != "1d" else str(r.date)[:10],
            "o": float(r.open), "h": float(r.high),
            "l": float(r.low), "c": float(r.close),
            "v": float(r.volume) if r.volume is not None and r.volume == r.volume else 0.0,
        } for r in df.itertuples(index=False)]
        if interval == "1d":
            # 本地 bars 表有更长历史（2000 天回填）时垫在上游帧前面：
            # 按日期合并、上游覆盖重叠段（复权口径以最新抓取为准），
            # EMA 在合并后的全长序列上重算才是收敛值。
            try:
                stored = db.load_bars(market, symbol, 2100)
            except Exception:  # noqa: BLE001
                stored = []
            if stored:
                by_d = {r["date"]: {"d": r["date"], "o": r["open"],
                                    "h": r["high"], "l": r["low"],
                                    "c": r["close"], "v": r["volume"] or 0.0}
                        for r in stored if r["close"] is not None}
                for b in bars:
                    by_d[b["d"]] = b
                merged = [by_d[d] for d in sorted(by_d)]
                if len(merged) > len(bars):
                    bars = merged
            if len(bars) < n:
                # 本地历史不够长：同源长历史垫底（kline_bars_long，与短帧同口径），
                # 已有帧覆盖重叠段，EMA 在合并后的全长序列上重算。
                try:
                    ldf = providers.kline_bars_long(market, symbol, n)
                except Exception:  # noqa: BLE001
                    ldf = None
                if ldf is not None and not ldf.empty:
                    by_d = {str(r.date)[:10]: {"d": str(r.date)[:10],
                            "o": float(r.open), "h": float(r.high),
                            "l": float(r.low), "c": float(r.close),
                            "v": float(r.volume) if r.volume is not None and r.volume == r.volume else 0.0}
                            for r in ldf.itertuples(index=False)
                            if r.close is not None and r.close == r.close}
                    for b in bars:
                        by_d[b["d"]] = b
                    merged = [by_d[d] for d in sorted(by_d)]
                    if len(merged) > len(bars):
                        bars = merged
        closes = pd.Series([b["c"] for b in bars], dtype=float)

        def _ema(span: int) -> list:
            return [None if v != v else round(float(v), 3)
                    for v in closes.ewm(span=span, adjust=False, min_periods=max(5, min(span, 20))).mean()]

        ema = {"ema7": _ema(7), "ema30": _ema(30), "ema144": _ema(144), "ema169": _ema(169)}
        full = {"bars": bars, "ema": ema}
        _kcache_put(key, full)

    start = max(0, len(full["bars"]) - n)
    return {
        "market": market, "symbol": symbol,
        "bars": full["bars"][start:],
        "ema": {k: v[start:] for k, v in full["ema"].items()},
    }


@app.get("/api/index_kline")
def index_kline(code: str = Query(...), sina: str = Query(""), n: int = Query(600, ge=30, le=1600),
                interval: str = Query("1d")):
    key = ("I", code, sina, interval)
    hit = _kcache_get(key, 300 if interval == "1d" else 60)
    if hit is not None:
        return hit
    item = providers.index_item(code, sina)
    try:
        if interval == "1d":
            df = providers.index_bars(code, sina or item.get("sina") or "", 1300, item.get("yh") or "")
        else:
            df = providers.index_intraday(item, interval)
    except Exception:  # noqa: BLE001
        df = None
    if df is None or df.empty:
        return {"code": code, "bars": [], "ema": {}}
    df = df.dropna(subset=["close"]).reset_index(drop=True)
    closes = df["close"].astype(float)

    def _ema(span: int) -> list:
        return [None if v != v else round(float(v), 3)
                for v in closes.ewm(span=span, adjust=False, min_periods=max(5, min(span, 20))).mean()]

    ema = {"ema7": _ema(7), "ema30": _ema(30), "ema144": _ema(144), "ema169": _ema(169)}
    bars = [{"d": str(r.date)[:16] if interval != "1d" else str(r.date)[:10],
             "o": float(r.open), "h": float(r.high),
             "l": float(r.low), "c": float(r.close),
             "v": float(r.volume) if r.volume is not None and r.volume == r.volume else 0.0}
            for r in df.itertuples(index=False)]
    out = {"code": code, "interval": interval, "bars": bars, "ema": ema}
    _kcache_put(key, out)
    return out


@app.get("/api/btc_liqmap")
def btc_liqmap(range: str = Query("24h")):
    try:
        return providers.btc_liq_heatmap(range)
    except Exception:  # noqa: BLE001
        return {"error": "failed"}


# ---------------------------------------------------------------- 本地数据包
from . import datapack as _datapack  # noqa: E402


@app.get("/api/datapack/meta")
def datapack_meta():
    return _datapack.meta()


@app.get("/api/datapack/full")
def datapack_full():
    if not _datapack.PACK_PATH.exists():
        raise HTTPException(status_code=404, detail="数据包尚未生成")
    return FileResponse(_datapack.PACK_PATH, media_type="application/gzip",
                        filename="datapack.json.gz")


@app.get("/api/datapack/inc")
def datapack_inc(since: str = Query(...)):
    return Response(content=_datapack.gzip_bytes(_datapack.build_inc(since)),
                    media_type="application/gzip")


@app.post("/api/datapack/backfill")
def datapack_backfill(n: int = Query(250, ge=1, le=1000),
                      rebuild: int = Query(1)):
    started = _datapack.start_backfill(n, rebuild=bool(rebuild))
    return {"started": started, "state": _datapack.meta().get("state")}


@app.post("/api/datapack/rebuild")
def datapack_rebuild():
    threading.Thread(target=_datapack.build_full, daemon=True).start()
    return {"started": True}


# ---------------------------------------------------------------- 指数估值
from . import indexval as _indexval  # noqa: E402

_idxval_cache: dict = {}


@app.get("/api/indexval")
def indexval(code: str = Query(...)):
    hit = _idxval_cache.get(code)
    if hit and time.time() - hit[0] < 3600:
        return hit[1]
    payload = _indexval.get_payload(code)
    _idxval_cache[code] = (time.time(), payload)
    return payload


@app.post("/api/refresh-indexval")
def refresh_indexval():
    _idxval_cache.clear()
    return _indexval.refresh()


@app.post("/api/admin/futu-names")
def futu_names(market: str = Query(...)):
    """把某市场 securities/results 的英文名换成富途简体中文名（已有中文名不覆盖）。"""
    secs = db.load_securities(market)
    if not secs:
        return {"ok": False, "msg": "no securities"}
    names = _indexval.fetch_sc_names(market, [s["symbol"] for s in secs])
    updated = 0
    samples = []
    with db.conn() as c:
        for s in secs:
            sc = names.get(s["symbol"])
            if not sc or sc == s["name"]:
                continue
            if any("\u4e00" <= ch <= "\u9fff" for ch in (s["name"] or "")):
                continue
            c.execute("UPDATE securities SET name=? WHERE market=? AND symbol=?",
                      (sc, market, s["symbol"]))
            c.execute("UPDATE results SET name=? WHERE market=? AND symbol=?",
                      (sc, market, s["symbol"]))
            updated += 1
            if len(samples) < 8:
                samples.append({"symbol": s["symbol"], "name": sc})
    return {"ok": True, "market": market, "total": len(secs),
            "got": len(names), "updated": updated, "samples": samples}


@app.post("/api/reject")
def reject(market: str = Query(...), symbol: str = Query(...), name: str = Query("")):
    td = db.market_last_date(market) or datetime.now().date().isoformat()
    db.add_reject(market, symbol, name, td)
    return {"ok": True, "market": market, "symbol": symbol, "rejected_on": td, "keep_days": 1}


@app.delete("/api/reject")
def unreject(market: str = Query(...), symbol: str = Query(...)):
    db.remove_reject(market, symbol)
    return {"ok": True}


@app.get("/api/rejects")
def list_rejects():
    items = db.list_active_rejects()
    return {"hidden": [f"{x['market']}/{x['symbol']}" for x in items], "items": items}


@app.get("/api/series/{market}/{symbol}")
def series(market: str, symbol: str):
    rows = db.load_series(market, symbol, limit=2000)
    if market in ("JP", "KR") and rows:
        # JP/KR 的 series 表只存 close（估值由 build_val_df 按 TTM 基本面
        # 实时重算，跑批同口径）；原样返回会让详情页估值图停在种子数据的
        # 边缘日期。这里把重算的 pe/pb/ps 按日期叠加回行里。
        try:
            from . import engine
            df = engine.build_val_df(market, symbol)
            if df is not None and not df.empty:
                comp = {str(r.date)[:10]: r for r in df.itertuples(index=False)}
                for row in rows:
                    c = comp.get(str(row["date"])[:10])
                    if c is None:
                        continue
                    for col in ("pe", "pb", "ps"):
                        v = getattr(c, col, None)
                        if v is not None and v == v:
                            row[col] = float(v)
        except Exception:  # noqa: BLE001
            pass
    return {"market": market, "symbol": symbol, "rows": rows}


_batch_lock = threading.Lock()


def _run_batch(mks: list, refetch: bool, repair: bool) -> None:
    """在服务进程内跑批，不再另起一个 pandas 进程：512MB 机器上服务进程
    与跑批进程两份 pandas 叠加是 2026-11-25 晨间假死的元凶。
    日志沿用 data/run_daily.log；结束释放 _batch_lock。"""
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    try:
        logf = open(root / "data" / "run_daily.log", "a", buffering=1)
    except Exception:  # noqa: BLE001
        logf = None

    def log(msg: str) -> None:
        if logf:
            try:
                logf.write(msg + "\n")
            except Exception:  # noqa: BLE001
                pass

    try:
        from . import engine
        db.init_db()
        if repair and not refetch:
            for m in mks:
                db.clear_fetched(m)
        log(f"[{time.strftime('%H:%M:%S')}] 开始抓取（进程内）：{', '.join(mks)}"
            + ("（强制重抓）" if refetch else "（修复刷新）" if repair else ""))
        for m in mks:
            t0 = time.time()
            try:
                r = engine.run_market(m, refetch=refetch)
                log(f"  {m}：候选 {r['total']}，覆盖 {r['covered']}，"
                    f"用时 {time.time() - t0:.0f}s")
            except Exception as e:  # noqa: BLE001
                log(f"  {m} 失败：{type(e).__name__}: {e}")
        log(f"[{time.strftime('%H:%M:%S')}] 全部完成")
    except Exception as e:  # noqa: BLE001
        log(f"跑批线程异常：{type(e).__name__}: {e}")
    finally:
        _batch_lock.release()
        if logf:
            logf.close()


@app.post("/api/refresh-data")
def refresh_data(markets: str = Query("CN,HK,JP,KR"), refetch: int = Query(0),
                 repair: int = Query(0)):
    """触发一次跑批：服务进程内的后台线程执行，与定时任务共用同一把锁，
    已有跑批时不重复触发。refetch=1 时强制重抓（绕过「当日已抓」跳过，
    用于修复已落库的错价）；repair=1 先清当日抓取标记再刷新。"""
    valid = ("CN", "HK", "JP", "KR", "US")
    mks = [m.strip().upper() for m in markets.split(",") if m.strip().upper() in valid]
    if not mks:
        return {"started": False, "reason": "no valid market"}
    if not _batch_lock.acquire(blocking=False):
        return {"started": False, "reason": "already running"}
    threading.Thread(target=_run_batch, args=(mks, bool(refetch), bool(repair)),
                     daemon=True).start()
    return {"started": True, "markets": mks, "refetch": bool(refetch),
            "repair": bool(repair)}


@app.get("/api/earnings")
def earnings(market: str = Query(""), symbol: str = Query("")):
    """未来一周内的财报日（目前仅美股：Nasdaq 官方日历）。"""
    if market != "US" or not symbol:
        return {"date": None}
    try:
        return {"date": providers.next_us_earnings(symbol)}
    except Exception:  # noqa: BLE001
        return {"date": None}


@app.get("/api/health")
def health():
    import re
    from pathlib import Path
    ver = 0
    try:
        m = re.search(r"unishare-v(\d+)", (Path(__file__).resolve().parent.parent / "web" / "sw.js").read_text(encoding="utf-8"))
        if m:
            ver = int(m.group(1))
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "ts": datetime.now().isoformat(timespec="seconds"), "ver": ver}


@app.on_event("startup")
def _startup() -> None:
    _news_start()


def serve() -> None:
    import uvicorn

    db.init_db()
    uvicorn.run(app, host="127.0.0.1", port=8765, log_level="info")
