@echo off
cd /d "%~dp0"
if exist "build\fairy3\fairy3_gui.py" (
    py -3 "build\fairy3\fairy3_gui.py" 2>nul && exit /b
    python "build\fairy3\fairy3_gui.py" 2>nul && exit /b
)

if exist "fairy3.exe" (
    start "" "fairy3.exe"
) else (
    echo Не найден ни build\fairy3\fairy3_gui.py, ни fairy3.exe.
    pause
)
