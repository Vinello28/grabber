@echo off
REM Grabber Launcher for Windows
chcp 65001 >nul

cd /d "%~dp0"

echo ============================================================
echo Avvio di Grabber (Windows)...
echo ============================================================

IF EXIST ".venv\Scripts\python.exe" (
    set "PYTHON_CMD=.venv\Scripts\python.exe"
) ELSE (
    python --version >nul 2>nul
    IF %ERRORLEVEL% EQU 0 (
        set "PYTHON_CMD=python"
    ) ELSE (
        py -3 --version >nul 2>nul
        IF %ERRORLEVEL% EQU 0 (
            set "PYTHON_CMD=py -3"
        ) ELSE (
            echo Errore: Python non trovato nel sistema. Installa Python 3.10 o superiore.
            pause
            exit /b 1
        )
    )
)

"%PYTHON_CMD%" run.py %*
set "EXIT_CODE=%ERRORLEVEL%"
if %EXIT_CODE% NEQ 0 pause
exit /b %EXIT_CODE%
