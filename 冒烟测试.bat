@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set "PY=%~dp0tools\.buildenv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
rem Forward all args except the harness-only "-y" (no-pause) flag.
set "ARGS=%*"
if /i "%~1"=="-y" set "ARGS=%~2 %~3 %~4 %~5 %~6 %~7 %~8 %~9"
echo.
echo   EdgeCat v1.0.3 smoke test
echo.
"%PY%" -X utf8 -u "%~dp0tools\smoke_test.py" %ARGS%
if errorlevel 1 (
  echo.
  echo   [FAIL] smoke test failed. DO NOT RELEASE.
  if /i not "%~1"=="-y" pause
  exit /b 1
)
echo.
echo   [OK] smoke test passed.
if /i not "%~1"=="-y" pause
exit /b 0
