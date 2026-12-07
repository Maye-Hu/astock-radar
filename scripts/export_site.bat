@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0.."

echo ============================================
echo  导出静态快照（无需服务器，可直接分享）
echo ============================================
echo.

if not exist ".venv\Scripts\python.exe" (
    echo [错误] 找不到 .venv\Scripts\python.exe
    echo 请先按 README 创建虚拟环境：python -m venv .venv
    pause
    exit /b 1
)

".venv\Scripts\python.exe" scripts\export_static.py %*

if errorlevel 1 (
    echo.
    echo [失败] 导出出错，请看上面的报错。
    pause
    exit /b 1
)

echo.
echo 已生成：
echo   dist\site\index.html        多页版（可上传到任意静态托管）
echo   dist\site.zip               整站压缩包（拖到 Cloudflare Pages 即可发布）
echo   dist\radar-snapshot.html    单文件版（直接发给别人，双击就能看）
echo.

start "" "dist\radar-snapshot.html"
echo 已在浏览器打开单文件版。按任意键关闭本窗口。
pause >nul
