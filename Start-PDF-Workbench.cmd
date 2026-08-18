@echo off
setlocal
cd /d "%~dp0"
where python >nul 2>nul
if %errorlevel%==0 (
  python "%~dp0pdf_workbench.py" %*
  exit /b %errorlevel%
)

where py >nul 2>nul
if %errorlevel%==0 (
  py -3 "%~dp0pdf_workbench.py" %*
  exit /b %errorlevel%
)

echo Python 3 was not found. Install Python 3.11 or newer, then run this launcher again.
pause
exit /b 1
