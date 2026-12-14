#!/usr/bin/env python3
"""
ExampleFinanceBot — Telegram-бот для записи расходов в Firefly III
"""

import calendar
import contextvars
import json
import logging
import os
import re
import signal
from datetime import date, datetime, time as dtime, timezone
from io import BytesIO
from pathlib import Path

import requests
from dotenv import load_dotenv
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ConversationHandler,
    ContextTypes,
    ExtBot,
    MessageHandler,
    filters,
)

load_dotenv()

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
FIREFLY_URL = os.getenv("FIREFLY_URL", "http://localhost").rstrip("/")
FIREFLY_TOKEN = os.getenv("FIREFLY_TOKEN")
ALLOWED_USER_IDS = set(
    int(uid.strip()) for uid in os.getenv("ALLOWED_USER_IDS", "0").split(",") if uid.strip()
)

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(message)s",
    level=logging.INFO,
)
log = logging.getLogger(__name__)

# ── Персональные настройки (per-user) ───────────────────────────────────────────
# Хранятся на диске, чтобы пережить ночной рестарт бота. Ключ — Telegram user_id.
# Не секрет (токенов тут нет), но это персональные данные — в git не коммитим.
# Каждый (Макс и жена) настраивает бота под себя через /settings.
SETTINGS_FILE = Path(os.getenv("SETTINGS_FILE", str(Path(__file__).with_name("bot-settings.json"))))

DEFAULT_SETTINGS = {
    "ask_tags":       True,   # спрашивать теги в потоке расхода
    "ask_note":       True,   # спрашивать заметку в потоке расхода
    "confirm_cancel": False,  # переспрашивать перед отменой уже начатой записи
    "ask_receipt":    False,  # после сохранения расхода предлагать приложить фото чека
    "lang_ru":        False,  # язык бота: по умолчанию английский (2026-12-13)
}

# Подписи и пояснения для экрана /settings.
SETTINGS_LABELS = {
    "ask_tags":       "Спрашивать теги",
    "ask_note":       "Спрашивать заметку",
    "confirm_cancel": "Переспрашивать при отмене",
    "ask_receipt":    "Предлагать фото чека",
    "lang_ru":        "🇷🇺 Русский язык",
}

_settings_cache: dict[str, dict] = {}


def load_settings() -> None:
    """Читает файл настроек в кэш. Битый/отсутствующий файл → пустой кэш (все дефолты)."""
    global _settings_cache
    try:
        data = json.loads(SETTINGS_FILE.read_text("utf-8"))
        _settings_cache = data if isinstance(data, dict) else {}
    except FileNotFoundError:
        _settings_cache = {}
    except (ValueError, OSError) as e:
        log.warning("Не удалось прочитать %s (%s) — использую дефолты", SETTINGS_FILE, e)
        _settings_cache = {}


def _save_settings() -> None:
    """Атомарная запись: временный файл рядом + os.replace (не оставляет полу-файл)."""
    tmp = SETTINGS_FILE.with_name(SETTINGS_FILE.name + ".tmp")
    tmp.write_text(json.dumps(_settings_cache, ensure_ascii=False, indent=2), "utf-8")
    os.replace(tmp, SETTINGS_FILE)


def get_settings(uid: int) -> dict:
    """Полный профиль = дефолты, перекрытые сохранёнными значениями пользователя."""
    return {**DEFAULT_SETTINGS, **_settings_cache.get(str(uid), {})}


def get_setting(uid: int, key: str) -> bool:
    return get_settings(uid).get(key, DEFAULT_SETTINGS.get(key))


def set_setting(uid: int, key: str, value: bool) -> None:
    _settings_cache.setdefault(str(uid), {})[key] = value
    _save_settings()


# ── Язык интерфейса ─────────────────────────────────────────────────────────────
# 2026-12-13. Бот по умолчанию на английском, тумблер «🇷🇺 Русский язык» в
# /settings (у каждого свой). Код бота по-прежнему пишет и сравнивает РУССКИЕ
# строки — перевод стоит на границе с Telegram, а не в обработчиках:
#   * исходящее (I18nBot): текст сообщений построчно по словарю i18n_en.json,
#     подписи кнопок — тем же переводчиком; язык — по получателю;
#   * входящее (I18nApplication): нажатая английская кнопка («💸 Expense»)
#     заменяется обратно на русскую («💸 Расход») ДО того, как её увидят
#     filters.Regex — поэтому ни один обработчик и ни одна регулярка не менялись.
# Данные Firefly (категории, счета) не переводятся: их бот только показывает и
# возвращает в Firefly как есть. Новая русская строка без перевода роняет
# test_i18n.py — иначе она тихо осталась бы в английском боте.

I18N_FILE = Path(__file__).with_name("i18n_en.json")
_CYR_RE = re.compile(r"[А-Яа-яЁё]")


def _load_i18n() -> dict:
    data = json.loads(I18N_FILE.read_text("utf-8"))
    data.pop("_comment", None)
    return data


I18N_EN: dict[str, str] = _load_i18n()
# Шаблоны из f-строк: «📭 Нет расходов за «{}».» → регулярка с группами.
_I18N_TPL = [(re.compile("^" + re.escape(k).replace(r"\{\}", "(.+?)") + "$"), v)
             for k, v in I18N_EN.items() if "{}" in k]
# Обратно — только однострочные подписи (кнопки): их и присылает Telegram.
I18N_REVERSE = {v: k for k, v in I18N_EN.items() if "{}" not in k and "\n" not in v}
_PAIRED_RE = re.compile(r"(\*|«|`)([^*«»`\n]+)(\*|»|`)")

_cur_uid: contextvars.ContextVar = contextvars.ContextVar("cur_uid", default=None)


def user_lang(uid) -> str:
    if uid is None:
        return "en"
    return "ru" if get_setting(uid, "lang_ru") else "en"


def _tr_line(line: str) -> str:
    core = line.strip()
    if not core or not _CYR_RE.search(core):
        return line
    lead, trail = line[: len(line) - len(line.lstrip())], line[len(line.rstrip()):]
    out = I18N_EN.get(core)
    if out is None:  # строка из f-строки
        for rx, en in _I18N_TPL:
            m = rx.match(core)
            if m:
                out = en.format(*(I18N_EN.get(g, g) for g in m.groups()))
                break
    if out is None:  # «✅ Спрашивать теги» — значок + подпись
        head, _, tail = core.partition(" ")
        if tail in I18N_EN:
            out = head + " " + I18N_EN[tail]
    if out is None:  # «📊 *Этот месяц*» — известная подпись внутри разметки
        out = _PAIRED_RE.sub(lambda m: m.group(1) + I18N_EN.get(m.group(2), m.group(2)) + m.group(3), core)
    return lead + out + trail


def tr_text(text, lang: str):
    if lang != "en" or not isinstance(text, str) or not text:
        return text
    return "\n".join(_tr_line(ln) for ln in text.split("\n"))


def tr_markup(markup, lang: str):
    if lang != "en" or markup is None:
        return markup
    if isinstance(markup, ReplyKeyboardMarkup):
        return ReplyKeyboardMarkup(
            [[KeyboardButton(tr_text(b.text, lang), request_contact=b.request_contact,
                             request_location=b.request_location) for b in row]
             for row in markup.keyboard],
            resize_keyboard=markup.resize_keyboard,
            one_time_keyboard=markup.one_time_keyboard,
            selective=markup.selective,
            input_field_placeholder=tr_text(markup.input_field_placeholder, lang),
            is_persistent=markup.is_persistent,
        )
    if isinstance(markup, InlineKeyboardMarkup):
        return InlineKeyboardMarkup(
            [[InlineKeyboardButton(tr_text(b.text, lang), callback_data=b.callback_data, url=b.url)
              for b in row] for row in markup.inline_keyboard])
    return markup


class I18nBot(ExtBot):
    """Переводит всё, что уходит в Telegram. Язык — по получателю (в личке
    chat_id == user_id), для ответов на нажатия — по текущему апдейту."""

    @staticmethod
    def _lang(chat_id=None) -> str:
        if isinstance(chat_id, int) and chat_id > 0:
            return user_lang(chat_id)
        return user_lang(_cur_uid.get())

    @staticmethod
    def _kw(kw: dict, lang: str) -> dict:
        if "reply_markup" in kw:
            kw["reply_markup"] = tr_markup(kw["reply_markup"], lang)
        if "caption" in kw:
            kw["caption"] = tr_text(kw["caption"], lang)
        return kw

    async def send_message(self, chat_id, text, *args, **kw):
        lang = self._lang(chat_id)
        return await super().send_message(chat_id, tr_text(text, lang), *args, **self._kw(kw, lang))

    async def edit_message_text(self, text, *args, **kw):
        lang = self._lang(kw.get("chat_id"))
        return await super().edit_message_text(tr_text(text, lang), *args, **self._kw(kw, lang))

    async def edit_message_reply_markup(self, *args, **kw):
        return await super().edit_message_reply_markup(*args, **self._kw(kw, self._lang(kw.get("chat_id"))))

    async def answer_callback_query(self, callback_query_id, text=None, *args, **kw):
        return await super().answer_callback_query(callback_query_id, tr_text(text, self._lang()), *args, **kw)

    async def send_photo(self, chat_id, photo, *args, **kw):
        return await super().send_photo(chat_id, photo, *args, **self._kw(kw, self._lang(chat_id)))

    async def send_document(self, chat_id, document, *args, **kw):
        return await super().send_document(chat_id, document, *args, **self._kw(kw, self._lang(chat_id)))


def untranslate_update(update, bot):
    """Нажатая английская кнопка → русский текст, который ждут обработчики."""
    if not isinstance(update, Update) or not update.message or not update.message.text:
        return update
    user = update.effective_user
    if user is None or user_lang(user.id) != "en":
        return update
    ru = I18N_REVERSE.get(update.message.text.strip())
    if ru is None:
        return update
    data = update.to_dict()
    data["message"]["text"] = ru
    return Update.de_json(data, bot)


class I18nApplication(Application):
    async def process_update(self, update):
        uid = update.effective_user.id if isinstance(update, Update) and update.effective_user else None
        token = _cur_uid.set(uid)
        try:
            return await super().process_update(untranslate_update(update, self.bot))
        finally:
            _cur_uid.reset(token)


# ── Conversation states ────────────────────────────────────────────────────────
SP_AMOUNT, SP_CATEGORY, SP_ACCOUNT, SP_DESTINATION, SP_TAGS, SP_DESCRIPTION = range(6)
ED_PICK_FIELD, ED_VALUE = range(6, 8)
BG_TYPE, BG_ITEM = range(8, 10)
IN_AMOUNT, IN_SOURCE, IN_ACCOUNT, IN_DESC = range(10, 14)
TR_AMOUNT, TR_FROM, TR_TO, TR_DESC = range(14, 18)
ST_PERIOD, ST_CAT = range(18, 20)
RC_PHOTO = 20  # ожидание фото чека (общий шаг для потока расхода и кнопки «📎 Чек»)

# Никаких захардкоженных fallback-списков: если Firefly недоступен, бот честно говорит
# об этом на входе в поток (firefly_alive), а не подсовывает выдуманные категории/счета,
# которые всё равно нельзя сохранить.

# Категории, которые не показываем в выборе расхода (доходные / вводятся не вручную).
# Оба языка: категории в Firefly могут быть переименованы на английский (2026-12-13).
EXCLUDED_EXPENSE_CATEGORIES = {"Зарплата", "Аренда", "Salary", "Rent"}

# ── Periods ────────────────────────────────────────────────────────────────────
PERIOD_NAMES = {
    "today": "Сегодня",
    "month": "Этот месяц",
    "prev":  "Прошлый месяц",
    "q":     "3 месяца",
    "year":  "Этот год",
}
# Обратный маппинг: текст кнопки → ключ периода
PERIOD_BTN_MAP = {v: k for k, v in PERIOD_NAMES.items()}
PERIOD_BTNS    = list(PERIOD_NAMES.values())


def get_period_dates(period: str) -> tuple[str, str]:
    today = date.today()
    y, m = today.year, today.month
    if period == "today":
        s = e = today
    elif period == "month":
        s = date(y, m, 1)
        e = date(y, m, calendar.monthrange(y, m)[1])
    elif period == "prev":
        pm = m - 1 or 12
        py = y if m > 1 else y - 1
        s = date(py, pm, 1)
        e = date(py, pm, calendar.monthrange(py, pm)[1])
    elif period == "q":
        sm = m - 2
        sy = y
        if sm <= 0:
            sm += 12; sy -= 1
        s = date(sy, sm, 1)
        e = date(y, m, calendar.monthrange(y, m)[1])
    else:  # year
        s = date(y, 1, 1)
        e = date(y, 12, 31)
    return s.isoformat(), e.isoformat()


