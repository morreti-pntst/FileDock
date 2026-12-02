@echo off
setlocal
cd /d "%~dp0"
python -c "import sys; raise SystemExit(sys.version_info < (3, 10))" >nul 2>&1
if not errorlevel 1 (
    python "%~dp0server.py" --open %*
) else (
    py -3 -c "import sys; raise SystemExit(sys.version_info < (3, 10))" >nul 2>&1
    if errorlevel 1 (
        echo FileDock requires Python 3.10 or newer.
        pause
        exit /b 1
    )
    py -3 "%~dp0server.py" --open %*
)
if errorlevel 1 pause
