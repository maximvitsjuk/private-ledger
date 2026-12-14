#!/usr/bin/env python3
"""
Firefly III Balance Viewer
Работает на Pi, доступен только через Tailscale.
Токен Firefly остаётся на сервере — в браузер не уходит.

Защита:
  - вход по PIN (хэш PBKDF2, не плейнтекст; свой PIN на каждого пользователя,
    задаётся через `--set-pin --user <имя>`); личность = тем, чей PIN подошёл;
  - сессионная кука (HttpOnly, SameSite=Strict), истекает по таймауту;
  - ограничение на подбор PIN (rate-limit по IP, один на всех пользователей
    вместе — второй PIN не даёт вдвое больше попыток подбора);
  - суммы скрыты по умолчанию, показываются только при удержании пальца;
  - сервис слушает Tailscale-интерфейс, НЕ 0.0.0.0.

Установка PIN (на Pi, PIN вводится в терминале, не в чат):
    python3 balance_viewer.py --set-pin --user <имя>
Скрипт запишет хэш в ~/finance-bot/viewer-users.json (chmod 600, не в .env —
общий файл читает ещё и бот, и там же лежит FIREFLY_TOKEN).
"""

import base64
import csv
import datetime
import getpass
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import struct
import subprocess
import sys
import time
import zlib
from http import cookies as http_cookies
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

import requests as req_lib
from dotenv import load_dotenv

ENV_PATH = os.path.expanduser("~/finance-bot/.env")
load_dotenv(ENV_PATH)

FIREFLY_URL    = os.getenv("FIREFLY_URL", "http://localhost").rstrip("/")
FIREFLY_TOKEN  = os.getenv("FIREFLY_TOKEN", "")
PIN_HASH       = os.getenv("VIEWER_PIN_HASH", "")
PIN_SALT       = os.getenv("VIEWER_PIN_SALT", "")
PORT           = int(os.getenv("VIEWER_PORT", "8765"))
SESSION_TTL    = int(os.getenv("VIEWER_SESSION_TTL", "43200"))  # сек — серверный потолок сессии, 12 ч (решено 2026-08-18, см. viewer-decisions.md)
PBKDF2_ITERS   = 200_000

# ── Курс на ДЕНЬ операции (лента «Операции») ─────────────────────────────────
# ЗАМЕРЕНО 2026-08-18/21 (import_rates.py, currency-rates-plan.md):
# `pc_amount` в Firefly хранит курс на пару валют ОДИН, самый свежий из
# загруженных — не курс на дату конкретной транзакции. Для итогов «Баланса»
# это осознанно принято (агрегат за период, там точность на уровне «дня»
# не запрашивалась), но для ОТДЕЛЬНОЙ операции в ленте «Операции» Макс
# 2026-08-21 явно попросил именно курс на её собственный день — иначе
# сравнение "сколько это реально стоило в момент покупки" неверно. Поэтому
# здесь НЕ используем pc_amount вообще, а считаем сами по
# ~/finance-bot/rates.csv — тому же файлу, который `rates.py --push` кладёт
# на Pi с МАКА (полная накопленная история курсов ЕЦБ по дням, а не только
# последний). Область применения — ТОЛЬКО лента «Операции»
# (get_transactions_page); «Баланс»/категории/бюджеты/доходы остаются на
# pc_amount, как решено 2026-08-21 — увеличивать масштаб не просили.
RATES_CSV_PATH = os.path.expanduser("~/finance-bot/rates.csv")

_rates_cache: dict = {"mtime": None, "by_currency": {}}


