# -*- coding: utf-8 -*-
"""生成低估值四分位截面（lv_rows），供主页名单使用。

口径：A 股个股 PE(TTM)/PB/PS(TTM)/价格，分别与各自近 5 年历史分布
比较得到分位（0–100，越低越便宜）。数据源均为公开接口：
- 百度股市通：PE/PB/总市值历史序列（近十年，周频采样）
- 腾讯前复权日线：价格分位与近 60 日涨幅
- 东方财富：季度营收（按公告日拼 TTM）→ PS = 总市值 / 营收 TTM

用法：
    python scripts/build_lv.py              # 全 A 股（首次约 1–2 小时，带缓存）
    python scripts/build_lv.py --limit 50   # 只跑前 50 只（冒烟测试）
    python scripts/build_lv.py --no-fetch   # 只用本地缓存重建截面

原始序列缓存在 data/lv_cache/<代码>.json，重复运行只刷新过期部分
（默认缓存超过 3 天才重拉，--max-age-days 可调）。结果写入
data/screener.db 的 lv_rows 表，Web 服务即时读取。
"""
from __future__ import annotations

import argparse
import bisect
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))

import requests  # noqa: E402

from app import db, providers as P  # noqa: E402

CACHE = ROOT / "data" / "lv_cache"
EM_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"


def pct_rank(window, cur):
    if not window:
        return None
    return sum(1 for v in window if v <= cur) / len(window)


def ttm_points(rows, idx=2):
    """季度累计值 → TTM 点列 [(公告日, TTM 值)]，只用公告日当时可知的数据。"""
    reps = {}
    for r in rows:
        rd, nd, v = r[0], r[1], r[idx]
        if v is not None and nd:
            reps[rd] = (nd, v)
    out = []
    for rd in sorted(reps):
        y, md = int(rd[:4]), rd[5:10]
        nd, c = reps[rd]
        if md == "12-31":
            out.append((nd, c))
            continue
        pf, pq = reps.get(f"{y-1}-12-31"), reps.get(f"{y-1}-{md}")
        if pf and pq:
            out.append((nd, c + pf[1] - pq[1]))
    return sorted(out)


def em_revenue(sym: str) -> list:
    """东方财富季度营收：[[报告期, 公告日, 累计营收], ...]"""
    r = requests.get(EM_URL, params={
        "reportName": "RPT_LICO_FN_CPD",
        "columns": "REPORTDATE,TOTAL_OPERATE_INCOME,NOTICE_DATE",
        "filter": f'(SECURITY_CODE="{sym}")',
        "pageNumber": 1, "pageSize": 200,
        "sortColumns": "REPORTDATE", "sortTypes": 1},
        headers={"User-Agent": "Mozilla/5.0",
                 "Referer": "https://data.eastmoney.com/"}, timeout=20)
    data = ((r.json().get("result") or {}).get("data")) or []
    return [[str(x["REPORTDATE"])[:10], str(x.get("NOTICE_DATE") or "")[:10],
             float(x["TOTAL_OPERATE_INCOME"])
             if x.get("TOTAL_OPERATE_INCOME") is not None else None]
            for x in data]


def fetch_one(sym: str) -> dict:
    pe = P.baidu_series("CN", sym, "市盈率(TTM)", "近十年")
    pb = P.baidu_series("CN", sym, "市净率", "近十年")
    mc = P.baidu_series("CN", sym, "总市值", "近十年")
    bars = P.tx_cn_bars(sym, 2900)
    rev = em_revenue(sym)
    return {
        "pe": [[str(d), float(v)] for d, v in pe.items()],
        "pb": [[str(d), float(v)] for d, v in pb.items()],
        "mc": [[str(d), float(v)] for d, v in mc.items()],
        "rev": rev,
        "bars": [[str(r.date)[:10], float(r.close)]
                 for r in bars.itertuples(index=False)]
        if bars is not None and not bars.empty else [],
        "fetched": date.today().isoformat(),
    }


def load_or_fetch(sym: str, max_age_days: int, no_fetch: bool):
    path = CACHE / f"{sym}.json"
    if path.exists():
        try:
            data = json.load(open(path, encoding="utf-8"))
            age = (date.today()
                   - date.fromisoformat(data.get("fetched", "2000-01-01"))).days
            if no_fetch or age <= max_age_days:
                return data
        except Exception:
            pass
    if no_fetch:
        return None
    data = fetch_one(sym)
    CACHE.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)
    return data


