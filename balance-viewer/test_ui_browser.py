"""Проверка фронтенда настоящим браузером (Chromium через Playwright).

ЗАЧЕМ. В проекте 196 тестов, и все они про Python: курсы, агрегаты, счета,
роутинг, авторизация. На ~3 700 строк JavaScript тестов не было ни одного —
единственной проверкой был `node --check` (синтаксис) и глаза Макса на
телефоне после деплоя. Именно там жили все живые дефекты вьюера.

Поводом стал заход 2026-08-24: свайп переписан на drag-follow, механизм
показа модалок заменён целиком. Обе правки невозможно проверить ни
синтаксисом, ни Python-тестами — нужен движок, который считает CSS и
диспетчеризует указатель.

Firefly здесь не нужен: поднимается заглушка, отдающая пустые, но валидные
ответы. Проверяется ПОВЕДЕНИЕ страницы, а не данные.

Запуск:
    pip install playwright && playwright install chromium
    python3 -m unittest test_ui_browser

Без playwright тест не падает, а пропускается — на Pi и на Маке его нет, и
`deploy.sh` из-за этого не должен останавливаться.
"""

import importlib.util
import json
import os
import shutil
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

try:
    from playwright.sync_api import sync_playwright
    HAVE_PW = True
except ImportError:
    HAVE_PW = False

HERE = os.path.dirname(os.path.abspath(__file__))

PIN = "8317"
USER = "Тест"

# Порядок вкладок должен совпадать со SWIPE_TABS в static/app.js. Не
# импортируем оттуда — тест обязан ловить и случайное изменение порядка.
TABS = ["accounts", "spending", "tx", "summary", "attention"]


class FireflyStub(BaseHTTPRequestHandler):
    """Пустой, но валидный Firefly: страница грузится, ничего не падает."""

    def do_GET(self):
        body = json.dumps({
            "data": [],
            "meta": {"pagination": {"total": 0, "total_pages": 1, "current_page": 1}},
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_POST = do_GET
    def log_message(self, *a):  # тишина в выводе тестов
        pass


@unittest.skipUnless(HAVE_PW, "playwright не установлен — проверка браузером пропущена")
class BrowserTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="viewer-ui-")

        cls.stub = HTTPServer(("127.0.0.1", 0), FireflyStub)
        threading.Thread(target=cls.stub.serve_forever, daemon=True).start()
        os.environ["FIREFLY_URL"] = f"http://127.0.0.1:{cls.stub.server_address[1]}"

        spec = importlib.util.spec_from_file_location(
            "balance_viewer", os.path.join(HERE, "balance_viewer.py"))
        cls.bv = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.bv)
        cls.bv.FIREFLY_URL = os.environ["FIREFLY_URL"]
        cls.bv.USERS_PATH = os.path.join(cls.tmp, "viewer-users.json")
        cls.bv.PREFS_PATH = os.path.join(cls.tmp, "viewer-prefs.json")
        cls.bv.set_user_pin(USER, PIN)

        cls.srv = HTTPServer(("127.0.0.1", 0), cls.bv.Handler)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

        # Playwright может быть установлен, а браузер к нему — нет
        # (`playwright install chromium` не выполнялся). Это не провал
        # проверки, а её отсутствие: пропускаем, а не роняем deploy.sh.
        try:
            cls.pw = sync_playwright().start()
            cls.browser = cls.pw.chromium.launch()
        except Exception as e:
            # Останавливаем и сам playwright: иначе его цикл событий остаётся
            # «работающим» в этом потоке, и любой следующий тест с asyncio.run()
            # падает с «cannot be called from a running event loop».
            if getattr(cls, "pw", None):
                cls.pw.stop()
            cls.srv.shutdown(); cls.srv.server_close()
            cls.stub.shutdown(); cls.stub.server_close()
            shutil.rmtree(cls.tmp, ignore_errors=True)
            raise unittest.SkipTest(f"браузер не запускается ({type(e).__name__}) — "
                                    f"выполните: playwright install chromium")

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        cls.srv.shutdown(); cls.srv.server_close()
        cls.stub.shutdown(); cls.stub.server_close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def open_app(self, reduced_motion=None):
        ctx = self.browser.new_context(
            viewport={"width": 390, "height": 844},   # размер телефона
            reduced_motion=reduced_motion,
        )
        page = ctx.new_page()
        page.goto(f"http://127.0.0.1:{self.port}/")
        page.fill("#pin", PIN) if page.query_selector("#pin") else None
        # Экран входа: сначала выбор пользователя, потом PIN (решение U).
        btn = page.query_selector(f'.user-btn[data-name="{USER}"]')
        if btn:
            btn.click()
        page.fill('input[name="pin"], #pin, input[type="password"]', PIN)
        page.press('input[name="pin"], #pin, input[type="password"]', "Enter")
        page.wait_for_selector("#panel-accounts", state="attached", timeout=10000)
        page.wait_for_timeout(300)
        self.addCleanup(ctx.close)
        return page

    # ── жест ──

    def drag(self, page, dx, steps=12, release=True, start_x=200, y=420):
        page.mouse.move(start_x, y)
        page.mouse.down()
        for i in range(1, steps + 1):
            page.mouse.move(start_x + dx * i / steps, y)
        if release:
            page.mouse.up()

    def transform_x(self, page, panel):
        return page.evaluate("""(id) => {
            const el = document.getElementById(id);
            const t = getComputedStyle(el).transform;
            if (!t || t === 'none') return 0;
            const m = t.match(/matrix\\(([^)]+)\\)/);
            return m ? parseFloat(m[1].split(',')[4]) : 0;
        }""", "panel-" + panel)

    def current_tab(self, page):
        return page.evaluate("() => currentTab")


