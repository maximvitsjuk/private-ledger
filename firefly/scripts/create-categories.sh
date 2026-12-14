#!/usr/bin/env bash
# Создаёт категории в Firefly III через API.
# Запускать на Pi: bash ~/firefly/create-categories.sh
# Токен читается из ~/finance-bot/.env — в чат не попадает.

set -euo pipefail

ENV_FILE="$HOME/finance-bot/.env"
if [[ ! -f "$ENV_FILE" ]]; then
  echo "Ошибка: файл $ENV_FILE не найден." >&2; exit 1
fi

TOKEN=$(grep "^FIREFLY_TOKEN=" "$ENV_FILE" | cut -d= -f2- | tr -d '[:space:]')
if [[ -z "$TOKEN" ]]; then
  echo "Ошибка: FIREFLY_TOKEN не найден в $ENV_FILE." >&2; exit 1
fi

FIREFLY_URL=$(grep "^FIREFLY_URL=" "$ENV_FILE" | cut -d= -f2- | tr -d '[:space:]')
FIREFLY_URL="${FIREFLY_URL:-http://localhost}"
FIREFLY_URL="${FIREFLY_URL%/}"

CATEGORIES=(
  "Кафе и рестораны"
  "Дом"
  "Одежда и обувь"
  "Здоровье"
  "Красота"
  "Транспорт"
  "Подписки"
  "Развлечения"
  "Дети"
)

echo "Firefly: $FIREFLY_URL"
echo "Создаём ${#CATEGORIES[@]} категорий..."
echo ""

OK=0; SKIP=0; ERR=0

for name in "${CATEGORIES[@]}"; do
  # Проверяем — вдруг уже существует (поиск по имени)
  EXISTING=$(curl -s \
    -H "Authorization: Bearer $TOKEN" \
    -H "Accept: application/json" \
    "$FIREFLY_URL/api/v1/categories?limit=200" \
    | python3 -c "
import sys, json
data = json.load(sys.stdin).get('data', [])
names = [d['attributes']['name'] for d in data]
print('yes' if sys.argv[1] in names else 'no')
" "$name" 2>/dev/null || echo "error")

  if [[ "$EXISTING" == "yes" ]]; then
    echo "  ⊘ уже есть: $name"
    ((SKIP++))
    continue
  fi

  HTTP=$(curl -s -o /dev/null -w "%{http_code}" \
    -X POST \
    -H "Authorization: Bearer $TOKEN" \
    -H "Content-Type: application/json" \
    -H "Accept: application/json" \
    -d "{\"name\": $(python3 -c "import json,sys; print(json.dumps(sys.argv[1]))" "$name")}" \
    "$FIREFLY_URL/api/v1/categories")

  if [[ "$HTTP" == "200" || "$HTTP" == "201" ]]; then
    echo "  ✓ создана: $name"
    ((OK++))
  else
    echo "  ✗ ошибка (HTTP $HTTP): $name"
    ((ERR++))
  fi
done

echo ""
echo "Готово: создано $OK, уже было $SKIP, ошибок $ERR."
