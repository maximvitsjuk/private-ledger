#!/usr/bin/env python3
"""
rates.py — сбор курсов валют ЕЦБ (Mac-часть, READINESS.md пункт D).

`--update` тянет СЕГОДНЯШНИЙ курс (`eurofxref-daily.xml`) и добавляет/
обновляет одну дату в rates.csv.

`--history` тянет курсы ЕЦБ за последние ~90 дней (`eurofxref-hist-90d.xml`,
только рабочие дни — ЕЦБ не публикует курс по выходным/праздникам) и вносит
их все разом. Разовый бэкфилл: решено 2026-08-20 (см. viewer-decisions.md) —
хотя Firefly и `pc_amount`-пересчёт во вьюере используют только САМЫЙ СВЕЖИЙ
курс, а не курс на дату конкретной транзакции, для точного бухучёта важно
знать, по какому курсу трата ДЕЙСТВИТЕЛЬНО прошла в свой день. Это сырьё для
будущего сравнения в «Сводке» («сколько это стоило по курсу на день траты»),
сама фича пока не строится — здесь только накопление данных, чтобы они не
потерялись, пока фичи ещё нет.

`--push` копирует rates.csv на Pi по Tailscale (scp) и запускает там
импортёр (~/finance-bot/import_rates.py, пункт 10, currency-rates-plan.md)
одной ssh-командой. Токен Firefly маку НЕ нужен и здесь не появляется —
импорт выполняется на Pi, токен остаётся там; мак получает право положить
файл, а не право писать в базу. Импортёр сам решает, что из накопленной
истории реально нужно Firefly (только самый свежий день) — здесь это не
дублируется.

Обычный сценарий: `rates.py --update --push` (все флаги можно комбинировать
в любом сочетании, в порядке update → history → push).

rates.csv — НАКАПЛИВАЕТСЯ (upsert по паре дата+валюта), а не перезаписывается
одним днём: каждый вызов сливает новые строки с уже собранными, не теряя
историю. Формат: date,base,currency,rate — rate = сколько единиц currency за
1 EUR на дату date. Публичные данные, в git класть можно.
"""
import argparse
import csv
import datetime
import subprocess
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

ECB_DAILY_URL = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml"
ECB_HIST90_URL = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist-90d.xml"
SCRIPT_DIR = Path(__file__).resolve().parent
CSV_PATH = SCRIPT_DIR / "rates.csv"

# По умолчанию — то, что видно в приглашении Pi (pi@firefly). Если у тебя
# ssh настроен иначе (другой алиас в ~/.ssh/config, другой пользователь) —
# переопредели флагом --host при вызове, менять код не нужно.
PUSH_HOST_DEFAULT = "pi@firefly"
REMOTE_RATES_PATH = "finance-bot/rates.csv"
REMOTE_IMPORT_CMD = "python3 ~/finance-bot/import_rates.py"

# Валюты, реально используемые в счетах на 2026-08-20 (README/READINESS.md):
# EUR (база, в файл не пишем отдельной строкой — rate к самой себе не нужен),
# USD, SEK, DKK. Требуем их на КАЖДУЮ дату (и в дневном файле, и в истории) —
# это стабильные валюты евро-эпохи, пробел в любой из них означает, что
# источник сломан или сменил формат, а не что можно тихо продолжить.
REQUIRED_CURRENCIES = {"USD", "SEK", "DKK"}

NS = {"ecb": "http://www.ecb.int/vocabulary/2002-08-01/eurofxref"}


