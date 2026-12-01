@echo off
setlocal
cd /d "%~dp0"
py -m pip install -r requirements.txt pyinstaller || goto :failed
rem --paths .. lets PyInstaller find the babft_image_painter package itself.
py -m PyInstaller --noconfirm --clean --onefile --windowed --paths .. --name BABFT_Image_Painter launcher.py || goto :failed
echo.
echo Built dist\BABFT_Image_Painter.exe
pause
endlocal
exit /b 0
:failed
echo.
echo The build failed - see the messages above.
pause
endlocal
exit /b 1