class ModalTest(BrowserTest):
    def test_modal_is_not_display_none_anymore(self):
        """display не анимируется в принципе — если он вернётся, всё это зря."""
        page = self.open_app()
        disp = page.evaluate(
            "() => getComputedStyle(document.getElementById('settings-modal')).display")
        self.assertNotEqual(disp, "none",
                            "скрытая модалка снова спрятана через display — анимация невозможна")

    def test_hidden_modal_is_invisible_and_untouchable(self):
        page = self.open_app()
        st = page.evaluate("""() => {
            const s = getComputedStyle(document.getElementById('settings-modal'));
            return {opacity: s.opacity, visibility: s.visibility, pe: s.pointerEvents};
        }""")
        self.assertEqual(st["opacity"], "0")
        self.assertEqual(st["visibility"], "hidden")
        self.assertEqual(st["pe"], "none")

    def test_modal_has_transition(self):
        page = self.open_app()
        tr = page.evaluate(
            "() => getComputedStyle(document.getElementById('settings-modal')).transitionProperty")
        self.assertIn("opacity", tr)

    def test_modal_becomes_visible_when_opened(self):
        page = self.open_app()
        page.evaluate("() => document.getElementById('settings-modal').classList.remove('hidden')")
        page.wait_for_timeout(400)
        st = page.evaluate("""() => {
            const s = getComputedStyle(document.getElementById('settings-modal'));
            return {opacity: s.opacity, visibility: s.visibility};
        }""")
        self.assertEqual(st["visibility"], "visible")
        self.assertGreater(float(st["opacity"]), 0.9)

    def test_sheet_slides(self):
        """Лист выезжает снизу, а не появляется на месте."""
        page = self.open_app()
        before = page.evaluate("""() => getComputedStyle(
            document.querySelector('#settings-modal .modal-sheet')).transform""")
        page.evaluate("() => document.getElementById('settings-modal').classList.remove('hidden')")
        page.wait_for_timeout(400)
        after = page.evaluate("""() => getComputedStyle(
            document.querySelector('#settings-modal .modal-sheet')).transform""")
        self.assertNotEqual(before, after, "лист не сдвигается — выезда нет")

    def test_any_modal_open_covers_every_overlay(self):
        """Раньше список был из 10 id при 13 модалках; свайп по сверке
        Revolut переключал вкладку за модалкой."""
        page = self.open_app()
        ids = page.evaluate(
            "() => [...document.querySelectorAll('.modal-overlay')].map(e => e.id)")
        self.assertGreaterEqual(len(ids), 13)
        for mid in ids:
            with self.subTest(modal=mid):
                page.evaluate("(id) => document.getElementById(id).classList.remove('hidden')", mid)
                self.assertTrue(page.evaluate("() => anyModalOpen()"),
                                f"anyModalOpen() не видит открытую {mid}")
                page.evaluate("(id) => document.getElementById(id).classList.add('hidden')", mid)
        self.assertFalse(page.evaluate("() => anyModalOpen()"))


