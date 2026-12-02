@echo off
setlocal EnableExtensions DisableDelayedExpansion

set "CHECK_ONLY="
if /i "%~1"=="--check" set "CHECK_ONLY=1"
if not "%~2"=="" goto :arguments_error
if /i "%~1"=="--help" goto :usage
if /i "%~1"=="-h" goto :usage
set "SOURCE_FILE="
if not defined CHECK_ONLY if not "%~1"=="" set "SOURCE_FILE=%~f1"
pushd "%~dp0" || goto :directory_error

if not exist "ILEDMMP.py" goto :files_error
if not exist "requirements.txt" goto :files_error

set "CHECK_PYTHON=import sys; sys.exit(sys.version_info < (3, 10))"
set "CHECK_TK=import tkinter; tkinter.Tcl()"
set "VENV_PYTHON=.venv\Scripts\python.exe"
if exist "%VENV_PYTHON%" goto :validate_venv

py -3 -c "%CHECK_PYTHON%" >nul 2>&1
if not errorlevel 1 (
    py -3 -c "%CHECK_TK%" >nul 2>&1
    if not errorlevel 1 (
        echo Creating the local Python environment...
        py -3 -m venv ".venv"
        if errorlevel 1 goto :venv_error
        goto :validate_venv
    )
)

python -c "%CHECK_PYTHON%" >nul 2>&1
if errorlevel 1 goto :python_error
python -c "%CHECK_TK%" >nul 2>&1
if errorlevel 1 goto :python_error
echo Creating the local Python environment...
python -m venv ".venv"
if errorlevel 1 goto :venv_error

:validate_venv
"%VENV_PYTHON%" -c "%CHECK_PYTHON%" >nul 2>&1
if errorlevel 1 goto :venv_error
"%VENV_PYTHON%" -c "%CHECK_TK%" >nul 2>&1
if errorlevel 1 goto :tk_error

"%VENV_PYTHON%" -m pip install --disable-pip-version-check --no-input -r "requirements.txt"
if errorlevel 1 goto :packages_error

if defined CHECK_ONLY (
    "%VENV_PYTHON%" -c "import ILEDMMP"
    if errorlevel 1 goto :app_error
    echo ILEDMMP is ready to launch.
) else (
    if defined SOURCE_FILE (
        "%VENV_PYTHON%" "ILEDMMP.py" "%SOURCE_FILE%"
    ) else (
        "%VENV_PYTHON%" "ILEDMMP.py"
    )
    if errorlevel 1 goto :app_error
)

popd
exit /b 0

:usage
echo Usage
echo   run.bat ["path\to\source.py"]
echo   run.bat --check
exit /b 0

:arguments_error
echo Pass one Python source file or run.bat --check. 1>&2
exit /b 2

:python_error
echo Python 3.10 or newer with Tcl/Tk is required. 1>&2
echo Install Python for Windows with Tcl/Tk and the Python launcher, then try again. 1>&2
goto :fail

:venv_error
echo The local .venv folder could not be set up or its Python is unavailable. 1>&2
echo Verify that Python is installed and the app folder is writable. If .venv exists, rename it and try again. 1>&2
goto :fail

:tk_error
echo Tkinter could not start from the local Python environment. 1>&2
echo Enable Tcl/Tk in your Python installation, rename .venv, and try again. 1>&2
goto :fail

:packages_error
echo Package setup failed. See the pip output above for details. 1>&2
goto :fail

:app_error
echo ILEDMMP could not start. See the error above for details. 1>&2
goto :fail

:files_error
echo Keep run.bat in the same folder as ILEDMMP.py and requirements.txt. 1>&2
goto :fail

:directory_error
echo Could not open the folder containing run.bat. 1>&2
goto :end_error

:fail
popd
:end_error
if not defined CHECK_ONLY pause
exit /b 1
