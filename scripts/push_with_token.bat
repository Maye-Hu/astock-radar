@echo off
chcp 437 >nul
title Push with Token
cd /d "%~dp0..\dist\cloud-app-deploy"

echo.
echo ============================================================
echo  Paste your GitHub token below, then press Enter.
echo  Token looks like:  ghp_xxxxxxxxxxxxxxxxxxxx
echo  Characters will be visible - that is normal.
echo ============================================================
echo.

set "TOKEN="
set /p "TOKEN=Token: "
if "%TOKEN%"=="" (
    echo.
    echo No token entered. Nothing done.
    pause
    exit /b 1
)

echo.
echo [1/3] Writing token into remote URL ...
git remote set-url origin https://Maye-Hu:%TOKEN%@github.com/Maye-Hu/astock-radar.git
if errorlevel 1 goto fail

echo [2/3] Saving to Windows Credential Manager ...
> "%TEMP%\gc.txt" echo protocol=https
>> "%TEMP%\gc.txt" echo host=github.com
>> "%TEMP%\gc.txt" echo username=Maye-Hu
>> "%TEMP%\gc.txt" echo password=%TOKEN%
type "%TEMP%\gc.txt" | git -c credential.helper=wincred credential approve
del "%TEMP%\gc.txt" >nul 2>&1

echo [3/3] Pushing to GitHub ...
git -c credential.helper=wincred push origin main
if errorlevel 1 goto fail

echo.
echo ============================================================
echo  SUCCESS - pushed to GitHub.
echo  Render will redeploy in 5-10 minutes.
echo  Next time just double-click push_cloud.bat, no token needed.
echo ============================================================
echo.
pause
exit /b 0

:fail
echo.
echo ============================================================
echo  FAILED
echo  - "Authentication failed"  =^> token is wrong or expired, make a new one
echo  - "Could not resolve host"  =^> network problem, retry later
echo  - "rejected / non-fast-forward" =^> run: git pull --rebase
echo ============================================================
echo.
pause
exit /b 1
