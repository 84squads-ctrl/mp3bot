@echo off
chcp 65001 >nul
rem Код бота берётся из папки server_code (её не открывать в Блокноте)
echo === Отправляю бота на сервер. Введите пароль сервера ===
scp -P 443 "%USERPROFILE%\Desktop\mp3bot\server_code\bot.py" root@188.227.107.31:/root/mp3bot/bot.py
if errorlevel 1 goto fail
echo.
echo === Обновляю библиотеки и перезапускаю бота. Введите пароль ещё раз ===
ssh -p 443 root@188.227.107.31 "cd /root/mp3bot; ./venv/bin/pip install -q --upgrade essentia || echo '(Essentia не установилась - будет запасной анализ)'; ./venv/bin/pip install -q --upgrade numpy 'yt-dlp[default]' python-telegram-bot && systemctl restart mp3bot && sleep 8 && systemctl is-active mp3bot"
if errorlevel 1 goto fail
echo.
echo ГОТОВО! Бот обновлён и работает.
pause
exit /b
:fail
echo.
echo Что-то пошло не так. Сделайте скриншот этого окна и пришлите Claude.
pause
