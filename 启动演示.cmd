@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" goto setup
if not exist "frontend\dist\index.html" goto setup
echo 本机演示仅使用 127.0.0.1，启动和浏览不会调用模型。
echo 等服务就绪后打开 http://127.0.0.1:8000/ 。按 Ctrl+C 停止。
".venv\Scripts\python.exe" -B -X utf8 -c "import socket; s=socket.socket(); s.bind(('127.0.0.1',8000)); s.close()" 2>nul
if errorlevel 1 (
    echo 端口 8000 已占用。如已有本项目服务，请直接打开上方地址，避免重复启动。
    pause
    exit /b 1
)
".venv\Scripts\python.exe" -B -X utf8 -m uvicorn backend.wiki.main:app --host 127.0.0.1 --port 8000
if errorlevel 1 pause
exit /b
:setup
echo 尚未准备依赖或页面，请按 README.md 本地启动章节完成安装。
pause
exit /b 1
