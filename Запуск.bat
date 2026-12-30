@echo off
chcp 65001 >nul
cd /d "%~dp0"

where pythonw >nul 2>nul
if %errorlevel%==0 (
    start "" pythonw "%~dp0VideoShrink.pyw"
    exit /b
)

where pyw >nul 2>nul
if %errorlevel%==0 (
    start "" pyw -3 "%~dp0VideoShrink.pyw"
    exit /b
)

echo.
echo Python не найден. Установите его командой:
echo     winget install -e --id Python.Python.3.14
echo или с https://www.python.org/downloads/ (галочка "Add python.exe to PATH").
echo.
echo После установки Python выполните:
echo     pip install -r "%~dp0requirements.txt"
echo.
pause