# ── Help topics ────────────────────────────────────────────────────────────────
HELP_TOPICS = {
    "spend": {
        "q": "💸 Как записать расход?",
        "a": (
            "*Запись расхода*\n\n"
            "Нажмите *💸 Расход* в нижней панели.\n\n"
            "Бот спросит по шагам:\n"
            "1. Сумма — введите цифрами, например 45.50\n"
            "2. Категория — кнопкой или напишите\n"
            "3. Счёт — кнопкой или напишите\n"
            "4. Куда потратили — кнопкой, текстом или ⏭ Пропустить\n"
            "5. Теги и заметка — по желанию\n\n"
            "Чтобы отменить — нажмите *❌ Отмена*."
        ),
    },
    "income": {
        "q": "💰 Как записать доход?",
        "a": (
            "*Запись дохода*\n\n"
            "Нажмите *💰 Доход* в нижней панели.\n\n"
            "Бот спросит:\n"
            "1. Сумма\n"
            "2. Источник дохода — кнопкой или напишите\n"
            "3. На какой счёт — кнопкой или напишите\n"
            "4. Заметка — по желанию"
        ),
    },
    "transfer": {
        "q": "🔁 Как сделать перевод?",
        "a": (
            "*Перевод между счетами*\n\n"
            "Нажмите *🔁 Перевод* в нижней панели.\n\n"
            "Бот спросит:\n"
            "1. Сумма\n"
            "2. Откуда — кнопкой или напишите\n"
            "3. Куда — кнопкой или напишите\n"
            "4. Заметка — по желанию"
        ),
    },
    "nav": {
        "q": "⬅️ Навигация при вводе",
        "a": (
            "*Навигация во время ввода*\n\n"
            "На каждом шаге в нижней панели:\n\n"
            "⬅️ *Назад* — вернуться на предыдущий шаг\n"
            "⏭ *Пропустить* — пропустить необязательное поле\n"
            "❌ *Отмена* — отменить запись целиком"
        ),
    },
    "edit": {
        "q": "✏️ Как изменить запись?",
        "a": (
            "*Изменение записи*\n\n"
            "Сразу после создания нажмите *✏️ Изменить* под сообщением.\n\n"
            "Для более ранних записей:\n"
            "1. Нажмите *📋 Последние* в нижней панели\n"
            "2. Нажмите *✏️ Изменить* рядом с нужной\n"
            "3. Выберите поле и введите новое значение"
        ),
    },
    "delete": {
        "q": "🗑️ Как удалить запись?",
        "a": (
            "*Удаление записи*\n\n"
            "Сразу после создания нажмите *🗑️ Удалить* под сообщением.\n\n"
            "Для более ранних записей:\n"
            "1. Нажмите *📋 Последние* в нижней панели\n"
            "2. Нажмите *🗑️ Удалить* рядом с нужной\n"
            "3. Подтвердите удаление"
        ),
    },
    "stats": {
        "q": "📊 Статистика, бюджет и копилки",
        "a": (
            "*Статистика, бюджет и копилки*\n\n"
            "*📊 Статистика* — расходы по периодам.\n"
            "Выберите период → категорию → список трат.\n\n"
            "*💼 Бюджет* — бюджеты из Firefly.\n"
            "Выберите бюджет → увидите прогресс и остаток.\n\n"
            "*🐷 Копилки* — копилки из Firefly.\n"
            "Выберите копилку → увидите накопленную сумму и цель."
        ),
    },
}


# ── Firefly III API ────────────────────────────────────────────────────────────

