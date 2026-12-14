#!/bin/bash
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
source ~/.firefly-backup-config

BACKUP_DIR="$HOME/FireflyBackups"
LOG="$BACKUP_DIR/verify.log"
ts=$(date)
PI_HOST="${PI_HOST:-firefly}"
CHAT="${TG_CHAT:-<CHAT_ID>}"

# ─────────────────────────────────────────────────────────────────────────────
# Каналы алертов + перекрёстная канарейка.
# У Мака (TG_TOKEN) и Pi (TELEGRAM_TOKEN) — ОТДЕЛЬНО хранимые копии токена бота.
# При ротации одну копию могут забыть обновить — тогда её канал молча умирает
# (так и случилось, см. alert-channel.md). Поэтому:
#   1) проверяем валидность обеих копий через getMe (в чат ничего НЕ шлёт);
#   2) любой алерт отправляем через ЖИВОЙ канал;
#   3) если жив только один — сообщаем о смерти второго через живой.
# Токен Pi при этом не покидает Pi: всё, что его касается, выполняется на Pi по ssh.
# Ограничение: если мертвы ОБА токена, через Telegram сообщить нечем — тогда
# только локальное macOS-уведомление и запись CRITICAL в лог.
# ─────────────────────────────────────────────────────────────────────────────

mac_token_ok() {
  [ -n "$TG_TOKEN" ] || return 1
  local attempt
  for attempt in 1 2; do
    curl -s -m 10 "https://api.telegram.org/bot$TG_TOKEN/getMe" 2>/dev/null | grep -q '"ok":true' && return 0
    [ "$attempt" -eq 1 ] && sleep 5
  done
  return 1
}

pi_token_ok() {
  local attempt
  for attempt in 1 2; do
    ssh -o ConnectTimeout=10 pi@"$PI_HOST" 'bash ~/tg-notify.sh check' 2>/dev/null | grep -q OK && return 0
    [ "$attempt" -eq 1 ] && sleep 5
  done
  return 1
}

send_via_mac() {
  curl -s -m 10 "https://api.telegram.org/bot$TG_TOKEN/sendMessage" \
    --data-urlencode chat_id="$CHAT" --data-urlencode "text=$1" >/dev/null 2>&1
}

# Текст уходит на Pi через stdin (дословно — ssh его не переразбирает, спецсимволы
# доходят целыми); токен Pi читает помощник tg-notify.sh на месте, он не покидает Pi.
send_via_pi() {
  printf '%s' "$1" | ssh -o ConnectTimeout=10 pi@"$PI_HOST" 'bash ~/tg-notify.sh send' >/dev/null 2>&1
}

# Определяем живые каналы один раз
MAC_OK=0; PI_OK=0
mac_token_ok && MAC_OK=1
pi_token_ok && PI_OK=1

# Отправка через живой канал (Мак в приоритете; если он мёртв — через Pi)
alert() {
  local msg="$1"
  /usr/bin/osascript -e "display notification \"$msg\" with title \"Firefly backup check\"" 2>/dev/null
  echo "$ts: ALERT — $msg" >> "$LOG"
  if [ "$MAC_OK" = 1 ]; then
    send_via_mac "⚠️ Firefly: $msg"
  elif [ "$PI_OK" = 1 ]; then
    send_via_pi "⚠️ Firefly: $msg"
  else
    echo "$ts: CRITICAL — оба канала мертвы, алерт НЕ отправлен: $msg" >> "$LOG"
  fi
}

# ── Канарейка: отчёт о смерти канала через живой встречный ────────────────────
if [ "$MAC_OK" = 0 ] && [ "$PI_OK" = 1 ]; then
  send_via_pi "⚠️ Firefly: Мак-канал алертов недоступен после 2 попыток (сеть или токен). Проверь вручную: curl .../getMe — если 200, это была сеть, не трогай токен. Если нет — обнови TG_TOKEN в ~/.firefly-backup-config, процедура в alert-channel.md."
  echo "$ts: canary — MAC channel DOWN, reported via Pi" >> "$LOG"
elif [ "$MAC_OK" = 1 ] && [ "$PI_OK" = 0 ]; then
  send_via_mac "⚠️ Firefly: Pi-канал алертов недоступен после 2 попыток (сеть или токен). Проверь вручную перед ротацией TELEGRAM_TOKEN в ~/finance-bot/.env — процедура в alert-channel.md."
  echo "$ts: canary — PI channel DOWN, reported via Mac" >> "$LOG"
elif [ "$MAC_OK" = 0 ] && [ "$PI_OK" = 0 ]; then
  /usr/bin/osascript -e 'display notification "Оба канала алертов мертвы (getMe fail)" with title "Firefly ALERT"' 2>/dev/null
  echo "$ts: CRITICAL — оба канала алертов мертвы" >> "$LOG"
fi

# ── Проверка бэкапов ──────────────────────────────────────────────────────────
newest=$(ls -t "$BACKUP_DIR"/firefly-*.sql.gpg 2>/dev/null | head -1)
if [ -z "$newest" ]; then
  alert "Бэкапов нет вообще"
  exit 1
fi

# 1. Свежесть: новейший бэкап моложе 2 суток?
if [ -n "$(find "$newest" -mtime +2)" ]; then
  alert "Свежий бэкап старше 2 суток — ночной бэкап, возможно, сломан"
fi

# 2. Целостность: каждый файл расшифровывается
fails=0; total=0
for f in "$BACKUP_DIR"/firefly-*.sql.gpg; do
  total=$((total+1))
  if ! gpg --batch --passphrase "$GPG_PASS" --decrypt "$f" >/dev/null 2>&1; then
    echo "$ts: FAIL decrypt → $(basename "$f")" >> "$LOG"
    fails=$((fails+1))
  fi
done

if [ "$fails" -gt 0 ]; then
  alert "$fails из $total бэкапов НЕ прошли проверку целостности"
else
  echo "$ts: OK — проверено $total, новейший $(basename "$newest"); каналы: MAC=$MAC_OK PI=$PI_OK" >> "$LOG"
fi
