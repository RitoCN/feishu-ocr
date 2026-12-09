@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "OCR_LOG=%~dp0ocr_startup.log"
echo Starting OCR desktop app... > "%OCR_LOG%"
if exist ".venv\Scripts\python.exe" (
    echo Using project Python environment... >> "%OCR_LOG%"
    ".venv\Scripts\python.exe" run.py gui >> "%OCR_LOG%" 2>&1
) else (
    echo Using Python from PATH... >> "%OCR_LOG%"
    python run.py gui >> "%OCR_LOG%" 2>&1
)
set "OCR_EXIT_CODE=%ERRORLEVEL%"
echo Exit code: %OCR_EXIT_CODE% >> "%OCR_LOG%"
type "%OCR_LOG%"
if not "%OCR_EXIT_CODE%"=="0" echo OCR app failed. Send ocr_startup.log to the project maintainer.
echo.
echo Log saved to ocr_startup.log. Press any key to close this window.
pause >nul
