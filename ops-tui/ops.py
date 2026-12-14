#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ops.py — панель состояния и действий стека Firefly на Raspberry Pi.

ФАЗА 1. Панель показывает состояние и предлагает действия по проблемной строке.

Принципы (см. research/ops-tui-plan.md):
  * ДИАГНОСТИКА ПЕРЕД ПОЧИНКОЙ. В меню строки логи идут раньше рестарта:
    перезапуск упавшего сервиса стирает причину падения.
  * Реестр действий фиксирован. Команды — argv-списки, shell=True не
    используется, параметров от пользователя нет.
  * sudo спрашивает пароль в терминале как обычно. NOPASSWD-whitelist не
    добавляем — это и есть выигрыш TUI перед веб-панелью.
  * Секреты не выводятся. Логи прогоняются через фильтр: значения из .env
    затираются, иначе в журнале бота светится Telegram-токен.
  * Необратимых действий в реестре нет. docker prune, восстановление БД и
    тест DR даются шпаргалкой для копипаста, а не кнопкой.

Запуск на Pi:
    python3 ~/ops.py          полноэкранная панель
    python3 ~/ops.py --once   один снимок текстом
    python3 ~/ops.py --help   справка
"""

import curses
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
import threading
import time
import urllib.error
import urllib.request
from collections import namedtuple

# ── Конфигурация ───────────────────────────────────────────────────────────────

HOME          = os.path.expanduser("~")
ENV_FILE      = os.path.join(HOME, "finance-bot", ".env")
MAC_HEARTBEAT = os.path.join(HOME, "last-mac-backup-ok")
DR_TEST_FILE  = os.path.join(HOME, ".firefly-restore-test")
OPS_LOG       = os.path.join(HOME, "ops.log")
DOCS_FILE     = os.path.join(HOME, "docs", "operations.md")
COMPOSE_FILE  = os.path.join(HOME, "firefly", "docker-compose.yml")
BACKUP_LOG    = "/var/log/firefly-backup.log"
BACKUP_UNIT   = "firefly-backup.service"
FIREFLY_URL   = "http://localhost/api/v1/about"

# Курсы валют (пункт 10, currency-rates-plan.md): мак кладёт rates.csv сюда
# через `rates.py --push` (scp), импортёр читает этот же файл.
RATES_FILE    = os.path.join(HOME, "finance-bot", "rates.csv")
IMPORT_RATES  = os.path.join(HOME, "finance-bot", "import_rates.py")

CONTAINERS = [
    ("firefly_iii_core",     "core"),
    ("firefly_iii_db",       "db"),
    ("firefly_iii_cron",     "cron"),
    ("firefly_iii_importer", "importer"),
]
UNITS = [
    ("rybka-bot",      "rybka-bot"),
    ("balance-viewer", "balance-vw"),
]

REFRESH_SEC  = 10
CMD_TIMEOUT  = 5
HTTP_TIMEOUT = 5

# USB-бэкап ручной (втыкаешь диск) — пороги мягче, чем у ежедневного Mac-бэкапа,
# иначе панель светит жёлтым всегда и её перестают читать.
USB_WARN_DAYS,  USB_FAIL_DAYS  = 14, 30
MAC_WARN_DAYS,  MAC_FAIL_DAYS  = 2, 4
DR_WARN_DAYS,   DR_FAIL_DAYS   = 183, 275
DISK_WARN_PCT,  DISK_FAIL_PCT  = 80, 90
TEMP_WARN_C,    TEMP_FAIL_C    = 70.0, 80.0
# Курсы валют — ЕЦБ публикует только по будням, поэтому порог мягче, чем у
# ежедневных бэкапов: 3 дня захватывает длинные выходные без ложной тревоги,
# 8 дней — уже реальная забытая неделя.
RATES_WARN_DAYS, RATES_FAIL_DAYS = 3, 8
# WARN, если юнит перезапускался БОЛЬШЕ этого за последний час (окно, не за всю жизнь).
# Ночной self-restart бота даёт ~1/сутки и флаг не поднимает; крэш-луп — много/час и поднимает.
RESTARTS_WARN                  = 3

OK, WARN, FAIL, UNKNOWN = "OK", "WARN", "FAIL", "UNKNOWN"
# Короткий маркер слева — только для узкого экрана, где колонка СТАТУС не влезает
NARROW_MARK = {OK: "  ", WARN: "! ", FAIL: "!!", UNKNOWN: "? "}

# pct       — заполненность 0..100 для полос-индикаторов (где осмысленно)
# short     — компактная подпись для сводки системы в шапке (проценты)
# short_abs — она же в абсолютных величинах (ГБ); нет — значит форма одна
Check  = namedtuple("Check", "name status text key pct short short_abs",
                    defaults=(None, None, None))
Action = namedtuple("Action", "label kind payload")

# Тема оформления. Переключается флагом --pipboy, по умолчанию обычная.
THEME = {"pipboy": False}

# Вид сводки системы: проценты или абсолютные значения. Клавиша v.
PREFS_FILE = os.path.join(HOME, ".ops-view")
PREFS = {"absolute": False}


def load_prefs():
    try:
        with open(PREFS_FILE, "r", encoding="utf-8") as f:
            PREFS["absolute"] = f.read().strip() == "abs"
    except OSError:
        pass


def save_prefs():
    try:
        with open(PREFS_FILE, "w", encoding="utf-8") as f:
            f.write("abs" if PREFS["absolute"] else "pct")
    except OSError:
        pass

# kind:
#   cmd   — выполнить argv в живом терминале (может спросить пароль sudo)
#   logs  — захватить вывод, затереть секреты, показать в просмотрщике
#   doc   — показать раздел ~/docs/operations.md (или встроенную подсказку)
#   note  — показать текст-рекомендацию
#   dr    — записать сегодняшнюю дату в ~/.firefly-restore-test


# ── Утилиты ────────────────────────────────────────────────────────────────────

def run(argv, timeout=CMD_TIMEOUT):
    """Выполнить команду. Возвращает (rc, stdout). Никогда не бросает."""
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout or "").strip()
    except FileNotFoundError:
        return 127, ""
    except subprocess.TimeoutExpired:
        return 124, ""
    except Exception:
        return 1, ""


def safe(fn):
    """Проверка никогда не роняет панель: исключение → статус UNKNOWN."""
    def wrapper(*a, **kw):
        try:
            return fn(*a, **kw)
        except Exception as e:
            return [Check(fn.__name__, UNKNOWN, "ошибка: %s" % type(e).__name__,
                          fn.__name__)]
    return wrapper


MONTHS = {m: i + 1 for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
     "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"])}


def plural_days(n):
    n = int(n)
    if 11 <= n % 100 <= 14:
        return "дней"
    return {1: "день", 2: "дня", 3: "дня", 4: "дня"}.get(n % 10, "дней")


def fmt_age(seconds):
    if seconds is None:
        return "—"
    if seconds < 90 * 60:
        m = int(seconds // 60)
        return "только что" if m < 2 else "%d мин назад" % m
    if seconds < 36 * 3600:
        return "%d ч назад" % int(seconds // 3600)
    d = int(seconds // 86400)
    return "%d %s назад" % (d, plural_days(d))


def age_status(seconds, warn_days, fail_days):
    if seconds is None:
        return UNKNOWN
    d = seconds / 86400.0
    if d > fail_days:
        return FAIL
    if d > warn_days:
        return WARN
    return OK


def parse_systemd_ts(s):
    """'Sun 2026-07-19 13:33:11 CEST' → datetime. Аббревиатуру TZ игнорируем:
    strptime %Z не разбирает CEST надёжно, а нам нужен возраст в днях."""
    parts = s.split()
    if len(parts) < 3:
        return None
    try:
        return datetime.datetime.strptime(parts[1] + " " + parts[2],
                                          "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def parse_log_ts(s):
    """'Sun 19 Jul 13:33:11 CEST 2026: текст' → datetime."""
    parts = s.split()
    if len(parts) < 6:
        return None
    try:
        day = int(parts[1])
        mon = MONTHS[parts[2]]
        hh, mm, ss = (int(x) for x in parts[3].split(":"))
        year = int(parts[5].rstrip(":"))
        return datetime.datetime(year, mon, day, hh, mm, ss)
    except (ValueError, KeyError, IndexError):
        return None


def age_seconds(dt):
    return None if dt is None else max(0.0,
                                       (datetime.datetime.now() - dt).total_seconds())


def read_env(path):
    """Все пары KEY=VALUE из .env. Значения используются только внутри."""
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


def redact(text):
    """Затереть значения секретов из .env в произвольном тексте.

    Журнал бота содержит Telegram-токен в URL запросов; без этого фильтра
    показывать логи в панели нельзя.
    """
    for key, value in read_env(ENV_FILE).items():
        if value and len(value) >= 8:
            text = text.replace(value, "<%s СКРЫТ>" % key)
    return text


def audit(action_id, rc):
    """Журнал действий: что запускали и с каким кодом. Без вывода команд."""
    try:
        with open(OPS_LOG, "a", encoding="utf-8") as f:
            f.write("%s\t%s\trc=%s\n"
                    % (datetime.datetime.now().isoformat(timespec="seconds"),
                       action_id, rc))
    except OSError:
        pass


def doc_section(heading_substr):
    """Достать раздел из ~/docs/operations.md по подстроке заголовка."""
    try:
        with open(DOCS_FILE, "r", encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        return ["Файл %s не найден." % DOCS_FILE,
                "",
                "Скопируй документацию на Pi, чтобы читать её отсюда:",
                "  scp ~/Documents/app-projects/personal-finances/\\",
                "      firefly/operations.md pi@firefly:~/docs/operations.md"]
    out, capture, level, in_code = [], False, 0, False
    for line in lines:
        # Комментарии внутри ```-блоков (`# USB-бэкап:`) — не заголовки.
        # Без этой проверки раздел с bash-примерами обрывается на первом же.
        if line.lstrip().startswith("```"):
            in_code = not in_code
        elif not in_code and line.startswith("#"):
            cur = len(line) - len(line.lstrip("#"))
            if capture and cur <= level:
                break
            if not capture and heading_substr.lower() in line.lower():
                capture, level = True, cur
        if capture:
            out.append(line)
    return out or ["Раздел «%s» в operations.md не найден." % heading_substr]


# ── Проверки ───────────────────────────────────────────────────────────────────

@safe
def check_containers():
    rc, out = run(["docker", "ps", "--format", "{{.Names}}\t{{.Status}}"])
    if rc == 127:
        return [Check("docker", UNKNOWN, "docker не найден", "docker")]
    if rc != 0:
        return [Check("docker", FAIL, "docker не отвечает", "docker")]
    running = {}
    for line in out.splitlines():
        if "\t" in line:
            name, status = line.split("\t", 1)
            running[name.strip()] = status.strip()
    checks = []
    for full, short in CONTAINERS:
        st = running.get(full)
        key = "container:" + full
        if st is None:
            checks.append(Check(short, FAIL, "не запущен", key))
        elif "unhealthy" in st.lower():
            checks.append(Check(short, FAIL, "unhealthy", key))
        elif "restarting" in st.lower():
            checks.append(Check(short, FAIL, "перезапускается", key))
        else:
            checks.append(Check(short, OK, st.split(" (")[0].lower(), key))
    return checks


@safe
def check_firefly_api():
    token = read_env(ENV_FILE).get("FIREFLY_TOKEN")
    if not token:
        return [Check("api", UNKNOWN, "нет токена в .env", "api")]
    req = urllib.request.Request(
        FIREFLY_URL,
        headers={"Authorization": "Bearer " + token, "Accept": "application/json"})
    try:
        started = time.time()
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            body = json.loads(resp.read().decode("utf-8", "replace"))
        ms = int((time.time() - started) * 1000)
        return [Check("api", OK, "v%s, %d мс"
                      % (body.get("data", {}).get("version", "?"), ms), "api")]
    except urllib.error.HTTPError as e:
        return [Check("api", FAIL, "HTTP %d" % e.code,
                      "api401" if e.code == 401 else "api")]
    except Exception:
        return [Check("api", FAIL, "не отвечает", "api")]


def recent_restarts(unit, since="1 hour ago"):
    """Сколько раз юнит перезапускался за окно (по журналу systemd).

    Считаем строку systemd «Scheduled restart job» — она возникает ровно на
    каждый рестарт и НЕ приходит из логов приложения, поэтому счётчик чистый.
    Ночной self-restart даёт ~1/сутки, крэш-луп — много за час. Возвращает число
    или None, если журнал недоступен (нет прав / нет команды)."""
    rc, out = run(["journalctl", "-u", unit, "--since", since,
                   "-o", "cat", "--no-pager"], timeout=8)
    if rc != 0:
        return None
    return sum(1 for ln in out.splitlines() if "Scheduled restart job" in ln)


@safe
def check_units():
    checks = []
    for unit, short in UNITS:
        _, state = run(["systemctl", "is-active", unit])
        if state == "active":
            recent = recent_restarts(unit)
            if recent is not None and recent > RESTARTS_WARN:
                checks.append(Check(short, WARN,
                                    "активен, но %d рестартов за час" % recent,
                                    "unit:" + unit))
            else:
                checks.append(Check(short, OK, "активен", "unit:" + unit))
        elif state in ("inactive", "failed", "activating", "deactivating"):
            checks.append(Check(short, FAIL, state, "unit:" + unit))
        else:
            checks.append(Check(short, UNKNOWN, state or "нет данных",
                                "unit:" + unit))
    return checks


@safe
def check_usb_backup():
    _, ts = run(["systemctl", "show", "-p", "ExecMainExitTimestamp",
                 "--value", BACKUP_UNIT])
    dt = parse_systemd_ts(ts) if ts else None
    if dt is None:
        try:
            with open(BACKUP_LOG, "r", encoding="utf-8", errors="replace") as f:
                lines = [ln for ln in f if "Backup complete" in ln]
            if lines:
                dt = parse_log_ts(lines[-1])
        except PermissionError:
            return [Check("usb-бэкап", UNKNOWN, "лог: нет доступа", "usb")]
        except OSError:
            pass
    if dt is None:
        return [Check("usb-бэкап", UNKNOWN, "нет данных", "usb")]
    secs = age_seconds(dt)
    return [Check("usb-бэкап", age_status(secs, USB_WARN_DAYS, USB_FAIL_DAYS),
                  fmt_age(secs), "usb")]


@safe
def check_mac_backup():
    try:
        secs = time.time() - os.stat(MAC_HEARTBEAT).st_mtime
    except OSError:
        return [Check("mac-бэкап", FAIL, "нет отметки", "mac")]
    return [Check("mac-бэкап", age_status(secs, MAC_WARN_DAYS, MAC_FAIL_DAYS),
                  fmt_age(secs), "mac")]


@safe
def check_heartbeat_cron():
    rc, out = run(["crontab", "-l"])
    if rc != 0:
        return [Check("heartbeat", UNKNOWN, "crontab недоступен", "cron")]
    if "firefly-heartbeat-check.sh" in out:
        return [Check("heartbeat", OK, "cron на месте", "cron")]
    return [Check("heartbeat", FAIL, "cron пропал", "cron")]


@safe
def check_dr_test():
    try:
        with open(DR_TEST_FILE, "r", encoding="utf-8") as f:
            raw = f.read().strip().split()[0]
        dt = datetime.datetime.strptime(raw, "%Y-%m-%d")
    except (OSError, ValueError, IndexError):
        return [Check("тест DR", WARN, "дата не записана", "dr")]
    secs = age_seconds(dt)
    days = int(secs // 86400)
    return [Check("тест DR", age_status(secs, DR_WARN_DAYS, DR_FAIL_DAYS),
                  "%d %s назад" % (days, plural_days(days)), "dr")]


@safe
def check_rates():
    """Курсы валют (пункт 10, currency-rates-plan.md): возраст самого
    свежего дня в rates.csv, а не время последней записи в файл — если
    --push доехал, но данные в нём внутри старые, это должно светить
    так же, как если бы файла не было вовсе."""
    if not os.path.exists(RATES_FILE):
        return [Check("курсы валют", UNKNOWN, "файла нет — не заливали", "rates")]
    latest = None
    try:
        import csv as _csv
        with open(RATES_FILE, newline="", encoding="utf-8") as f:
            for row in _csv.DictReader(f):
                d = row.get("date")
                if d and (latest is None or d > latest):
                    latest = d
    except OSError:
        return [Check("курсы валют", UNKNOWN, "файл не читается", "rates")]
    if latest is None:
        return [Check("курсы валют", UNKNOWN, "файл пуст", "rates")]
    try:
        dt = datetime.datetime.strptime(latest, "%Y-%m-%d")
    except ValueError:
        return [Check("курсы валют", UNKNOWN, "дата в файле не разбирается", "rates")]
    secs = age_seconds(dt)
    return [Check("курсы валют", age_status(secs, RATES_WARN_DAYS, RATES_FAIL_DAYS),
                  "обновлены " + fmt_age(secs), "rates")]


@safe
def check_system():
    checks = []

    total, _, free = shutil.disk_usage("/")
    used_pct = 100.0 * (total - free) / total
    st = FAIL if used_pct > DISK_FAIL_PCT else (
        WARN if used_pct > DISK_WARN_PCT else OK)
    gb = 1024.0 ** 3
    checks.append(Check("диск", st, "%.0f%%, своб %.1f ГБ"
                        % (used_pct, free / gb), "disk", used_pct,
                        "диск %.0f%%" % used_pct,
                        "диск %.1f/%.0f ГБ" % ((total - free) / gb, total / gb)))

    try:
        info = {}
        with open("/proc/meminfo") as f:
            for line in f:
                k, _, v = line.partition(":")
                info[k] = int(v.split()[0])
        avail_mb, total_mb = info["MemAvailable"] // 1024, info["MemTotal"] // 1024
        used = 100.0 * (total_mb - avail_mb) / max(1, total_mb)
        checks.append(Check("память",
                            WARN if avail_mb < total_mb * 0.1 else OK,
                            "своб %d/%d МБ" % (avail_mb, total_mb), "mem",
                            used, "ОЗУ %.0f%%" % used,
                            "ОЗУ %.1f/%.1f ГБ" % ((total_mb - avail_mb) / 1024.0,
                                                  total_mb / 1024.0)))
    except (OSError, KeyError, ValueError):
        checks.append(Check("память", UNKNOWN, "нет данных", "mem",
                            None, "ОЗУ ?"))

    temp = None
    rc, out = run(["vcgencmd", "measure_temp"])
    if rc == 0 and "=" in out:
        try:
            temp = float(out.split("=")[1].split("'")[0])
        except (ValueError, IndexError):
            temp = None
    if temp is None:
        try:
            with open("/sys/class/thermal/thermal_zone0/temp") as f:
                temp = int(f.read().strip()) / 1000.0
        except (OSError, ValueError):
            temp = None
    if temp is None:
        checks.append(Check("температура", UNKNOWN, "нет данных", "temp",
                            None, "темп ?"))
    else:
        st = FAIL if temp > TEMP_FAIL_C else (WARN if temp > TEMP_WARN_C else OK)
        # шкала полосы: 30 °C — пусто, 90 °C — полная
        checks.append(Check("температура", st, "%.1f °C" % temp, "temp",
                            max(0.0, min(100.0, (temp - 30.0) / 60.0 * 100.0)),
                            "%.0f°C" % temp))

    try:
        with open("/proc/uptime") as f:
            up = float(f.read().split()[0])
        d, rem = divmod(int(up), 86400)
        h = rem // 3600
        checks.append(Check("аптайм", OK, "%d %s %d ч" % (d, plural_days(d), h),
                            "uptime", None,
                            "↑%dд" % d if d else "↑%dч" % h))
    except (OSError, ValueError, IndexError):
        checks.append(Check("аптайм", UNKNOWN, "нет данных", "uptime",
                            None, "↑?"))
    return checks


@safe
def check_tailscale():
    rc, out = run(["tailscale", "status", "--json"])
    if rc == 127:
        return [Check("tailscale", UNKNOWN, "не установлен", "ts", None, "TS ?")]
    if rc != 0 or not out:
        return [Check("tailscale", FAIL, "не отвечает", "ts", None, "TS ✗")]
    data = json.loads(out)
    state = data.get("BackendState", "?")
    if state != "Running":
        return [Check("tailscale", FAIL, state, "ts", None, "TS ✗")]
    ips = data.get("Self", {}).get("TailscaleIPs") or []
    ip4 = next((i for i in ips if ":" not in i), "?")
    return [Check("tailscale", OK, ip4, "ts", None, "TS " + ip4)]


SECTIONS = [
    ("FIREFLY", [check_containers, check_firefly_api, check_rates]),
    ("СЕРВИСЫ", [check_units]),
    ("БЭКАПЫ",  [check_usb_backup, check_mac_backup,
                 check_heartbeat_cron, check_dr_test]),
    ("СИСТЕМА", [check_system, check_tailscale]),
]


def collect():
    return [(title, [c for fn in fns for c in fn()]) for title, fns in SECTIONS]


def worst_status(sections):
    order = {OK: 0, UNKNOWN: 1, WARN: 2, FAIL: 3}
    worst = OK
    for _, checks in sections:
        for c in checks:
            if order[c.status] > order[worst]:
                worst = c.status
    return worst


# ── Реестр действий ────────────────────────────────────────────────────────────

COMPOSE = ["docker", "compose", "-f", COMPOSE_FILE]

TEMP_NOTE = """Как охладить Pi.

