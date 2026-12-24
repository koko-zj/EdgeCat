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

title EdgeCat (background)
"%PYEXE%" -u "dist\client\ecat_control.py" start --bg
echo.
echo   Running in background. No window; closing windows does not stop it.
echo   Status : see the status script in this folder
echo   Stop   : see the stop script in this folder
echo.
timeout /t 8 >nul
