@echo off
chcp 65001 >nul
cd /d "%~dp0\.."
net session >nul 2>&1
if %errorlevel% neq 0 (
  echo 需要管理员权限：请右键本文件 -^> 以管理员身份运行
  pause
  exit /b 1
)
netsh advfirewall firewall delete rule name="估值雷达 8765" >nul 2>&1
netsh advfirewall firewall add rule name="估值雷达 8765" dir=in action=allow protocol=TCP localport=8765 profile=private,domain
echo.
echo 已放行 TCP 8765（专用网络 + 域网络）。公网/公用网络未放行。
echo 撤销：netsh advfirewall firewall delete rule name="估值雷达 8765"
pause
