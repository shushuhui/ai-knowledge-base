@echo off
setlocal EnableExtensions

set "PROJECT_DIR=D:\ai-knowledge-base\v3-multi-agent"

cd /d "%PROJECT_DIR%"
if errorlevel 1 exit /b 1

if not exist logs mkdir logs
if exist .venv\Scripts\python.exe (
    .venv\Scripts\python.exe pipeline\pipeline.py --sources github,rss --limit 20 --verbose >> logs\collect.log 2>&1
) else (
    python pipeline\pipeline.py --sources github,rss --limit 20 --verbose >> logs\collect.log 2>&1
)