def _headers() -> dict:
    return {
        "Authorization": f"Bearer {FIREFLY_TOKEN}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


def firefly_alive() -> bool:
    """Быстрая проверка доступности Firefly перед началом диалога."""
    try:
        r = requests.get(f"{FIREFLY_URL}/api/v1/about", headers=_headers(), timeout=5)
        return r.ok
    except requests.RequestException as e:
        log.warning("Firefly недоступен: %s", e)
        return False


def fetch_accounts(include_savings: bool = True) -> list[str]:
    """Asset-счета. include_savings=False убирает сберегательные (Firefly role
    `savingAsset`) — их выбирают только в переводах, не в расходах/доходах."""
    try:
        r = requests.get(f"{FIREFLY_URL}/api/v1/accounts?type=asset", headers=_headers(), timeout=5)
        if r.ok:
            out = []
            for a in r.json().get("data", []):
                attr = a["attributes"]
                if not include_savings and attr.get("account_role") == "savingAsset":
                    continue
                out.append(attr["name"])
            return out
    except requests.RequestException as e:
        log.warning("Не удалось получить счета: %s", e)
    return []


def fetch_categories() -> list[str]:
    try:
        r = requests.get(f"{FIREFLY_URL}/api/v1/categories", headers=_headers(), timeout=5)
        if r.ok:
            cats = [c["attributes"]["name"] for c in r.json().get("data", [])]
            if cats:
                return cats
    except requests.RequestException as e:
        log.warning("Не удалось получить категории: %s", e)
    return []


def fetch_expense_categories() -> list[str]:
    """Категории для выбора расхода — без EXCLUDED_EXPENSE_CATEGORIES (Зарплата, Аренда)."""
    return [c for c in fetch_categories() if c not in EXCLUDED_EXPENSE_CATEGORIES]


def fetch_category_id(name: str) -> str | None:
    try:
        r = requests.get(f"{FIREFLY_URL}/api/v1/categories?limit=200", headers=_headers(), timeout=5)
        if r.ok:
            for c in r.json().get("data", []):
                if c["attributes"]["name"] == name:
                    return c["id"]
    except requests.RequestException as e:
        log.warning("Не удалось получить id категории: %s", e)
    return None


def fetch_merchants_for_category(name: str, limit: int = 8) -> list[str]:
    """Продавцы, по которым обычно платят в этой категории — из истории Firefly.
    Частые выше. Пусто, если категория новая или истории нет."""
    if not name:
        return []
    cat_id = fetch_category_id(name)
    if not cat_id:
        return []
    try:
        from collections import Counter
        r = requests.get(
            f"{FIREFLY_URL}/api/v1/categories/{cat_id}/transactions",
            headers=_headers(),
            params={"type": "withdrawal", "limit": 50},
            timeout=8,
        )
        if r.ok:
            cnt: Counter = Counter()
            for item in r.json().get("data", []):
                tx = item["attributes"]["transactions"][0]
                dest = (tx.get("destination_name") or "").strip()
                if dest:
                    cnt[dest] += 1
            return [m for m, _ in cnt.most_common(limit)]
    except requests.RequestException as e:
        log.warning("Не удалось получить продавцов категории %s: %s", name, e)
    return []


def fetch_expense_accounts() -> list[str]:
    """Счета назначения расходов (expense accounts)."""
    try:
        r = requests.get(f"{FIREFLY_URL}/api/v1/accounts?type=expense", headers=_headers(), timeout=5)
        if r.ok:
            return [a["attributes"]["name"] for a in r.json().get("data", [])]
    except requests.RequestException as e:
        log.warning("Не удалось получить счета расходов: %s", e)
    return []


def fetch_revenue_accounts() -> list[str]:
    """Источники доходов (revenue accounts)."""
    try:
        r = requests.get(f"{FIREFLY_URL}/api/v1/accounts?type=revenue", headers=_headers(), timeout=5)
        if r.ok:
            names = [a["attributes"]["name"] for a in r.json().get("data", [])]
            if names:
                return names
    except requests.RequestException as e:
        log.warning("Не удалось получить источники доходов: %s", e)
    return []


def fetch_recent_transactions(limit: int = 5) -> list[dict]:
    try:
        r = requests.get(
            f"{FIREFLY_URL}/api/v1/transactions?type=withdrawal&limit={limit}",
            headers=_headers(),
            timeout=5,
        )
        if r.ok:
            result = []
            for item in r.json().get("data", []):
                tx = item["attributes"]["transactions"][0]
                result.append({
                    "id":          item["id"],
                    "date":        tx.get("date", "")[:10],
                    "amount":      tx.get("amount", ""),
                    "description": tx.get("description", ""),
                    "category":    tx.get("category_name", ""),
                    "account":     tx.get("source_name", ""),
                    "destination": tx.get("destination_name", ""),
                    "tags":        tx.get("tags", []),
                })
            return result
    except requests.RequestException as e:
        log.warning("Не удалось получить транзакции: %s", e)
    return []


def fetch_transaction(tx_id: str) -> dict | None:
    try:
        r = requests.get(f"{FIREFLY_URL}/api/v1/transactions/{tx_id}", headers=_headers(), timeout=5)
        if r.ok:
            item = r.json()["data"]
            tx = item["attributes"]["transactions"][0]
            return {
                "id":          item["id"],
                "date":        tx.get("date", "")[:10],
                "amount":      tx.get("amount", ""),
                "description": tx.get("description", ""),
                "category":    tx.get("category_name", ""),
                "account":     tx.get("source_name", ""),
                "destination": tx.get("destination_name", ""),
                "tags":        tx.get("tags", []),
            }
    except requests.RequestException as e:
        log.warning("Не удалось получить транзакцию %s: %s", tx_id, e)
    return None


def fetch_journal_id(tx_id: str) -> str | None:
    """Вложения Firefly цепляются к TransactionJournal, а не к группе транзакции.
    Достаём journal_id первой (единственной) части группы по её id."""
    try:
        r = requests.get(f"{FIREFLY_URL}/api/v1/transactions/{tx_id}", headers=_headers(), timeout=5)
        if r.ok:
            splits = r.json()["data"]["attributes"]["transactions"]
            if splits:
                jid = splits[0].get("transaction_journal_id")
                return str(jid) if jid is not None else None
    except (requests.RequestException, KeyError, IndexError) as e:
        log.warning("Не удалось получить journal_id для %s: %s", tx_id, e)
    return None


def upload_attachment(journal_id: str, content: bytes, filename: str, title: str = "") -> bool:
    """Два шага Firefly: создать запись attachment → залить байты файла."""
    try:
        meta = {
            "filename":        filename,
            "attachable_type": "TransactionJournal",
            "attachable_id":   str(journal_id),
        }
        if title:
            meta["title"] = title
        r = requests.post(f"{FIREFLY_URL}/api/v1/attachments", json=meta, headers=_headers(), timeout=10)
        if not r.ok:
            log.error("Создание вложения — Firefly вернул %s: %s", r.status_code, r.text)
            return False
        att_id = r.json()["data"]["id"]
        up = requests.post(
            f"{FIREFLY_URL}/api/v1/attachments/{att_id}/upload",
            data=content,
            headers={
                "Authorization": f"Bearer {FIREFLY_TOKEN}",
                "Content-Type":  "application/octet-stream",
            },
            timeout=30,
        )
        if up.status_code not in (200, 204):
            log.error("Загрузка файла вложения — Firefly вернул %s: %s", up.status_code, up.text)
            return False
        return True
    except requests.RequestException as e:
        log.error("Ошибка при загрузке вложения: %s", e)
        return False


def fetch_attachments(tx_id: str) -> list[dict]:
    """Список вложений транзакции: [{id, filename}]. Пусто, если чеков нет."""
    try:
        r = requests.get(f"{FIREFLY_URL}/api/v1/transactions/{tx_id}/attachments",
                          headers=_headers(), timeout=5)
        if r.ok:
            return [
                {"id": item["id"], "filename": item["attributes"].get("filename", "receipt")}
                for item in r.json().get("data", [])
            ]
    except (requests.RequestException, KeyError) as e:
        log.warning("Не удалось получить список вложений %s: %s", tx_id, e)
    return []


def download_attachment(att_id: str) -> bytes | None:
    try:
        r = requests.get(f"{FIREFLY_URL}/api/v1/attachments/{att_id}/download",
                          headers={"Authorization": f"Bearer {FIREFLY_TOKEN}"}, timeout=15)
        if r.ok:
            return r.content
        log.error("Скачивание вложения %s — Firefly вернул %s", att_id, r.status_code)
    except requests.RequestException as e:
        log.warning("Ошибка скачивания вложения %s: %s", att_id, e)
    return None


def delete_attachment(att_id: str) -> bool:
    try:
        r = requests.delete(f"{FIREFLY_URL}/api/v1/attachments/{att_id}", headers=_headers(), timeout=10)
        if r.status_code in (200, 204):
            return True
        log.error("Удаление вложения %s — Firefly вернул %s: %s", att_id, r.status_code, r.text)
    except requests.RequestException as e:
        log.warning("Ошибка удаления вложения %s: %s", att_id, e)
    return False


def fmt_amount(val) -> str:
    try:
        return f"{float(val):.2f}"
    except (ValueError, TypeError):
        return str(val)


def post_transaction(
    amount: float,
    description: str,
    category: str,
    account: str,
    destination: str = "",
    tags: list[str] | None = None,
    tx_dt: datetime | None = None,
) -> tuple[bool, str | None]:
    if tx_dt is None:
        tx_dt = datetime.now(timezone.utc)
    if tx_dt.tzinfo is None:
        tx_dt = tx_dt.replace(tzinfo=timezone.utc)
    date_str = tx_dt.astimezone().isoformat()
    payload = {
        "transactions": [{
            "type":             "withdrawal",
            "date":             date_str,
            "amount":           str(amount),
            "description":      description or category,
            "category_name":    category,
            "source_name":      account,
            "destination_name": destination if destination else category,
            "tags":             tags or [],
        }]
    }
    try:
        r = requests.post(f"{FIREFLY_URL}/api/v1/transactions", json=payload, headers=_headers(), timeout=10)
        if r.ok:
            return True, r.json()["data"]["id"]
        log.error("Firefly вернул %s: %s", r.status_code, r.text)
        return False, None
    except requests.RequestException as e:
        log.error("Ошибка при создании транзакции: %s", e)
        return False, None


def post_income(
    amount: float,
    description: str,
    source: str,
    destination: str,
    tx_dt: datetime | None = None,
) -> tuple[bool, str | None]:
    if tx_dt is None:
        tx_dt = datetime.now(timezone.utc)
    if tx_dt.tzinfo is None:
        tx_dt = tx_dt.replace(tzinfo=timezone.utc)
    payload = {
        "transactions": [{
            "type":             "deposit",
            "date":             tx_dt.astimezone().isoformat(),
            "amount":           str(amount),
            "description":      description or source,
            "source_name":      source,
            "destination_name": destination,
        }]
    }
    try:
        r = requests.post(f"{FIREFLY_URL}/api/v1/transactions", json=payload, headers=_headers(), timeout=10)
        if r.ok:
            return True, r.json()["data"]["id"]
        log.error("Firefly вернул %s: %s", r.status_code, r.text)
        return False, None
    except requests.RequestException as e:
        log.error("Ошибка при создании дохода: %s", e)
        return False, None


def post_transfer(
    amount: float,
    description: str,
    from_account: str,
    to_account: str,
    tx_dt: datetime | None = None,
) -> tuple[bool, str | None]:
    if tx_dt is None:
        tx_dt = datetime.now(timezone.utc)
    if tx_dt.tzinfo is None:
        tx_dt = tx_dt.replace(tzinfo=timezone.utc)
    payload = {
        "transactions": [{
            "type":             "transfer",
            "date":             tx_dt.astimezone().isoformat(),
            "amount":           str(amount),
            "description":      description or f"{from_account} → {to_account}",
            "source_name":      from_account,
            "destination_name": to_account,
        }]
    }
    try:
        r = requests.post(f"{FIREFLY_URL}/api/v1/transactions", json=payload, headers=_headers(), timeout=10)
        if r.ok:
            return True, r.json()["data"]["id"]
        log.error("Firefly вернул %s: %s", r.status_code, r.text)
        return False, None
    except requests.RequestException as e:
        log.error("Ошибка при создании перевода: %s", e)
        return False, None


def update_transaction(tx_id: str, fields: dict) -> bool:
    current = fetch_transaction(tx_id)
    if not current:
        return False
    payload = {
        "transactions": [{
            "type":             "withdrawal",
            "date":             current["date"] or datetime.now(timezone.utc).date().isoformat(),
            "amount":           str(fields.get("amount", current["amount"])),
            "description":      fields.get("description", current["description"]),
            "category_name":    fields.get("category", current["category"]),
            "source_name":      fields.get("account", current["account"]),
            "destination_name": fields.get("destination", current["destination"]),
            "tags":             fields.get("tags", current["tags"]),
        }]
    }
    try:
        r = requests.put(f"{FIREFLY_URL}/api/v1/transactions/{tx_id}", json=payload, headers=_headers(), timeout=10)
        return r.ok
    except requests.RequestException as e:
        log.error("Ошибка при обновлении транзакции: %s", e)
        return False


def fetch_budgets_with_limits() -> list[dict]:
    """Fetch budgets with the limit period that covers *today* (not just the current month).

    Budgets in this Firefly instance can have weekly limit periods, so a single
    "this month" query can return several limit objects (one per week). We must
    pick the one whose [start, end] actually contains today — not just the first
    one Firefly returns — otherwise we can show a stale, already-closed period
    (e.g. last week's overspend) as if it were the current one.
    """
    today = date.today()
    today_iso = today.isoformat()
    start = today.replace(day=1).isoformat()
    last_day = calendar.monthrange(today.year, today.month)[1]
    end = today.replace(day=last_day).isoformat()
    try:
        r = requests.get(f"{FIREFLY_URL}/api/v1/budgets", headers=_headers(), timeout=5)
        if not r.ok:
            return []
        result = []
        for b in r.json().get("data", []):
            bid = b["id"]
            name = b["attributes"]["name"]
            limit = None
            spent = 0.0
            currency = "€"
            no_current_period = False
            lr = requests.get(
                f"{FIREFLY_URL}/api/v1/budgets/{bid}/limits",
                params={"start": start, "end": end},
                headers=_headers(),
                timeout=5,
            )
            if lr.ok:
                limits = lr.json().get("data", [])
                current = None
                for entry in limits:
                    a = entry["attributes"]
                    if a["start"][:10] <= today_iso <= a["end"][:10]:
                        current = a
                        break
                if current is not None:
                    limit = float(current.get("amount", 0) or 0)
                    spent_list = current.get("spent", [])
                    spent = abs(float(spent_list[0].get("sum", 0) or 0)) if spent_list else 0.0
                    currency = current.get("currency_symbol", "€")
                elif limits:
                    # There are limit periods this month, just none covering today —
                    # e.g. auto-budget didn't create this week's yet. Don't fall back
                    # to some other period silently; flag it instead.
                    no_current_period = True
                    currency = limits[0]["attributes"].get("currency_symbol", "€")
            result.append({
                "id": bid,
                "name": name,
                "limit": limit,
                "spent": spent,
                "currency": currency,
                "no_current_period": no_current_period,
            })
        return result
    except requests.RequestException as e:
        log.warning("Не удалось получить бюджеты: %s", e)
    return []


def fetch_spending_by_category(start: str, end: str) -> list[dict]:
    """Расходы по категориям за период → [{id, name, amount, currency}]."""
    try:
        r = requests.get(
            f"{FIREFLY_URL}/api/v1/insight/expense/category",
            headers=_headers(),
            params={"start": start, "end": end},
            timeout=8,
        )
        if r.ok:
            by_cat: dict[str, dict] = {}
            for item in r.json():
                raw_id = item.get("id")
                cat_id = str(raw_id) if raw_id is not None else "__none__"
                name = item.get("name") or "Без категории"
                diff = float(item.get("difference_float", 0))
                if diff == 0:
                    continue
                amt = abs(diff)
                cur = item.get("currency_symbol", "€")
                if cat_id not in by_cat:
                    by_cat[cat_id] = {"id": cat_id, "name": name, "amount": 0.0, "currency": cur}
                by_cat[cat_id]["amount"] += amt
            result = [v for v in by_cat.values() if v["amount"] > 0]
            result.sort(key=lambda x: x["amount"], reverse=True)
            return result
    except requests.RequestException as e:
        log.warning("Не удалось получить расходы по категориям: %s", e)
    return []


def fetch_category_transactions(cat_id: str, start: str, end: str, limit: int = 10) -> list[dict]:
    """Транзакции-расходы конкретной категории за период."""
    try:
        r = requests.get(
            f"{FIREFLY_URL}/api/v1/categories/{cat_id}/transactions",
            headers=_headers(),
            params={"start": start, "end": end, "type": "withdrawal", "limit": limit},
            timeout=8,
        )
        if r.ok:
            result = []
            for item in r.json().get("data", []):
                tx = item["attributes"]["transactions"][0]
                result.append({
                    "date":        tx.get("date", "")[:10],
                    "amount":      float(tx.get("amount", 0)),
                    "currency":    tx.get("currency_symbol", "€"),
                    "description": tx.get("description", ""),
                    "destination": tx.get("destination_name", ""),
                })
            return result
    except requests.RequestException as e:
        log.warning("Не удалось получить транзакции категории %s: %s", cat_id, e)
    return []


def fetch_piggy_banks() -> list[dict]:
    try:
        r = requests.get(f"{FIREFLY_URL}/api/v1/piggy-banks", headers=_headers(), timeout=5)
        if r.ok:
            result = []
            for p in r.json().get("data", []):
                a = p["attributes"]
                result.append({
                    "id":             p["id"],
                    "name":           a.get("name", ""),
                    "current_amount": float(a.get("current_amount", 0) or 0),
                    "target_amount":  float(a.get("target_amount", 0) or 0) if a.get("target_amount") else None,
                    "percentage":     float(a.get("percentage", 0) or 0),
                    "currency":       a.get("currency_symbol", "€"),
                })
            return result
    except requests.RequestException as e:
        log.warning("Не удалось получить копилки: %s", e)
    return []


def _progress_bar(current: float, total: float, length: int = 10) -> str:
    if total <= 0:
        return ""
    pct = min(current / total, 1.0)
    filled = round(pct * length)
    bar = "█" * filled + "░" * (length - filled)
    over = " ⚠️" if current > total else ""
    return f"[{bar}] {pct * 100:.0f}%{over}"


def delete_transaction(tx_id: str) -> bool:
    try:
        r = requests.delete(f"{FIREFLY_URL}/api/v1/transactions/{tx_id}", headers=_headers(), timeout=10)
        return r.status_code == 204
    except requests.RequestException as e:
        log.error("Ошибка при удалении транзакции: %s", e)
        return False


# ── Auth ───────────────────────────────────────────────────────────────────────

def authorized(update: Update) -> bool:
    uid = update.effective_user.id
    if uid not in ALLOWED_USER_IDS:
        log.info("Неавторизованный доступ — user ID: %s", uid)
    return uid in ALLOWED_USER_IDS


# ── Keyboards ──────────────────────────────────────────────────────────────────

CANCEL_KB = InlineKeyboardMarkup([[InlineKeyboardButton("❌ Отмена", callback_data="conv_cancel")]])

# Переспрос при отмене начатой записи (включается в /settings → confirm_cancel).
CANCEL_CONFIRM_KB = InlineKeyboardMarkup([
    [InlineKeyboardButton("🗑 Да, отменить запись", callback_data="cancel_yes")],
    [InlineKeyboardButton("↩️ Нет, продолжить",     callback_data="cancel_no")],
])


# ── Постоянное меню (кнопки внизу, всегда на виду) ──────────────────────────────
# Метки кнопок = тексты сообщений, по ним же ловим запуск (см. main()).
BTN_SPEND    = "💸 Расход"
BTN_INCOME   = "💰 Доход"
BTN_TRANSFER = "🔁 Перевод"
BTN_STATS    = "📊 Статистика"
BTN_RECENT   = "📋 Последние"
BTN_BUDGET   = "💼 Бюджет"
BTN_PIGGY    = "🐷 Копилки"
BTN_HELP     = "❓ Помощь"

MAIN_KB = ReplyKeyboardMarkup(
    [
        [KeyboardButton(BTN_SPEND),    KeyboardButton(BTN_STATS)],
        [KeyboardButton(BTN_INCOME),   KeyboardButton(BTN_RECENT)],
        [KeyboardButton(BTN_TRANSFER), KeyboardButton(BTN_BUDGET)],
        [KeyboardButton(BTN_HELP),     KeyboardButton(BTN_PIGGY)],
    ],
    resize_keyboard=True,
    is_persistent=True,
)

# Навигационные тексты нижней клавиатуры
BTN_CANCEL = "❌ Отмена"
BTN_BACK   = "⬅️ Назад"
BTN_SKIP   = "⏭ Пропустить"

# Минимальная клавиатура «только Отмена» — показывается на шаге суммы
CONV_KB = ReplyKeyboardMarkup([[KeyboardButton(BTN_CANCEL)]], resize_keyboard=True, is_persistent=True)

# Клавиатура шага «фото чека»: пропустить (транзакция уже сохранена).
RECEIPT_KB = ReplyKeyboardMarkup([[KeyboardButton(BTN_SKIP)]], resize_keyboard=True, is_persistent=True)


def _build_kb(
    items: list[str],
    cols: int = 3,
    back: bool = False,
    skip: bool = False,
) -> ReplyKeyboardMarkup:
    """Строит нижнюю клавиатуру: items (по cols в ряд) + навигационная строка."""
    buttons = [KeyboardButton(i) for i in items]
    rows = [buttons[i: i + cols] for i in range(0, len(buttons), cols)]
    nav: list[KeyboardButton] = []
    if skip:
        nav.append(KeyboardButton(BTN_SKIP))
    if back:
        nav.append(KeyboardButton(BTN_BACK))
    nav.append(KeyboardButton(BTN_CANCEL))
    rows.append(nav)
    return ReplyKeyboardMarkup(rows, resize_keyboard=True, is_persistent=True)


async def show_step(
    update: Update,
    ctx: ContextTypes.DEFAULT_TYPE,
    text: str,
    kb: ReplyKeyboardMarkup,
) -> None:
    """Удаляет текущую панель и открывает новый шаг с нижней ReplyKeyboard-клавиатурой.

    Telegram не позволяет сменить нижнюю клавиатуру через edit — только через новое
    сообщение. Поэтому каждый шаг диалога удаляет предыдущее сообщение-панель и
    отправляет новое, сохраняя ссылку в ctx.user_data["panel"].
    """
    chat_id = update.effective_chat.id
    old_panel = ctx.user_data.get("panel")
    # Сначала отправляем новое сообщение с клавиатурой — клавиатура никогда не пропадает.
    # Потом удаляем старое. Если удалять сначала, между удалением и отправкой Telegram
    # видит чат без активной ReplyKeyboard и переключает пользователя на обычную клавиатуру.
    sent = await ctx.bot.send_message(chat_id, text, reply_markup=kb)
    ctx.user_data["panel"] = (chat_id, sent.message_id)
    if old_panel:
        try:
            await ctx.bot.delete_message(old_panel[0], old_panel[1])
        except Exception:
            pass


async def show_panel(
    update: Update,
    ctx: ContextTypes.DEFAULT_TYPE,
    text: str,
    reply_markup=None,
    parse_mode: str | None = None,
) -> None:
    """Редактирует inline-панель ввода на месте или создаёт новую.

    Сохраняет (chat_id, message_id) в ctx.user_data["panel"].
    Обрабатывает BadRequest: «not modified» — игнорирует,
    «not found» / «can't be edited» — пересоздаёт панель.
    """
    chat_id = update.effective_chat.id
    panel = ctx.user_data.get("panel")
    if panel:
        p_chat_id, p_msg_id = panel
        try:
            await ctx.bot.edit_message_text(
                text=text,
                chat_id=p_chat_id,
                message_id=p_msg_id,
                reply_markup=reply_markup,
                parse_mode=parse_mode,
            )
            return
        except BadRequest as e:
            err = str(e).lower()
            if "message is not modified" in err:
                return
            if "message to edit not found" in err or "can't be edited" in err:
                ctx.user_data.pop("panel", None)
            else:
                raise
    # Нет панели или она устарела — создаём новую
    sent = await ctx.bot.send_message(
        chat_id=chat_id,
        text=text,
        reply_markup=reply_markup,
        parse_mode=parse_mode,
    )
    ctx.user_data["panel"] = (chat_id, sent.message_id)


def make_keyboard(
    items: list[str],
    prefix: str,
    cols: int = 3,
    back_cb: str | None = None,
    allow_manual: bool = True,
    skip_cb: str | None = None,
) -> InlineKeyboardMarkup:
    buttons = [InlineKeyboardButton(i, callback_data=f"{prefix}:{i}") for i in items]
    rows = [buttons[i : i + cols] for i in range(0, len(buttons), cols)]
    bottom = []
    if allow_manual:
        bottom.append(InlineKeyboardButton("✏️ Ввести вручную", callback_data=f"{prefix}:__manual__"))
    if skip_cb:
        bottom.append(InlineKeyboardButton("⏭ Пропустить", callback_data=skip_cb))
    if back_cb:
        bottom.append(InlineKeyboardButton("⬅️ Назад", callback_data=back_cb))
    if bottom:
        rows.append(bottom)
    rows.append([InlineKeyboardButton("❌ Отмена", callback_data="conv_cancel")])
    return InlineKeyboardMarkup(rows)


def tx_action_keyboard(tx_id: str, has_receipt: bool = False) -> InlineKeyboardMarkup:
    # Управление чеком (добавить/заменить/удалить) — внутри «Изменить».
    # Здесь чек показывается компактной кнопкой просмотра и только если он есть.
    row = [
        InlineKeyboardButton("✏️ Изменить", callback_data=f"edit:{tx_id}"),
        InlineKeyboardButton("🗑️ Удалить",  callback_data=f"del:{tx_id}"),
    ]
    if has_receipt:
        row.append(InlineKeyboardButton("👁 Чек", callback_data=f"viewrcpt:{tx_id}"))
    return InlineKeyboardMarkup([row])


def tx_delete_only_keyboard(tx_id: str) -> InlineKeyboardMarkup:
    """Только кнопка удаления — для доходов и переводов (edit не поддерживается)."""
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("🗑️ Удалить", callback_data=f"del:{tx_id}"),
    ]])


