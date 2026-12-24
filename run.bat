@echo off
if not exist .venv (
    python -m venv .venv
    call .venv\Scripts\activate
    pip install -r requirements.txt
) else (
    call .venv\Scripts\activate
)
rem Optional packages (Protect from AI: torch, diffusers; HEIC: pillow-heif) are installed once.
rem The marker file .venv\optional_ok_2 is written after they install. Delete it to reinstall.
if exist .venv\optional_ok_2 goto run
echo Installing optional packages for Protect from AI and HEIC. This happens only once and can take a few minutes.
pip install -r requirements-protect.txt
if errorlevel 1 goto failed
pip install pillow-heif
if errorlevel 1 goto failed
echo ok> .venv\optional_ok_2
goto run
:failed
echo Could not install the optional packages. Protect from AI and HEIC may not work. The rest of the app still works.
:run
python main.py
