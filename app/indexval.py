"""指数估值分位：PE/PB 历史序列 + 当前分位，供指数详情页画分位图。

主数据源：富途 OpenAPI（webapi.futunn.com）valuation/detail——指数级
PE/PB 日频历史（10 年）+ 官方分位。需 AppKey + Ed25519 私钥签名，
密钥走环境变量 FUTU_APP_KEY / FUTU_ED25519_PRIVKEY_B64，
kv 同名小写键兜底；未配置时自动降级到蛋卷备用源。覆盖 8 个股指：上证、深证成指、创业板指、恒生、
标普500、纳指100（挂期货页）、道琼斯、日经225。韩国综合富途无此市场，
不在覆盖内。
备用源：蛋卷指数估值（周频），仅富途不可用时兜底 5 个共有指数。
两源 PE 盈利口径不同，分位以各自源内自洽为准，跨源绝对值不可比。

刷新语义：每源每指数先全量拉取成功、再整体替换该指数的存储行，
失败则保留旧行。每日由 POST /api/refresh-indexval 触发（crontab 09:10）。
"""
import base64
import hashlib
import os
import secrets as _secrets
import threading
import time
from datetime import datetime, timezone, timedelta

import requests

from . import db

# ---------------------------------------------------------------- 富途
FUTU_MAP = {  # App 指数代码 -> 富途证券代码
    "000001.SS": "SH.000001",   # 上证指数
    "399001.SZ": "SZ.399001",   # 深证成指
    "399006.SZ": "SZ.399006",   # 创业板指
    "^HSI": "HK.800000",        # 恒生指数
    "^GSPC": "US..SPX",         # 标普500
    "NQ=F": "US..NDX",          # 纳指100（期货详情页挂现货指数估值）
    "^DJI": "US..DJI",          # 道琼斯
    "^N225": "JP..N225",        # 日经225
}
_FUTU_HOST = "https://webapi.futunn.com"

# ---------------------------------------------------------------- 蛋卷（备用）
DJ_MAP = {  # App 指数代码 -> 蛋卷指数代码
    "399001.SZ": "SZ399001",
    "399006.SZ": "SZ399006",
    "^HSI": "HKHSI",
    "^GSPC": "SP500",
    "NQ=F": "NDX",
}
_DJ_BASE = "https://danjuanfunds.com/djapi"
_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
_CST = timezone(timedelta(hours=8))
_lock = threading.Lock()
_state = {"refreshing": False, "last": None}
_time_off = {"v": None, "ts": 0.0}

DDL = """
CREATE TABLE IF NOT EXISTS index_valuation (
  code TEXT NOT NULL,
  date TEXT NOT NULL,
  pe REAL,
  pb REAL,
  ps REAL,
  PRIMARY KEY (code, date)
)
"""


def _ensure():
    with db.conn() as c:
        c.execute(DDL)
        cols = [r[1] for r in c.execute("PRAGMA table_info(index_valuation)")]
        if cols and "ps" not in cols:
            c.execute("ALTER TABLE index_valuation ADD COLUMN ps REAL")


