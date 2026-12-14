#!/usr/bin/env python3
"""
import_rates.py — импортёр курсов валют, живёт на Pi (пункт 10,
currency-rates-plan.md). Читает ЛОКАЛЬНЫЙ ~/finance-bot/rates.csv (кладёт
rates.py --push с мака) и постит в Firefly на localhost.

Разбора внешнего XML здесь нет и не должно быть — вся работа с недоверенным
вводом ЕЦБ происходит только на маке (rates.py --update), это осознанное
разделение из плана: недоверенный парсинг держим подальше от машины, где
лежит финансовая база.

ВАЖНОЕ РЕШЕНИЕ: в Firefly уходит ТОЛЬКО САМЫЙ СВЕЖИЙ день из накопленного
rates.csv, не вся история. `pc_amount` в Firefly использует единственный
«текущий» курс на пару валют, а не курс на дату конкретной транзакции
(currency-rates-plan.md, «ЗАМЕРЕНО 2026-08-18») — заливать туда десятки
дней истории значило бы плодить записи ради данных, которые Firefly всё
равно не использует по назначению. Полная история остаётся только в
rates.csv — она собирается для будущей фичи сверки во вьюере, не для Firefly.

ЗАМЕРЕНО 2026-08-21 (важно, изменило форму записи): `pc_amount` у
транзакции в ИНОСТРАННОЙ валюте использует курс foreign→EUR, а НЕ
инверсию EUR→foreign. Проверено на живой транзакции (USD 17.53 →
pc_amount 15.15 → implied rate 0.8642 — это ровно курс USD→EUR, который
сам Firefly когда-то автоскачал, а не 1/1.1681=0.8561, который дал бы
инверт нашего EUR→USD). Раньше сюда писалась только пара EUR→X — этого
НЕДОСТАТОЧНО, `pc_amount` её не использует вообще. Теперь пишем ОБЕ
пары: EUR→X (как раньше — пригодится, если Firefly когда-то станет
использовать её, и не помешает) и X→EUR (реально нужная для pc_amount,
считается как 1/rate от курса ЕЦБ).

ЗАМЕРЕНО 2026-08-21: `pc_amount` не пересчитывается автоматически при
новом курсе — нужно явно гонять `php artisan correction:recalculate-
pc-amounts` внутри контейнера Firefly. Раньше это было ручным шагом,
теперь — часть импорта: если хоть один курс реально записан (не «без
изменений»), в конце автоматически запускается пересчёт через `docker
exec`. Требует, чтобы пользователь `alive` состоял в группе `docker` —
уже так, ops.py годами дёргает `docker restart`/`docker logs` тем же
способом.

Инвариант (проверяется grep'ом при приёмке, currency-rates-plan.md пункт 5):
здесь нет ни одного URL внешнего хоста — только localhost/127.0.0.1.

Повторный запуск безопасен: перед записью каждой пары вызывающий код
сверяет уже существующий курс на эту дату (currency-rates-plan.md,
«ЗАМЕРЕНО 2026-08-19» — повторный POST того же значения создаёт НОВУЮ
запись, а не обновляет, поэтому писать НАДО только при отличии).
"""
import csv
import datetime
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from urllib.parse import urlencode

HOME = os.path.expanduser("~")
RATES_CSV = os.path.join(HOME, "finance-bot", "rates.csv")
ENV_FILE = os.path.join(HOME, "finance-bot", ".env")
FIREFLY_URL = "http://localhost"

# Только валюты, реально используемые в счетах (currency-rates-plan.md,
# 2026-08-18: EUR/USD/SEK/DKK). EUR — база, курс к самой себе не пишем.
# Обновить вручную, если появятся счета в других валютах — намеренно НЕ
# выводим список автоматически из rates.csv (там 29 валют ЕЦБ, заливать все
# в Firefly было бы бессмысленным раздуванием ради валют, которых нет ни на
# одном счету).
TARGET_CURRENCIES = {"USD", "SEK", "DKK"}

FIREFLY_CONTAINER = "firefly_iii_core"
RECALC_CMD = ["docker", "exec", FIREFLY_CONTAINER, "php", "artisan",
              "correction:recalculate-pc-amounts"]


