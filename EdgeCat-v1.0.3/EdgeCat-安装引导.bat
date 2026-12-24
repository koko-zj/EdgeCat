@echo off
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
setlocal
cd /d "%~dp0"

rem ---------------------------------------------------------------
rem  Locate a real Windows CPython.
rem  Order: runtime\python.exe (portable) > py launcher >
rem         Program Files > per-user install > PATH.
rem  PATH is last on purpose: MSYS / Conda / Store shims often lack
rem  the 'cryptography' wheel, which silently degrades AES throughput.
rem ---------------------------------------------------------------
set "PYEXE="
if exist "%~dp0runtime\python.exe" set "PYEXE=%~dp0runtime\python.exe"
if defined PYEXE goto :py_ok
for /f "delims=" %%p in ('py -3 -c "import sys;print(sys.executable)" 2^>nul') do set "PYEXE=%%p"
if defined PYEXE goto :py_ok
for /d %%d in ("%ProgramFiles%\Python3*") do if exist "%%~d\python.exe" set "PYEXE=%%~d\python.exe"
if defined PYEXE goto :py_ok
for /d %%d in ("%LocalAppData%\Programs\Python\Python3*") do if exist "%%~d\python.exe" set "PYEXE=%%~d\python.exe"
if defined PYEXE goto :py_ok
where python >nul 2>nul && set "PYEXE=python"
if defined PYEXE goto :py_ok

echo.
echo   [ERROR] Python 3.10 or newer was not found.
echo.
echo   A help file will open. Follow it, then run this script again.
echo.
if exist "docs\00-python-missing.txt" start "" "docs\00-python-missing.txt"
pause
exit /b 1

:py_ok

title EdgeCat Setup
echo ==============================================================
echo   EdgeCat v1.0.3  -  Setup Wizard
echo ==============================================================
echo.
echo   Steps: environment check - account guide - deploy - config - verify
echo   Only confirmations and token pasting are required from you.
echo ==============================================================
echo.

if not exist "dist\client\ecat_setup.py" (
    echo [ERROR] Package incomplete: dist\client\ecat_setup.py missing.
    echo         Please re-extract the full release archive.
    pause
    exit /b 1
)

"%PYEXE%" -u "dist\client\ecat_setup.py"
set "RC=%ERRORLEVEL%"
echo.
if not "%RC%"=="0" (
    echo [INFO] Setup did not finish ^(exit code %RC%^).
    echo        Your progress is saved. Run this file again to continue.
) else (
    echo [DONE] Press any key to close.
)
pause >nul
exit /b %RC%
