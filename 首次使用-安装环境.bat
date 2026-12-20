@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist "%~dp0.logs" mkdir "%~dp0.logs"
set "OCR_LOG=%~dp0.logs\ocr_install.log"
echo Checking Python and installing OCR dependencies... > "%OCR_LOG%"
echo This helper installs only the Python backend dependencies.
py -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >> "%OCR_LOG%" 2>&1
if errorlevel 1 goto no_python

echo Creating isolated Python environment...
py -3 -m venv .venv >> "%OCR_LOG%" 2>&1
if errorlevel 1 goto venv_failed

echo Installing OCR dependencies. Please wait...
".venv\Scripts\python.exe" -m pip install -r requirements.txt >> "%OCR_LOG%" 2>&1
if errorlevel 1 goto dependencies_failed

echo Python dependencies installed.
echo This helper installs only the Python backend dependencies.
echo Install Node.js 20 or newer, then run npm ci --prefix web and npm run build --prefix web separately.
echo After configuring .env and building the frontend, run:
echo   .venv\Scripts\python.exe run.py web
goto finish

:no_python
echo Python 3.11 or newer was not found. Install Python, then run this file again.>> "%OCR_LOG%"
echo Python 3.11 or newer was not found. Install Python and enable Python Launcher.
goto finish

:venv_failed
echo Failed to create the project Python environment.>> "%OCR_LOG%"
echo Failed to create the project Python environment.
goto finish

:dependencies_failed
echo Dependency installation failed. Check the network and try again.>> "%OCR_LOG%"
echo Dependency installation failed. Check the network and try again.
goto finish

:finish
echo.
echo Log saved to .logs\ocr_install.log:
echo ----------------------------------------
type "%OCR_LOG%"
echo ----------------------------------------
echo Press any key to close this window.
pause >nul
