@echo off
rem Launches Study Assistant using the project's virtual environment.
cd /d "%~dp0"
".venv\Scripts\python.exe" run.py
if errorlevel 1 pause
