@echo off
cd /d "%~dp0"
python twin_prime_suite.py %*
if errorlevel 1 pause