Если температура высокая — что сделать, по возрастанию усилий:

1. Проверить, не закрыт ли корпус и есть ли зазор вокруг Pi.
   Pi 5 греется заметно сильнее прошлых моделей.
2. Убрать Pi с тёплой поверхности и из закрытой ниши, поднять
   над столом — пассивный обдув снизу даёт несколько градусов.
3. Проверить, не запущено ли что-то тяжёлое: в панели строка
   «память», а подробнее — htop.
4. Если держится выше 80 °C постоянно — нужен активный обдув:
   официальный Active Cooler для Pi 5 либо корпус с вентилятором.

Троттлинг у Pi 5 начинается около 80-85 °C: система не сгорит,
но начнёт тормозить. Проверить, было ли:
   vcgencmd get_throttled     (0x0 — троттлинга не было)"""

USB_NOTE = """Как сделать USB-бэкап.

Бэкап на USB запускается тем, что ты физически втыкаешь диск
FIREFLY-BAK — udev-правило само поднимает firefly-backup.service.

Обычный порядок:

1. Найти флешку с меткой FIREFLY-BAK.
2. Воткнуть её в Pi — запустится автоматически, вручную ничего
   делать не нужно.
3. Дождаться в логе строки «Backup complete. Safe to remove
   drive.» — тогда диск можно вынимать:
      sudo tail -f /var/log/firefly-backup.log
