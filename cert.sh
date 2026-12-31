#!/bin/bash
SUBDOMAIN=$1
if [ -z "$SUBDOMAIN" ]; then
    echo "Укажите поддомен, например: ./cert.sh yury"
    exit 1
fi
echo "🚀 Запуск процесса выдачи сертификата для ${SUBDOMAIN}.easyfaq.online на сервере..."
ssh vps "/opt/easyFAQ.online/setup_ssl.sh $SUBDOMAIN"
echo "ℹ️  Не забудьте завести сайт в Rybbit (таблица sites) и добавить поддомен в map в index.html"
