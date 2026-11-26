@echo off
setlocal
pushd "%~dp0" || exit /b 1
if not exist ".venv\Scripts\python.exe" (
    echo Ambiente .venv ausente. Consulte o README para instalar as dependencias.
    pause
    popd
    exit /b 1
)
".venv\Scripts\python.exe" iniciar_painel.py
set "cadim_exit=%errorlevel%"
if not "%cadim_exit%"=="0" pause
popd
exit /b %cadim_exit%
