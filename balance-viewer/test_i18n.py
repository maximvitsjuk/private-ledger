"""Язык интерфейса: английский по умолчанию, русский переключателем.

2026-12-13. Перевод делается при сборке страницы (localize_page): русские
исходники + словарь static/i18n_en.json. Тесты держат три обещания этой схемы:

1. Русский режим отдаёт страницу байт-в-байт как раньше — переключатель не
   может сломать то, что уже работало.
2. В английской странице вне комментариев нет ни одной кириллической буквы,
   кроме перечисленных ДАННЫХ (DATA_CYRILLIC). Новая русская строка в разметке
   без перевода роняет этот тест — иначе она тихо осталась бы на экране.
3. Английский JS синтаксически цел (`node --check`): перевод вставляется
   внутрь строковых литералов, и неэкранированная кавычка в переводе убила бы
   всю страницу. Без node тест ПРОПУСКАЕТСЯ — `skipped` значит «не проверено».
"""

import http.client
import importlib.util
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
from http.server import HTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("balance_viewer",
                                              os.path.join(HERE, "balance_viewer.py"))
bv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bv)

CYR = re.compile(r"[А-Яа-яЁё]")

# Кириллица, которой МОЖНО остаться в английской странице — это данные, не
# подписи: имя счёта по умолчанию на экране быстрой траты (с ним сравнивается
# список счетов из Firefly), правило именования счетов Revolut (по нему вьюер
# находит эти счета) и самоназвание языка в переключателе.
DATA_CYRILLIC = ("Кошелёк с наличными", "Revolut — Макс —", "Русский")

# Строки, которые переводит сервер через tr() — их нет в static/, но ключи
# словаря им нужны.
SERVER_KEYS = (
    "Баланс — счета Firefly", "Баланс", "Расход без категории", "Счёт без сверки",
    "Подписка к оплате", "Подписка пропущена", "Подписка без платежей",
    "Копилка сверх цели", "Сверка Revolut: есть что посмотреть",
    "Сверка Revolut записана", "Выберите, кто вы", "Неверный PIN",
)

PAGES = (("app", bv.app_html), ("login", bv.login_html))


def visible_code(page: str) -> str:
    """Страница без комментариев (HTML, JS) и без <style>: то, что может попасть на экран."""
    out = []
    for part in bv._BLOCK_RE.split(page):
        if part.startswith("<!--") or part.startswith("<style"):
            continue
        if part.startswith("<script"):
            out.extend(t for kind, t in bv._js_tokens(part) if kind != "comment")
        else:
            out.append(part)
    return "".join(out)


class I18nTest(unittest.TestCase):
    def test_ru_page_is_byte_identical(self):
        for name, build in PAGES:
            page = build()
            self.assertEqual(bv.localize_page(page, "ru"), page, name)

    def test_js_tokenizer_loses_nothing(self):
        for f in ("app.js", "login.js"):
            src = bv._static(f)
            self.assertEqual("".join(t for _, t in bv._js_tokens(src)), src, f)

    def test_en_page_has_no_untranslated_russian(self):
        for name, build in PAGES:
            text = visible_code(bv.localize_page(build(), "en"))
            for allowed in DATA_CYRILLIC:
                text = text.replace(allowed, "")
            left = sorted({m.group(0) for m in re.finditer(r".{0,30}[А-Яа-яЁё][^\n]{0,30}", text)})
            self.assertEqual(left, [], f"{name}: русский без перевода — добавьте в static/i18n_en.json")

    def test_en_page_declares_lang(self):
        for name, build in PAGES:
            self.assertIn('<html lang="en"', bv.localize_page(build(), "en"), name)

    def test_en_js_is_valid(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node не установлен — синтаксис английского JS НЕ проверен")
        for name, build in PAGES:
            page = bv.localize_page(build(), "en")
            for i, m in enumerate(re.finditer(r"<script\b[^>]*>(.*?)</script>", page, re.S)):
                with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as f:
                    f.write(m.group(1))
                try:
                    r = subprocess.run([node, "--check", f.name], capture_output=True, text=True)
                    self.assertEqual(r.returncode, 0, f"{name} script #{i}: {r.stderr[:400]}")
                finally:
                    os.unlink(f.name)

    def test_dictionary_has_no_dead_or_russian_values(self):
        d = bv.i18n_en()
        seen = set(SERVER_KEYS)

        class Rec(dict):
            def __contains__(self, k):
                seen.add(k)
                return dict.__contains__(self, k)
        rec = Rec(d)
        orig = bv.i18n_en
        bv.i18n_en = lambda: rec
        try:
            for _, build in PAGES:
                bv.localize_page(build(), "en")
        finally:
            bv.i18n_en = orig
        dead = sorted(k for k in d if k not in seen)
        self.assertEqual(dead, [], "ключи словаря, которых больше нет в разметке")
        for k, v in d.items():
            self.assertTrue(v.strip(), k)
            rest = v
            for allowed in DATA_CYRILLIC:
                rest = rest.replace(allowed, "")
            self.assertIsNone(CYR.search(rest), f"перевод содержит кириллицу: {k!r} → {v!r}")

    def test_tr_and_cookie(self):
        self.assertEqual(bv.tr("Неверный PIN", "en"), "Wrong PIN")
        self.assertEqual(bv.tr("Неверный PIN", "ru"), "Неверный PIN")
        self.assertEqual(bv.lang_from_cookie(None), "en")
        self.assertEqual(bv.lang_from_cookie("sid=x; lang=ru"), "ru")
        self.assertEqual(bv.lang_from_cookie("lang=de"), "en")
        self.assertEqual(bv.lang_from_cookie("lang=\"<bad"), "en")


class I18nHttpTest(unittest.TestCase):
    """Язык доезжает до клиента: без cookie — английский, с lang=ru — русский."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="viewer-i18n-")
        bv.USERS_PATH = os.path.join(cls.tmp, "viewer-users.json")
        bv.PREFS_PATH = os.path.join(cls.tmp, "viewer-prefs.json")
        bv.set_user_pin("Тест", "4731")
        cls.srv = HTTPServer(("127.0.0.1", 0), bv.Handler)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def get(self, path, cookie=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request("GET", path, headers={"Cookie": cookie} if cookie else {})
        r = c.getresponse()
        body = r.read().decode("utf-8")
        c.close()
        return r.status, body

    def test_login_default_english(self):
        status, body = self.get("/")
        self.assertEqual(status, 200)
        self.assertIn('<html lang="en"', body)
        self.assertIn("Sign in", body)
        self.assertIn("Тест", body)  # имя пользователя — данные, не переводится

    def test_login_russian_by_cookie(self):
        status, body = self.get("/", "lang=ru")
        self.assertIn('<html lang="ru"', body)
        self.assertIn("Войти", body)

    def test_manifest_follows_language(self):
        _, en = self.get("/manifest.json")
        _, ru = self.get("/manifest.json", "lang=ru")
        self.assertEqual(json.loads(en)["short_name"], "Balance")
        self.assertEqual(json.loads(ru)["short_name"], "Баланс")


if __name__ == "__main__":
    unittest.main()
