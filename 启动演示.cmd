@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" goto setup
if not exist "frontend\dist\index.html" goto setup
echo 本机演示仅使用 127.0.0.1，启动和浏览不会调用模型。
".venv\Scripts\python.exe" -B -X utf8 -m scripts.private_web --private-web --desktop-defaults %*
if not errorlevel 1 exit /b 0
pause
exit /b 1
:setup
echo 尚未准备依赖或页面，请按 README.md 本地启动章节完成安装。
pause
exit /b 1
