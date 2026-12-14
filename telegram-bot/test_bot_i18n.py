"""Язык бота: английский по умолчанию, русский тумблером в /settings.

2026-12-13. Перевод стоит на границе с Telegram (I18nBot / I18nApplication),
обработчики по-прежнему работают с русскими строками. Тесты держат:

1. Покрытие: каждая русская строка интерфейса в bot.py (константы и f-строки,
   кроме логов и данных) есть в i18n_en.json. Новая строка без перевода
   роняет тест, а не остаётся тихо русской в английском боте.
2. Кнопки ходят туда и обратно: английская подпись нажатой кнопки
   превращается в ту русскую, которую ждут filters.Regex.
3. Русский режим — без изменений: переводчик ничего не трогает.

Сеть и Telegram не нужны: проверяются переводчик, разметка и апдейты PTB.
"""

import ast
import asyncio
import json
import os
import re
import tempfile
import threading
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
os.environ.setdefault("SETTINGS_FILE", os.path.join(tempfile.mkdtemp(), "bot-settings.json"))

import importlib.util
spec = importlib.util.spec_from_file_location("bot", HERE / "bot.py")
bot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bot)

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, Update
from telegram.ext import ExtBot

CYR = re.compile(r"[А-Яа-яЁё]")
# Не интерфейс: фильтр по названиям категорий Firefly, имя вложения в Firefly,
# ошибки запуска (видны только в логе на Pi), регулярка самого переводчика.
NOT_UI = {"[А-Яа-яЁё]", "Зарплата", "Аренда", "Чек", "TELEGRAM_TOKEN не задан в .env",
          "FIREFLY_TOKEN не задан в .env", "ALLOWED_USER_IDS не задан в .env"}
EN_USER, RU_USER = 111, 222


def ui_strings():
    """Все русские строки интерфейса из bot.py (по строкам сообщений)."""
    tree = ast.parse((HERE / "bot.py").read_text("utf-8"))
    skip = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Call):
            f = n.func
            name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
            owner = getattr(getattr(f, "value", None), "id", "")
            if (owner in ("log", "logging") and name in ("info", "warning", "error", "debug", "exception")) or name == "print":
                skip.update(id(s) for s in ast.walk(n))
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Module, ast.ClassDef)) and n.body \
                and isinstance(n.body[0], ast.Expr) and isinstance(getattr(n.body[0], "value", None), ast.Constant):
            skip.add(id(n.body[0].value))
    out = set()
    for n in ast.walk(tree):
        if id(n) in skip:
            continue
        if isinstance(n, ast.JoinedStr):
            skip.update(id(v) for v in n.values)
            tpl = "".join(v.value if isinstance(v, ast.Constant) else "{}" for v in n.values)
            out.update(s.strip() for s in tpl.split("\n") if CYR.search(s))
    for n in ast.walk(tree):
        if id(n) not in skip and isinstance(n, ast.Constant) and isinstance(n.value, str):
            out.update(s.strip() for s in n.value.split("\n") if CYR.search(s))
    return out


