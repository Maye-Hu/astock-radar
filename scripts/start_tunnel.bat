@echo off
chcp 65001 >nul
cd /d "%~dp0\.."
setlocal

if not exist tools\cloudflared.exe (
  echo 首次运行需要下载隧道组件（约 53MB）……
  ".venv\Scripts\python.exe" scripts\download_cloudflared.py
)

set WEB_AUTH_ALL=true
if "%HTTPS_PROXY%"=="" set HTTPS_PROXY=http://127.0.0.1:7890
if "%HTTP_PROXY%"==""  set HTTP_PROXY=http://127.0.0.1:7890

echo ==========================================================
echo   公网隧道模式：会生成一个 https://xxx.trycloudflare.com
echo   启动后请把日志里那条 https 地址发给别人（关窗口即失效）
echo   登录口令见 .env 的 WEB_AUTH_USER / WEB_AUTH_PASS
echo ==========================================================
tools\cloudflared.exe tunnel --url http://127.0.0.1:8765 --no-autoupdate
pause
