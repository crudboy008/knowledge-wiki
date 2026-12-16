@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" goto setup
if not exist "frontend\dist\index.html" goto setup
echo 本机演示仅使用 127.0.0.1。启动自动加载预置知识库，浏览不调用模型。
echo 默认地址 http://127.0.0.1:8000/ 。按 Ctrl+C 停止。
".venv\Scripts\python.exe" -B -X utf8 -m scripts.serve_demo %*
if errorlevel 1 (
    pause
    exit /b 1
)
exit /b
:setup
echo 尚未准备依赖或页面，请按 README.md 本地启动章节完成安装。
pause
exit /b 1
