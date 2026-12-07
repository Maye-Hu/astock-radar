@echo off
chcp 65001 >nul
cd /d "%~dp0\.."
setlocal enabledelayedexpansion

set DOMAIN=%~1
set TUNNEL_NAME=radar

if "%DOMAIN%"=="" (
  echo.
  echo 用法：scripts\cloudflare_named_tunnel.bat 你的域名
  echo 例如：scripts\cloudflare_named_tunnel.bat radar.dpdns.org
  echo.
  echo 前置条件（三步网页操作，一次搞定）：
  echo   1. 在 https://dash.domain.digitalplat.org 免费申请一个域名（如 radar.dpdns.org）
  echo   2. 去 https://dash.cloudflare.com 注册免费账号 -^> Add a site -^> 填入该域名
  echo   3. 把 Cloudflare 给出的两条 NS 记录填回域名服务商后台，等状态变成 Active
  echo.
  pause
  exit /b 1
)

if not exist tools\cloudflared.exe (
  echo 首次运行：下载隧道组件……
  ".venv\Scripts\python.exe" scripts\download_cloudflared.py
)

if "%HTTPS_PROXY%"=="" set HTTPS_PROXY=http://127.0.0.1:7890
if "%HTTP_PROXY%"==""  set HTTP_PROXY=http://127.0.0.1:7890

echo.
echo [1/4] 浏览器授权：选择刚接入 Cloudflare 的那个域名
tools\cloudflared.exe tunnel login
if errorlevel 1 goto :fail

echo.
echo [2/4] 创建具名隧道 %TUNNEL_NAME%
tools\cloudflared.exe tunnel create %TUNNEL_NAME%
if errorlevel 1 (
  echo （已存在则忽略上面的报错，继续）
)

echo.
echo [3/4] 把 %DOMAIN% 的 DNS 指向这条隧道
tools\cloudflared.exe tunnel route dns %TUNNEL_NAME% %DOMAIN%
if errorlevel 1 goto :fail

echo.
echo [4/4] 生成 config.yml 并注册为开机自启服务（需要管理员权限）
".venv\Scripts\python.exe" scripts\gen_tunnel_config.py %TUNNEL_NAME% %DOMAIN%
if errorlevel 1 goto :fail

echo.
echo 完成。检查状态：
echo   tools\cloudflared.exe service status
echo 启动服务（管理员）：
echo   tools\cloudflared.exe service install
echo   tools\cloudflared.exe service start
echo.
echo 之后固定地址就是： https://%DOMAIN%
pause
exit /b 0

:fail
echo.
echo 上一步失败：检查网络/代理，或确认域名在 Cloudflare 里已是 Active 状态。
pause
exit /b 1
