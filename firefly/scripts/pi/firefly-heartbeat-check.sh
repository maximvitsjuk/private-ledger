#!/bin/bash
TOKEN=$(grep -E '^TELEGRAM_TOKEN=' ~/finance-bot/.env | cut -d= -f2- | tr -d "\"' ")
CHAT=<CHAT_ID>
HB="$HOME/last-mac-backup-ok"

if [ ! -f "$HB" ] || [ -n "$(find "$HB" -mtime +2)" ]; then
  curl -s "https://api.telegram.org/bot$TOKEN/sendMessage" \
    -d chat_id="$CHAT" \
    -d text="⚠️ Firefly: бэкап с Мака не приходил больше 2 суток. Проверь, включён ли Мак и идут ли бэкапы." >/dev/null
fi

# ── Проверка auto-budget: если Pi был выключен в момент, когда Firefly должен
#    был создать лимит на новый период (cron-контейнер бьёт /api/v1/cron/$TOKEN
#    в 3:00), период создан не будет — Firefly не умеет создавать его задним
#    числом сам. Здесь мы: (1) безобидно дёргаем cron ещё раз — это то же самое,
#    что он и так делает каждую ночь, повторный вызов безопасен; (2) если после
#    этого лимита на сегодня всё ещё нет — молча ничего не чиним (авто-бэкфилл
#    требует знать, с какой даты форсить период, а это легко ошибиться), а
#    просто зовём Макса в Telegram, чтобы он поправил вручную.
FIREFLY_URL=$(grep -E '^FIREFLY_URL=' ~/finance-bot/.env | cut -d= -f2- | tr -d "\"' ")
FIREFLY_URL="${FIREFLY_URL:-http://localhost}"
FIREFLY_URL="${FIREFLY_URL%/}"
FIREFLY_TOKEN=$(grep -E '^FIREFLY_TOKEN=' ~/finance-bot/.env | cut -d= -f2- | tr -d "\"' ")
CRON_TOKEN=$(grep -E '^STATIC_CRON_TOKEN=' ~/firefly/.env | cut -d= -f2- | tr -d "\"' ")

# Бюджеты с auto-budget, за которыми следим (расширять по мере включения auto-budget в Firefly UI)
AUTO_BUDGET_NAMES=("Продукты")

TODAY=$(date +%F)
MONTH_START=$(date +%Y-%m-01)
MONTH_END=$(date -d "$(date +%Y-%m-01) +1 month -1 day" +%F 2>/dev/null || date -v1d -v+1m -v-1d +%F)

check_current_period_exists() {
  local budget_name="$1"
  local budgets_json limits_json budget_id
  budgets_json=$(curl -s "$FIREFLY_URL/api/v1/budgets" -H "Authorization: Bearer $FIREFLY_TOKEN" -H "Accept: application/json")
  budget_id=$(python3 -c "
import json
data = json.loads('''$budgets_json''')
for b in data.get('data', []):
    if b['attributes']['name'] == '$budget_name':
        print(b['id']); break
")
  [ -z "$budget_id" ] && return 1
  limits_json=$(curl -s "$FIREFLY_URL/api/v1/budgets/$budget_id/limits?start=$MONTH_START&end=$MONTH_END" \
    -H "Authorization: Bearer $FIREFLY_TOKEN" -H "Accept: application/json")
  python3 -c "
import json, sys
today = '$TODAY'
data = json.loads('''$limits_json''')
for item in data.get('data', []):
    a = item['attributes']
    if a['start'][:10] <= today <= a['end'][:10]:
        sys.exit(0)
sys.exit(1)
"
}

if [ -n "$CRON_TOKEN" ] && [ -n "$FIREFLY_TOKEN" ]; then
  for name in "${AUTO_BUDGET_NAMES[@]}"; do
    if ! check_current_period_exists "$name"; then
      # Безопасный повторный триггер — идемпотентно, Firefly сам это делает каждую ночь.
      curl -s "$FIREFLY_URL/api/v1/cron/$CRON_TOKEN" >/dev/null
      sleep 2
      if ! check_current_period_exists "$name"; then
        curl -s "https://api.telegram.org/bot$TOKEN/sendMessage" \
          -d chat_id="$CHAT" \
          -d text="⚠️ Firefly: бюджет «$name» — нет лимита на текущий период (возможно, Pi был выключен в 3:00, когда должен был сработать auto-budget). Проверь в Firefly UI или запусти вручную: docker exec firefly_iii_core php artisan firefly-iii:cron --force --date=$TODAY" >/dev/null
      fi
    fi
  done
fi
