@echo off
setlocal
pushd "%~dp0.." || (echo No se pudo abrir la carpeta de IA Personal. & pause & exit /b 1)
if not exist ".venv\Scripts\python.exe" (
    echo No se encontro el entorno virtual .venv.
    echo Crea el entorno e instala IA Personal antes de iniciar.
    popd
    pause
    exit /b 1
)
".venv\Scripts\python.exe" -m ai_workspace.cli launch --window-mode app
set "IA_EXIT=%ERRORLEVEL%"
popd
if not "%IA_EXIT%"=="0" pause
exit /b %IA_EXIT%
