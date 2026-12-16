# UniShare

多市场股票低估值筛选与行情工具。核心思路只有一条：**一只股票的
PE、PB、PS 与价格，同时处于各自近 5 年历史分布的低分位时，
它相对自身历史是便宜的**。UniShare 把这四项分位算出来、筛出来、
画出来，其余功能都围绕这件事展开。

> 本项目仅做数据筛选与展示，不构成投资建议。分位低只说明相对
> 自身历史便宜，不代表未来收益；便宜也可能有便宜的理由（基本面
> 恶化、行业衰退等），请自行做基本面核查。

## 功能

- **低估值四分位筛选（主页）**：A 股全市场截面，PE(TTM)/PB/PS(TTM)/
  价格四项 5 年分位同时低于上限（默认均为 20，设置面板可调）即入选。
- **多市场行情**：中、港、日、美四市股票搜索、个股 K 线
  （日/周/月、EMA144/169 隧道、MA30）、估值分位图、指数卡片与
  指数估值分位、新闻与财报日历、收藏与隐藏。
- **回测页**：从历史信号池随机抽取信号，逐日播放信号日之后走势，
  用来直观感受筛选口径的实际表现。
- **移动端**：响应式页面 + PWA（可添加到主屏幕）；另有 Android
  WebView 壳（`android/`），填写自有服务器地址即可使用。
- **Windows 桌面版**：PyInstaller 打包的本地服务，双击启动、
  自动打开浏览器（见下方「安装包」）。

## 筛选逻辑

每只 A 股计算四项分位（0–100，越低越便宜，均为当日口径）：

| 分位 | 定义 | 数据源 |
| --- | --- | --- |
| PE 分位 | 当前 PE(TTM) 在近 5 年 PE 序列中的百分位 | 百度股市通 |
| PB 分位 | 当前 PB 在近 5 年 PB 序列中的百分位 | 百度股市通 |
| PS 分位 | 当前 PS(TTM) 在近 5 年 PS 序列中的百分位；PS = 总市值 / 营收 TTM，营收按公告日拼 TTM | 百度股市通 + 东方财富 |
| 价格分位 | 当前收盘价在近 5 年前复权收盘价中的百分位 | 腾讯行情 |

四项同时 ≤ 上限（默认 20）即入选。没有其他附加条件——市值、
现金流、盈利质量等请在名单出来后自行核查，页面会展示市值、
FCF、近 60 日涨幅等辅助字段。历史不足约 4.5 年的股票不进入截面。

四项同时处于历史低位并不常见：命中数随市场位置大幅波动，
熊市底部时明显增多，牛市里可能一只都没有。这是口径本身的性质。

## 历史表现（回测口径说明）

用与产品默认一致的口径（四分位均 ≤20%）在历史数据上做了一次
统计，方法与结果如下，供理解口径特性，**不是收益承诺**：

- **样本**：A 股长历史宇宙 3,032 只（2017 年前上市的股票 +
  2022 年前退市的老股；月度网格，每月第一个交易日判定一次），
  信号期 2016-02 至 2026-12。
- **信号**：13,259 个信号、涉及 1,655 只股票。信号高度集中于
  市场低位年份（2018–2021、2024），牛市年份很少——这正是
  「四低」的预期行为。
- **交易口径**：非重叠（同一股票 12 个月内重复信号只取第一次），
  信号日收盘价买入、持有 252 个交易日（约 1 年），共 2,746 笔
  有完整持有期数据。
- **结果**：胜率 68.4%，单笔平均收益 +46.0%，中位数 +12.7%，
  深亏（< −30%）占 4.5%，最差单笔 −77.5%。均值远高于中位数，
  说明收益分布右偏：少数大涨贡献了大部分均值，典型一笔的
  体验接近中位数。
- **局限**：月度网格（非逐日信号）；未计交易费用、滑点与
  停牌/涨跌停无法成交的影响；前复权价格在极端除权情形下可能
  失真；宇宙为长历史裁剪样本（新股与近几年退市股不在内，
  幸存者偏差只做了部分修正）；阈值 20 为通用默认值、未做
  参数优化，但统计本身仍是样本内描述，未来不保证重复。

![回测表现：累计净值与逐年胜率/平均收益](docs/backtest.png)

## 界面与效果

上图为回测表现（累计净值与逐年胜率/平均收益）；以下四张为原理、
汇总与功能示意，口径均为公开版默认（四分位均 ≤20%）。

