@echo off
rem VideoShrink Suite launcher (ASCII only, CRLF required)
setlocal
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
echo Python not found. Install it with:
echo     winget install -e --id Python.Python.3.14
echo or from https://www.python.org/downloads/ (check "Add python.exe to PATH").
echo.
echo Then install the libraries:
echo     pip install -r "%~dp0requirements.txt"
echo.
pause
