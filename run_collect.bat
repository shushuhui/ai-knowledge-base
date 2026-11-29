@echo off
setlocal EnableExtensions

set "PROJECT_DIR=D:\ai-knowledge-base\v3-multi-agent"
set "VENV_PYTHON=D:\ai-knowledge-base\.venv\Scripts\python.exe"

cd /d "%PROJECT_DIR%"
if errorlevel 1 exit /b 1

if not exist logs mkdir logs
if exist "%VENV_PYTHON%" (
    "%VENV_PYTHON%" pipeline\pipeline.py --sources github,rss --limit 20 --verbose >> logs\collect.log 2>&1
) else (
    python pipeline\pipeline.py --sources github,rss --limit 20 --verbose >> logs\collect.log 2>&1
)
