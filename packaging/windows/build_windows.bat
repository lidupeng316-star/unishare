@echo off
rem Windows 本地打包：需要 Python 3.12 与 pip
setlocal
cd /d %~dp0\..\..
python -m pip install --upgrade pip
python -m pip install -r requirements.txt pyinstaller
python -m PyInstaller packaging\windows\unishare.spec --noconfirm
echo.
echo 完成：dist\UniShare\UniShare.exe
endlocal
