@echo off
setlocal
set "ARK_PYTHON=%LocalAppData%\Programs\Python\Python313\pythonw.exe"
if exist "%ARK_PYTHON%" (
    start "" "%ARK_PYTHON%" -B -X utf8 "%~dp0ark_save_gui.pyw"
) else (
    start "" pyw -3 -B -X utf8 "%~dp0ark_save_gui.pyw"
)