class SwipeTest(BrowserTest):
    def test_panel_follows_finger_before_release(self):
        """Главное, ради чего всё переписано: отклик ВО ВРЕМЯ жеста."""
        page = self.open_app()
        self.drag(page, -120, release=False)
        moved = self.transform_x(page, "accounts")
        page.mouse.up()
        self.assertLess(moved, -50,
                        f"панель не поехала за пальцем (сдвиг {moved}px) — задержка осталась")

    def test_neighbour_is_shown_during_drag(self):
        page = self.open_app()
        self.drag(page, -120, release=False)
        vis = page.evaluate("""() => {
            const el = document.getElementById('panel-spending');
            return {inc: el.classList.contains('panel-incoming'),
                    disp: getComputedStyle(el).display};
        }""")
        page.mouse.up()
        self.assertTrue(vis["inc"], "соседняя панель не показана превью")
        self.assertNotEqual(vis["disp"], "none")

    def test_release_past_threshold_switches(self):
        page = self.open_app()
        self.assertEqual(self.current_tab(page), "accounts")
        self.drag(page, -150)
        page.wait_for_timeout(500)
        self.assertEqual(self.current_tab(page), "spending")

    def test_release_below_threshold_returns(self):
        page = self.open_app()
        self.drag(page, -40)        # SWIPE_MIN_DX = 70
        page.wait_for_timeout(500)
        self.assertEqual(self.current_tab(page), "accounts", "переключилось ниже порога")
        self.assertEqual(self.transform_x(page, "accounts"), 0, "панель не вернулась на место")

    def test_cancelled_swipe_leaves_no_debris(self):
        """Отменённый свайп не должен оставить соседа висеть на экране —
        именно здесь был найден баг со стороной соседа."""
        page = self.open_app()
        self.drag(page, -40)
        page.wait_for_timeout(500)
        left = page.evaluate("""() => [...document.querySelectorAll('.panel-incoming')].length""")
        self.assertEqual(left, 0, "соседняя панель осталась в режиме превью")
        disp = page.evaluate(
            "() => getComputedStyle(document.getElementById('panel-spending')).display")
        self.assertEqual(disp, "none", "соседняя панель осталась видимой после отмены")

    def test_swipe_right_goes_back(self):
        page = self.open_app()
        self.drag(page, -150); page.wait_for_timeout(500)
        self.assertEqual(self.current_tab(page), "spending")
        self.drag(page, 150); page.wait_for_timeout(500)
        self.assertEqual(self.current_tab(page), "accounts")

    def test_edge_tab_resists_and_does_not_switch(self):
        """На «Счетах» соседа слева нет: тянем с сопротивлением, не переключаем."""
        page = self.open_app()
        self.drag(page, 150, release=False)
        moved = self.transform_x(page, "accounts")
        page.mouse.up()
        page.wait_for_timeout(500)
        self.assertGreater(moved, 0, "панель вообще не отреагировала")
        self.assertLess(moved, 150 * 0.5, f"на краю нет сопротивления (сдвиг {moved} из 150)")
        self.assertEqual(self.current_tab(page), "accounts")

    def test_swipe_blocked_while_modal_open(self):
        page = self.open_app()
        page.evaluate("() => document.getElementById('settings-modal').classList.remove('hidden')")
        self.drag(page, -150)
        page.wait_for_timeout(500)
        self.assertEqual(self.current_tab(page), "accounts",
                         "свайп сработал поверх открытой модалки")

    def test_vertical_gesture_is_not_a_swipe(self):
        page = self.open_app()
        page.mouse.move(200, 300)
        page.mouse.down()
        for i in range(1, 13):
            page.mouse.move(200, 300 + 20 * i)
        page.mouse.up()
        page.wait_for_timeout(400)
        self.assertEqual(self.current_tab(page), "accounts", "вертикальный жест переключил вкладку")

    def test_gesture_from_screen_edge_ignored(self):
        """Системный «назад» на Android начинается от края — не перехватываем."""
        page = self.open_app()
        self.drag(page, 150, start_x=10)
        page.wait_for_timeout(400)
        self.assertEqual(self.current_tab(page), "accounts")

    def test_no_horizontal_scrollbar_during_drag(self):
        page = self.open_app()
        self.drag(page, -120, release=False)
        overflow = page.evaluate(
            "() => document.documentElement.scrollWidth - document.documentElement.clientWidth")
        page.mouse.up()
        self.assertLessEqual(overflow, 0, "соседняя панель вылезла за край и дала прокрутку")


