@echo off
rem Double-click to start agent-hub inside WSL2. Arguments are passed to agent-hub.ps1, e.g. agent-hub.cmd -Choose
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0agent-hub.ps1" %*
