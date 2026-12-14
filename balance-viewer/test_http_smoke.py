"""Проверка Handler'а по-настоящему: поднимаем сервер и ходим HTTP-клиентом.

2026-08-24. Раньше на ~1 300 строк роутинга не было ни одного теста: 181 тест
покрывал чистые функции (курсы, агрегаты, счета), а слой, который решает
"пускать или не пускать" и что вообще отдать в браузер, проверялся только
глазами на телефоне после деплоя. Здесь минимальный, но живой набор — он же
страхует разделение разметки на static/ (2026-08-24): собранная из файлов
страница должна доезжать до клиента целиком.

Firefly не трогаем: проверяем только те пути, которые до него не доходят —
экран входа, вход по PIN, отказ без куки. Поэтому тест не требует ни сети,
ни живого Firefly, ни токена.
"""

import http.client
import importlib.util
import json
import os
import shutil
import tempfile
import threading
import unittest
from http.server import HTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("balance_viewer",
                                              os.path.join(HERE, "balance_viewer.py"))
bv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bv)

PIN = "4731"
USER = "Тест"


class HttpSmokeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="viewer-http-")
        bv.USERS_PATH = os.path.join(cls.tmp, "viewer-users.json")
        bv.PREFS_PATH = os.path.join(cls.tmp, "viewer-prefs.json")
        bv.set_user_pin(USER, PIN)
        cls.srv = HTTPServer(("127.0.0.1", 0), bv.Handler)
        cls.port = cls.srv.server_address[1]
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def req(self, method, path, body=None, cookie=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {}
        if cookie:
            headers["Cookie"] = cookie
        if body is not None:
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=body, headers=headers)
        r = conn.getresponse()
        data = r.read()
        out = (r.status, dict(r.getheaders()), data)
        conn.close()
        return out

    def login(self):
        status, headers, _ = self.req(
            "POST", "/login", body=f"name={USER}&pin={PIN}".encode())
        return status, headers.get("Set-Cookie", "")

    # ── без авторизации ──

    def test_root_without_cookie_gives_login_not_app(self):
        status, _, body = self.req("GET", "/")
        text = body.decode()
        self.assertEqual(status, 200)
        self.assertIn("pin", text.lower())
        # главное: экран приложения НЕ отдан без PIN
        self.assertNotIn("id=\"panel-accounts\"", text)

    def test_api_without_cookie_is_401(self):
        for path in ("/api/accounts", "/api/attention", "/api/transactions?q=&page=1"):
            with self.subTest(path=path):
                status, _, _ = self.req("GET", path)
                self.assertEqual(status, 401)

    def test_write_endpoints_without_cookie_are_401(self):
        status, _, _ = self.req("POST", "/api/transaction", body=b"{}")
        self.assertEqual(status, 401)
        status, _, _ = self.req("DELETE", "/api/transaction/123")
        self.assertEqual(status, 401)

    def test_bad_pin_does_not_set_cookie(self):
        status, headers, _ = self.req("POST", "/login", body=f"name={USER}&pin=0000".encode())
        self.assertEqual(status, 401)
        self.assertNotIn("sid=", headers.get("Set-Cookie", ""))
        bv.note_success("127.0.0.1")  # снять счётчик rate-limit для соседних тестов

    def test_login_without_name_is_not_counted_as_attempt(self):
        # Поле "кто входит" обязательно (U); пустое имя — это недозаполненная
        # форма, а не подбор PIN, и не должно жечь попытки.
        status, headers, _ = self.req("POST", "/login", body=f"pin={PIN}".encode())
        self.assertEqual(status, 400)
        self.assertNotIn("sid=", headers.get("Set-Cookie", ""))

    # ── со входом ──

    def test_login_then_root_serves_assembled_app_page(self):
        status, cookie = self.login()
        self.assertEqual(status, 302, "верный PIN должен редиректить на /")
        self.assertIn("sid=", cookie, "верный PIN не выдал сессионную куку")
        sid = cookie.split(";")[0]
        status, _, body = self.req("GET", "/", cookie=sid)
        text = body.decode()
        self.assertEqual(status, 200)
        # страница собрана из static/: маркеры подставлены, css и js на месте
        self.assertNotIn("__STYLE__", text)
        self.assertNotIn("__SCRIPT__", text)
        self.assertIn("panel-accounts", text)
        self.assertIn("function switchTab", text, "js не вшит в страницу")
        self.assertIn("--bg", text, "css не вшит в страницу")
        self.assertIn("</html>", text)

    def test_logout_invalidates_session(self):
        _, cookie = self.login()
        sid = cookie.split(";")[0]
        self.req("GET", "/logout", cookie=sid)
        status, _, _ = self.req("GET", "/api/accounts", cookie=sid)
        self.assertEqual(status, 401, "после /logout кука всё ещё пускает")

    # ── PWA-ресурсы: сознательно без авторизации ──

    def test_manifest_and_icons_public_by_design(self):
        for path in ("/manifest.json", "/icon-192.png", "/sw.js"):
            with self.subTest(path=path):
                status, _, _ = self.req("GET", path)
                self.assertEqual(status, 200)