4. Вынуть диск.

Если диск УЖЕ вставлен, а бэкап не пошёл: udev срабатывает только
в момент подключения, на уже вставленный диск — нет. Запусти
вручную действием ниже (или командой):
      sudo systemctl start firefly-backup.service

Учти: во время бэкапа контейнеры Firefly перезапускаются, то есть
Firefly на пару минут недоступен. Не делай это одновременно с
вводом трат."""

USB_PREP_NOTE = """Как сделать новую флешку пригодной для бэкапа.

Два общих требования, одинаковых для всех способов:
  • метка РОВНО «FIREFLY-BAK» — udev ловит именно её, без неё
    любой диск игнорируется;
  • файловая система — exFAT. Это проверено: рабочий диск сделан
    на маке в exFAT, и Pi его подхватывает. exFAT умеют все три
    платформы, поэтому готовить можно где удобно.

! Форматирование СТИРАЕТ диск целиком. Сначала точно опознай
устройство, чтобы не стереть системный диск или не тот носитель.

── СПОСОБ A — на маке (так сделан рабочий диск)

1. Дисковая утилита → View → «Show All Devices».
2. Выбрать саму флешку (устройство, не раздел под ним).
3. Erase → формат «ExFAT», схема «GUID Partition Map»,
   имя «FIREFLY-BAK» → Erase.

── СПОСОБ B — на Windows

1. Проводник → правой по флешке → «Форматировать».
2. Файловая система «exFAT», метка тома «FIREFLY-BAK» → Начать.

── СПОСОБ C — на Pi

exFAT на Pi создаёт mkfs.exfat (пакет exfatprogs, обычно уже стоит;
если нет — sudo apt install exfatprogs).

1. Найти флешку по размеру:
      lsblk -o NAME,SIZE,LABEL,MOUNTPOINT
   Напр. /dev/sda1. Дальше — ЕЁ имя, не системный диск.
2. Если смонтирована — отмонтировать:
      sudo umount /dev/sda1
3. Создать exFAT с меткой:
      sudo mkfs.exfat -L FIREFLY-BAK /dev/sda1

── ПОСЛЕ любого способа

Вставить флешку в Pi, проверить метку:
      lsblk -f | grep -i firefly-bak
udev поймает метку и запустит бэкап. Следить за ходом:
      sudo tail -f /var/log/firefly-backup.log

Если на флешке нет раздела вообще — сначала создать таблицу
разделов; см. раздел «Backup & Restore»."""

MAC_NOTE = """Как проверить и запустить Mac-бэкап.

Бэкап делает мак, а на Pi лишь кладётся отметка
~/last-mac-backup-ok при каждом успешном прогоне. Если отметка
устарела — либо мак был выключен, либо бэкап падает; Pi это
починить не может.

Что сделать НА МАКЕ:

1. Посмотреть журнал проверок:
      tail -5 ~/FireflyBackups/verify.log
2. Запустить бэкап вручную:
      launchctl kickstart -p gui/$(id -u)/com.firefly.backup
3. Проверить, что файл появился:
      ls -lht ~/FireflyBackups/ | head -3

Если мак просто был выключен несколько дней — это ложная тревога,
после первого же прогона строка позеленеет."""

CRON_NOTE = """Как проверить и восстановить heartbeat-cron.

