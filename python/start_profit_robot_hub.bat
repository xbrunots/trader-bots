@echo off
cd /d "%~dp0"
pythonw "%~dp0profit_robot_hub.py"
if errorlevel 1 (
  python "%~dp0profit_robot_hub.py"
)
