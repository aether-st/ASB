#!/bin/bash
# Запуск ASB в Linux. Скрипт сам создаёт .env из шаблона и проверяет версию Python.
set -u
cd "$(dirname "$0")" || exit 1

echo "=========================================="
echo "Запуск ASB..."
echo "=========================================="

# Проверка Python (нужен 3.10 или новее)
if ! command -v python3 &> /dev/null; then
    echo "[ОШИБКА] Python3 не найден!"
    echo "Установите: sudo apt install python3 python3-pip"
    read -p "Нажмите Enter для выхода..."
    exit 1
fi

if ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'; then
    echo "[ОШИБКА] Нужен Python 3.10 или новее, установлен: $(python3 --version 2>&1)"
    echo "Обновите Python и повторите запуск."
    read -p "Нажмите Enter для выхода..."
    exit 1
fi

# Конфигурация: шаблон -> рабочий файл
if [ ! -f .env ] && [ -f .env.example ]; then
    cp .env.example .env
    chmod 600 .env 2>/dev/null
    echo "Создан .env из .env.example (секреты сгенерируются при первом запуске)."
fi

# Установка библиотек
echo "Проверка библиотек..."
python3 -m pip install -r requirements.txt > /dev/null 2>&1

# Запуск
echo "Запускаю ASB на http://127.0.0.1:5000 ..."
python3 app.py
read -p "Нажмите Enter для выхода..."