![四分位筛选原理](docs/assets/quartile-screening.png)

*四分位筛选原理：PE/PB/PS/价格四项 5 年分位同时 ≤20（默认上限）才入选，图中数值为概念示意。*

![历史表现汇总](docs/assets/backtest-summary.png)

*历史表现汇总：上方回测口径的汇总指标（胜率 68.4%、平均 +46.0%、中位数 +12.7%），样本内描述、非收益承诺。*

![功能全景](docs/assets/feature-overview.png)

*功能全景：四分位筛选、多市场行情、个股 K 线、估值分位图、指数卡片、新闻财报日历、回测页与移动端 PWA。*

![筛选逻辑与数据流](docs/assets/data-flow.png)

*筛选逻辑与数据流：百度股市通/东方财富/腾讯行情 → 5 年分位计算 → 四项同时达标入选名单。*

## 快速开始

### Docker（推荐）

```bash
git clone <本仓库地址> unishare && cd unishare
cp .env.example .env        # 按需填写（公网部署务必设置 UNISHARE_PASSWORD）
docker compose up -d
# 打开 http://localhost:8765
```

首次启动是空库。生成低估值截面与多市场数据：

```bash
docker compose exec unishare python scripts/build_lv.py   # 低估值四分位截面（首次约 1–2 小时，带缓存）
docker compose exec unishare python run_daily.py          # 四市场行情数据更新
```

### 本地运行

需要 Python 3.12：

```bash
pip install -r requirements.txt
python scripts/build_lv.py --limit 50   # 先小批量冒烟
python -m uvicorn app.server:app --host 127.0.0.1 --port 8765
```

### 每日更新

收盘后定时跑批即可（示例 crontab，北京时间）：

```cron
30 16 * * 1-5 cd /path/to/unishare && python run_guarded.py CN JP >> data/run.log 2>&1
30 17 * * 1-5 cd /path/to/unishare && python run_guarded.py HK >> data/run.log 2>&1
0 8 * * 2-6  cd /path/to/unishare && python run_guarded.py US >> data/run.log 2>&1
0 18 * * 1-5 cd /path/to/unishare && python scripts/build_lv.py >> data/run.log 2>&1
```

## 配置

环境变量（见 `.env.example`）：

| 变量 | 说明 |
| --- | --- |
| `UNISHARE_PASSWORD` | 访问锁密码。留空 = 无密码（仅适合本地/内网）；公网部署务必设置 |
| `FUTU_APP_KEY` / `FUTU_ED25519_PRIVKEY_B64` | 可选。富途 OpenAPI 密钥，用于指数估值日频历史与 K 线兜底；不填自动降级到公开备用源 |
| `UNISHARE_DATA_DIR` / `UNISHARE_WEB_DIR` / `UNISHARE_ASSETS_DIR` | 可选。打包版用，覆盖数据/前端/静态资源目录 |
| `UNISHARE_PORT` | Windows 桌面版端口，默认 8765 |

筛选阈值等用户设置保存在浏览器 localStorage，不在服务端。

## 安装包

打 tag 后 GitHub Actions 自动构建并发布到 Releases：

- **Windows**：`UniShare-windows.zip`，解压后双击 `UniShare.exe`，
  本地服务启动并自动打开浏览器；数据保存在 exe 同目录 `data/`。
  本地打包：`packaging\windows\build_windows.bat`。
- **Android**：`UniShare-android.apk`，WebView 壳，首次启动填写
  自有服务器地址。源码与说明见 `android/`。

## 架构

```
app/
  server.py     FastAPI 服务：页面、行情/低估值/回测 API、访问锁
  engine.py     多市场指标计算与每日跑批
  providers.py  数据源适配（东财/腾讯/百度/Yahoo/Nasdaq/富途可选）
  indexval.py   指数估值分位（富途主源 + 蛋卷备用）
  datapack.py   手机端离线数据包
  db.py         SQLite 存储（空库自动初始化）
  config.py     全局配置
web/            前端（单页 index.html + 回测 lab.html + PWA）
scripts/
  build_lv.py   低估值四分位截面生成
packaging/      Windows 打包（PyInstaller）
android/        Android WebView 壳
```

技术栈：Python 3.12 + FastAPI + SQLite + 原生 JS 前端（无构建步骤）。
数据全部来自公开接口，接口变更或限流时对应功能会降级。

## License

MIT，见 [LICENSE](LICENSE)。
