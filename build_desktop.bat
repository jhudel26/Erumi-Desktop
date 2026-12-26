@echo off
setlocal
cd /d "%~dp0"

echo =======================================================
echo   Building ErumiDesktop.exe (Native Desktop App)
echo =======================================================
echo.

python -m PyInstaller --noconfirm build_desktop.spec
if errorlevel 1 (
    echo Build failed.
    exit /b 1
)

python -c "import shutil; shutil.copytree('web', 'dist/web', dirs_exist_ok=True); shutil.copytree('favicon', 'dist/favicon', dirs_exist_ok=True); shutil.copy2('erumi_config.json', 'dist/erumi_config.json')"
if errorlevel 1 (
    echo Asset sync failed.
    exit /b 1
)

echo.
echo Build Successful! Executable: dist\ErumiDesktop.exe