def build_one(sym: str, data: dict):
    """单只股票的四分位截面行；历史不足返回 None。"""
    bars = data.get("bars") or []
    if len(bars) < 1100:  # 约 4.5 年日线，5 年分位才有意义
        return None
    dates = [b[0] for b in bars]
    closes = [b[1] for b in bars]
    asof = dates[-1]
    pe, pb, mc = dict(data["pe"]), dict(data["pb"]), dict(data["mc"])
    vd = sorted(set(pe) & set(pb) & set(mc))
    if len(vd) < 200:
        return None
    tt = ttm_points(data.get("rev") or [])
    if not tt:
        return None
    tt_d = [x[0] for x in tt]

    def ps_at(dstr):
        i = bisect.bisect_right(tt_d, dstr) - 1
        if i < 0 or tt[i][1] <= 0:
            return None
        return mc[dstr] * 1e8 / tt[i][1]

    ps = {}
    for d in vd:
        v = ps_at(d)
        if v is not None:
            ps[d] = v
    vd = sorted(set(vd) & set(ps))
    if len(vd) < 200:
        return None
    j = bisect.bisect_right(vd, asof) - 1
    if j < 0:
        return None
    lo_d = (date.fromisoformat(asof) - timedelta(days=1826)).isoformat()
    j0 = bisect.bisect_left(vd, lo_d)
    if j - j0 + 1 < 150:
        return None
    pe_l = [pe[d] for d in vd]
    pb_l = [pb[d] for d in vd]
    ps_l = [ps[d] for d in vd]
    if pe_l[j] is None or pe_l[j] <= 0 or pb_l[j] <= 0 or ps_l[j] <= 0:
        return None
    i = len(closes) - 1
    win = closes[i - 1259:i + 1] if i >= 1259 else closes[:i + 1]
    return {
        "symbol": sym, "asof": asof, "close": closes[-1],
        "pep": round(pct_rank(pe_l[j0:j + 1], pe_l[j]) * 100, 1),
        "pbp": round(pct_rank(pb_l[j0:j + 1], pb_l[j]) * 100, 1),
        "psp": round(pct_rank(ps_l[j0:j + 1], ps_l[j]) * 100, 1),
        "pp": round(pct_rank(win, closes[i]) * 100, 1),
        "pe": round(pe_l[j], 2), "pb": round(pb_l[j], 2),
        "ps": round(ps_l[j], 2), "mc": round(mc[vd[j]], 1),
        "fcf": None,
        "r60": round((closes[-1] / closes[-61] - 1) * 100, 1)
        if len(closes) > 61 else None,
    }


def fetch_idx_r60():
    """沪深300 近 60 交易日涨幅（%），仅供展示；失败返回 None。"""
    try:
        r = requests.get("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get",
                         params={"param": "sh000300,day,,,320,"}, timeout=30,
                         headers={"User-Agent": "Mozilla/5.0"})
        node = r.json()["data"]["sh000300"]
        bars = node.get("qfqday") or node.get("day") or []
        closes = [float(b[2]) for b in bars]
        if len(closes) < 61:
            return None
        return round((closes[-1] / closes[-61] - 1) * 100, 2)
    except Exception:
        return None


def main() -> int:
    ap = argparse.ArgumentParser(description="生成低估值四分位截面")
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 只（测试用）")
    ap.add_argument("--workers", type=int, default=3, help="并发拉取数（默认 3，勿调太高以免被数据源限流）")
    ap.add_argument("--max-age-days", type=int, default=3, help="缓存有效天数")
    ap.add_argument("--no-fetch", action="store_true", help="只用缓存，不联网")
    args = ap.parse_args()

    db.init_db()
    print("拉取 A 股名单…", flush=True)
    universe = P.cn_universe(min_cap_cny=0)
    names = {u["symbol"]: u.get("name") or u["symbol"] for u in universe}
    syms = sorted(names)
    if args.limit:
        syms = syms[:args.limit]
    print(f"共 {len(syms)} 只，开始生成截面（缓存目录 {CACHE}）", flush=True)

    rows, ok, err = [], 0, 0
    t0 = time.time()

    def work(sym):
        try:
            data = load_or_fetch(sym, args.max_age_days, args.no_fetch)
            if not data:
                return sym, None, "nocache"
            return sym, build_one(sym, data), "ok"
        except Exception as e:  # noqa: BLE001
            return sym, None, f"ERR {type(e).__name__}"

    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = {ex.submit(work, s): s for s in syms}
        for i, f in enumerate(as_completed(futs), 1):
            sym, row, st = f.result()
            if row:
                row["name"] = names.get(sym, sym)
                rows.append(row)
                ok += 1
            elif st.startswith("ERR"):
                err += 1
            if i % 300 == 0:
                print(f"  {i}/{len(syms)} 入截面 {ok} 错误 {err} "
                      f"{time.time() - t0:.0f}s", flush=True)

    if not rows:
        print("没有生成任何截面行，未写入数据库。", flush=True)
        return 1
    asof = max(r["asof"] for r in rows)
    db.replace_lv_rows(rows, idx_r60=fetch_idx_r60())
    hit = [r for r in rows
           if r["pep"] <= 20 and r["pbp"] <= 20 and r["psp"] <= 20
           and r["pp"] <= 20]
    print(f"完成：截面 {len(rows)} 只（asof {asof}），错误 {err}，"
          f"四分位均 ≤20 命中 {len(hit)} 只，用时 {time.time() - t0:.0f}s",
          flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
