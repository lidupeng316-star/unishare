"""每日抓取与指标计算：命令行入口。

用法：
    python run_daily.py                 # 全部市场
    python run_daily.py CN HK           # 指定市场
    python run_daily.py --serve         # 抓完顺手起 Web 服务
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

# 计划任务会以 System32 为工作目录启动，这里强制回到脚本目录
ROOT = Path(__file__).resolve().parent
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))

from app import db, engine  # noqa: E402
from app.config import MARKET_ORDER, MARKETS  # noqa: E402


def main(argv: list[str]) -> int:
    serve = "--serve" in argv
    refetch = "--refetch" in argv
    repair = "--repair" in argv
    args = [a.upper() for a in argv if not a.startswith("-")]
    markets = [m for m in args if m in MARKETS] or list(MARKET_ORDER)

    db.init_db()
    if repair and not refetch:
        for m in markets:
            db.clear_fetched(m)
    print(f"[{time.strftime('%H:%M:%S')}] 开始抓取：{', '.join(MARKETS[m]['name'] for m in markets)}"
          + ("（强制重抓）" if refetch else "（修复刷新）" if repair else ""), flush=True)
    t_all = time.time()
    for m in markets:
        t0 = time.time()
        try:
            r = engine.run_market(m, refetch=refetch, progress=lambda d, t: print(
                f"  {MARKETS[m]['name']} {d}/{t}", end="\r", flush=True))
            print(f"  {MARKETS[m]['name']}：候选 {r['total']}，覆盖 {r['covered']}，"
                  f"用时 {time.time()-t0:.0f}s" + " " * 20, flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"  {MARKETS[m]['name']} 失败：{type(e).__name__}: {e}", flush=True)
    print(f"[{time.strftime('%H:%M:%S')}] 全部完成，"
          f"总用时 {time.time()-t_all:.0f}s", flush=True)

    if serve:
        from app.server import serve as run_server
        run_server()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
