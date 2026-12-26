@echo off
setlocal
cd /d "%~dp0"

echo =======================================================
echo   Building Erumi Desktop Installer (Inno Setup 6)
echo =======================================================

echo.
echo [1/2] Building ErumiDesktop.exe with PyInstaller...
call build_desktop.bat
if %errorlevel% neq 0 (
    echo Error building executable!
    pause
    exit /b %errorlevel%
)

echo.
echo [2/2] Compiling Setup Installer with Inno Setup 6...
set "ISCC_PATH=C:\Program Files (x86)\Inno Setup 6\ISCC.exe"
if not exist "%ISCC_PATH%" set "ISCC_PATH=C:\Program Files\Inno Setup 6\ISCC.exe"

"%ISCC_PATH%" "erumi_desktop_installer.iss"
if %errorlevel% neq 0 (
    echo Inno Setup compilation failed!
    pause
    exit /b %errorlevel%
)

echo.
echo =======================================================
echo   Installer Created Successfully!
echo   Location: installer_output\ErumiDesktop_Setup_v2.9.0.exe
echo =======================================================
pause
