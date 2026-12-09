@echo off
title Push to GitHub
cd /d "%~dp0..\dist\cloud-app-deploy"
echo.
echo ============================================================
echo  Step 1: Username  ->  Maye-Hu
echo  Step 2: Password  ->  paste your Personal Access Token
echo          (starts with ghp_ , NOT your GitHub login password)
echo ============================================================
echo.
git -c credential.helper=wincred push origin main
echo.
echo ============================================================
echo  If you see "main -> main" above, it worked.
echo  Render will redeploy in 5-10 minutes.
echo ============================================================
pause
