@echo off
setlocal
python "%~dp0superdom_native_api.py" --host 127.0.0.1 --port 8765
if errorlevel 1 (
  py "%~dp0superdom_native_api.py" --host 127.0.0.1 --port 8765
)