# ---------------------------------------------------------- Ed25519 签名
# 纯 Python 实现 RFC 8032 Ed25519 签名（已与 openssl 输出逐字节比对），
# 免装 cryptography。每日仅签十余次，性能足够。
_Q = 2 ** 255 - 19
_L = 2 ** 252 + 27742317777372353535851937790883648493
_D = -121665 * pow(121666, _Q - 2, _Q) % _Q
_I = pow(2, (_Q - 1) // 4, _Q)


def _xrecover(y):
    xx = (y * y - 1) * pow(_D * y * y + 1, _Q - 2, _Q) % _Q
    x = pow(xx, (_Q + 3) // 8, _Q)
    if (x * x - xx) % _Q != 0:
        x = (x * _I) % _Q
    if x % 2 != 0:
        x = _Q - x
    return x


_BY = 4 * pow(5, _Q - 2, _Q) % _Q
_B = [_xrecover(_BY) % _Q, _BY % _Q]


def _edwards(P, Q):
    x1, y1 = P
    x2, y2 = Q
    t = _D * x1 * x2 * y1 * y2 % _Q
    return [(x1 * y2 + x2 * y1) * pow(1 + t, _Q - 2, _Q) % _Q,
            (y1 * y2 + x1 * x2) * pow(1 - t, _Q - 2, _Q) % _Q]


def _scalarmult(P, e):
    Q = [0, 1]
    for bit in bin(e)[2:]:
        Q = _edwards(Q, Q)
        if bit == "1":
            Q = _edwards(Q, P)
    return Q


def _encodepoint(P):
    x, y = P
    out = bytearray(y.to_bytes(32, "little"))
    if x & 1:
        out[31] |= 0x80
    return bytes(out)


def _ed25519_sign(seed32: bytes, msg: bytes) -> bytes:
    h = hashlib.sha512(seed32).digest()
    a = 2 ** 254 + sum(2 ** i * ((h[i // 8] >> (i % 8)) & 1)
                       for i in range(3, 254))
    pub = _encodepoint(_scalarmult(_B, a))
    r = int.from_bytes(hashlib.sha512(h[32:] + msg).digest(), "little") % _L
    R = _scalarmult(_B, r)
    S = (r + int.from_bytes(
        hashlib.sha512(_encodepoint(R) + pub + msg).digest(),
        "little") * a) % _L
    return _encodepoint(R) + S.to_bytes(32, "little")


def _futu_keys():
    app_key = os.environ.get("FUTU_APP_KEY")
    pem_b64 = os.environ.get("FUTU_ED25519_PRIVKEY_B64")
    if not (app_key and pem_b64):
        try:
            kv_app = db.kv_get("futu_app_key")
            kv_pem = db.kv_get("futu_privkey_b64")
            app_key = app_key or kv_app
            pem_b64 = pem_b64 or kv_pem
        except Exception:
            pass
    if not (app_key and pem_b64):
        return None, None
    try:
        der = base64.b64decode(
            "".join(base64.b64decode(pem_b64).decode().splitlines()[1:-1]))
        return app_key, der[-32:]  # PKCS8 Ed25519 私钥末 32 字节即种子
    except Exception:
        return None, None


def _futu_offset() -> int:
    if _time_off["v"] is not None and time.time() - _time_off["ts"] < 3600:
        return _time_off["v"]
    r = requests.get(f"{_FUTU_HOST}/api/v1.0/server-time", timeout=15)
    off = int(r.json()["server_time_ms"]) - int(time.time() * 1000)
    _time_off.update(v=off, ts=time.time())
    return off


def futu_get(path: str, query: str) -> dict:
    """通用富途 WebAPI 签名 GET（AppKey 方式二）；未配密钥/失败抛异常。
    供 providers 的 K 线兜底复用同一套签名与服务器时间校正。"""
    app_key, seed = _futu_keys()
    if not app_key:
        raise RuntimeError("futu keys not configured")
    ts = str(int(time.time() * 1000) + _futu_offset())
    payload = f"{ts}\nGET\n{path}\n{query}\n".encode()
    sig = base64.b64encode(_ed25519_sign(seed, payload)).decode()
    r = requests.get(f"{_FUTU_HOST}{path}?{query}", headers={
        "X-Api-Key": app_key, "Authorization": sig, "X-Timestamp": ts,
        "X-Nonce": _secrets.token_hex(8), "User-Agent": "Mozilla/5.0",
    }, timeout=25)
    d = r.json()
    if d.get("ret_code") != 0:
        raise RuntimeError(f"futu {path}: {str(d)[:120]}")
    return d.get("data") or {}


def fetch_sc_names(market: str, symbols: list[str]) -> dict:
    """批量拉富途简体中文名（stock-basicinfo，每批 ≤400）：{symbol: sc_name}。"""
    out = {}
    for i in range(0, len(symbols), 400):
        chunk = symbols[i:i + 400]
        data = futu_post("/api/v1.0/quote/stock-basicinfo",
                         {"code_list": [f"{market}.{s}" for s in chunk]})
        for item in data.get("basic_list") or []:
            code = item.get("code") or ""
            sym = code.split(".", 1)[-1]
            sc = (item.get("sc_name") or "").strip()
            if sym and sc:
                out[sym] = sc
    return out


def futu_post(path: str, obj: dict) -> dict:
    """通用富途 WebAPI 签名 POST（JSON 体）；未配密钥/失败抛异常。
    供 providers 的指数实时快照复用。"""
    import json as _json
    app_key, seed = _futu_keys()
    if not app_key:
        raise RuntimeError("futu keys not configured")
    body = _json.dumps(obj, separators=(",", ":")).encode()
    ts = str(int(time.time() * 1000) + _futu_offset())
    body_part = hashlib.sha256(body).hexdigest()
    payload = f"{ts}\nPOST\n{path}\n\n{body_part}".encode()
    sig = base64.b64encode(_ed25519_sign(seed, payload)).decode()
    r = requests.post(f"{_FUTU_HOST}{path}", data=body, headers={
        "X-Api-Key": app_key, "Authorization": sig, "X-Timestamp": ts,
        "X-Nonce": _secrets.token_hex(8), "Content-Type": "application/json",
        "User-Agent": "Mozilla/5.0",
    }, timeout=25)
    d = r.json()
    if d.get("ret_code") != 0:
        raise RuntimeError(f"futu {path}: {str(d)[:120]}")
    return d.get("data") or {}


def _futu_trend(app_key, seed, symbol: str, vtype: int) -> dict:
    """拉一只指数的 PE(1)/PB(2) 10 年历史 -> {date: value}。"""
    path = f"/api/v1.0/quote/{symbol}/valuation/detail"
    query = f"valuation_type={vtype}&interval_type=7"
    ts = str(int(time.time() * 1000) + _futu_offset())
    payload = f"{ts}\nGET\n{path}\n{query}\n".encode()
    sig = base64.b64encode(_ed25519_sign(seed, payload)).decode()
    r = requests.get(f"{_FUTU_HOST}{path}?{query}", headers={
        "X-Api-Key": app_key, "Authorization": sig, "X-Timestamp": ts,
        "X-Nonce": _secrets.token_hex(8), "User-Agent": "Mozilla/5.0",
    }, timeout=25)
    d = r.json()
    if d.get("ret_code") != 0:
        raise RuntimeError(f"futu {symbol} vt{vtype}: {str(d)[:120]}")
    items = (d.get("data") or {}).get("trend", {}).get("historical_items") or []
    return {it["time_str"]: it["value"] for it in items
            if it.get("value") is not None}


# ---------------------------------------------------------- 蛋卷（备用源）
def _dj_get(url: str):
    r = requests.get(url, headers=_UA, timeout=20)
    r.raise_for_status()
    return r.json()


def _dstr(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000, tz=_CST).strftime("%Y-%m-%d")


def _dj_history(dj_code: str, kind: str) -> dict:
    d = _dj_get(f"{_DJ_BASE}/index_eva/{kind}_history/{dj_code}?day=all")
    rows = (d.get("data") or {}).get(f"index_eva_{kind}_growths") or []
    return {_dstr(x["ts"]): x[kind] for x in rows
            if x.get(kind) is not None}


# ------------------------------------------------------------------ 刷新
def _replace(code: str, pe_h: dict, pb_h: dict, ps_h: dict):
    dates = sorted(set(pe_h) | set(pb_h) | set(ps_h))
    if len(dates) < 30:
        raise RuntimeError(f"{code}: only {len(dates)} points, keep old")
    with db.conn() as c:
        c.execute("DELETE FROM index_valuation WHERE code=?", (code,))
        c.executemany(
            "INSERT INTO index_valuation(code, date, pe, pb, ps) "
            "VALUES (?, ?, ?, ?, ?)",
            [(code, d, pe_h.get(d), pb_h.get(d), ps_h.get(d))
             for d in dates])


def refresh() -> dict:
    """富途优先全量刷新 8 个指数；富途不可用时蛋卷兜底 5 个。幂等。"""
    if not _lock.acquire(blocking=False):
        return {"started": False, "state": dict(_state)}
    _state["refreshing"] = True

    def work():
        done, errs = [], []
        try:
            _ensure()
            app_key, seed = _futu_keys()
            futu_ok = set()
            if app_key:
                for app_code, sym in FUTU_MAP.items():
                    try:
                        pe_h = _futu_trend(app_key, seed, sym, 1)
                        pb_h = _futu_trend(app_key, seed, sym, 2)
                        ps_h = _futu_trend(app_key, seed, sym, 3)
                        _replace(app_code, pe_h, pb_h, ps_h)
                        futu_ok.add(app_code)
                        done.append(app_code)
                    except Exception as e:
                        errs.append(f"{app_code}: {e}")
            for app_code, dj_code in DJ_MAP.items():
                if app_code in futu_ok:
                    continue
                try:
                    pe_h = _dj_history(dj_code, "pe")
                    pb_h = _dj_history(dj_code, "pb")
                    _replace(app_code, pe_h, pb_h, {})  # 蛋卷无 PS
                    done.append(app_code + "(dj)")
                except Exception as e:
                    errs.append(f"{app_code}(dj): {e}")
            _state["last"] = (
                datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                + f" ok={done}" + (f" err={errs}" if errs else ""))
        except Exception as e:
            _state["last"] = f"error: {e}"
        finally:
            _state["refreshing"] = False
            _lock.release()

    threading.Thread(target=work, daemon=True).start()
    return {"started": True}


def _pctl(vals: list, cur) -> float | None:
    if cur is None or not vals:
        return None
    return round(100.0 * sum(1 for v in vals if v <= cur) / len(vals), 1)


def get_payload(code: str) -> dict:
    """{rows:[{date,pe,pb}], pe, pb, pe_pctl, pb_pctl}；无数据返回空 rows。"""
    if code not in FUTU_MAP and code not in DJ_MAP:
        return {"rows": []}
    _ensure()
    with db.conn() as c:
        rows = c.execute(
            "SELECT date, pe, pb, ps FROM index_valuation "
            "WHERE code=? ORDER BY date", (code,)).fetchall()
    out = [{"date": r["date"], "pe": r["pe"], "pb": r["pb"], "ps": r["ps"]}
           for r in rows]
    if not out:
        return {"rows": []}
    last = out[-1]
    return {
        "rows": out,
        "pe": last["pe"], "pb": last["pb"], "ps": last["ps"],
        "pe_pctl": _pctl([r["pe"] for r in out if r["pe"] is not None],
                         last["pe"]),
        "pb_pctl": _pctl([r["pb"] for r in out if r["pb"] is not None],
                         last["pb"]),
        "ps_pctl": _pctl([r["ps"] for r in out if r["ps"] is not None],
                         last["ps"]),
    }
