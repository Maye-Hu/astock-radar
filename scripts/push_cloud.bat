@echo off
title Update Cloud Site
cd /d "%~dp0.."
".venv\Scripts\python.exe" "scripts\push_cloud.py"
if errorlevel 1 pause
