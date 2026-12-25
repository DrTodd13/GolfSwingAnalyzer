@echo off
rem Batch capture session: cd to this repo, prefer the local venv, capture
rem 5 swings, then report clip paths at session end. pause keeps the console
rem summary visible before the window closes.
cd /d "%~dp0"
set "PYTHON=%~dp0venv\Scripts\python.exe"
if not exist "%PYTHON%" set "PYTHON=python"
"%PYTHON%" run_analyzer.py --batch 5
pause