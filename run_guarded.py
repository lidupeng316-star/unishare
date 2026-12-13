"""带互斥锁的跑批入口：已有跑批在运行时本次直接跳过，避免整点任务彼此重叠。

用法：python run_guarded.py CN HK（参数与 run_daily.py 相同）
"""
import fcntl
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))


def _nyse_in_session(now_utc) -> bool:
    """纽交所常规时段 09:30–16:30 ET（含收盘后 30 分钟结算尾巴）。
    夏令时按美国规则推算（3 月第二个周日 07:00 UTC 起、11 月第一个周日
    06:00 UTC 止为 EDT=UTC-4，其余 EST=UTC-5），不依赖 tzdata。"""
    import datetime as dt

    def nth_sunday(year: int, month: int, n: int) -> int:
        first = dt.date(year, month, 1)
        return 1 + (6 - first.weekday()) % 7 + 7 * (n - 1)

    y = now_utc.year
    dst_start = dt.datetime(y, 3, nth_sunday(y, 3, 2), 7, tzinfo=dt.timezone.utc)
    dst_end = dt.datetime(y, 11, nth_sunday(y, 11, 1), 6, tzinfo=dt.timezone.utc)
    offset = -4 if dst_start <= now_utc < dst_end else -5
    et = now_utc + dt.timedelta(hours=offset)
    if et.weekday() >= 5:
        return False
    mins = et.hour * 60 + et.minute
    return 9 * 60 + 30 <= mins < 16 * 60 + 30


def _skip_us_out_of_session(argv: list[str]) -> bool:
    """纯美股的盘中整点批次（东京 22–05 点）：纽交所不在时段内就跳过。
    08:00 正式批次（取已结算数据）与手动 --force 不受限。冬令时开盘是
    东京 23:30，22:00/23:00 的盘前批次没有新数据、快照最陈旧（NXPI
    误入即源于此），不该跑。"""
    import datetime as dt

    if "--force" in argv:
        return False
    markets = [a.upper() for a in argv if not a.startswith("-")]
    if markets != ["US"]:
        return False
    now_utc = dt.datetime.now(dt.timezone.utc)
    jst_hour = (now_utc + dt.timedelta(hours=9)).hour
    if jst_hour not in (22, 23, 0, 1, 2, 3, 4, 5):
        return False
    return not _nyse_in_session(now_utc)


def main() -> int:
    if _skip_us_out_of_session(sys.argv[1:]):
        print(f"[{time.strftime('%H:%M:%S')}] 美股未在交易时段，本次跳过："
              f"{' '.join(sys.argv[1:])}", flush=True)
        return 0
    lock_file = open(ROOT / "data" / ".runlock", "w")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print(f"[{time.strftime('%H:%M:%S')}] 已有跑批在运行，本次跳过："
              f"{' '.join(sys.argv[1:])}", flush=True)
        return 0
    import run_daily
    return run_daily.main(sys.argv[1:])


if __name__ == "__main__":
    sys.exit(main())