def tx_delete_keyboard(tx_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Да, удалить", callback_data=f"delconfirm:{tx_id}"),
        InlineKeyboardButton("❌ Отмена",      callback_data=f"delcancel:{tx_id}"),
    ]])


# destination_keyboard_no_list / tags_keyboard / description_keyboard удалены —
# навигация теперь через нижнюю клавиатуру _build_kb / _set_kb.


def help_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(v["q"], callback_data=f"help:{k}")] for k, v in HELP_TOPICS.items()])


# ── /settings ────────────────────────────────────────────────────────────────

SETTINGS_INTRO = (
    "⚙️ *Настройки*\n\n"
    "Бот у каждого свой — эти настройки действуют только для вас.\n"
    "Нажмите на пункт, чтобы включить или выключить:\n\n"
    "• *Спрашивать теги* — выключите, если не пользуетесь тегами\n"
    "• *Спрашивать заметку* — выключите, чтобы запись была короче\n"
    "• *Переспрашивать при отмене* — включите, чтобы кнопка «❌ Отмена» "
    "не стёрла начатую запись случайно\n"
    "• *Предлагать фото чека* — после сохранения расхода бот попросит фото чека "
    "(его можно приложить и позже — кнопка «📎 Чек» на транзакции)\n"
    "• *Русский язык* — переключить бота на русский (по умолчанию английский)"
)


def _settings_keyboard(uid: int) -> InlineKeyboardMarkup:
    s = get_settings(uid)
    rows = [
        [InlineKeyboardButton(f"{'✅' if s.get(key) else '☐'} {label}", callback_data=f"set:{key}")]
        for key, label in SETTINGS_LABELS.items()
    ]
    rows.append([InlineKeyboardButton("Готово", callback_data="setdone")])
    return InlineKeyboardMarkup(rows)


