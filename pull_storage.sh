#!/bin/bash

echo "🔄 Синхронизация данных пользователей с сервера..."

# Параметры сервера: ssh-алиас `vps` (vps.reloto.ru, 189.105.62.212) из ~/.ssh/config
REMOTE_USER="root"
REMOTE_HOST="vps"
REMOTE_PATH="/opt/easyFAQ.online/storage/"
LOCAL_PATH="./storage/"

# Используем rsync для скачивания (удаляет локальные файлы, если их нет на сервере)
rsync -avz --progress "${REMOTE_USER}@${REMOTE_HOST}:${REMOTE_PATH}" "${LOCAL_PATH}"

echo "✅ Данные обновлены!"
