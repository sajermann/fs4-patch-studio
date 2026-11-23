@echo off
rem Starts the modding app in development mode (hot reload), backend and frontend in this same window:
rem   [back]  uvicorn with --reload on http://localhost:8765 (restarts when a .py file changes)
rem   [front] Vite dev server on http://localhost:5173 (proxies /api to 8765), opened in the browser
rem Ctrl+C stops both.
cd /d "%~dp0backend"
python -c "import fastapi, uvicorn, PIL, multipart, numpy" 2>nul || python -m pip install -r requirements.txt
if not exist "%~dp0frontend\node_modules\.bin\concurrently.cmd" (
  pushd "%~dp0frontend"
  call npm install
  popd
)
set PYTHONUNBUFFERED=1
cd /d "%~dp0frontend"
call node_modules\.bin\concurrently.cmd --kill-others --names back,front --prefix-colors cyan,green ^
  "cd ..\backend && python -m uvicorn fsapi.main:app --host 127.0.0.1 --port 8765 --reload --reload-dir . --reload-dir ..\core\fsmod" ^
  "npm run dev -- --open"