async def cmd_settings(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return
    await update.message.reply_text(
        SETTINGS_INTRO, parse_mode="Markdown",
        reply_markup=_settings_keyboard(update.effective_user.id),
    )


async def settings_toggle(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not authorized(update):
        await q.answer()
        return
    uid = q.from_user.id
    key = q.data.split(":", 1)[1]
    if key in DEFAULT_SETTINGS:
        set_setting(uid, key, not get_setting(uid, key))
    await q.answer("Сохранено")
    try:
        await q.edit_message_reply_markup(reply_markup=_settings_keyboard(uid))
    except BadRequest:
        pass


async def settings_done(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    try:
        await q.edit_message_text("⚙️ Настройки сохранены.")
    except BadRequest:
        pass


# ── /start ─────────────────────────────────────────────────────────────────────

async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return
    # Защита от двойного тапа: игнорируем повторный /start в течение 5 секунд.
    import time
    now = time.monotonic()
    last = ctx.user_data.get("_start_ts", 0)
    if now - last < 5:
        return
    ctx.user_data["_start_ts"] = now
    # Ставим авто-удаление сообщений 1 день — чат всегда открывается чистым.
    # Настройка сохраняется на стороне Telegram, повторного вызова не требует.
    try:
        await ctx.bot.set_chat_message_auto_delete_timer(
            chat_id=update.effective_chat.id,
            message_auto_delete_time=86400,
        )
    except Exception:
        pass
    await update.message.reply_text(
        "🐟 *ExampleFinanceBot*\n\n"
        "Жми кнопки внизу для начала записи.\n\n"
        "💸 Расход · 💰 Доход · 🔁 Перевод\n"
        "📊 Статистика · 📋 Последние · 💼 Бюджет\n\n"
        "При записи: сумму вводи с клавиатуры, категорию/счёт/место выбирай кнопками "
        "или вводи текстом. ❌ Отмена всегда внизу. /cancel — тоже отменяет.",
        reply_markup=MAIN_KB,
        parse_mode="Markdown",
    )


# ── /help ──────────────────────────────────────────────────────────────────────

async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return
    await update.message.reply_text(
        "❓ *Помощь — выберите вопрос:*",
        reply_markup=help_menu_keyboard(),
        parse_mode="Markdown",
    )


async def help_answer(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    topic = HELP_TOPICS.get(q.data.split(":", 1)[1])
    if not topic:
        return
    back = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Назад к помощи", callback_data="helpback")]])
    await q.edit_message_text(topic["a"], reply_markup=back, parse_mode="Markdown")


async def help_back(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    await q.edit_message_text(
        "❓ *Помощь — выберите вопрос:*",
        reply_markup=help_menu_keyboard(),
        parse_mode="Markdown",
    )


# ── /recent ────────────────────────────────────────────────────────────────────

async def cmd_recent(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return
    txs = fetch_recent_transactions(5)
    if not txs:
        await update.message.reply_text("📭 Записей пока нет.")
        return
    for tx in txs:
        dest_str = f" → {tx['destination']}" if tx.get("destination") else ""
        tags_str = f"\n🏷 {', '.join(tx['tags'])}" if tx.get("tags") else ""
        note     = f'\n📝 "{tx["description"]}"' if tx.get("description") else ""
        text = (
            f"📅 {tx['date']}\n"
            f"💰 {fmt_amount(tx['amount'])} · {tx['category']}{dest_str} · {tx['account']}"
            f"{tags_str}{note}"
        )
        has_receipt = bool(fetch_attachments(tx["id"]))
        await update.message.reply_text(text, reply_markup=tx_action_keyboard(tx["id"], has_receipt))


# ── Delete ─────────────────────────────────────────────────────────────────────

async def delete_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    tx_id = q.data.split(":", 1)[1]
    tx = fetch_transaction(tx_id)
    if not tx:
        await q.edit_message_text("❌ Запись не найдена.")
        return
    await q.edit_message_text(
        f"🗑️ *Удалить эту запись?*\n\n📅 {tx['date']}\n💰 {tx['amount']} · {tx['category']} · {tx['account']}",
        reply_markup=tx_delete_keyboard(tx_id),
        parse_mode="Markdown",
    )


async def delete_confirm(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    ok = delete_transaction(q.data.split(":", 1)[1])
    await q.edit_message_text("✅ Запись удалена." if ok else "❌ Не удалось удалить. Попробуйте снова.")


async def delete_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    await q.edit_message_text("Удаление отменено.")


# ── Edit conversation ──────────────────────────────────────────────────────────

EDIT_FIELDS = {
    "amount":      "💰 Сумма",
    "category":    "📂 Категория",
    "destination": "🏪 Место",
    "account":     "🏦 Счёт",
    "tags":        "🏷 Теги",
    "description": "📝 Заметка",
}


async def edit_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    tx_id = q.data.split(":", 1)[1]
    tx = fetch_transaction(tx_id)
    if not tx:
        await q.edit_message_text("❌ Запись не найдена.")
        return ConversationHandler.END

    ctx.user_data["edit_tx_id"] = tx_id
    ctx.user_data["edit_tx"] = tx

    buttons = [[InlineKeyboardButton(label, callback_data=f"editfield:{key}")] for key, label in EDIT_FIELDS.items()]
    buttons.append([InlineKeyboardButton("📎 Чек", callback_data="editfield:receipt")])
    buttons.append([InlineKeyboardButton("❌ Отмена", callback_data="editcancel")])

    await q.edit_message_text(
        f"✏️ *Что изменить?*\n\n📅 {tx['date']}\n💰 {tx['amount']} · {tx['category']} · {tx['account']}",
        reply_markup=InlineKeyboardMarkup(buttons),
        parse_mode="Markdown",
    )
    return ED_PICK_FIELD


async def edit_pick_field(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    field = q.data.split(":", 1)[1]
    ctx.user_data["edit_field"] = field

    if field == "receipt":
        atts = fetch_attachments(ctx.user_data.get("edit_tx_id"))
        ctx.user_data["edit_receipt_atts"] = atts
        if atts:
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("👁 Посмотреть", callback_data="rcptview")],
                [InlineKeyboardButton("🔄 Заменить",   callback_data="rcptadd")],
                [InlineKeyboardButton("🗑 Удалить чек", callback_data="rcptdel")],
                [InlineKeyboardButton("❌ Отмена",      callback_data="editcancel")],
            ])
            await q.edit_message_text("📎 Чек прикреплён. Что сделать?", reply_markup=kb)
        else:
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("📎 Добавить чек", callback_data="rcptadd")],
                [InlineKeyboardButton("❌ Отмена",       callback_data="editcancel")],
            ])
            await q.edit_message_text("📎 Чека нет.", reply_markup=kb)
        return ED_PICK_FIELD

    if field == "category":
        await q.edit_message_text("📂 Выберите новую категорию:", reply_markup=make_keyboard(fetch_expense_categories(), "editval"))
    elif field == "destination":
        expense_accounts = fetch_expense_accounts()
        if expense_accounts:
            await q.edit_message_text(
                "🏪 Выберите или введите место:",
                reply_markup=make_keyboard(expense_accounts, "editval", cols=2),
            )
        else:
            await q.edit_message_text("🏪 Введите место (магазин, ресторан...):")
    elif field == "account":
        await q.edit_message_text("🏦 Выберите новый счёт:", reply_markup=make_keyboard(fetch_accounts(include_savings=False), "editval", cols=2, allow_manual=False))
    elif field == "amount":
        await q.edit_message_text("💰 Введите новую сумму:")
    elif field == "tags":
        await q.edit_message_text("🏷 Введите теги через запятую (или /skip чтобы очистить):")
    elif field == "description":
        await q.edit_message_text("📝 Введите новую заметку (или /skip чтобы очистить):")
    return ED_VALUE


async def edit_receipt_view(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    await _send_receipts(ctx, q.message.chat_id, ctx.user_data.get("edit_tx_id"))
    return ED_PICK_FIELD  # остаёмся в подменю чека


async def edit_receipt_add(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    ctx.user_data["receipt_tx"] = ctx.user_data.get("edit_tx_id")
    # Заменяем: старые вложения удалим только после успешной загрузки нового.
    atts = ctx.user_data.get("edit_receipt_atts") or []
    ctx.user_data["receipt_replace_ids"] = [a["id"] for a in atts]
    await ctx.bot.send_message(
        q.message.chat_id,
        "📎 Пришлите фото чека одним сообщением или нажмите «⏭ Пропустить».",
        reply_markup=RECEIPT_KB,
    )
    return RC_PHOTO


async def edit_receipt_delete(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    atts = ctx.user_data.get("edit_receipt_atts") or fetch_attachments(ctx.user_data.get("edit_tx_id"))
    ok = bool(atts) and all(delete_attachment(a["id"]) for a in atts)
    await q.edit_message_text("🗑 Чек удалён." if ok else "❌ Не удалось удалить чек.")
    return ConversationHandler.END


async def edit_value_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    value = q.data.split(":", 1)[1]
    if value == "__manual__":
        field = ctx.user_data.get("edit_field", "")
        prompts = {
            "category":    "📂 Введите категорию:",
            "destination": "🏪 Введите место:",
            "account":     "🏦 Введите счёт:",
        }
        await q.edit_message_text(prompts.get(field, "Введите значение:"))
        return ED_VALUE
    return await _apply_edit(update, ctx, value)


async def edit_value_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    field = ctx.user_data.get("edit_field")
    if field == "amount":
        try:
            text = str(float(text.replace(",", ".")))
        except ValueError:
            await update.message.reply_text("Введите число, например: 45.50")
            return ED_VALUE
    elif field == "tags":
        tags = [t.strip() for t in text.split(",") if t.strip()]
        return await _apply_edit(update, ctx, tags)
    return await _apply_edit(update, ctx, text)


async def edit_skip(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    field = ctx.user_data.get("edit_field")
    return await _apply_edit(update, ctx, [] if field == "tags" else "")


async def _apply_edit(update: Update, ctx: ContextTypes.DEFAULT_TYPE, value):
    field = ctx.user_data.get("edit_field")
    tx_id = ctx.user_data.get("edit_tx_id")
    ok = update_transaction(tx_id, {field: value})
    reply = update.message or update.callback_query.message
    await reply.reply_text("✅ Запись обновлена." if ok else "❌ Не удалось обновить. Попробуйте снова.")
    return ConversationHandler.END


async def edit_cancel_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    await q.edit_message_text("Изменение отменено.")
    return ConversationHandler.END


# ── /budget conversation ──────────────────────────────────────────────────────

async def cmd_budget(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return ConversationHandler.END
    items = fetch_budgets_with_limits()
    if not items:
        await update.message.reply_text("📭 Бюджеты не найдены.", reply_markup=MAIN_KB)
        return ConversationHandler.END
    ctx.user_data["bg_mode"] = "budgets"
    ctx.user_data["bg_items"] = {b["name"]: b for b in items}
    await show_step(update, ctx, "📊 Выберите бюджет:",
                    _build_kb([b["name"] for b in items], cols=1))
    return BG_ITEM


async def cmd_piggy(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return ConversationHandler.END
    items = fetch_piggy_banks()
    if not items:
        await update.message.reply_text("📭 Копилки не найдены.", reply_markup=MAIN_KB)
        return ConversationHandler.END
    ctx.user_data["bg_mode"] = "piggies"
    ctx.user_data["bg_items"] = {p["name"]: p for p in items}
    await show_step(update, ctx, "🐷 Выберите копилку:",
                    _build_kb([p["name"] for p in items], cols=1))
    return BG_ITEM


async def got_bg_item(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    name = update.message.text.strip()
    item = ctx.user_data.get("bg_items", {}).get(name)
    if not item:
        return BG_ITEM
    try:
        await ctx.bot.delete_message(update.effective_chat.id, update.message.message_id)
    except Exception:
        pass
    mode = ctx.user_data.get("bg_mode")
    if mode == "budgets":
        cur = item["currency"]
        if item["limit"] is not None:
            free = item["limit"] - item["spent"]
            bar = _progress_bar(item["spent"], item["limit"])
            out = (
                f"📊 *{item['name']}*\n\n"
                f"{bar}\n\n"
                f"💸 Потрачено: `{item['spent']:.2f} {cur}`\n"
                f"🎯 Лимит: `{item['limit']:.2f} {cur}`\n"
                f"✅ Остаток: `{free:.2f} {cur}`"
            )
        elif item.get("no_current_period"):
            out = (
                f"📊 *{item['name']}*\n\n"
                f"⚠️ Лимит на текущий период ещё не создан в Firefly "
                f"(есть лимиты на другие даты этого месяца, но не на сегодня).\n"
                f"Проверь auto-budget / добавь сумму вручную в Firefly."
            )
        else:
            out = (
                f"📊 *{item['name']}*\n\n"
                f"💸 Потрачено: `{item['spent']:.2f} {cur}`\n"
                f"_(лимит на этот месяц не задан)_"
            )
    else:
        cur = item["currency"]
        if item.get("target_amount"):
            left = item["target_amount"] - item["current_amount"]
            bar = _progress_bar(item["current_amount"], item["target_amount"])
            out = (
                f"🐷 *{item['name']}*\n\n"
                f"{bar}\n\n"
                f"💰 Накоплено: `{item['current_amount']:.2f} {cur}`\n"
                f"🎯 Цель: `{item['target_amount']:.2f} {cur}`\n"
                f"⏳ Осталось: `{left:.2f} {cur}`"
            )
        else:
            out = (
                f"🐷 *{item['name']}*\n\n"
                f"💰 Накоплено: `{item['current_amount']:.2f} {cur}`\n"
                f"_(цель не задана)_"
            )
    ctx.user_data.pop("panel", None)
    await ctx.bot.send_message(update.effective_chat.id, out,
                               parse_mode="Markdown", reply_markup=MAIN_KB)
    return ConversationHandler.END


# ── /stats ─────────────────────────────────────────────────────────────────────

async def cmd_stats(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return ConversationHandler.END
    await show_step(update, ctx, "📊 Расходы за какой период?",
                    _build_kb(PERIOD_BTNS, cols=2))
    return ST_PERIOD


async def got_stats_period(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    period = PERIOD_BTN_MAP.get(update.message.text.strip())
    if not period:
        return ST_PERIOD
    try:
        await ctx.bot.delete_message(update.effective_chat.id, update.message.message_id)
    except Exception:
        pass
    ctx.user_data["st_period"] = period
    start, end = get_period_dates(period)
    cats = fetch_spending_by_category(start, end)
    if not cats:
        ctx.user_data.pop("panel", None)
        await ctx.bot.send_message(
            update.effective_chat.id,
            f"📭 Нет расходов за «{PERIOD_NAMES[period]}».",
            reply_markup=MAIN_KB,
        )
        return ConversationHandler.END
    totals: dict[str, float] = {}
    for c in cats:
        totals[c["currency"]] = totals.get(c["currency"], 0) + c["amount"]
    total_str = "  ".join(f"{amt:.0f} {cur}" for cur, amt in totals.items())
    labels = [f"{c['name']}  {c['amount']:.0f} {c['currency']}" for c in cats]
    ctx.user_data["st_cat_map"] = {lbl: c for lbl, c in zip(labels, cats)}
    await show_step(
        update, ctx,
        f"📊 *{PERIOD_NAMES[period]}*\n💸 Итого: `{total_str}`\n\nВыберите категорию:",
        _build_kb(labels, cols=1, back=True),
    )
    return ST_CAT


async def back_stats_period(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data.pop("st_period", None)
    ctx.user_data.pop("st_cat_map", None)
    await show_step(update, ctx, "📊 Расходы за какой период?",
                    _build_kb(PERIOD_BTNS, cols=2))
    return ST_PERIOD


async def got_stats_cat(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    cat = ctx.user_data.get("st_cat_map", {}).get(text)
    if not cat:
        return ST_CAT
    try:
        await ctx.bot.delete_message(update.effective_chat.id, update.message.message_id)
    except Exception:
        pass
    period = ctx.user_data.get("st_period", "month")
    start, end = get_period_dates(period)
    header = f"📂 *{cat['name']}* — `{cat['amount']:.0f} {cat['currency']}`\n\n"
    txs = fetch_category_transactions(cat["id"], start, end, limit=10)
    if txs:
        lines = []
        for tx in txs:
            dest = f" · {tx['destination']}" if tx.get("destination") else ""
            desc = f"\n    _{tx['description']}_" if tx.get("description") else ""
            lines.append(f"📅 {tx['date']}  `{tx['amount']:.0f} {tx['currency']}`{dest}{desc}")
        body = "\n".join(lines)
    else:
        body = "_(нет транзакций)_"
    ctx.user_data.pop("panel", None)
    await ctx.bot.send_message(
        update.effective_chat.id, header + body,
        parse_mode="Markdown", reply_markup=MAIN_KB,
    )
    return ConversationHandler.END


# ── /spend conversation ────────────────────────────────────────────────────────

async def spend_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return ConversationHandler.END
    if not firefly_alive():
        await update.message.reply_text("⚠️ Firefly недоступен — попробуй позже.")
        return ConversationHandler.END
    ctx.user_data.clear()  # в т.ч. сбрасывает "panel" при reentry
    args = ctx.args or []
    if args:
        try:
            ctx.user_data["amount"] = float(args[0].replace(",", "."))
        except ValueError:
            await update.message.reply_text("❌ Не понял сумму. Попробуйте: /spend 45.50 Продукты Revolut")
            return ConversationHandler.END
    if args and len(args) >= 2:
        ctx.user_data["category"] = args[1]
    if args and len(args) >= 3:
        ctx.user_data["account"] = args[2]
    if len(args) >= 4:
        ctx.user_data["description"] = " ".join(args[3:])
    return await _next_step(update, ctx)


async def _next_step(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    d = ctx.user_data
    uid = update.effective_user.id

    if "amount" not in d:
        await show_step(update, ctx, "💸 Введите сумму:", CONV_KB)
        return SP_AMOUNT

    if "category" not in d:
        cats = fetch_expense_categories()
        await show_step(update, ctx, "📂 Категория? (кнопка или напишите)", _build_kb(cats, cols=3, back=True))
        return SP_CATEGORY

    if "account" not in d:
        accs = fetch_accounts(include_savings=False)
        await show_step(update, ctx, "🏦 Счёт?", _build_kb(accs, cols=2, back=True))
        return SP_ACCOUNT

    if "destination" not in d:
        merchants = fetch_merchants_for_category(d.get("category", "")) or fetch_expense_accounts()
        await show_step(update, ctx, "🏪 Куда потратили? (кнопка, текст или пропустите)",
                        _build_kb(merchants, cols=2, back=True, skip=True))
        return SP_DESTINATION

    if "tags" not in d:
        if get_setting(uid, "ask_tags"):
            await show_step(update, ctx, "🏷 Теги? (через запятую, напр. «работа, отпуск»)",
                            _build_kb([], back=True, skip=True))
            return SP_TAGS
        d["tags"] = []  # шаг тегов выключен в настройках — пропускаем без вопроса

    if "description" not in d:
        if get_setting(uid, "ask_note"):
            await show_step(update, ctx, "📝 Заметка? (необязательно)", _build_kb([], back=True, skip=True))
            return SP_DESCRIPTION
        d["description"] = ""  # шаг заметки выключен в настройках

    return await _post_and_confirm(update, ctx)


# ── Amount ─────────────────────────────────────────────────────────────────────

async def got_amount(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip().replace(",", ".")
    try:
        val = float(text)
        if val <= 0:
            raise ValueError("не положительное")
        ctx.user_data["amount"] = val
    except ValueError:
        try:
            await ctx.bot.delete_message(update.effective_chat.id, update.message.message_id)
        except Exception:
            pass
        await show_panel(update, ctx, "❌ Введите положительное число, например: 45.50\n\n💸 Введите сумму:")
        return SP_AMOUNT
    try:
        await ctx.bot.delete_message(update.effective_chat.id, update.message.message_id)
    except Exception:
        pass
    return await _next_step(update, ctx)


# ── Category ───────────────────────────────────────────────────────────────────

async def got_category_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data["category"] = update.message.text.strip()
    try:
        await ctx.bot.delete_message(update.effective_chat.id, update.message.message_id)
    except Exception:
        pass
    return await _next_step(update, ctx)


async def back_to_amount(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.callback_query:
        await update.callback_query.answer()
    ctx.user_data.pop("amount", None)
    await show_step(update, ctx, "💸 Введите сумму:", CONV_KB)
    return SP_AMOUNT


# ── Account ────────────────────────────────────────────────────────────────────

async def got_account_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data["account"] = update.message.text.strip()
    try:
        await ctx.bot.delete_message(update.effective_chat.id, update.message.message_id)
    except Exception:
        pass
    return await _next_step(update, ctx)


async def back_to_category(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.callback_query:
        await update.callback_query.answer()
    ctx.user_data.pop("category", None)
    cats = fetch_expense_categories()
    await show_step(update, ctx, "📂 Категория? (кнопка или напишите)", _build_kb(cats, cols=3, back=True))
    return SP_CATEGORY


# ── Destination ────────────────────────────────────────────────────────────────

async def got_destination_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data["destination"] = update.message.text.strip()
    try:
        await ctx.bot.delete_message(update.effective_chat.id, update.message.message_id)
    except Exception:
        pass
    return await _next_step(update, ctx)


async def skip_destination(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.callback_query:
        await update.callback_query.answer()
    ctx.user_data["destination"] = ""
    return await _next_step(update, ctx)


async def back_to_account(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.callback_query:
        await update.callback_query.answer()
    ctx.user_data.pop("account", None)
    accs = fetch_accounts(include_savings=False)
    await show_step(update, ctx, "🏦 Счёт?", _build_kb(accs, cols=2, back=True))
    return SP_ACCOUNT


# ── Tags ───────────────────────────────────────────────────────────────────────

async def got_tags(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    raw = update.message.text.strip()
    ctx.user_data["tags"] = [t.strip() for t in raw.split(",") if t.strip()]
    try:
        await ctx.bot.delete_message(update.effective_chat.id, update.message.message_id)
    except Exception:
        pass
    return await _next_step(update, ctx)


async def skip_tags_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.callback_query:
        await update.callback_query.answer()
    ctx.user_data["tags"] = []
    return await _next_step(update, ctx)


async def back_to_destination(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.callback_query:
        await update.callback_query.answer()
    ctx.user_data.pop("destination", None)
    merchants = fetch_merchants_for_category(ctx.user_data.get("category", "")) or fetch_expense_accounts()
    await show_step(update, ctx, "🏪 Куда потратили? (кнопка, текст или пропустите)",
                    _build_kb(merchants, cols=2, back=True, skip=True))
    return SP_DESTINATION


# ── Description ────────────────────────────────────────────────────────────────

async def got_description(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data["description"] = update.message.text.strip()
    try:
        await ctx.bot.delete_message(update.effective_chat.id, update.message.message_id)
    except Exception:
        pass
    return await _post_and_confirm(update, ctx)


async def skip_description(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data["description"] = ""
    return await _post_and_confirm(update, ctx)


async def skip_note_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.callback_query:
        await update.callback_query.answer()
    ctx.user_data["description"] = ""
    return await _post_and_confirm(update, ctx)


async def back_to_tags(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.callback_query:
        await update.callback_query.answer()
    ctx.user_data.pop("tags", None)
    # Если шаг тегов выключен — «Назад» из заметки ведёт на шаг «Куда потратили».
    if not get_setting(update.effective_user.id, "ask_tags"):
        return await back_to_destination(update, ctx)
    await show_step(update, ctx, "🏷 Теги? (через запятую)", _build_kb([], back=True, skip=True))
    return SP_TAGS


# ── Post & confirm ─────────────────────────────────────────────────────────────

async def _post_and_confirm(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    d = ctx.user_data
    tx_dt = update.message.date if update.message else datetime.now(timezone.utc)
    ok, tx_id = post_transaction(
        d["amount"],
        d.get("description", ""),
        d["category"],
        d["account"],
        destination=d.get("destination", ""),
        tags=d.get("tags", []),
        tx_dt=tx_dt,
    )
    chat_id = update.effective_chat.id
    if ok and tx_id:
        dest_str = f" → {d['destination']}" if d.get("destination") else ""
        tags_str = f"\n🏷 {', '.join(d['tags'])}" if d.get("tags") else ""
        note     = f'\n📝 "{d["description"]}"' if d.get("description") else ""
        await show_panel(
            update, ctx,
            f"✅ *{d['amount']}* · {d['category']}{dest_str} · {d['account']}{tags_str}{note}",
            reply_markup=tx_action_keyboard(tx_id),
            parse_mode="Markdown",
        )
        log.info("Транзакция создана: %s %s %s", d["amount"], d["category"], d["account"])
        ctx.user_data.pop("panel", None)
        # Если включено «Предлагать фото чека» — переходим к шагу вложения.
        if get_setting(update.effective_user.id, "ask_receipt"):
            ctx.user_data["receipt_tx"] = tx_id
            await ctx.bot.send_message(
                chat_id,
                "📎 Пришлите фото чека одним сообщением или нажмите «⏭ Пропустить».",
                reply_markup=RECEIPT_KB,
            )
            return RC_PHOTO
        await ctx.bot.send_message(chat_id, "Записано ✓", reply_markup=MAIN_KB)
        return ConversationHandler.END

    await show_panel(update, ctx, "❌ Ошибка при сохранении. Проверьте логи на Pi.")
    ctx.user_data.pop("panel", None)
    await ctx.bot.send_message(chat_id, "Не сохранено. Попробуйте ещё раз.", reply_markup=MAIN_KB)
    return ConversationHandler.END


def _has_pending_entry(ctx: ContextTypes.DEFAULT_TYPE) -> bool:
    """Есть ли начатая, но не сохранённая транзакция (что-то, что жалко потерять)."""
    d = ctx.user_data
    return bool(d.get("amount") or d.get("in_amount") or d.get("tr_amount"))


def _needs_cancel_confirm(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> bool:
    # Переспрашиваем, только если это включено И есть что терять.
    return get_setting(update.effective_user.id, "confirm_cancel") and _has_pending_entry(ctx)


async def _do_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Реальная отмена: гасит панель, чистит состояние, возвращает главное меню."""
    panel = ctx.user_data.get("panel")
    ctx.user_data.clear()
    if panel:
        try:
            await ctx.bot.edit_message_text("❌", chat_id=panel[0], message_id=panel[1])
        except Exception:
            pass
    await ctx.bot.send_message(update.effective_chat.id, "Отменено.", reply_markup=MAIN_KB)
    return ConversationHandler.END


async def cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    # Нижняя кнопка «❌ Отмена» (или /cancel). При включённом confirm_cancel —
    # переспрашиваем, а не стираем начатую запись молча.
    if _needs_cancel_confirm(update, ctx):
        await update.message.reply_text(
            "⚠️ Отменить запись транзакции? Введённые данные пропадут.",
            reply_markup=CANCEL_CONFIRM_KB,
        )
        return None  # остаёмся на текущем шаге
    return await _do_cancel(update, ctx)


async def conv_cancel_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if _needs_cancel_confirm(update, ctx):
        await ctx.bot.send_message(
            q.message.chat_id,
            "⚠️ Отменить запись транзакции? Введённые данные пропадут.",
            reply_markup=CANCEL_CONFIRM_KB,
        )
        return None  # остаёмся на текущем шаге
    return await _do_cancel(update, ctx)


async def cancel_yes_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    try:
        await q.delete_message()  # убираем сам вопрос-подтверждение
    except Exception:
        pass
    return await _do_cancel(update, ctx)


async def cancel_no_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer("Продолжаем")
    try:
        await q.delete_message()  # убираем вопрос, шаг остаётся на месте
    except Exception:
        pass
    return None  # остаёмся на текущем шаге


# ── Фото чека (attachment в Firefly) ────────────────────────────────────────────
# Просто вложение к транзакции: без OCR/категоризации. Точки входа в приём фото (RC_PHOTO):
#   1) шаг после сохранения расхода, если включено ask_receipt (внутри spend-conv);
#   2) пункт «📎 Чек» внутри «Изменить» → «Добавить/Заменить» (внутри edit-conv).
# Просмотр чека — кнопка «👁 Чек» в «Последних» и «Посмотреть» в «Изменить».

async def _send_receipts(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int, tx_id: str) -> None:
    """Скачивает вложения транзакции из Firefly и отправляет их пользователю."""
    atts = fetch_attachments(tx_id)
    if not atts:
        await ctx.bot.send_message(chat_id, "📎 Чека нет.")
        return
    sent = 0
    for a in atts:
        content = download_attachment(a["id"])
        if not content:
            continue
        fname = a.get("filename", "receipt")
        if fname.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
            await ctx.bot.send_photo(chat_id, photo=BytesIO(content))
        else:
            await ctx.bot.send_document(chat_id, document=BytesIO(content), filename=fname)
        sent += 1
    if not sent:
        await ctx.bot.send_message(chat_id, "❌ Не удалось загрузить чек из Firefly.")


async def view_receipt(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Просмотр чека из «Последних» (кнопка «👁 Чек»)."""
    q = update.callback_query
    if not authorized(update):
        await q.answer()
        return
    await q.answer()
    await _send_receipts(ctx, q.message.chat_id, q.data.split(":", 1)[1])


async def _finish_receipt(update: Update, ctx: ContextTypes.DEFAULT_TYPE, text: str):
    ctx.user_data.pop("receipt_tx", None)
    ctx.user_data.pop("receipt_replace_ids", None)  # на skip старый чек не трогаем
    await ctx.bot.send_message(update.effective_chat.id, text, reply_markup=MAIN_KB)
    return ConversationHandler.END


async def receipt_got_photo(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if msg.photo:                        # берём самое крупное превью
        file_id, filename = msg.photo[-1].file_id, "receipt.jpg"
    elif msg.document:                   # картинка, присланная файлом
        file_id, filename = msg.document.file_id, (msg.document.file_name or "receipt")
    else:
        await msg.reply_text("Это не фото. Пришлите фото чека или нажмите «⏭ Пропустить».")
        return RC_PHOTO

    tx_id = ctx.user_data.get("receipt_tx")
    if not tx_id:
        return await _finish_receipt(
            update, ctx,
            "⚠️ Потерял привязку к транзакции. Откройте её в «📋 Последние» → «✏️ Изменить» → «📎 Чек».",
        )
    try:
        tg_file = await ctx.bot.get_file(file_id)
        content = bytes(await tg_file.download_as_bytearray())
    except Exception as e:
        log.warning("Не удалось скачать фото чека: %s", e)
        await msg.reply_text("Не смог скачать фото. Попробуйте ещё раз или «⏭ Пропустить».")
        return RC_PHOTO

    journal_id = fetch_journal_id(tx_id)
    if not journal_id:
        return await _finish_receipt(update, ctx, "❌ Не нашёл транзакцию в Firefly — чек не прикреплён.")
    if upload_attachment(journal_id, content, filename, title="Чек"):
        log.info("Чек прикреплён к journal %s (%d байт)", journal_id, len(content))
        # Замена: старые вложения удаляем только после успешной загрузки нового.
        for old_id in ctx.user_data.get("receipt_replace_ids", []):
            delete_attachment(old_id)
        return await _finish_receipt(update, ctx, "📎 Чек прикреплён ✓")
    return await _finish_receipt(update, ctx, "❌ Не удалось прикрепить чек. Проверьте логи на Pi.")


async def receipt_skip(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    return await _finish_receipt(update, ctx, "Готово ✓")


async def receipt_wrong_input(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Пришлите фото чека или нажмите «⏭ Пропустить».")
    return RC_PHOTO


# ── /income conversation ───────────────────────────────────────────────────────

# _in_desc_keyboard удалена — навигация через нижнюю клавиатуру.


async def income_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return ConversationHandler.END
    if not firefly_alive():
        await update.message.reply_text("⚠️ Firefly недоступен — попробуй позже.")
        return ConversationHandler.END
    ctx.user_data.clear()
    args = ctx.args or []
    if args:
        try:
            ctx.user_data["in_amount"] = float(args[0].replace(",", "."))
        except ValueError:
            await update.message.reply_text("❌ Не понял сумму. Попробуйте: /income 5000 Зарплата Revolut")
            return ConversationHandler.END
    if len(args) >= 2:
        ctx.user_data["in_source"] = args[1]
    if len(args) >= 3:
        ctx.user_data["in_account"] = args[2]
    if len(args) >= 4:
        ctx.user_data["in_desc"] = " ".join(args[3:])
    return await _income_next(update, ctx)


async def _income_next(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    d = ctx.user_data

    if "in_amount" not in d:
        await show_step(update, ctx, "💰 Введите сумму:", CONV_KB)
        return IN_AMOUNT

    if "in_source" not in d:
        srcs = fetch_revenue_accounts()
        await show_step(update, ctx, "📥 Источник дохода? (кнопка или напишите)", _build_kb(srcs, cols=2, back=True))
        return IN_SOURCE

    if "in_account" not in d:
        accs = fetch_accounts(include_savings=False)
        await show_step(update, ctx, "🏦 На какой счёт?", _build_kb(accs, cols=2, back=True))
        return IN_ACCOUNT

    if "in_desc" not in d:
        await show_step(update, ctx, "📝 Заметка? (необязательно)", _build_kb([], back=True, skip=True))
        return IN_DESC

    return await _income_post_confirm(update, ctx)


async def got_in_amount(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip().replace(",", ".")
    try:
        val = float(text)
        if val <= 0:
            raise ValueError
        ctx.user_data["in_amount"] = val
    except ValueError:
        try:
            await ctx.bot.delete_message(update.effective_chat.id, update.message.message_id)
        except Exception:
            pass
        await show_panel(update, ctx, "❌ Введите положительное число, например: 5000\n\n💰 Введите сумму:")
        return IN_AMOUNT
    try:
        await ctx.bot.delete_message(update.effective_chat.id, update.message.message_id)
    except Exception:
        pass
    return await _income_next(update, ctx)


async def got_in_source_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data["in_source"] = update.message.text.strip()
    try:
        await ctx.bot.delete_message(update.effective_chat.id, update.message.message_id)
    except Exception:
        pass
    return await _income_next(update, ctx)


async def back_in_amount(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.callback_query:
        await update.callback_query.answer()
    ctx.user_data.pop("in_amount", None)
    await show_step(update, ctx, "💰 Введите сумму:", CONV_KB)
    return IN_AMOUNT


async def got_in_account_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data["in_account"] = update.message.text.strip()
    try:
        await ctx.bot.delete_message(update.effective_chat.id, update.message.message_id)
    except Exception:
        pass
    return await _income_next(update, ctx)


async def back_in_source(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.callback_query:
        await update.callback_query.answer()
    ctx.user_data.pop("in_source", None)
    srcs = fetch_revenue_accounts()
    await show_step(update, ctx, "📥 Источник дохода? (кнопка или напишите)", _build_kb(srcs, cols=2, back=True))
    return IN_SOURCE


async def got_in_desc(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data["in_desc"] = update.message.text.strip()
    try:
        await ctx.bot.delete_message(update.effective_chat.id, update.message.message_id)
    except Exception:
        pass
    return await _income_post_confirm(update, ctx)


async def skip_in_note_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.callback_query:
        await update.callback_query.answer()
    ctx.user_data["in_desc"] = ""
    return await _income_post_confirm(update, ctx)


async def back_in_account(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.callback_query:
        await update.callback_query.answer()
    ctx.user_data.pop("in_account", None)
    accs = fetch_accounts(include_savings=False)
    await show_step(update, ctx, "🏦 На какой счёт?", _build_kb(accs, cols=2, back=True))
    return IN_ACCOUNT


async def _income_post_confirm(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    d = ctx.user_data
    tx_dt = update.message.date if update.message else datetime.now(timezone.utc)
    ok, tx_id = post_income(
        d["in_amount"], d.get("in_desc", ""),
        d["in_source"], d["in_account"],
        tx_dt=tx_dt,
    )
    chat_id = update.effective_chat.id
    if ok and tx_id:
        note = f'\n📝 "{d["in_desc"]}"' if d.get("in_desc") else ""
        await show_panel(
            update, ctx,
            f"✅ *+{d['in_amount']}* · {d['in_source']} → {d['in_account']}{note}",
            reply_markup=tx_delete_only_keyboard(tx_id),
            parse_mode="Markdown",
        )
        log.info("Доход создан: %s %s → %s", d["in_amount"], d["in_source"], d["in_account"])
    else:
        await show_panel(update, ctx, "❌ Ошибка при сохранении. Проверьте логи на Pi.")
    ctx.user_data.pop("panel", None)
    await ctx.bot.send_message(chat_id, "Записано ✓", reply_markup=MAIN_KB)
    return ConversationHandler.END


# ── /transfer conversation ─────────────────────────────────────────────────────

# _tr_desc_keyboard удалена — навигация через нижнюю клавиатуру.


async def transfer_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return ConversationHandler.END
    if not firefly_alive():
        await update.message.reply_text("⚠️ Firefly недоступен — попробуй позже.")
        return ConversationHandler.END
    ctx.user_data.clear()
    args = ctx.args or []
    if args:
        try:
            ctx.user_data["tr_amount"] = float(args[0].replace(",", "."))
        except ValueError:
            await update.message.reply_text("❌ Не понял сумму. Попробуйте: /transfer 1000 Revolut Swedbank")
            return ConversationHandler.END
    if len(args) >= 2:
        ctx.user_data["tr_from"] = args[1]
    if len(args) >= 3:
        ctx.user_data["tr_to"] = args[2]
    if len(args) >= 4:
        ctx.user_data["tr_desc"] = " ".join(args[3:])
    return await _transfer_next(update, ctx)


async def _transfer_next(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    d = ctx.user_data

    if "tr_amount" not in d:
        await show_step(update, ctx, "💸 Введите сумму:", CONV_KB)
        return TR_AMOUNT

    if "tr_from" not in d:
        accs = fetch_accounts()
        await show_step(update, ctx, "🏦 Откуда?", _build_kb(accs, cols=2, back=True))
        return TR_FROM

    if "tr_to" not in d:
        accs = [a for a in fetch_accounts() if a != d["tr_from"]]
        await show_step(update, ctx, "🏦 Куда?", _build_kb(accs, cols=2, back=True))
        return TR_TO

    if "tr_desc" not in d:
        await show_step(update, ctx, "📝 Заметка? (необязательно)", _build_kb([], back=True, skip=True))
        return TR_DESC

    return await _transfer_post_confirm(update, ctx)


async def got_tr_amount(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip().replace(",", ".")
    try:
        val = float(text)
        if val <= 0:
            raise ValueError
        ctx.user_data["tr_amount"] = val
    except ValueError:
        try:
            await ctx.bot.delete_message(update.effective_chat.id, update.message.message_id)
        except Exception:
            pass
        await show_panel(update, ctx, "❌ Введите положительное число, например: 1000\n\n💸 Введите сумму:")
        return TR_AMOUNT
    try:
        await ctx.bot.delete_message(update.effective_chat.id, update.message.message_id)
    except Exception:
        pass
    return await _transfer_next(update, ctx)


async def got_tr_from_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data["tr_from"] = update.message.text.strip()
    try:
        await ctx.bot.delete_message(update.effective_chat.id, update.message.message_id)
    except Exception:
        pass
    return await _transfer_next(update, ctx)


async def back_tr_amount(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.callback_query:
        await update.callback_query.answer()
    ctx.user_data.pop("tr_amount", None)
    await show_step(update, ctx, "💸 Введите сумму:", CONV_KB)
    return TR_AMOUNT


async def got_tr_to_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data["tr_to"] = update.message.text.strip()
    try:
        await ctx.bot.delete_message(update.effective_chat.id, update.message.message_id)
    except Exception:
        pass
    return await _transfer_next(update, ctx)


async def back_tr_from(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.callback_query:
        await update.callback_query.answer()
    ctx.user_data.pop("tr_from", None)
    accs = fetch_accounts()
    await show_step(update, ctx, "🏦 Откуда?", _build_kb(accs, cols=2, back=True))
    return TR_FROM


async def got_tr_desc(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data["tr_desc"] = update.message.text.strip()
    try:
        await ctx.bot.delete_message(update.effective_chat.id, update.message.message_id)
    except Exception:
        pass
    return await _transfer_post_confirm(update, ctx)


async def skip_tr_note_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.callback_query:
        await update.callback_query.answer()
    ctx.user_data["tr_desc"] = ""
    return await _transfer_post_confirm(update, ctx)


async def back_tr_from_to(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.callback_query:
        await update.callback_query.answer()
    ctx.user_data.pop("tr_to", None)
    accs = [a for a in fetch_accounts() if a != ctx.user_data.get("tr_from")]
    await show_step(update, ctx, "🏦 Куда?", _build_kb(accs, cols=2, back=True))
    return TR_TO


async def _transfer_post_confirm(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    d = ctx.user_data
    tx_dt = update.message.date if update.message else datetime.now(timezone.utc)
    ok, tx_id = post_transfer(
        d["tr_amount"], d.get("tr_desc", ""),
        d["tr_from"], d["tr_to"],
        tx_dt=tx_dt,
    )
    chat_id = update.effective_chat.id
    if ok and tx_id:
        note = f'\n📝 "{d["tr_desc"]}"' if d.get("tr_desc") else ""
        await show_panel(
            update, ctx,
            f"✅ *{d['tr_amount']}* · {d['tr_from']} → {d['tr_to']}{note}",
            reply_markup=tx_delete_only_keyboard(tx_id),
            parse_mode="Markdown",
        )
        log.info("Перевод создан: %s %s → %s", d["tr_amount"], d["tr_from"], d["tr_to"])
    else:
        await show_panel(update, ctx, "❌ Ошибка при сохранении. Проверьте логи на Pi.")
    ctx.user_data.pop("panel", None)
    await ctx.bot.send_message(chat_id, "Записано ✓", reply_markup=MAIN_KB)
    return ConversationHandler.END


# ── Ночной перезапуск ──────────────────────────────────────────────────────────

async def nightly_restart(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Ежедневно в 00:00 по серверному времени посылает себе SIGTERM.
    Systemd (Restart=always) автоматически поднимает бот заново —
    все незавершённые диалоги и user_data очищаются.
    """
    log.info("Ночной перезапуск бота для очистки состояния диалогов...")
    os.kill(os.getpid(), signal.SIGTERM)


# ── Main ───────────────────────────────────────────────────────────────────────

def main():
    if not TELEGRAM_TOKEN:
        raise RuntimeError("TELEGRAM_TOKEN не задан в .env")
    if not FIREFLY_TOKEN:
        raise RuntimeError("FIREFLY_TOKEN не задан в .env")
    if ALLOWED_USER_IDS == {0}:
        raise RuntimeError("ALLOWED_USER_IDS не задан в .env")

    load_settings()  # читаем персональные настройки с диска в кэш

    app = Application.builder().application_class(I18nApplication).bot(I18nBot(TELEGRAM_TOKEN)).build()

    _nav = filters.Regex(f"^({BTN_CANCEL}|{BTN_BACK}|{BTN_SKIP})$")  # навигация — не передаём в catch-all

    spend_conv = ConversationHandler(
        entry_points=[
            CommandHandler("spend", spend_start),
            MessageHandler(filters.Regex(f"^{BTN_SPEND}$"), spend_start),
        ],
        states={
            SP_AMOUNT: [
                MessageHandler(filters.Regex(f"^{BTN_SPEND}$"), spend_start),
                MessageHandler(filters.TEXT & ~filters.COMMAND & ~_nav, got_amount),
            ],
            SP_CATEGORY: [
                MessageHandler(filters.Regex(f"^{BTN_BACK}$"),   back_to_amount),
                MessageHandler(filters.TEXT & ~filters.COMMAND & ~_nav, got_category_text),
            ],
            SP_ACCOUNT: [
                MessageHandler(filters.Regex(f"^{BTN_BACK}$"),   back_to_category),
                MessageHandler(filters.TEXT & ~filters.COMMAND & ~_nav, got_account_text),
            ],
            SP_DESTINATION: [
                MessageHandler(filters.Regex(f"^{BTN_SKIP}$"),   skip_destination),
                MessageHandler(filters.Regex(f"^{BTN_BACK}$"),   back_to_account),
                MessageHandler(filters.TEXT & ~filters.COMMAND & ~_nav, got_destination_text),
            ],
            SP_TAGS: [
                MessageHandler(filters.Regex(f"^{BTN_SKIP}$"),   skip_tags_button),
                MessageHandler(filters.Regex(f"^{BTN_BACK}$"),   back_to_destination),
                MessageHandler(filters.TEXT & ~filters.COMMAND & ~_nav, got_tags),
            ],
            SP_DESCRIPTION: [
                MessageHandler(filters.Regex(f"^{BTN_SKIP}$"),   skip_note_button),
                MessageHandler(filters.Regex(f"^{BTN_BACK}$"),   back_to_tags),
                CommandHandler("skip", skip_description),
                MessageHandler(filters.TEXT & ~filters.COMMAND & ~_nav, got_description),
            ],
            RC_PHOTO: [
                MessageHandler(filters.Regex(f"^({BTN_SKIP}|{BTN_CANCEL})$"), receipt_skip),
                MessageHandler(filters.PHOTO | filters.Document.IMAGE, receipt_got_photo),
                MessageHandler(filters.TEXT & ~filters.COMMAND & ~_nav, receipt_wrong_input),
            ],
        },
        fallbacks=[
            CommandHandler("cancel", cancel),
            MessageHandler(filters.Regex(f"^{BTN_CANCEL}$"), cancel),
            CallbackQueryHandler(conv_cancel_button, pattern=r"^conv_cancel$"),
            CallbackQueryHandler(cancel_yes_button,  pattern=r"^cancel_yes$"),
            CallbackQueryHandler(cancel_no_button,   pattern=r"^cancel_no$"),
        ],
        allow_reentry=True,
    )

    edit_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(edit_start, pattern=r"^edit:")],
        states={
            ED_PICK_FIELD: [
                CallbackQueryHandler(edit_pick_field,     pattern=r"^editfield:"),
                CallbackQueryHandler(edit_receipt_view,   pattern=r"^rcptview$"),
                CallbackQueryHandler(edit_receipt_add,    pattern=r"^rcptadd$"),
                CallbackQueryHandler(edit_receipt_delete, pattern=r"^rcptdel$"),
                CallbackQueryHandler(edit_cancel_button,  pattern=r"^editcancel$"),
            ],
            RC_PHOTO: [
                MessageHandler(filters.Regex(f"^({BTN_SKIP}|{BTN_CANCEL})$"), receipt_skip),
                MessageHandler(filters.PHOTO | filters.Document.IMAGE, receipt_got_photo),
                MessageHandler(filters.TEXT & ~filters.COMMAND & ~_nav, receipt_wrong_input),
            ],
            ED_VALUE: [
                CallbackQueryHandler(edit_value_button, pattern=r"^editval:"),
                CommandHandler("skip", edit_skip),
                MessageHandler(filters.TEXT & ~filters.COMMAND, edit_value_text),
            ],
        },
        fallbacks=[CommandHandler("cancel", cancel), CallbackQueryHandler(conv_cancel_button, pattern=r"^conv_cancel$")],
        allow_reentry=True,
    )

    budget_conv = ConversationHandler(
        entry_points=[
            CommandHandler("budget", cmd_budget),
            MessageHandler(filters.Regex(f"^{BTN_BUDGET}$"), cmd_budget),
            CommandHandler("piggy",  cmd_piggy),
            MessageHandler(filters.Regex(f"^{BTN_PIGGY}$"),  cmd_piggy),
        ],
        states={
            BG_ITEM: [
                MessageHandler(filters.TEXT & ~filters.COMMAND & ~_nav, got_bg_item),
            ],
        },
        fallbacks=[
            CommandHandler("cancel", cancel),
            MessageHandler(filters.Regex(f"^{BTN_CANCEL}$"), cancel),
        ],
        allow_reentry=True,
    )

    stats_conv = ConversationHandler(
        entry_points=[
            CommandHandler("stats", cmd_stats),
            MessageHandler(filters.Regex(f"^{BTN_STATS}$"), cmd_stats),
        ],
        states={
            ST_PERIOD: [
                MessageHandler(filters.TEXT & ~filters.COMMAND & ~_nav, got_stats_period),
            ],
            ST_CAT: [
                MessageHandler(filters.Regex(f"^{BTN_BACK}$"), back_stats_period),
                MessageHandler(filters.TEXT & ~filters.COMMAND & ~_nav, got_stats_cat),
            ],
        },
        fallbacks=[
            CommandHandler("cancel", cancel),
            MessageHandler(filters.Regex(f"^{BTN_CANCEL}$"), cancel),
        ],
        allow_reentry=True,
    )

    income_conv = ConversationHandler(
        entry_points=[
            CommandHandler("income", income_start),
            MessageHandler(filters.Regex(f"^{BTN_INCOME}$"), income_start),
        ],
        states={
            IN_AMOUNT: [
                MessageHandler(filters.Regex(f"^{BTN_INCOME}$"), income_start),
                MessageHandler(filters.TEXT & ~filters.COMMAND & ~_nav, got_in_amount),
            ],
            IN_SOURCE: [
                MessageHandler(filters.Regex(f"^{BTN_BACK}$"),   back_in_amount),
                MessageHandler(filters.TEXT & ~filters.COMMAND & ~_nav, got_in_source_text),
            ],
            IN_ACCOUNT: [
                MessageHandler(filters.Regex(f"^{BTN_BACK}$"),   back_in_source),
                MessageHandler(filters.TEXT & ~filters.COMMAND & ~_nav, got_in_account_text),
            ],
            IN_DESC: [
                MessageHandler(filters.Regex(f"^{BTN_SKIP}$"),   skip_in_note_button),
                MessageHandler(filters.Regex(f"^{BTN_BACK}$"),   back_in_account),
                MessageHandler(filters.TEXT & ~filters.COMMAND & ~_nav, got_in_desc),
            ],
        },
        fallbacks=[
            CommandHandler("cancel", cancel),
            MessageHandler(filters.Regex(f"^{BTN_CANCEL}$"), cancel),
            CallbackQueryHandler(conv_cancel_button, pattern=r"^conv_cancel$"),
            CallbackQueryHandler(cancel_yes_button,  pattern=r"^cancel_yes$"),
            CallbackQueryHandler(cancel_no_button,   pattern=r"^cancel_no$"),
        ],
        allow_reentry=True,
    )

    transfer_conv = ConversationHandler(
        entry_points=[
            CommandHandler("transfer", transfer_start),
            MessageHandler(filters.Regex(f"^{BTN_TRANSFER}$"), transfer_start),
        ],
        states={
            TR_AMOUNT: [
                MessageHandler(filters.Regex(f"^{BTN_TRANSFER}$"), transfer_start),
                MessageHandler(filters.TEXT & ~filters.COMMAND & ~_nav, got_tr_amount),
            ],
            TR_FROM: [
                MessageHandler(filters.Regex(f"^{BTN_BACK}$"),   back_tr_amount),
                MessageHandler(filters.TEXT & ~filters.COMMAND & ~_nav, got_tr_from_text),
            ],
            TR_TO: [
                MessageHandler(filters.Regex(f"^{BTN_BACK}$"),   back_tr_from),
                MessageHandler(filters.TEXT & ~filters.COMMAND & ~_nav, got_tr_to_text),
            ],
            TR_DESC: [
                MessageHandler(filters.Regex(f"^{BTN_SKIP}$"),   skip_tr_note_button),
                MessageHandler(filters.Regex(f"^{BTN_BACK}$"),   back_tr_from_to),
                MessageHandler(filters.TEXT & ~filters.COMMAND & ~_nav, got_tr_desc),
            ],
        },
        fallbacks=[
            CommandHandler("cancel", cancel),
            MessageHandler(filters.Regex(f"^{BTN_CANCEL}$"), cancel),
            CallbackQueryHandler(conv_cancel_button, pattern=r"^conv_cancel$"),
            CallbackQueryHandler(cancel_yes_button,  pattern=r"^cancel_yes$"),
            CallbackQueryHandler(cancel_no_button,   pattern=r"^cancel_no$"),
        ],
        allow_reentry=True,
    )

    app.add_handler(CommandHandler("start",    cmd_start))
    app.add_handler(CommandHandler("help",     cmd_help))
    app.add_handler(CommandHandler("recent",   cmd_recent))
    app.add_handler(CommandHandler("settings", cmd_settings))
    # Кнопки постоянного меню (вне диалогов): запускают те же действия.
    app.add_handler(MessageHandler(filters.Regex(f"^{BTN_HELP}$"),   cmd_help))
    app.add_handler(MessageHandler(filters.Regex(f"^{BTN_RECENT}$"), cmd_recent))
    app.add_handler(spend_conv)
    app.add_handler(income_conv)
    app.add_handler(transfer_conv)
    app.add_handler(edit_conv)
    app.add_handler(budget_conv)
    app.add_handler(stats_conv)
    app.add_handler(CallbackQueryHandler(delete_start,   pattern=r"^del:"))
    app.add_handler(CallbackQueryHandler(delete_confirm, pattern=r"^delconfirm:"))
    app.add_handler(CallbackQueryHandler(delete_cancel,  pattern=r"^delcancel:"))
    app.add_handler(CallbackQueryHandler(view_receipt,   pattern=r"^viewrcpt:"))
    app.add_handler(CallbackQueryHandler(help_answer,    pattern=r"^help:"))
    app.add_handler(CallbackQueryHandler(help_back,      pattern=r"^helpback$"))
    app.add_handler(CallbackQueryHandler(settings_toggle, pattern=r"^set:"))
    app.add_handler(CallbackQueryHandler(settings_done,   pattern=r"^setdone$"))

    # Ночной перезапуск в 00:00 серверного времени.
    # Требует Restart=always в finance-bot.service — иначе бот просто остановится.
    app.job_queue.run_daily(nightly_restart, time=dtime(hour=0, minute=0, second=0))

    log.info("ExampleFinanceBot запущен...")
    app.run_polling(drop_pending_updates=True)  # после перезапуска — чистый старт


if __name__ == "__main__":
    main()
