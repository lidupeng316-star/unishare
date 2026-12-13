# -*- coding: utf-8 -*-
"""Windows 桌面版入口：启动本地服务并自动打开浏览器。

数据目录：exe 同目录下的 data/（数据库、缓存都在这里，删掉即重置）。
端口默认 8765，可用环境变量 UNISHARE_PORT 修改。
"""
import os
import sys
import threading
import time
import webbrowser
from pathlib import Path

# PyInstaller 打包后 __file__ 在临时解压目录；数据要落在 exe 旁边
if getattr(sys, "frozen", False):
    BASE = Path(sys.executable).resolve().parent
    BUNDLE = Path(getattr(sys, "_MEIPASS", BASE))
else:
    BASE = Path(__file__).resolve().parents[2]
    BUNDLE = BASE

os.chdir(BASE)
sys.path.insert(0, str(BUNDLE))

# app.config 以包所在目录为 ROOT 推导 data/web 路径；打包时 web/assets
# 随包解压，data 需重定向到 exe 同目录。用环境变量覆盖（见 app/config.py）。
os.environ.setdefault("UNISHARE_DATA_DIR", str(BASE / "data"))
os.environ.setdefault("UNISHARE_WEB_DIR", str(BUNDLE / "web"))
os.environ.setdefault("UNISHARE_ASSETS_DIR", str(BUNDLE / "assets"))


def main() -> None:
    port = int(os.environ.get("UNISHARE_PORT", "8765"))
    url = f"http://127.0.0.1:{port}/"
    print(f"UniShare 启动中… 浏览器将打开 {url}")
    print("关闭此窗口即停止服务。首次使用请先运行数据更新（见 README）。")

    def open_browser():
        time.sleep(1.5)
        webbrowser.open(url)

    threading.Thread(target=open_browser, daemon=True).start()
    import uvicorn
    from app import db
    from app.server import app

    db.init_db()
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="info")


if __name__ == "__main__":
    main()
