@echo off
rem Starts the warehouse on this computer and opens the site. Close this window to stop.
cd /d "%~dp0"
where uv >nul 2>nul
if %errorlevel%==0 (
  uv run --with-requirements requirements.txt python main.py --open
) else (
  if not exist .venv python -m venv .venv
  .venv\Scripts\python -m pip install -q -r requirements.txt
  .venv\Scripts\python main.py --open
)
pause
