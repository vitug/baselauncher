@echo off
rem bl — CLI BaseLauncher (тикет #24): те же операции, что MCP-сервер, из консоли.
rem Запуск откуда угодно: bl.cmd сам находит env/Scripts/python.exe рядом с собой.
setlocal
set "PYTHONPATH="
set "PYTHONHOME="
set "VIRTUAL_ENV="
"%~dp0env\Scripts\python.exe" "%~dp0cli.py" %*
exit /b %ERRORLEVEL%