class BotI18nTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        bot.set_setting(RU_USER, "lang_ru", True)

    def test_every_ui_string_translated(self):
        missing = sorted(s for s in ui_strings() if s not in bot.I18N_EN and s not in NOT_UI)
        self.assertEqual(missing, [], "русские строки без перевода — добавьте в telegram-bot/i18n_en.json")

    def test_no_dead_keys_and_no_russian_values(self):
        used = ui_strings()
        self.assertEqual(sorted(k for k in bot.I18N_EN if k not in used), [], "ключи, которых нет в bot.py")
        for k, v in bot.I18N_EN.items():
            self.assertIsNone(CYR.search(v), f"{k!r} → {v!r}")
            self.assertEqual(k.count("{}"), v.count("{}"), k)

    def test_default_english_and_toggle(self):
        self.assertEqual(bot.user_lang(EN_USER), "en")
        self.assertEqual(bot.user_lang(RU_USER), "ru")
        self.assertEqual(bot.user_lang(None), "en")

    def test_message_lines_and_templates(self):
        tr = lambda s: bot.tr_text(s, "en")
        self.assertEqual(tr(bot.SETTINGS_INTRO).count("\n"), bot.SETTINGS_INTRO.count("\n"))
        self.assertIsNone(CYR.search(tr(bot.SETTINGS_INTRO)))
        self.assertIsNone(CYR.search(tr(bot.HELP_TOPICS["spend"]["a"])))
        self.assertEqual(tr("📭 Нет расходов за «Этот месяц»."), "📭 No expenses for “This month”.")
        self.assertEqual(tr("💸 Потрачено: `12.50 EUR`"), "💸 Spent: `12.50 EUR`")
        self.assertEqual(tr("📊 *Прошлый месяц*"), "📊 *Last month*")
        self.assertEqual(tr("✅ Спрашивать теги"), "✅ Ask for tags")
        # данные Firefly не трогаем
        self.assertEqual(tr("Продукты"), "Продукты")
        self.assertEqual(tr("📊 *Продукты*"), "📊 *Продукты*")
        self.assertEqual(bot.tr_text(bot.SETTINGS_INTRO, "ru"), bot.SETTINGS_INTRO)

    def test_every_button_round_trips(self):
        buttons = [getattr(bot, n) for n in dir(bot) if n.startswith("BTN_")] + list(bot.PERIOD_NAMES.values())
        for ru in buttons:
            en = bot.tr_text(ru, "en")
            self.assertIsNone(CYR.search(en), ru)
            self.assertEqual(bot.I18N_REVERSE.get(en), ru, ru)

    def test_markup_translated_callback_data_kept(self):
        rk = ReplyKeyboardMarkup([[bot.BTN_SPEND, bot.BTN_INCOME], [bot.BTN_CANCEL]], resize_keyboard=True)
        out = bot.tr_markup(rk, "en")
        self.assertEqual([[b.text for b in r] for r in out.keyboard], [["💸 Expense", "💰 Income"], ["❌ Cancel"]])
        self.assertTrue(out.resize_keyboard)
        ik = bot._settings_keyboard(EN_USER)
        out = bot.tr_markup(ik, "en")
        self.assertEqual([b.callback_data for r in out.inline_keyboard for b in r],
                         [b.callback_data for r in ik.inline_keyboard for b in r])
        self.assertIsNone(CYR.search(" ".join(b.text for r in out.inline_keyboard for b in r)))
        self.assertIs(bot.tr_markup(rk, "ru"), rk)

    def _update(self, uid, text):
        return Update.de_json({"update_id": 1, "message": {
            "message_id": 1, "date": 0, "text": text,
            "chat": {"id": uid, "type": "private"},
            "from": {"id": uid, "is_bot": False, "first_name": "T"}}}, None)

    def test_incoming_english_button_becomes_russian(self):
        up = bot.untranslate_update(self._update(EN_USER, "💸 Expense"), None)
        self.assertEqual(up.message.text, bot.BTN_SPEND)
        self.assertRegex(up.message.text, f"^{bot.BTN_SPEND}$")
        # свободный текст (сумма, название места) не трогаем
        self.assertEqual(bot.untranslate_update(self._update(EN_USER, "45.50"), None).message.text, "45.50")
        # у пользователя с русским ничего не подменяется
        self.assertEqual(bot.untranslate_update(self._update(RU_USER, "💸 Expense"), None).message.text, "💸 Expense")

    def test_bot_methods_translate_by_recipient(self):
        sent = []

        async def fake(self, *a, **kw):
            sent.append((a, kw))
        orig = ExtBot.send_message
        ExtBot.send_message = fake
        try:
            b = bot.I18nBot("123:abc")
            kb = ReplyKeyboardMarkup([[bot.BTN_SPEND]])

            async def both():
                await b.send_message(EN_USER, "📭 Записей пока нет.", reply_markup=kb)
                await b.send_message(RU_USER, "📭 Записей пока нет.", reply_markup=kb)
            # В отдельном потоке: в этом потоке может уже крутиться чужой цикл
            # событий (например, от sync-API playwright из браузерных тестов).
            th = threading.Thread(target=lambda: asyncio.run(both()))
            th.start()
            th.join()
        finally:
            ExtBot.send_message = orig
        (a_en, kw_en), (a_ru, kw_ru) = sent
        self.assertEqual(a_en[1], "📭 No entries yet.")
        self.assertEqual(kw_en["reply_markup"].keyboard[0][0].text, "💸 Expense")
        self.assertEqual(a_ru[1], "📭 Записей пока нет.")
        self.assertIs(kw_ru["reply_markup"], kb)


if __name__ == "__main__":
    unittest.main()
