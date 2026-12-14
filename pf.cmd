@echo off
REM pf - PowerFocus command line entry. Place at the PowerFocus root.
setlocal
for %%I in ("%~dp0.") do set "PF_ROOT=%%~fI"

set "PF_PY=%PF_ROOT%\.venv\Scripts\python.exe"
if not exist "%PF_PY%" set "PF_PY=python"

"%PF_PY%" "%PF_ROOT%\tools\pf.py" %*
exit /b %ERRORLEVEL%