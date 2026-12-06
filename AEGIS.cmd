@echo off
setlocal
title AEGIS
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\Start-Aegis.ps1"
if errorlevel 1 pause
