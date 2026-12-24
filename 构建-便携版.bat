@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set "ROOT=%~dp0"
set "PY=%ROOT%tools\.buildenv\Scripts\python.exe"
set "STAGE=%ROOT%portable\EdgeCat-Portable-v1.0.3"

if not exist "%PY%" (
    echo.
    echo   [FAIL] 缺少 tools\.buildenv，先看 开发说明.md 里的一行命令。
    echo.
    if /i not "%~1"=="-y" pause
    exit /b 1
)

echo.
echo [1/5] 重打 EdgeCat.exe
pushd "%ROOT%tools\.build"
"%PY%" -m PyInstaller --noconfirm --clean ^
 --onedir --noconsole --name EdgeCat ^
 --hidden-import=ecat_control --hidden-import=apply_proxy ^
 --icon "%ROOT%tools\edgecat.ico" ^
 --version-file "%ROOT%tools\file_version.txt" ^
 --add-data "%ROOT%tools\edgecat.ico;." ^
 --add-data "%ROOT%tools\edgecat_32.png;." ^
--add-data "%ROOT%tools\edgecat_48.png;." ^
--add-data "%ROOT%tools\edgecat_64.png;." ^
 --add-data "%ROOT%tools\edgecat_256.png;." ^
 --distpath "%ROOT%tools\.build\dist" ^
 --workpath "%ROOT%tools\.build\work" ^
 "%ROOT%EdgeCat-v1.0.3\dist\client\ecat_gui.py"
if errorlevel 1 goto fail
popd

echo [2/5] 拷入 portable（onedir：exe + _internal）
copy /y "%ROOT%tools\.build\dist\EdgeCat\EdgeCat.exe" "%ROOT%portable\EdgeCat.exe" >nul
if errorlevel 1 goto fail
if exist "%ROOT%portable\_internal" rd /s /q "%ROOT%portable\_internal"
xcopy /e /i /y /q "%ROOT%tools\.build\dist\EdgeCat\_internal" "%ROOT%portable\_internal" >nul
if errorlevel 1 goto fail

echo [3/5] 组装便携版 + 打包
"%PY%" -u "%ROOT%tools\build_portable.py" --version 1.0.3
if errorlevel 1 goto fail

echo [4/5] 标准版打包
"%PY%" -u "%ROOT%tools\build_pack.py" --version 1.0.3
if errorlevel 1 goto fail

echo [5/5] 同步到 ..\便携版（测试用副本）
if not exist "%ROOT%..\便携版" mkdir "%ROOT%..\便携版"
pushd "%ROOT%..\便携版"
set "OUT=%CD%"
popd
pushd "%ROOT%.."
set "VER=%CD%"
popd
if exist "%STAGE%\.run" rd /s /q "%STAGE%\.run"
rem /R:2 /W:2 is REQUIRED: robocopy defaults to 1,000,000 retries x 30s each,
rem so a locked test-copy\EdgeCat.exe hangs step 5 forever (10 min, zero output).
rem Two retries then fail -> a locked file is reported immediately.
rem NOTE: keep these comments ASCII. Chinese text in a rem line can break under a
rem GBK console codepage: a UTF-8 trail byte may decode as & or | and cmd then
rem tries to run the rest of the line ("... is not recognized as a command").
robocopy "%STAGE%" "%OUT%" /E /XD .run /XF config.json /R:2 /W:2 /NFL /NDL /NJH /NJS /NP >nul
if %ERRORLEVEL% GEQ 8 goto fail
rem Only one copy of the artifact is kept: the staging dir is a build by-product
rem and is deleted right after the sync (see the note above about ASCII-only rem).
if exist "%STAGE%" rd /s /q "%STAGE%"

echo.
echo   DONE. 测试用便携版: %OUT%
echo   DONE. 打包好的软件: %VER%\发布包
echo.
if /i not "%~1"=="-y" pause
exit /b 0

:fail
echo.
echo   [FAIL] 上一步出错，已停止。往上翻第一条报错。
echo.
if /i not "%~1"=="-y" pause
exit /b 1
