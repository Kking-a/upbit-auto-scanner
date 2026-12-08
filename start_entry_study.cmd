@echo off
setlocal
cd /d "%~dp0"
if not exist "pc_entry_study.py" exit /b 1
where python >nul 2>&1 || exit /b 1
set "ENTRY_STUDY_DIR=%cd%"
for /f "delims=" %%P in ('python -c "import sys; print(sys.executable)"') do set "ENTRY_PY=%%P"
if not defined ENTRY_PY exit /b 1
powershell -NoProfile -Command "$ErrorActionPreference='Stop'; $exe=Join-Path (Split-Path $env:ENTRY_PY) 'pythonw.exe'; if (!(Test-Path $exe)) {throw 'pythonw.exe missing'}; $s=(New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path ([Environment]::GetFolderPath('Startup')) 'UpbitEntryStudy.lnk')); $s.TargetPath=$exe; $s.Arguments='pc_entry_study.py --loop'; $s.WorkingDirectory=$env:ENTRY_STUDY_DIR; $s.Save(); Start-Process $exe -WorkingDirectory $env:ENTRY_STUDY_DIR -ArgumentList 'pc_entry_study.py --loop'"
exit /b %errorlevel%