Это dead-man's-switch: Pi раз в сутки проверяет, что мак делает
бэкапы, и шлёт алерт, если нет. Без него молчание мака никто не
заметит.

Если строки в crontab нет — восстановить:
      crontab -e
и добавить:
      0 12 * * * /home/pi/firefly-heartbeat-check.sh

Проверить, что скрипт на месте:
      ls -l ~/firefly-heartbeat-check.sh"""

API401_NOTE = """Как перевыпустить токен Firefly.

Если Firefly отвечает 401, токен недействителен. Из панели это не
чинится: токен выпускается в веб-интерфейсе.

1. Открыть Firefly по Tailscale-адресу в браузере.
2. Options → Profile → OAuth → Personal Access Tokens.
3. Удалить старый токен, создать новый.
4. На Pi вписать его в ~/finance-bot/.env (переменная FIREFLY_TOKEN),
   значение никуда не копировать и не пересылать.
5. Перезапустить потребителей:
      sudo systemctl restart rybka-bot balance-viewer
6. Обновить токен в Waterfly (Android) и Abacus (iPhone)."""

DISK_NOTE = """Как освободить место на диске.

Сначала посмотреть, кто занял место (клавиша u — что занимает
место), и только потом чистить. Если строка «диск» ещё зелёная —
правильное действие ничего не делать.

ОБРАЗЫ — чистить можно.
Обычно это старые версии Firefly, оставшиеся после
`docker compose pull`. Данных в них нет:

      docker image prune -a

Снесёт все образы, не используемые ЗАПУЩЕННЫМИ контейнерами —
поэтому сперва убедись, что стек поднят, иначе уедут и рабочие
образы. После этого первое обновление Firefly будет дольше:
образ скачается заново.

ТОМА (Local Volumes) — НЕ ТРОГАТЬ.
Это единственная строка в выводе, где лежат реальные данные.
«Неиспользуемый» том значит лишь «не подключён к запущенному
контейнеру», а не «пустой»: там может оказаться база MariaDB от
прошлой конфигурации.

      НИКОГДА: docker volume prune
      НИКОГДА: docker system prune --volumes

Если хочется разобраться — сначала смотреть, а не удалять:
      docker volume ls
      docker volume inspect <имя>

Другие обычные виновники нехватки места:
      sudo du -xh / --max-depth=2 2>/dev/null | sort -rh | head -20"""

DR_NOTE = """Как прогнать тест восстановления (DR).

Смысл: убедиться, что бэкапы реально содержат рабочие данные, а не
пустой файл. Untested backup ≠ backup. Прогонять раз в полгода.

Процедура — 7 шагов, ~5-10 минут, боевые данные не трогаются
(всё поднимается во временных контейнерах). Открой её в этом же
меню пунктом «читать процедуру».

Когда прогонишь — вернись сюда и нажми «записать дату прогона»,
иначе панель продолжит напоминать."""

RATES_NOTE = """Курсы валют для пересчёта в основную валюту (pc_amount).

Курсы качает мак и заливает на Pi — сам Pi наружу за курсами не
ходит (см. currency-rates-plan.md). Порядок на маке:

      cd currency-rates && python3 rates.py --update --push

