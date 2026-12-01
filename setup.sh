#!/bin/bash
# Установка бота на сервер Ubuntu. Запуск: bash /root/mp3bot/setup.sh
set -e
cd /root/mp3bot
export DEBIAN_FRONTEND=noninteractive

echo "=== 1/4 Устанавливаю Python и ffmpeg (пара минут)... ==="
apt-get update -q
apt-get install -y -q python3 python3-venv ffmpeg

echo "=== 2/4 Устанавливаю библиотеки бота... ==="
python3 -m venv venv
./venv/bin/pip install -q --upgrade pip
./venv/bin/pip install -q --upgrade python-telegram-bot "yt-dlp[default]"
./venv/bin/pip install -q --upgrade deno || echo "(deno не установился - не страшно)"

echo "=== 3/4 Настраиваю автозапуск... ==="
cat > /etc/systemd/system/mp3bot.service <<'UNIT'
[Unit]
Description=Telegram MP3 bot
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory=/root/mp3bot
EnvironmentFile=-/root/mp3bot/.env
Environment=PATH=/root/mp3bot/venv/bin:/usr/local/bin:/usr/bin:/bin
Environment=PYTHONUNBUFFERED=1
# Перед каждым запуском обновляем загрузчик YouTube
ExecStartPre=-/root/mp3bot/venv/bin/pip install -q --upgrade "yt-dlp[default]"
ExecStart=/root/mp3bot/venv/bin/python bot.py
Restart=always
RestartSec=5
# Раз в сутки бот перезапускается сам — и заодно обновляет yt-dlp
RuntimeMaxSec=1d

[Install]
WantedBy=multi-user.target
UNIT

systemctl daemon-reload
systemctl enable mp3bot >/dev/null 2>&1
systemctl restart mp3bot

echo "=== 4/4 Проверяю... ==="
sleep 8
if systemctl is-active --quiet mp3bot; then
  echo ""
  echo "ГОТОВО! Бот работает на сервере круглосуточно."
  echo "Можно закрыть это окно - бот продолжит работать."
else
  echo ""
  echo "Бот не запустился. Скопируйте текст ниже и пришлите Claude:"
  journalctl -u mp3bot -n 30 --no-pager
fi
