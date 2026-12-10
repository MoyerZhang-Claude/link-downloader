@echo off
setlocal
pushd "%~dp0.." || exit /b 1
if not exist ".venv\Scripts\python.exe" (
    echo Web UI Python environment not found. See web\README.md. 1>&2
    popd
    exit /b 1
)
set "PYTHONUTF8=1"
".venv\Scripts\python.exe" -m web.server %*
set "status=%ERRORLEVEL%"
popd
exit /b %status%
