@echo off
rem Daily push of INDUCTA agent telemetry to the AI CoE portal (Task Scheduler "INDUCTA Telemetry Push", 00:00).
cd /d "%~dp0"
"..\myenv\Scripts\python.exe" -m app.telemetry.ship >> "logs\telemetry\push.log" 2>&1
