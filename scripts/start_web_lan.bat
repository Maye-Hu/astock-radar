@echo off
chcp 65001 >nul
cd /d "%~dp0\.."
echo ==========================================================
echo   局域网共享模式：同一交换机/WiFi 下的同事可直接打开
echo ==========================================================
echo.
echo   可访问地址（把下面任意一条发给别人）：
for /f "tokens=2 delims=:" %%a in ('ipconfig ^| findstr /i "IPv4"') do (
  for /f "tokens=1" %%b in ("%%a") do echo     http://%%b:8765
)
echo.
echo   如果别人打不开，先以管理员身份运行一次：
echo     scripts\open_firewall.bat
echo.
echo   想加口令：在 .env 里设置 WEB_AUTH_USER / WEB_AUTH_PASS 后重启本脚本
echo   想只给别人看、不允许改数据：在 .env 里设置 READONLY_MODE=true
echo.
echo   按 Ctrl+C 停止服务
echo ==========================================================
".venv\Scripts\python.exe" -m uvicorn app.main:app --host 0.0.0.0 --port 8765
pause
