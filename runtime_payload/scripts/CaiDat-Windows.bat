@echo off
chcp 65001 >nul
setlocal
set "BASE_DIR=%~dp0"
if exist "%BASE_DIR%scripts\install_windows.ps1" (
  set "PS_SCRIPT=%BASE_DIR%scripts\install_windows.ps1"
) else (
  set "PS_SCRIPT=%BASE_DIR%install_windows.ps1"
)
echo === Agent Command Gateway - Cai dat tu dong Windows ===
powershell -NoProfile -ExecutionPolicy Bypass -File "%PS_SCRIPT%"
if errorlevel 1 (
  echo.
  echo [LOI] Qua trinh cai dat gap su co. Vui long kiem tra thong bao phia tren.
)
echo.
echo Nhan phim bat ky de dong cua so nay...
pause >nul
