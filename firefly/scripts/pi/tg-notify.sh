#!/bin/bash
# Проверка/отправка через Telegram-канал Pi (токен TELEGRAM_TOKEN на месте, в
# аргументы и историю НЕ попадает). Вызывается локально или по ssh с Мака.
#
#   tg-notify.sh check     → печатает OK, если токен валиден (getMe, в чат не шлёт)
#   tg-notify.sh send      → читает текст сообщения со stdin и шлёт Максу
#
# Текст идёт stdin'ом, а не аргументом, — так ssh не переразбирает его и спецсимволы
# (пробелы, кавычки, &) доходят целыми.

T=$(grep -E '^TELEGRAM_TOKEN=' ~/finance-bot/.env | cut -d= -f2- | tr -d "\"' ")
CHAT=<CHAT_ID>

case "$1" in
  check)
    curl -s -m 10 "https://api.telegram.org/bot$T/getMe" | grep -q '"ok":true' && echo OK
    ;;
  send)
    IFS= read -r MSG
    curl -s -m 10 "https://api.telegram.org/bot$T/sendMessage" \
      --data-urlencode chat_id="$CHAT" --data-urlencode "text=$MSG" >/dev/null
    ;;
  *)
    echo "usage: tg-notify.sh check|send" >&2
    exit 2
    ;;
esac
