@echo off
setlocal
set "DEST=%LOCALAPPDATA%\Programs\XianyuSaaS"
set "SOURCE=%~dp0XianyuSaaS.exe"
if not exist "%SOURCE%" (
  echo XianyuSaaS.exe was not found. Extract the complete ZIP first.
  pause
  exit /b 1
)
if not exist "%DEST%" mkdir "%DEST%"
if exist "%DEST%\XianyuSaaS.exe" (
  fc /b "%SOURCE%" "%DEST%\XianyuSaaS.exe" >nul 2>&1
  if not errorlevel 1 goto launch
  "%DEST%\XianyuSaaS.exe" --stop --no-browser
  for /l %%I in (1,1,15) do (
    copy /b /y "%SOURCE%" "%DEST%\XianyuSaaS.exe" >nul 2>&1
    if not errorlevel 1 goto launch
    timeout /t 1 /nobreak >nul
  )
  echo Close XianyuSaaS from the system tray, then start again.
  pause
  exit /b 1
)
copy /b /y "%SOURCE%" "%DEST%\XianyuSaaS.exe" >nul
if errorlevel 1 (
  echo The application could not be copied to the user program folder.
  pause
  exit /b 1
)
:launch
if "%XIANYU_NO_SHORTCUT%"=="1" goto start_app
powershell.exe -NoProfile -NonInteractive -Command "$w=New-Object -ComObject WScript.Shell;$s=$w.CreateShortcut([IO.Path]::Combine([Environment]::GetFolderPath('Desktop'),'XianyuSaaS.lnk'));$s.TargetPath=Join-Path $env:DEST 'XianyuSaaS.exe';$s.WorkingDirectory=$env:DEST;$s.IconLocation=$s.TargetPath+',0';$s.Save()" >nul 2>&1
:start_app
start "" "%DEST%\XianyuSaaS.exe"
exit /b 0