class ReducedMotionTest(BrowserTest):
    @staticmethod
    def _seconds(css_time):
        """'0.18s' / '180ms' / '1e-06s' → float. Строковое сравнение здесь не
        работает: браузер отдаёт погашенную длительность как '1e-06s', и
        проверка startswith('0') ложно провалилась при первом же прогоне."""
        t = css_time.split(",")[0].strip()
        if t.endswith("ms"):
            return float(t[:-2]) / 1000
        return float(t.rstrip("s"))

    def test_reduced_motion_kills_durations(self):
        page = self.open_app(reduced_motion="reduce")
        dur = page.evaluate(
            "() => getComputedStyle(document.getElementById('settings-modal')).transitionDuration")
        self.assertLess(self._seconds(dur), 0.01, f"переход не погашен: {dur}")

    def test_normal_motion_keeps_durations(self):
        """Обратный контроль: без настройки переходы должны РАБОТАТЬ, иначе
        предыдущий тест зелёный просто потому, что анимаций нет вообще."""
        page = self.open_app()
        dur = page.evaluate(
            "() => getComputedStyle(document.getElementById('settings-modal')).transitionDuration")
        self.assertGreater(self._seconds(dur), 0.05, f"переход отсутствует и без reduced-motion: {dur}")


class SwipeVisualTest(BrowserTest):
    """Три дефекта, найденные Максом глазами 2026-08-26 — «интерфейс прыгает
    при свайпе». Ни один не ловился ничем: Python-тесты про фронтенд не знают,
    `node --check` видит только синтаксис, а прежние браузерные тесты
    проверяли модалки и порядок вкладок, но не то, ЧТО ВИДНО во время жеста.

    Тесты намеренно измеряют наблюдаемое (перекрыта ли панель, гаснет ли
    содержимое), а не наличие конкретного свойства в CSS: правило можно
    переписать десятком способов, а требование остаётся одним."""

    FILL_TX = """(n) => {
      const list = document.getElementById('tx-list');
      list.innerHTML = '';
      for (let i = 0; i < n; i++) {
        const d = document.createElement('div');
        d.style.padding = '14px 0'; d.textContent = 'операция ' + i;
        list.appendChild(d);
      }
      list.dataset.loaded = '1';
    }"""

    def test_bottom_bar_stays_visible_during_swipe(self):
        """Нижняя панель не должна пропадать под уезжающей/приезжающей
        панелью. Было: перекрыта ~380 мс при свайпе на «Операции» — у .tabs
        не было z-index, и панели рисовались поверх по порядку в разметке."""
        page = self.open_app()
        page.evaluate("() => switchTab('tx')"); page.wait_for_timeout(300)
        page.evaluate(self.FILL_TX, 30); page.wait_for_timeout(200)
        page.evaluate("() => switchTab('spending')"); page.wait_for_timeout(400)
        page.evaluate("""() => {
            window.__hidden = 0;
            const bar = document.querySelector('.tabs');
            window.__t = setInterval(() => {
                const r = bar.getBoundingClientRect();
                const el = document.elementFromPoint(r.left + r.width / 2, r.top + 20);
                if (!el || !el.closest('.tabs')) window.__hidden++;
            }, 20);
        }""")
        self.drag(page, -160, steps=10)
        page.wait_for_timeout(700)
        hidden = page.evaluate("() => { clearInterval(window.__t); return window.__hidden; }")
        self.assertEqual(hidden, 0,
                         f"нижняя панель перекрыта в {hidden} замерах (~{hidden * 20} мс)")

    def test_panel_does_not_fade_again_after_swipe(self):
        """Приехавшая под пальцем панель не должна гаснуть и проявляться
        заново. Было: switchTab ставил inline animation='' для fromSwipe, что
        снимает инлайн и ОТКРЫВАЕТ дорогу правилу panelIn из CSS, а не гасит
        анимацию. Замер показывал 1 → 0 → … → 1 после конца свайпа."""
        page = self.open_app()
        page.evaluate("() => switchTab('spending')"); page.wait_for_timeout(500)
        page.evaluate("""(id) => {
            window.__o = [];
            const el = document.getElementById(id);
            window.__t = setInterval(() => {
                if (el.style.display !== 'none') window.__o.push(getComputedStyle(el).opacity);
            }, 20);
        }""", "panel-tx")
        self.drag(page, -160, steps=10)
        page.wait_for_timeout(700)
        seq = page.evaluate("() => { clearInterval(window.__t); return window.__o; }")
        vals = [float(v) for v in seq]
        self.assertTrue(vals, "панель не показалась вовсе")
        dip = min(vals)
        self.assertGreater(dip, 0.9,
                           f"панель гасла после свайпа до opacity {dip} (ряд: {seq[:12]}…)")

    def test_panel_does_not_blink_on_aborted_swipe(self):
        """НЕДОсвайп (короче SWIPE_MIN_DX): вкладка не меняется, и страница,
        с которой никуда не ушли, не должна мигать. Было: clearCur() сбрасывал
        inline animation в '', что снимает `animation:none`, поставленный на
        время жеста, и открывает дорогу правилу panelIn из CSS. Замер: 1 → 0
        → 0.26 → … → 1 после отпускания пальца.

        Это тот же дефект, что в test_panel_does_not_fade_again_after_swipe,
        но на пути ОТМЕНЫ жеста — второй тест нужен именно потому, что первый
        его не ловил: там панель меняется, здесь нет."""
        page = self.open_app()
        page.evaluate("() => switchTab('spending')"); page.wait_for_timeout(500)
        page.evaluate("""(id) => {
            window.__o = [];
            const el = document.getElementById(id);
            window.__t = setInterval(() => {
                if (el.style.display !== 'none') window.__o.push(getComputedStyle(el).opacity);
            }, 20);
        }""", "panel-spending")
        self.drag(page, -40, steps=8)          # 40 < SWIPE_MIN_DX (70)
        page.wait_for_timeout(800)
        seq = page.evaluate("() => { clearInterval(window.__t); return window.__o; }")
        self.assertEqual(self.current_tab(page), "spending",
                         "недосвайп всё-таки переключил вкладку — порог сломан")
        dip = min(float(v) for v in seq)
        self.assertGreater(dip, 0.9,
                           f"страница мигнула при отменённом свайпе, opacity падала до {dip}")

    def test_attention_does_not_redraw_when_nothing_changed(self):
        """Повторный заход на «Внимание» перезапрашивает данные (так и надо),
        но не должен трогать DOM, если список тот же. Было: содержимое
        затиралось на «Загрузка...» при каждом заходе — экран моргал."""
        page = self.open_app()
        page.evaluate("() => switchTab('attention')"); page.wait_for_timeout(600)
        page.evaluate("""() => {
            window.__m = 0;
            window.__mo = new MutationObserver(rs => { window.__m += rs.length; });
            window.__mo.observe(document.getElementById('attention-list'),
                                {childList: true, subtree: true, characterData: true});
        }""")
        for _ in range(3):
            page.evaluate("() => switchTab('accounts')"); page.wait_for_timeout(250)
            page.evaluate("() => switchTab('attention')"); page.wait_for_timeout(500)
        muts = page.evaluate("() => window.__m")
        self.assertEqual(muts, 0,
                         f"список «Внимания» перерисован {muts} раз(а) без изменений в данных")


