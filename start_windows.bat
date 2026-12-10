@echo off
chcp 65001 >nul
title ASB - Учет для бизнеса
cd /d "%~dp0"
echo ==========================================
echo Запуск ASB...
echo ==========================================

:: Проверка Python (нужен 3.10 или новее)
python --version >nul 2>&1
if %errorlevel% neq 0 (
    echo [ОШИБКА] У вас не установлен Python!
    echo Скачайте его с https://www.python.org/downloads/
    echo При установке ОБЯЗАТЕЛЬНО поставьте галочку "Add Python to PATH"
    pause
    exit /b
)

python -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)"
if %errorlevel% neq 0 (
    echo [ОШИБКА] Нужен Python 3.10 или новее.
    python --version
    pause
    exit /b
)

:: Конфигурация: шаблон -> рабочий файл
if not exist ".env" if exist ".env.example" (
    copy /y ".env.example" ".env" >nul
    echo Создан .env из .env.example (секреты сгенерируются при первом запуске).
)

:: Установка библиотек (если еще не стоят)
echo Проверка библиотек...
python -m pip install -r requirements.txt >nul 2>&1

:: Запуск
echo Запускаю ASB на http://127.0.0.1:5000 ...
python app.py
pause