def _load_rates_csv() -> dict[str, list[tuple[str, float]]]:
    """{валюта: [(date_str, rate), ...]} отсортировано по дате, из
    rates.csv (date,base,currency,rate — rate = единиц валюты за 1 EUR,
    формат зафиксирован в rates.py). Кэш по mtime файла — не читаем с диска
    на каждый запрос ленты, но подхватываем новый `--push` без перезапуска
    сервиса. Файла может не быть (курсы ещё ни разу не пушились на эту
    машину) — тогда пустой словарь, вызывающий код обязан считать это
    "курса нет", не падать."""
    try:
        mtime = os.path.getmtime(RATES_CSV_PATH)
    except OSError:
        return {}
    if _rates_cache["mtime"] == mtime:
        return _rates_cache["by_currency"]
    by_currency: dict[str, list[tuple[str, float]]] = {}
    try:
        with open(RATES_CSV_PATH, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                cur = row.get("currency")
                date_str = row.get("date")
                try:
                    rate = float(row.get("rate", ""))
                except (TypeError, ValueError):
                    continue
                if not cur or not date_str or rate <= 0:
                    continue
                by_currency.setdefault(cur, []).append((date_str, rate))
    except OSError:
        return {}
    for cur in by_currency:
        by_currency[cur].sort()
    _rates_cache["mtime"] = mtime
    _rates_cache["by_currency"] = by_currency
    return by_currency


def eur_amount_on_date(amount: float, currency_code: str, date_str: str) -> float | None:
    """Сумма `amount` (в `currency_code`) в EUR по курсу ЕЦБ на дату
    `date_str` (YYYY-MM-DD) — НЕ через pc_amount (см. пояснение выше блока).

    Если на саму дату курса нет (выходной/праздник — ЕЦБ не публикует по
    выходным) — берём ближайший ПРЕДЫДУЩИЙ день с курсом для этой валюты,
    обычная практика (курс последнего торгового дня). Если для валюты вообще
    нет ни одной даты не позже запрошенной (валюта появилась в rates.csv
    позже даты транзакции, либо файла на этой машине ещё нет) — None, а не
    подмена нулём или сегодняшним курсом."""
    if currency_code == "EUR":
        return amount
    entries = _load_rates_csv().get(currency_code)
    if not entries:
        return None
    rate = None
    for d, r in entries:  # отсортировано по дате по возрастанию
        if d > date_str:
            break
        rate = r
    if rate is None:
        return None
    return amount / rate

# ── Настройки: тема оформления ───────────────────────────────────────────────
# Отдельный файл, не .env — то же обоснование, что для viewer-users.json
# (см. viewer-decisions.md, «Идентификация пользователей» и «Локальное
# состояние вьюера и бэкапы»): состояние, восстановимое за минуты, не в
# бэкап, не рядом с FIREFLY_TOKEN. Личности пока нет (см. F) — файл общий
# на обоих пользователей, как и PIN сейчас.
PREFS_PATH = os.path.expanduser("~/finance-bot/viewer-prefs.json")
VALID_THEMES = {"rose", "gold", "sea", "forest", "mono"}
VALID_MODES = {"dark", "light"}
DEFAULT_PREFS = {"theme": "mono", "mode": "dark"}
# 2026-08-23, по прямой просьбе Макса (T-доп): у Ани дефолт СВОЙ — нежный
# розовый и светлый режим, а не общий mono/dark. Работает только пока у неё
# нет ни одной сохранённой записи (или конкретное поле в ней битое) — как
# только она сама выберет тему через /api/set-prefs, save_prefs пишет её
# выбор в user_prefs, и он полностью перекрывает этот дефолт обычным путём
# ниже, без особого случая для Ани на записи. Ключ — та же литеральная
# строка "Аня", что и в _migrate_legacy_pin (F) — она приходит из PIN-
# идентификации (viewer-users.json), не отсюда; для Макса (или любого
# третьего имени) особого дефолта нет — общий DEFAULT_PREFS, как и раньше.
# "Anya" — то же имя латиницей: пользователей переименовали под английский
# интерфейс (2026-12-14, --rename-user), персональный дефолт должен остаться.
DEFAULT_PREFS_BY_USER = {"Аня": {"theme": "rose", "mode": "light"},
                         "Anya": {"theme": "rose", "mode": "light"}}


def get_prefs(user: str | None = None):
    """2026-08-23, по прямой просьбе Макса: тема/режим были ОБЩИМИ на весь
    файл — Макс сменил тему себе, и она сменилась и у Ани тоже. Теперь тема
    хранится ПО ПОЛЬЗОВАТЕЛЮ (`user_prefs`, тот же принцип, что уже
    `hidden_accounts` — личность только персонализирует вид, не права
    доступа). user=None — до входа (страница логина) или личность ещё не
    известна: возвращает нейтральный общий дефолт (DEFAULT_PREFS), не
    чей-то конкретный выбор и не персональный дефолт Ани — иначе один из
    двоих увидел бы экран входа в теме другого, ещё не войдя.
    ИЗВЕСТНОЕ СЛЕДСТВИЕ МИГРАЦИИ: старые общие `theme`/`mode` верхнего уровня
    в уже существующем `viewer-prefs.json` теперь не читаются НИКЕМ — при
    первом заходе после этого деплоя оба пользователя увидят дефолт
    (у Ани — свой, у Макса — общий), а не последний общий выбор. Сознательно
    не переносится автоматически ни на одного из двоих — риск присвоить
    чужой выбор."""
    default = DEFAULT_PREFS_BY_USER.get(user, DEFAULT_PREFS) if user else DEFAULT_PREFS
    if not user:
        return dict(default)
    try:
        with open(PREFS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return dict(default)
    user_prefs = data.get("user_prefs", {})
    row = user_prefs.get(user, {}) if isinstance(user_prefs, dict) else {}
    theme = row.get("theme") if isinstance(row, dict) else None
    mode = row.get("mode") if isinstance(row, dict) else None
    if theme not in VALID_THEMES:
        theme = default["theme"]
    if mode not in VALID_MODES:
        mode = default["mode"]
    return {"theme": theme, "mode": mode}


def _read_prefs_raw() -> dict:
    """Общий файл читает и тема, и (с 2026-08-23) фильтр видимости счетов —
    читаем всё целиком и пишем всё целиком, не только свои ключи, иначе одна
    функция затирает то, что записала другая (см. save_prefs/
    set_hidden_accounts)."""
    try:
        with open(PREFS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def _write_prefs_raw(data: dict) -> None:
    tmp_path = PREFS_PATH + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.chmod(tmp_path, 0o600)
    os.replace(tmp_path, PREFS_PATH)


def save_prefs(user: str, theme, mode):
    if theme not in VALID_THEMES or mode not in VALID_MODES:
        raise ValueError("invalid theme/mode")
    # 2026-08-23: тема теперь по пользователю (см. get_prefs) — та же
    # read-merge-write структура, что уже была введена для hidden_accounts,
    # чтобы правка темы одним не задела фильтр счетов или тему другого.
    data = _read_prefs_raw()
    user_prefs = data.get("user_prefs")
    if not isinstance(user_prefs, dict):
        user_prefs = {}
    user_prefs[user] = {"theme": theme, "mode": mode}
    data["user_prefs"] = user_prefs
    _write_prefs_raw(data)
    return {"theme": theme, "mode": mode}


# ── Настройки: какие счета показывать (пункт "Счета": фильтр видимости",
# 2026-08-23) ─────────────────────────────────────────────────────────────
# Свой набор скрытых счетов у каждого — Макс явно выбрал этот вариант вместо
# общего на обоих (см. viewer-decisions.md). Личность уже умеет различать F
# (кто ввёл PIN), это чистая персонализация вида, не разграничение доступа
# — /api/accounts как отдавал, так и отдаёт ВСЕ счета всем, фильтр только
# в рендере вкладки «Счета» на клиенте того, кто его настроил (тот же
# принцип, что и группировка M — см. «Что НЕ трогаем» там же).
def get_hidden_accounts(user: str) -> list[str]:
    hidden = _read_prefs_raw().get("hidden_accounts", {})
    if not isinstance(hidden, dict):
        return []
    names = hidden.get(user, [])
    return [n for n in names if isinstance(n, str)] if isinstance(names, list) else []


def set_hidden_accounts(user: str, names: list) -> list[str]:
    clean = sorted({str(n) for n in names if isinstance(n, str) and n})
    data = _read_prefs_raw()
    hidden = data.get("hidden_accounts")
    if not isinstance(hidden, dict):
        hidden = {}
    hidden[user] = clean
    data["hidden_accounts"] = hidden
    _write_prefs_raw(data)
    return clean


def theme_attrs_html(user: str | None = None):
    p = get_prefs(user)
    return 'data-theme="%s" data-mode="%s"' % (p["theme"], p["mode"])


# Пункт H3 (READINESS.md) — theme_color в PWA-манифесте/meta-теге раньше был
# литералом `#0f1117`, унаследованным от темы ДО того, как появились пять
# палитр (H1) — рассинхронизирован с интерфейсом с самого H1, а не только
# сейчас. Значения — те же `--bg` каждой темы×режима, что уже посчитаны и
# проверены на контраст в CSS (viewer-themes-plan.md), продублированы здесь
# руками (нет способа прочитать CSS-переменную из Python) — mono/dark
# совпадает с дефолтом `:root` в CSS.
THEME_COLORS = {
    ("mono",   "dark"):  "#111111",
    ("mono",   "light"): "#f7f7f7",
    ("rose",   "dark"):  "#180d12",
    ("rose",   "light"): "#fbf5f7",
    ("gold",   "dark"):  "#151108",
    ("gold",   "light"): "#f9f6f2",
    ("sea",    "dark"):  "#061318",
    ("sea",    "light"): "#f2f8fb",
    ("forest", "dark"):  "#0b140c",
    ("forest", "light"): "#f4f8f4",
}


def theme_color_hex(user: str | None = None) -> str:
    p = get_prefs(user)
    return THEME_COLORS.get((p["theme"], p["mode"]), "#111111")


def _html_attr_escape(s: str) -> str:
    return (s.replace("&", "&amp;").replace('"', "&quot;")
             .replace("<", "&lt;").replace(">", "&gt;"))


# ── Пользователи и PIN (F, экран выбора — U) ─────────────────────────────────
# Решение — viewer-decisions.md, «Идентификация пользователей». До 2026-08-23
# личность определялась тем, чей PIN подошёл (identify_pin, перебор всех
# пользователей) — отдельного экрана «кто ты» не было. По прямой просьбе
# Макса (U) экран входа теперь СНАЧАЛА спрашивает, кто входит, а PIN
# проверяется СТРОГО против выбранного имени (verify_user_pin) — см.
# _handle_login. identify_pin и verify_pin (перебор всех PIN без привязки к
# имени) с этого момента нигде не вызываются и удалены — их единственным
# смыслом была защита от тайминг-утечки «чей это формат PIN» при слепом
# переборе, а раз личность теперь называется вслух ДО ввода PIN (это не
# секрет — обе кнопки видны на экране входа), перебирать больше нечего.
# Свой файл, не .env — тот же радиус поражения, что у viewer-prefs.json (см.
# выше): кривая запись из вьюера не должна задеть бота и FIREFLY_TOKEN.
# Права 600, в бэкап не входит.
USERS_PATH = os.path.expanduser("~/finance-bot/viewer-users.json")


def _load_users() -> list:
    try:
        with open(USERS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        users = data.get("users", [])
        return users if isinstance(users, list) else []
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return []


def _save_users(users: list) -> None:
    tmp_path = USERS_PATH + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump({"users": users}, f)
    os.chmod(tmp_path, 0o600)
    os.replace(tmp_path, USERS_PATH)


def _migrate_legacy_pin() -> None:
    """Один раз при первом запуске после появления двух PIN: если
    viewer-users.json ещё нет, а в .env остались старые VIEWER_PIN_HASH/
    VIEWER_PIN_SALT — перенести их как пользователя «Аня» (жена оставляет
    нынешний PIN, решено 2026-08-18). Старые ключи в .env не трогаем —
    запасной путь на один релиз, план прямо это допускает."""
    if _load_users():
        return
    if PIN_HASH and PIN_SALT:
        _save_users([{"name": "Аня", "pin_hash": PIN_HASH, "pin_salt": PIN_SALT}])


_migrate_legacy_pin()


def rename_user(old: str, new: str) -> None:
    """Переименовать пользователя вьюера, сохранив PIN, тему и скрытые счета.

    2026-12-14: имена на кнопках входа — данные (viewer-users.json), не
    перевод; под английский интерфейс их переименовывают этой командой.
    PIN от имени не зависит (PBKDF2 от PIN и соли), поэтому переносится как
    есть. Персональные настройки в viewer-prefs.json лежат под ключом-именем —
    их переносим тем же заходом, иначе тема молча сбросилась бы на дефолт.
    Открытые сессии помнят старое имя — после рестарта службы все входят заново."""
    old, new = old.strip(), new.strip()
    if not old or not new:
        raise ValueError("имя не может быть пустым")
    users = _load_users()
    names = [u.get("name") for u in users]
    if old not in names:
        raise ValueError(f"нет пользователя «{old}»")
    if new in names:
        raise ValueError(f"пользователь «{new}» уже есть")
    data = _read_prefs_raw()
    for key in ("user_prefs", "hidden_accounts"):
        section = data.get(key)
        if isinstance(section, dict) and old in section:
            section[new] = section.pop(old)
    if data:
        _write_prefs_raw(data)
    for u in users:
        if u.get("name") == old:
            u["name"] = new
    _save_users(users)


def known_user_names() -> list[str]:
    """Имена для кнопок выбора на экране входа (U) — порядок из файла как
    есть, без сортировки: он же порядок добавления (Аня — при миграции,
    Макс — первым --set-pin следом), менять местами кнопки незачем."""
    return [u.get("name") for u in _load_users() if u.get("name")]


def verify_user_pin(name: str, pin: str) -> bool:
    """PIN подходит именно этому пользователю — для смены своего PIN."""
    for user in _load_users():
        if user.get("name") != name:
            continue
        try:
            salt = bytes.fromhex(user.get("pin_salt", ""))
        except ValueError:
            return False
        candidate = _hash_pin(pin, salt)
        return hmac.compare_digest(candidate, user.get("pin_hash", ""))
    return False


def set_user_pin(name: str, new_pin: str) -> None:
    """Меняет PIN пользователя name, создаёт запись, если такого имени
    ещё не было (первый вход Макса после миграции)."""
    users = _load_users()
    salt = secrets.token_bytes(16)
    h = _hash_pin(new_pin, salt)
    for u in users:
        if u.get("name") == name:
            u["pin_hash"] = h
            u["pin_salt"] = salt.hex()
            break
    else:
        users.append({"name": name, "pin_hash": h, "pin_salt": salt.hex()})
    _save_users(users)


# Категории, скрытые от формы быстрого расхода — были синхронизированы с
# telegram-bot/bot.py: EXCLUDED_EXPENSE_CATEGORIES (Зарплата/Аренда — это не
# расход). «Возврат» добавлена 2026-08-20 по прямой находке Макса (видел её
# в списке категорий формы добавления расхода — тоже не расход, деньги
# приходят, а не уходят). В bot.py на момент находки этого исключения ещё
# нет — та же дыра, но чинить bot.py не в рамках этого проекта, Макс решит
# сам, надо ли туда переносить. «Корректировка» добавлена 2026-08-23, тоже
# прямая просьба Макса: не категория траты/дохода/перевода вообще, ставится
# только самим механизмом сверки (см. balance-correction-plan.md) — в
# списке для записи ЛЮБОЙ обычной транзакции ей не место.
# Оба языка: категории в Firefly могут быть переименованы на английский
# (2026-12-13, английский интерфейс) — фильтр не должен молча перестать работать.
EXCLUDED_EXPENSE_CATEGORIES = {"Зарплата", "Аренда", "Возврат", "Корректировка",
                               "Salary", "Rent", "Refund", "Adjustment"}

# Счета, скрытые ИЗ СПИСКА для быстрой записи расхода без входа (пункт X) —
# прямая просьба Макса, 2026-08-23, отдельным сообщением: «убрать n26 и
# swedbank из списка счетов для быстрой записи». Касается ТОЛЬКО
# get_quick_add_accounts() / /api/preauth-expense-accounts — обычная форма
# расхода внутри приложения (loadAddAccounts) эти счета по-прежнему
# показывает, тут сужен именно короткий список для экрана входа, не общий
# список счетов.
QUICK_ADD_EXCLUDED_ACCOUNTS = {"N26 Max EUR", "Swedbank SEK"}

_HEADERS = {
    "Authorization": f"Bearer {FIREFLY_TOKEN}",
    "Accept": "application/json",
}

# ── PIN / сессии ───────────────────────────────────────────────────────────────
# _hash_pin определена здесь, но нужна выше (verify_user_pin/set_user_pin) —
# там она используется только ВНУТРИ тел функций, вызывается уже после того,
# как весь модуль загружен, так что порядок определения не важен, только
# порядок вызова.

def _hash_pin(pin: str, salt: bytes) -> str:
    return hashlib.pbkdf2_hmac("sha256", pin.encode(), salt, PBKDF2_ITERS).hex()

# token -> {"exp": timestamp, "user": имя, "fresh_ids": {id, ...},
# "pin_ok_until": timestamp}. Личность живёт в сессии — не отдельным полем в
# куке, а вместе с токеном на сервере (проще и безопаснее доверять серверной
# памяти, чем ещё одному значению в Cookie). "fresh_ids" — id транзакций,
# созданных В ЭТОЙ сессии (пункт G, решено 2026-08-18, viewer-decisions.md,
# «Модель доступа»): их можно ПРАВИТЬ без повторного PIN, пока сессия жива.
#
# "pin_ok_until" (2026-08-23, прямая просьба Макса: «если он вводился то на
# ближайший час его приложение больше не спрашивает при изменении; при
# удалении записей еще пусть спрашивает») — момент, до которого действует
# «льготное окно»: PIN был успешно введён где-то в этой сессии (вход, любое
# подтверждение правки, смена PIN) МЕНЕЕ PIN_GRACE_SECONDS назад. Читается
# только там, где confirm_pin можно пропустить (правка транзакции,
# переименование счёта) — ни один обработчик УДАЛЕНИЯ его не читает вообще,
# так что окно физически не может пропустить подтверждение удаления, каким
# бы недавним ни был последний ввод PIN.
#
# Рестарт сервиса стирает и fresh_ids, и pin_ok_until вместе с сессиями —
# это ожидаемо, дальше те же записи правятся с PIN как обычные старые.
PIN_GRACE_SECONDS = 3600
_sessions: dict[str, dict] = {}

def new_session(user: str) -> str:
    token = secrets.token_urlsafe(32)
    now = time.time()
    # Сам вход — это и есть успешный ввод PIN, поэтому льготное окно
    # начинается сразу, а не только после первого confirm_pin внутри сессии.
    _sessions[token] = {
        "exp": now + SESSION_TTL, "user": user, "fresh_ids": set(),
        "pin_ok_until": now + PIN_GRACE_SECONDS,
    }
    return token

def session_valid(token: str | None) -> bool:
    if not token:
        return False
    rec = _sessions.get(token)
    if rec is None:
        return False
    if time.time() > rec["exp"]:
        _sessions.pop(token, None)
        return False
    return True

def session_user(token: str | None) -> str | None:
    if not token:
        return None
    rec = _sessions.get(token)
    if rec is None or time.time() > rec["exp"]:
        return None
    return rec["user"]

def drop_session(token: str | None) -> None:
    if token:
        _sessions.pop(token, None)

def session_add_fresh_id(token: str | None, tx_id) -> None:
    """Отмечает id только что созданного расхода как «свой, свежий» в этой
    сессии — правка такой записи не потребует confirm_pin (пункт G). Только
    расход: у пополнений/переводов нет кнопок «Изменить»/«Удалить» в
    «Операциях» (то же ограничение, что у бота), отмечать их id незачем."""
    if not token:
        return
    rec = _sessions.get(token)
    if rec is not None:
        rec.setdefault("fresh_ids", set()).add(str(tx_id))

def session_has_fresh_id(token: str | None, tx_id) -> bool:
    if not token:
        return False
    rec = _sessions.get(token)
    if rec is None:
        return False
    return str(tx_id) in rec.get("fresh_ids", ())

def session_mark_pin_confirmed(token: str | None) -> None:
    """Отмечает успешный ввод PIN в этой сессии — сдвигает «льготное окно»
    на PIN_GRACE_SECONDS вперёд от текущего момента. Вызывается после КАЖДОЙ
    успешной проверки PIN, не только confirm_pin на правку: просьба Макса
    была «если он вводился», а не «только при входе» — смена PIN и даже
    подтверждение УДАЛЕНИЯ тоже продлевают окно для будущих правок, просто
    сами они это окно не читают (см. session_pin_grace_active)."""
    if not token:
        return
    rec = _sessions.get(token)
    if rec is not None:
        rec["pin_ok_until"] = time.time() + PIN_GRACE_SECONDS

def session_pin_grace_active(token: str | None) -> bool:
    """True, если PIN был успешно введён в этой сессии МЕНЕЕ часа назад.
    Читать эту функцию можно ТОЛЬКО там, где пропуск confirm_pin безопасен —
    правка транзакции, переименование счёта. Ни один обработчик удаления
    (транзакции, счёта, отката Revolut-батча) её не вызывает — прямая
    просьба Макса: «при удалении записей еще пусть спрашивает», без
    исключений по времени."""
    if not token:
        return False
    rec = _sessions.get(token)
    if rec is None:
        return False
    return time.time() < rec.get("pin_ok_until", 0)

# rate-limit подбора PIN: ip -> (кол-во неудач, время до которого блок)
_attempts: dict[str, list] = {}
MAX_FAILS   = 5
LOCK_SECS   = 60

def rate_blocked(ip: str) -> int:
    rec = _attempts.get(ip)
    if not rec:
        return 0
    fails, until = rec
    if fails >= MAX_FAILS and time.time() < until:
        return int(until - time.time())
    return 0

def note_fail(ip: str) -> None:
    fails, _ = _attempts.get(ip, [0, 0])
    fails += 1
    _attempts[ip] = [fails, time.time() + LOCK_SECS]

def note_success(ip: str) -> None:
    _attempts.pop(ip, None)

# ── PWA: иконка и манифест ───────────────────────────────────────────────────
# Иконка для «Добавить на экран Домой» рисуется вручную через zlib/struct —
# без Pillow, чтобы не тащить в проект новую зависимость ради одной картинки.

def _png_chunk(tag: bytes, data: bytes) -> bytes:
    return (struct.pack(">I", len(data)) + tag + data +
            struct.pack(">I", zlib.crc32(tag + data) & 0xffffffff))


def _make_icon_png(size: int) -> bytes:
    """Тёмный фон (цвет фона приложения) + зелёный круг (акцентный цвет) по
    центру — простая, но узнаваемая иконка, без внешних ассетов."""
    bg = (0x0f, 0x11, 0x17)
    fg = (0x4e, 0xcc, 0xa3)
    radius = size * 0.32
    center = size / 2
    rows = []
    for y in range(size):
        row = bytearray([0])  # тип фильтра строки — 0 (без фильтра)
        for x in range(size):
            dx, dy = x - center + 0.5, y - center + 0.5
            row.extend(fg if (dx * dx + dy * dy) <= radius * radius else bg)
        rows.append(bytes(row))
    ihdr = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)  # 8 бит, RGB
    idat = zlib.compress(b"".join(rows), 9)
    return (b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) +
            _png_chunk(b"IDAT", idat) + _png_chunk(b"IEND", b""))


ICON_192 = _make_icon_png(192)
ICON_512 = _make_icon_png(512)

def get_manifest_json(lang: str = "ru") -> bytes:
    """Строится на каждый запрос (дёшево — маленький словарь), не один раз при
    старте: раньше был литералом `#0f1117`, теперь берёт цвет активной темы
    (пункт H3). Манифест отдаётся БЕЗ авторизации (см. do_GET) — личность
    ещё не известна на этом запросе, поэтому цвет всегда нейтральный дефолт,
    не персональная тема кого-то из двоих (с 2026-08-23 тема — per-user, см.
    get_prefs); это только цвет иконки при «Добавить на экран Домой», не
    вид самого приложения."""
    color = theme_color_hex()
    return json.dumps({
        "name": tr("Баланс — счета Firefly", lang),
        "short_name": tr("Баланс", lang),
        "start_url": "/",
        "display": "standalone",
        "background_color": color,
        "theme_color": color,
        "icons": [
            {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png"},
            {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png"},
        ],
    }, ensure_ascii=False).encode("utf-8")


PWA_HEAD_TAGS = """<link rel="manifest" href="/manifest.json">
<meta name="theme-color" content="__THEME_COLOR__">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="Баланс">
<link rel="apple-touch-icon" href="/icon-192.png">
<link rel="icon" href="/icon-192.png">"""

# Ничего не кешируем: страница бесполезна без живой связи с Firefly на Pi,
# офлайн-режим тут не нужен. Пустой fetch-хендлер существует только затем,
# чтобы Chrome на Android засчитал сайт installable — без зарегистрированного
# SW адресная строка не скрывается, даже если manifest валиден. Работает
# только по HTTPS: на HTTP navigator.serviceWorker вообще недоступен браузеру,
# регистрация в PWA_BODY_SCRIPT ниже это учитывает.
SW_JS = b"""self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', (e) => e.waitUntil(self.clients.claim()));
self.addEventListener('fetch', () => {});
"""

PWA_BODY_SCRIPT = """<script>
if ('serviceWorker' in navigator && location.protocol === 'https:') {
  navigator.serviceWorker.register('/sw.js').catch(() => {});
}
</script>"""


# ── HTML ──────────────────────────────────────────────────────────────────────

# ── Разметка: static/ рядом с этим файлом ───────────────────────────────────-
# 2026-08-24. Раньше APP_HTML и LOGIN_HTML были строковыми литералами прямо
# здесь: 5 163 и 280 строк, из них ~3 700 строк JavaScript и ~800 строк CSS
# внутри Python-строки. Никакой инструмент их не видел — ни подсветки, ни
# линтера, ни проверки синтаксиса; ошибка в JS обнаруживалась только глазами
# на телефоне после деплоя. Стиль "один файл, только стандартная библиотека"
# сохранён: фреймворков не добавилось, зависимостей тоже, разметка просто
# лежит в файлах рядом.
#
# Собирается по-прежнему в ОДИН HTTP-ответ (css и js вшиваются в страницу
# на месте маркеров __STYLE__/__SCRIPT__), а не отдаётся отдельными
# запросами. Сознательно: отдельные /static/app.js завели бы новые
# эндпоинты, для каждого пришлось бы отдельно решать вопрос авторизации,
# и на Pi это лишние round-trip'ы. HTTP-поверхность не изменилась ни на один
# путь — значит и проверка "без PIN страница недоступна" остаётся той же.
#
# Кэш по mtime+size, как в _load_rates_csv: правка css на Pi видна без
# рестарта службы, но с диска на каждый запрос не читаем.

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
REQUIRED_STATIC = ("app.html", "app.css", "app.js",
                   "login.html", "login.css", "login.js",
                   "i18n_en.json")

_static_cache: dict[str, tuple] = {}


def _static(name: str) -> str:
    path = os.path.join(STATIC_DIR, name)
    st = os.stat(path)
    stamp = (st.st_mtime_ns, st.st_size)
    hit = _static_cache.get(name)
    if hit is not None and hit[0] == stamp:
        return hit[1]
    with open(path, encoding="utf-8") as f:
        text = f.read()
    _static_cache[name] = (stamp, text)
    return text


def app_html() -> str:
    return (_static("app.html").replace("__STYLE__", _static("app.css"))
                               .replace("__SCRIPT__", _static("app.js")))


def login_html() -> str:
    return (_static("login.html").replace("__STYLE__", _static("login.css"))
                                 .replace("__SCRIPT__", _static("login.js")))


def verify_static() -> list[str]:
    """Проверка при старте, а не при первом заходе в браузер.

    Деплой перестал быть однофайловым (`scp balance_viewer.py`), значит
    появилось состояние, которого раньше быть не могло: часть файлов
    доехала, часть нет. Молча это выглядело бы как страница без стилей
    или без единого работающего действия — то есть как баг в коде, и
    искать его пошли бы не там. Поэтому служба ОТКАЗЫВАЕТСЯ стартовать,
    ровно как при VIEWER_BIND=0.0.0.0 и при пустом viewer-users.json.

    Не верим самому факту наличия файлов — собираем обе страницы целиком и
    смотрим, что маркеры действительно подставились: обрезанный при
    копировании app.html потерял бы __SCRIPT__ и отдал бы страницу вообще
    без логики, пройдя проверку "файл на месте"."""
    problems = []
    for name in REQUIRED_STATIC:
        if not os.path.isfile(os.path.join(STATIC_DIR, name)):
            problems.append(f"нет файла static/{name}")
    if problems:
        return problems
    for label, build in (("app", app_html), ("login", login_html)):
        try:
            page = build()
        except OSError as e:
            problems.append(f"{label}: не читается ({e})")
            continue
        for marker in ("__STYLE__", "__SCRIPT__"):
            if marker in page:
                problems.append(f"{label}: маркер {marker} не подставился")
        if "</html>" not in page:
            problems.append(f"{label}: страница собралась без </html> — файл обрезан?")
    return problems


# ── Язык интерфейса ─────────────────────────────────────────────────────────
# 2026-12-13. Интерфейс по умолчанию английский, переключатель на русский.
# Исходники разметки остаются русскими: русский — язык-источник, английский —
# перевод из static/i18n_en.json (ключ — русский фрагмент как он написан в
# исходнике, значение — английский). Перевод применяется при СБОРКЕ страницы,
# поверх уже вшитых css/js: заменяются только целые строковые литералы JS и
# целые текстовые фрагменты разметки, комментарии не трогаются. Поэтому:
#   * русский режим отдаёт страницу байт-в-байт такой же, как раньше;
#   * в JS-логике переводить нечего — она не знает, на каком она языке,
#     кроме двух мест, где это важно (plural() и локаль дат, см. LANG в app.js);
#   * новых путей нет: язык — это cookie `lang`, её ставит сам JS.
# Пропущенная строка видна тестом: в английской странице вне комментариев
# не должно остаться ни одной кириллической буквы (test_i18n.py).
#
# Данные Firefly (названия категорий, счетов, бюджетов) этим НЕ переводятся
# и переводиться не должны: фронт пишет категорию по имени, перевод на лету
# создал бы в Firefly дубли. Их переименовывают в самом Firefly.

LANGS = ("en", "ru")
DEFAULT_LANG = "en"

_CYR_RE = re.compile(r"[А-Яа-яЁё]")
_i18n_cache: dict = {}


def i18n_en() -> dict:
    """Словарь RU→EN. Кэш по содержимому файла (сам файл кэширует _static)."""
    text = _static("i18n_en.json")
    hit = _i18n_cache.get("en")
    if hit is not None and hit[0] is text:
        return hit[1]
    data = json.loads(text)
    data.pop("_comment", None)
    _i18n_cache["en"] = (text, data)
    return data


def tr(s: str, lang: str) -> str:
    """Перевод фиксированной строки сервера (заголовки «Внимания», ошибки входа)."""
    if lang != "en" or not s:
        return s
    return i18n_en().get(s, s)


def _tr_fragment(s: str, d: dict) -> str:
    """Перевести фрагмент, сохранив окружающие пробелы. Нет в словаре — как есть."""
    core = s.strip()
    if not core or not _CYR_RE.search(core):
        return s
    if core not in d:
        return s
    lead = s[: len(s) - len(s.lstrip())]
    trail = s[len(s.rstrip()):]
    return lead + d[core] + trail


_TAG_SPLIT_RE = re.compile(r"(<[^<>]*>)")
_ATTR_RE = re.compile(r'(\b(?:title|aria-label|placeholder|alt|content|label)=)(\\?["\'])(.*?)(\2)')


def _tr_markup(s: str, d: dict) -> str:
    """Текст с разметкой: переводим куски между тегами и значения атрибутов."""
    if s.strip() in d:
        return _tr_fragment(s, d)
    out = []
    for part in _TAG_SPLIT_RE.split(s):
        if part.startswith("<") and part.endswith(">"):
            out.append(_ATTR_RE.sub(lambda m: m.group(1) + m.group(2) + _tr_fragment(m.group(3), d) + m.group(4), part))
        else:
            out.append(_tr_fragment(part, d))
    return "".join(out)


_REGEX_PREV = set("(,=:[!&|?{};+-*%<>~^") | {""}


def _js_tokens(src: str):
    """Разбить JS на (вид, текст): code | comment | str | regex.

    Склейка всех текстов даёт исходник байт-в-байт — на этом держится
    «русский режим не изменился». Регулярные выражения отличаем от деления
    по предыдущему значимому символу — эвристика, но ошибка в ней видна:
    английская страница не пройдёт `node --check` в тестах."""
    i, n = 0, len(src)
    buf_start = 0
    prev = ""
    while i < n:
        c = src[i]
        two = src[i:i + 2]
        if two == "//" or two == "/*":
            if buf_start < i:
                yield ("code", src[buf_start:i])
            end = src.find("\n", i) if two == "//" else src.find("*/", i + 2)
            end = n if end < 0 else (end if two == "//" else end + 2)
            yield ("comment", src[i:end])
            i = buf_start = end
            continue
        if c in "'\"`":
            if buf_start < i:
                yield ("code", src[buf_start:i])
            j = i + 1
            while j < n and src[j] != c:
                if src[j] == "\\":
                    j += 1
                elif c != "`" and src[j] == "\n":
                    break
                j += 1
            yield ("str", src[i:j + 1])
            i = buf_start = j + 1
            prev = "a"
            continue
        if c == "/" and prev in _REGEX_PREV:
            if buf_start < i:
                yield ("code", src[buf_start:i])
            j, in_class = i + 1, False
            while j < n and src[j] != "\n":
                if src[j] == "\\":
                    j += 2
                    continue
                if src[j] == "[":
                    in_class = True
                elif src[j] == "]":
                    in_class = False
                elif src[j] == "/" and not in_class:
                    break
                j += 1
            j += 1
            while j < n and src[j].isalpha():
                j += 1
            yield ("regex", src[i:j])
            i = buf_start = j
            prev = "a"
            continue
        if not c.isspace():
            if c.isalnum() or c in "_$)]}.":
                if c.isalpha():
                    m = re.match(r"[A-Za-z_$][\w$]*", src[i:])
                    word = m.group(0) if m else c
                    prev = "(" if word in ("return", "typeof", "case", "in", "of", "else", "void", "delete") else "a"
                    i += len(word)
                    continue
                prev = "a"
            else:
                prev = c
        i += 1
    if buf_start < n:
        yield ("code", src[buf_start:])


def _tr_js(src: str, d: dict) -> str:
    out = []
    for kind, text in _js_tokens(src):
        if kind == "str" and _CYR_RE.search(text):
            q, body = text[0], text[1:-1]
            new = _tr_markup(body, d) if "<" in body else _tr_fragment(body, d)
            if new != body and q != "`":
                new = new.replace("\\" + q, q).replace(q, "\\" + q)
            out.append(q + new + q)
        else:
            out.append(text)
    return "".join(out)


_BLOCK_RE = re.compile(r"(<script\b[^>]*>.*?</script>|<style\b[^>]*>.*?</style>|<!--.*?-->)", re.S)
_TEXT_RE = re.compile(r">([^<]+)<")
_HTML_ATTR_RE = re.compile(r'(\b(?:title|aria-label|placeholder|alt|label|content)=")([^"]*)(")')


def _tr_html(src: str, d: dict) -> str:
    src = _TEXT_RE.sub(lambda m: ">" + _tr_fragment(m.group(1), d) + "<", src)
    return _HTML_ATTR_RE.sub(lambda m: m.group(1) + _tr_fragment(m.group(2), d) + m.group(3), src)


def localize_page(page: str, lang: str) -> str:
    """Собранная страница → страница на нужном языке. ru — без изменений."""
    if lang != "en":
        return page
    d = i18n_en()
    out = []
    for part in _BLOCK_RE.split(page):
        if part.startswith("<script"):
            head_end = part.index(">") + 1
            tail = part.rindex("</script>")
            out.append(part[:head_end] + _tr_js(part[head_end:tail], d) + part[tail:])
        elif part.startswith("<style") or part.startswith("<!--"):
            out.append(part)
        else:
            out.append(_tr_html(part, d))
    page = "".join(out)
    return page.replace('<html lang="ru"', '<html lang="en"', 1)


def lang_from_cookie(raw: str | None) -> str:
    if raw:
        try:
            c = http_cookies.SimpleCookie(raw)
            if "lang" in c and c["lang"].value in LANGS:
                return c["lang"].value
        except http_cookies.CookieError:
            pass
    return DEFAULT_LANG


# ── API Firefly ─────────────────────────────────────────────────────────────--

def get_accounts() -> list[dict]:
    try:
        r = req_lib.get(
            f"{FIREFLY_URL}/api/v1/accounts?type=asset",
            headers=_HEADERS,
            timeout=5,
        )
        if r.ok:
            result = []
            for a in r.json().get("data", []):
                attr = a["attributes"]
                result.append({
                    "id":         a.get("id"),
                    "name":       attr.get("name", ""),
                    "balance":    attr.get("current_balance", "0"),
                    "currency":   attr.get("currency_symbol", "€"),
                    # "currency_code" (2026-08-24, фикс разновалютного
                    # перевода) — ДОБАВЛЕНО рядом с "currency" (символ), не
                    # вместо: символ уже используется для отображения сумм
                    # по всему фронтенду, а код нужен форме перевода — чтобы
                    # ТОЧНО решить, разные ли валюты у "Откуда"/"Куда"
                    # (сравнивать по символу нельзя, у SEK и DKK он одинаковый
                    # "kr" — тот же класс коллизии, что уже был у Revolut-
                    # счетов одной валюты, см. viewer-decisions.md, K-3).
                    "currency_code": attr.get("currency_code", "EUR"),
                    "role":       attr.get("account_role", ""),
                    # 2026-08-23, сортировка по сумме: pc_current_balance —
                    # тот же пересчёт в основную валюту, что pc_amount у
                    # транзакций (замерено 2026-08-18, currency-rates-plan.md)
                    # — нужен, чтобы сравнивать счета/группы в РАЗНЫХ валютах
                    # (иначе Revolut с EUR+USD+DKK внутри нечем сортировать
                    # относительно счёта в одной валюте). Отображаемый
                    # "balance" (родная валюта) не трогается.
                    "pc_balance": attr.get("pc_current_balance", attr.get("current_balance", "0")),
                })
            return result
    except Exception:
        pass
    return []


def get_quick_add_accounts() -> list[dict]:
    """Счета для быстрой записи расхода С ЭКРАНА ВХОДА, до входа (пункт X,
    2026-08-23) — по прямой просьбе Макса: «быстро добавить трату без того
    чтобы заходить куда-то». Этот список отдаётся БЕЗ авторизации (см. роут
    /api/preauth-expense-accounts), поэтому — в отличие от get_accounts() —
    здесь нарочно только id/name, без balance/currency/role/pc_balance: это
    уже финансовые данные, им не место до входа, а для формы «сумма +
    категория + счёт» они и не нужны. Сберегательные счета исключены тем же
    правилом, что уже применяется к обычной форме расхода внутри приложения
    (loadAddAccounts, JS, `role !== 'savingAsset'`) — расход с них не
    заводится нигде в этом вьюере. N26/Swedbank исключены отдельно, по имени
    (QUICK_ADD_EXCLUDED_ACCOUNTS) — прямая просьба Макса, только для ЭТОГО
    списка, обычная форма расхода их по-прежнему показывает. Отсортировано
    по имени (Y, 2026-08-23, прямая просьба Макса: «любые списки прежде
    всего сортируются по имени») — в отличие от get_accounts(), у этого
    списка нет отдельного тумблера порядка (обычный/имя/сумма, см. Q на
    «Счетах»), значит альтернативы алфавитному порядку тут просто нет и
    незачем городить выбор."""
    return sorted(
        (
            {"id": a["id"], "name": a["name"]}
            for a in get_accounts()
            if a.get("role") != "savingAsset"
            and a["name"] not in QUICK_ADD_EXCLUDED_ACCOUNTS
        ),
        key=lambda a: a["name"].casefold(),
    )


def get_currencies() -> list[str]:
    """Валюты, включённые в этом инстансе Firefly — /api/v1/currencies,
    только enabled=true. Нужен для выпадающего списка при создании счёта:
    2026-08-23, Макс попросил выбор из списка вместо ручного ввода кода —
    список берём из реального Firefly, а не угадываем набор валют."""
    try:
        r = req_lib.get(
            f"{FIREFLY_URL}/api/v1/currencies",
            headers=_HEADERS,
            timeout=5,
        )
        if r.ok:
            codes = []
            for c in r.json().get("data", []):
                attr = c["attributes"]
                if attr.get("enabled") and attr.get("code"):
                    codes.append(attr["code"])
            return sorted(set(codes))
    except Exception:
        pass
    return []


# "Другое" — категория-корзина для того, что никуда больше не подошло;
# 2026-08-23, прямая просьба Макса: «не должна находиться на втором месте,
# должна находиться в самом конце списка категорий» — то есть НЕ по
# алфавиту (по-русски «Д» — рано, отсюда и жалоба), а всегда последней,
# отдельным правилом поверх обычной сортировки по имени (Y).
CATEGORY_ALWAYS_LAST = ("Другое", "Other")  # оба языка, см. EXCLUDED_EXPENSE_CATEGORIES


def _sort_categories(names: list[str]) -> list[str]:
    """Общая сортировка категорий: по имени (Y), кроме CATEGORY_ALWAYS_LAST
    («Другое»), которая всегда идёт последней, если вообще есть в списке."""
    rest = sorted((n for n in names if n not in CATEGORY_ALWAYS_LAST), key=str.casefold)
    rest.extend(n for n in CATEGORY_ALWAYS_LAST if n in names)
    return rest


def get_categories(include_excluded: bool = False) -> list[str]:
    """Категории. По умолчанию — как для формы быстрого расхода (без
    EXCLUDED_EXPENSE_CATEGORIES, «Зарплата»/«Аренда»/«Возврат»/
    «Корректировка» — не расход, либо не категория обычной транзакции
    вообще). Для панели фильтров в «Операциях» (пункт N, 2026-08-20) нужен
    ПОЛНЫЙ список — иначе старые операции с категорией «Зарплата»
    невозможно найти фильтром, include_excluded=True снимает это
    ограничение (но «Другое» всё равно уедет в конец — см. _sort_categories).

    Отсортировано по имени (Y, 2026-08-23, прямая просьба Макса: «любые
    списки прежде всего сортируются по имени») — Firefly отдаёт категории
    в своём порядке (создания), не алфавитном; в отличие от счетов (Q), у
    категорий никогда не было отдельного тумблера порядка, значит и повода
    хранить недосортированную версию ради альтернативного режима нет.
    Единственное исключение из этой сортировки — «Другое», см.
    CATEGORY_ALWAYS_LAST."""
    try:
        r = req_lib.get(
            f"{FIREFLY_URL}/api/v1/categories",
            headers=_HEADERS,
            timeout=5,
        )
        if r.ok:
            names = [c["attributes"]["name"] for c in r.json().get("data", [])]
            if not include_excluded:
                names = [n for n in names if n not in EXCLUDED_EXPENSE_CATEGORIES]
            return _sort_categories(names)
    except Exception:
        pass
    return []


def post_expense(amount: float, category: str, account: str, description: str = "") -> tuple[bool, str | None]:
    """Создаёт withdrawal в Firefly — тот же формат payload, что и
    telegram-bot/bot.py:post_transaction(), чтобы транзакции из вьюера были
    неотличимы от созданных ботом."""
    now = datetime.datetime.now(datetime.timezone.utc).astimezone()
    payload = {
        "transactions": [{
            "type":             "withdrawal",
            "date":             now.isoformat(),
            "amount":           str(amount),
            "description":      description or category,
            "category_name":    category,
            "source_name":      account,
            "destination_name": category,
        }]
    }
    try:
        r = req_lib.post(f"{FIREFLY_URL}/api/v1/transactions", json=payload,
                          headers=_HEADERS, timeout=10)
        if r.ok:
            return True, r.json()["data"]["id"]
    except Exception:
        pass
    return False, None


def get_revenue_accounts() -> list[str]:
    """Источники доходов (Firefly revenue-счета) — тот же запрос, что
    fetch_revenue_accounts() в telegram-bot/bot.py. Список подсказок для
    поля "Источник" в форме дохода (пункт P, 2026-08-21); само поле —
    текст с datalist, а не закрытый select, потому что новый источник
    (первая зарплата с новой работы и т.п.) — обычное дело, и Firefly сам
    создаёт revenue-счёт под любое новое имя при первой транзакции.

    Отсортировано по имени (Y, 2026-08-23) — та же причина, что у
    get_categories(): без сортировки список идёт в порядке Firefly
    (создания), у него нет своего тумблера порядка, и не предвидится."""
    try:
        r = req_lib.get(
            f"{FIREFLY_URL}/api/v1/accounts?type=revenue",
            headers=_HEADERS,
            timeout=5,
        )
        if r.ok:
            names = [a["attributes"]["name"] for a in r.json().get("data", [])]
            return sorted(names, key=str.casefold)
    except Exception:
        pass
    return []


def post_income(amount: float, source: str, destination: str, description: str = "") -> tuple[bool, str | None]:
    """Создаёт deposit в Firefly — тот же формат payload, что post_income()
    в telegram-bot/bot.py (пункт P, 2026-08-21): source_name — источник
    (revenue-счёт, создаётся сам при новом имени), destination_name —
    свой asset-счёт, куда пришли деньги."""
    now = datetime.datetime.now(datetime.timezone.utc).astimezone()
    payload = {
        "transactions": [{
            "type":             "deposit",
            "date":             now.isoformat(),
            "amount":           str(amount),
            "description":      description or source,
            "source_name":      source,
            "destination_name": destination,
        }]
    }
    try:
        r = req_lib.post(f"{FIREFLY_URL}/api/v1/transactions", json=payload,
                          headers=_HEADERS, timeout=10)
        if r.ok:
            return True, r.json()["data"]["id"]
    except Exception:
        pass
    return False, None


def post_transfer(amount: float, from_account: str, to_account: str, description: str = "",
                   foreign_amount: float | None = None,
                   foreign_currency_code: str | None = None) -> tuple[bool, str | None]:
    """Создаёт transfer в Firefly — тот же формат payload, что
    post_transfer() в telegram-bot/bot.py (пункт P, 2026-08-21): оба конца —
    свои asset-счета (в отличие от расхода/дохода, где один конец внешний).

    `foreign_amount`/`foreign_currency_code` (2026-08-24, прямая жалоба
    Макса: "перевод с одного счета на другой в другую валюту не работает")
    — ЗАМЕРЕНО живым пробником (research/probe_transferfx.py) на реальном
    Firefly 2026-08-24, не угадано: без этих полей Firefly отвечает 422
    "transactions.0.foreign_amount: В этом поле должно быть число", когда
    счета РАЗНОЙ валюты — то есть разновалютный перевод не "работал неверно",
    а не создавался вообще. `amount` — сколько СПИСЫВАЕТСЯ со счёта
    ИСТОЧНИКА, в его валюте (как и раньше, для одновалютного перевода этого
    единственного поля по-прежнему достаточно). `foreign_amount` — сколько
    ЗАЧИСЛЯЕТСЯ на счёт НАЗНАЧЕНИЯ, в ЕГО валюте; `foreign_currency_code` —
    код этой валюты (проба показала, что `foreign_currency_id` требует
    числовой ID, а не код — Firefly сам резолвит его из `foreign_currency_
    code`, ID в ответе появляется, но передавать его самим не нужно и
    незачем). Оба параметра — только когда валюты счетов различаются
    (проверяется в _handle_add_transfer до вызова этой функции); при `None`
    в payload не попадают вовсе, чтобы не тревожить Firefly лишним полем
    там, где оно не нужно (одновалютный перевод)."""
    now = datetime.datetime.now(datetime.timezone.utc).astimezone()
    payload = {
        "transactions": [{
            "type":             "transfer",
            "date":             now.isoformat(),
            "amount":           str(amount),
            "description":      description or f"{from_account} → {to_account}",
            "source_name":      from_account,
            "destination_name": to_account,
        }]
    }
    if foreign_amount is not None and foreign_currency_code:
        payload["transactions"][0]["foreign_amount"] = str(foreign_amount)
        payload["transactions"][0]["foreign_currency_code"] = foreign_currency_code
    try:
        r = req_lib.post(f"{FIREFLY_URL}/api/v1/transactions", json=payload,
                          headers=_HEADERS, timeout=10)
        if r.ok:
            return True, r.json()["data"]["id"]
    except Exception:
        pass
    return False, None


# Поля, которые можно менять кнопкой «Изменить» — те же ключи и подписи,
# что EDIT_FIELDS в telegram-bot/bot.py (кроме чека — там это фото, здесь
# редактировать нечем), ПЛЮС "date" — добавлена 2026-08-23 по прямой просьбе
# Макса, в bot.py её нет (тот же класс намеренного расхождения с ботом, что
# уже есть у EXCLUDED_EXPENSE_CATEGORIES — чинить bot.py не в рамках этого
# проекта, Макс решит сам, надо ли туда переносить).
EDITABLE_FIELDS = {
    "date":        "Дата",
    "amount":      "Сумма",
    "category":    "Категория",
    "destination": "Место",
    "account":     "Счёт",
    "tags":        "Теги",
    "description": "Заметка",
}

# Поля для правки TRANSFER-транзакций (2026-08-24, прямая просьба Макса
# следом за фиксом разновалютных переводов: «в операциях я тоже должен
# иметь возможность поменять или удалить»). Своё множество, не то же самое,
# что EDITABLE_FIELDS — у перевода нет категории, а "account"/"destination"
# всегда СЧЕТ (выбор из списка), а не свободный текст места. Этого набора
# нет в telegram-bot/bot.py вовсе (там правки переводов не было и нет —
# тот же класс намеренного расхождения, что уже с EDITABLE_FIELDS).
TRANSFER_EDITABLE_FIELDS = {
    "date":        "Дата",
    "amount":      "Сумма",
    "account":     "Счёт списания",
    "destination": "Счёт зачисления",
    "tags":        "Теги",
    "description": "Заметка",
}


def fetch_transaction(tx_id: str) -> dict | None:
    """Текущие поля транзакции для формы редактирования — тот же формат,
    что fetch_transaction() в telegram-bot/bot.py, ПЛЮС currency_code/
    foreign_amount/foreign_currency_code (2026-08-24, нужны update_transfer()
    для сохранения разновалютности перевода при правке НЕ-суммовых полей —
    полный пересбор payload'а, как и раньше, должен переслать эти поля
    неизменными, а не потерять их)."""
    try:
        r = req_lib.get(f"{FIREFLY_URL}/api/v1/transactions/{tx_id}",
                         headers=_HEADERS, timeout=5)
        if r.ok:
            tx = r.json()["data"]["attributes"]["transactions"][0]
            tags = tx.get("tags") or []
            if not isinstance(tags, list):
                tags = []
            fa = tx.get("foreign_amount")
            return {
                "type":                  tx.get("type", "withdrawal"),
                "date":                  tx.get("date", ""),
                "amount":                tx.get("amount", "0"),
                "description":           tx.get("description", ""),
                "category":              tx.get("category_name") or "",
                "account":               tx.get("source_name", ""),
                "destination":           tx.get("destination_name", ""),
                "tags":                  tags,
                "currency_code":         tx.get("currency_code") or "EUR",
                "foreign_amount":        float(fa) if fa not in (None, "") else None,
                "foreign_currency_code": tx.get("foreign_currency_code"),
            }
    except Exception:
        pass
    return None


def update_expense(tx_id: str, field: str, value) -> tuple[bool, str]:
    """Меняет одно поле withdrawal-транзакции. Та же логика и тот же формат
    payload, что update_transaction() в telegram-bot/bot.py — правим не
    сумму/категорию напрямую, а перечитываем текущую запись и накладываем
    одно изменение поверх неё, остальное остаётся как было.

    Редактирование ограничено withdrawal (как и в боте) — deposit/transfer
    через эту кнопку не трогаем.
    """
    if field not in EDITABLE_FIELDS:
        return False, "bad_field"
    current = fetch_transaction(tx_id)
    if not current:
        return False, "not_found"
    if current["type"] != "withdrawal":
        return False, "not_withdrawal"

    fields = {field: value}
    # "date" — добавлено 2026-08-23: значение с фронтенда — просто "YYYY-MM-DD"
    # (input type=date), без времени суток. Firefly принимает голую дату как
    # значение поля transaction date (уже проверено на opening_balance_date
    # при создании счёта, R) — время суток при этом падает на полночь, но
    # приложение и так нигде не показывает время операции, только дату,
    # так что видимой потери нет. current["date"] (из fetch_transaction,
    # НЕ укороченная — полный таймстамп) используется как раньше, если дата
    # не редактировалась в этом вызове.
    payload = {
        "transactions": [{
            "type":             "withdrawal",
            "date":             fields.get("date", current["date"]) or
                                 datetime.datetime.now(datetime.timezone.utc).date().isoformat(),
            "amount":           str(fields.get("amount", current["amount"])),
            "description":      fields.get("description", current["description"]),
            "category_name":    fields.get("category", current["category"]),
            "source_name":      fields.get("account", current["account"]),
            "destination_name": fields.get("destination", current["destination"]),
            "tags":             fields.get("tags", current["tags"]),
        }]
    }
    try:
        r = req_lib.put(f"{FIREFLY_URL}/api/v1/transactions/{tx_id}", json=payload,
                         headers=_HEADERS, timeout=10)
        if r.ok:
            return True, ""
    except Exception:
        pass
    return False, "firefly_error"


def update_transfer(tx_id: str, field: str, value, foreign_amount: float | None = None) -> tuple[bool, str]:
    """Меняет одно поле transfer-транзакции — тот же принцип "перечитать
    целиком → наложить одно изменение → отправить payload целиком", что
    update_expense(), но с учётом разновалютности перевода (см.
    post_transfer() и addendum "Разновалютный перевод", viewer-decisions.md,
    2026-08-24). Добавлено 2026-08-24 по прямой просьбе Макса: «в операциях
    я тоже должен иметь возможность поменять или удалить» — про переводы.

    Смена СЧЕТА СПИСАНИЯ ("account") или ЗАЧИСЛЕНИЯ ("destination"),
    которая МЕНЯЕТ валютную пару перевода (сводит его к одной валюте,
    уводит от одной валюты, или просто меняет саму валюту зачисления),
    НАМЕРЕННО отклоняется отдельным кодом ошибки ("currency_change_
    unsupported"), а не угадывается: PUT-поведение Firefly для такого
    случая живым пробником не проверялось (в отличие от POST, см.
    probe_transferfx.py, 2026-08-24) — а деньги не то, на чём стоит
    гадать. В таком случае перевод проще удалить и создать заново."""
    if field not in TRANSFER_EDITABLE_FIELDS:
        return False, "bad_field"
    current = fetch_transaction(tx_id)
    if not current:
        return False, "not_found"
    if current["type"] != "transfer":
        return False, "unsupported_type"

    fields = {field: value}
    new_source = fields.get("account", current["account"])
    new_dest = fields.get("destination", current["destination"])

    accounts_by_name = {a["name"]: a for a in get_accounts()}
    src_acc = accounts_by_name.get(new_source)
    dst_acc = accounts_by_name.get(new_dest)
    if src_acc is None or dst_acc is None:
        return False, "unknown_account"

    was_cross = bool(current.get("foreign_currency_code"))
    is_cross = src_acc["currency_code"] != dst_acc["currency_code"]

    if field in ("account", "destination"):
        if is_cross != was_cross or (
                is_cross and dst_acc["currency_code"] != current.get("foreign_currency_code")):
            return False, "currency_change_unsupported"

    new_foreign_amount = current.get("foreign_amount")
    new_foreign_currency_code = current.get("foreign_currency_code")
    if field == "amount":
        if is_cross:
            if not foreign_amount or foreign_amount <= 0:
                return False, "missing_foreign_amount"
            new_foreign_amount = foreign_amount
            new_foreign_currency_code = dst_acc["currency_code"]
        else:
            new_foreign_amount = None
            new_foreign_currency_code = None

    payload = {
        "transactions": [{
            "type":             "transfer",
            "date":             fields.get("date", current["date"]) or
                                 datetime.datetime.now(datetime.timezone.utc).date().isoformat(),
            "amount":           str(fields.get("amount", current["amount"])),
            "description":      fields.get("description", current["description"]),
            "source_name":      new_source,
            "destination_name": new_dest,
            "tags":             fields.get("tags", current["tags"]),
        }]
    }
    if is_cross and new_foreign_amount:
        payload["transactions"][0]["foreign_amount"] = str(new_foreign_amount)
        payload["transactions"][0]["foreign_currency_code"] = new_foreign_currency_code

    try:
        r = req_lib.put(f"{FIREFLY_URL}/api/v1/transactions/{tx_id}", json=payload,
                         headers=_HEADERS, timeout=10)
        if r.ok:
            return True, ""
    except Exception:
        pass
    return False, "firefly_error"


def delete_transaction(tx_id: str) -> tuple[bool, str]:
    """Удаляет withdrawal- или transfer-транзакцию — тот же вызов, что
    delete_transaction() в telegram-bot/bot.py (DELETE .../transactions/{id},
    успех = код 204). Расширено на transfer 2026-08-24 по прямой просьбе
    Макса («в операциях я тоже должен иметь возможность поменять или
    удалить»), следом за фиксом разновалютных переводов — раньше было
    ограничено только withdrawal (решено с Максом 2026-08-20). deposit/доход
    через эту кнопку по-прежнему не трогаем — про них Макс не просил."""
    current = fetch_transaction(tx_id)
    if not current:
        return False, "not_found"
    if current["type"] not in ("withdrawal", "transfer"):
        return False, "unsupported_type"
    try:
        r = req_lib.delete(f"{FIREFLY_URL}/api/v1/transactions/{tx_id}",
                            headers=_HEADERS, timeout=10)
        if r.status_code == 204:
            return True, ""
    except Exception:
        pass
    return False, "firefly_error"


# ── Счета: добавление / переименование / удаление (2026-08-23) ──────────────
# Решено с Максом: добавление — простая форма, без PIN (счёт без истории
# ничем не рискует, тот же принцип, что создание расхода). Переименование —
# тот же PIN, что уже используется на правку/удаление операций. Удаление —
# PIN + двукратное подтверждение НА ФРОНТЕНДЕ, и вдобавок разрешено только
# для счетов, у которых ноль операций — вопрос "что Firefly реально делает
# со счётом, у которого есть история" сознательно не исследовался (слишком
# высокая цена ошибки на реальных деньгах), поэтому такие счета просто не
# пускаются в удаление вообще, а не проверяется предположение о поведении.
def account_transaction_count(account_id: str) -> int:
    """Сколько операций у счёта — единственный источник правды для
    delete_account(), СЧИТАЕТСЯ ЗАНОВО прямо в момент удаления, не берётся
    из того, что уже отрисовано на экране клиента (устаревший или неверный
    список на экране не должен позволить обойти проверку). Возвращает -1
    при любой ошибке чтения — это тоже трактуется как "не пустой", то есть
    безопасный отказ, не тихое разрешение удалить."""
    try:
        r = req_lib.get(
            f"{FIREFLY_URL}/api/v1/accounts/{account_id}/transactions",
            headers=_HEADERS,
            params={"limit": 1},
            timeout=8,
        )
        if not r.ok:
            return -1
        body = r.json()
        total = body.get("meta", {}).get("pagination", {}).get("total")
        if isinstance(total, int):
            return total
        return len(body.get("data", []))
    except Exception:
        return -1


def create_account(name: str, currency_code: str, opening_balance: str) -> tuple[bool, str]:
    """Новый asset-счёт, роль по умолчанию — обычный расходный
    (`defaultAsset`). Другие роли (сберегательный и т.п.) здесь не
    поддержаны — самый частый случай сначала, остальное можно завести в
    Firefly веб-морде или добавить сюда позже по просьбе."""
    name = name.strip()
    currency_code = currency_code.strip().upper()
    if not name:
        return False, "bad_name"
    if not currency_code:
        return False, "bad_currency"
    try:
        balance = str(float(str(opening_balance).replace(",", ".").strip() or "0"))
    except ValueError:
        return False, "bad_balance"
    payload = {
        "name": name,
        "type": "asset",
        "account_role": "defaultAsset",
        "currency_code": currency_code,
        "opening_balance": balance,
        "opening_balance_date": datetime.date.today().isoformat(),
    }
    try:
        r = req_lib.post(f"{FIREFLY_URL}/api/v1/accounts", headers=_HEADERS,
                          json=payload, timeout=10)
        if r.ok:
            return True, ""
    except Exception:
        pass
    return False, "firefly_error"


def rename_account(account_id: str, new_name: str) -> tuple[bool, str]:
    new_name = new_name.strip()
    if not new_name:
        return False, "bad_name"
    try:
        r = req_lib.put(f"{FIREFLY_URL}/api/v1/accounts/{account_id}",
                         headers=_HEADERS, json={"name": new_name}, timeout=10)
        if r.ok:
            return True, ""
    except Exception:
        pass
    return False, "firefly_error"


def delete_account(account_id: str) -> tuple[bool, str]:
    """Удаляет счёт — ТОЛЬКО если у него сейчас ноль операций (см. пояснение
    к разделу выше). Проверка — здесь, а не только в интерфейсе."""
    count = account_transaction_count(account_id)
    if count != 0:
        return False, "not_empty"
    try:
        r = req_lib.delete(f"{FIREFLY_URL}/api/v1/accounts/{account_id}",
                            headers=_HEADERS, timeout=10)
        if r.status_code in (200, 204):
            return True, ""
    except Exception:
        pass
    return False, "firefly_error"


def get_deletable_accounts() -> list[dict]:
    """2026-08-23, по прямой просьбе Макса: пикер «Удалить счёт» в настройках
    (S) не должен вообще ПОКАЗЫВАТЬ счета, которые всё равно нельзя удалить —
    только те, что реально созданы случайно (без баланса и без операций).
    Ноль операций у Firefly уже подразумевает и нулевой баланс — если бы был
    хоть один платёж (в том числе стартовый баланс, записанный как операция,
    см. проверку Макса при заведении S/R), счётчик был бы не нулевым — так
    что отдельная проверка current_balance не нужна, тот же account_transaction_
    count(), что и везде в этом файле, уже покрывает оба условия сразу.

    Список короткий (обычно единицы счетов) — по одному запросу на счёт к
    Firefly приемлемо, это не путь, который вызывается часто. Как и в
    delete_account(), count == -1 (сеть подвела, посчитать не удалось)
    трактуется как "не пуст" — счёт просто не попадёт в список, тот же
    безопасный отказ по умолчанию, не оптимистичное "наверное можно".

    Отсортировано по имени (Y, 2026-08-23) — как и у get_quick_add_accounts(),
    у этого списка нет своего тумблера порядка (в отличие от основного
    списка счетов на «Счетах», Q), значит алфавитный порядок — просто
    единственный разумный."""
    return sorted(
        (
            {"id": a["id"], "name": a["name"]}
            for a in get_accounts()
            if a.get("id") and account_transaction_count(a["id"]) == 0
        ),
        key=lambda a: a["name"].casefold(),
    )


# ── K: сверка с выпиской Revolut (начато 2026-08-23) ─────────────────────────
# Полный дизайн решён Максом 2026-08-18, см. revolut-checklist-plan.md —
# окно ±3 дня, три исхода на строку (учтена молча / недостаёт / неоднозначно),
# только Макс, только расходы (Card Payment, отрицательная сумма) в v1,
# доходы/переводы/обмен считаются и показываются как "пропущено", не
# обрабатываются. Реализация начата с самого безопасного куска: чистое
# сопоставление, БЕЗ HTTP-эндпоинта и без единой записи в Firefly (K-1) —
# сначала код должен пройти собственные тесты, потом обрастать вебом (K-2).
#
# 2026-08-23, ход обсуждения K (несколько уточнений уже ПОСЛЕ исходного
# плана, прямыми сообщениями Макса):
#
# 1. Выписка приходит ОДНИМ файлом сразу со всеми валютами вперемешку.
#    Список валют открытый ("если мы куда-то путешествуем, он должен
#    понимать, что это за валюта") — счета Revolut Макса ищутся ДИНАМИЧЕСКИ
#    по имени + currency_code с сервера, не хардкод-словарём: заведёт Макс
#    "Revolut — Макс — <новая валюта>" через уже готовую форму добавления
#    счёта (R) — сверка подхватит её сама, без правки кода.
#
# 2. Загрузка — со счёта, не автоматически по всем валютам сразу: "выбираю
#    счёт, по которому хочу сделать сверку, это задаёт валюту". Значит
#    analyze_revolut_statement() принимает ЯВНОЕ имя счёта (что выбрал
#    человек в форме), а не угадывает по каждой строке отдельно — строки
#    ДРУГИХ валют в том же файле не ошибка, они просто вне этого конкретного
#    прогона (см. "other_account" ниже). Если валюта такой строки вообще
#    нигде не заведена — вот тогда это "currency_mismatch", информация,
#    которая должна остаться во «Внимании» до решения человека (заводить
#    счёт или пока не вносить) — сама персистентность ещё не реализована,
#    это K-2, см. TODO там же.
#
# 3. Формат файла — "csv или excel", уточнение "или tsv": CSV/TSV — просто
#    разный разделитель одного и того же табличного формата, `csv.Sniffer`
#    определяет его по содержимому сам, отдельная ветка кода не нужна.
#    XLSX была реализована (свой парсер на openpyxl), но УБРАНА ОБРАТНО
#    2026-08-23, тем же днём, при попытке деплоя K-3: на Pi `pip` не нашёлся
#    (`bash: pip: command not found` — типичная история для минимального
#    Raspberry Pi OS, где есть `python3` без `pip` в PATH; чинится тривиально,
#    `python3 -m pip` или `apt install python3-pip`), и Макс явно решил не
#    разбираться с окружением ради формата, который не обязателен —
#    "csv и tsv достаточно". `_parse_revolut_xlsx_rows()` и зависимость от
#    openpyxl удалены целиком, не оставлены мёртвым куском на будущее —
#    если понадобится, проще написать заново, чем держать нерабочий код с
#    несуществующей уже зависимостью. `_parse_revolut_amount`/
#    `_parse_revolut_date` заодно упрощены обратно до чистых строк — приём
#    типизированных int/float/datetime существовал только ради openpyxl.
#
# 4. Первый деплой K-2+K-3 (2026-08-23, тем же днём) сразу вскрыл вторую
#    неверную догадку, помимо XLSX: приложение показало "Нет счетов
#    Revolut Max", хотя нужный счёт реально существует. Живой запрос к
#    Firefly (curl, руками Макса, `/api/v1/accounts?type=asset`) показал
#    настоящие имена — "Revolut — Макс — EUR" и т.п. (длинное тире,
#    кириллица), а не "Revolut Max EUR", на которое опирался весь код с
#    самого начала K. Заодно обнаружилось, что у Макса несколько счетов
#    ОДНОЙ валюты под разными задачами ("Revolut — Макс — USD" рядом с
#    "Revolut — Макс — сберегательный USD"; "Revolut — Макс — EUR" рядом с
#    "Revolut — Макс — Investing") — простой префикс потерял бы один счёт
#    из каждой пары молча, через перезапись ключа словаря по валюте.
#    REVOLUT_ACCOUNT_PREFIX заменён на REVOLUT_ACCOUNT_OWNER = "Макс" +
#    разбор имени на три части через " — ", с обязательным условием "третья
#    часть, без пробелов по краям, совпадает с currency_code" — это и
#    отсеивает сберегательный/инвестиционный подсчёт того же владельца и
#    той же валюты. Подробности и живой вывод curl — addendum в
#    viewer-decisions.md.
REVOLUT_MATCH_WINDOW_DAYS = 3
# Оба написания: счета переименованы в «Revolut — Max — EUR» под английский
# интерфейс (2026-12-14). С одним "Макс" сверка молча не находила ни одного
# счёта — ровно та ошибка, от которой предостерегает пункт 4 выше.
REVOLUT_ACCOUNT_OWNERS = ("Макс", "Max")
REVOLUT_EXPENSE_TYPE = "Card Payment"
REVOLUT_SKIP_TYPES = {"Exchange", "Transfer"}
REVOLUT_INCOME_TYPES = {"Interest", "Deposit"}
# Защитные потолки на загрузку файла (K-2, HTTP-эндпоинт) — не реальный
# лимит на сегодня (обычная выписка Revolut за месяц-два — десятки строк,
# сотни КБ), а страховка от случайно/специально огромного файла: явная
# ошибка вместо зависшего парсинга или распухшей памяти процесса. Оба числа
# заведомо с большим запасом сверху.
REVOLUT_MAX_UPLOAD_BYTES = 2 * 1024 * 1024  # 2 МБ уже разобранных (не base64) байт
REVOLUT_MAX_ROWS = 5000


def _revolut_accounts_by_currency() -> dict[str, str]:
    """{код валюты: имя счёта} — среди СВОИХ счетов Revolut Макса, которые
    реально предназначены для сверки выписки, а не любого счёта с этой
    валютой и не любого счёта, где встречается слово "Revolut". Реальное
    имя счёта — "Revolut — Макс — EUR" (длинное тире, кириллица), не
    "Revolut Max EUR" (см. пункт 4 в комментарии у REVOLUT_MATCH_WINDOW_DAYS
    — первая версия опиралась на непроверенное имя и молча не находила ни
    одного счёта). Счёт годится, только если ВСЕ три условия верны:
    - имя раскладывается РОВНО на три части через " — ": "Revolut" /
      владелец / метка;
    - владелец — один из REVOLUT_ACCOUNT_OWNERS ("Макс"/"Max") — счета Ани (например,
      "Revolut — Аня — EUR") сюда сознательно не попадают, какая бы у них
      ни была метка или валюта: v1 сверяет только выписку Макса, выписка
      жены — отдельная нерешённая задача (координация между людьми, см.
      план);
    - метка (без пробелов по краям) СОВПАДАЕТ с currency_code самого счёта,
      а не просто содержит код валюты — это отсеивает "Revolut — Макс —
      сберегательный USD"/"Revolut — Макс — Investing": они той же валюты,
      что и настоящий карточный счёт, но не тот счёт, куда падают траты по
      выписке. Без этого условия два счёта одной валюты столкнулись бы на
      одном ключе словаря, и один из них потерялся бы молча.

    currency_code берётся из самого Firefly-счёта, а не из currency_symbol,
    который отдаёт get_accounts() для отображения (€, а не EUR) — с кодами
    из CSV Revolut сравнивать можно только код."""
    result: dict[str, str] = {}
    try:
        r = req_lib.get(
            f"{FIREFLY_URL}/api/v1/accounts",
            headers=_HEADERS,
            params={"type": "asset", "limit": 100},
            timeout=8,
        )
        if r.ok:
            for a in r.json().get("data", []):
                attr = a.get("attributes", {})
                name = attr.get("name", "")
                code = attr.get("currency_code")
                if not code:
                    continue
                parts = name.split(" — ")
                if len(parts) != 3:
                    continue
                revolut_word, owner, label = parts
                if revolut_word != "Revolut" or owner not in REVOLUT_ACCOUNT_OWNERS:
                    continue
                if label.strip().upper() != code.upper():
                    continue
                result[code] = name
    except Exception:
        pass
    return result


def _parse_revolut_amount(raw) -> float | None:
    """Разбирает поле Amount из CSV/TSV-выписки (всегда строка — XLSX-приём
    типизированных значений убран 2026-08-23, см. комментарий выше про
    REVOLUT_MATCH_WINDOW_DAYS)."""
    raw = str(raw).strip().replace(" ", "") if raw is not None else ""
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _parse_revolut_date(raw) -> datetime.date | None:
    """Разбирает Completed Date/Started Date из CSV/TSV-выписки (всегда
    строка — см. _parse_revolut_amount)."""
    raw = (str(raw) if raw is not None else "").strip()
    if not raw:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    return None


def _row_from_mapping(get) -> dict:
    """Общая сборка одной нормализованной строки из функции доступа к
    колонке по имени — вынесена отдельно от _parse_revolut_rows() на случай,
    если позже понадобится ещё один источник строк (было — XLSX через
    openpyxl, убрано 2026-08-23), не потому что сегодня есть второй
    формат."""
    return {
        "type":        str(get("Type") or "").strip(),
        "amount":      _parse_revolut_amount(get("Amount")),
        "currency":    str(get("Currency") or "").strip().upper(),
        "date":        _parse_revolut_date(get("Completed Date") or get("Started Date")),
        "description": str(get("Description") or "").strip(),
    }


def _sniff_revolut_dialect(csv_text: str):
    """Общий кусок между _parse_revolut_rows и _revolut_header_ok — вынесен
    отдельно 2026-08-23 (пункт 6 чек-листа), чтобы проверка заголовков
    видела ТОТ ЖЕ диалект, что и сам разбор, а не гадала заново."""
    try:
        return csv.Sniffer().sniff(csv_text[:4096], delimiters=",\t;")
    except csv.Error:
        return csv.excel  # запятая — если сниффер не смог определить


def _revolut_header_ok(csv_text: str) -> bool:
    """«Это вообще похоже на выписку Revolut?» — проверка ЗАГОЛОВКОВ до
    разбора строк (2026-08-23, пункт 6 чек-листа revolut-checklist-plan.md:
    "битый или чужой CSV → внятная ошибка, ничего не записано").

    Проблема, которую это чинит: _parse_revolut_rows() СОЗНАТЕЛЬНО не
    бросает исключение на кривых данных (см. её докстрока) — кривая строка
    просто получает amount/date = None и оседает в skipped['no_amount'].
    Это верно для одной кривой строки СРЕДИ нормальных, но не годится для
    файла, где кривые ВСЕ строки — совсем не-CSV мусор (случайные байты,
    без единого разделителя) даёт 0 строк вообще, "чужой" CSV с другими
    колонками даёt N строк, где amount/date везде None. И то и другое без
    этой проверки тихо доходило до analyze_revolut_statement() и
    возвращалось как "ничего не пропущено, ничего не найдено" —
    неотличимо от честной выписки, где реально всё уже внесено.

    Требуем только 'Type' и 'Amount' — единственные два поля, которые
    реально читает _row_from_mapping() для решения "обрабатывать/
    пропустить" (Currency/Description — не критичны, Started/Completed
    Date проверяются отдельно ниже под "or", тут не дублируем). Требовать
    весь набор колонок Revolut (Product/Fee/State/Balance) было бы
    хрупко — они могут отличаться между версией приложения/локалью, а
    описанные здесь два — нет, без них разбирать нечего в принципе.

    Про try/except (НАЙДЕНО 2026-08-24 прогоном тестов, реальный отказ):
    утверждение выше и в _handle_revolut_analyze — «мусорные байты не
    бросают исключение нигде в разборе» — для ЭТОЙ функции неверно.
    `csv` написан на C и на NUL-байте В ПЕРВОЙ СТРОКЕ бросает
    `_csv.Error: line contains NUL` прямо на чтении `.fieldnames`.
    Замерено: PDF и PNG проходят (их NUL-ы дальше первой строки),
    а ZIP-подобное (в т.ч. XLSX) — падает, потому что NUL-ы у него уже в
    сигнатуре `PK\x03\x04`.

    Уточнение Макса 2026-08-24: XLSX тут НЕ ожидаемый вход. Revolut с
    телефона выгружает CSV, XLSX сознательно не поддерживается и
    поддерживаться не будет (решение 2026-08-23, окончательное). Речь не о
    формате, а о классе входов: «файл, у которого в первой строке есть NUL».
    Сюда попадает что угодно двоичное, выбранное по ошибке в файловом
    диалоге телефона, и оборванная докачка. `accept=".csv,.tsv"` на поле
    ввода — подсказка диалогу, а не запрет: на мобильных выбор «все файлы»
    доступен всегда. Вызов в _handle_revolut_analyze
    стоит ВНЕ try/except (в отличие от _parse_revolut_rows ниже), поэтому
    вместо внятного `unrecognized_file` пользователь получал оборванный
    запрос и traceback в журнале службы. Любая ошибка разбора здесь
    означает ровно одно — «на выписку Revolut не похоже», то есть False,
    а не отказ.
    """
    try:
        reader = csv.DictReader(io.StringIO(csv_text), dialect=_sniff_revolut_dialect(csv_text))
        fieldnames = reader.fieldnames or []
    except (csv.Error, UnicodeError):
        return False
    return "Type" in fieldnames and "Amount" in fieldnames


def _parse_revolut_rows(csv_text: str) -> list[dict]:
    """CSV/TSV-текст выписки → список строк с уже разобранными полями.
    Разделитель определяется САМИМ содержимым через csv.Sniffer (запятая,
    таб или точка с запятой — Revolut может отдать любой в зависимости от
    локали/версии приложения, 2026-08-23, уточнение Макса "или tsv") —
    отдельной ветки кода на TSV не нужно, это тот же формат с другим
    разделителем. Не удалось определить — запятая по умолчанию (заведомо
    самый частый случай), не отказ. Кривые строки (без суммы/даты) не
    бросают исключение — amount/date будут None, вызывающий код
    (analyze_revolut_statement) сам решает, что с этим делать (см.
    skipped['no_amount']). Совсем не-Revolut файлы отсеиваются РАНЬШЕ,
    заголовками — см. _revolut_header_ok, вызывается отдельно в
    _handle_revolut_analyze до этой функции."""
    reader = csv.DictReader(io.StringIO(csv_text), dialect=_sniff_revolut_dialect(csv_text))
    return [_row_from_mapping(r.get) for r in reader]


def _fetch_withdrawals_for_matching(start: str, end: str, max_pages: int = 10) -> list[dict]:
    """Все withdrawal-транзакции Firefly в окне [start, end] — сырые данные
    для сопоставления, отдельно от get_transactions_page()/
    _get_flow_by_category(): тем нужен ФОРМАТИРОВАННЫЙ для экрана результат
    (currency_symbol, eur_amount…), этой функции — только source/amount/date
    для сравнения. limit=100, max_pages=10 — тот же порядок величины, что и
    у остальных постраничных выборок в этом файле (get_income_by_source,
    get_category_destinations), окно тут короткое (длина одной выписки ±3
    дня), с большим запасом."""
    result = []
    for page in range(1, max_pages + 1):
        try:
            r = req_lib.get(
                f"{FIREFLY_URL}/api/v1/transactions",
                headers=_HEADERS,
                params={"type": "withdrawal", "start": start, "end": end, "limit": 100, "page": page},
                timeout=10,
            )
        except Exception:
            break
        if not r.ok:
            break
        data = r.json().get("data", [])
        if not data:
            break
        for item in data:
            tx = item["attributes"]["transactions"][0]
            date_obj = _parse_revolut_date((tx.get("date") or "")[:10])
            try:
                amt = abs(float(tx.get("amount") or 0))
            except (TypeError, ValueError):
                continue
            if date_obj is None:
                continue
            result.append({
                "source":      tx.get("source_name") or "",
                "amount":      amt,
                "date":        date_obj,
                "description": tx.get("description") or "",
            })
    return result


def _empty_revolut_analysis() -> dict:
    return {
        "missing": [], "ambiguous": [], "matched_count": 0,
        "currency_mismatch": {}, "other_account": {},
        "skipped": {"income": 0, "transfer_exchange": 0, "no_amount": 0, "other": 0},
    }


def analyze_revolut_statement(rows: list[dict], account_name: str) -> dict:
    """Ядро сверки (K-1/K-2) — ЧИСТАЯ функция сопоставления, БЕЗ единой
    записи в Firefly. `rows` — уже РАЗОБРАННЫЕ строки выписки (см.
    _parse_revolut_rows — сама эта функция формат файла не знает и знать не
    должна, парсинг отдельно). `account_name` —
    счёт Revolut Макса, который человек ЯВНО выбрал в форме перед загрузкой
    (2026-08-23, прямая просьба Макса: "выбираю счёт, по которому хочу
    сделать сверку, это задаёт валюту") — не угадывается по каждой строке
    отдельно, задаётся один раз для всего прогона.

    Для каждой РАСХОДНОЙ строки той же валюты, что выбранный счёт (Card
    Payment, отрицательная сумма — v1 берёт только это, план 2026-08-18)
    считает кандидатов среди уже существующих withdrawal того же счёта:
    точная сумма, дата ±3 дня.

    Три исхода на такую строку (буквально из плана):
    - ровно один кандидат → учтена молча (matched_count++, сама строка в
      ответ не попадает — плану важно только количество);
    - ни одного → в "missing" (предлагаем внести);
    - несколько → в "ambiguous" (показываем человеку, решает он).

    Строка ДРУГОЙ валюты, чем выбранный счёт, — не сравнивается вообще (её
    некуда сравнивать: сопоставление всегда идёт против ОДНОГО конкретного
    счёта). Два разных случая, специально не смешанные в один:
    - валюта строки соответствует ДРУГОМУ счёту Revolut Макса (он есть, просто
      не выбран сейчас) → "other_account" — информационно, вернуться со
      своей сверкой, выбрав тот счёт;
    - валюте вообще нет счёта ни у одного счёта Revolut Макса → "currency_
      mismatch" — тут сначала нужно решение человека (завести счёт или
      пока не вносить), см. TODO у get_attention() про постоянную запись
      во «Внимании» (K-2, ещё не реализовано).

    Доходы/переводы/обмен/возврат на карту (Card Payment с положительной
    суммой) — не расход, значит вне v1 — считаются в "skipped", не молча
    выбрасываются (план, пункт проверки 4а: "пропущено: N" должно быть
    видно, а не потеряно)."""
    empty = _empty_revolut_analysis()
    if not rows:
        return empty

    account_by_currency = _revolut_accounts_by_currency()
    target_currency = next(
        (code for code, name in account_by_currency.items() if name == account_name), None
    )
    if target_currency is None:
        # Выбранный счёт не найден среди счетов Revolut Макса — например,
        # переименован/удалён между открытием формы и отправкой файла (или
        # вызван с чужим именем). Тот же принцип "не угадывать", что и
        # везде в проекте — явная ошибка, не тихий пустой результат.
        return {**empty, "error": "unknown_account"}

    skipped = dict(empty["skipped"])
    currency_mismatch: dict[str, int] = {}
    other_account: dict[str, int] = {}
    expense_rows = []
    dates = []

    for r in rows:
        ttype = r["type"]
        if ttype in REVOLUT_SKIP_TYPES:
            skipped["transfer_exchange"] += 1
            continue
        if ttype in REVOLUT_INCOME_TYPES:
            skipped["income"] += 1
            continue
        if ttype != REVOLUT_EXPENSE_TYPE:
            skipped["other"] += 1
            continue
        if r["amount"] is None or r["date"] is None:
            skipped["no_amount"] += 1
            continue
        if r["amount"] >= 0:
            # возврат на карту — v1 занимается только расходами (план,
            # "Область v1: ТОЛЬКО расходы"), обработка возвратов не решена
            skipped["other"] += 1
            continue
        if r["currency"] != target_currency:
            if r["currency"] in account_by_currency:
                other_account[r["currency"]] = other_account.get(r["currency"], 0) + 1
            else:
                currency_mismatch[r["currency"]] = currency_mismatch.get(r["currency"], 0) + 1
            continue
        expense_rows.append(r)
        dates.append(r["date"])

    if not expense_rows:
        return {
            "missing": [], "ambiguous": [], "matched_count": 0,
            "currency_mismatch": currency_mismatch, "other_account": other_account,
            "skipped": skipped,
        }

    window = datetime.timedelta(days=REVOLUT_MATCH_WINDOW_DAYS)
    window_start = (min(dates) - window).isoformat()
    window_end   = (max(dates) + window).isoformat()
    existing = _fetch_withdrawals_for_matching(window_start, window_end)

    missing: list[dict] = []
    ambiguous: list[dict] = []
    matched_count = 0

    for r in expense_rows:
        candidates = [
            tx for tx in existing
            if tx["source"] == account_name
            and abs(tx["amount"] - abs(r["amount"])) < 0.005
            and abs((tx["date"] - r["date"]).days) <= REVOLUT_MATCH_WINDOW_DAYS
        ]
        row_out = {
            "date":        r["date"].isoformat(),
            "amount":      abs(r["amount"]),
            "currency":    r["currency"],
            "description": r["description"],
            "account":     account_name,
        }
        if len(candidates) == 1:
            matched_count += 1
        elif len(candidates) == 0:
            missing.append(row_out)
        else:
            row_out["candidates"] = [
                {"date": c["date"].isoformat(), "description": c["description"]}
                for c in candidates
            ]
            ambiguous.append(row_out)

    return {
        "missing": missing,
        "ambiguous": ambiguous,
        "matched_count": matched_count,
        "currency_mismatch": currency_mismatch,
        "other_account": other_account,
        "skipped": skipped,
    }


# ── K-1.5: откат последней сверки Revolut одной кнопкой (2026-08-23) ────────
# Прямая просьба Макса ДО деплоя чего-либо из K: "возможность вернуть всё
# назад как было с помощью одной кнопки во вкладке Внимание... если что-то
# пойдёт не так я хочу иметь возможность вернуть всё как было без того чтобы
# причинять вред всему счёту". Реализовано здесь как ЧИСТАЯ логика — файл
# состояния + функция отката, без HTTP-эндпоинта и без кнопки/модалки на
# фронтенде — тот же принцип, что K-1: сначала протестированное ядро, потом
# провода к экрану. Провода появятся вместе с K-2 (эндпоинт подтверждения
# записи "missing"-строк), потому что раньше того момента батчу просто
# неоткуда взяться — эндпоинт записи будет вызывать _write_revolut_batch()
# сразу после успешного создания транзакций в Firefly, тем же вызовом.
#
# Хранится РОВНО ОДИН батч (не история глубиной N) — Макс просил вернуть
# ПОСЛЕДНЮЮ сверку, а не откатываться на произвольный шаг назад; новая
# подтверждённая сверка полностью перезаписывает то, что лежало здесь до
# неё. Тот же паттерн атомарной записи, что PREFS_PATH (_read_prefs_raw/
# _write_prefs_raw выше): tmp-файл, chmod 0o600, os.replace.
REVOLUT_BATCH_PATH = os.path.expanduser("~/finance-bot/viewer-revolut-batch.json")


def _read_revolut_batch() -> dict | None:
    """None — батча нет вообще (обычное состояние: ничего не сверяли, или
    последний откат уже прошёл целиком) ЛИБО файл битый — тот же принцип,
    что и везде в проекте: повреждённые данные не пытаемся угадать, ведём
    себя так, будто их нет."""
    try:
        with open(REVOLUT_BATCH_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict) or not isinstance(data.get("transaction_ids"), list):
            return None
        return data
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None


def _write_revolut_batch(account: str, transaction_ids: list) -> None:
    tmp_path = REVOLUT_BATCH_PATH + ".tmp"
    data = {
        "account": account,
        "transaction_ids": list(transaction_ids),
        "count": len(transaction_ids),
        "created_at": datetime.datetime.now().isoformat(timespec="seconds"),
    }
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.chmod(tmp_path, 0o600)
    os.replace(tmp_path, REVOLUT_BATCH_PATH)


def _clear_revolut_batch() -> None:
    try:
        os.remove(REVOLUT_BATCH_PATH)
    except FileNotFoundError:
        pass


def undo_revolut_batch() -> tuple[bool, str, int]:
    """Откатывает последний батч сверки Revolut — по одной ЭТОЙ функции, без
    доступа к чему-либо ещё в системе, чтобы откат физически не мог задеть
    операции, не созданные последней сверкой.

    Удаляет каждый tx_id через УЖЕ СУЩЕСТВУЮЩИЙ delete_transaction() — ту же
    функцию, что кнопка «Удалить» у обычной операции, с той же гарантией
    (только withdrawal — см. docstring delete_transaction). Это единственная
    причина, по которой откат в принципе безопасен для "всего счёта", как
    просил Макс: он физически не может стать чем-то большим, чем набор
    точечных удалений withdrawal-транзакций, ни при каком входе.

    Идемпотентность: "not_found" (транзакция уже удалена — например, отвал
    сети на середине предыдущей попытки отката) трактуется как успех ЭТОЙ
    строки, а не ошибка — цель (эту транзакцию больше не должно быть) уже
    достигнута. Настоящая ошибка (not_withdrawal/firefly_error) оставляет
    tx_id в файле батча — повторный вызов эндпоинта продолжит только с
    оставшихся, не начнёт заново с уже удалённых.

    Возвращает (успех_полностью, error_code, сколько_осталось_неудалённых).
    error_code: "" — полный успех (батч очищен); "no_batch" — батча нет
    вовсе; "partial" — что-то не удалилось, батч переписан с остатком."""
    batch = _read_revolut_batch()
    if not batch:
        return False, "no_batch", 0

    remaining = []
    for tx_id in batch["transaction_ids"]:
        ok, err = delete_transaction(tx_id)
        if ok or err == "not_found":
            continue
        remaining.append(tx_id)

    if remaining:
        _write_revolut_batch(batch.get("account", ""), remaining)
        return False, "partial", len(remaining)

    _clear_revolut_batch()
    return True, "", 0


# ── K-1.75: анализ висит "на просмотр" перед записью в Firefly (2026-08-23) ─
# Прямая просьба Макса: "после того как мы нажали импортировать файл... во
# вкладке Внимание появляется отдельная папка/ячейка которая предлагает
# просмотреть транзакции для добавления... чтобы перед тем как добавить мы
# сразу можем посмотреть что мы добавляем и полностью контролировать
# ситуацию чтобы не добавить чего-нибудь лишнего". Раньше (черновик K-2)
# предполагалось: анализ → сразу экран результатов → подтвердить и записать
# всё разом, одним непрерывным действием. Теперь это ДВА раздельных
# состояния: "есть результат анализа, ждёт решения" (может висеть сколько
# угодно, Макс листает вкладку когда удобно) и "записано" — и запись
# управляется ПОШТУЧНО (галочки), а не одной кнопкой на весь список.
#
# Три решения, уточнённые с Максом отдельными вопросами:
# - хранится ТОЛЬКО в памяти процесса, не на диске (его прямой выбор — тот
#   же дух приватности, что в исходном плане "CSV никогда не сохраняется на
#   диск"; следствие: перезапуск сервиса ДО просмотра стирает анализ, файл
#   выписки придётся загрузить заново — Макс это явно принял);
# - ОДИН слот на весь сервис, не история и не очередь — вторая сверка,
#   пока висит неподтверждённая первая, явно ЗАПРЕЩЕНА (не встаёт в очередь,
#   не заменяет тихо) — тот же принцип "не угадывать, что человек имел в
#   виду", что и везде в проекте;
# - сервер здесь однопоточный (`HTTPServer`, не `ThreadingHTTPServer`, см.
#   `if __name__ == "__main__"` внизу файла) — запросы обрабатываются строго
#   по одному, поэтому обычная переменная модуля безопасна без блокировок.
#
# Списки "missing"/"ambiguous" из analyze_revolut_statement() объединяются
# в один список для просмотра, каждой строке присваивается row_id — просто
# её индекс в ЭТОМ прогоне (коллизий между прогонами не бывает: слот всегда
# один, старый явно очищается перед тем, как появится новый). Дефолт
# галочки РАЗНЫЙ по смыслу, не техническая деталь: "missing" по умолчанию
# ОТМЕЧЕНА (уверенный кандидат — во всей выписке для неё не нашлось вообще
# ни одной похожей записи), "ambiguous" по умолчанию НЕ отмечена (есть
# похожая запись, возможно это она и есть — Макс явно отмечает галочкой,
# только если проверил и уверен, что это отдельная, вторая трата).
_REVOLUT_PENDING_REVIEW: dict | None = None


def _revolut_review_rows(analysis: dict) -> list[dict]:
    rows = []
    for r in analysis.get("missing", []):
        rows.append({**r, "row_id": len(rows), "reason": "missing", "default_checked": True})
    for r in analysis.get("ambiguous", []):
        rows.append({**r, "row_id": len(rows), "reason": "ambiguous", "default_checked": False})
    return rows


def start_revolut_review(account_name: str, analysis: dict) -> tuple[bool, str]:
    """Кладёт результат анализа в единственный слот на просмотр. Отказывает
    явной ошибкой ("review_pending"), если слот уже занят, — не заменяет
    прежний результат тихо (см. комментарий выше про решение Макса)."""
    global _REVOLUT_PENDING_REVIEW
    if _REVOLUT_PENDING_REVIEW is not None:
        return False, "review_pending"
    _REVOLUT_PENDING_REVIEW = {
        "account":           account_name,
        "rows":              _revolut_review_rows(analysis),
        "other_account":     analysis.get("other_account", {}),
        "currency_mismatch": analysis.get("currency_mismatch", {}),
        "skipped":           analysis.get("skipped", {}),
        "matched_count":     analysis.get("matched_count", 0),
        "created_at":        datetime.datetime.now().isoformat(timespec="seconds"),
    }
    return True, ""


def get_revolut_pending_review() -> dict | None:
    return _REVOLUT_PENDING_REVIEW


def dismiss_revolut_review() -> bool:
    """Отклонить весь просмотр целиком, ничего не добавляя, и освободить
    слот. Возвращает False, если слот и так был пуст — тот же принцип
    идемпотентности, что undo_revolut_batch(): повторное действие на уже
    пустом состоянии не ошибка, а нейтральный no-op."""
    global _REVOLUT_PENDING_REVIEW
    had_one = _REVOLUT_PENDING_REVIEW is not None
    _REVOLUT_PENDING_REVIEW = None
    return had_one


def _row_already_booked(account_name: str, row: dict) -> bool:
    """Живая перепроверка ОДНОЙ строки против Firefly прямо перед записью —
    та же формула точного совпадения (сумма ±0.005, дата ±REVOLUT_MATCH_
    WINDOW_DAYS), что и в analyze_revolut_statement(), но не по замороженным
    данным анализа, а по состоянию Firefly НА МОМЕНТ ПОДТВЕРЖДЕНИЯ. Нужна
    потому что просмотр может провисеть неподтверждённым сколько угодно
    (K-1.75 — по решению Макса, "только в памяти", без ограничения по
    времени), и за это время Макс мог успеть внести ту же трату руками
    через обычную форму — без этой проверки confirm_revolut_review() создал
    бы дубликат ровно в том случае, для которого просмотр перед добавлением
    и задумывался."""
    row_date = _parse_revolut_date(row["date"])
    if row_date is None:
        return False
    window = datetime.timedelta(days=REVOLUT_MATCH_WINDOW_DAYS)
    existing = _fetch_withdrawals_for_matching(
        (row_date - window).isoformat(), (row_date + window).isoformat()
    )
    return any(
        tx["source"] == account_name
        and abs(tx["amount"] - row["amount"]) < 0.005
        and abs((tx["date"] - row_date).days) <= REVOLUT_MATCH_WINDOW_DAYS
        for tx in existing
    )


def create_revolut_withdrawal(account_name: str, date_iso: str, amount: float, description: str) -> tuple[bool, str | None]:
    """Создаёт withdrawal из подтверждённой строки сверки — похоже на
    post_expense(), но с двумя отличиями, оба нужны именно здесь: дата
    берётся из выписки (задним числом), не "сейчас" (post_expense всегда
    пишет текущий момент); категория НЕ проставляется вовсе — не
    угадывается по имени продавца (тот же принцип "не угадывать", что и
    везде в проекте — сознательный отказ от словаря продавец→категория,
    которым пользовался старый экспериментальный revolut-import/). Без
    категории строка естественно попадёт в уже существующую проверку
    «Расход без категории» (get_uncategorized_expenses/get_attention) —
    Макс назначит категорию тем же тапом, что и у любой другой
    некатегоризированной траты."""
    payload = {
        "transactions": [{
            "type":             "withdrawal",
            "date":             date_iso,
            "amount":           str(amount),
            "description":      description or "Revolut",
            "source_name":      account_name,
            "destination_name": description or "Revolut",
        }]
    }
    try:
        r = req_lib.post(f"{FIREFLY_URL}/api/v1/transactions", json=payload,
                          headers=_HEADERS, timeout=10)
        if r.ok:
            return True, r.json()["data"]["id"]
    except Exception:
        pass
    return False, None


def confirm_revolut_review(selected_row_ids: list) -> dict:
    """Пишет в Firefly ТОЛЬКО отмеченные строки — прямая просьба Макса
    "полностью контролировать что добавляем, чтобы не добавить чего-нибудь
    лишнего". Освобождает слот просмотра при любом исходе (нечего оставлять
    висящим вечно из-за одной неудачной строки — неудачные перечисляются в
    ответе, Макс сам решает, вносить ли их руками).

    Каждая выбранная строка сначала перепроверяется через
    _row_already_booked() — если за время, пока висел просмотр, она уже
    нашла себе пару (внесена руками), тихо пропускается в
    "skipped_already_matched", а не дублируется.

    Успешно записанные id уходят в _write_revolut_batch() — тот же батч,
    что откатывает K-1.5 одной кнопкой.

    Возвращает {"created": N, "skipped_already_matched": [...],
    "failed": [...]} либо {"error": "no_pending_review"}, если подтверждать
    нечего (слот уже пуст — просрочённый повторный клик, например)."""
    global _REVOLUT_PENDING_REVIEW
    pending = _REVOLUT_PENDING_REVIEW
    if pending is None:
        return {"error": "no_pending_review"}

    account_name = pending["account"]
    by_id = {r["row_id"]: r for r in pending["rows"]}
    created_ids = []
    skipped_already_matched = []
    failed = []

    for row_id in selected_row_ids:
        row = by_id.get(row_id)
        if row is None:
            continue
        if _row_already_booked(account_name, row):
            skipped_already_matched.append(row)
            continue
        ok, tx_id_or_err = create_revolut_withdrawal(
            account_name, row["date"], row["amount"], row["description"]
        )
        if ok:
            created_ids.append(tx_id_or_err)
        else:
            failed.append({**row, "error": tx_id_or_err or "firefly_error"})

    if created_ids:
        _write_revolut_batch(account_name, created_ids)

    _REVOLUT_PENDING_REVIEW = None
    return {
        "created":                len(created_ids),
        "skipped_already_matched": skipped_already_matched,
        "failed":                 failed,
    }


def get_revolut_max_accounts() -> list[str]:
    """Имена счетов Revolut Макса для пикера при сверке (K-2/K-3) — те же
    счета, что находит `_revolut_accounts_by_currency()` по префиксу, но
    пикеру нужны просто имена, не словарь по валюте. Отсортировано по имени
    (Y, 2026-08-23 — тот же принцип, что и везде в проекте: без своего
    тумблера порядка список идёт как отдаст Firefly, не по алфавиту)."""
    return sorted(_revolut_accounts_by_currency().values(), key=str.casefold)


def _get_flow_by_category(flow: str, start: str, end: str, max_pages: int = 20) -> list[dict]:
    """Расходы или доходы по категориям за период (flow: "expense"/"income").
    Возвращает [{id, name, amount, currency, excluded_other_currency}].

    УПРОЩЕНО 2026-08-21, второй заход в тот же день: убран весь механизм
    "доминирующая валюта / Исходная / Основная" (введён пунктом C несколькими
    часами ранее, включая недолго прожившее поле `by_currency`). Причина —
    прямое решение Макса: если конвейер курсов и `pc_amount` работают
    правильно, у "Исходной" (нативные суммы по каждой валюте, не
    конвертированные) нет смысла НА ЭТОМ экране — она только путает, ничего
    не добавляя, раз конверсия и так точна. Экран "Баланс" теперь ВСЕГДА
    считает в одной валюте — EUR, без переключателя. Кому интересна именно
    нативная сумма конкретной операции — это отдельный, более уместный экран
    "Операции" (см. get_transactions_page): там добавлена приписка "≈X €" у
    каждой отдельной операции не в EUR, что и было явным запросом Макса
    взамен убранного переключателя.

    Каждая транзакция переводится в EUR через `pc_amount` (для EUR — сама
    сумма, rate=1) и суммируется по категории напрямую — никакого выбора
    "главной" валюты внутри категории больше не требуется, поскольку итог
    один и уже в общей валюте. Валюта, для которой Firefly не смог посчитать
    pc_amount (нет курса вообще) — не выдумывается, а считается отдельно в
    `excluded_other_currency` (тот же смысл, что в get_income_by_source и
    get_budget_spent: не пробел молча, а видимый непосчитанный остаток).

    Тянем СЫРЫЕ транзакции периода (пагинация, тот же паттерн, что и раньше).
    """
    tx_type = "withdrawal" if flow == "expense" else "deposit"
    # groups[key] = {"id", "name", "total": накопленный EUR-итог, "excluded": счётчик}
    groups: dict[str, dict] = {}
    for page in range(1, max_pages + 1):
        try:
            r = req_lib.get(
                f"{FIREFLY_URL}/api/v1/transactions",
                headers=_HEADERS,
                params={"type": tx_type, "start": start, "end": end, "limit": 100, "page": page},
                timeout=8,
            )
        except Exception:
            break
        if not r.ok:
            break
        data = r.json().get("data", [])
        if not data:
            break
        for item in data:
            tx = item["attributes"]["transactions"][0]
            try:
                amt = abs(float(tx.get("amount", 0) or 0))
            except (TypeError, ValueError):
                continue
            if amt == 0:
                continue
            raw_id = tx.get("category_id")
            cat_id = str(raw_id) if raw_id else ""
            name   = tx.get("category_name") or "Без категории"
            key    = cat_id or name
            cur_code = tx.get("currency_code") or "EUR"
            pc_raw = tx.get("pc_amount")
            if cur_code == "EUR":
                pc_amt = amt
            else:
                pc_amt = abs(float(pc_raw)) if pc_raw is not None else None

            g = groups.setdefault(key, {"id": cat_id, "name": name, "total": 0.0, "excluded": 0})
            if pc_amt is not None:
                g["total"] += pc_amt
            else:
                g["excluded"] += 1
        if len(data) < 100:
            break

    result = [
        {
            "id":                      g["id"],
            "name":                    g["name"],
            "amount":                  round(g["total"], 2),
            "currency":                "€",
            "excluded_other_currency": g["excluded"],
        }
        for g in groups.values()
    ]
    result.sort(key=lambda x: x["amount"], reverse=True)
    return result


def get_spending_by_category(start: str, end: str) -> list[dict]:
    return _get_flow_by_category("expense", start, end)


def get_income_by_source(start: str, end: str, max_pages: int = 5) -> list[dict]:
    """Доходы, сгруппированные по источнику (source_name — счёт/контрагент,
    откуда пришли деньги), а не по категориям Firefly: в этом хозяйстве смысловое
    деление дохода — "чья это зарплата", и это определяется именно source_name,
    не категорией. У Firefly нет insight-эндпоинта с такой группировкой, поэтому
    перебираем сами все deposit-транзакции за период (до max_pages*100 — с запасом
    для семейного бюджета) и агрегируем на своей стороне.
    Возвращает [{id, name, amount, currency, excluded_other_currency}], id всегда
    пустой (у источника нет id категории в Firefly).

    УПРОЩЕНО 2026-08-21 вслед за _get_flow_by_category (см. её докстринг —
    то же решение Макса, тот же день, "Исходная" на этом экране не нужна).
    Раньше ключом группировки был `name|currency` — один источник в двух
    валютах давал ДВЕ отдельные строки с их нативными суммами. Теперь ключ —
    только `name`, все валюты источника сразу переводятся в EUR (через
    `pc_amount`, для EUR — сама сумма) и складываются в один итог, как и
    везде на этом экране. `excluded_other_currency` — счётчик операций, для
    которых Firefly не смог посчитать pc_amount вообще (нет курса) — это
    единственное, что теперь может создать вторую "версию" строки на глаз:
    сумма будет НЕМНОГО меньше реальной, а не просто отсутствовать, поэтому
    счётчик не молчит, как и в _get_flow_by_category/get_budget_spent.
    """
    by_src: dict[str, dict] = {}
    for page in range(1, max_pages + 1):
        try:
            r = req_lib.get(
                f"{FIREFLY_URL}/api/v1/transactions",
                headers=_HEADERS,
                params={"type": "deposit", "start": start, "end": end, "limit": 100, "page": page},
                timeout=8,
            )
        except Exception:
            break
        if not r.ok:
            break
        data = r.json().get("data", [])
        if not data:
            break
        for item in data:
            tx = item["attributes"]["transactions"][0]
            name = tx.get("source_name") or "Без источника"
            try:
                amt = abs(float(tx.get("amount", 0)))
            except (TypeError, ValueError):
                continue
            if amt == 0:
                continue
            cur_code = tx.get("currency_code") or "EUR"
            if cur_code == "EUR":
                pc_amt = amt
            else:
                pc_raw = tx.get("pc_amount")
                # Пропущенный pc_amount у иностранной транзакции НЕ подменяем
                # исходной суммой — считаем отдельно, не молчком.
                pc_amt = abs(float(pc_raw)) if pc_raw is not None else None
            if name not in by_src:
                by_src[name] = {"name": name, "total": 0.0, "pc_missing": 0}
            if pc_amt is not None:
                by_src[name]["total"] += pc_amt
            else:
                by_src[name]["pc_missing"] += 1
        if len(data) < 100:
            break  # последняя страница
    result = [
        {
            "id": "", "name": v["name"],
            "amount": round(v["total"], 2), "currency": "€",
            "excluded_other_currency": v["pc_missing"],
        }
        for v in by_src.values()
    ]
    result.sort(key=lambda x: x["amount"], reverse=True)
    return result


def get_category_transactions(cat_id: str, start: str, end: str, limit: int = 3,
                               ttype: str = "withdrawal") -> list[dict]:
    """Последние транзакции конкретной категории за период.
    ttype: "withdrawal" (расходы, по умолчанию) или "deposit" (доходы).
    Возвращает [{date, amount, currency, orig_amount, orig_currency,
    description, destination}].

    ГЛАВНАЯ сумма (`amount`/`currency`) — ДОБАВЛЕНО 2026-08-21, третий заход
    в тот же день: Макс заметил, что список транзакций внутри раскрытой
    категории на «Балансе» показывал доллары как есть, без EUR — а сумма
    самой категории над списком уже в EUR (после второго упрощения этого же
    дня). Список не складывался с итогом над ним визуально. Раз итог
    категории — EUR, и детальный список под ним должен быть в EUR, чтобы
    "сходилось" (его слова) — здесь наоборот, чем в общей ленте "Операции"
    (get_transactions_page): там ГЛАВНАЯ сумма — исходная валюта (это же
    отдельная операция сама по себе, EUR там просто справочно), а здесь
    ГЛАВНАЯ — EUR (через pc_amount), а исходная сумма — `orig_amount`/
    `orig_currency`, справочно, ТОЛЬКО когда валюта не EUR. Если pc_amount
    для операции не посчитан вообще (нет курса) — используем то, что есть:
    показываем исходную сумму как единственную, `orig_amount` не заполняем
    (нечего дублировать).
    """
    try:
        r = req_lib.get(
            f"{FIREFLY_URL}/api/v1/categories/{cat_id}/transactions",
            headers=_HEADERS,
            params={"start": start, "end": end, "type": ttype, "limit": limit},
            timeout=8,
        )
        if r.ok:
            result = []
            for item in r.json().get("data", []):
                tx = item["attributes"]["transactions"][0]
                orig_amount = abs(float(tx.get("amount", 0)))
                orig_currency = tx.get("currency_symbol") or "€"
                cur_code = tx.get("currency_code") or "EUR"
                if cur_code == "EUR":
                    amount, currency = orig_amount, orig_currency
                    orig_amount_out, orig_currency_out = None, None
                else:
                    pc_raw = tx.get("pc_amount")
                    pc_amt = abs(float(pc_raw)) if pc_raw is not None else None
                    if pc_amt is not None:
                        amount, currency = round(pc_amt, 2), "€"
                        orig_amount_out, orig_currency_out = orig_amount, orig_currency
                    else:
                        # Курса нет вообще — показать нечего, кроме исходной суммы.
                        amount, currency = orig_amount, orig_currency
                        orig_amount_out, orig_currency_out = None, None
                result.append({
                    "date":          tx.get("date", "")[:10],
                    "amount":        amount,
                    "currency":      currency,
                    "orig_amount":   orig_amount_out,
                    "orig_currency": orig_currency_out,
                    "description":   tx.get("description", ""),
                    "destination":   tx.get("destination_name", ""),
                })
            return result
    except Exception:
        pass
    return []


def get_category_destinations(cat_id: str, start: str, end: str, max_pages: int = 5) -> list[dict]:
    """Расходы внутри ОДНОЙ категории, сгруппированные по получателю
    (destination_name) — "по местам", куда ушли деньги. У Firefly нет
    insight-эндпоинта с такой группировкой, поэтому перебираем все
    withdrawal-транзакции категории за период (до max_pages*100) и
    агрегируем сами.
    Возвращает [{name, amount, currency, excluded_other_currency}],
    отсортировано по убыванию суммы.

    УПРОЩЕНО 2026-08-21 (третий заход в тот же день, вслед за
    _get_flow_by_category/get_income_by_source/get_budget_spent): раньше
    ключом группировки был `name|currency` — один получатель в двух валютах
    давал ДВЕ строки мини-графика "по местам" со своими нативными суммами
    (тот же класс проблемы, что и у категорий/источников/бюджетов до
    сегодняшнего упрощения — просто не был замечен раньше, у этого графика
    нет легенды, только сектора/столбцы). Теперь один получатель — одна
    строка, все валюты сразу в EUR через pc_amount, как и everywhere на этом
    экране. `excluded_other_currency` — счётчик операций без курса вообще
    (Firefly не смог посчитать pc_amount) — не влияет на UI этого мини-графика
    сейчас (у него нет текстовой легенды), но не молчим о данных, которых нет.
    """
    by_dest: dict[str, dict] = {}
    for page in range(1, max_pages + 1):
        try:
            r = req_lib.get(
                f"{FIREFLY_URL}/api/v1/categories/{cat_id}/transactions",
                headers=_HEADERS,
                params={"start": start, "end": end, "type": "withdrawal", "limit": 100, "page": page},
                timeout=8,
            )
        except Exception:
            break
        if not r.ok:
            break
        data = r.json().get("data", [])
        if not data:
            break
        for item in data:
            tx = item["attributes"]["transactions"][0]
            name = tx.get("destination_name") or "Без получателя"
            try:
                amt = abs(float(tx.get("amount", 0)))
            except (TypeError, ValueError):
                continue
            if amt == 0:
                continue
            cur_code = tx.get("currency_code") or "EUR"
            if cur_code == "EUR":
                pc_amt = amt
            else:
                pc_raw = tx.get("pc_amount")
                pc_amt = abs(float(pc_raw)) if pc_raw is not None else None
            g = by_dest.setdefault(name, {"name": name, "total": 0.0, "excluded": 0})
            if pc_amt is not None:
                g["total"] += pc_amt
            else:
                g["excluded"] += 1
        if len(data) < 100:
            break
    result = [
        {
            "name":                    v["name"],
            "amount":                  round(v["total"], 2),
            "currency":                "€",
            "excluded_other_currency": v["excluded"],
        }
        for v in by_dest.values()
    ]
    result.sort(key=lambda x: x["amount"], reverse=True)
    return result


def get_budgets() -> list[dict]:
    """Активные бюджеты Firefly (id, name), без привязки к периоду."""
    try:
        r = req_lib.get(
            f"{FIREFLY_URL}/api/v1/budgets",
            headers=_HEADERS,
            params={"limit": 100},
            timeout=8,
        )
        if r.ok:
            result = []
            for item in r.json().get("data", []):
                attr = item.get("attributes", {})
                if not attr.get("active", True):
                    continue
                result.append({"id": str(item.get("id")), "name": attr.get("name", "")})
            return result
    except Exception:
        pass
    return []


def _month_end(year: int, month: int) -> datetime.date:
    if month == 12:
        nxt_y, nxt_m = year + 1, 1
    else:
        nxt_y, nxt_m = year, month + 1
    return datetime.date(nxt_y, nxt_m, 1) - datetime.timedelta(days=1)


def get_current_budget_limit(budget_id: str, today: datetime.date) -> dict | None:
    """Лимит бюджета, чей период реально содержит сегодняшний день.
    У разных бюджетов в Firefly период лимита может быть недельным, месячным,
    квартальным и т.д. — нельзя сравнивать факт за календарный месяц с недельным
    лимитом (так и получалось «превышение», которого по факту не было).
    Если на сегодня активного лимита нет — берём последний завершившийся, а если
    и таких нет — ближайший будущий. None — у бюджета вообще нет лимитов в окне.
    """
    window_start = (today - datetime.timedelta(days=400)).isoformat()  # запас на годовые лимиты
    window_end   = (today + datetime.timedelta(days=40)).isoformat()
    try:
        r = req_lib.get(
            f"{FIREFLY_URL}/api/v1/budgets/{budget_id}/limits",
            headers=_HEADERS,
            params={"start": window_start, "end": window_end},
            timeout=8,
        )
        if not r.ok:
            return None
        limits = []
        for item in r.json().get("data", []):
            attr = item.get("attributes", {})
            ls = (attr.get("start") or "")[:10]
            le = (attr.get("end") or "")[:10]
            if not ls or not le:
                continue
            try:
                amt = float(attr.get("amount", 0) or 0)
            except (TypeError, ValueError):
                continue
            limits.append({
                "amount": amt, "start": ls, "end": le,
                "currency": attr.get("currency_symbol") or "€",
            })
        if not limits:
            return None
        today_str = today.isoformat()
        current = [l for l in limits if l["start"] <= today_str <= l["end"]]
        if current:
            current.sort(key=lambda l: l["end"])  # при пересечении — берём с самым коротким периодом
            return current[0]
        past = [l for l in limits if l["end"] < today_str]
        if past:
            past.sort(key=lambda l: l["end"], reverse=True)
            return past[0]
        future = sorted((l for l in limits if l["start"] > today_str), key=lambda l: l["start"])
        return future[0] if future else None
    except Exception:
        return None


def get_budget_spent(start: str, end: str, max_pages: int = 20) -> dict[str, dict]:
    """Факт трат по бюджетам за период. Возвращает {budget_id: {amount,
    currency, excluded_other_currency}}.

    УПРОЩЕНО 2026-08-21, вслед за _get_flow_by_category/get_income_by_source
    (то же решение Макса в тот же день — см. докстринг первой: "Исходная"
    на этих экранах не нужна, конверсия и так верна). Раньше держал
    доминирующую валюту в `amount`/`currency` плюс полный EUR-итог отдельно
    в `native_amount` — теперь только один итог, сразу в EUR, через
    `pc_amount` (для EUR — сама сумма). `excluded_other_currency` — счётчик
    операций, для которых pc_amount вообще не посчитан (нет курса) — не
    молчим о пробеле, но и не выдумываем для него отдельную "исходную" строку.
    """
    groups: dict[str, dict] = {}  # budget_id -> {"total": EUR-итог, "excluded": счётчик}
    for page in range(1, max_pages + 1):
        try:
            r = req_lib.get(
                f"{FIREFLY_URL}/api/v1/transactions",
                headers=_HEADERS,
                params={"type": "withdrawal", "start": start, "end": end, "limit": 100, "page": page},
                timeout=8,
            )
        except Exception:
            break
        if not r.ok:
            break
        data = r.json().get("data", [])
        if not data:
            break
        for item in data:
            tx = item["attributes"]["transactions"][0]
            bid = tx.get("budget_id")
            if not bid:
                continue
            try:
                amt = abs(float(tx.get("amount", 0) or 0))
            except (TypeError, ValueError):
                continue
            if amt == 0:
                continue
            cur_code = tx.get("currency_code") or "EUR"
            if cur_code == "EUR":
                pc_amt = amt
            else:
                pc_raw = tx.get("pc_amount")
                pc_amt = abs(float(pc_raw)) if pc_raw is not None else None

            g = groups.setdefault(bid, {"total": 0.0, "excluded": 0})
            if pc_amt is not None:
                g["total"] += pc_amt
            else:
                g["excluded"] += 1
        if len(data) < 100:
            break

    return {
        bid: {
            "amount":                  round(g["total"], 2),
            "currency":                "€",
            "excluded_other_currency": g["excluded"],
        }
        for bid, g in groups.items()
    }


def get_budgets_progress() -> list[dict]:
    """Бюджет vs факт — у каждого бюджета берётся ЕГО СОБСТВЕННЫЙ текущий период
    (неделя/месяц/квартал — как настроено в Firefly), факт считается за этот же
    период, не за общий календарный месяц.
    limit == None — у бюджета вообще нет заданных лимитов; в этом случае честно
    показываем факт за текущий календарный месяц как нейтральный фолбэк.
    Возвращает [{id, name, limit, spent, currency, period_start, period_end}].
    """
    budgets = get_budgets()
    today   = datetime.date.today()
    result  = []
    for b in budgets:
        bid   = b["id"]
        limit = get_current_budget_limit(bid, today)
        if limit is not None:
            spent_map = get_budget_spent(limit["start"], limit["end"])
            sp = spent_map.get(bid, {"amount": 0.0, "currency": limit["currency"]})
            result.append({
                "id": bid, "name": b["name"],
                "limit": round(limit["amount"], 2), "currency": limit["currency"],
                "spent": round(sp["amount"], 2),
                "period_start": limit["start"], "period_end": limit["end"],
            })
        else:
            month_start = today.replace(day=1).isoformat()
            month_end   = _month_end(today.year, today.month).isoformat()
            spent_map   = get_budget_spent(month_start, month_end)
            sp = spent_map.get(bid)
            if sp is None:
                continue  # ни лимита, ни трат — не показываем пустой бюджет
            result.append({
                "id": bid, "name": b["name"],
                "limit": None, "currency": sp["currency"],
                "spent": round(sp["amount"], 2),
                "period_start": month_start, "period_end": month_end,
            })

    def sort_key(x):
        if x["limit"]:
            return (0, -(x["spent"] / x["limit"]))
        return (1, -x["spent"])

    result.sort(key=sort_key)
    return result


def get_budget_burndown(budget_id: str, currency: str, period_start: str, period_end: str) -> dict:
    """Данные для графика «сгорания» бюджета (пункт I, часть 1,
    viewer-widget-charts-plan.md): накопительная сумма трат по дням внутри
    периода бюджета плюс прямая равномерного темпа для сравнения.

    Дневная разбивка через insight/expense/budget недоступна — тот эндпоинт
    отдаёт только ОДНО агрегированное число за весь диапазон. Вместо этого
    тянем сырые транзакции бюджета (/budgets/{id}/transactions) постранично и
    группируем по дню сами — форма ответа замерена curl'ом 2026-08-20.

    Важное найденное вживую 2026-08-20: транзакции ОДНОГО бюджета могут быть
    в РАЗНЫХ валютах (у Макса в «Продуктах» — почти все EUR, но встретилась
    и одна USD). insight/expense/budget (тогдашний get_budget_spent()) эту
    разницу не видел и складывал суммы разных валют как одну — тот же класс
    бага, что БЫЛ и в _get_flow_by_category, и в get_budget_spent()
    (оба исправлены 2026-08-21, пункт C, тем же приёмом: доминирующая валюта
    в "Исходную"/`amount`, остальное — отдельным счётчиком
    `excluded_other_currency`, а полная и точная сумма в EUR — в
    `native_amount`, через `pc_amount`). Здесь, в самом графике сгорания,
    этот приём был придуман первым, 2026-08-20 — С привёл к нему остальной
    код. В накопительную линию идут
    только транзакции в ОСНОВНОЙ валюте бюджета (currency), остальные
    считаются и возвращаются отдельно (excluded_other_currency) — график не
    должен молча врать точностью, которой не может дать.

    Возвращает {days, cumulative, excluded_other_currency}, либо {} при
    ошибке сети/API (вызывающий код обязан не падать на пустом словаре).
    """
    try:
        by_day: dict[str, float] = {}
        excluded = 0
        page = 1
        while page <= 20:
            r = req_lib.get(
                f"{FIREFLY_URL}/api/v1/budgets/{budget_id}/transactions",
                params={"start": period_start, "end": period_end, "type": "withdrawal", "page": page, "limit": 50},
                headers=_HEADERS, timeout=8,
            )
            if not r.ok:
                break
            payload = r.json()
            data = payload.get("data", [])
            if not data:
                break
            for item in data:
                tx = item["attributes"]["transactions"][0]
                if (tx.get("currency_code") or "") != currency:
                    excluded += 1
                    continue
                day = tx.get("date", "")[:10]
                if not day:
                    continue
                by_day[day] = by_day.get(day, 0.0) + abs(float(tx.get("amount", 0) or 0))
            total_pages = payload.get("meta", {}).get("pagination", {}).get("total_pages", 1)
            if page >= total_pages:
                break
            page += 1
    except Exception:
        return {}

    start_d = datetime.date.fromisoformat(period_start)
    end_d = datetime.date.fromisoformat(period_end)
    today = datetime.date.today()
    days = []
    cumulative = []
    running = 0.0
    d = start_d
    while d <= end_d:
        day_str = d.isoformat()
        days.append(day_str)
        if d <= today:
            running += by_day.get(day_str, 0.0)
            cumulative.append(round(running, 2))
        else:
            cumulative.append(None)  # будущее — данных ещё нет, не рисуем точку
        d += datetime.timedelta(days=1)

    return {"days": days, "cumulative": cumulative, "excluded_other_currency": excluded}


def get_piggy_banks() -> list[dict]:
    """Копилки (накопительные цели) Firefly.
    Начиная с Firefly III 2.0 эндпоинты с подчёркиванием переименованы в дефис
    (piggy_banks → piggy-banks) — версия на Pi может быть любой, пробуем оба пути.
    Не фильтруем по полю `active`: в части версий API оно всегда возвращает false
    независимо от реального статуса (известный баг), фильтрация по нему спрятала бы
    все копилки разом.
    Возвращает [{id, name, current, target, currency}]; target=None — копилка без
    фиксированной цели (просто накопление).
    """
    for path in ("piggy-banks", "piggy_banks"):
        try:
            r = req_lib.get(
                f"{FIREFLY_URL}/api/v1/{path}",
                headers=_HEADERS,
                params={"limit": 100},
                timeout=8,
            )
        except Exception:
            continue
        if r.status_code == 404:
            continue  # пробуем второй вариант пути
        if not r.ok:
            return []
        result = []
        for item in r.json().get("data", []):
            attr = item.get("attributes", {})
            try:
                current = float(attr.get("current_amount", 0) or 0)
            except (TypeError, ValueError):
                current = 0.0
            target_raw = attr.get("target_amount")
            try:
                target = float(target_raw) if target_raw not in (None, "", "0") else None
            except (TypeError, ValueError):
                target = None
            result.append({
                "id":       str(item.get("id")),
                "name":     attr.get("name", ""),
                "current":  round(current, 2),
                "target":   round(target, 2) if target else None,
                "currency": attr.get("currency_symbol") or "€",
                "over":     bool(target) and current > target,
            })

        # I-2 (viewer-widget-charts-plan.md): ближе всего к цели — сверху.
        # «Близость» — остаток в ДОЛЯХ цели (не в абсолютной сумме — копилка
        # с целью 100 € и остатком 5 € ближе, чем с целью 10000 € и остатком
        # 50 €, хотя в абсолютных числах наоборот). Копилки без цели «близости»
        # не имеют — идут отдельным блоком после, в исходном порядке Firefly.
        def sort_key(p):
            if p["target"]:
                remaining_frac = max(0.0, (p["target"] - p["current"]) / p["target"])
                return (0, remaining_frac)
            return (1, 0.0)

        with_target = [p for p in result if p["target"]]
        without_target = [p for p in result if not p["target"]]
        with_target.sort(key=sort_key)
        return with_target + without_target
    return []


def get_bills() -> list[dict]:
    """Активные подписки/регулярные платежи (Firefly Bills).
    `next_expected_match` остаётся пустым, если не передать start/end в запросе —
    задокументированная особенность API, поэтому запрашиваем широкое окно вперёд
    (400 дней), чтобы захватить дату следующего списания у любой периодичности,
    включая годовую.
    Намеренно не считаем «оплачено/не оплачено»: next_expected_match и paid_dates
    в разных версиях Firefly не обновляются при досрочной оплате и путаются у
    годовых счетов (известные баги) — бинарный индикатор на их основе был бы
    недостоверным. Отдаём сырые факты, пользователь сопоставляет сам.
    Возвращает [{id, name, amount_min, amount_max, currency, next_date, last_paid}],
    отсортировано по next_date (бюджеты без даты — в конец списка).
    """
    today = datetime.date.today()
    window_end = (today + datetime.timedelta(days=400)).isoformat()
    try:
        r = req_lib.get(
            f"{FIREFLY_URL}/api/v1/bills",
            headers=_HEADERS,
            params={"start": today.isoformat(), "end": window_end, "limit": 100},
            timeout=8,
        )
        if not r.ok:
            return []
        result = []
        for item in r.json().get("data", []):
            attr = item.get("attributes", {})
            if not attr.get("active", True):
                continue
            try:
                amt_min = float(attr.get("amount_min", 0) or 0)
            except (TypeError, ValueError):
                amt_min = 0.0
            try:
                amt_max = float(attr.get("amount_max", 0) or 0)
            except (TypeError, ValueError):
                amt_max = 0.0
            next_date = (attr.get("next_expected_match") or "")[:10] or None
            last_paid = None
            for pd in (attr.get("paid_dates") or []):
                # формат элементов paid_dates отличается между версиями API —
                # поддерживаем и строку, и объект с полем date
                d = pd.get("date") if isinstance(pd, dict) else pd
                d = (d or "")[:10]
                if d and (last_paid is None or d > last_paid):
                    last_paid = d
            result.append({
                "id":         str(item.get("id")),
                "name":       attr.get("name", ""),
                "amount_min": round(amt_min, 2),
                "amount_max": round(amt_max, 2),
                "currency":   attr.get("currency_symbol") or "€",
                "next_date":  next_date,
                "last_paid":  last_paid,
            })
        result.sort(key=lambda b: (b["next_date"] is None, b["next_date"] or ""))
        return result
    except Exception:
        return []


def get_bill_payment_status(bill_id: str) -> dict:
    """Сколько операций РЕАЛЬНО привязано к подписке через `bill_id`, и дата
    самой последней из них — для проверок «пропущена»/«без единого платежа»
    (пункт 41, viewer-attention-plan.md, §2/2а).

    ЗАМЕРЕНО 2026-08-24 живым пробником на Pi (research/probe_bill_
    transactions.py, затем probe_bill_transactions2.py — положительный
    контроль): `GET /api/v1/bills/{id}/transactions` РЕАЛЬНО фильтрует —
    счётчик вырос ровно на 1 после создания тестовой операции с этим
    `bill_id`, вернулся к 0 после удаления. Это НЕ то же самое, что
    `bill_id` как query-параметр обычного `/api/v1/transactions` — тот
    молча игнорируется (223 = 223, тот же итог, что и без фильтра вообще;
    первый заход пробника это тоже подтвердил).

    Полная пагинация (тот же паттерн, что `get_accounts_missing_
    reconciliation()`), не один `limit`: `last_date` считается как максимум
    по ВСЕМ страницам, а не по предположению о порядке сортировки ответа
    Firefly (тот порядок нигде не подтверждён пробником, полагаться на
    него не стал) — для подписки с частыми списаниями за много лет
    "последняя" страница по умолчанию могла бы не быть самой свежей.

    Возвращает {"count": int, "last_date": "YYYY-MM-DD"|None}; `count = -1`
    при любой ошибке чтения — трактуется вызывающим как "не ноль", то есть
    безопасный отказ (подписка выпадает из проверки, а не ложно считается
    без единого платежа), тот же принцип, что у `account_transaction_count()`.
    """
    count = 0
    last_date = None
    try:
        page = 1
        while page <= 20:  # 20×50 = 1000 привязанных платежей — страховка, не реальный лимит
            r = req_lib.get(
                f"{FIREFLY_URL}/api/v1/bills/{bill_id}/transactions",
                headers=_HEADERS,
                params={"page": page, "limit": 50},
                timeout=8,
            )
            if not r.ok:
                return {"count": -1, "last_date": None}
            body = r.json()
            if page == 1:
                total = body.get("meta", {}).get("pagination", {}).get("total")
                count = total if isinstance(total, int) else 0
            data = body.get("data", [])
            if not data:
                break
            for item in data:
                tx = item.get("attributes", {}).get("transactions", [{}])[0]
                d = (tx.get("date") or "")[:10]
                if d and (last_date is None or d > last_date):
                    last_date = d
            total_pages = body.get("meta", {}).get("pagination", {}).get("total_pages", 1)
            if page >= total_pages:
                break
            page += 1
    except Exception:
        return {"count": -1, "last_date": None}
    return {"count": count, "last_date": last_date}


def get_subscription_issues() -> list[dict]:
    """Три проверки подписок для «Внимания» (пункт 41, viewer-attention-
    plan.md, §2/2а): «к оплате» (ожидаемая дата ≤7 дней), «пропущена»,
    «без единого платежа».

    Источник правды для «пропущена»/«без платежа» — РЕАЛЬНЫЕ операции,
    привязанные через `bill_id` (`get_bill_payment_status()`), НЕ
    `next_expected_match`/`paid_dates` самого Firefly — те уже
    задокументированы в `get_bills()` как ненадёжные (не обновляются при
    досрочной оплате, путаются у годовых счетов). «К оплате» — единственная
    из трёх, где `next_expected_match` всё же используется, но не как
    индикатор «оплачено/нет», а просто как дата ожидаемого списания — та же
    роль, что у него уже была в `get_bills()` для подробного экрана
    подписок, там эта дата и так доверяется.

    «Пропущена» — СВОЯ давность, не через `next_expected_match`: та дата
    двигается вперёд только когда Firefly САМ сопоставит платёж правилом —
    а кнопка «Оплатить» (пункт 41, следующий шаг) пишет `bill_id` НАПРЯМУЮ,
    в обход правил, значит `next_expected_match` может не сдвинуться после
    нашей же оплаты и годами ложно показывать «просрочено». Вместо этого —
    период считается из `repeat_freq`/`skip` (те же множители, что
    `BILL_PERIODS_PER_YEAR`/`get_bills_annual_summary`), сравнивается
    давность ПОСЛЕДНЕГО реально привязанного платежа с этим периодом,
    с запасом ×1.5 (не дёргать ровно на границе периода). Неузнанный
    `repeat_freq` — тот же принцип, что в `get_bills_annual_summary`:
    подписка исключается из проверки «просрочена» (не подставляем период
    наугад), но «без единого платежа» по ней всё равно считается — для неё
    период не нужен вовсе.

    ⚠ РОЛЛАУТ (снят 2026-08-24 вечером, оставлен как история вопроса):
    утром `bill_id` не было ни у одной из 223 операций, и все активные
    подписки показывались «без единого платежа». Это была честная картина
    данных, а не баг проверки — Макс их платил, просто нигде не привязывал.
    Тем же вечером он прогнал правило Firefly «Link to a subscription», и
    привязки появились (8 операций, `probe_bill_candidates.py`) — то есть
    состояние лечится и БЕЗ кнопки «Оплатить», штатными правилами Firefly.
    Осталась только «Google AI», которую действительно ни разу не платили.

    Отсюда практический вывод для будущих правок: «Подписка без платежей»
    означает «нет привязки через bill_id», и это НЕ синоним «не платили».
    Формулировку пункта («ни один платёж ещё не привязан») менять не надо —
    она уже говорит именно про привязку.

    Отдельный запрос к Firefly (нужны `repeat_freq`/`skip`), не переиспользует
    `get_bills()` — та же причина, что у `get_bills_annual_summary()`: разные
    формы под разные экраны, безопаснее не трогать уже проверенную."""
    today = datetime.date.today()
    window_end = (today + datetime.timedelta(days=400)).isoformat()
    try:
        r = req_lib.get(
            f"{FIREFLY_URL}/api/v1/bills",
            headers=_HEADERS,
            params={"start": today.isoformat(), "end": window_end, "limit": 100},
            timeout=8,
        )
        if not r.ok:
            return []
        bills = r.json().get("data", [])
    except Exception:
        return []

    items = []
    for item in bills:
        attr = item.get("attributes", {})
        if not attr.get("active", True):
            continue
        bill_id = str(item.get("id"))
        name = attr.get("name", "")
        currency = attr.get("currency_symbol") or "€"
        try:
            amount = float(attr.get("amount_max") or attr.get("amount_min") or 0)
        except (TypeError, ValueError):
            amount = 0.0
        next_date = (attr.get("next_expected_match") or "")[:10] or None

        status = get_bill_payment_status(bill_id)
        if status["count"] < 0:
            continue  # ошибка чтения — не гадаем, эта подписка выпадает из прохода целиком

        base = {
            "bill_id":  bill_id,
            "name":     name,
            "amount":   round(amount, 2),
            "currency": currency,
            "next_date": next_date,
        }

        if status["count"] == 0:
            items.append({**base, "kind": "subscription_unpaid"})
            continue  # без единого платежа — остальные две проверки для неё бессмысленны

        base_periods = BILL_PERIODS_PER_YEAR.get(attr.get("repeat_freq"))
        if base_periods is not None:
            try:
                skip = int(attr.get("skip") or 0)
            except (TypeError, ValueError):
                skip = 0
            period_days = 365.0 / base_periods * (skip + 1)
            last = datetime.date.fromisoformat(status["last_date"])
            if (today - last).days > period_days * 1.5:
                items.append({**base, "kind": "subscription_missed", "last_paid": status["last_date"]})
                continue

        if next_date:
            days_left = (datetime.date.fromisoformat(next_date) - today).days
            if 0 <= days_left <= 7:
                items.append({**base, "kind": "subscription_due", "days_left": days_left})

    return items


# ── I-3: годовая стоимость подписок ──────────────────────────────────────────
# ЗАМЕРЕНО 2026-08-21 (research/probe_bills.py, probe_bills2.py, на живых
# данных Макса, не по документации — у этого проекта уже был случай, когда
# документация Firefly расходилась с реальным API, `native_*` поля):
# - repeat_freq у всех пяти активных подписок Макса — 'monthly', skip — 0.
#   Полный список repeat_freq по документации Firefly — weekly/monthly/
#   quarterly/half-year/yearly; проверено вживую ТОЛЬКО monthly. Поэтому
#   НЕузнанное значение repeat_freq не подставляется дефолтом и не
#   угадывается — такая подписка исключается из суммы и считается отдельным
#   счётчиком (unrecognized_count), как и "±N" операций без курса в других
#   местах этого файла — пробел показывается честно, а не молчит.
# - `pc_amount_avg` — у Bills, как и у транзакций/счетов (см.
#   currency-rates-plan.md, «ЗАМЕРЕНО 2026-08-18»), Firefly сам отдаёт
#   готовую сумму в основной валюте — своего пересчёта писать не пришлось.
BILL_PERIODS_PER_YEAR = {
    "weekly":    52,
    "monthly":   12,
    "quarterly": 4,
    "half-year": 2,
    "yearly":    1,
}


def get_bills_annual_summary(top_n: int = 8) -> dict:
    """Годовая стоимость подписок (пункт I-3, viewer-widget-charts-plan.md,
    «Подписки — годовая стоимость»): сумма платежа (в основной валюте,
    `pc_amount_avg`) × число списаний в год, поделённое на (skip + 1) —
    `skip` пропускает N периодов между списаниями, множитель уменьшается
    во столько же раз.

    Отдельный запрос к Firefly, не переиспользует `get_bills()` — та отдаёт
    другую форму (id/next_date/last_paid для списка ближайших платежей) и
    уже проверена и используется живым экраном; проще и безопаснее не
    трогать её, а взять для расчёта только нужные поля отдельно.

    Возвращает {"total": float, "items": [...], "unrecognized_count": int}.
    `items` — не больше `top_n` самых дорогих подписок по отдельности
    ({"name","amount","currency":"EUR","isOther":False}), и, если подписок
    больше, одна строка "прочие: N" с их суммой (isOther=True) — та же форма,
    что уже понимает `drawBar()` на фронтенде. `unrecognized_count` — сколько
    активных подписок исключено из total из-за неузнанного repeat_freq.
    """
    today = datetime.date.today()
    window_end = (today + datetime.timedelta(days=400)).isoformat()
    try:
        r = req_lib.get(
            f"{FIREFLY_URL}/api/v1/bills",
            headers=_HEADERS,
            params={"start": today.isoformat(), "end": window_end, "limit": 100},
            timeout=8,
        )
        if not r.ok:
            return {"total": 0.0, "items": [], "unrecognized_count": 0}
        rows = []
        unrecognized = 0
        for item in r.json().get("data", []):
            attr = item.get("attributes", {})
            if not attr.get("active", True):
                continue
            base_periods = BILL_PERIODS_PER_YEAR.get(attr.get("repeat_freq"))
            if base_periods is None:
                unrecognized += 1
                continue
            try:
                skip = int(attr.get("skip") or 0)
            except (TypeError, ValueError):
                skip = 0
            try:
                pc_avg = float(attr.get("pc_amount_avg", 0) or 0)
            except (TypeError, ValueError):
                pc_avg = 0.0
            annual = pc_avg * base_periods / (skip + 1)
            if annual <= 0:
                continue
            rows.append({"name": attr.get("name", ""), "amount": round(annual, 2)})
        rows.sort(key=lambda b: -b["amount"])
        top, rest = rows[:top_n], rows[top_n:]
        items = [
            {"name": b["name"], "amount": b["amount"], "currency": "EUR", "isOther": False}
            for b in top
        ]
        if rest:
            items.append({
                "name":     f"прочие: {len(rest)}",
                "amount":   round(sum(b["amount"] for b in rest), 2),
                "currency": "EUR",
                "isOther":  True,
            })
        return {
            "total": round(sum(b["amount"] for b in rows), 2),
            "items": items,
            "unrecognized_count": unrecognized,
        }
    except Exception:
        return {"total": 0.0, "items": [], "unrecognized_count": 0}


def get_uncategorized_expenses() -> list[dict]:
    """Расходы (withdrawal) без категории — 'выпадают из разбивки на Расходах'
    (пункт E, v1, viewer-attention-plan.md). План допускал не пагинировать
    (136 записей на момент написания), но 2026-08-20 их уже 156 и дальше
    будет больше — постранично, с защитным потолком страниц, а не одним
    limit'ом: тихая обрезка результата хуже явного предела.

    Форма полей — та же, что в `get_transactions_page()` (id/date/amount/
    currency/category/description/source/destination/tags), НЕ укороченная —
    2026-08-20 сюда добавилась возможность тапнуть проблему и сразу назначить
    категорию, а для этого фронтенду нужен объект, пригодный для
    `openEditModal(tx)` без похода за недостающими полями."""
    result = []
    try:
        page = 1
        while page <= 20:  # 20×50 = 1000 расходов; не реальный лимит на сегодня, страховка от зацикливания
            r = req_lib.get(
                f"{FIREFLY_URL}/api/v1/transactions",
                params={"type": "withdrawal", "page": page, "limit": 50},
                headers=_HEADERS, timeout=8,
            )
            if not r.ok:
                break
            payload = r.json()
            data = payload.get("data", [])
            if not data:
                break
            for item in data:
                tx = item["attributes"]["transactions"][0]
                if not tx.get("category_name"):
                    tags = tx.get("tags") or []
                    if not isinstance(tags, list):
                        tags = []
                    result.append({
                        "id":          item["id"],
                        "date":        tx.get("date", "")[:10],
                        "amount":      abs(float(tx.get("amount", 0))),
                        "currency":    tx.get("currency_symbol") or "€",
                        "category":    "",  # по определению пусто — это и есть проблема
                        "description": tx.get("description", ""),
                        "source":      tx.get("source_name", ""),
                        "destination": tx.get("destination_name", ""),
                        "tags":        tags,
                    })
            total_pages = payload.get("meta", {}).get("pagination", {}).get("total_pages", 1)
            if page >= total_pages:
                break
            page += 1
    except Exception:
        pass
    return result


def get_accounts_missing_reconciliation() -> list[str]:
    """Свои asset-счета БЕЗ парного счёта выверки (пункт E, v1). Источник
    правды — НЕ имя счёта выверки (`«<счёт> сверка (<валюта>)»`, как в
    исходном тексте плана): такое сопоставление ломается при переименовании
    родительского счёта (см. viewer-decisions.md, риск при переименовании
    Revolut-счетов для M — заглушка остаётся под старым именем). Источник
    правды — сам факт транзакции type=reconciliation: Firefly создаёт счёт
    выверки ТОЛЬКО в момент первого настоящего reconcile-с-разницей (нулевая
    разница заглушку не создаёт, см. firefly-api-gotchas.md), значит участие
    asset-счёта в такой транзакции — единственный надёжный сигнал «сверка
    была». Проверено вживую curl'ом 2026-08-20: в ответе есть буквально
    `source_type`/`destination_type` со значениями 'Asset account'/
    'Reconciliation account' — asset-нога бывает и source, и destination в
    зависимости от знака разницы, проверять обе стороны обязательно."""
    try:
        acc_r = req_lib.get(
            f"{FIREFLY_URL}/api/v1/accounts",
            params={"type": "asset"}, headers=_HEADERS, timeout=5,
        )
        if not acc_r.ok:
            return []
        assets = {a["id"]: a["attributes"]["name"] for a in acc_r.json().get("data", [])}

        reconciled_ids = set()
        page = 1
        while page <= 20:
            tx_r = req_lib.get(
                f"{FIREFLY_URL}/api/v1/transactions",
                params={"type": "reconciliation", "page": page, "limit": 50},
                headers=_HEADERS, timeout=8,
            )
            if not tx_r.ok:
                break
            payload = tx_r.json()
            data = payload.get("data", [])
            if not data:
                break
            for item in data:
                tx = item["attributes"]["transactions"][0]
                if tx.get("source_type") == "Asset account":
                    reconciled_ids.add(tx.get("source_id"))
                if tx.get("destination_type") == "Asset account":
                    reconciled_ids.add(tx.get("destination_id"))
            total_pages = payload.get("meta", {}).get("pagination", {}).get("total_pages", 1)
            if page >= total_pages:
                break
            page += 1

        return [name for aid, name in assets.items() if aid not in reconciled_ids]
    except Exception:
        return []


def get_attention(lang: str = "ru") -> dict:
    """Пункт E (viewer-attention-plan.md) — изначально ровно две проверки
    уровня «требует действия»: расход без категории, счёт без сверки. Обе
    идут в count (счётчик-бейдж на вкладке).

    Добавлено 2026-08-20 (по следам I-2, viewer-widget-charts-plan.md: «это
    же одна из проверок вкладки Внимание») — уровень «к сведению»
    (`severity: "info"`): копилка, где накоплено больше цели. В v1 (E) этого
    не было — данных (`over`) тогда ещё не существовало, get_piggy_banks()
    не считал это поле. `count` по-прежнему считает ТОЛЬКО `action` —
    «к сведению» не должно раздувать бейдж-число тем же весом, что реальная
    проблема: копилка сверх цели — не ошибка учёта, а нейтральный, скорее
    приятный факт, который просто стоит заметить.

    `action` в каждом item — зарезервировано под 2а (кнопка «Оплатить» на
    подписке из плана), в v1 всегда null, отдельного экрана-действия по нему
    нет.

    `tx` — добавлено 2026-08-20 по прямой просьбе Макса: тап по «расход без
    категории» должен сразу давать назначить категорию, не просто показывать
    проблему текстом.

    `account` (2026-08-23, снова прямая просьба Макса: «при нажатии на них
    должны давать чёткую рекомендацию что сделать») — у «счёт без сверки»
    самого действия через эту вкладку по-прежнему нет: сверка делается в
    самом Firefly, а не здесь (см. viewer-decisions.md, «ДЕЛА МАКСА») — этого
    решения не отменяли. Изменилось другое: раньше тап вообще ничего не
    делал (строка была не кликабельна, разбираться, что делать, предлагалось
    самому). Теперь тап открывает короткую подсказку с ИМЕНЕМ конкретного
    счёта и понятным следующим шагом ("откройте Firefly → этот счёт →
    Reconcile → внесите баланс по факту") — не решает проблему за Макса
    (не может — вне API), но хотя бы прямо говорит, что делать, вместо того
    чтобы Макс сам вспоминал. `tx` для этого пункта по-прежнему всегда null.
    У копилок сверх цели действия через эту вкладку по-прежнему нет — поднять
    цель или снять лишнее делается в самом Firefly, этот пункт просьба Макса
    не затрагивала.

    K-2 (2026-08-23), два новых пункта, ПЕРВОЕ реальное использование поля
    `action` (до сих пор всегда `null`):
    - `revolut_pending_review` — есть результат анализа выписки, ждёт
      решения (K-1.75). `severity: "action"` — это НЕ факт к сведению, а
      требует решения человека (посмотреть и отметить галочками), поэтому
      считается в бейдже. Несёт весь объект просмотра целиком в поле
      `review` (`get_revolut_pending_review()` как есть) — экрану просмотра
      (K-3) не нужен отдельный запрос за деталями.
    - `revolut_batch` — последняя сверка записана, можно откатить одной
      кнопкой (K-1.5). `severity: "info"` — сам факт записи не проблема
      учёта, а не раздувает счётчик действий тем же весом, что реальная
      проблема (тот же принцип, что у копилки сверх цели).

    41-2 (2026-08-24), три новых пункта — подписки (`get_subscription_
    issues()`): `subscription_due` (к оплате, ≤7 дней), `subscription_
    missed` (пропущена — давность последнего РЕАЛЬНО привязанного `bill_id`
    платежа превысила период подписки), `subscription_unpaid` (ни одного
    привязанного платежа вообще). Все три — `severity: "action"` (план,
    таблица «Требует действия»). `action` пока `null` — кнопка «Оплатить»
    из строки проблемы (41-3) ещё не сделана, `bill_id` уже несётся в item
    заранее, чтобы её не пришлось потом добавлять отдельным полем."""
    items = []

    for exp in get_uncategorized_expenses():
        place = exp["destination"] or ("(no place)" if lang == "en" else "(без места)")
        items.append({
            "kind":     "uncategorized_expense",
            "severity": "action",
            "title":    tr("Расход без категории", lang),
            "detail":   f'{exp["date"]} · {place} · {exp["amount"]:.2f} {exp["currency"]}',
            "action":   None,
            "tx":       exp,
        })

    for name in get_accounts_missing_reconciliation():
        items.append({
            "kind":     "missing_reconciliation",
            "severity": "action",
            "title":    tr("Счёт без сверки", lang),
            "detail":   (f'“{name}” — balance correction won’t work for it' if lang == "en"
                         else f'«{name}» — корректировка по нему не сработает'),
            "action":   None,
            "tx":       None,
            "account":  name,
        })

    for sub in get_subscription_issues():
        name = sub["name"]
        if sub["kind"] == "subscription_due":
            n = sub["days_left"]
            # Полное правило склонения (не тот упрощённый вариант, что уже
            # есть у revolut_pending_review чуть выше по этому же файлу —
            # там особый случай только n==1, здесь n%10==1 при n%100!=11:
            # 21 день, 31 день и т.п. тоже должны звучать правильно).
            if n % 10 == 1 and n % 100 != 11:
                word = "день"
            elif 2 <= n % 10 <= 4 and not (12 <= n % 100 <= 14):
                word = "дня"
            else:
                word = "дней"
            if lang == "en":
                detail = f'“{name}” — expected in {n} day{"" if n == 1 else "s"} · {sub["amount"]:.2f} {sub["currency"]}'
            else:
                detail = f'«{name}» — ожидается через {n} {word} · {sub["amount"]:.2f} {sub["currency"]}'
            title = tr("Подписка к оплате", lang)
        elif sub["kind"] == "subscription_missed":
            title = tr("Подписка пропущена", lang)
            detail = (f'“{name}” — no payment found since {sub["last_paid"]}' if lang == "en"
                      else f'«{name}» — платёж не найден с {sub["last_paid"]}')
        else:  # subscription_unpaid
            title = tr("Подписка без платежей", lang)
            detail = (f'“{name}” — no payment linked yet' if lang == "en"
                      else f'«{name}» — ни один платёж ещё не привязан')
        items.append({
            "kind":     sub["kind"],
            "severity": "action",
            "title":    title,
            "detail":   detail,
            # "Оплатить" из строки проблемы — следующий шаг (41-3, ещё не
            # сделан): пока эта проверка только СООБЩАЕТ, действия нет,
            # тот же порядок, что уже был у uncategorized_expense/
            # missing_reconciliation до появления соответствующей кнопки.
            "action":   None,
            "tx":       None,
            "bill_id":  sub["bill_id"],
        })

    for p in get_piggy_banks():
        if p.get("over"):
            over_amt = round(p["current"] - p["target"], 2)
            items.append({
                "kind":     "piggy_over_target",
                "severity": "info",
                "title":    tr("Копилка сверх цели", lang),
                "detail":   (f'“{p["name"]}” — {over_amt:.2f} {p["currency"]} above target' if lang == "en"
                             else f'«{p["name"]}» — накоплено больше на {over_amt:.2f} {p["currency"]}'),
                "action":   None,
                "tx":       None,
            })

    pending_review = get_revolut_pending_review()
    if pending_review is not None:
        n = len(pending_review["rows"])
        word = "операция" if n == 1 else ("операции" if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14 else "операций")
        items.append({
            "kind":     "revolut_pending_review",
            "severity": "action",
            "title":    tr("Сверка Revolut: есть что посмотреть", lang),
            "detail":   (f'“{pending_review["account"]}” — {n} transaction{"" if n == 1 else "s"} to review' if lang == "en"
                         else f'«{pending_review["account"]}» — {n} {word} на проверку'),
            "action":   "revolut_review",
            "tx":       None,
            "review":   pending_review,
        })

    revolut_batch = _read_revolut_batch()
    if revolut_batch:
        items.append({
            "kind":     "revolut_batch",
            "severity": "info",
            "title":    tr("Сверка Revolut записана", lang),
            "detail":   (f'“{revolut_batch.get("account", "")}” — {revolut_batch.get("count", 0)} items, can be undone' if lang == "en"
                         else f'«{revolut_batch.get("account", "")}» — {revolut_batch.get("count", 0)} шт., можно отменить'),
            "action":   "revolut_undo",
            "tx":       None,
        })

    count = sum(1 for it in items if it["severity"] == "action")
    return {"count": count, "items": items}


def get_transactions_page(query: str, page: int, limit: int = 30) -> list[dict]:
    """Лента операций (последние, либо отфильтрованные поиском Firefly).
    Без query — обычный список /api/v1/transactions (все типы, по убыванию даты).
    С query — полнотекстовый поиск /api/v1/search/transactions (синтаксис Firefly:
    category:, date:, amount: и т.д. — см. docs.firefly-iii.org/.../search/).
    Возвращает [{date, type, amount, currency, currency_code, eur_amount,
    category, description, source, destination, tags, notes,
    foreign_amount, foreign_currency_code}].

    `foreign_amount`/`foreign_currency_code` (2026-08-24, фикс разновалютных
    переводов) — заполнены только у transfer МЕЖДУ счетами разной валюты
    (см. post_transfer()/update_transfer()); у остальных операций и у
    одновалютных переводов оба None. Нужны фронтенду ленты «Операции» для
    формы правки суммы перевода (двойной ввод, тот же принцип, что и при
    создании) без лишнего запроса за деталями транзакции.

    `currency_code`/`eur_amount` ДОБАВЛЕНЫ 2026-08-21 по прямой просьбе Макса,
    взамен убранного переключателя Исходная/Основная на экране «Баланс»
    (см. _get_flow_by_category): раз агрегаты теперь всегда в EUR без
    альтернативы, единственное место, где нативная (не сконвертированная)
    сумма операции всё ещё нужна — это лента ОТДЕЛЬНЫХ операций, где сама
    операция и так уже показывает свою настоящую сумму в своей валюте, и
    полезно добавить лишь EUR-эквивалент СПРАВОЧНО, только когда валюта
    операции не EUR.

    `eur_amount` СЧИТАЕТСЯ ЧЕРЕЗ `eur_amount_on_date()`, НЕ через pc_amount
    — тем же днём Макс заметил, что pc_amount даёт курс "на сегодня", а не
    на дату самой операции (см. пояснение у RATES_CSV_PATH выше), и попросил
    для ЭТОЙ конкретной ленты именно точный курс на день покупки. Явно
    решено не расширять на «Баланс»/категории/бюджеты/доходы — там
    pc_amount оставлен как есть. None — если для валюты вообще нет курса на
    rates.csv не позже даты операции (файла ещё нет на машине, либо валюта
    появилась в rates.csv позже) — фронтенд в этом случае просто не
    показывает вторую строку, не подставляет ноль и не врёт точностью.
    """
    try:
        if query:
            url = f"{FIREFLY_URL}/api/v1/search/transactions"
            params = {"query": query, "page": page, "limit": limit}
        else:
            url = f"{FIREFLY_URL}/api/v1/transactions"
            params = {"type": "withdrawal,deposit,transfer", "page": page, "limit": limit}
        r = req_lib.get(url, headers=_HEADERS, params=params, timeout=8)
        if r.ok:
            result = []
            for item in r.json().get("data", []):
                tx = item["attributes"]["transactions"][0]
                tags = tx.get("tags") or []
                if not isinstance(tags, list):
                    tags = []
                cur_code = tx.get("currency_code") or "EUR"
                tx_date = tx.get("date", "")[:10]
                if cur_code == "EUR":
                    eur_amount = None  # уже в EUR, вторая строка не нужна
                else:
                    orig_amt = abs(float(tx.get("amount", 0) or 0))
                    eur_amount = eur_amount_on_date(orig_amt, cur_code, tx_date)
                result.append({
                    "id":            item["id"],
                    "date":          tx_date,
                    "type":          tx.get("type", "withdrawal"),
                    "amount":        abs(float(tx.get("amount", 0))),
                    "currency":      tx.get("currency_symbol") or "€",
                    "currency_code": cur_code,
                    "eur_amount":    round(eur_amount, 2) if eur_amount is not None else None,
                    "category":      tx.get("category_name") or "",
                    "description":   tx.get("description", ""),
                    "source":        tx.get("source_name", ""),
                    "destination":   tx.get("destination_name", ""),
                    "tags":          tags,
                    "notes":         tx.get("notes") or "",
                    "foreign_amount": (
                        float(tx["foreign_amount"])
                        if tx.get("foreign_amount") not in (None, "") else None
                    ),
                    "foreign_currency_code": tx.get("foreign_currency_code"),
                })
            return result
    except Exception:
        pass
    return []


# ── Сервер ─────────────────────────────────────────────────────────────────--

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass  # не логируем

    # — helpers —
    def _client_ip(self) -> str:
        return self.client_address[0] if self.client_address else "?"

    def _cookie_token(self) -> str | None:
        raw = self.headers.get("Cookie")
        if not raw:
            return None
        try:
            c = http_cookies.SimpleCookie(raw)
        except Exception:
            return None
        morsel = c.get("sid")
        return morsel.value if morsel else None

    def _lang(self) -> str:
        return lang_from_cookie(self.headers.get("Cookie"))

    def _is_authed(self) -> bool:
        return session_valid(self._cookie_token())

    def _current_user(self) -> str | None:
        return session_user(self._cookie_token())

    def _send(self, code, content_type, body: bytes, extra_headers=None):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if extra_headers:
            for k, v in extra_headers:
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _login_page(self, err: str = "", code: int = 200):
        # U: кнопки выбора "кто ты" собираются на сервере из viewer-users.json
        # — не хардкод "Макс"/"Аня" в шаблоне, список читается по факту (тот
        # же принцип, что get_currencies для валют счёта — не дублировать
        # источник истины). Экранируем имя как HTML-атрибут и как текст —
        # обоих случаях один и тот же escape (текст без разметки — этого
        # достаточно, не нужен отдельный экранинг для содержимого тега).
        buttons = "".join(
            '<button type="button" class="user-btn" data-name="%s" '
            'onclick="selectLoginUser(this)">%s</button>'
            % (_html_attr_escape(n), _html_attr_escape(n))
            for n in known_user_names()
        )
        lang = self._lang()
        html = (localize_page(login_html(), lang).replace("__ERR__", _html_attr_escape(tr(err, lang)) if err else "")
                            .replace("__USER_BUTTONS__", buttons)
                           .replace("__THEME_ATTRS__", theme_attrs_html())
                           .replace("__THEME_COLOR__", theme_color_hex()))
        self._send(code, "text/html; charset=utf-8", html.encode("utf-8"))

    # — GET —
    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path in ("/", "/balance"):
            if self._is_authed():
                user = self._current_user() or ""
                html = (localize_page(app_html(), self._lang())
                        .replace("__THEME_ATTRS__", theme_attrs_html(user))
                                  .replace("__THEME_COLOR__", theme_color_hex(user))
                                  .replace("__USER__", _html_attr_escape(user)))
                self._send(200, "text/html; charset=utf-8", html.encode("utf-8"))
            else:
                self._login_page()

        elif path == "/logout":
            drop_session(self._cookie_token())
            expire = ("Set-Cookie", "sid=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict")
            self._send(302, "text/html; charset=utf-8", b"", [expire, ("Location", "/")])

        # Манифест и иконка — без авторизации: iOS/Android запрашивают их ещё
        # до входа, чтобы показать иконку при «Добавить на экран Домой».
        # Внутри — только название приложения и картинка, никаких данных.
        elif path == "/manifest.json":
            # _send() всегда шлёт Cache-Control: no-store (общий privacy-дефолт
            # для всего сервиса) — для статичной иконки это не страшно, просто
            # означает, что клиент перезапросит её при следующей проверке,
            # а не будет держать своё правило кеширования поверх.
            self._send(200, "application/manifest+json", get_manifest_json(self._lang()))

        elif path == "/icon-192.png":
            self._send(200, "image/png", ICON_192)

        elif path == "/icon-512.png":
            self._send(200, "image/png", ICON_512)

        elif path == "/sw.js":
            self._send(200, "application/javascript", SW_JS)

        # X, 2026-08-23, по прямой просьбе Макса: кнопка на экране входа
        # добавляет расход БЕЗ входа вообще — значит категории и счета для
        # её выпадающих списков тоже должны быть видны без авторизации.
        # Осознанно урезано до безопасного минимума: только имена (без
        # балансов/валют/ролей — это уже финансовые данные, им тут не
        # место), и только несберегательные счета (get_quick_add_accounts,
        # тот же фильтр, что и у формы расхода внутри приложения).
        elif path == "/api/preauth-expense-categories":
            body = json.dumps(get_categories()).encode()
            self._send(200, "application/json", body)

        elif path == "/api/preauth-expense-accounts":
            body = json.dumps(get_quick_add_accounts()).encode()
            self._send(200, "application/json", body)

        elif path == "/api/accounts":
            if not self._is_authed():
                self._send(401, "application/json", b'{"error":"unauthorized"}')
                return
            # "pin_required" (2026-08-23, PIN-«льготное окно», см. то же поле
            # у /api/transactions) — переименование счёта пропускает
            # confirm_pin, если PIN уже вводился в этой сессии меньше часа
            # назад; счетов без такого исключения (свежих, как у транзакций)
            # тут нет — только грейс-период.
            grace = session_pin_grace_active(self._cookie_token())
            accounts = get_accounts()
            for a in accounts:
                a["pin_required"] = not grace
            body = json.dumps(accounts).encode()
            self._send(200, "application/json", body)

        elif path == "/api/accounts-visibility":
            if not self._is_authed():
                self._send(401, "application/json", b'{"error":"unauthorized"}')
                return
            user = self._current_user() or ""
            body = json.dumps({"hidden": get_hidden_accounts(user)}).encode()
            self._send(200, "application/json", body)

        elif path == "/api/account-empty":
            # 2026-08-23, по прямой просьбе Макса: кнопка "Удалить" в меню
            # счёта не должна даже появляться, если у счёта есть операции —
            # раньше решали по балансу (без похода в сеть), но баланс и
            # операции не одно и то же (см. viewer-decisions.md); Макс явно
            # предпочёл точность лишнему запросу. count == -1 (ошибка сети,
            # не смогли проверить) трактуется как "не пусто" — безопасный
            # отказ, та же логика, что и в delete_account().
            if not self._is_authed():
                self._send(401, "application/json", b'{"error":"unauthorized"}')
                return
            qs = parse_qs(parsed.query)
            account_id = (qs.get("id", [""])[0]).strip()
            if not account_id:
                self._send(400, "application/json", b'{"error":"bad_request"}')
                return
            count = account_transaction_count(account_id)
            body = json.dumps({"empty": count == 0}).encode()
            self._send(200, "application/json", body)

        elif path == "/api/accounts-deletable":
            # 2026-08-23, по прямой просьбе Макса: пикер «Удалить счёт» в
            # настройках должен показывать только то, что реально можно
            # удалить (созданные случайно, без баланса и операций) — не
            # весь список счетов с последующим отказом после выбора.
            if not self._is_authed():
                self._send(401, "application/json", b'{"error":"unauthorized"}')
                return
            body = json.dumps(get_deletable_accounts()).encode()
            self._send(200, "application/json", body)

        elif path == "/api/currencies":
            # Список валют для <select> в форме нового счёта (2026-08-23).
            if not self._is_authed():
                self._send(401, "application/json", b'{"error":"unauthorized"}')
                return
            body = json.dumps(get_currencies()).encode()
            self._send(200, "application/json", body)

        elif path == "/api/revenue-accounts":
            # Подсказки для поля "Источник" в форме дохода (пункт P).
            if not self._is_authed():
                self._send(401, "application/json", b'{"error":"unauthorized"}')
                return
            body = json.dumps(get_revenue_accounts()).encode()
            self._send(200, "application/json", body)

        elif path == "/api/categories":
            if not self._is_authed():
                self._send(401, "application/json", b'{"error":"unauthorized"}')
                return
            qs = parse_qs(parsed.query)
            want_all = (qs.get("all", ["0"])[0] == "1")
            body = json.dumps(get_categories(include_excluded=want_all)).encode()
            self._send(200, "application/json", body)

        elif path == "/api/attention":
            if not self._is_authed():
                self._send(401, "application/json", b'{"error":"unauthorized"}')
                return
            body = json.dumps(get_attention(self._lang())).encode()
            self._send(200, "application/json", body)

        elif path == "/api/revolut-accounts":
            # K-2, 2026-08-23: пикер счёта для сверки — только СВОИ счета
            # Revolut Макса, годные для сверки (_revolut_accounts_by_currency),
            # не весь список счетов.
            if not self._is_authed():
                self._send(401, "application/json", b'{"error":"unauthorized"}')
                return
            body = json.dumps(get_revolut_max_accounts()).encode()
            self._send(200, "application/json", body)

        elif path == "/api/spending":
            if not self._is_authed():
                self._send(401, "application/json", b'{"error":"unauthorized"}')
                return
            qs = parse_qs(parsed.query)
            start = (qs.get("start", [""])[0]).strip()
            end   = (qs.get("end",   [""])[0]).strip()
            if not start or not end:
                self._send(400, "application/json",
                           b'{"error":"missing start or end param"}')
                return
            body = json.dumps(get_spending_by_category(start, end)).encode()
            self._send(200, "application/json", body)

        elif path == "/api/income":
            if not self._is_authed():
                self._send(401, "application/json", b'{"error":"unauthorized"}')
                return
            qs = parse_qs(parsed.query)
            start = (qs.get("start", [""])[0]).strip()
            end   = (qs.get("end",   [""])[0]).strip()
            if not start or not end:
                self._send(400, "application/json",
                           b'{"error":"missing start or end param"}')
                return
            body = json.dumps(get_income_by_source(start, end)).encode()
            self._send(200, "application/json", body)

        elif path == "/api/category_transactions":
            if not self._is_authed():
                self._send(401, "application/json", b'{"error":"unauthorized"}')
                return
            qs     = parse_qs(parsed.query)
            cat_id = (qs.get("cat_id", [""])[0]).strip()
            start  = (qs.get("start",  [""])[0]).strip()
            end    = (qs.get("end",    [""])[0]).strip()
            try:
                limit = int(qs.get("limit", ["3"])[0])
            except (ValueError, IndexError):
                limit = 3
            ttype = (qs.get("type", ["withdrawal"])[0]).strip()
            if ttype not in ("withdrawal", "deposit"):
                ttype = "withdrawal"  # не передаём в Firefly значения, которые сами не задавали
            if not cat_id or not start or not end:
                self._send(400, "application/json", b'{"error":"missing params"}')
                return
            body = json.dumps(get_category_transactions(cat_id, start, end, limit, ttype)).encode()
            self._send(200, "application/json", body)

        elif path == "/api/category_places":
            if not self._is_authed():
                self._send(401, "application/json", b'{"error":"unauthorized"}')
                return
            qs     = parse_qs(parsed.query)
            cat_id = (qs.get("cat_id", [""])[0]).strip()
            start  = (qs.get("start",  [""])[0]).strip()
            end    = (qs.get("end",    [""])[0]).strip()
            if not cat_id or not start or not end:
                self._send(400, "application/json", b'{"error":"missing params"}')
                return
            body = json.dumps(get_category_destinations(cat_id, start, end)).encode()
            self._send(200, "application/json", body)

        elif path == "/api/budgets":
            if not self._is_authed():
                self._send(401, "application/json", b'{"error":"unauthorized"}')
                return
            body = json.dumps(get_budgets_progress()).encode()
            self._send(200, "application/json", body)

        elif path == "/api/budget-burndown":
            if not self._is_authed():
                self._send(401, "application/json", b'{"error":"unauthorized"}')
                return
            qs = parse_qs(parsed.query)
            bid = qs.get("id", [""])[0]
            currency = qs.get("currency", [""])[0]
            start = qs.get("start", [""])[0]
            end = qs.get("end", [""])[0]
            if not (bid and currency and start and end):
                self._send(400, "application/json", b'{"error":"missing params"}')
                return
            body = json.dumps(get_budget_burndown(bid, currency, start, end)).encode()
            self._send(200, "application/json", body)

        elif path == "/api/piggybanks":
            if not self._is_authed():
                self._send(401, "application/json", b'{"error":"unauthorized"}')
                return
            body = json.dumps(get_piggy_banks()).encode()
            self._send(200, "application/json", body)

        elif path == "/api/bills":
            if not self._is_authed():
                self._send(401, "application/json", b'{"error":"unauthorized"}')
                return
            body = json.dumps(get_bills()).encode()
            self._send(200, "application/json", body)

        elif path == "/api/bills-annual":
            if not self._is_authed():
                self._send(401, "application/json", b'{"error":"unauthorized"}')
                return
            # top_n — 2026-08-23, H2.5: монохромная тема ограничена пятью
            # секторами (своя палитра, MONO_MAX_SLOTS), не восемью — клиент
            # передаёт актуальный потолок, чтобы сервер бакетировал "прочие"
            # под тот же предел, а не молча отдавал 8 цветных элементов,
            # которые в монохроме нечем раскрасить по отдельности.
            qs = parse_qs(parsed.query)
            try:
                top_n = int(qs.get("top_n", ["8"])[0])
            except ValueError:
                top_n = 8
            top_n = max(1, min(top_n, 8))
            body = json.dumps(get_bills_annual_summary(top_n=top_n)).encode()
            self._send(200, "application/json", body)

        elif path == "/api/transactions":
            if not self._is_authed():
                self._send(401, "application/json", b'{"error":"unauthorized"}')
                return
            qs = parse_qs(parsed.query)
            q  = (qs.get("q", [""])[0]).strip()
            try:
                page = max(1, int(qs.get("page", ["1"])[0]))
            except (ValueError, IndexError):
                page = 1
            token = self._cookie_token()
            grace = session_pin_grace_active(token)
            txs = get_transactions_page(q, page)
            for tx in txs:
                # "fresh" — своя запись этой же сессии (пункт G): именно эта
                # запись создана в этой сессии. "pin_required" (2026-08-23,
                # PIN-«льготное окно») — то, что фронтенду реально нужно для
                # решения "прятать поле PIN или нет": ложь, если запись
                # свежая ИЛИ PIN уже вводился в этой сессии меньше часа
                # назад. Оба поля — только справочные для UI, реальная
                # проверка всегда на сервере при PUT/DELETE.
                fresh = session_has_fresh_id(token, tx["id"])
                tx["fresh"] = fresh
                tx["pin_required"] = not (fresh or grace)
            body = json.dumps(txs).encode()
            self._send(200, "application/json", body)

        else:
            self._send(404, "text/plain", b"not found")

    # — POST —
    def do_POST(self):
        if self.path == "/login":
            self._handle_login()
        elif self.path == "/api/preauth-expense":
            self._handle_preauth_expense()
        elif self.path == "/api/transaction":
            self._handle_add_transaction()
        elif self.path == "/api/income":
            self._handle_add_income()
        elif self.path == "/api/transfer":
            self._handle_add_transfer()
        elif self.path == "/api/prefs":
            self._handle_set_prefs()
        elif self.path == "/api/accounts-visibility":
            self._handle_set_accounts_visibility()
        elif self.path == "/api/account":
            self._handle_add_account()
        elif self.path == "/api/change_pin":
            self._handle_change_pin()
        elif self.path == "/api/revolut/analyze":
            self._handle_revolut_analyze()
        elif self.path == "/api/revolut/confirm":
            self._handle_revolut_confirm()
        elif self.path == "/api/revolut/dismiss":
            self._handle_revolut_dismiss()
        elif self.path == "/api/revolut/undo":
            self._handle_revolut_undo()
        else:
            self._send(404, "text/plain", b"not found")

    def _handle_set_prefs(self):
        """Смена темы оформления. Требует сессию, но не повторный PIN — это
        не денежная операция, риска в подборе настройки нет. 2026-08-23:
        тема — per-user (см. get_prefs/save_prefs), сохраняется под личностью
        ТЕКУЩЕЙ сессии, не общим ключом — иначе Макс снова поменяет тему Ане."""
        if not self._is_authed():
            self._send(401, "application/json", b'{"error":"unauthorized"}')
            return
        user = self._current_user() or ""
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length).decode("utf-8", "replace") if length else ""
        try:
            data = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            self._send(400, "application/json", b'{"error":"bad_json"}')
            return
        theme = data.get("theme")
        mode = data.get("mode")
        try:
            saved = save_prefs(user, theme, mode)
        except ValueError:
            self._send(400, "application/json", b'{"error":"invalid_theme_or_mode"}')
            return
        self._send(200, "application/json", json.dumps({"ok": True, **saved}).encode())

    def _handle_set_accounts_visibility(self):
        """Список скрытых счетов на вкладке «Счета» — своя личность, не
        общий PIN: тот же уровень чувствительности, что тема (не денежная
        операция), повторный PIN не нужен."""
        if not self._is_authed():
            self._send(401, "application/json", b'{"error":"unauthorized"}')
            return
        user = self._current_user() or ""
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length).decode("utf-8", "replace") if length else ""
        try:
            data = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            self._send(400, "application/json", b'{"error":"bad_json"}')
            return
        hidden = data.get("hidden")
        if not isinstance(hidden, list):
            self._send(400, "application/json", b'{"error":"hidden_must_be_list"}')
            return
        saved = set_hidden_accounts(user, hidden)
        self._send(200, "application/json", json.dumps({"ok": True, "hidden": saved}).encode())

    def _handle_login(self):
        ip = self._client_ip()
        wait = rate_blocked(ip)
        if wait:
            self._login_page(f"Too many attempts. Wait {wait} s." if self._lang() == "en"
                                 else f"Слишком много попыток. Подождите {wait} с.", 429)
            return

        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length).decode("utf-8", "replace") if length else ""
        fields = parse_qs(raw)
        pin = (fields.get("pin", [""])[0]).strip()
        name = (fields.get("name", [""])[0]).strip()

        # U (решено 2026-08-23, viewer-decisions.md, по прямой просьбе
        # Макса): экран входа теперь СНАЧАЛА спрашивает, кто входит — PIN
        # проверяется СТРОГО против выбранного имени (verify_user_pin), не
        # перебором всех пользователей (был identify_pin до этого пункта).
        # Не выбрали, кто ты — сразу назад на форму, это не попытка входа
        # (rate-limit не трогаем, ошибку не той же фразой, что "неверный
        # PIN", чтобы не путать явную недоделанную форму с чужим PIN).
        if not name:
            self._login_page("Выберите, кто вы", 400)
            return

        if pin and verify_user_pin(name, pin):
            note_success(ip)
            token = new_session(name)
            cookie = ("Set-Cookie",
                      f"sid={token}; Path=/; Max-Age={SESSION_TTL}; HttpOnly; SameSite=Strict")
            self._send(302, "text/html; charset=utf-8", b"", [cookie, ("Location", "/")])
        else:
            note_fail(ip)
            self._login_page("Неверный PIN", 401)

    def _handle_change_pin(self):
        """Смена своего PIN — требует ввода текущего, меняет только своего
        пользователя, чужой PIN не трогает ни при каких условиях (решено
        2026-08-18). Неверный текущий PIN считается тем же rate-limit'ом
        по IP, что и вход — тот же барьер против подбора. PIN-«льготное
        окно» здесь НЕ применяется как способ пропустить проверку (смена
        PIN — не редактирование данных, всегда требует текущий PIN), но
        успешный ввод здесь всё равно продлевает окно для будущих правок,
        как и везде, где PIN был успешно введён."""
        if not self._is_authed():
            self._send(401, "application/json", b'{"error":"unauthorized"}')
            return
        user = self._current_user()
        if not user:
            self._send(401, "application/json", b'{"error":"unauthorized"}')
            return

        ip = self._client_ip()
        wait = rate_blocked(ip)
        if wait:
            body = json.dumps({"error": "rate_limited", "wait": wait}).encode()
            self._send(429, "application/json", body)
            return

        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length).decode("utf-8", "replace") if length else ""
        try:
            data = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            self._send(400, "application/json", b'{"error":"bad_json"}')
            return

        current_pin = str(data.get("current_pin", "")).strip()
        new_pin = str(data.get("new_pin", "")).strip()
        if not current_pin or not verify_user_pin(user, current_pin):
            note_fail(ip)
            self._send(401, "application/json", b'{"error":"bad_pin"}')
            return
        note_success(ip)
        session_mark_pin_confirmed(self._cookie_token())

        if not new_pin.isdigit() or len(new_pin) < 4:
            self._send(400, "application/json", b'{"error":"weak_pin"}')
            return

        set_user_pin(user, new_pin)
        # Тот же принцип, что в CLI (set_pin_cli): не отвечаем ok:true просто
        # потому что запись не бросила исключение — перечитываем с диска и
        # подтверждаем, что новый PIN реально проходит проверку.
        if not verify_user_pin(user, new_pin):
            self._send(500, "application/json", b'{"error":"save_failed"}')
            return
        self._send(200, "application/json", json.dumps({"ok": True}).encode())

    def _handle_preauth_expense(self):
        """Быстрая запись расхода С ЭКРАНА ВХОДА — пункт X, 2026-08-23,
        прямая просьба Макса: «быстро добавить трату без того чтобы
        заходить куда-то». НЕ проверяет `_is_authed()` вообще — тут нет ни
        сессии, ни PIN, ни личности пользователя. Это следующий шаг той же
        асимметрии, что уже узаконена в G/P для _handle_add_transaction
        (создание лишней записи почти безвредно и легко откатывается,
        поэтому PIN на СОЗДАНИЕ не нужен, только на правку/удаление) — тут
        убирается уже не PIN (его и так не было на создание), а сама
        необходимость быть залогиненным. Граница защиты — только Tailscale
        (кто вообще может достучаться до этого адреса), тот же барьер, что
        уже был единственной защитой самой страницы логина от посторонних.

        Осознанно НЕ ограничено отдельным rate-limit'ом (в отличие от
        /login) — там лимит защищает СЕКРЕТ (PIN, который можно подбирать),
        здесь угадывать нечего, а испортить можно только созданием мусорных
        расходов, которые любой из двоих сможет удалить, залогинившись
        (как и любую другую ошибочную запись).

        Аккаунт валидируется ПРОТИВ get_quick_add_accounts() (несберегательные
        счета) — не доверяем клиенту, что он прислал именно то имя, что сам
        показал в выпадающем списке; прямой POST мимо формы мог прислать что
        угодно, включая сберегательный счёт, которого в этом списке никогда
        не было."""
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length).decode("utf-8", "replace") if length else ""
        try:
            data = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            self._send(400, "application/json", b'{"error":"bad_request"}')
            return

        try:
            amount = float(data.get("amount"))
        except (TypeError, ValueError):
            amount = 0.0
        category    = str(data.get("category", "")).strip()
        account     = str(data.get("account", "")).strip()
        description = str(data.get("description", "")).strip()

        if amount <= 0 or not category or not account:
            self._send(400, "application/json", b'{"error":"bad_request"}')
            return
        if category in EXCLUDED_EXPENSE_CATEGORIES:
            self._send(400, "application/json", b'{"error":"bad_category"}')
            return
        allowed_accounts = {a["name"] for a in get_quick_add_accounts()}
        if account not in allowed_accounts:
            self._send(400, "application/json", b'{"error":"bad_account"}')
            return

        ok, tx_id = post_expense(amount, category, account, description)
        if ok:
            self._send(200, "application/json", b'{"ok":true}')
        else:
            self._send(502, "application/json", b'{"error":"firefly_error"}')

    def _handle_add_transaction(self):
        """Быстрый расход со страницы счетов ('кнопка плюсик').

        Без повторного PIN — решено 2026-08-18 (viewer-decisions.md, «Модель
        доступа»): создание лишней записи почти безвредно и легко
        откатывается, асимметрия с правкой/удалением держится на этом.
        Раньше здесь требовался confirm_pin — это был старый долг, не
        реализованное вовремя решение, не отдельная правка. Валидной сессии
        достаточно.
        """
        if not self._is_authed():
            self._send(401, "application/json", b'{"error":"unauthorized"}')
            return

        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length).decode("utf-8", "replace") if length else ""
        try:
            data = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            self._send(400, "application/json", b'{"error":"bad_request"}')
            return

        try:
            amount = float(data.get("amount"))
        except (TypeError, ValueError):
            amount = 0.0
        category    = str(data.get("category", "")).strip()
        account     = str(data.get("account", "")).strip()
        description = str(data.get("description", "")).strip()

        if amount <= 0 or not category or not account:
            self._send(400, "application/json", b'{"error":"bad_request"}')
            return
        if category in EXCLUDED_EXPENSE_CATEGORIES:
            self._send(400, "application/json", b'{"error":"bad_category"}')
            return

        ok, tx_id = post_expense(amount, category, account, description)
        if ok:
            session_add_fresh_id(self._cookie_token(), tx_id)
            body = json.dumps({"ok": True, "id": tx_id}).encode()
            self._send(200, "application/json", body)
        else:
            self._send(502, "application/json", b'{"error":"firefly_error"}')

    def _handle_add_income(self):
        """Быстрая запись дохода с кнопки-плюсика (пункт P, 2026-08-21) —
        тот же барьер, что и у расхода: валидная сессия, без повторного PIN
        (та же асимметрия из viewer-decisions.md, «Модель доступа»)."""
        if not self._is_authed():
            self._send(401, "application/json", b'{"error":"unauthorized"}')
            return

        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length).decode("utf-8", "replace") if length else ""
        try:
            data = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            self._send(400, "application/json", b'{"error":"bad_request"}')
            return

        try:
            amount = float(data.get("amount"))
        except (TypeError, ValueError):
            amount = 0.0
        source      = str(data.get("source", "")).strip()
        destination = str(data.get("destination", "")).strip()
        description = str(data.get("description", "")).strip()

        if amount <= 0 or not source or not destination:
            self._send(400, "application/json", b'{"error":"bad_request"}')
            return

        ok, tx_id = post_income(amount, source, destination, description)
        if ok:
            body = json.dumps({"ok": True, "id": tx_id}).encode()
            self._send(200, "application/json", body)
        else:
            self._send(502, "application/json", b'{"error":"firefly_error"}')

    def _handle_add_transfer(self):
        """Быстрая запись перевода между своими счетами с кнопки-плюсика
        (пункт P, 2026-08-21) — тот же барьер, что у расхода/дохода.

        Разновалютные переводы (2026-08-24, прямая жалоба Макса: "перевод с
        одного счета на другой в другую валюту не работает") — ЗАМЕРЕНО
        живым пробником на реальном Firefly: без `foreign_amount` счета
        разной валюты дают 422, перевод не создаётся вовсе. Валюты счетов
        ОПРЕДЕЛЯЮТСЯ ЗДЕСЬ, на сервере, через `get_accounts()` — не
        принимаются от клиента как есть (тот же принцип, что везде в этом
        файле: клиент может думать что угодно про валюту счёта, источник
        истины — Firefly). Если валюты различаются, `foreign_amount` в теле
        запроса ОБЯЗАТЕЛЕН и должен быть положительным числом — это сумма,
        которая ЗАЧИСЛИТСЯ на счёт назначения, в ЕГО валюте; `amount`
        по-прежнему сумма, которая СПИСЫВАЕТСЯ со счёта источника, в его
        валюте (как и было для одновалютного перевода)."""
        if not self._is_authed():
            self._send(401, "application/json", b'{"error":"unauthorized"}')
            return

        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length).decode("utf-8", "replace") if length else ""
        try:
            data = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            self._send(400, "application/json", b'{"error":"bad_request"}')
            return

        try:
            amount = float(data.get("amount"))
        except (TypeError, ValueError):
            amount = 0.0
        from_account = str(data.get("from_account", "")).strip()
        to_account   = str(data.get("to_account", "")).strip()
        description  = str(data.get("description", "")).strip()

        if amount <= 0 or not from_account or not to_account:
            self._send(400, "application/json", b'{"error":"bad_request"}')
            return
        if from_account == to_account:
            self._send(400, "application/json", b'{"error":"same_account"}')
            return

        accounts_by_name = {a["name"]: a for a in get_accounts()}
        src_acc = accounts_by_name.get(from_account)
        dst_acc = accounts_by_name.get(to_account)
        if src_acc is None or dst_acc is None:
            self._send(400, "application/json", b'{"error":"unknown_account"}')
            return

        foreign_amount = None
        foreign_currency_code = None
        if src_acc["currency_code"] != dst_acc["currency_code"]:
            try:
                foreign_amount = float(data.get("foreign_amount"))
            except (TypeError, ValueError):
                foreign_amount = 0.0
            if foreign_amount <= 0:
                self._send(400, "application/json", b'{"error":"bad_foreign_amount"}')
                return
            foreign_currency_code = dst_acc["currency_code"]

        ok, tx_id = post_transfer(amount, from_account, to_account, description,
                                   foreign_amount, foreign_currency_code)
        if ok:
            body = json.dumps({"ok": True, "id": tx_id}).encode()
            self._send(200, "application/json", body)
        else:
            self._send(502, "application/json", b'{"error":"firefly_error"}')

    # — PUT —
    def do_PUT(self):
        parsed = urlparse(self.path)
        path = parsed.path
        tx_prefix = "/api/transaction/"
        acc_prefix = "/api/account/"
        if path.startswith(tx_prefix) and len(path) > len(tx_prefix):
            self._handle_edit_transaction(path[len(tx_prefix):])
        elif path.startswith(acc_prefix) and len(path) > len(acc_prefix):
            self._handle_rename_account(path[len(acc_prefix):])
        else:
            self._send(404, "text/plain", b"not found")

    def _handle_edit_transaction(self, tx_id: str):
        """Изменение одного поля withdrawal- или transfer-транзакции из
        «Операций» ('кнопка Изменить'). Расширено на transfer 2026-08-24
        по прямой просьбе Макса, следом за фиксом разновалютных переводов
        — допустимое множество полей зависит от типа записи (см.
        EDITABLE_FIELDS / TRANSFER_EDITABLE_FIELDS, update_expense() /
        update_transfer()); deposit по-прежнему не редактируется отсюда.

        Пункт G (решено 2026-08-18, viewer-decisions.md, «Модель доступа»):
        если `tx_id` есть в списке «свежих» id ТЕКУЩЕЙ сессии (запись
        создана этой же сессией через кнопку «+») — confirm_pin не
        требуется и rate-limit не трогается (как и на создание — там PIN
        тоже не проверяется).

        PIN-«льготное окно» (2026-08-23, прямая просьба Макса: «если он
        вводился то на ближайший час его приложение больше не спрашивает
        при изменении») — ВТОРАЯ, независимая причина пропустить confirm_pin:
        PIN уже был успешно введён в ЭТОЙ сессии (вход или любое другое
        подтверждение) МЕНЕЕ часа назад (`session_pin_grace_active`,
        `PIN_GRACE_SECONDS`). Свежесть записи и льготное окно — это ИЛИ, не
        И: пропуск, если верно хоть одно. Ни для какой другой ситуации
        confirm_pin по-прежнему обязателен: валидная сессия + повторный PIN
        в теле запроса, тот же rate-limit.

        Подтверждающий PIN проверяется ПРОТИВ ЛИЧНОСТИ ТЕКУЩЕЙ СЕССИИ
        (verify_user_pin), не против «любого валидного PIN в системе» (была
        отдельная verify_pin, перебирала всех — удалена вместе с identify_pin
        в U, 2026-08-23, когда личность на входе стала явным выбором, а не
        перебором) — иначе в сессии Ани подтверждение чужим (Макса) PIN-ом
        тоже проходило бы, что превращает confirm_pin в пустую формальность
        (баг, найден и исправлен 2026-08-20 по замечанию Макса).
        """
        if not self._is_authed():
            self._send(401, "application/json", b'{"error":"unauthorized"}')
            return
        user = self._current_user()
        if not user:
            self._send(401, "application/json", b'{"error":"unauthorized"}')
            return

        token = self._cookie_token()
        is_fresh = session_has_fresh_id(token, tx_id)
        pin_bypass = is_fresh or session_pin_grace_active(token)

        ip = self._client_ip()
        if not pin_bypass:
            wait = rate_blocked(ip)
            if wait:
                body = json.dumps({"error": "rate_limited", "wait": wait}).encode()
                self._send(429, "application/json", body)
                return

        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length).decode("utf-8", "replace") if length else ""
        try:
            data = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            self._send(400, "application/json", b'{"error":"bad_request"}')
            return

        if not pin_bypass:
            confirm_pin = str(data.get("confirm_pin", "")).strip()
            if not confirm_pin or not verify_user_pin(user, confirm_pin):
                note_fail(ip)
                self._send(401, "application/json", b'{"error":"bad_pin"}')
                return
            note_success(ip)
            session_mark_pin_confirmed(token)

        field = str(data.get("field", "")).strip()
        value = data.get("value", "")

        # Тип операции решает, какое множество полей вообще допустимо —
        # 2026-08-24, прямая просьба Макса («в операциях я тоже должен
        # иметь возможность поменять или удалить», про переводы). Поэтому
        # сначала перечитываем запись целиком (тот же fetch_transaction,
        # что и update_expense()/update_transfer() используют сами по
        # себе дальше — небольшое дублирование запроса ценой того, что тип
        # известен ДО валидации поля, а не после).
        current = fetch_transaction(tx_id)
        if not current:
            self._send(404, "application/json", b'{"error":"not_found"}')
            return
        tx_type = current.get("type")
        if tx_type == "withdrawal":
            allowed_fields = EDITABLE_FIELDS
        elif tx_type == "transfer":
            allowed_fields = TRANSFER_EDITABLE_FIELDS
        else:
            # deposit/доход через эту кнопку не трогаем — Макс про них не просил.
            self._send(400, "application/json", b'{"error":"unsupported_type"}')
            return
        if field not in allowed_fields:
            self._send(400, "application/json", b'{"error":"bad_field"}')
            return

        foreign_amount = None
        if field == "date":
            # Не доверяем клиенту формат "YYYY-MM-DD" от <input type=date> —
            # это обычное поле формы, прямой POST мимо JS может прислать что
            # угодно. fromisoformat() бросает ValueError на что-либо кроме
            # валидной календарной даты; пересобираем через .isoformat(),
            # чтобы дальше передавался нормализованный, гарантированно
            # валидный вид, а не произвольная строка клиента как есть.
            try:
                value = datetime.date.fromisoformat(str(value).strip()).isoformat()
            except (TypeError, ValueError):
                self._send(400, "application/json", b'{"error":"bad_request"}')
                return
        elif field == "amount":
            try:
                value = float(value)
                if value <= 0:
                    raise ValueError
            except (TypeError, ValueError):
                self._send(400, "application/json", b'{"error":"bad_request"}')
                return
            # "foreign_amount" (2026-08-24) — только для суммы разновалютного
            # перевода: вторая сумма, в валюте счёта зачисления. Отсутствует
            # в теле запроса для withdrawal и для одновалютных переводов —
            # это не ошибка, просто foreign_amount остаётся None.
            fa_raw = data.get("foreign_amount")
            if fa_raw is not None:
                try:
                    foreign_amount = float(fa_raw)
                    if foreign_amount <= 0:
                        raise ValueError
                except (TypeError, ValueError):
                    self._send(400, "application/json", b'{"error":"bad_request"}')
                    return
        elif field == "tags":
            if isinstance(value, str):
                value = [t.strip() for t in value.split(",") if t.strip()]
            if not isinstance(value, list):
                self._send(400, "application/json", b'{"error":"bad_request"}')
                return
        else:
            value = str(value).strip()
            if field == "category" and value in EXCLUDED_EXPENSE_CATEGORIES:
                self._send(400, "application/json", b'{"error":"bad_category"}')
                return
            if field in ("category", "account") and not value:
                self._send(400, "application/json", b'{"error":"bad_request"}')
                return
            if tx_type == "transfer" and field == "destination" and not value:
                self._send(400, "application/json", b'{"error":"bad_request"}')
                return

        if tx_type == "withdrawal":
            ok, err = update_expense(tx_id, field, value)
        else:
            ok, err = update_transfer(tx_id, field, value, foreign_amount=foreign_amount)

        if ok:
            self._send(200, "application/json", b'{"ok":true}')
        elif err == "not_found":
            self._send(404, "application/json", b'{"error":"not_found"}')
        elif err in ("not_withdrawal", "unsupported_type", "unknown_account",
                      "missing_foreign_amount", "currency_change_unsupported", "bad_field"):
            self._send(400, "application/json", json.dumps({"error": err}).encode())
        else:
            self._send(502, "application/json", b'{"error":"firefly_error"}')

    # — DELETE —
    def do_DELETE(self):
        parsed = urlparse(self.path)
        path = parsed.path
        tx_prefix = "/api/transaction/"
        acc_prefix = "/api/account/"
        if path.startswith(tx_prefix) and len(path) > len(tx_prefix):
            self._handle_delete_transaction(path[len(tx_prefix):])
        elif path.startswith(acc_prefix) and len(path) > len(acc_prefix):
            self._handle_delete_account(path[len(acc_prefix):])
        else:
            self._send(404, "text/plain", b"not found")

    def _handle_delete_transaction(self, tx_id: str):
        """Удаление withdrawal- или transfer-транзакции из «Операций»
        ('кнопка Удалить'). Расширено на transfer 2026-08-24 по прямой
        просьбе Макса — раньше было ограничено только withdrawal (см.
        delete_transaction()). Валидная сессия + повторный PIN в теле
        запроса, тот же rate-limit —
        ВСЕГДА, даже для записи, созданной в этой же сессии. Список «свежих»
        id теперь заведён (`_sessions[token]["fresh_ids"]`, см. пункт G) и
        используется для правки (`_handle_edit_transaction`), но НЕ для
        удаления — намеренное отступление от исходной модели G по прямой
        просьбе Макса 2026-08-20: удаление опаснее правки и не должно
        получать исключений, даже для собственной свежей ошибки.

        Подтверждающий PIN проверяется ПРОТИВ ЛИЧНОСТИ ТЕКУЩЕЙ СЕССИИ
        (verify_user_pin), не против «любого валидного PIN в системе» (была
        отдельная verify_pin, перебирала всех — удалена вместе с identify_pin
        в U, 2026-08-23, когда личность на входе стала явным выбором, а не
        перебором) — иначе в сессии Ани подтверждение чужим (Макса) PIN-ом
        тоже проходило бы, что превращает confirm_pin в пустую формальность
        (баг, найден и исправлен 2026-08-20 по замечанию Макса).

        PIN-«льготное окно» (2026-08-23, см. `_handle_edit_transaction`) на
        удаление НЕ распространяется — прямая просьба Макса: «при удалении
        записей еще пусть спрашивает», без исключений по времени, PIN
        обязателен КАЖДЫЙ раз. Успешный ввод здесь всё же ПРОДЛЕВАЕТ окно
        для будущих правок (тот же принцип «PIN был введён» распространяется
        и на подтверждение удаления, не только на правку) — просто сам этот
        запрос им не пользуется."""
        if not self._is_authed():
            self._send(401, "application/json", b'{"error":"unauthorized"}')
            return
        user = self._current_user()
        if not user:
            self._send(401, "application/json", b'{"error":"unauthorized"}')
            return

        ip = self._client_ip()
        wait = rate_blocked(ip)
        if wait:
            body = json.dumps({"error": "rate_limited", "wait": wait}).encode()
            self._send(429, "application/json", body)
            return

        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length).decode("utf-8", "replace") if length else ""
        try:
            data = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            self._send(400, "application/json", b'{"error":"bad_request"}')
            return

        confirm_pin = str(data.get("confirm_pin", "")).strip()
        if not confirm_pin or not verify_user_pin(user, confirm_pin):
            note_fail(ip)
            self._send(401, "application/json", b'{"error":"bad_pin"}')
            return
        note_success(ip)
        session_mark_pin_confirmed(self._cookie_token())

        ok, err = delete_transaction(tx_id)
        if ok:
            self._send(200, "application/json", b'{"ok":true}')
        elif err == "not_found":
            self._send(404, "application/json", b'{"error":"not_found"}')
        elif err == "unsupported_type":
            self._send(400, "application/json", b'{"error":"unsupported_type"}')
        else:
            self._send(502, "application/json", b'{"error":"firefly_error"}')

    def _handle_add_account(self):
        """Новый счёт с вкладки «Счета» — без PIN, как и создание расхода:
        счёт без единой операции ничем не рискует (решено с Максом
        2026-08-23)."""
        if not self._is_authed():
            self._send(401, "application/json", b'{"error":"unauthorized"}')
            return
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length).decode("utf-8", "replace") if length else ""
        try:
            data = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            self._send(400, "application/json", b'{"error":"bad_request"}')
            return
        ok, err = create_account(
            str(data.get("name", "")),
            str(data.get("currency_code", "")),
            data.get("opening_balance", "0"),
        )
        if ok:
            self._send(200, "application/json", b'{"ok":true}')
        elif err in ("bad_name", "bad_currency", "bad_balance"):
            self._send(400, "application/json", json.dumps({"error": err}).encode())
        else:
            self._send(502, "application/json", b'{"error":"firefly_error"}')

    def _handle_rename_account(self, account_id: str):
        """Переименование счёта — тот же PIN, что на правку/удаление
        операций (прямая просьба Макса 2026-08-23), проверяется против
        ЛИЧНОСТИ ТЕКУЩЕЙ СЕССИИ (verify_user_pin), тот же rate-limit, что и
        у остальных подтверждений PIN-ом в этом файле.

        PIN-«льготное окно» (2026-08-23, см. `_handle_edit_transaction`) —
        переименование это правка, не удаление, поэтому тоже пропускает
        confirm_pin, если PIN уже вводился в этой сессии меньше часа назад."""
        if not self._is_authed():
            self._send(401, "application/json", b'{"error":"unauthorized"}')
            return
        user = self._current_user()
        if not user:
            self._send(401, "application/json", b'{"error":"unauthorized"}')
            return
        token = self._cookie_token()
        pin_bypass = session_pin_grace_active(token)
        ip = self._client_ip()
        if not pin_bypass:
            wait = rate_blocked(ip)
            if wait:
                body = json.dumps({"error": "rate_limited", "wait": wait}).encode()
                self._send(429, "application/json", body)
                return
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length).decode("utf-8", "replace") if length else ""
        try:
            data = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            self._send(400, "application/json", b'{"error":"bad_request"}')
            return
        if not pin_bypass:
            confirm_pin = str(data.get("confirm_pin", "")).strip()
            if not confirm_pin or not verify_user_pin(user, confirm_pin):
                note_fail(ip)
                self._send(401, "application/json", b'{"error":"bad_pin"}')
                return
            note_success(ip)
            session_mark_pin_confirmed(token)
        ok, err = rename_account(account_id, str(data.get("name", "")))
        if ok:
            self._send(200, "application/json", b'{"ok":true}')
        elif err == "bad_name":
            self._send(400, "application/json", b'{"error":"bad_name"}')
        else:
            self._send(502, "application/json", b'{"error":"firefly_error"}')

    def _handle_delete_account(self, account_id: str):
        """Удаление счёта — PIN (та же проверка, что на удаление операции) И
        разрешено только для счетов без единой операции (см.
        account_transaction_count/delete_account выше — сама проверка ВСЕГДА
        выполняется здесь заново на сервере, что бы ни прислал и ни думал
        клиент). Двукратное подтверждение — на фронтенде (просьба Макса
        2026-08-23), сервер не может проверить "нажал ли человек дважды",
        только то, что PIN верный и счёт действительно пуст.

        PIN-«льготное окно» (2026-08-23) на удаление НЕ действует — то же
        исключение, что и у удаления транзакции: PIN спрашивается всегда."""
        if not self._is_authed():
            self._send(401, "application/json", b'{"error":"unauthorized"}')
            return
        user = self._current_user()
        if not user:
            self._send(401, "application/json", b'{"error":"unauthorized"}')
            return
        ip = self._client_ip()
        wait = rate_blocked(ip)
        if wait:
            body = json.dumps({"error": "rate_limited", "wait": wait}).encode()
            self._send(429, "application/json", body)
            return
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length).decode("utf-8", "replace") if length else ""
        try:
            data = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            self._send(400, "application/json", b'{"error":"bad_request"}')
            return
        confirm_pin = str(data.get("confirm_pin", "")).strip()
        if not confirm_pin or not verify_user_pin(user, confirm_pin):
            note_fail(ip)
            self._send(401, "application/json", b'{"error":"bad_pin"}')
            return
        note_success(ip)
        session_mark_pin_confirmed(self._cookie_token())
        ok, err = delete_account(account_id)
        if ok:
            self._send(200, "application/json", b'{"ok":true}')
        elif err == "not_empty":
            self._send(400, "application/json", b'{"error":"not_empty"}')
        else:
            self._send(502, "application/json", b'{"error":"firefly_error"}')

    # ── K-2, 2026-08-23: HTTP-слой сверки с выпиской Revolut ────────────────
    # Проводит уже протестированное ядро (K-1/K-1.5/K-1.75) к реальным
    # запросам. Ни один из этих четырёх эндпоинтов не требует PIN, КРОМЕ
    # отката — тот же принцип асимметрии, что уже узаконен в G/P: создание
    # записи (здесь — постановка на просмотр и запись отмеченных строк)
    # почти безвредно и легко откатывается (K-1.5 теперь существует именно
    # ради этого), а вот массовое удаление целого батча — заслуживает
    # полного барьера, того же, что у ручного удаления одной операции.
    def _handle_revolut_analyze(self):
        """Приём файла выписки + выбранного счёта → анализ → постановка "на
        просмотр" (K-1.75). Тело запроса — JSON (не multipart, тот же
        принцип, что у всех POST в этом файле): {"account_name",
        "file_b64"}. Только CSV/TSV — XLSX была реализована, но УБРАНА
        ОБРАТНО 2026-08-23 при попытке деплоя (`pip` не нашёлся на Pi, Макс
        решил не разбираться с окружением ради необязательного формата: "csv
        и tsv достаточно" — см. комментарий у REVOLUT_MATCH_WINDOW_DAYS).
        Файл НИКОГДА не сохраняется на диск (план K, приватность) — целиком
        живёт в памяти этого запроса, пока не разобран в строки."""
        if not self._is_authed():
            self._send(401, "application/json", b'{"error":"unauthorized"}')
            return
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length).decode("utf-8", "replace") if length else ""
        try:
            data = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            self._send(400, "application/json", b'{"error":"bad_request"}')
            return

        account_name = str(data.get("account_name", "")).strip()
        file_b64 = data.get("file_b64")
        if not account_name or not file_b64:
            self._send(400, "application/json", b'{"error":"missing_params"}')
            return

        try:
            file_bytes = base64.b64decode(file_b64, validate=True)
        except Exception:
            self._send(400, "application/json", b'{"error":"bad_file"}')
            return
        if len(file_bytes) > REVOLUT_MAX_UPLOAD_BYTES:
            self._send(400, "application/json", b'{"error":"file_too_large"}')
            return

        # Битый/мусорный файл — явная ошибка, ничего не пишем (план K,
        # проверка 6: "загрузка битого файла даёт понятную ошибку, не пишет
        # мусор в Firefly"). ИСПРАВЛЕНО 2026-08-23: этот try/except один не
        # ловил главный случай — совсем не-CSV мусор (случайные байты) не
        # бросает исключение нигде в разборе, decode(..., "replace") и
        # csv.DictReader одинаково всеядны, получаются просто 0 строк или
        # строки без amount/date. Раньше это тихо доходило до
        # analyze_revolut_statement() и выглядело как честная "выписка, где
        # всё уже внесено" — проверено живьём (см. addendum в
        # viewer-decisions.md). Теперь заголовки проверяются ОТДЕЛЬНО и
        # ЗАРАНЕЕ через _revolut_header_ok — единственное, что реально
        # отличает "это Revolut" от "это что угодно ещё".
        text = file_bytes.decode("utf-8-sig", "replace")
        if not _revolut_header_ok(text):
            self._send(400, "application/json", b'{"error":"unrecognized_file"}')
            return
        try:
            rows = _parse_revolut_rows(text)
        except Exception:
            self._send(400, "application/json", b'{"error":"parse_error"}')
            return

        if len(rows) > REVOLUT_MAX_ROWS:
            self._send(400, "application/json", b'{"error":"too_many_rows"}')
            return

        analysis = analyze_revolut_statement(rows, account_name)
        if analysis.get("error") == "unknown_account":
            self._send(400, "application/json", b'{"error":"unknown_account"}')
            return

        ok, err = start_revolut_review(account_name, analysis)
        if not ok:
            # review_pending — уже висит непросмотренный результат, вторая
            # сверка явно запрещена (решение Макса, K-1.75), не встаёт в
            # очередь и не заменяет тихо.
            self._send(409, "application/json", json.dumps({"error": err}).encode())
            return

        body = json.dumps({"ok": True, "review": get_revolut_pending_review()}).encode()
        self._send(200, "application/json", body)

    def _handle_revolut_confirm(self):
        """Подтверждение — пишет в Firefly ТОЛЬКО отмеченные строки
        (`selected_row_ids`, список row_id из текущего просмотра). Без PIN —
        та же асимметрия, что у любого другого создания записи в этом
        проекте (G/P), плюс K-1.5 теперь даёт полный откат одной кнопкой,
        если что-то пошло не так."""
        if not self._is_authed():
            self._send(401, "application/json", b'{"error":"unauthorized"}')
            return
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length).decode("utf-8", "replace") if length else ""
        try:
            data = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            self._send(400, "application/json", b'{"error":"bad_request"}')
            return
        selected = data.get("selected_row_ids")
        if not isinstance(selected, list):
            self._send(400, "application/json", b'{"error":"bad_request"}')
            return
        result = confirm_revolut_review(selected)
        if result.get("error") == "no_pending_review":
            self._send(409, "application/json", json.dumps(result).encode())
            return
        self._send(200, "application/json", json.dumps(result).encode())

    def _handle_revolut_dismiss(self):
        """Отклонить весь просмотр целиком, ничего не добавляя — освобождает
        слот (K-1.75). Тело запроса не нужно для логики, но всё равно
        читается и отбрасывается (тот же принцип, что у всех остальных
        обработчиков в этом файле) — ничего не удаляет из Firefly, сам
        просмотр ещё нигде не был записан."""
        if not self._is_authed():
            self._send(401, "application/json", b'{"error":"unauthorized"}')
            return
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length:
            self.rfile.read(length)
        had = dismiss_revolut_review()
        self._send(200, "application/json", json.dumps({"ok": True, "had_pending": had}).encode())

    def _handle_revolut_undo(self):
        """Откат последней записанной сверки (K-1.5) — ПОЛНЫЙ барьер, тот же,
        что у ручного удаления одной операции (`_handle_delete_transaction`):
        валидная сессия + PIN, проверенный СТРОГО против личности текущей
        сессии, тот же общий rate-limit по IP. Без исключения G (своя
        свежая запись без повторного PIN) — это массовое удаление целого
        импортированного батча, а не правка одной записи. PIN-«льготное
        окно» (2026-08-23) тоже не действует — это по сути удаление, просьба
        Макса про удаление явно это исключала."""
        if not self._is_authed():
            self._send(401, "application/json", b'{"error":"unauthorized"}')
            return
        user = self._current_user()
        if not user:
            self._send(401, "application/json", b'{"error":"unauthorized"}')
            return
        ip = self._client_ip()
        wait = rate_blocked(ip)
        if wait:
            body = json.dumps({"error": "rate_limited", "wait": wait}).encode()
            self._send(429, "application/json", body)
            return
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length).decode("utf-8", "replace") if length else ""
        try:
            data = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            self._send(400, "application/json", b'{"error":"bad_request"}')
            return
        confirm_pin = str(data.get("confirm_pin", "")).strip()
        if not confirm_pin or not verify_user_pin(user, confirm_pin):
            note_fail(ip)
            self._send(401, "application/json", b'{"error":"bad_pin"}')
            return
        note_success(ip)
        session_mark_pin_confirmed(self._cookie_token())

        ok, err, remaining = undo_revolut_batch()
        if ok:
            self._send(200, "application/json", b'{"ok":true}')
        elif err == "no_batch":
            self._send(404, "application/json", b'{"error":"no_batch"}')
        else:
            # partial — что-то не удалилось (Firefly недоступен на одной из
            # транзакций и т.п.); батч уже переписан с остатком внутри
            # undo_revolut_batch(), повторный вызов эндпоинта продолжит с
            # оставшихся. Это не отказ барьера — PIN уже проверен и принят,
            # поэтому 200 с ok:false, а не 4xx/5xx.
            body = json.dumps({"ok": False, "error": "partial", "remaining": remaining}).encode()
            self._send(200, "application/json", body)


