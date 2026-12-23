@echo off
setlocal
chcp 65001 >nul
rem 双击时以脚本所在目录为准，支持路径中含有空格和中文。
cd /d "%~dp0" || exit /b 1
if not exist ".venv\Scripts\python.exe" (
    echo 未找到项目虚拟环境，请先按 README 安装依赖。
    pause
    exit /b 1
)
echo 正在启动 SuperAgent，服务就绪后会自动打开看板...
".venv\Scripts\python.exe" -X utf8 -m superagent_runtime.launcher
if errorlevel 1 (
    pause
    exit /b 1
)