def fetch_xml(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": "personal-finances-rates/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def parse_days(xml_bytes):
    """Разбирает XML ЕЦБ (и дневной формат с одним <Cube time=...>, и
    исторический с несколькими) в {date_str: {currency: rate}}. Бросает
    ValueError на любую структурную проблему — вызывающий код обязан не
    писать файл, если это исключение вылетело (проверка ДО записи)."""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as e:
        raise ValueError(f"XML не парсится: {e}")

    time_cubes = root.findall(".//ecb:Cube[@time]", NS)
    if not time_cubes:
        raise ValueError("не нашёл ни одного <Cube time=...> — не похоже на формат ЕЦБ")

    result = {}
    for cube_time in time_cubes:
        date_str = cube_time.attrib.get("time")
        if not date_str:
            raise ValueError("у Cube нет атрибута time")
        try:
            datetime.date.fromisoformat(date_str)
        except ValueError:
            raise ValueError(f"дата '{date_str}' не похожа на ISO-дату")

        rates = {}
        for cube in cube_time.findall("ecb:Cube", NS):
            cur = cube.attrib.get("currency")
            rate_str = cube.attrib.get("rate")
            if not cur or not rate_str:
                continue
            try:
                rate = float(rate_str)
            except ValueError:
                raise ValueError(f"{date_str}: курс '{rate_str}' для {cur} не число")
            if rate <= 0:
                raise ValueError(f"{date_str}: курс для {cur} <= 0 ({rate}) — похоже на битые данные")
            rates[cur] = rate

        if not rates:
            raise ValueError(f"{date_str}: ни одного курса не найдено внутри Cube")

        missing = REQUIRED_CURRENCIES - rates.keys()
        if missing:
            raise ValueError(f"{date_str}: в ответе ЕЦБ нет нужных валют: {', '.join(sorted(missing))}")

        result[date_str] = rates

    return result


def load_existing(path=CSV_PATH):
    """{(date, currency): rate} из уже накопленного rates.csv. Если файла нет
    или он повреждён — считаем, что истории пока нет (пустой словарь), но
    сам файл при этом не трогаем, пока не допишем валидные новые данные."""
    if not path.exists():
        return {}
    try:
        result = {}
        with path.open(newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                result[(row["date"], row["currency"])] = float(row["rate"])
        return result
    except Exception:
        return {}


def merge_and_write(by_date, path=CSV_PATH):
    """by_date: {date_str: {currency: rate}}. Сливает (upsert по дата+валюта)
    с уже накопленными данными и атомарно перезаписывает файл целиком,
    отсортированным по дате и валюте — не теряет историю от прошлых вызовов."""
    existing = load_existing(path)
    for date_str, rates in by_date.items():
        for cur, rate in rates.items():
            existing[(date_str, cur)] = rate

    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with tmp_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["date", "base", "currency", "rate"])
        for (date_str, cur), rate in sorted(existing.items()):
            w.writerow([date_str, "EUR", cur, rate])
    tmp_path.replace(path)
    return existing


def cmd_update():
    try:
        xml_bytes = fetch_xml(ECB_DAILY_URL)
    except urllib.error.URLError as e:
        print(f"Ошибка сети: не удалось скачать курсы ЕЦБ ({e.reason}). rates.csv не тронут.", file=sys.stderr)
        return 1
    except Exception as e:
        print(f"Неожиданная ошибка при скачивании: {e}. rates.csv не тронут.", file=sys.stderr)
        return 1

    try:
        by_date = parse_days(xml_bytes)
    except ValueError as e:
        print(f"Битый или неожиданный XML: {e}. rates.csv не тронут.", file=sys.stderr)
        return 1

    (date_str,) = by_date.keys()
    rates = by_date[date_str]
    total = merge_and_write(by_date)
    days = len({d for d, _ in total.keys()})
    shown = ", ".join(f"{c}={rates[c]}" for c in sorted(REQUIRED_CURRENCIES))
    print(f"OK: rates.csv обновлён — день {date_str}, база EUR, {len(rates)} валют ({shown}). "
          f"Всего дней в файле: {days}.")
    return 0


def cmd_history():
    try:
        xml_bytes = fetch_xml(ECB_HIST90_URL)
    except urllib.error.URLError as e:
        print(f"Ошибка сети: не удалось скачать историю курсов ЕЦБ ({e.reason}). rates.csv не тронут.", file=sys.stderr)
        return 1
    except Exception as e:
        print(f"Неожиданная ошибка при скачивании истории: {e}. rates.csv не тронут.", file=sys.stderr)
        return 1

    try:
        by_date = parse_days(xml_bytes)
    except ValueError as e:
        print(f"Битый или неожиданный XML истории: {e}. rates.csv не тронут.", file=sys.stderr)
        return 1

    total = merge_and_write(by_date)
    days = len({d for d, _ in total.keys()})
    lo, hi = min(by_date), max(by_date)
    print(f"OK: история загружена — {len(by_date)} дней ({lo} .. {hi}) слиты в rates.csv. "
          f"Всего дней в файле теперь: {days}.")
    return 0


def cmd_push(host):
    if not CSV_PATH.exists():
        print(f"Ошибка: {CSV_PATH} не найден — сначала --update (и/или --history). Ничего не отправляю.", file=sys.stderr)
        return 1

    # Путь в scp-назначении БЕЗ ведущего ~ и БЕЗ / — так он трактуется
    # относительно домашней папки пользователя на Pi независимо от версии
    # scp/ssh (тильда в remote-части команды разворачивается не везде
    # одинаково надёжно).
    print(f"Копирую {CSV_PATH.name} на {host}:{REMOTE_RATES_PATH} ...")
    scp = subprocess.run(["scp", str(CSV_PATH), f"{host}:{REMOTE_RATES_PATH}"])
    if scp.returncode != 0:
        print(f"Ошибка: scp завершился с кодом {scp.returncode} — файл мог не доехать. "
              f"Импорт НЕ запускаю.", file=sys.stderr)
        return 1

    print(f"Запускаю импортёр на {host} ...")
    ssh = subprocess.run(["ssh", host, REMOTE_IMPORT_CMD])
    if ssh.returncode != 0:
        print(f"Импортёр на Pi завершился с кодом {ssh.returncode} — файл скопирован, "
              f"но запись в Firefly могла пройти не полностью. Смотри вывод импортёра выше.",
              file=sys.stderr)
        return 1

    print("OK: --push завершён — файл на Pi, импортёр отчитался успехом (см. вывод выше).")
    return 0


def main():
    parser = argparse.ArgumentParser(
        description="Курсы валют ЕЦБ для personal-finances (Mac качает и заливает, Pi импортирует)"
    )
    parser.add_argument("--update", action="store_true", help="скачать сегодняшний курс ЕЦБ и добавить его в rates.csv")
    parser.add_argument("--history", action="store_true", help="скачать курсы ЕЦБ за последние ~90 дней и слить их в rates.csv")
    parser.add_argument("--push", action="store_true", help="скопировать rates.csv на Pi и запустить там импортёр в Firefly")
    parser.add_argument("--host", default=PUSH_HOST_DEFAULT,
                        help=f"ssh-адрес Pi для --push (по умолчанию {PUSH_HOST_DEFAULT!r})")
    args = parser.parse_args()

    if not (args.update or args.history or args.push):
        parser.print_help()
        return 1

    # Порядок фиксирован: сначала скачать(-и), потом отправить — --push после
    # --update/--history в одной команде всегда видит уже обновлённый файл,
    # а не вчерашний.
    rc = 0
    if args.update:
        rc = cmd_update() or rc
    if args.history:
        rc = cmd_history() or rc
    if args.push:
        rc = cmd_push(args.host) or rc
    return rc


if __name__ == "__main__":
    sys.exit(main())