# ── Определение адреса для bind ─────────────────────────────────────────────--

def detect_bind() -> str:
    env = os.getenv("VIEWER_BIND")
    if env:
        return env
    try:
        out = subprocess.run(["tailscale", "ip", "-4"],
                             capture_output=True, text=True, timeout=3)
        ip = out.stdout.strip().splitlines()[0].strip() if out.stdout.strip() else ""
        if ip:
            return ip
    except Exception:
        pass
    # безопасный fallback — НИКОГДА не 0.0.0.0
    return "127.0.0.1"


# ── Установка PIN ───────────────────────────────────────────────────────────--
# Переделано под двух пользователей (F, viewer-decisions.md «Идентификация
# пользователей»): PIN больше не один общий в .env, а свой на каждое имя в
# viewer-users.json. Остаётся запасным путём — если кто-то забыл свой PIN,
# сбросить может только тот, у кого есть доступ к самому Pi.

def set_pin_cli(name: str):
    print(f"Установка PIN для пользователя «{name}».")
    pin1 = getpass.getpass("Введите новый PIN (не отобразится): ").strip()
    if not pin1.isdigit() or len(pin1) < 4:
        print("PIN должен быть числом не короче 4 цифр. Отмена.")
        sys.exit(1)
    pin2 = getpass.getpass("Повторите PIN: ").strip()
    if pin1 != pin2:
        print("PIN не совпадают. Отмена.")
        sys.exit(1)
    set_user_pin(name, pin1)
    # Не верим самому факту записи (что она не бросила исключение) — заново
    # читаем файл с диска и проверяем, что именно этот PIN действительно
    # проходит проверку для этого имени. "Успешно" печатаем только если это
    # подтверждено, а не потому что запись до сих пор не упала.
    if verify_user_pin(name, pin1):
        print(f"Готово: PIN для «{name}» сохранён и проверен чтением с диска "
              f"({USERS_PATH}, chmod 600). Перезапустите сервис:")
        print("  sudo systemctl restart balance-viewer")
    else:
        print(f"ОШИБКА: запись прошла без исключения, но проверка чтением с "
              f"диска не подтвердила новый PIN для «{name}». Не считайте его "
              f"установленным — попробуйте ещё раз.", file=sys.stderr)
        sys.exit(1)