class VerifyStaticTest(unittest.TestCase):
    """verify_static() должен ловить частичный деплой, а не только пустой каталог."""

    def setUp(self):
        self.real = bv.STATIC_DIR
        self.tmp = tempfile.mkdtemp(prefix="viewer-static-")
        bv._static_cache.clear()

    def tearDown(self):
        bv.STATIC_DIR = self.real
        bv._static_cache.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_real_static_dir_is_complete(self):
        self.assertEqual(bv.verify_static(), [])

    def test_missing_file_reported(self):
        shutil.copytree(self.real, self.tmp, dirs_exist_ok=True)
        os.remove(os.path.join(self.tmp, "app.js"))
        bv.STATIC_DIR = self.tmp
        problems = bv.verify_static()
        self.assertTrue(any("app.js" in p for p in problems), problems)

    def test_truncated_html_without_marker_reported(self):
        # Именно тот случай, ради которого проверка не ограничена os.path.isfile:
        # файл ЕСТЬ, но обрезан — маркер __SCRIPT__ потерян, страница собралась
        # бы без единой строки логики и выглядела бы как баг в коде.
        shutil.copytree(self.real, self.tmp, dirs_exist_ok=True)
        p = os.path.join(self.tmp, "app.html")
        text = open(p, encoding="utf-8").read()
        open(p, "w", encoding="utf-8").write(text[:text.index("__SCRIPT__")])
        bv.STATIC_DIR = self.tmp
        problems = bv.verify_static()
        self.assertTrue(problems, "обрезанный app.html прошёл проверку")


class RenameUserTest(unittest.TestCase):
    """--rename-user: PIN, тема и скрытые счета переезжают вместе с именем."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="viewer-rename-")
        self._paths = (bv.USERS_PATH, bv.PREFS_PATH)
        bv.USERS_PATH = os.path.join(self.tmp, "viewer-users.json")
        bv.PREFS_PATH = os.path.join(self.tmp, "viewer-prefs.json")
        bv.set_user_pin("Макс", "5821")
        bv.set_user_pin("Аня", "1937")
        bv.save_prefs("Макс", "sea", "dark")
        bv.set_hidden_accounts("Макс", ["Cash"])

    def tearDown(self):
        bv.USERS_PATH, bv.PREFS_PATH = self._paths
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_pin_theme_hidden_accounts_survive(self):
        bv.rename_user("Макс", "Max")
        self.assertEqual(bv.known_user_names(), ["Max", "Аня"])
        users = {u["name"]: u for u in bv._load_users()}
        self.assertEqual(users["Max"]["pin_hash"],
                         bv._hash_pin("5821", bytes.fromhex(users["Max"]["pin_salt"])))
        self.assertEqual(bv.get_prefs("Max"), {"theme": "sea", "mode": "dark"})
        self.assertEqual(bv.get_hidden_accounts("Max"), ["Cash"])
        self.assertEqual(bv.get_hidden_accounts("Макс"), [])

    def test_wife_keeps_personal_default_theme(self):
        bv.rename_user("Аня", "Anya")
        self.assertEqual(bv.get_prefs("Anya"), bv.get_prefs("Аня"))

    def test_refuses_unknown_and_duplicate(self):
        with self.assertRaises(ValueError):
            bv.rename_user("Нет такого", "X")
        with self.assertRaises(ValueError):
            bv.rename_user("Макс", "Аня")
        with self.assertRaises(ValueError):
            bv.rename_user("Макс", "  ")
        self.assertEqual(bv.known_user_names(), ["Макс", "Аня"])

if __name__ == "__main__":
    unittest.main()
