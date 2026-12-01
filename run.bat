@echo off
setlocal
rem Run from the folder that contains babft_image_painter.
cd /d "%~dp0.."
py -c "import PIL, sys; sys.exit(int(PIL.__version__.split('.')[0]) < 10)" 2>nul || py -m pip install -r "%~dp0requirements.txt" || goto :failed
py -m babft_image_painter.app || goto :failed
endlocal
exit /b 0
:failed
echo.
echo BABFT Image Painter could not start - see the messages above
echo and babft_image_painter\logs\painter.log.
pause
endlocal
exit /b 1