class AppShellTest(BrowserTest):
    """Оболочка приложения (2026-08-26): страница целиком не прокручивается,
    прокручивается только #scroller.

    Это не косметика, а фундамент под четыре починенных за день дефекта.
    Пока прокручивался документ, мобильный браузер отвечал на это своим —
    сворачивал адресную строку (меняя высоту окна под панелью вкладок) и
    подрезал прокрутку при переходе на короткую вкладку. Стоит кому-нибудь
    вернуть прокрутку документу — вернётся весь набор, причём незаметно для
    десктопа, где ни того ни другого нет. Эти два теста и стерегут границу."""

    FILL_TX = """(n) => {
      const list = document.getElementById('tx-list');
      list.innerHTML = '';
      for (let i = 0; i < n; i++) {
        const d = document.createElement('div');
        d.style.padding = '14px 0'; d.textContent = 'операция ' + i;
        list.appendChild(d);
      }
      list.dataset.loaded = '1';
    }"""

    # ── маска сумм на «Балансе» (найдено 2026-12-14) ──

    def test_saldo_and_pie_label_are_masked(self):
        """Сальдо и подпись сектора диаграммы — под маской, как Доходы/Расходы.

        Заглушка Firefly пустая, поэтому данные кладём прямо в кэш страницы и
        вызываем те же функции, что рисуют «Баланс». Обратная проверка — после
        кнопки «глаз» суммы видны: маска не должна прятать их навсегда."""
        page = self.open_app()
        page.evaluate("switchTab('spending')")
        page.wait_for_timeout(300)
        res = page.evaluate("""() => {
            cachedIncome  = [{id: '1', name: 'Salary', amount: 1000, currency: 'EUR'}];
            cachedExpense = [{id: '2', name: 'Food',   amount: 300,  currency: 'EUR'}];
            renderFlowTotals();
            const saldo = document.getElementById('saldo-amount').textContent;
            const cont = document.createElement('div');
            document.body.appendChild(cont);
            drawPie(cachedExpense, cont);
            const p = cont.querySelector('path[data-idx]');
            p.dispatchEvent(new PointerEvent('pointerdown', {bubbles: true}));
            const label = cont.querySelector('#pie-label-amt').textContent;
            toggleRevealAll();
            renderFlowTotals();
            const saldoOpen = document.getElementById('saldo-amount').textContent;
            toggleRevealAll();
            return {saldo, label, saldoOpen, mask: MASK};
        }""")
        self.assertEqual(res["saldo"], res["mask"], "сальдо показано открыто при включённой маске")
        self.assertTrue(res["label"].startswith(res["mask"]), f"подпись сектора: {res['label']!r}")
        self.assertNotIn("300", res["label"])
        self.assertIn("700", res["saldoOpen"], "после «глаза» сальдо должно быть видно")

    def test_document_never_scrolls(self):
        """Сколько бы ни было содержимого, прокручивается область, а не
        документ. Проверяем на самой длинной вкладке с запасом."""
        page = self.open_app()
        page.evaluate("() => switchTab('tx')"); page.wait_for_timeout(300)
        page.evaluate(self.FILL_TX, 60); page.wait_for_timeout(200)
        st = page.evaluate("""() => ({
            vh: window.innerHeight,
            doc: document.documentElement.scrollHeight,
            inner: document.getElementById('scroller').scrollHeight,
            visible: document.getElementById('scroller').clientHeight,
        })""")
        self.assertLessEqual(
            st["doc"], st["vh"],
            f"документ прокручиваем: {st['doc']} > {st['vh']} — вернулась прокрутка страницы")
        self.assertGreater(
            st["inner"], st["visible"],
            "содержимое не переполняет область — проверка ничего не доказывает")

    def test_tab_bar_does_not_move_when_switching_tabs(self):
        """С прокрученных «Операций» жмём «Сводку»: панель вкладок обязана
        остаться на месте. Было (до оболочки): документ втрое короче, браузер
        сам подрезал прокрутку 796 → 0, и панель на iOS съезжала и
        возвращалась. Заодно проверяем, что новая вкладка открывается сверху."""
        page = self.open_app()
        page.evaluate("() => switchTab('tx')"); page.wait_for_timeout(300)
        page.evaluate(self.FILL_TX, 60); page.wait_for_timeout(200)
        page.evaluate("() => { const s = document.getElementById('scroller');"
                      "        s.scrollTop = s.scrollHeight; }")
        page.wait_for_timeout(200)
        self.assertGreater(page.evaluate("() => document.getElementById('scroller').scrollTop"), 0,
                           "область не прокрутилась — проверка ничего не доказывает")
        page.evaluate("""() => {
            window.__r = [];
            const bar = document.querySelector('.tabs');
            window.__t = setInterval(() => {
                const b = bar.getBoundingClientRect();
                window.__r.push(Math.round(b.top) + ':' + Math.round(b.height));
            }, 20);
        }""")
        page.click("#tab-summary")
        page.wait_for_timeout(700)
        seen = set(page.evaluate("() => { clearInterval(window.__t); return window.__r; }"))
        self.assertEqual(len(seen), 1, f"панель вкладок меняла положение за переход: {sorted(seen)}")
        self.assertEqual(page.evaluate("() => window.scrollY"), 0, "документ всё-таки прокрутился")
        self.assertEqual(page.evaluate("() => document.getElementById('scroller').scrollTop"), 0,
                         "новая вкладка открылась не сверху")


if __name__ == "__main__":
    unittest.main()
