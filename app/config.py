"""全局配置：指标口径、市场定义、路径。"""
from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# 打包版（PyInstaller）通过环境变量把数据目录重定向到 exe 同目录
DATA_DIR = Path(os.environ.get("UNISHARE_DATA_DIR") or ROOT / "data")
WEB_DIR = Path(os.environ.get("UNISHARE_WEB_DIR") or ROOT / "web")
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "screener.db"

# ---------------- 指标口径 ----------------
LOOKBACK_DAYS = 365 * 3          # 估值分位回看窗口（3 年口径）
PCT3_SPAN_DAYS = 985             # 3 年分位硬门槛：窗口内有效样本跨度至少约 2.7 年（90% 口径，与原 5 年分位一致；不足视为历史不够、不给分位）
STORE_DAYS = 365 * 3 + 30        # 估值序列存储/加载窗口（3 年 + 缓冲；5 年分位已于 2026-12-03 删除）
EMA_LEN = 144                    # 均线周期（乖离率基准）
EMA_FAST = 7
EMA_MID = 30
AMP_DAYS = 30                    # 平均振幅统计天数
MIN_PCTL_POINTS = 250            # 计算分位至少需要的历史样本数（约 1 年）
MIN_MKT_CAP_CNY = 100e8          # 数据池下限：100亿人民币（页面按区间再筛）
BAR_DAYS = 90                    # 抓取的日线根数（需覆盖 30 日振幅 + 缓冲）
FUND_TTL_DAYS = 7                # 季度基本面缓存有效期（天）
HEAVY_DAILY_CAP = 150            # 每日最多放行全量重锚定的股票数（平滑过期扎堆）

# ---------------- 市场 ----------------
MARKETS: dict[str, dict] = {
    "CN": {"name": "A股", "currency": "CNY", "short": "CN"},
    "HK": {"name": "港股", "currency": "HKD", "short": "HK"},
    "US": {"name": "美股", "currency": "USD", "short": "US"},
    "JP": {"name": "日股", "currency": "JPY", "short": "JP"},
    "KR": {"name": "韩股", "currency": "KRW", "short": "KR"},
}
MARKET_ORDER = ["CN", "HK", "US", "JP", "KR"]

# 汇率兜底（1 单位外币 = ? 人民币），网络取不到时使用
FX_FALLBACK = {"CNY": 1.0, "HKD": 0.91, "USD": 7.10, "JPY": 0.047, "KRW": 0.00515}

# 网络并发（512MB 小机器：并发太高峰值内存爆掉，2026-11-25 假死教训）
MAX_WORKERS = 4
HTTP_TIMEOUT = 20
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36"
)