# ── main ────────────────────────────────────────────────────────────────────--

if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--set-pin":
        user_name = None
        if "--user" in sys.argv:
            idx = sys.argv.index("--user")
            if idx + 1 < len(sys.argv):
                user_name = sys.argv[idx + 1].strip()
        if not user_name:
            print("Укажите пользователя:  python3 balance_viewer.py --set-pin --user <имя>",
                  file=sys.stderr)
            sys.exit(1)
        set_pin_cli(user_name)
        sys.exit(0)

    if len(sys.argv) > 1 and sys.argv[1] == "--rename-user":
        if len(sys.argv) != 4:
            print("Использование:  python3 balance_viewer.py --rename-user <старое имя> <новое имя>",
                  file=sys.stderr)
            sys.exit(1)
        try:
            rename_user(sys.argv[2], sys.argv[3])
        except ValueError as e:
            print(f"ОТКАЗ: {e}. Сейчас пользователи: {', '.join(known_user_names()) or '—'}",
                  file=sys.stderr)
            sys.exit(1)
        print(f"Готово: «{sys.argv[2].strip()}» → «{sys.argv[3].strip()}» (PIN, тема и скрытые "
              "счета перенесены). Перезапустите сервис — все войдут заново.")
        sys.exit(0)

    if not _load_users():
        print("ОТКАЗ: пользователи не заданы. Сначала выполните:\n"
              "  python3 balance_viewer.py --set-pin --user <имя>", file=sys.stderr)
        sys.exit(1)

    static_problems = verify_static()
    if static_problems:
        print("ОТКАЗ: разметка в static/ неполна или повреждена — служба не "
              "стартует, чтобы не отдавать наполовину собранную страницу.\n  "
              + "\n  ".join(static_problems)
              + f"\nОжидается каталог: {STATIC_DIR}\n"
              "Похоже на частичный деплой. Копировать надо весь каталог, а не "
              "один файл:\n"
              "  rsync -a --delete --exclude __pycache__ --exclude 'test_*' \\\n"
              "        balance-viewer/ pi@firefly:~/balance-viewer/",
              file=sys.stderr)
        sys.exit(1)

    bind = detect_bind()
    if bind in ("0.0.0.0", "::"):
        print("ОТКАЗ: запрещено слушать все интерфейсы. Задайте VIEWER_BIND=<tailscale-ip>.",
              file=sys.stderr)
        sys.exit(1)

    print(f"Balance viewer → http://{bind}:{PORT}")
    HTTPServer((bind, PORT), Handler).serve_forever()