«Загрузить из локального файла» ниже НЕ качает ничего из интернета
— Pi запускает импортёр над уже присланным файлом. Если строка
красная/жёлтая и файла ещё не было — сначала выполни --push с мака,
потом уже жми кнопку здесь."""


def actions_for(check):
    """Действия для строки. Первым идёт то, что помогает ПОНЯТЬ, потом чинилка."""
    k, st = check.key, check.status
    problem = st in (WARN, FAIL, UNKNOWN)

    if k.startswith("container:"):
        full = k.split(":", 1)[1]
        acts = [Action("полные логи контейнера", "logs",
                       ["docker", "logs", "--tail", "200", full])]
        if problem:
            acts.append(Action("поднять контейнеры (up -d)", "cmd",
                               COMPOSE + ["up", "-d"]))
            acts.append(Action("перезапустить контейнер", "cmd",
                               ["docker", "restart", full]))
        return acts

    if k == "docker":
        return [Action("статус docker", "logs",
                       ["systemctl", "status", "docker", "--no-pager"]),
                Action("запустить docker", "cmd",
                       ["sudo", "systemctl", "start", "docker"])]

    # Ниже у строк с рекомендацией нет пункта «что делать»: текст показывается
    # на экране строки сам, дублировать его кнопкой незачем.

    if k == "api401":
        return [Action("полные логи firefly_iii_core", "logs",
                       ["docker", "logs", "--tail", "200", "firefly_iii_core"])]

    if k == "api":
        acts = [Action("логи firefly_iii_core", "logs",
                       ["docker", "logs", "--tail", "80", "firefly_iii_core"])]
        if problem:
            acts.append(Action("перезапустить firefly_iii_core", "cmd",
                               ["docker", "restart", "firefly_iii_core"]))
        return acts

    if k == "rates":
        # «Загрузить из локального файла», НЕ «скачать» — Pi качать не
        # может по построению (currency-rates-plan.md). Действие есть
        # ВСЕГДА, не только при problem: повторный запуск безопасен
        # (импортёр сам пишет только при отличии от уже сохранённого).
        return [Action("загрузить из локального файла", "cmd",
                       ["python3", IMPORT_RATES])]

    if k.startswith("unit:"):
        unit = k.split(":", 1)[1]
        acts = [Action("вся история логов", "logs",
                       ["journalctl", "-u", unit, "-n", "300", "--no-pager"])]
        if problem:
            acts.append(Action("перезапустить %s" % unit, "cmd",
                               ["sudo", "systemctl", "restart", unit]))
        return acts

    if k == "usb":
        return [Action("как подготовить новую флешку", "note", USB_PREP_NOTE),
                Action("раздел Backup & Restore", "doc", "Backup & Restore"),
                Action("запустить бэкап (диск уже вставлен)", "cmd",
                       ["sudo", "systemctl", "start", BACKUP_UNIT])]

    if k == "mac":
        return [Action("раздел Мониторинг", "doc", "Мониторинг")]

    if k == "cron":
        return []

    if k == "dr":
        return [Action("процедура целиком", "doc",
                       "Тест-восстановление из бэкапа"),
                Action("записать дату прогона", "dr", None)]

    if k == "disk":
        return [Action("что занимает место (по категориям)", "diskview", None)]

    if k == "temp":
        return []

    if k == "ts":
        acts = [Action("статус tailscale", "logs", ["tailscale", "status"])]
        if problem:
            acts.append(Action("поднять tailscale", "cmd",
                               ["sudo", "tailscale", "up"]))
        return acts

    return []


# ── Выполнение действий ────────────────────────────────────────────────────────

def run_interactive(stdscr, argv, action_id):
    """Выполнить команду в живом терминале: sudo сможет спросить пароль."""
    curses.def_prog_mode()
    curses.endwin()
    if argv and argv[0] == "sudo":
        print("\n[sudo] Если ниже появится запрос пароля — это sudo.")
        print("      Введи пароль пользователя alive (символы не отображаются) и Enter.")
    print("\n$ " + " ".join(argv) + "\n")
    try:
        rc = subprocess.call(argv)
    except Exception as e:
        rc = 1
        print("Не удалось запустить: %s" % e)
    audit(action_id, rc)
    if rc == 0:
        print("\n✓ Выполнено (код 0).")
    else:
        print("\n✗ Команда завершилась с кодом %d — не выполнилась." % rc)
        if argv and argv[0] == "sudo":
            print("  Частая причина: не введён пароль sudo (или неверный).")
    try:
        input("Enter — вернуться в панель…")
    except EOFError:
        pass
    stdscr.clear()
    curses.reset_prog_mode()
    stdscr.refresh()
    return rc


def capture(argv, timeout=20):
    """Захватить вывод команды и затереть секреты."""
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        out = (p.stdout or "") + (p.stderr or "")
        rc = p.returncode
    except FileNotFoundError:
        return ["Команда не найдена: %s" % argv[0]]
    except subprocess.TimeoutExpired:
        return ["Команда не ответила за %d с." % timeout]
    except Exception as e:
        return ["Ошибка запуска: %s" % e]
    text = redact(out).replace("\t", "    ")
    lines = text.splitlines() or ["(пусто)"]
    if rc != 0:
        lines.append("")
        lines.append("— код возврата %d —" % rc)
    return lines


# ── Просмотрщик текста ─────────────────────────────────────────────────────────

def wrap_lines(lines, width):
    """Мягкий перенос по ширине с сохранением отступа.

    Без него в процедуре DR у команд отрезаются хвосты, и скопировать их
    из панели нельзя — а ровно за этим её и открывают.
    """
    out = []
    for line in lines:
        if len(line) <= width:
            out.append(line)
            continue
        indent = line[: len(line) - len(line.lstrip())][:8]
        chunks = textwrap.wrap(line.strip(), width=max(20, width - len(indent)),
                               break_long_words=True, break_on_hyphens=False)
        if not chunks:
            out.append("")
            continue
        out.append(indent + chunks[0])
        out.extend(indent + "  " + ch for ch in chunks[1:])
    return out


def human(nbytes):
    """Байты → человекочитаемо: 6.3 ГБ, 812 МБ, 44 КБ."""
    n = float(nbytes)
    for unit in ("Б", "КБ", "МБ", "ГБ", "ТБ"):
        if n < 1024 or unit == "ТБ":
            return ("%.0f %s" % (n, unit) if unit in ("Б", "КБ")
                    else "%.1f %s" % (n, unit))
        n /= 1024.0


def _du_bytes(path, timeout=25):
    """Размер каталога в байтах через du. None, если не удалось."""
    rc, out = run(["du", "-sxb", path], timeout=timeout)
    if rc != 0 or not out:
        return None
    try:
        return int(out.split()[0])
    except (ValueError, IndexError):
        return None


def collect_disk_usage():
    """Разбивка занятого места по категориям. Возвращает (total, free, items).

    items — [(подпись, байты, чистимо_ли)] по убыванию. Всё только чтение.
    """
    total, _, free = shutil.disk_usage("/")
    items = []

    # Docker — авторитетно из docker system df, не через du (иначе двойной счёт)
    rc, out = run(["docker", "system", "df", "--format",
                   "{{.Type}}\t{{.Size}}\t{{.Reclaimable}}"], timeout=15)
    if rc == 0 and out:
        label = {"Images": "Docker: образы", "Containers": "Docker: контейнеры",
                 "Local Volumes": "Docker: тома (ДАННЫЕ)",
                 "Build Cache": "Docker: кэш сборки"}
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) < 2:
                continue
            b = _parse_docker_size(parts[1])
            if b is None:
                continue
            # тома чистить нельзя — помечаем не-чистимыми, даже если docker
            # считает часть reclaimable
            recl = ("Reclaimable" in parts[-1] or "%" in parts[-1]) \
                and "Volumes" not in parts[0]
            items.append((label.get(parts[0], "Docker: " + parts[0]), b, recl))

    # Файловая система — крупные каталоги, не входящие в docker
    for path, name, clean in (
        ("/var/log",              "Системные логи", False),
        ("/var/cache/apt",        "Кэш пакетов APT", True),
        (os.path.expanduser("~"), "Домашний каталог", False),
        ("/var/backups",          "Системные бэкапы", False),
    ):
        if os.path.exists(path):
            b = _du_bytes(path)
            if b:
                items.append((name, b, clean))

    # systemd journal — отдельной командой
    rc, out = run(["journalctl", "--disk-usage"], timeout=10)
    if rc == 0 and out:
        m = re.search(r"([\d.]+)([KMGT]?)B?\b", out.replace(",", "."))
        if m:
            mult = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3,
                    "T": 1024**4}.get(m.group(2), 1)
            items.append(("Журнал systemd", int(float(m.group(1)) * mult), True))

    items.sort(key=lambda x: x[1], reverse=True)
    return total, free, items


def _parse_docker_size(s):
    """'6.134GB' / '371.9MB' / '0B' → байты."""
    m = re.match(r"([\d.]+)\s*([KMGT]?)i?B", s.strip())
    if not m:
        return None
    mult = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3,
            "T": 1024**4}.get(m.group(2), 1)
    return int(float(m.group(1)) * mult)


def disk_breakdown(stdscr):
    """Экран: что занимает место, по категориям, со шкалами. Только чтение."""
    stdscr.erase()
    addstr(stdscr, 0, 1, "Считаю размеры, это займёт несколько секунд…",
           curses.A_BOLD)
    stdscr.refresh()

    total, free, items = collect_disk_usage()
    used = total - free
    biggest = max((b for _, b, _ in items), default=1) or 1

    top = 0
    while True:
        stdscr.erase()
        h, w = stdscr.getmaxyx()
        used_pct = 100.0 * used / total if total else 0
        addstr(stdscr, 0, 1, "ЧТО ЗАНИМАЕТ МЕСТО", curses.A_BOLD)
        summary = "занято %s из %s (%.0f%%), свободно %s" % (
            human(used), human(total), used_pct, human(free))
        addstr(stdscr, 1, 1, summary,
               status_attr(FAIL if used_pct > DISK_FAIL_PCT
                           else WARN if used_pct > DISK_WARN_PCT else OK))
        addstr(stdscr, 2, 1, "─" * (w - 2), curses.A_DIM)

        body_h = max(1, h - 5)
        for i in range(body_h):
            idx = top + i
            if idx >= len(items):
                break
            name, b, clean = items[idx]
            barw = min(18, max(8, w - 44))
            line = "%-22s %9s %s %s" % (
                name[:22], human(b), bar(100.0 * b / biggest, barw),
                "· чистимо" if clean else "")
            addstr(stdscr, 3 + i, 1, line[: w - 2])

        note = ("Тома Docker — это ДАННЫЕ, их не чистить. "
                "«чистимо» = безопасно удалить.")
        addstr(stdscr, h - 2, 1, note[: w - 2], curses.A_DIM)
        pos = "%d-%d из %d" % (top + 1, min(top + body_h, len(items)), len(items))
        addstr(stdscr, h - 1, 1,
               "j/k листать   c — как чистить   q назад   " + pos, curses.A_DIM)
        stdscr.refresh()

        key = stdscr.getch()
        if key in (ord("q"), ord("Q"), 27):
            return
        if key in (ord("j"), curses.KEY_DOWN):
            top = min(top + 1, max(0, len(items) - body_h))
        elif key in (ord("k"), curses.KEY_UP):
            top = max(0, top - 1)
        elif key in (ord("c"), ord("C")):
            pager(stdscr, "Как освободить место", DISK_NOTE.splitlines())


def pager(stdscr, title, lines):
    """Прокручиваемый просмотрщик. j/k или пробел, q — назад."""
    top = 0
    while True:
        stdscr.erase()
        h, w = stdscr.getmaxyx()
        body_h = max(1, h - 3)
        view = wrap_lines(lines, w - 3)
        top = min(top, max(0, len(view) - body_h))
        addstr(stdscr, 0, 1, title[: w - 2], curses.A_BOLD)
        addstr(stdscr, 1, 1, "─" * (w - 2), curses.A_DIM)
        for i in range(body_h):
            idx = top + i
            if idx >= len(view):
                break
            addstr(stdscr, 2 + i, 1, view[idx])
        lines_n = len(view)
        pos = "%d-%d из %d" % (top + 1, min(top + body_h, lines_n), lines_n)
        addstr(stdscr, h - 1, 1, "j/k или пробел — листать   q — назад   " + pos,
               curses.A_DIM)
        stdscr.refresh()

        key = stdscr.getch()
        if key in (ord("q"), ord("Q"), 27):
            return
        if key in (ord("j"), curses.KEY_DOWN):
            top = min(top + 1, max(0, lines_n - body_h))
        elif key in (ord("k"), curses.KEY_UP):
            top = max(0, top - 1)
        elif key in (ord(" "), curses.KEY_NPAGE):
            top = min(top + body_h, max(0, lines_n - body_h))
        elif key == curses.KEY_PPAGE:
            top = max(0, top - body_h)
        elif key == ord("g"):
            top = 0
        elif key == ord("G"):
            top = max(0, lines_n - body_h)


def confirm(stdscr, text):
    """Подтверждение y/n. Возвращает True/False."""
    h, w = stdscr.getmaxyx()
    addstr(stdscr, h - 1, 1, " " * (w - 2))
    addstr(stdscr, h - 1, 1, (text + "  [y/n]")[: w - 2],
           curses.color_pair(2) | curses.A_BOLD)
    stdscr.refresh()
    while True:
        key = stdscr.getch()
        if key in (ord("y"), ord("Y")):
            return True
        if key in (ord("n"), ord("N"), 27, ord("q")):
            return False


DOC_INDEX = [
    ("Бэкап и восстановление",   "doc",  "Backup & Restore"),
    ("Тест восстановления (DR)", "doc",  "Тест-восстановление из бэкапа"),
    ("Мониторинг и watchdog",    "doc",  "Мониторинг"),
    ("Docker: рестарт и логи",   "doc",  "Docker"),
    ("Telegram-бот",             "doc",  "Telegram Bot"),
    ("Сеть и Tailscale",         "doc",  "Tailscale"),
    ("Обновления",               "doc",  "Updates"),
    ("Проверки безопасности",    "doc",  "Security Checks"),
    ("Диагностика неполадок",    "doc",  "Troubleshooting"),
    ("Место на диске",           "note", DISK_NOTE),
    ("Охлаждение Pi",            "note", TEMP_NOTE),
    ("Перевыпуск токена",        "note", API401_NOTE),
    ("USB-бэкап вручную",        "note", USB_NOTE),
    ("Подготовить новую флешку", "note", USB_PREP_NOTE),
    ("Бэкап на маке",            "note", MAC_NOTE),
    ("Курсы валют",              "note", RATES_NOTE),
]


# Строки, у которых на экране автоматически появляется рекомендация.
AUTO_NOTE = {"usb": USB_NOTE, "mac": MAC_NOTE, "cron": CRON_NOTE,
             "dr": DR_NOTE, "disk": DISK_NOTE, "temp": TEMP_NOTE,
             "api401": API401_NOTE, "rates": RATES_NOTE}


def head_lines(argv, n, title):
    """Первые n строк вывода команды, с заголовком. Секреты затираются."""
    out = capture(argv)[:n]
    return ["── " + title + " " + "─" * max(0, 40 - len(title))] + out + [""]


def detail_lines(check):
    """Что показать сразу при Enter: суть проблемы и живые данные.

    Смысл: не заставлять выбирать пункт меню, чтобы увидеть очевидное.
    Если строка неисправна — сверху идёт рекомендация (та самая
    «документация появляется автоматически»), ниже свежие логи.
    """
    k = check.key
    lines = ["Состояние: %s — %s" % (check.text, STATUS_TEXT[check.status]), ""]

    # Рекомендация показывается сама — это и есть «документация по проблеме
    # появляется автоматически», без выбора пунктов меню.
    auto_note = AUTO_NOTE.get(k)
    if auto_note and check.status != OK:
        lines += auto_note.splitlines() + [""]

    if k.startswith("unit:"):
        unit = k.split(":", 1)[1]
        lines += head_lines(["systemctl", "status", unit, "--no-pager", "-n", "0"],
                            12, "systemctl status")
        lines += head_lines(["journalctl", "-u", unit, "-n", "15", "--no-pager"],
                            15, "последние записи журнала")
    elif k.startswith("container:"):
        full = k.split(":", 1)[1]
        lines += head_lines(["docker", "ps", "-a", "--filter", "name=" + full,
                             "--format", "{{.Names}}  {{.Status}}"],
                            4, "контейнер")
        lines += head_lines(["docker", "logs", "--tail", "15", full],
                            15, "последние строки логов")
    elif k == "api":
        lines += head_lines(["docker", "logs", "--tail", "15",
                             "firefly_iii_core"], 15, "логи firefly_iii_core")
    elif k == "ts":
        lines += head_lines(["tailscale", "status"], 15, "tailscale status")
    elif k == "disk":
        lines += head_lines(["docker", "system", "df"], 8, "место в docker")
    elif k == "temp":
        lines += head_lines(["vcgencmd", "get_throttled"], 3,
                            "троттлинг (0x0 — не было)")
    elif k == "cron":
        lines += head_lines(["crontab", "-l"], 12, "текущий crontab")
    elif auto_note and check.status == OK:
        lines += auto_note.splitlines()

    return lines


def doc_index(stdscr):
    """Оглавление документации: разделы operations.md и памятки."""
    sel = 0
    while True:
        stdscr.erase()
        h, w = stdscr.getmaxyx()
        addstr(stdscr, 0, 1, "ДОКУМЕНТАЦИЯ", curses.A_BOLD)
        addstr(stdscr, 1, 1, "─" * (w - 2), curses.A_DIM)
        for i, (label, kind, _) in enumerate(DOC_INDEX):
            if 3 + i >= h - 2:
                break
            mark = ">" if i == sel else " "
            src = "operations.md" if kind == "doc" else "памятка"
            addstr(stdscr, 3 + i, 1, "%s %-28s %s" % (mark, label, src),
                   curses.A_BOLD if i == sel else 0)
        addstr(stdscr, h - 1, 1, "j/k выбрать   Enter открыть   q назад",
               curses.A_DIM)
        stdscr.refresh()

        key = stdscr.getch()
        if key in (ord("q"), ord("Q"), 27):
            return
        if key in (ord("j"), curses.KEY_DOWN):
            sel = min(sel + 1, len(DOC_INDEX) - 1)
        elif key in (ord("k"), curses.KEY_UP):
            sel = max(sel - 1, 0)
        elif key in (curses.KEY_ENTER, 10, 13):
            label, kind, payload = DOC_INDEX[sel]
            if kind == "doc":
                pager(stdscr, "operations.md — " + label, doc_section(payload))
            else:
                pager(stdscr, label, payload.splitlines())


def execute_action(stdscr, check, a):
    """Выполнить одно действие. Возвращает True, если состояние могло измениться."""
    if a.kind == "note":
        pager(stdscr, check.name, a.payload.splitlines())
    elif a.kind == "doc":
        pager(stdscr, "operations.md — " + a.payload, doc_section(a.payload))
    elif a.kind == "logs":
        pager(stdscr, a.label, capture(a.payload))
    elif a.kind == "dr":
        if confirm(stdscr, "Записать сегодняшнюю дату как дату теста DR?"):
            try:
                with open(DR_TEST_FILE, "w", encoding="utf-8") as f:
                    f.write(datetime.date.today().isoformat() + "\n")
                audit("dr:record", 0)
                pager(stdscr, "Готово", ["Дата записана в " + DR_TEST_FILE])
                return True
            except OSError as e:
                pager(stdscr, "Не получилось", [str(e)])
    elif a.kind == "diskview":
        disk_breakdown(stdscr)
    elif a.kind == "cmd":
        prompt = "Выполнить: " + " ".join(a.payload) + "?"
        if a.payload and a.payload[0] == "sudo":
            prompt += " (спросит пароль sudo)"
        if confirm(stdscr, prompt):
            run_interactive(stdscr, a.payload, " ".join(a.payload))
            return True
    return False


def detail_view(stdscr, check):
    """Экран строки: сразу показывает суть и живые данные, без выбора пунктов.

    Возвращает True, если состояние системы могло измениться.
    """
    if check.key == "docindex":
        doc_index(stdscr)
        return False

    acts = actions_for(check)
    changed = False
    lines = detail_lines(check)
    top = 0

    while True:
        stdscr.erase()
        h, w = stdscr.getmaxyx()
        foot = 2 if acts else 1
        body_h = max(1, h - 3 - foot)
        view = wrap_lines(lines, w - 3)
        top = min(top, max(0, len(view) - body_h))

        addstr(stdscr, 0, 1, "%s — %s" % (check.name, check.text), curses.A_BOLD)
        st = status_text(check) or STATUS_TEXT[check.status]
        addstr(stdscr, 0, max(0, w - len(st) - 2), st, status_attr(check.status))
        addstr(stdscr, 1, 1, "─" * (w - 2), curses.A_DIM)
        for i in range(body_h):
            if top + i >= len(view):
                break
            addstr(stdscr, 2 + i, 1, view[top + i])

        if acts:
            line = "   ".join("%d%s %s" % (n, "!" if a.kind in ("cmd", "dr")
                                           else "", a.label)
                              for n, a in enumerate(acts, start=1))
            addstr(stdscr, h - 2, 1, line[: w - 2], curses.A_BOLD)
        pos = "%d-%d из %d" % (top + 1, min(top + body_h, len(view)), len(view))
        addstr(stdscr, h - 1, 1,
               "j/k листать   q назад   " + pos, curses.A_DIM)
        stdscr.refresh()

        key = stdscr.getch()
        if key in (ord("q"), ord("Q"), 27):
            return changed
        if key in (ord("j"), curses.KEY_DOWN):
            top = min(top + 1, max(0, len(view) - body_h))
        elif key in (ord("k"), curses.KEY_UP):
            top = max(0, top - 1)
        elif key in (ord(" "), curses.KEY_NPAGE):
            top = min(top + body_h, max(0, len(view) - body_h))
        elif key == curses.KEY_PPAGE:
            top = max(0, top - body_h)
        elif ord("1") <= key <= ord("9"):
            idx = key - ord("1")
            if idx < len(acts):
                changed = execute_action(stdscr, check, acts[idx]) or changed
                lines = detail_lines(check)   # данные могли измениться


# ── Отрисовка панели ───────────────────────────────────────────────────────────

CP = {OK: 1, WARN: 2, FAIL: 3, UNKNOWN: 4}

# Пары цветов: 1 зелёный, 2 жёлтый, 3 красный, 4 голубой, 5 янтарный (жёлтый)
AMBER = 5


def init_colors():
    curses.use_default_colors()
    for pair, color in ((1, curses.COLOR_GREEN), (2, curses.COLOR_YELLOW),
                        (3, curses.COLOR_RED), (4, curses.COLOR_CYAN),
                        (AMBER, curses.COLOR_YELLOW)):
        try:
            curses.init_pair(pair, color, -1)
        except curses.error:
            pass


def status_attr(status):
    """Атрибуты для статуса с учётом темы.

    В pip-boy почти всё янтарное, но FAIL остаётся красным: если авария не
    видна боковым зрением, панель перестаёт выполнять свою работу.
    """
    if not THEME["pipboy"]:
        return curses.color_pair(CP[status]) | curses.A_BOLD
    if status == FAIL:
        return curses.color_pair(3) | curses.A_BOLD
    if status == WARN:
        return curses.color_pair(AMBER) | curses.A_BOLD
    # UNKNOWN намеренно НЕ приглушаем: тусклость означает служебные элементы
    # (рамку, часы, низ экрана), а статус несёт маркер [ ? ].
    return curses.color_pair(AMBER)


def base_attr():
    return curses.color_pair(AMBER) if THEME["pipboy"] else 0


def addstr(win, y, x, text, attr=0):
    h, w = win.getmaxyx()
    if y < 0 or y >= h or x >= w:
        return
    # В последнюю колонку писать можно везде, кроме правого нижнего угла —
    # там curses всегда бросает ошибку. Без w-x (а не w-x-1) не рисуется
    # правая граница рамки.
    limit = w - x - 1 if y == h - 1 else w - x
    try:
        win.addstr(y, x, text[: max(0, limit)], attr | base_attr())
    except curses.error:
        pass


SYSTEM_KEYS = ("disk", "mem", "temp", "uptime", "ts")

# Текст колонки «СТАТУС». Норма молчит — в системных строках её вообще нет,
# знак внимания и цвет появляются только при ухудшении.
STATUS_TEXT = {OK: "ок", WARN: "! внимание", FAIL: "!! АВАРИЯ", UNKNOWN: "? неясно"}


def status_text(check):
    """Норма молчит: у системных строк и у справочных статус не показываем."""
    if check.status == OK and (check.key in SYSTEM_KEYS
                               or check.key == "docindex"):
        return ""
    return STATUS_TEXT[check.status]


def system_strip(sections):
    """Сводка системы для шапки: [(подпись, статус)]."""
    by_key = {c.key: c for _, checks in sections for c in checks}
    out = []
    for k in SYSTEM_KEYS:
        c = by_key.get(k)
        if c is None:
            continue
        label = (c.short_abs if PREFS["absolute"] and c.short_abs else c.short)
        if label:
            out.append((("! " if c.status != OK else "") + label, c.status))
    return out


def bar(pct, width):
    """Полоса-индикатор в духе шкал пип-боя."""
    if pct is None or width < 4:
        return ""
    filled = int(round(max(0.0, min(100.0, pct)) / 100.0 * (width - 2)))
    return "[" + "|" * filled + "." * (width - 2 - filled) + "]"


BOOT_LINES = [
    "ТЕРМИНАЛ ОБСЛУЖИВАНИЯ FIREFLY",
    "",
    "ИНИЦИАЛИЗАЦИЯ...",
    "УЗЕЛ: FIREFLY / RASPBERRY PI 5",
    "КАНАЛ: TAILSCALE / ЗАЩИЩЁН",
    "",
    "ЗАГРУЗКА МОДУЛЯ ДИАГНОСТИКИ ..........",
    "ПРОВЕРКА ЦЕЛОСТНОСТИ ................ ОК",
    "",
    "> ДОСТУП РАЗРЕШЁН",
]


def boot_screen(stdscr):
    """Загрузочная заставка. Прерывается любой клавишей."""
    stdscr.nodelay(True)
    stdscr.erase()
    try:
        for row, line in enumerate(BOOT_LINES):
            for col in range(len(line)):
                addstr(stdscr, 2 + row, 3, line[: col + 1],
                       curses.color_pair(AMBER) | curses.A_BOLD)
                stdscr.refresh()
                time.sleep(0.004)
                if stdscr.getch() != -1:
                    raise KeyboardInterrupt
            time.sleep(0.05)
            if stdscr.getch() != -1:
                raise KeyboardInterrupt
        time.sleep(0.35)
    except KeyboardInterrupt:
        pass
    finally:
        # Слить буфер клавиш ОБЯЗАТЕЛЬНО до nodelay(False): иначе getch()
        # блокирующий и панель зависает до первого нажатия.
        while stdscr.getch() != -1:
            pass
        stdscr.nodelay(False)
        stdscr.erase()


def draw_frame(stdscr, width, height):
    """Двойная рамка с заголовком."""
    a = curses.color_pair(AMBER) | curses.A_DIM
    addstr(stdscr, 0, 0, "╔" + "═" * (width - 2) + "╗", a)
    for y in range(1, height - 1):
        addstr(stdscr, y, 0, "║", a)
        addstr(stdscr, y, width - 1, "║", a)
    addstr(stdscr, height - 1, 0, "╚" + "═" * (width - 2), a)
    # В самую последнюю ячейку экрана addstr писать нельзя — только insstr.
    try:
        stdscr.insstr(height - 1, width - 1, "╝", a | base_attr())
    except curses.error:
        pass
    title = " ТЕРМИНАЛ ОБСЛУЖИВАНИЯ FIREFLY "
    if width > len(title) + 6:
        addstr(stdscr, 0, (width - len(title)) // 2, title,
               curses.color_pair(AMBER) | curses.A_BOLD)


DOC_ROW = Check("operations.md", OK, "разделы и памятки — Enter", "docindex")


def flatten(sections):
    """[(вид, данные)] — для отрисовки; отдельно список выбираемых индексов.

    Системные строки в норме в список не попадают: они уже видны в сводке
    наверху. При ухудшении строка появляется здесь — со статусом и цветом.
    """
    rows, selectable = [], []
    for title, checks in sections:
        visible = [c for c in checks
                   if not (c.key in SYSTEM_KEYS and c.status == OK)]
        if not visible:
            continue
        rows.append(("head", title))
        for c in visible:
            selectable.append(len(rows))
            rows.append(("check", c))
        rows.append(("gap", None))

    rows.append(("head", "ДОКУМЕНТАЦИЯ"))
    selectable.append(len(rows))
    rows.append(("check", DOC_ROW))
    return rows, selectable


def draw(stdscr, sections, updated_at, refreshing, sel_row):
    stdscr.erase()
    h, w = stdscr.getmaxyx()
    # Рамка съедает 4 колонки. На узком экране она важнее не выглядит, чем
    # текст проверок, поэтому ниже 52 колонок остаётся только янтарный цвет.
    pip = THEME["pipboy"] and w >= 52
    width = max(40, min(w, 88 if pip else 80))
    x0 = 2 if pip else 0        # отступ под рамку
    y0 = 1 if pip else 0

    if sections is None:
        addstr(stdscr, y0, x0 + 1, "Собираю данные…", curses.A_BOLD)
        stdscr.refresh()
        return

    if pip:
        draw_frame(stdscr, width, h)

    worst = worst_status(sections)
    if pip:
        head = {OK: "СИСТЕМА В НОРМЕ", WARN: "ТРЕБУЕТ ВНИМАНИЯ",
                FAIL: "ОБНАРУЖЕНА НЕИСПРАВНОСТЬ",
                UNKNOWN: "ДАННЫЕ НЕПОЛНЫ"}[worst]
        title = "СОСТОЯНИЕ УЗЛА FIREFLY"
    else:
        head = {OK: "всё в порядке", WARN: "есть замечания",
                FAIL: "ЕСТЬ ПРОБЛЕМЫ", UNKNOWN: "неполные данные"}[worst]
        title = "Firefly — состояние"

    stamp = time.strftime("%d.%m %H:%M:%S", time.localtime(updated_at))
    addstr(stdscr, y0, x0 + 1, title, curses.A_BOLD)
    addstr(stdscr, y0, width - len(stamp) - x0 - 1, stamp, curses.A_DIM)
    addstr(stdscr, y0 + 1, x0 + 1, head, status_attr(worst))

    inner_w = width - 2 * x0

    # Сводка системы — сверху справа, над линией. При норме без цвета и знаков.
    # Если рядом с заголовком не помещается (абсолютные величины длиннее
    # процентов) — занимает свою строку, а не исчезает.
    sep_y = y0 + 2
    strip = system_strip(sections)
    if strip:
        total = sum(len(t) for t, _ in strip) + 2 * (len(strip) - 1)
        sx = width - x0 - total - 1
        if sx > x0 + len(head) + 3:
            strip_y = y0 + 1
        else:
            strip_y = y0 + 2
            sep_y = y0 + 3
            sx = max(x0 + 1, sx)
        for text, st in strip:
            addstr(stdscr, strip_y, sx, text,
                   status_attr(st) if st != OK else 0)
            sx += len(text) + 2

    if refreshing:
        addstr(stdscr, y0, width - len(stamp) - x0 - 11, "обновляю",
               curses.A_DIM)
    addstr(stdscr, sep_y, x0 + 1, ("═" if pip else "─") * (inner_w - 2),
           curses.A_DIM)

    rows, _ = flatten(sections)
    wide = inner_w >= 46        # хватает места на колонку статуса справа
    st_right = width - x0 - 1   # правый край колонки СТАТУС
    st_col = st_right - 11      # её левая граница (для расчёта ширины текста)
    if wide:
        addstr(stdscr, sep_y + 1, st_right - 6, "СТАТУС", curses.A_DIM)
    y = sep_y + 2
    for i, (kind, data) in enumerate(rows):
        if y >= h - (2 if pip else 1) - 1:
            break
        if kind == "head":
            addstr(stdscr, y, x0 + 1, data,
                   curses.A_BOLD | (0 if pip else curses.A_UNDERLINE))
        elif kind == "check":
            c = data
            selected = (i == sel_row)
            sel_attr = curses.A_REVERSE if selected else 0
            if pip:
                addstr(stdscr, y, x0, ">" if selected else " ", curses.A_BOLD)
            else:
                addstr(stdscr, y, x0, ">" if selected else " ", sel_attr)
            stext = status_text(c)
            # Узкий экран: колонка СТАТУС не влезает — короткий маркер слева,
            # иначе строка вообще не сообщала бы о неисправности.
            if not wide:
                addstr(stdscr, y, x0 + 1, NARROW_MARK[c.status],
                       status_attr(c.status) | sel_attr)
            addstr(stdscr, y, x0 + (2 if wide else 4), c.name[:12], sel_attr)

            text_w = (st_col - x0 - 16) if wide else (inner_w - 19)
            body = c.text
            # полоса-индикатор вместо части текста, если есть чем заполнять
            if pip and c.pct is not None and text_w >= 24:
                body = bar(c.pct, 12) + " " + c.text
            addstr(stdscr, y, x0 + (15 if wide else 17),
                   body[: max(0, text_w)], sel_attr)
            if wide and stext:
                stext = stext[:11]
                addstr(stdscr, y, st_right - len(stext), stext,
                       status_attr(c.status) | sel_attr)
        y += 1

    # Нижние строки: действия выбранной строки (по цифрам, без Enter)
    # и короткий список клавиш.
    foot_y = h - (3 if pip else 2)
    sel_check = rows[sel_row][1] if sel_row is not None else None
    if sel_check is not None:
        acts = actions_for(sel_check)
        parts = []
        for n, a in enumerate(acts[:9], start=1):
            mark = "!" if a.kind in ("cmd", "dr") else ""
            parts.append("%d%s %s" % (n, mark, a.label))
        line = "  ".join(parts)
        if len(line) > inner_w - 2:                 # не влезло — только глаголы
            line = "  ".join("%d%s %s" % (n, "!" if a.kind in ("cmd", "dr")
                                          else "", a.label.split()[0])
                             for n, a in enumerate(acts[:9], start=1))
        addstr(stdscr, foot_y, x0 + 1, line[: inner_w - 2],
               curses.A_BOLD if not pip else curses.color_pair(AMBER))

    keys = ("j/k ↑↓  n проблема  u диск  d доки  v %s  r обнов  q выход"
            % ("%" if PREFS["absolute"] else "ГБ"))
    addstr(stdscr, foot_y + 1, x0 + 1, keys[: inner_w - 2], curses.A_DIM)
    stdscr.refresh()


# ── Главный цикл ───────────────────────────────────────────────────────────────

def main(stdscr):
    curses.curs_set(0)
    load_prefs()
    init_colors()
    if THEME["pipboy"]:
        boot_screen(stdscr)
    stdscr.timeout(200)

    state = {"sections": None, "at": time.time(), "busy": False}
    lock = threading.Lock()

    def refresh_async():
        with lock:
            if state["busy"]:
                return
            state["busy"] = True

        def work():
            try:
                sections = collect()
            except Exception:
                sections = [("ОШИБКА", [Check("панель", UNKNOWN,
                                              "сбор данных не удался", "none")])]
            with lock:
                state["sections"], state["at"], state["busy"] = \
                    sections, time.time(), False
        threading.Thread(target=work, daemon=True).start()

    refresh_async()
    last_auto = time.time()
    sel = None

    while True:
        with lock:
            sections, at, busy = state["sections"], state["at"], state["busy"]

        selectable = []
        if sections is not None:
            _, selectable = flatten(sections)
            if sel not in selectable:
                sel = selectable[0] if selectable else None

        draw(stdscr, sections, at, busy, sel)

        try:
            key = stdscr.getch()
        except KeyboardInterrupt:
            return
        if key in (ord("q"), ord("Q")):
            return
        if key in (ord("r"), ord("R")):
            refresh_async()
            last_auto = time.time()
        elif key in (ord("j"), curses.KEY_DOWN) and selectable:
            i = selectable.index(sel) if sel in selectable else -1
            sel = selectable[min(i + 1, len(selectable) - 1)]
        elif key in (ord("k"), curses.KEY_UP) and selectable:
            i = selectable.index(sel) if sel in selectable else 0
            sel = selectable[max(i - 1, 0)]
        elif key in (ord("n"), ord("N")) and sections is not None:
            rows, _ = flatten(sections)
            problems = [i for i in selectable
                        if rows[i][1].status in (WARN, FAIL, UNKNOWN)]
            if problems:
                after = [i for i in problems if sel is None or i > sel]
                sel = after[0] if after else problems[0]
        elif key in (ord("v"), ord("V")):
            PREFS["absolute"] = not PREFS["absolute"]
            save_prefs()
        elif key in (ord("d"), ord("D")):
            doc_index(stdscr)
        elif key in (ord("u"), ord("U")):
            disk_breakdown(stdscr)
        elif key in (curses.KEY_ENTER, 10, 13) and sel is not None:
            rows, _ = flatten(sections)
            check = rows[sel][1]
            acts = actions_for(check)
            # Прямой переход — только там, где экран строки ничего не добавил
            # бы к единственному действию (контейнеры Firefly). У сервисов
            # экран нужен всегда: там статус и свежие записи журнала.
            # У строк с автоматической рекомендацией — тем более.
            if (len(acts) == 1 and check.key != "docindex"
                    and check.key not in AUTO_NOTE
                    and not check.key.startswith("unit:")):
                changed = execute_action(stdscr, check, acts[0])
            else:
                changed = detail_view(stdscr, check)
            if changed:
                refresh_async()
            last_auto = time.time()
        elif ord("1") <= key <= ord("9") and sel is not None:
            # Цифра выполняет действие выбранной строки сразу, без Enter.
            rows, _ = flatten(sections)
            check = rows[sel][1]
            acts = actions_for(check)
            idx = key - ord("1")
            if idx < len(acts):
                if execute_action(stdscr, check, acts[idx]):
                    refresh_async()
                last_auto = time.time()

        if time.time() - last_auto >= REFRESH_SEC:
            refresh_async()
            last_auto = time.time()


# ── Текстовый режим ────────────────────────────────────────────────────────────

def print_once():
    sections = collect()
    print("Firefly — состояние   " + time.strftime("%d.%m.%Y %H:%M:%S"))
    strip = system_strip(sections)
    if strip:
        print("Система: " + "  ".join(t for t, _ in strip))
    for title, checks in sections:
        print("\n" + title)
        for c in checks:
            print("  %-13s %-32s %s" % (c.name, c.text, status_text(c)))
    worst = worst_status(sections)
    print("\nИтог: " + {OK: "всё в порядке", WARN: "есть замечания",
                        FAIL: "ЕСТЬ ПРОБЛЕМЫ",
                        UNKNOWN: "неполные данные"}[worst])
    return {OK: 0, UNKNOWN: 1, WARN: 1, FAIL: 2}[worst]


HELP = """ops.py — панель состояния и действий стека Firefly.

    ops              панель (j/k — выбрать строку, Enter — действия,
                     n — к следующей проблеме, r — обновить, q — выход)
    ops --pipboy     то же самое в ретро-оформлении:
                     янтарный монохром, рамка, шкалы, загрузочная
                     заставка (пропускается любой клавишей)
    ops --once       один снимок обычным текстом
    ops --help       эта справка

В меню строки действия помечены так:
      без пометки — только смотрит (логи, документация, рекомендация)
      !           — выполняет команду в системе, спросит подтверждение

Аварийные строки остаются красными и в pip-boy: если авария не видна
боковым зрением, панель перестаёт выполнять свою работу.
"""

if __name__ == "__main__":
    if "--help" in sys.argv or "-h" in sys.argv:
        print(HELP)
        sys.exit(0)
    if "--pipboy" in sys.argv:
        THEME["pipboy"] = True
    if "--once" in sys.argv or not sys.stdout.isatty():
        sys.exit(print_once())
    try:
        curses.wrapper(main)
    except KeyboardInterrupt:
        pass
