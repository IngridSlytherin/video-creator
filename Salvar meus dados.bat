@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo Guardando os seus dados (canal, regras, roteiros, musicas) no seu repositorio privado...
echo.
python -I pipeline\meus_dados.py salvar
echo.
pause