def read_env(path):
    data = {}
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    data[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return data


def latest_rates_from_csv(path):
    """Самый свежий (максимальный по дате) день в rates.csv и курсы
    TARGET_CURRENCIES на эту дату. Возвращает (date_str, {currency: rate})
    либо (None, {}), если файла нет/он пуст."""
    if not os.path.exists(path):
        return None, {}
    by_date = {}
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            if row.get("currency") not in TARGET_CURRENCIES:
                continue
            by_date.setdefault(row["date"], {})[row["currency"]] = row["rate"]
    if not by_date:
        return None, {}
    latest = max(by_date.keys())
    return latest, by_date[latest]


def firefly_get(token, path, params=None):
    url = FIREFLY_URL + path
    if params:
        url += "?" + urlencode(params)
    req = urllib.request.Request(url, headers={
        "Authorization": "Bearer " + token, "Accept": "application/json",
    })
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def firefly_post(token, path, payload):
    url = FIREFLY_URL + path
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Authorization": "Bearer " + token,
        "Accept": "application/json",
        "Content-Type": "application/json",
    })
    with urllib.request.urlopen(req, timeout=10) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def existing_rate(token, from_currency, to_currency, date_str):
    """Уже записанный в Firefly курс from_currency→to_currency на date_str,
    если есть.

    Форма ответа GET /exchange-rates НЕ замерена curl'ом на серверную
    фильтрацию по date/from/to (замерена только форма самого POST/GET-поля,
    см. план) — подстраховываемся: тянем список постранично (та же форма
    пагинации, что уже подтверждена на других списковых эндпоинтах Firefly в
    этом проекте — transactions, budgets, accounts, и теперь ещё и на самом
    /exchange-rates, замерено 2026-08-21 живым тестом idempotency) и
    фильтруем сами, не полагаясь на параметры запроса. Возвращает None при
    любой ошибке сети — вызывающий код в этом случае должен НЕ считать это
    подтверждением отсутствия записи (см. main: сеть недоступна — не пишем
    вообще)."""
    page = 1
    while page <= 20:
        data = firefly_get(token, "/api/v1/exchange-rates", {"page": page, "limit": 50})
        items = data.get("data", [])
        if not items:
            break
        for item in items:
            attr = item.get("attributes", {})
            if (attr.get("from_currency_code") == from_currency
                    and attr.get("to_currency_code") == to_currency
                    and (attr.get("date") or "")[:10] == date_str):
                return attr.get("rate")
        meta = data.get("meta", {}).get("pagination", {})
        if page >= meta.get("total_pages", 1):
            break
        page += 1
    return None


def write_pair(token, from_currency, to_currency, date_str, rate):
    """Пишет ОДНУ пару курса, если она реально отличается от уже
    сохранённой. Возвращает 'written', 'skipped' либо бросает исключение —
    вызывающий код решает, что делать с ошибкой (main прерывается сразу,
    чтобы не писать половину пар за один прогон)."""
    cur_existing = existing_rate(token, from_currency, to_currency, date_str)
    if cur_existing is not None and abs(float(cur_existing) - float(rate)) < 1e-9:
        print("= %s %s->%s: уже есть, без изменений (%s)"
              % (date_str, from_currency, to_currency, rate))
        return "skipped"
    firefly_post(token, "/api/v1/exchange-rates", {
        "from": from_currency, "to": to_currency, "date": date_str, "rate": str(rate),
    })
    print("+ %s %s->%s: записано (%s)" % (date_str, from_currency, to_currency, rate))
    return "written"


def main():
    token = read_env(ENV_FILE).get("FIREFLY_TOKEN")
    if not token:
        print("Ошибка: FIREFLY_TOKEN не найден в %s" % ENV_FILE, file=sys.stderr)
        return 1

    date_str, rates = latest_rates_from_csv(RATES_CSV)
    if date_str is None:
        print("Ошибка: %s не найден или пуст." % RATES_CSV, file=sys.stderr)
        return 1

    missing = TARGET_CURRENCIES - rates.keys()
    if missing:
        print("Ошибка: в rates.csv на %s нет курсов для: %s. Ничего не пишу."
              % (date_str, ", ".join(sorted(missing))), file=sys.stderr)
        return 1

    written, skipped = 0, 0
    for cur, rate in sorted(rates.items()):
        rate = float(rate)
        # Пара 1: EUR->cur, как и раньше (не используется pc_amount, но и не
        # мешает — оставлена на случай, если Firefly когда-нибудь начнёт её
        # использовать, или для ручной сверки в UI Firefly).
        # Пара 2: cur->EUR — ЭТО и есть та пара, которую реально использует
        # pc_amount (замерено 2026-08-21), обязательна.
        for from_c, to_c, r in ((("EUR", cur, rate)), (cur, "EUR", 1.0 / rate)):
            try:
                result = write_pair(token, from_c, to_c, date_str, round(r, 6))
            except urllib.error.HTTPError as e:
                body = e.read()[:200]
                print("Ошибка записи %s %s->%s: HTTP %d — %s"
                      % (date_str, from_c, to_c, e.code, body), file=sys.stderr)
                return 1
            except Exception as e:
                print("Ошибка записи %s %s->%s: %s" % (date_str, from_c, to_c, e),
                      file=sys.stderr)
                return 1
            if result == "written":
                written += 1
            else:
                skipped += 1

    print("Готово: %s — записано %d, без изменений %d." % (date_str, written, skipped))

    if written == 0:
        print("Пересчёт pc_amount не запускаю — новых курсов не было.")
        return 0

    print("Запускаю пересчёт pc_amount в Firefly (может занять время)...")
    try:
        proc = subprocess.run(RECALC_CMD, capture_output=True, text=True, timeout=300)
    except Exception as e:
        print("Ошибка запуска пересчёта: %s. Курсы записаны, но pc_amount "
              "мог не обновиться — прогони команду руками:\n  %s"
              % (e, " ".join(RECALC_CMD)), file=sys.stderr)
        return 1
    if proc.returncode != 0:
        print("Пересчёт завершился с кодом %d. Курсы записаны, но pc_amount "
              "мог не обновиться полностью:\n%s" % (proc.returncode, proc.stderr[-500:]),
              file=sys.stderr)
        return 1
    print("Готово: pc_amount пересчитан.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
