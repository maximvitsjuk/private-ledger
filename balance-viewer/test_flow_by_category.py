import importlib.util
import os
import shutil
import tempfile
import time
import unittest
import unittest.mock as mock

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location(
    "balance_viewer", os.path.join(HERE, "balance_viewer.py"))
bv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bv)


def tx(amount, currency_code, currency_symbol, category_id=None, category_name=None,
       pc_amount=None, source_name=None, budget_id=None):
    return {
        "attributes": {
            "transactions": [{
                "amount": str(amount),
                "currency_code": currency_code,
                "currency_symbol": currency_symbol,
                "category_id": category_id,
                "category_name": category_name,
                "pc_amount": (str(pc_amount) if pc_amount is not None else None),
                "source_name": source_name,
                "budget_id": budget_id,
            }]
        }
    }


class FakeResp:
    def __init__(self, data, ok=True, status_code=None):
        self._data = data
        self.ok = ok
        # status_code — нужен только delete_account (проверяет код ответа
        # Firefly на DELETE, а не .ok); по умолчанию согласован с ok, чтобы
        # существующие вызовы FakeResp(...) без этого параметра не сломались.
        self.status_code = status_code if status_code is not None else (200 if ok else 400)
    def json(self):
        return self._data


class TestFlowByCategory(unittest.TestCase):
    """2026-08-21, второй заход в тот же день: Макс решил убрать
    Исходную/Основную с экрана "Баланс" целиком — категории/источники/бюджеты
    теперь ВСЕГДА считаются в одной валюте (EUR, через pc_amount), без
    дублирующих полей native_amount/native_currency/by_currency. Тесты
    переписаны под новый, более простой формат: {id, name, amount, currency,
    excluded_other_currency}, currency всегда "€"."""

    def test_max_real_cafe_case_summed_correctly_in_eur(self):
        # Случай Макса: "Кафе и рестораны" — 412.30 EUR + 38.40 USD.
        # Раньше "Исходная" показывала только 412.30 € (доминирующую) — теперь
        # единственное число это полная сумма в EUR по обеим валютам.
        page1 = {"data": [
            tx(412.30, "EUR", "€", category_id="12", category_name="Кафе и рестораны"),
            tx(38.40, "USD", "$", category_id="12", category_name="Кафе и рестораны",
               pc_amount=38.40 * 0.856091),
        ]}
        with mock.patch.object(bv.req_lib, "get") as get_mock:
            get_mock.side_effect = [FakeResp(page1), FakeResp({"data": []})]
            result = bv._get_flow_by_category("expense", "2026-08-01", "2026-08-31")
        self.assertEqual(len(result), 1)
        row = result[0]
        expected = 412.30 + 38.40 * 0.856091
        self.assertAlmostEqual(row["amount"], round(expected, 2), places=2)
        self.assertEqual(row["currency"], "€")
        self.assertEqual(row["excluded_other_currency"], 0)  # у USD курс есть, ничего не пропущено

    def test_single_currency_category_unaffected(self):
        page1 = {"data": [
            tx(20, "EUR", "€", category_id="7", category_name="Продукты"),
            tx(30, "EUR", "€", category_id="7", category_name="Продукты"),
        ]}
        with mock.patch.object(bv.req_lib, "get") as get_mock:
            get_mock.side_effect = [FakeResp(page1), FakeResp({"data": []})]
            result = bv._get_flow_by_category("expense", "2026-08-01", "2026-08-31")
        self.assertEqual(len(result), 1)
        row = result[0]
        self.assertAlmostEqual(row["amount"], 50.0, places=2)
        self.assertEqual(row["currency"], "€")
        self.assertEqual(row["excluded_other_currency"], 0)

    def test_uncategorized_falls_back_to_name_key(self):
        page1 = {"data": [
            tx(10, "EUR", "€", category_id=None, category_name=None),
        ]}
        with mock.patch.object(bv.req_lib, "get") as get_mock:
            get_mock.side_effect = [FakeResp(page1), FakeResp({"data": []})]
            result = bv._get_flow_by_category("expense", "2026-08-01", "2026-08-31")
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["name"], "Без категории")
        self.assertEqual(result[0]["id"], "")

    def test_foreign_currency_without_pc_amount_excluded_not_faked(self):
        # Валюта без курса вообще (не USD/SEK/DKK) — pc_amount None у Firefly.
        page1 = {"data": [
            tx(100, "EUR", "€", category_id="3", category_name="Путешествия"),
            tx(50, "THB", "฿", category_id="3", category_name="Путешествия", pc_amount=None),
        ]}
        with mock.patch.object(bv.req_lib, "get") as get_mock:
            get_mock.side_effect = [FakeResp(page1), FakeResp({"data": []})]
            result = bv._get_flow_by_category("expense", "2026-08-01", "2026-08-31")
        row = result[0]
        # Сумма НЕ включает непонятную сумму 50 "как если бы это были EUR" —
        # 50 THB просто нет в итоге, а не 0 добавленных.
        self.assertAlmostEqual(row["amount"], 100.0, places=2)
        self.assertEqual(row["excluded_other_currency"], 1)

    def test_income_by_source_merges_currencies_into_one_eur_total(self):
        # 2026-08-21: раньше один источник в двух валютах давал ДВЕ строки
        # (ключ name|currency) — теперь один источник = одна строка, все
        # валюты уже слиты в EUR.
        page1 = {"data": [
            tx(1000, "EUR", "€", source_name="Работодатель"),
            tx(200, "USD", "$", source_name="Фриланс", pc_amount=200 * 0.856091),
            tx(50, "USD", "$", source_name="Фриланс", pc_amount=50 * 0.856091),
        ]}
        with mock.patch.object(bv.req_lib, "get") as get_mock:
            get_mock.side_effect = [FakeResp(page1), FakeResp({"data": []})]
            result = bv.get_income_by_source("2026-08-01", "2026-08-31")
        by_name = {r["name"]: r for r in result}
        self.assertEqual(len(result), 2)  # не 3 — Фриланс не раздвоился по валюте
        self.assertAlmostEqual(by_name["Работодатель"]["amount"], 1000.0, places=2)
        self.assertEqual(by_name["Работодатель"]["currency"], "€")
        self.assertAlmostEqual(by_name["Фриланс"]["amount"], round(250 * 0.856091, 2), places=2)
        self.assertEqual(by_name["Фриланс"]["excluded_other_currency"], 0)

    def test_income_by_source_pc_missing_counted_not_faked(self):
        page1 = {"data": [
            tx(1000, "EUR", "€", source_name="Работодатель"),
            tx(30, "THB", "฿", source_name="Работодатель", pc_amount=None),
        ]}
        with mock.patch.object(bv.req_lib, "get") as get_mock:
            get_mock.side_effect = [FakeResp(page1), FakeResp({"data": []})]
            result = bv.get_income_by_source("2026-08-01", "2026-08-31")
        row = result[0]
        self.assertAlmostEqual(row["amount"], 1000.0, places=2)  # THB не приплюсован
        self.assertEqual(row["excluded_other_currency"], 1)

    def test_pagination_stops_on_short_page(self):
        page1 = {"data": [tx(10, "EUR", "€", category_id="1", category_name="A")] * 100}
        page2 = {"data": [tx(5, "EUR", "€", category_id="1", category_name="A")] * 10}
        with mock.patch.object(bv.req_lib, "get") as get_mock:
            get_mock.side_effect = [FakeResp(page1), FakeResp(page2)]
            result = bv._get_flow_by_category("expense", "2026-08-01", "2026-08-31")
        self.assertEqual(get_mock.call_count, 2)
        self.assertAlmostEqual(result[0]["amount"], 100 * 10 + 10 * 5, places=2)

    def test_budget_spent_real_produkty_case(self):
        # Реальный кейс, найденный 2026-08-20: бюджет "Продукты" (id=1),
        # почти все EUR, одна USD-транзакция — теперь всё в одном EUR-итоге.
        page1 = {"data": [
            tx(20, "EUR", "€", budget_id="1"),
            tx(30, "EUR", "€", budget_id="1"),
            tx(15, "USD", "$", budget_id="1", pc_amount=15 * 0.856091),
        ]}
        with mock.patch.object(bv.req_lib, "get") as get_mock:
            get_mock.side_effect = [FakeResp(page1), FakeResp({"data": []})]
            result = bv.get_budget_spent("2026-08-01", "2026-08-31")
        self.assertIn("1", result)
        row = result["1"]
        self.assertAlmostEqual(row["amount"], round(50 + 15 * 0.856091, 2), places=2)
        self.assertEqual(row["currency"], "€")
        self.assertEqual(row["excluded_other_currency"], 0)

    def test_budget_spent_ignores_transactions_without_budget(self):
        page1 = {"data": [
            tx(20, "EUR", "€", budget_id=None),
            tx(30, "EUR", "€", budget_id="2"),
        ]}
        with mock.patch.object(bv.req_lib, "get") as get_mock:
            get_mock.side_effect = [FakeResp(page1), FakeResp({"data": []})]
            result = bv.get_budget_spent("2026-08-01", "2026-08-31")
        self.assertEqual(list(result.keys()), ["2"])
        self.assertAlmostEqual(result["2"]["amount"], 30.0, places=2)


class TestEurAmountOnDate(unittest.TestCase):
    """2026-08-21, четвёртый заход в тот же день: Макс заметил, что pc_amount
    даёт курс "на сегодня", а не на дату самой операции — попросил для ленты
    «Операции» именно курс НА ДЕНЬ покупки. Источник теперь — наш собственный
    rates.csv (кладёт rates.py --push), а не Firefly/pc_amount."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.path = os.path.join(self.tmpdir, "rates.csv")
        with open(self.path, "w") as f:
            f.write("date,base,currency,rate\n")
            f.write("2026-08-14,EUR,USD,1.1700\n")
            f.write("2026-08-15,EUR,USD,1.1650\n")
            # 16-17 — выходные, ЕЦБ не публикует
            f.write("2026-08-18,EUR,USD,1.1681\n")
            f.write("2026-08-20,EUR,USD,1.1700\n")
        bv.RATES_CSV_PATH = self.path
        bv._rates_cache["mtime"] = None

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_exact_date_uses_that_days_rate(self):
        r = bv.eur_amount_on_date(100, "USD", "2026-08-18")
        self.assertAlmostEqual(r, 100 / 1.1681, places=6)

    def test_weekend_falls_back_to_last_trading_day(self):
        # 16-е — суббота, курса нет; должен взять последний известный — 15-е.
        r = bv.eur_amount_on_date(100, "USD", "2026-08-16")
        self.assertAlmostEqual(r, 100 / 1.1650, places=6)

    def test_date_before_any_known_rate_is_none(self):
        r = bv.eur_amount_on_date(100, "USD", "2026-08-01")
        self.assertIsNone(r)  # не подменяем ни нулём, ни ближайшим курсом ВПЕРЁД

    def test_eur_passes_through_unchanged(self):
        self.assertEqual(bv.eur_amount_on_date(50, "EUR", "2026-08-18"), 50)

    def test_unknown_currency_is_none(self):
        self.assertIsNone(bv.eur_amount_on_date(50, "THB", "2026-08-18"))

    def test_missing_rates_file_is_none_not_crash(self):
        bv.RATES_CSV_PATH = "/nonexistent/rates.csv"
        bv._rates_cache["mtime"] = None
        self.assertIsNone(bv.eur_amount_on_date(50, "USD", "2026-08-18"))


class TestTransactionsPageEurEquiv(unittest.TestCase):
    """Лента «Операции»: у операций не в EUR — eur_amount по курсу НА ДЕНЬ
    самой операции (eur_amount_on_date, не pc_amount) — 2026-08-21."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.path = os.path.join(self.tmpdir, "rates.csv")
        with open(self.path, "w") as f:
            f.write("date,base,currency,rate\n")
            f.write("2026-08-01,EUR,USD,1.1000\n")   # курс НА ДЕНЬ операции
            f.write("2026-08-20,EUR,USD,1.1700\n")   # курс "сегодня" — намеренно другой,
        bv.RATES_CSV_PATH = self.path                 # чтобы тест ловил использование не того дня
        bv._rates_cache["mtime"] = None

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_eur_transaction_has_no_eur_amount(self):
        page = {"data": [{
            "id": "1",
            "attributes": {"transactions": [{
                "date": "2026-08-20T10:00:00+02:00", "type": "withdrawal",
                "amount": "20.00", "currency_code": "EUR", "currency_symbol": "€",
                "pc_amount": None, "category_name": "Продукты",
                "source_name": "", "destination_name": "Магазин", "tags": [], "notes": "",
            }]},
        }]}
        with mock.patch.object(bv.req_lib, "get") as get_mock:
            get_mock.return_value = FakeResp(page)
            result = bv.get_transactions_page("", 1)
        self.assertEqual(result[0]["currency_code"], "EUR")
        self.assertIsNone(result[0]["eur_amount"])

    def test_foreign_transaction_uses_rate_of_its_own_date_not_todays(self):
        # Операция от 1 августа (курс 1.10), а не от 20-го (курс 1.17,
        # который дал бы pc_amount, если бы мы его использовали) —
        # именно это Макс и попросил различать.
        page = {"data": [{
            "id": "2",
            "attributes": {"transactions": [{
                "date": "2026-08-01T10:00:00+02:00", "type": "withdrawal",
                "amount": "38.40", "currency_code": "USD", "currency_symbol": "$",
                "pc_amount": str(38.40 * 0.856091),  # курс "сегодня" — намеренно НЕ должен использоваться
                "category_name": "Кафе и рестораны",
                "source_name": "", "destination_name": "Cafe", "tags": [], "notes": "",
            }]},
        }]}
        with mock.patch.object(bv.req_lib, "get") as get_mock:
            get_mock.return_value = FakeResp(page)
            result = bv.get_transactions_page("", 1)
        self.assertEqual(result[0]["currency_code"], "USD")
        self.assertAlmostEqual(result[0]["eur_amount"], round(38.40 / 1.1000, 2), places=2)

    def test_foreign_transaction_missing_rate_gives_none_not_zero(self):
        page = {"data": [{
            "id": "3",
            "attributes": {"transactions": [{
                "date": "2026-08-20T10:00:00+02:00", "type": "withdrawal",
                "amount": "30.00", "currency_code": "THB", "currency_symbol": "฿",
                "pc_amount": None, "category_name": "Путешествия",
                "source_name": "", "destination_name": "Shop", "tags": [], "notes": "",
            }]},
        }]}
        with mock.patch.object(bv.req_lib, "get") as get_mock:
            get_mock.return_value = FakeResp(page)
            result = bv.get_transactions_page("", 1)
        self.assertEqual(result[0]["currency_code"], "THB")
        self.assertIsNone(result[0]["eur_amount"])  # не 0.0 — просто нечего показать


def cat_tx(amount, currency_code, currency_symbol, pc_amount=None, destination=""):
    return {
        "attributes": {"transactions": [{
            "date": "2026-08-20T10:00:00+02:00",
            "amount": str(amount), "currency_code": currency_code, "currency_symbol": currency_symbol,
            "pc_amount": (str(pc_amount) if pc_amount is not None else None),
            "description": "", "destination_name": destination,
        }]}
    }


class TestCategoryDrilldownEur(unittest.TestCase):
    """2026-08-21, третий заход в тот же день: список транзакций и "по местам"
    внутри раскрытой категории должны сходиться с итогом категории (EUR),
    а не показывать голую исходную валюту без ориентира."""

    def test_eur_transaction_amount_is_itself(self):
        page = {"data": [cat_tx(20, "EUR", "€", destination="Магазин")]}
        with mock.patch.object(bv.req_lib, "get") as get_mock:
            get_mock.return_value = FakeResp(page)
            result = bv.get_category_transactions("12", "2026-08-01", "2026-08-31")
        row = result[0]
        self.assertAlmostEqual(row["amount"], 20.0, places=2)
        self.assertEqual(row["currency"], "€")
        self.assertIsNone(row["orig_amount"])  # нечего дублировать — и так EUR

    def test_foreign_transaction_shows_eur_as_main_and_orig_as_secondary(self):
        page = {"data": [cat_tx(38.40, "USD", "$", pc_amount=38.40 * 0.856091, destination="Cafe")]}
        with mock.patch.object(bv.req_lib, "get") as get_mock:
            get_mock.return_value = FakeResp(page)
            result = bv.get_category_transactions("12", "2026-08-01", "2026-08-31")
        row = result[0]
        self.assertAlmostEqual(row["amount"], round(38.40 * 0.856091, 2), places=2)
        self.assertEqual(row["currency"], "€")  # главная сумма — EUR, сходится с итогом категории
        self.assertAlmostEqual(row["orig_amount"], 38.40, places=2)
        self.assertEqual(row["orig_currency"], "$")

    def test_foreign_transaction_missing_rate_falls_back_to_original(self):
        page = {"data": [cat_tx(30, "THB", "฿", pc_amount=None, destination="Shop")]}
        with mock.patch.object(bv.req_lib, "get") as get_mock:
            get_mock.return_value = FakeResp(page)
            result = bv.get_category_transactions("12", "2026-08-01", "2026-08-31")
        row = result[0]
        # Нет курса вообще — показываем то, что есть (исходную), не выдумываем EUR
        self.assertAlmostEqual(row["amount"], 30.0, places=2)
        self.assertEqual(row["currency"], "฿")
        self.assertIsNone(row["orig_amount"])

    def test_destinations_merge_currencies_into_one_eur_total(self):
        page1 = {"data": [
            cat_tx(20, "EUR", "€", destination="Cafe X"),
            cat_tx(10, "USD", "$", pc_amount=10 * 0.856091, destination="Cafe X"),
        ]}
        with mock.patch.object(bv.req_lib, "get") as get_mock:
            get_mock.side_effect = [FakeResp(page1), FakeResp({"data": []})]
            result = bv.get_category_destinations("12", "2026-08-01", "2026-08-31")
        self.assertEqual(len(result), 1)  # не 2 — Cafe X не раздвоился по валюте
        row = result[0]
        self.assertAlmostEqual(row["amount"], round(20 + 10 * 0.856091, 2), places=2)
        self.assertEqual(row["currency"], "€")
        self.assertEqual(row["excluded_other_currency"], 0)

    def test_destinations_missing_rate_counted_not_faked(self):
        page1 = {"data": [
            cat_tx(20, "EUR", "€", destination="Cafe Y"),
            cat_tx(15, "THB", "฿", pc_amount=None, destination="Cafe Y"),
        ]}
        with mock.patch.object(bv.req_lib, "get") as get_mock:
            get_mock.side_effect = [FakeResp(page1), FakeResp({"data": []})]
            result = bv.get_category_destinations("12", "2026-08-01", "2026-08-31")
        row = result[0]
        self.assertAlmostEqual(row["amount"], 20.0, places=2)  # THB не приплюсован
        self.assertEqual(row["excluded_other_currency"], 1)


def bill(name, pc_amount_avg, repeat_freq="monthly", skip=0, active=True):
    return {"attributes": {
        "name": name,
        "pc_amount_avg": str(pc_amount_avg),
        "repeat_freq": repeat_freq,
        "skip": skip,
        "active": active,
    }}


def acc(id_, name, balance="0", role="defaultAsset", currency_code="EUR", currency_symbol="€"):
    return {"id": id_, "attributes": {
        "name": name,
        "current_balance": balance,
        "currency_symbol": currency_symbol,
        "currency_code": currency_code,
        "account_role": role,
    }}


class TestBillsAnnualSummary(unittest.TestCase):
    """I-3, 2026-08-21: годовая стоимость подписок — pc_amount_avg × число
    списаний в год (BILL_PERIODS_PER_YEAR), делённое на (skip + 1)."""

    def test_monthly_bill_times_twelve(self):
        page = {"data": [bill("Netflix", 10)]}
        with mock.patch.object(bv.req_lib, "get") as get_mock:
            get_mock.return_value = FakeResp(page)
            result = bv.get_bills_annual_summary()
        self.assertAlmostEqual(result["total"], 120.0, places=2)
        self.assertEqual(len(result["items"]), 1)
        self.assertAlmostEqual(result["items"][0]["amount"], 120.0, places=2)
        self.assertEqual(result["unrecognized_count"], 0)

    def test_skip_divides_the_yearly_multiplier(self):
        # monthly, skip=1 → списывается раз в 2 месяца → 6 раз в год, не 12
        page = {"data": [bill("Раз в два месяца", 10, repeat_freq="monthly", skip=1)]}
        with mock.patch.object(bv.req_lib, "get") as get_mock:
            get_mock.return_value = FakeResp(page)
            result = bv.get_bills_annual_summary()
        self.assertAlmostEqual(result["total"], 60.0, places=2)

    def test_unrecognized_repeat_freq_excluded_and_counted(self):
        page = {"data": [
            bill("Netflix", 10, repeat_freq="monthly"),
            bill("Что-то странное", 999, repeat_freq="biweekly"),  # не в BILL_PERIODS_PER_YEAR
        ]}
        with mock.patch.object(bv.req_lib, "get") as get_mock:
            get_mock.return_value = FakeResp(page)
            result = bv.get_bills_annual_summary()
        self.assertAlmostEqual(result["total"], 120.0, places=2)  # 999*N не приплюсовано
        self.assertEqual(len(result["items"]), 1)
        self.assertEqual(result["unrecognized_count"], 1)

    def test_inactive_bill_ignored(self):
        page = {"data": [
            bill("Netflix", 10, active=True),
            bill("Отменённая", 50, active=False),
        ]}
        with mock.patch.object(bv.req_lib, "get") as get_mock:
            get_mock.return_value = FakeResp(page)
            result = bv.get_bills_annual_summary()
        self.assertAlmostEqual(result["total"], 120.0, places=2)
        self.assertEqual(len(result["items"]), 1)

    def test_top_n_plus_others_bucket(self):
        # 5 подписок, top_n=3 → топ-3 отдельно + "прочие: 2" одной строкой
        page = {"data": [
            bill("A", 50), bill("B", 40), bill("C", 30), bill("D", 20), bill("E", 10),
        ]}
        with mock.patch.object(bv.req_lib, "get") as get_mock:
            get_mock.return_value = FakeResp(page)
            result = bv.get_bills_annual_summary(top_n=3)
        names = [it["name"] for it in result["items"]]
        self.assertEqual(names, ["A", "B", "C", "прочие: 2"])
        self.assertFalse(result["items"][0]["isOther"])
        self.assertTrue(result["items"][-1]["isOther"])
        # D=20*12=240, E=10*12=120 → прочие = 360
        self.assertAlmostEqual(result["items"][-1]["amount"], 360.0, places=2)
        # total учитывает все, включая "прочие"
        self.assertAlmostEqual(result["total"], (50 + 40 + 30 + 20 + 10) * 12, places=2)

    def test_top_n_five_matches_mono_palette_size(self):
        # H2.5, 2026-08-23: клиент в монохромной теме запрашивает top_n=5
        # (MONO_MAX_SLOTS, своя короткая серая палитра) вместо дефолтных 8 —
        # 7 подписок должны дать ровно 5 реальных + "прочие: 2".
        page = {"data": [bill(n, amt) for n, amt in
                          [("A", 70), ("B", 60), ("C", 50), ("D", 40),
                           ("E", 30), ("F", 20), ("G", 10)]]}
        with mock.patch.object(bv.req_lib, "get") as get_mock:
            get_mock.return_value = FakeResp(page)
            result = bv.get_bills_annual_summary(top_n=5)
        names = [it["name"] for it in result["items"]]
        self.assertEqual(names, ["A", "B", "C", "D", "E", "прочие: 2"])
        self.assertEqual(len(result["items"]), 6)  # 5 реальных + 1 агрегат

    def test_sorted_descending_by_annual_amount(self):
        page = {"data": [bill("Cheap", 5), bill("Expensive", 100), bill("Mid", 20)]}
        with mock.patch.object(bv.req_lib, "get") as get_mock:
            get_mock.return_value = FakeResp(page)
            result = bv.get_bills_annual_summary()
        names = [it["name"] for it in result["items"]]
        self.assertEqual(names, ["Expensive", "Mid", "Cheap"])


class TestAccountCrud(unittest.TestCase):
    """2026-08-23 — пункт R («Счета»: добавление/переименование/удаление).
    Раньше эти функции проверялись только вручную одноразовыми mock-
    скриптами в процессе разработки; здесь то же самое, но постоянно —
    особенно важно для delete_account(), единственного места во всём
    вьюере, где ошибка необратимо убирает финансовые данные."""

    # ── account_transaction_count ────────────────────────────────────
    def test_transaction_count_reads_pagination_total(self):
        body = {"meta": {"pagination": {"total": 7}}, "data": [{}]}
        with mock.patch.object(bv.req_lib, "get", return_value=FakeResp(body)):
            self.assertEqual(bv.account_transaction_count("42"), 7)

    def test_transaction_count_falls_back_to_data_length_without_pagination(self):
        body = {"data": [{}, {}, {}]}
        with mock.patch.object(bv.req_lib, "get", return_value=FakeResp(body)):
            self.assertEqual(bv.account_transaction_count("42"), 3)

    def test_transaction_count_zero_for_genuinely_empty_account(self):
        body = {"meta": {"pagination": {"total": 0}}, "data": []}
        with mock.patch.object(bv.req_lib, "get", return_value=FakeResp(body)):
            self.assertEqual(bv.account_transaction_count("42"), 0)

    def test_transaction_count_not_ok_is_minus_one_not_zero(self):
        # НЕ ok — не то же самое, что "нет операций". -1 сигналит
        # "не смогли проверить", а не "точно пусто".
        with mock.patch.object(bv.req_lib, "get", return_value=FakeResp({}, ok=False)):
            self.assertEqual(bv.account_transaction_count("42"), -1)

    def test_transaction_count_network_exception_is_minus_one(self):
        with mock.patch.object(bv.req_lib, "get", side_effect=Exception("timeout")):
            self.assertEqual(bv.account_transaction_count("42"), -1)

    # ── create_account ────────────────────────────────────────────────
    def test_create_account_success_sends_expected_payload(self):
        with mock.patch.object(bv.req_lib, "post", return_value=FakeResp({})) as post_mock:
            ok, err = bv.create_account("  Новый счёт  ", "eur", "150,50")
        self.assertTrue(ok)
        self.assertEqual(err, "")
        sent = post_mock.call_args.kwargs["json"]
        self.assertEqual(sent["name"], "Новый счёт")       # обрезаны пробелы
        self.assertEqual(sent["currency_code"], "EUR")      # приведено к верхнему регистру
        self.assertEqual(sent["account_role"], "defaultAsset")
        self.assertEqual(sent["type"], "asset")
        self.assertEqual(float(sent["opening_balance"]), 150.50)  # запятая как разделитель принята

    def test_create_account_rejects_empty_name(self):
        ok, err = bv.create_account("   ", "EUR", "0")
        self.assertFalse(ok)
        self.assertEqual(err, "bad_name")

    def test_create_account_rejects_empty_currency(self):
        ok, err = bv.create_account("Счёт", "  ", "0")
        self.assertFalse(ok)
        self.assertEqual(err, "bad_currency")

    def test_create_account_rejects_unparseable_balance(self):
        ok, err = bv.create_account("Счёт", "EUR", "не число")
        self.assertFalse(ok)
        self.assertEqual(err, "bad_balance")

    def test_create_account_firefly_rejection_reported_not_swallowed(self):
        with mock.patch.object(bv.req_lib, "post", return_value=FakeResp({}, ok=False)):
            ok, err = bv.create_account("Счёт", "EUR", "0")
        self.assertFalse(ok)
        self.assertEqual(err, "firefly_error")

    def test_create_account_network_exception_is_firefly_error_not_crash(self):
        with mock.patch.object(bv.req_lib, "post", side_effect=Exception("down")):
            ok, err = bv.create_account("Счёт", "EUR", "0")
        self.assertFalse(ok)
        self.assertEqual(err, "firefly_error")

    # ── rename_account ────────────────────────────────────────────────
    def test_rename_account_success(self):
        with mock.patch.object(bv.req_lib, "put", return_value=FakeResp({})) as put_mock:
            ok, err = bv.rename_account("42", "  Новое имя  ")
        self.assertTrue(ok)
        self.assertEqual(put_mock.call_args.kwargs["json"]["name"], "Новое имя")

    def test_rename_account_rejects_empty_name(self):
        ok, err = bv.rename_account("42", "   ")
        self.assertFalse(ok)
        self.assertEqual(err, "bad_name")

    def test_rename_account_firefly_error(self):
        with mock.patch.object(bv.req_lib, "put", return_value=FakeResp({}, ok=False)):
            ok, err = bv.rename_account("42", "Имя")
        self.assertFalse(ok)
        self.assertEqual(err, "firefly_error")

    # ── delete_account — самая рискованная функция во всём вьюере ──────
    def test_delete_account_succeeds_only_when_truly_empty(self):
        count_resp = FakeResp({"meta": {"pagination": {"total": 0}}, "data": []})
        with mock.patch.object(bv.req_lib, "get", return_value=count_resp), \
             mock.patch.object(bv.req_lib, "delete", return_value=FakeResp({}, status_code=204)) as del_mock:
            ok, err = bv.delete_account("42")
        self.assertTrue(ok)
        self.assertEqual(err, "")
        del_mock.assert_called_once()

    def test_delete_account_refuses_when_transactions_exist(self):
        count_resp = FakeResp({"meta": {"pagination": {"total": 3}}, "data": [{}, {}, {}]})
        with mock.patch.object(bv.req_lib, "get", return_value=count_resp), \
             mock.patch.object(bv.req_lib, "delete") as del_mock:
            ok, err = bv.delete_account("42")
        self.assertFalse(ok)
        self.assertEqual(err, "not_empty")
        del_mock.assert_not_called()  # даже не пытаемся звать DELETE на непустом счёте

    def test_delete_account_refuses_when_count_unknown_safe_default(self):
        # Сеть не дала посчитать операции (-1) — это ДОЛЖНО блокировать
        # удаление, а не молча пропускать его как "наверное пусто".
        with mock.patch.object(bv.req_lib, "get", side_effect=Exception("timeout")), \
             mock.patch.object(bv.req_lib, "delete") as del_mock:
            ok, err = bv.delete_account("42")
        self.assertFalse(ok)
        self.assertEqual(err, "not_empty")
        del_mock.assert_not_called()

    def test_delete_account_firefly_rejection_after_passing_empty_check(self):
        count_resp = FakeResp({"meta": {"pagination": {"total": 0}}, "data": []})
        with mock.patch.object(bv.req_lib, "get", return_value=count_resp), \
             mock.patch.object(bv.req_lib, "delete", return_value=FakeResp({}, status_code=500)):
            ok, err = bv.delete_account("42")
        self.assertFalse(ok)
        self.assertEqual(err, "firefly_error")

    def test_delete_account_network_exception_on_delete_call_is_firefly_error(self):
        count_resp = FakeResp({"meta": {"pagination": {"total": 0}}, "data": []})
        with mock.patch.object(bv.req_lib, "get", return_value=count_resp), \
             mock.patch.object(bv.req_lib, "delete", side_effect=Exception("down")):
            ok, err = bv.delete_account("42")
        self.assertFalse(ok)
        self.assertEqual(err, "firefly_error")

    # ── get_deletable_accounts — 2026-08-23, по просьбе Макса: пикер в
    # настройках не должен вообще ПОКАЗЫВАТЬ счета, которые всё равно нельзя
    # удалить. req_lib.get вызывается один раз за список счетов, затем один
    # раз за счёт для account_transaction_count — порядок в side_effect
    # должен совпадать с порядком счетов в ответе.
    def test_deletable_accounts_filters_to_truly_empty_only(self):
        accounts_page = {"data": [
            acc("1", "Кошелёк с наличными"), acc("2", "Revolut — Макс — EUR"),
            acc("3", "Тестовый пустой"),
        ]}
        not_empty = FakeResp({"meta": {"pagination": {"total": 5}}, "data": [{}]})
        also_not_empty = FakeResp({"meta": {"pagination": {"total": 1}}, "data": [{}]})
        truly_empty = FakeResp({"meta": {"pagination": {"total": 0}}, "data": []})
        with mock.patch.object(bv.req_lib, "get") as get_mock:
            get_mock.side_effect = [FakeResp(accounts_page), not_empty, also_not_empty, truly_empty]
            result = bv.get_deletable_accounts()
        self.assertEqual(result, [{"id": "3", "name": "Тестовый пустой"}])

    def test_deletable_accounts_excludes_when_count_unknown(self):
        # Сеть подвела при проверке конкретного счёта — тот же безопасный
        # отказ по умолчанию, что и в delete_account/account-empty: если не
        # смогли убедиться, что счёт пуст, он просто не попадает в список
        # (не считается "наверное можно").
        accounts_page = {"data": [acc("1", "Счёт")]}
        with mock.patch.object(bv.req_lib, "get") as get_mock:
            get_mock.side_effect = [FakeResp(accounts_page), Exception("timeout")]
            result = bv.get_deletable_accounts()
        self.assertEqual(result, [])

    def test_deletable_accounts_empty_when_no_accounts_at_all(self):
        with mock.patch.object(bv.req_lib, "get", return_value=FakeResp({"data": []})):
            self.assertEqual(bv.get_deletable_accounts(), [])

    def test_deletable_accounts_all_empty_returns_all(self):
        accounts_page = {"data": [acc("1", "A"), acc("2", "B")]}
        empty_resp = FakeResp({"meta": {"pagination": {"total": 0}}, "data": []})
        with mock.patch.object(bv.req_lib, "get") as get_mock:
            get_mock.side_effect = [FakeResp(accounts_page), empty_resp, empty_resp]
            result = bv.get_deletable_accounts()
        self.assertEqual(result, [{"id": "1", "name": "A"}, {"id": "2", "name": "B"}])


class TestQuickAddAccounts(unittest.TestCase):
    """X, 2026-08-23, прямая просьба Макса: быстрая запись расхода с экрана
    входа, ДО авторизации — get_quick_add_accounts() отдаёт список для её
    выпадающего списка счетов через НЕавторизованный роут
    (/api/preauth-expense-accounts), поэтому нарочно урезан: только id/name
    (без balance/currency/pc_balance — get_accounts() их отдаёт, это уже
    финансовые данные, им не место до входа), и только несберегательные
    счета — тот же фильтр, что и у обычной формы расхода внутри приложения."""

    def test_savings_accounts_excluded(self):
        accounts_page = {"data": [
            acc("1", "Кошелёк", role="defaultAsset"),
            acc("2", "Копилка на отпуск", role="savingAsset"),
        ]}
        with mock.patch.object(bv.req_lib, "get", return_value=FakeResp(accounts_page)):
            result = bv.get_quick_add_accounts()
        self.assertEqual(result, [{"id": "1", "name": "Кошелёк"}])

    def test_only_id_and_name_no_balance_or_currency(self):
        # Пре-авторизационный список — не тот же формат, что get_accounts():
        # никаких сумм/валют/ролей наружу, только то, что нужно форме.
        accounts_page = {"data": [acc("1", "Кошелёк", balance="1234.56")]}
        with mock.patch.object(bv.req_lib, "get", return_value=FakeResp(accounts_page)):
            result = bv.get_quick_add_accounts()
        self.assertEqual(result, [{"id": "1", "name": "Кошелёк"}])
        self.assertNotIn("balance", result[0])
        self.assertNotIn("currency", result[0])
        self.assertNotIn("role", result[0])

    def test_empty_when_no_accounts(self):
        with mock.patch.object(bv.req_lib, "get", return_value=FakeResp({"data": []})):
            self.assertEqual(bv.get_quick_add_accounts(), [])

    def test_n26_and_swedbank_excluded(self):
        # 2026-08-23, прямая просьба Макса: "убрать n26 и swedbank из списка
        # счетов для быстрой записи" — касается ТОЛЬКО этого списка, обычная
        # форма расхода внутри приложения (get_accounts()) их не фильтрует.
        accounts_page = {"data": [
            acc("1", "Кошелёк"),
            acc("2", "N26 Max EUR"),
            acc("3", "Swedbank SEK"),
        ]}
        with mock.patch.object(bv.req_lib, "get", return_value=FakeResp(accounts_page)):
            result = bv.get_quick_add_accounts()
        self.assertEqual(result, [{"id": "1", "name": "Кошелёк"}])

    def test_n26_and_swedbank_still_present_in_full_accounts_list(self):
        accounts_page = {"data": [acc("1", "N26 Max EUR"), acc("2", "Swedbank SEK")]}
        with mock.patch.object(bv.req_lib, "get", return_value=FakeResp(accounts_page)):
            result = bv.get_accounts()
        self.assertEqual({a["name"] for a in result}, {"N26 Max EUR", "Swedbank SEK"})


class TestTransferForeignCurrency(unittest.TestCase):
    """2026-08-24, прямая жалоба Макса: "перевод с одного счета на другой в
    другую валюту не работает". ЗАМЕРЕНО живым пробником
    (research/probe_transferfx.py) на реальном Firefly: без `foreign_amount`
    перевод между счетами разной валюты получает 422 "transactions.0.
    foreign_amount: В этом поле должно быть число" — не создаётся вообще,
    не "создаётся неверно". Рабочий вариант — `amount` (списание, валюта
    источника) + `foreign_amount` (зачисление, валюта назначения) +
    `foreign_currency_code` (не `foreign_currency_id` — тот требует
    числовой ID, а не код валюты, проба это тоже подтвердила)."""

    # ── get_accounts() отдаёт currency_code ─────────────────────────────
    def test_get_accounts_exposes_currency_code(self):
        accounts_page = {"data": [
            acc("1", "Revolut — Макс — EUR", currency_code="EUR"),
            acc("2", "Revolut — Макс — сберегательный USD", currency_code="USD"),
        ]}
        with mock.patch.object(bv.req_lib, "get", return_value=FakeResp(accounts_page)):
            result = bv.get_accounts()
        by_name = {a["name"]: a["currency_code"] for a in result}
        self.assertEqual(by_name["Revolut — Макс — EUR"], "EUR")
        self.assertEqual(by_name["Revolut — Макс — сберегательный USD"], "USD")

    # ── счета Revolut для сверки: владелец в обоих написаниях ───────────
    def test_revolut_accounts_found_by_cyrillic_and_latin_owner(self):
        # 2026-12-14: счета переименовали «Revolut — Макс — EUR» → «Revolut —
        # Max — EUR» под английский интерфейс, и сверка молча перестала
        # находить ВСЕ счета. Теперь годятся оба написания; чужие (Anya) и
        # не-карточные (Investing/сберегательный) по-прежнему отсеиваются.
        accounts_page = {"data": [
            acc("1", "Revolut — Max — EUR", currency_code="EUR"),
            acc("2", "Revolut — Макс — USD", currency_code="USD"),
            acc("3", "Revolut — Anya — DKK", currency_code="DKK"),
            acc("4", "Revolut — Max — Investing", currency_code="EUR"),
            acc("5", "Revolut — Max — сберегательный USD", currency_code="USD"),
        ]}
        with mock.patch.object(bv.req_lib, "get", return_value=FakeResp(accounts_page)):
            result = bv._revolut_accounts_by_currency()
        self.assertEqual(result, {"EUR": "Revolut — Max — EUR", "USD": "Revolut — Макс — USD"})

    # ── post_transfer() ──────────────────────────────────────────────────
    def test_same_currency_transfer_sends_only_amount(self):
        # Одновалютный перевод — как было всегда, никаких foreign-полей в
        # payload вообще (лишнее поле там, где Firefly его не ждёт, — риск
        # новых сюрпризов без причины).
        with mock.patch.object(bv.req_lib, "post",
                                return_value=FakeResp({"data": {"id": "1"}})) as post_mock:
            ok, tx_id = bv.post_transfer(50.0, "Кошелёк с наличными", "N26 Max EUR")
        self.assertTrue(ok)
        sent = post_mock.call_args.kwargs["json"]["transactions"][0]
        self.assertEqual(sent["amount"], "50.0")
        self.assertNotIn("foreign_amount", sent)
        self.assertNotIn("foreign_currency_code", sent)

    def test_cross_currency_transfer_includes_foreign_fields(self):
        with mock.patch.object(bv.req_lib, "post",
                                return_value=FakeResp({"data": {"id": "2"}})) as post_mock:
            ok, tx_id = bv.post_transfer(
                10.0, "Revolut — Макс — EUR", "Revolut — Макс — USD",
                foreign_amount=10.85, foreign_currency_code="USD")
        self.assertTrue(ok)
        sent = post_mock.call_args.kwargs["json"]["transactions"][0]
        self.assertEqual(sent["amount"], "10.0")            # спишется с EUR-счёта
        self.assertEqual(sent["foreign_amount"], "10.85")   # зачислится на USD-счёт
        self.assertEqual(sent["foreign_currency_code"], "USD")

    def test_foreign_amount_without_currency_code_is_not_sent(self):
        # Оборонительная полнота: половинчатый вызов (одно поле есть, другого
        # нет) не должен отправить Firefly наполовину заполненный payload —
        # либо оба foreign-поля, либо ни одного.
        with mock.patch.object(bv.req_lib, "post",
                                return_value=FakeResp({"data": {"id": "3"}})) as post_mock:
            bv.post_transfer(10.0, "A", "B", foreign_amount=10.85, foreign_currency_code=None)
        sent = post_mock.call_args.kwargs["json"]["transactions"][0]
        self.assertNotIn("foreign_amount", sent)
        self.assertNotIn("foreign_currency_code", sent)


class TestTransferEditAndDelete(unittest.TestCase):
    """2026-08-24, прямая просьба Макса следом за фиксом разновалютных
    переводов: "окей но в операциях я тоже должен иметь возможность
    поменять или удалить" — про переводы. delete_transaction() расширена
    на transfer (была ограничена withdrawal, решено с Максом 2026-08-20),
    и добавлена update_transfer() — тот же принцип "перечитать целиком →
    наложить одно изменение → отправить целиком", что update_expense(),
    но со своей валютной логикой (см. addendum "Разновалютный перевод",
    viewer-decisions.md)."""

    def _transfer_detail_resp(self, amount="10.00", source="Revolut — Макс — EUR",
                               destination="Revolut — Макс — USD", currency_code="EUR",
                               foreign_amount=None, foreign_currency_code=None,
                               date="2026-08-20T00:00:00+02:00", tx_type="transfer"):
        return FakeResp({"data": {"attributes": {"transactions": [{
            "type": tx_type,
            "date": date,
            "amount": amount,
            "description": "",
            "category_name": "",
            "source_name": source,
            "destination_name": destination,
            "tags": [],
            "currency_code": currency_code,
            "foreign_amount": foreign_amount,
            "foreign_currency_code": foreign_currency_code,
        }]}}})

    def _accounts_resp(self):
        return FakeResp({"data": [
            acc("1", "Revolut — Макс — EUR", currency_code="EUR"),
            acc("2", "Revolut — Макс — USD", currency_code="USD"),
            acc("3", "Кошелёк с наличными", currency_code="EUR"),
        ]})

    # ── fetch_transaction() отдаёт валютные поля ────────────────────────
    def test_fetch_transaction_exposes_currency_and_foreign_fields(self):
        with mock.patch.object(bv.req_lib, "get",
                                return_value=self._transfer_detail_resp(
                                    foreign_amount="10.85", foreign_currency_code="USD")):
            current = bv.fetch_transaction("1")
        self.assertEqual(current["currency_code"], "EUR")
        self.assertEqual(current["foreign_amount"], 10.85)
        self.assertEqual(current["foreign_currency_code"], "USD")

    def test_fetch_transaction_none_foreign_amount_stays_none(self):
        with mock.patch.object(bv.req_lib, "get", return_value=self._transfer_detail_resp()):
            current = bv.fetch_transaction("1")
        self.assertIsNone(current["foreign_amount"])
        self.assertIsNone(current["foreign_currency_code"])

    # ── delete_transaction() расширена на transfer ──────────────────────
    def test_delete_transaction_now_accepts_transfer(self):
        with mock.patch.object(bv.req_lib, "get", return_value=self._transfer_detail_resp()), \
             mock.patch.object(bv.req_lib, "delete", return_value=FakeResp({}, status_code=204)):
            ok, err = bv.delete_transaction("1")
        self.assertTrue(ok)

    def test_delete_transaction_still_rejects_deposit(self):
        with mock.patch.object(bv.req_lib, "get",
                                return_value=self._transfer_detail_resp(tx_type="deposit")):
            ok, err = bv.delete_transaction("1")
        self.assertFalse(ok)
        self.assertEqual(err, "unsupported_type")

    # ── update_transfer() — поля без денег (дата/описание/теги) ─────────
    def test_update_transfer_date_preserves_everything_else(self):
        # update_transfer() всегда перепроверяет счета через get_accounts()
        # (нужно для решения "разновалютный ли перевод"), даже когда
        # правится поле, не связанное со счетами — второй ответ req_lib.get
        # для него и нужен.
        with mock.patch.object(bv.req_lib, "get",
                                side_effect=[self._transfer_detail_resp(), self._accounts_resp()]), \
             mock.patch.object(bv.req_lib, "put", return_value=FakeResp({})) as put_mock:
            ok, err = bv.update_transfer("1", "date", "2026-08-15")
        self.assertTrue(ok)
        sent = put_mock.call_args.kwargs["json"]["transactions"][0]
        self.assertEqual(sent["date"], "2026-08-15")
        self.assertEqual(sent["amount"], "10.00")
        self.assertEqual(sent["source_name"], "Revolut — Макс — EUR")
        self.assertEqual(sent["destination_name"], "Revolut — Макс — USD")

    # ── update_transfer() — смена счёта, валютная пара НЕ меняется ──────
    def test_update_transfer_account_same_currency_pair_is_allowed(self):
        with mock.patch.object(bv.req_lib, "get",
                                side_effect=[self._transfer_detail_resp(
                                    source="Revolut — Макс — EUR", destination="Кошелёк с наличными",
                                    currency_code="EUR"), self._accounts_resp()]), \
             mock.patch.object(bv.req_lib, "put", return_value=FakeResp({})) as put_mock:
            ok, err = bv.update_transfer("1", "account", "Revolut — Макс — EUR")
        self.assertTrue(ok)
        sent = put_mock.call_args.kwargs["json"]["transactions"][0]
        self.assertEqual(sent["source_name"], "Revolut — Макс — EUR")

    # ── update_transfer() — смена счёта МЕНЯЕТ валютную пару → отказ ────
    def test_update_transfer_account_changing_currency_pair_is_rejected(self):
        # Был EUR→EUR (Кошелёк тоже EUR), правим счёт списания на USD-счёт —
        # получившаяся пара стала бы разновалютной без единого foreign_amount
        # в запросе. Не угадываем — явный отказ, не подмена валюты молча.
        with mock.patch.object(bv.req_lib, "get",
                                side_effect=[self._transfer_detail_resp(
                                    source="Кошелёк с наличными", destination="Revolut — Макс — EUR",
                                    currency_code="EUR"), self._accounts_resp()]):
            ok, err = bv.update_transfer("1", "account", "Revolut — Макс — USD")
        self.assertFalse(ok)
        self.assertEqual(err, "currency_change_unsupported")

    # ── update_transfer() — неизвестный счёт ─────────────────────────────
    def test_update_transfer_unknown_account_is_rejected(self):
        with mock.patch.object(bv.req_lib, "get",
                                side_effect=[self._transfer_detail_resp(), self._accounts_resp()]):
            ok, err = bv.update_transfer("1", "account", "Счёт, которого нет")
        self.assertFalse(ok)
        self.assertEqual(err, "unknown_account")

    # ── update_transfer() — сумма, ОДНОВАЛЮТНЫЙ перевод ──────────────────
    def test_update_transfer_amount_same_currency_sends_plain_amount(self):
        with mock.patch.object(bv.req_lib, "get",
                                side_effect=[self._transfer_detail_resp(
                                    source="Кошелёк с наличными", destination="Revolut — Макс — EUR",
                                    currency_code="EUR"), self._accounts_resp()]), \
             mock.patch.object(bv.req_lib, "put", return_value=FakeResp({})) as put_mock:
            ok, err = bv.update_transfer("1", "amount", 25.0)
        self.assertTrue(ok)
        sent = put_mock.call_args.kwargs["json"]["transactions"][0]
        self.assertEqual(sent["amount"], "25.0")
        self.assertNotIn("foreign_amount", sent)
        self.assertNotIn("foreign_currency_code", sent)

    # ── update_transfer() — сумма, РАЗНОВАЛЮТНЫЙ перевод, оба значения ──
    def test_update_transfer_amount_cross_currency_with_foreign_amount(self):
        with mock.patch.object(bv.req_lib, "get",
                                side_effect=[self._transfer_detail_resp(
                                    foreign_amount="10.85", foreign_currency_code="USD"),
                                    self._accounts_resp()]), \
             mock.patch.object(bv.req_lib, "put", return_value=FakeResp({})) as put_mock:
            ok, err = bv.update_transfer("1", "amount", 12.0, foreign_amount=13.0)
        self.assertTrue(ok)
        sent = put_mock.call_args.kwargs["json"]["transactions"][0]
        self.assertEqual(sent["amount"], "12.0")
        self.assertEqual(sent["foreign_amount"], "13.0")
        self.assertEqual(sent["foreign_currency_code"], "USD")

    # ── update_transfer() — сумма, разновалютный, БЕЗ foreign_amount ────
    def test_update_transfer_amount_cross_currency_without_foreign_amount_is_rejected(self):
        with mock.patch.object(bv.req_lib, "get",
                                side_effect=[self._transfer_detail_resp(
                                    foreign_amount="10.85", foreign_currency_code="USD"),
                                    self._accounts_resp()]):
            ok, err = bv.update_transfer("1", "amount", 12.0)
        self.assertFalse(ok)
        self.assertEqual(err, "missing_foreign_amount")

    # ── update_transfer() — не трогает deposit ───────────────────────────
    def test_update_transfer_rejects_non_transfer_type(self):
        with mock.patch.object(bv.req_lib, "get",
                                return_value=self._transfer_detail_resp(tx_type="withdrawal")):
            ok, err = bv.update_transfer("1", "date", "2026-08-15")
        self.assertFalse(ok)
        self.assertEqual(err, "unsupported_type")


class TestListSorting(unittest.TestCase):
    """Y, 2026-08-23, прямая просьба Макса: "любые списки прежде всего
    сортируются по имени (первой букве)". Категории, счета-источники
    доходов и урезанные списки счетов (get_quick_add_accounts,
    get_deletable_accounts) не имеют своего тумблера порядка — в отличие от
    основного списка счетов на "Счетах" (обычный/имя/сумма, см. Q), у
    которого тумблер СОХРАНЁН, просто дефолт сменён на 'name' (это уже
    JS-уровень, тут не тестируется). Для всех остальных списков сортировка
    теперь встроена прямо в функцию, а не оставлена на усмотрение фронтенда."""

    def test_categories_sorted_alphabetically(self):
        page = {"data": [
            {"attributes": {"name": "Транспорт"}},
            {"attributes": {"name": "Продукты"}},
            {"attributes": {"name": "Аптека"}},
        ]}
        with mock.patch.object(bv.req_lib, "get", return_value=FakeResp(page)):
            result = bv.get_categories()
        self.assertEqual(result, ["Аптека", "Продукты", "Транспорт"])

    def test_categories_excluded_still_filtered_after_sorting(self):
        page = {"data": [
            {"attributes": {"name": "Зарплата"}},
            {"attributes": {"name": "Продукты"}},
        ]}
        with mock.patch.object(bv.req_lib, "get", return_value=FakeResp(page)):
            result = bv.get_categories()
        self.assertEqual(result, ["Продукты"])

    def test_categories_include_excluded_keeps_them_but_still_sorts(self):
        page = {"data": [
            {"attributes": {"name": "Зарплата"}},
            {"attributes": {"name": "Аптека"}},
        ]}
        with mock.patch.object(bv.req_lib, "get", return_value=FakeResp(page)):
            result = bv.get_categories(include_excluded=True)
        self.assertEqual(result, ["Аптека", "Зарплата"])

    def test_korrektirovka_excluded_by_default(self):
        # 2026-08-23, прямая просьба Макса: "Корректировка" не категория
        # траты/дохода/перевода — не нужна в списке для записи транзакций.
        page = {"data": [
            {"attributes": {"name": "Корректировка"}},
            {"attributes": {"name": "Продукты"}},
        ]}
        with mock.patch.object(bv.req_lib, "get", return_value=FakeResp(page)):
            result = bv.get_categories()
        self.assertEqual(result, ["Продукты"])

    def test_korrektirovka_still_present_with_include_excluded(self):
        # Панель фильтров "Операций" ищет и по старым сверочным записям —
        # include_excluded=True должен по-прежнему её показывать (обычная
        # алфавитная позиция — только "Другое" уезжает в конец, не она).
        page = {"data": [
            {"attributes": {"name": "Корректировка"}},
            {"attributes": {"name": "Продукты"}},
        ]}
        with mock.patch.object(bv.req_lib, "get", return_value=FakeResp(page)):
            result = bv.get_categories(include_excluded=True)
        self.assertEqual(result, ["Корректировка", "Продукты"])

    def test_drugoe_pushed_to_end_not_sorted_alphabetically(self):
        # 2026-08-23, прямая просьба Макса: "Другое" не должна быть на
        # втором месте (как вышло бы по алфавиту — "Д" рано), а должна
        # быть в самом конце списка, что бы ещё в нём ни было.
        page = {"data": [
            {"attributes": {"name": "Другое"}},
            {"attributes": {"name": "Аптека"}},
            {"attributes": {"name": "Транспорт"}},
        ]}
        with mock.patch.object(bv.req_lib, "get", return_value=FakeResp(page)):
            result = bv.get_categories()
        self.assertEqual(result, ["Аптека", "Транспорт", "Другое"])

    def test_drugoe_last_even_with_include_excluded(self):
        page = {"data": [
            {"attributes": {"name": "Другое"}},
            {"attributes": {"name": "Зарплата"}},
            {"attributes": {"name": "Аптека"}},
        ]}
        with mock.patch.object(bv.req_lib, "get", return_value=FakeResp(page)):
            result = bv.get_categories(include_excluded=True)
        self.assertEqual(result, ["Аптека", "Зарплата", "Другое"])

    def test_no_drugoe_no_special_case(self):
        page = {"data": [
            {"attributes": {"name": "Транспорт"}},
            {"attributes": {"name": "Аптека"}},
        ]}
        with mock.patch.object(bv.req_lib, "get", return_value=FakeResp(page)):
            result = bv.get_categories()
        self.assertEqual(result, ["Аптека", "Транспорт"])

    def test_revenue_accounts_sorted_alphabetically(self):
        page = {"data": [acc("1", "Работа"), acc("2", "Возврат налога"), acc("3", "Аванс")]}
        with mock.patch.object(bv.req_lib, "get", return_value=FakeResp(page)):
            result = bv.get_revenue_accounts()
        self.assertEqual(result, ["Аванс", "Возврат налога", "Работа"])

    def test_quick_add_accounts_sorted_alphabetically(self):
        accounts_page = {"data": [
            acc("1", "Тинькофф"), acc("2", "Альфа-банк"), acc("3", "Кошелёк"),
        ]}
        with mock.patch.object(bv.req_lib, "get", return_value=FakeResp(accounts_page)):
            result = bv.get_quick_add_accounts()
        self.assertEqual(result, [
            {"id": "2", "name": "Альфа-банк"},
            {"id": "3", "name": "Кошелёк"},
            {"id": "1", "name": "Тинькофф"},
        ])

    def test_deletable_accounts_sorted_alphabetically(self):
        accounts_page = {"data": [acc("1", "Яндекс"), acc("2", "Бумажник")]}
        empty_resp = FakeResp({"meta": {"pagination": {"total": 0}}, "data": []})
        with mock.patch.object(bv.req_lib, "get") as get_mock:
            get_mock.side_effect = [FakeResp(accounts_page), empty_resp, empty_resp]
            result = bv.get_deletable_accounts()
        self.assertEqual(result, [
            {"id": "2", "name": "Бумажник"},
            {"id": "1", "name": "Яндекс"},
        ])


class TestUpdateExpenseDate(unittest.TestCase):
    """2026-08-23, прямая просьба Макса: "для изменения операции нужно
    добавить возможность изменить дату тоже". "date" добавлена в
    EDITABLE_FIELDS тем же путём, что и остальные поля — update_expense
    перечитывает текущую запись (fetch_transaction) и накладывает ОДНО
    изменение поверх неё; проверяем именно эту накладку для нового поля:
    сама подставляется, когда правится, и не трогается, когда правится
    что-то другое."""

    def _detail_resp(self, date="2026-08-20T00:00:00+02:00"):
        return FakeResp({"data": {"attributes": {"transactions": [{
            "type": "withdrawal",
            "date": date,
            "amount": "42.00",
            "description": "",
            "category_name": "Продукты",
            "source_name": "Кошелёк",
            "destination_name": "Магазин",
            "tags": [],
        }]}}})

    def test_editing_date_sends_new_date_in_payload(self):
        with mock.patch.object(bv.req_lib, "get", return_value=self._detail_resp()), \
             mock.patch.object(bv.req_lib, "put", return_value=FakeResp({})) as put_mock:
            ok, err = bv.update_expense("99", "date", "2026-08-15")
        self.assertTrue(ok)
        sent = put_mock.call_args.kwargs["json"]["transactions"][0]
        self.assertEqual(sent["date"], "2026-08-15")

    def test_editing_other_field_preserves_original_date(self):
        # Правим сумму — дата должна остаться ИСХОДНОЙ (полный таймстамп из
        # fetch_transaction, не укороченная), не подмениться и не потеряться.
        with mock.patch.object(bv.req_lib, "get", return_value=self._detail_resp()), \
             mock.patch.object(bv.req_lib, "put", return_value=FakeResp({})) as put_mock:
            ok, err = bv.update_expense("99", "amount", 50)
        self.assertTrue(ok)
        sent = put_mock.call_args.kwargs["json"]["transactions"][0]
        self.assertEqual(sent["date"], "2026-08-20T00:00:00+02:00")
        self.assertEqual(sent["amount"], "50")

    def test_missing_original_date_still_falls_back_to_today_when_untouched(self):
        # Существовавший до этого пункта запасной путь (пустая дата у самой
        # записи — не должно случаться на практике, но fetch_transaction
        # технически это допускает): не должен был сломаться от того, что
        # теперь дата читается через fields.get(), а не напрямую.
        with mock.patch.object(bv.req_lib, "get", return_value=self._detail_resp(date="")), \
             mock.patch.object(bv.req_lib, "put", return_value=FakeResp({})) as put_mock:
            ok, err = bv.update_expense("99", "amount", 50)
        self.assertTrue(ok)
        sent_date = put_mock.call_args.kwargs["json"]["transactions"][0]["date"]
        expected = bv.datetime.datetime.now(bv.datetime.timezone.utc).date().isoformat()
        self.assertEqual(sent_date, expected)


class TestPerUserTheme(unittest.TestCase):
    """2026-08-23 — прямая жалоба Макса: смена темы у него меняла тему и у
    Ани, потому что theme/mode раньше жили одним общим ключом на весь файл
    viewer-prefs.json. Тема теперь per-user (`user_prefs`), тот же принцип,
    что уже был у hidden_accounts (Q). Каждый тест — свой temp-файл вместо
    реального PREFS_PATH, чтобы не трогать ничего на диске и не зависеть от
    порядка тестов."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.prefs_path = os.path.join(self.tmpdir, "viewer-prefs.json")
        self.patcher = mock.patch.object(bv, "PREFS_PATH", self.prefs_path)
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_no_file_yet_gives_default_for_any_named_user(self):
        self.assertEqual(bv.get_prefs("max"), bv.DEFAULT_PREFS)
        self.assertEqual(bv.get_prefs("anya"), bv.DEFAULT_PREFS)

    def test_no_user_identity_gives_default_not_someones_choice(self):
        # Страница логина / манифест — личность ещё не известна. Даже если
        # у кого-то уже сохранена своя тема, безымянный запрос не должен
        # получить именно её — только нейтральный дефолт.
        bv.save_prefs("max", "gold", "light")
        self.assertEqual(bv.get_prefs(None), bv.DEFAULT_PREFS)
        self.assertEqual(bv.get_prefs(""), bv.DEFAULT_PREFS)

    def test_saving_theme_for_one_user_does_not_affect_the_other(self):
        bv.save_prefs("max", "gold", "light")
        self.assertEqual(bv.get_prefs("max"), {"theme": "gold", "mode": "light"})
        # Аня не трогала настройки вообще — у неё по-прежнему дефолт, а не
        # тема Макса. Это и есть сама жалоба, которую чиним.
        self.assertEqual(bv.get_prefs("anya"), bv.DEFAULT_PREFS)

    def test_both_users_can_hold_different_themes_at_once(self):
        bv.save_prefs("max", "gold", "light")
        bv.save_prefs("anya", "forest", "dark")
        self.assertEqual(bv.get_prefs("max"), {"theme": "gold", "mode": "light"})
        self.assertEqual(bv.get_prefs("anya"), {"theme": "forest", "mode": "dark"})

    def test_invalid_theme_or_mode_rejected_not_silently_saved(self):
        with self.assertRaises(ValueError):
            bv.save_prefs("max", "not-a-real-theme", "dark")
        with self.assertRaises(ValueError):
            bv.save_prefs("max", "mono", "not-a-real-mode")
        # Ничего не должно было записаться на диск.
        self.assertEqual(bv.get_prefs("max"), bv.DEFAULT_PREFS)

    def test_corrupted_or_missing_fields_for_this_user_fall_back_to_default(self):
        # Частичная/битая запись у конкретного пользователя не должна уронить
        # чтение — как и раньше для общего ключа, только теперь по пользователю.
        bv._write_prefs_raw({"user_prefs": {"max": {"theme": "not-valid"}}})
        self.assertEqual(bv.get_prefs("max"), bv.DEFAULT_PREFS)

    # ── T-доп: у Ани свой дефолт (нежный розовый + светлый) ──────────────────

    def test_anya_default_theme_is_rose_light_without_saved_prefs(self):
        self.assertEqual(bv.get_prefs("Аня"), {"theme": "rose", "mode": "light"})

    def test_other_named_users_still_get_generic_default(self):
        # Только у Ани особый дефолт — у Макса (и у кого угодно ещё под
        # другим именем) дефолт остаётся общий mono/dark, как и раньше.
        self.assertEqual(bv.get_prefs("Макс"), bv.DEFAULT_PREFS)
        self.assertEqual(bv.get_prefs("someone-else"), bv.DEFAULT_PREFS)

    def test_anya_saved_choice_overrides_her_default(self):
        # Как только Аня сама что-то выбрала — это обычная запись в
        # user_prefs, персональный дефолт больше ни при чём.
        bv.save_prefs("Аня", "forest", "dark")
        self.assertEqual(bv.get_prefs("Аня"), {"theme": "forest", "mode": "dark"})

    def test_anya_partial_corruption_falls_back_to_her_default_not_generic(self):
        # Битое поле у Ани должно откатиться на ЕЁ дефолт (rose/light),
        # а не на общий mono/dark — иначе она увидит чужую тему по умолчанию.
        bv._write_prefs_raw({"user_prefs": {"Аня": {"theme": "not-valid"}}})
        self.assertEqual(bv.get_prefs("Аня"), {"theme": "rose", "mode": "light"})

    def test_no_identity_still_gets_generic_default_not_anyas(self):
        # До входа личность неизвестна — нельзя случайно подсунуть Олин
        # персональный дефолт кому попало, только нейтральный общий.
        self.assertEqual(bv.get_prefs(None), bv.DEFAULT_PREFS)
        self.assertEqual(bv.get_prefs(""), bv.DEFAULT_PREFS)

    def test_saving_theme_does_not_wipe_hidden_accounts_and_vice_versa(self):
        # Тот же класс бага, что уже чинили 2026-08-23 для (тогда ещё общей)
        # темы против hidden_accounts — теперь обе части per-user, но
        # read-merge-write всё равно обязателен, иначе одна перепишет файл
        # без ключа другой.
        bv.set_hidden_accounts("max", ["Кошелёк с наличными"])
        bv.save_prefs("max", "sea", "dark")
        self.assertEqual(bv.get_hidden_accounts("max"), ["Кошелёк с наличными"])
        self.assertEqual(bv.get_prefs("max"), {"theme": "sea", "mode": "dark"})

        bv.save_prefs("anya", "rose", "light")
        self.assertEqual(bv.get_hidden_accounts("max"), ["Кошелёк с наличными"])
        self.assertEqual(bv.get_prefs("max"), {"theme": "sea", "mode": "dark"})
        self.assertEqual(bv.get_prefs("anya"), {"theme": "rose", "mode": "light"})


class TestKnownUserNames(unittest.TestCase):
    """U (решено 2026-08-23, viewer-decisions.md, по прямой просьбе Макса):
    экран входа сначала показывает кнопки "кто ты", список тянется из
    viewer-users.json тем же known_user_names(), что рисует эти кнопки —
    не хардкод "Макс"/"Аня" в HTML-шаблоне. Свой temp-файл вместо реального
    USERS_PATH, как и у TestPerUserTheme для PREFS_PATH."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.users_path = os.path.join(self.tmpdir, "viewer-users.json")
        self.patcher = mock.patch.object(bv, "USERS_PATH", self.users_path)
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_no_file_yet_gives_no_names(self):
        self.assertEqual(bv.known_user_names(), [])

    def test_lists_names_in_stored_order(self):
        bv._save_users([
            {"name": "Аня", "pin_hash": "h1", "pin_salt": "aa"},
            {"name": "Макс", "pin_hash": "h2", "pin_salt": "bb"},
        ])
        self.assertEqual(bv.known_user_names(), ["Аня", "Макс"])

    def test_entries_without_a_name_are_skipped(self):
        bv._save_users([
            {"pin_hash": "h1", "pin_salt": "aa"},
            {"name": "Аня", "pin_hash": "h2", "pin_salt": "bb"},
        ])
        self.assertEqual(bv.known_user_names(), ["Аня"])


class TestLoginPinScopedToChosenUser(unittest.TestCase):
    """U: PIN проверяется СТРОГО против выбранного имени (verify_user_pin),
    не перебором всех пользователей (identify_pin — удалена в этом же
    пункте). Чужой, но валидный где-то PIN не должен подходить."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.users_path = os.path.join(self.tmpdir, "viewer-users.json")
        self.patcher = mock.patch.object(bv, "USERS_PATH", self.users_path)
        self.patcher.start()
        bv.set_user_pin("Аня", "1111")
        bv.set_user_pin("Макс", "2222")

    def tearDown(self):
        self.patcher.stop()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_correct_name_and_pin_matches(self):
        self.assertTrue(bv.verify_user_pin("Аня", "1111"))
        self.assertTrue(bv.verify_user_pin("Макс", "2222"))

    def test_valid_pin_for_wrong_selected_name_is_rejected(self):
        # Раньше (identify_pin) любой валидный PIN входил бы под своим
        # владельцем автоматически — теперь неверная пара имя+PIN отказана,
        # даже если PIN сам по себе кому-то принадлежит.
        self.assertFalse(bv.verify_user_pin("Макс", "1111"))
        self.assertFalse(bv.verify_user_pin("Аня", "2222"))

    def test_unknown_name_is_rejected(self):
        self.assertFalse(bv.verify_user_pin("Гость", "1111"))


def revolut_acc(name, currency_code):
    return {"attributes": {"name": name, "currency_code": currency_code}}


def wtx(date, amount, source_name, description=""):
    return {"attributes": {"transactions": [{
        "date": date, "amount": str(amount), "source_name": source_name,
        "description": description,
    }]}}


def make_fake_get(accounts_data, tx_pages=None):
    """accounts_data — 'data' Firefly для /accounts; tx_pages — список
    списков 'data' для /transactions, по одному на страницу (после
    исчерпания — пустая страница, как и настоящий Firefly)."""
    tx_pages = tx_pages or []

    def fake_get(url, headers=None, params=None, timeout=None):
        if url.endswith("/accounts"):
            return FakeResp({"data": accounts_data})
        if url.endswith("/transactions"):
            page = (params or {}).get("page", 1)
            idx = page - 1
            data = tx_pages[idx] if idx < len(tx_pages) else []
            return FakeResp({"data": data})
        return FakeResp({"data": []})

    return fake_get


REVOLUT_CSV_HEADER = "Type,Product,Started Date,Completed Date,Description,Amount,Fee,Currency,State,Balance\n"


def revolut_row(ttype, date, amount, currency, description="Магазин"):
    return f"{ttype},Current,{date} 10:00:00,{date} 10:00:00,{description},{amount},0,{currency},COMPLETED,100\n"


def analyze_csv(csv_text, account_name, accounts, tx_pages=None):
    """Хелпер для тестов: CSV/TSV-текст → разобранные строки → анализ,
    с замоканным Firefly. Экономит по три строчки на каждый тест ниже —
    сама analyze_revolut_statement() парсинг больше не делает (K-2:
    parsing вынесен наружу — изначально ради общей функции сопоставления
    для CSV/TSV и XLSX, но XLSX убрана 2026-08-23, см. комментарий над
    REVOLUT_MATCH_WINDOW_DAYS в balance_viewer.py; разделение оставлено,
    оно и для одного CSV/TSV уместно)."""
    rows = bv._parse_revolut_rows(csv_text)
    with mock.patch.object(bv.req_lib, "get", side_effect=make_fake_get(accounts, tx_pages)):
        return bv.analyze_revolut_statement(rows, account_name)


class TestRevolutStatementAnalysis(unittest.TestCase):
    """K-1/K-2, 2026-08-23: чистое сопоставление выписки Revolut с уже
    существующими транзакциями, БЕЗ HTTP-эндпоинта и без единой записи в
    Firefly (см. revolut-checklist-plan.md, план решён Максом 2026-08-18;
    последующие уточнения Макса — счёт выбирается ЯВНО перед загрузкой,
    задавая валюту прогона, формат файла CSV/TSV (XLSX была реализована
    и в тот же день убрана, см. комментарий над REVOLUT_MATCH_WINDOW_DAYS
    в balance_viewer.py). Тесты покрывают
    сценарии из раздела плана "Проверка перед тем, как считать готовым" —
    те из семи, что применимы к чистой функции (1-4, 4а); 5-7 (повторная
    загрузка, битый файл, барьер авторизации) относятся к HTTP-эндпоинту
    K-2 (веб-часть), которого пока не существует."""

    ACCOUNTS = [
        revolut_acc("Revolut — Макс — EUR", "EUR"),
        revolut_acc("Revolut — Макс — USD", "USD"),
        revolut_acc("Revolut — Аня — EUR", "EUR"),  # не Макса — не должна перехватывать сопоставление
    ]

    def test_scenario1_everything_already_booked_missing_is_empty(self):
        csv_text = REVOLUT_CSV_HEADER + revolut_row("Card Payment", "2026-08-10", "-12.50", "EUR")
        existing = [wtx("2026-08-10T10:00:00+02:00", "12.50", "Revolut — Макс — EUR")]
        result = analyze_csv(csv_text, "Revolut — Макс — EUR", self.ACCOUNTS, [existing])
        self.assertEqual(result["missing"], [])
        self.assertEqual(result["ambiguous"], [])
        self.assertEqual(result["matched_count"], 1)

    def test_scenario2_partially_booked_missing_has_exactly_the_gap(self):
        csv_text = (
            REVOLUT_CSV_HEADER
            + revolut_row("Card Payment", "2026-08-10", "-12.50", "EUR", "Rewe")
            + revolut_row("Card Payment", "2026-08-11", "-30.00", "EUR", "KaDeWe")
        )
        existing = [wtx("2026-08-10T10:00:00+02:00", "12.50", "Revolut — Макс — EUR")]
        result = analyze_csv(csv_text, "Revolut — Макс — EUR", self.ACCOUNTS, [existing])
        self.assertEqual(len(result["missing"]), 1)
        self.assertEqual(result["missing"][0]["amount"], 30.00)
        self.assertEqual(result["matched_count"], 1)

    def test_scenario3_booked_next_day_matches_within_window(self):
        # Трата 10-го, запись внесена вечером 11-го — окно ±3 дня должно её найти.
        csv_text = REVOLUT_CSV_HEADER + revolut_row("Card Payment", "2026-08-10", "-12.50", "EUR")
        existing = [wtx("2026-08-11T21:00:00+02:00", "12.50", "Revolut — Макс — EUR")]
        result = analyze_csv(csv_text, "Revolut — Макс — EUR", self.ACCOUNTS, [existing])
        self.assertEqual(result["missing"], [])
        self.assertEqual(result["matched_count"], 1)

    def test_scenario4_two_candidates_are_ambiguous_not_auto_resolved(self):
        csv_text = REVOLUT_CSV_HEADER + revolut_row("Card Payment", "2026-08-10", "-12.50", "EUR")
        existing = [
            wtx("2026-08-10T09:00:00+02:00", "12.50", "Revolut — Макс — EUR", "Rewe"),
            wtx("2026-08-10T18:00:00+02:00", "12.50", "Revolut — Макс — EUR", "Edeka"),
        ]
        result = analyze_csv(csv_text, "Revolut — Макс — EUR", self.ACCOUNTS, [existing])
        self.assertEqual(result["missing"], [])
        self.assertEqual(len(result["ambiguous"]), 1)
        self.assertEqual(len(result["ambiguous"][0]["candidates"]), 2)
        self.assertEqual(result["matched_count"], 0)

    def test_scenario4a_income_and_transfer_rows_counted_not_silently_dropped(self):
        csv_text = (
            REVOLUT_CSV_HEADER
            + revolut_row("Interest", "2026-08-10", "0.05", "EUR")
            + revolut_row("Deposit", "2026-08-10", "100.00", "EUR")
            + revolut_row("Exchange", "2026-08-10", "-50.00", "EUR")
            + revolut_row("Transfer", "2026-08-10", "-5.00", "EUR")
        )
        result = analyze_csv(csv_text, "Revolut — Макс — EUR", self.ACCOUNTS)
        self.assertEqual(result["skipped"]["income"], 2)
        self.assertEqual(result["skipped"]["transfer_exchange"], 2)
        self.assertEqual(result["missing"], [])
        self.assertEqual(result["ambiguous"], [])

    def test_card_refund_positive_amount_is_skipped_not_processed(self):
        # v1 — только расходы; возврат на карту (Card Payment, сумма > 0)
        # намеренно вне области, план: "Область v1: ТОЛЬКО расходы".
        csv_text = REVOLUT_CSV_HEADER + revolut_row("Card Payment", "2026-08-10", "12.50", "EUR")
        result = analyze_csv(csv_text, "Revolut — Макс — EUR", self.ACCOUNTS)
        self.assertEqual(result["skipped"]["other"], 1)
        self.assertEqual(result["missing"], [])

    def test_currency_without_any_account_goes_to_mismatch_not_missing(self):
        # 2026-08-23, прямая просьба Макса: валюта, для которой у Макса
        # вообще нет счёта (ни выбранного, ни какого-либо другого) — не
        # "недостаёт в книге" (нечего сравнивать), отдельный исход.
        csv_text = REVOLUT_CSV_HEADER + revolut_row("Card Payment", "2026-08-10", "-20.00", "SEK")
        result = analyze_csv(csv_text, "Revolut — Макс — EUR", self.ACCOUNTS)
        self.assertEqual(result["currency_mismatch"], {"SEK": 1})
        self.assertEqual(result["other_account"], {})
        self.assertEqual(result["missing"], [])
        self.assertEqual(result["skipped"]["other"], 0)

    def test_currency_with_a_different_existing_account_goes_to_other_account(self):
        # 2026-08-23, прямая просьба Макса: сверка выбирает ОДИН счёт за
        # раз. Строка в USD при выбранном EUR-счёте — не ошибка и не
        # "нет счёта" (счёт "Revolut — Макс — USD" есть!), а просто "не в этот
        # раз" — отдельный от currency_mismatch исход.
        csv_text = REVOLUT_CSV_HEADER + revolut_row("Card Payment", "2026-08-10", "-9.99", "USD")
        result = analyze_csv(csv_text, "Revolut — Макс — EUR", self.ACCOUNTS)
        self.assertEqual(result["other_account"], {"USD": 1})
        self.assertEqual(result["currency_mismatch"], {})
        self.assertEqual(result["missing"], [])

    def test_wifes_revolut_account_never_used_for_matching(self):
        # "Revolut — Аня — EUR" тоже валюты EUR, но НЕ Макса — сверка обязана
        # найти именно "Revolut — Макс — EUR", а не первый попавшийся EUR-счёт.
        csv_text = REVOLUT_CSV_HEADER + revolut_row("Card Payment", "2026-08-10", "-12.50", "EUR")
        existing = [wtx("2026-08-10T10:00:00+02:00", "12.50", "Revolut — Аня — EUR")]
        result = analyze_csv(csv_text, "Revolut — Макс — EUR", self.ACCOUNTS, [existing])
        # запись есть, но на ЧУЖОМ счёте — для сопоставления с Максовой
        # строкой она не кандидат, значит строка должна уйти в missing.
        self.assertEqual(len(result["missing"]), 1)

    def test_new_currency_account_picked_up_without_code_change(self):
        # 2026-08-23, прямая просьба Макса: если он заведёт "Revolut — Макс —
        # <новая валюта>" сам, сверка должна подхватить её без правки кода —
        # проверяем это буквально: добавляем DKK-счёт только в фикстуру,
        # и выбираем именно его для этого прогона.
        accounts = self.ACCOUNTS + [revolut_acc("Revolut — Макс — DKK", "DKK")]
        csv_text = REVOLUT_CSV_HEADER + revolut_row("Card Payment", "2026-08-10", "-100.00", "DKK")
        result = analyze_csv(csv_text, "Revolut — Макс — DKK", accounts)
        self.assertEqual(result["currency_mismatch"], {})
        self.assertEqual(len(result["missing"]), 1)
        self.assertEqual(result["missing"][0]["account"], "Revolut — Макс — DKK")

    def test_unknown_selected_account_returns_explicit_error_not_empty(self):
        # Счёт, которого нет среди счетов Revolut Макса (переименован/
        # удалён между открытием формы и отправкой, либо кривой вызов) —
        # явная ошибка, не тихий пустой результат.
        csv_text = REVOLUT_CSV_HEADER + revolut_row("Card Payment", "2026-08-10", "-12.50", "EUR")
        result = analyze_csv(csv_text, "Revolut — Макс — GBP", self.ACCOUNTS)
        self.assertEqual(result.get("error"), "unknown_account")
        self.assertEqual(result["missing"], [])

    def test_empty_csv_returns_all_empty_no_crash(self):
        result = analyze_csv(REVOLUT_CSV_HEADER, "Revolut — Макс — EUR", self.ACCOUNTS)
        self.assertEqual(result["missing"], [])
        self.assertEqual(result["ambiguous"], [])
        self.assertEqual(result["matched_count"], 0)
        self.assertEqual(result["currency_mismatch"], {})

    def test_tsv_delimiter_is_sniffed_automatically(self):
        # 2026-08-23, уточнение Макса "или tsv" — таб вместо запятой,
        # csv.Sniffer должен определить разделитель сам, без отдельного флага.
        header = "Type\tProduct\tStarted Date\tCompleted Date\tDescription\tAmount\tFee\tCurrency\tState\tBalance\n"
        row = "Card Payment\tCurrent\t2026-08-10 10:00:00\t2026-08-10 10:00:00\tRewe\t-12.50\t0\tEUR\tCOMPLETED\t100\n"
        result = analyze_csv(header + row, "Revolut — Макс — EUR", self.ACCOUNTS)
        self.assertEqual(len(result["missing"]), 1)
        self.assertEqual(result["missing"][0]["amount"], 12.50)

    def test_semicolon_delimiter_is_sniffed_automatically(self):
        header = "Type;Product;Started Date;Completed Date;Description;Amount;Fee;Currency;State;Balance\n"
        row = "Card Payment;Current;2026-08-10 10:00:00;2026-08-10 10:00:00;Rewe;-12.50;0;EUR;COMPLETED;100\n"
        result = analyze_csv(header + row, "Revolut — Макс — EUR", self.ACCOUNTS)
        self.assertEqual(len(result["missing"]), 1)


class TestRevolutHeaderValidation(unittest.TestCase):
    """Пункт 6 чек-листа (revolut-checklist-plan.md): "битый или чужой CSV
    → внятная ошибка, ничего не записано". 2026-08-23: обнаружено живой
    проверкой (не тестом — прогнал вручную), что _parse_revolut_rows() САМ
    по себе этого не гарантирует — он нарочно никогда не бросает исключение
    (см. его докстроку), кривые строки просто уходят в skipped['no_amount'].
    Файл из случайных байт без единого разделителя строк даёт 0 строк
    вообще, "чужой" CSV с другими колонками — N строк без amount/date.
    Оба случая тихо доходили до analyze_revolut_statement() и выглядели как
    честная "выписка, где всё уже внесено" — то есть ПРОТИВОПОЛОЖНОСТЬ
    "внятной ошибки". _revolut_header_ok() — отдельная, более резкая
    проверка ЗАГОЛОВКОВ, вызывается в _handle_revolut_analyze ДО
    _parse_revolut_rows."""

    def test_real_revolut_header_passes(self):
        self.assertTrue(bv._revolut_header_ok(REVOLUT_CSV_HEADER))

    def test_real_revolut_header_with_data_rows_passes(self):
        text = REVOLUT_CSV_HEADER + revolut_row("Card Payment", "2026-08-10", -12.50, "EUR")
        self.assertTrue(bv._revolut_header_ok(text))

    def test_tsv_variant_header_passes(self):
        header = "Type\tProduct\tStarted Date\tCompleted Date\tDescription\tAmount\tFee\tCurrency\tState\tBalance\n"
        self.assertTrue(bv._revolut_header_ok(header))

    def test_semicolon_variant_header_passes(self):
        header = "Type;Product;Started Date;Completed Date;Description;Amount;Fee;Currency;State;Balance\n"
        self.assertTrue(bv._revolut_header_ok(header))

    def test_random_binary_garbage_fails(self):
        # Ровно тот случай, который живьём привёл к находке: случайные байты
        # без единого разделителя строк/полей — не бросают исключение нигде
        # в разборе, но и не являются выпиской.
        garbage = bytes([0, 1, 2, 3, 4, 5, 200, 201, 202, 255, 254, 253] * 50)
        text = garbage.decode("utf-8-sig", "replace")
        self.assertFalse(bv._revolut_header_ok(text))

    def test_empty_file_fails(self):
        self.assertFalse(bv._revolut_header_ok(""))

    # 2026-08-24: регрессия на реальный отказ. test_random_binary_garbage_fails
    # выше падал с `_csv.Error: line contains NUL` — csv бросает исключение,
    # если NUL стоит в ПЕРВОЙ строке (там, откуда читается .fieldnames).
    # Ниже — форматы, которые человек реально может подсунуть вместо CSV;
    # важен не только результат False, но и то, что не летит исключение:
    # вызов в _handle_revolut_analyze стоит вне try/except.

    def test_xlsx_upload_fails_without_raising(self):
        # ZIP-сигнатура `PK\x03\x04` содержит NUL в первой же строке — на
        # ней и падало. XLSX здесь не как ожидаемый вход (Revolut с телефона
        # отдаёт CSV, XLSX не поддерживается и не будет — решение
        # 2026-08-23), а как самый компактный способ воспроизвести класс
        # «двоичный файл, выбранный по ошибке».
        xlsx = b"PK\x03\x04\x14\x00\x00\x00\x08\x00" + bytes(200)
        self.assertFalse(bv._revolut_header_ok(xlsx.decode("utf-8-sig", "replace")))

    def test_pdf_upload_fails_without_raising(self):
        pdf = b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n1 0 obj\n<</Type/Catalog>>\x00\x00stream"
        self.assertFalse(bv._revolut_header_ok(pdf.decode("utf-8-sig", "replace")))

    def test_png_upload_fails_without_raising(self):
        png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + bytes(100)
        self.assertFalse(bv._revolut_header_ok(png.decode("utf-8-sig", "replace")))

    def test_nul_in_first_line_of_otherwise_valid_csv_fails(self):
        # Граница: заголовок правильный, но битый NUL-ом. Лучше отказать
        # внятно, чем разбирать наполовину прочитанный файл.
        text = "Ty\x00pe,Product,Amount\nCard Payment,Current,-1.00\n"
        self.assertFalse(bv._revolut_header_ok(text))

    def test_foreign_csv_with_different_columns_fails(self):
        # Валидный CSV, не выписка Revolut — например, чужой банковский
        # экспорт или вообще не финансовый файл.
        text = "Date,Value,Note\n2026-08-10,12.50,Rewe\n"
        self.assertFalse(bv._revolut_header_ok(text))

    def test_missing_amount_column_fails(self):
        text = "Type,Product,Started Date,Completed Date,Description,Fee,Currency,State,Balance\n"
        self.assertFalse(bv._revolut_header_ok(text))

    def test_missing_type_column_fails(self):
        text = "Product,Started Date,Completed Date,Description,Amount,Fee,Currency,State,Balance\n"
        self.assertFalse(bv._revolut_header_ok(text))


class TestRevolutBatchUndo(unittest.TestCase):
    """K-1.5 (2026-08-23) — откат последней сверки Revolut одной кнопкой,
    прямая просьба Макса ДО деплоя чего-либо из K: "возможность вернуть всё
    назад как было... без того чтобы причинять вред всему счёту". HTTP-
    эндпоинта и кнопки ещё нет (появятся вместе с K-2/K-3, когда будет что
    класть в батч) — здесь тестируется чистая логика: файл состояния +
    undo_revolut_batch(), с батчем, вручную посаженным через
    _write_revolut_batch(), как в будущем сделает эндпоинт подтверждения
    записи. Тот же паттерн temp-файла вместо реального пути, что
    TestPerUserTheme использует для PREFS_PATH."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.batch_path = os.path.join(self.tmpdir, "viewer-revolut-batch.json")
        self.patcher = mock.patch.object(bv, "REVOLUT_BATCH_PATH", self.batch_path)
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_no_batch_file_returns_no_batch(self):
        ok, err, remaining = bv.undo_revolut_batch()
        self.assertFalse(ok)
        self.assertEqual(err, "no_batch")
        self.assertEqual(remaining, 0)

    def test_full_success_deletes_every_transaction_and_clears_file(self):
        bv._write_revolut_batch("Revolut — Макс — EUR", ["101", "102", "103"])
        with mock.patch.object(bv, "delete_transaction", return_value=(True, "")) as m:
            ok, err, remaining = bv.undo_revolut_batch()
        self.assertTrue(ok)
        self.assertEqual(err, "")
        self.assertEqual(remaining, 0)
        self.assertEqual(m.call_count, 3)
        self.assertIsNone(bv._read_revolut_batch())

    def test_already_deleted_transaction_counts_as_success_not_error(self):
        # Отвал сети на середине предыдущей попытки отката — эта транзакция
        # уже удалена. Повторный откат не должен считать это ошибкой.
        bv._write_revolut_batch("Revolut — Макс — EUR", ["101", "102"])
        with mock.patch.object(bv, "delete_transaction", return_value=(False, "not_found")):
            ok, err, remaining = bv.undo_revolut_batch()
        self.assertTrue(ok)
        self.assertEqual(err, "")
        self.assertIsNone(bv._read_revolut_batch())

    def test_real_failure_leaves_it_in_the_batch_for_retry(self):
        bv._write_revolut_batch("Revolut — Макс — EUR", ["101", "102", "103"])

        def fake_delete(tx_id):
            if tx_id == "102":
                return False, "firefly_error"
            return True, ""

        with mock.patch.object(bv, "delete_transaction", side_effect=fake_delete):
            ok, err, remaining = bv.undo_revolut_batch()
        self.assertFalse(ok)
        self.assertEqual(err, "partial")
        self.assertEqual(remaining, 1)
        leftover = bv._read_revolut_batch()
        self.assertEqual(leftover["transaction_ids"], ["102"])
        self.assertEqual(leftover["account"], "Revolut — Макс — EUR")

    def test_retry_after_partial_failure_only_touches_remaining_ids(self):
        bv._write_revolut_batch("Revolut — Макс — EUR", ["101", "102", "103"])

        def fake_delete_first_try(tx_id):
            return (tx_id != "102", "" if tx_id != "102" else "firefly_error")

        with mock.patch.object(bv, "delete_transaction", side_effect=fake_delete_first_try):
            bv.undo_revolut_batch()
        # Первая попытка оставила в батче только "102" — повторный вызов
        # должен тронуть ТОЛЬКО его, не "101"/"103" заново.
        with mock.patch.object(bv, "delete_transaction", return_value=(True, "")) as m:
            ok, err, remaining = bv.undo_revolut_batch()
        self.assertTrue(ok)
        m.assert_called_once_with("102")

    def test_not_withdrawal_is_a_real_failure_not_treated_as_done(self):
        bv._write_revolut_batch("Revolut — Макс — EUR", ["101"])
        with mock.patch.object(bv, "delete_transaction", return_value=(False, "not_withdrawal")):
            ok, err, remaining = bv.undo_revolut_batch()
        self.assertFalse(ok)
        self.assertEqual(err, "partial")
        self.assertEqual(remaining, 1)

    def test_write_then_read_round_trips_account_and_ids(self):
        bv._write_revolut_batch("Revolut — Макс — USD", ["1", "2"])
        batch = bv._read_revolut_batch()
        self.assertEqual(batch["account"], "Revolut — Макс — USD")
        self.assertEqual(batch["transaction_ids"], ["1", "2"])
        self.assertEqual(batch["count"], 2)
        self.assertIn("created_at", batch)

    def test_corrupted_batch_file_treated_as_no_batch_not_a_crash(self):
        with open(self.batch_path, "w", encoding="utf-8") as f:
            f.write("{not valid json")
        self.assertIsNone(bv._read_revolut_batch())
        ok, err, remaining = bv.undo_revolut_batch()
        self.assertFalse(ok)
        self.assertEqual(err, "no_batch")


def missing_row(date, amount, description="Rewe", account="Revolut — Макс — EUR", currency="EUR"):
    return {"date": date, "amount": amount, "currency": currency,
            "description": description, "account": account}


def ambiguous_row(date, amount, description="Rewe", account="Revolut — Макс — EUR", currency="EUR"):
    row = missing_row(date, amount, description, account, currency)
    row["candidates"] = [{"date": date, "description": description}]
    return row


class TestRevolutPendingReview(unittest.TestCase):
    """K-1.75, 2026-08-23 — прямая просьба Макса: после анализа файла
    результат не пишется в Firefly сразу, а сначала кладётся "на просмотр"
    (единственный слот, только в памяти процесса — оба решения подтверждены
    Максом отдельными вопросами), и в Firefly уходят только те строки,
    которые Макс явно отметил при подтверждении ("полностью контролировать
    что добавляем, чтобы не добавить чего-нибудь лишнего")."""

    def setUp(self):
        # Глобальный слот в памяти — сбрасываем перед и после каждого теста,
        # чтобы тесты не зависели друг от друга по порядку выполнения.
        bv._REVOLUT_PENDING_REVIEW = None
        # confirm_revolut_review() при успехе пишет батч для отката (K-1.5) —
        # даже тесты, которые не мокают _write_revolut_batch явно, не должны
        # трогать реальный REVOLUT_BATCH_PATH на диске.
        self.tmpdir = tempfile.mkdtemp()
        self.batch_path = os.path.join(self.tmpdir, "viewer-revolut-batch.json")
        self.patcher = mock.patch.object(bv, "REVOLUT_BATCH_PATH", self.batch_path)
        self.patcher.start()

    def tearDown(self):
        bv._REVOLUT_PENDING_REVIEW = None
        self.patcher.stop()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_start_review_assigns_row_ids_and_correct_default_checkboxes(self):
        analysis = {
            "missing":   [missing_row("2026-08-10", 12.50)],
            "ambiguous": [ambiguous_row("2026-08-11", 30.00)],
            "other_account": {}, "currency_mismatch": {},
            "skipped": {"income": 0, "transfer_exchange": 0, "no_amount": 0, "other": 0},
            "matched_count": 3,
        }
        ok, err = bv.start_revolut_review("Revolut — Макс — EUR", analysis)
        self.assertTrue(ok)
        self.assertEqual(err, "")
        pending = bv.get_revolut_pending_review()
        self.assertEqual(pending["account"], "Revolut — Макс — EUR")
        rows = pending["rows"]
        self.assertEqual([r["row_id"] for r in rows], [0, 1])
        # missing — по умолчанию отмечена (уверенный кандидат)
        self.assertEqual(rows[0]["reason"], "missing")
        self.assertTrue(rows[0]["default_checked"])
        # ambiguous — по умолчанию НЕ отмечена (есть похожая запись)
        self.assertEqual(rows[1]["reason"], "ambiguous")
        self.assertFalse(rows[1]["default_checked"])

    def test_second_review_blocked_while_first_is_pending(self):
        analysis = {"missing": [missing_row("2026-08-10", 12.50)], "ambiguous": [],
                    "other_account": {}, "currency_mismatch": {},
                    "skipped": {"income": 0, "transfer_exchange": 0, "no_amount": 0, "other": 0},
                    "matched_count": 0}
        ok1, _ = bv.start_revolut_review("Revolut — Макс — EUR", analysis)
        self.assertTrue(ok1)
        ok2, err2 = bv.start_revolut_review("Revolut — Макс — USD", analysis)
        self.assertFalse(ok2)
        self.assertEqual(err2, "review_pending")
        # старый результат не заменился и не потерялся
        self.assertEqual(bv.get_revolut_pending_review()["account"], "Revolut — Макс — EUR")

    def test_dismiss_clears_slot_and_frees_it_for_a_new_review(self):
        analysis = {"missing": [], "ambiguous": [], "other_account": {}, "currency_mismatch": {},
                    "skipped": {"income": 0, "transfer_exchange": 0, "no_amount": 0, "other": 0},
                    "matched_count": 0}
        bv.start_revolut_review("Revolut — Макс — EUR", analysis)
        self.assertTrue(bv.dismiss_revolut_review())
        self.assertIsNone(bv.get_revolut_pending_review())
        ok, _ = bv.start_revolut_review("Revolut — Макс — USD", analysis)
        self.assertTrue(ok)

    def test_dismiss_on_empty_slot_returns_false_not_error(self):
        self.assertFalse(bv.dismiss_revolut_review())

    def test_confirm_with_no_pending_review_returns_explicit_error(self):
        result = bv.confirm_revolut_review([0])
        self.assertEqual(result, {"error": "no_pending_review"})

    def test_confirm_writes_only_the_selected_row_ids(self):
        analysis = {
            "missing": [missing_row("2026-08-10", 12.50, "Rewe"),
                        missing_row("2026-08-11", 30.00, "KaDeWe")],
            "ambiguous": [], "other_account": {}, "currency_mismatch": {},
            "skipped": {"income": 0, "transfer_exchange": 0, "no_amount": 0, "other": 0},
            "matched_count": 0,
        }
        bv.start_revolut_review("Revolut — Макс — EUR", analysis)
        with mock.patch.object(bv, "_row_already_booked", return_value=False), \
             mock.patch.object(bv, "create_revolut_withdrawal", return_value=(True, "tx-1")) as m_create, \
             mock.patch.object(bv, "_write_revolut_batch") as m_batch:
            result = bv.confirm_revolut_review([0])  # только "Rewe", не "KaDeWe"
        self.assertEqual(result["created"], 1)
        self.assertEqual(m_create.call_count, 1)
        m_create.assert_called_once_with("Revolut — Макс — EUR", "2026-08-10", 12.50, "Rewe")
        m_batch.assert_called_once_with("Revolut — Макс — EUR", ["tx-1"])
        self.assertIsNone(bv.get_revolut_pending_review())  # слот освобождён

    def test_confirm_skips_row_already_booked_meanwhile_not_a_duplicate(self):
        analysis = {"missing": [missing_row("2026-08-10", 12.50)], "ambiguous": [],
                    "other_account": {}, "currency_mismatch": {},
                    "skipped": {"income": 0, "transfer_exchange": 0, "no_amount": 0, "other": 0},
                    "matched_count": 0}
        bv.start_revolut_review("Revolut — Макс — EUR", analysis)
        # Пока просмотр висел, Макс успел внести ту же трату руками —
        # живая проверка должна найти её и не создать вторую запись.
        existing = [wtx("2026-08-10T10:00:00+02:00", "12.50", "Revolut — Макс — EUR")]
        with mock.patch.object(bv.req_lib, "get", side_effect=make_fake_get([], [existing])), \
             mock.patch.object(bv, "create_revolut_withdrawal") as m_create:
            result = bv.confirm_revolut_review([0])
        self.assertEqual(result["created"], 0)
        self.assertEqual(len(result["skipped_already_matched"]), 1)
        m_create.assert_not_called()

    def test_confirm_records_failed_rows_without_losing_the_others(self):
        analysis = {
            "missing": [missing_row("2026-08-10", 12.50, "Rewe"),
                        missing_row("2026-08-11", 30.00, "KaDeWe")],
            "ambiguous": [], "other_account": {}, "currency_mismatch": {},
            "skipped": {"income": 0, "transfer_exchange": 0, "no_amount": 0, "other": 0},
            "matched_count": 0,
        }
        bv.start_revolut_review("Revolut — Макс — EUR", analysis)

        def fake_create(account, date_iso, amount, description):
            if description == "KaDeWe":
                return False, None
            return True, "tx-ok"

        with mock.patch.object(bv, "_row_already_booked", return_value=False), \
             mock.patch.object(bv, "create_revolut_withdrawal", side_effect=fake_create), \
             mock.patch.object(bv, "_write_revolut_batch") as m_batch:
            result = bv.confirm_revolut_review([0, 1])
        self.assertEqual(result["created"], 1)
        self.assertEqual(len(result["failed"]), 1)
        self.assertEqual(result["failed"][0]["description"], "KaDeWe")
        m_batch.assert_called_once_with("Revolut — Макс — EUR", ["tx-ok"])

    def test_confirm_ignores_unknown_row_id_without_crashing(self):
        analysis = {"missing": [missing_row("2026-08-10", 12.50)], "ambiguous": [],
                    "other_account": {}, "currency_mismatch": {},
                    "skipped": {"income": 0, "transfer_exchange": 0, "no_amount": 0, "other": 0},
                    "matched_count": 0}
        bv.start_revolut_review("Revolut — Макс — EUR", analysis)
        with mock.patch.object(bv, "_row_already_booked", return_value=False), \
             mock.patch.object(bv, "create_revolut_withdrawal", return_value=(True, "tx-1")):
            result = bv.confirm_revolut_review([0, 999])  # 999 не существует
        self.assertEqual(result["created"], 1)

    def test_confirm_with_empty_selection_creates_nothing_but_clears_slot(self):
        # Макс посмотрел список и решил не добавлять ничего — весь список
        # снят галочками до нуля, не через dismiss.
        analysis = {"missing": [missing_row("2026-08-10", 12.50)], "ambiguous": [],
                    "other_account": {}, "currency_mismatch": {},
                    "skipped": {"income": 0, "transfer_exchange": 0, "no_amount": 0, "other": 0},
                    "matched_count": 0}
        bv.start_revolut_review("Revolut — Макс — EUR", analysis)
        with mock.patch.object(bv, "create_revolut_withdrawal") as m_create:
            result = bv.confirm_revolut_review([])
        self.assertEqual(result["created"], 0)
        m_create.assert_not_called()
        self.assertIsNone(bv.get_revolut_pending_review())


class TestRevolutMaxAccounts(unittest.TestCase):
    """K-2, 2026-08-23: список счетов Revolut Макса для пикера при сверке —
    те же счета, что находит _revolut_accounts_by_currency() (СВОЙ префикс,
    не счета Ани), но пикеру нужны просто имена, отсортированные."""

    def test_only_maxs_own_revolut_accounts_sorted_by_name(self):
        accounts = [
            revolut_acc("Revolut — Макс — USD", "USD"),
            revolut_acc("Revolut — Макс — EUR", "EUR"),
            revolut_acc("Revolut — Аня — EUR", "EUR"),  # не должна попасть
        ]
        with mock.patch.object(bv.req_lib, "get", side_effect=make_fake_get(accounts)):
            result = bv.get_revolut_max_accounts()
        self.assertEqual(result, ["Revolut — Макс — EUR", "Revolut — Макс — USD"])

    def test_no_accounts_returns_empty_list_not_crash(self):
        with mock.patch.object(bv.req_lib, "get", side_effect=make_fake_get([])):
            self.assertEqual(bv.get_revolut_max_accounts(), [])

    def test_real_live_account_list_2026_08_23_only_the_two_card_accounts_match(self):
        # Живой вывод curl от Макса в тот же день, когда обнаружилась вся эта
        # проблема (см. пункт 4 у REVOLUT_MATCH_WINDOW_DAYS в
        # balance_viewer.py) — 10 asset-счетов, ровно два годятся для
        # сверки: "Revolut — Макс — EUR" и "Revolut — Макс — USD". Остальные
        # восемь отсекаются каждый по своей причине (не Revolut, счёт Ани,
        # или та же валюта, но не тот подсчёт) — этот тест закрепляет ровно
        # тот сценарий, что реально сломался на телефоне, а не абстрактный.
        accounts = [
            revolut_acc("Revolut — Макс — EUR", "EUR"),
            revolut_acc("Revolut — Макс — сберегательный USD", "USD"),
            revolut_acc("Кошелёк с наличными", "EUR"),
            revolut_acc("Swedbank SEK", "SEK"),
            revolut_acc("Revolut — Аня — EUR", "EUR"),
            revolut_acc("Revolut — Аня — сберегательный USD", "USD"),
            revolut_acc("N26 Max EUR", "EUR"),
            revolut_acc("Revolut — Макс — Investing", "EUR"),
            revolut_acc("Revolut — Макс — USD", "USD"),
            revolut_acc("Revolut — Аня — DKK", "DKK"),
        ]
        with mock.patch.object(bv.req_lib, "get", side_effect=make_fake_get(accounts)):
            result = bv.get_revolut_max_accounts()
        self.assertEqual(result, ["Revolut — Макс — EUR", "Revolut — Макс — USD"])

    def test_savings_account_same_currency_does_not_shadow_the_card_account(self):
        # Порядок специально "неправильный" (сберегательный идёт ПЕРВЫМ) —
        # если бы фильтр был по одному только владельцу+валюте, словарь по
        # ключу валюты запомнил бы последний увиденный счёт и мог бы отдать
        # сберегательный вместо карточного в зависимости от порядка ответа
        # Firefly. Метка должна ТОЧНО равняться коду валюты, порядок роли
        # не играть.
        accounts = [
            revolut_acc("Revolut — Макс — сберегательный USD", "USD"),
            revolut_acc("Revolut — Макс — USD", "USD"),
        ]
        with mock.patch.object(bv.req_lib, "get", side_effect=make_fake_get(accounts)):
            result = bv.get_revolut_max_accounts()
        self.assertEqual(result, ["Revolut — Макс — USD"])

    def test_investing_account_same_currency_does_not_shadow_the_card_account(self):
        accounts = [
            revolut_acc("Revolut — Макс — Investing", "EUR"),
            revolut_acc("Revolut — Макс — EUR", "EUR"),
        ]
        with mock.patch.object(bv.req_lib, "get", side_effect=make_fake_get(accounts)):
            result = bv.get_revolut_max_accounts()
        self.assertEqual(result, ["Revolut — Макс — EUR"])

    def test_name_without_three_dash_separated_parts_is_ignored_not_a_crash(self):
        accounts = [
            revolut_acc("Revolut Max EUR", "EUR"),  # старый формат имени, отсеивается
            revolut_acc("Revolut — Макс", "EUR"),     # только две части
            revolut_acc("Revolut — Макс — EUR — лишнее", "EUR"),  # четыре части
        ]
        with mock.patch.object(bv.req_lib, "get", side_effect=make_fake_get(accounts)):
            result = bv.get_revolut_max_accounts()
        self.assertEqual(result, [])

    def test_missing_currency_code_is_ignored_not_a_crash(self):
        accounts = [{"attributes": {"name": "Revolut — Макс — EUR", "currency_code": None}}]
        with mock.patch.object(bv.req_lib, "get", side_effect=make_fake_get(accounts)):
            result = bv.get_revolut_max_accounts()
        self.assertEqual(result, [])


class TestAttentionRevolutItems(unittest.TestCase):
    """K-2, 2026-08-23: два новых пункта «Внимания» — просмотр сверки,
    ожидающий решения (K-1.75), и записанный батч, который можно откатить
    (K-1.5). Три существующих проверки (расход без категории/счёт без
    сверки/копилка сверх цели) замоканы пустыми — тестируем только новую
    часть, не переизобретаем покрытие get_attention() целиком (у него его и
    так не было до этого пункта)."""

    def setUp(self):
        bv._REVOLUT_PENDING_REVIEW = None
        self.tmpdir = tempfile.mkdtemp()
        self.batch_path = os.path.join(self.tmpdir, "viewer-revolut-batch.json")
        self.patcher = mock.patch.object(bv, "REVOLUT_BATCH_PATH", self.batch_path)
        self.patcher.start()
        self.patchers = [
            mock.patch.object(bv, "get_uncategorized_expenses", return_value=[]),
            mock.patch.object(bv, "get_accounts_missing_reconciliation", return_value=[]),
            mock.patch.object(bv, "get_piggy_banks", return_value=[]),
            # 41-2, 2026-08-24: новая проверка тоже бьёт в Firefly (через
            # get_subscription_issues() → req_lib.get) — без мока тесты этого
            # класса дёргали бы настоящую сеть, как и три остальные выше.
            mock.patch.object(bv, "get_subscription_issues", return_value=[]),
        ]
        for p in self.patchers:
            p.start()

    def tearDown(self):
        bv._REVOLUT_PENDING_REVIEW = None
        self.patcher.stop()
        for p in self.patchers:
            p.stop()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_no_pending_review_and_no_batch_gives_empty_attention(self):
        result = bv.get_attention()
        self.assertEqual(result, {"count": 0, "items": []})

    def test_pending_review_shows_as_action_and_counts_toward_badge(self):
        analysis = {"missing": [missing_row("2026-08-10", 12.50)], "ambiguous": [],
                    "other_account": {}, "currency_mismatch": {},
                    "skipped": {"income": 0, "transfer_exchange": 0, "no_amount": 0, "other": 0},
                    "matched_count": 0}
        bv.start_revolut_review("Revolut — Макс — EUR", analysis)
        result = bv.get_attention()
        self.assertEqual(result["count"], 1)
        item = result["items"][0]
        self.assertEqual(item["kind"], "revolut_pending_review")
        self.assertEqual(item["severity"], "action")
        self.assertEqual(item["action"], "revolut_review")
        self.assertIn("Revolut — Макс — EUR", item["detail"])
        self.assertEqual(item["review"]["account"], "Revolut — Макс — EUR")

    def test_recorded_batch_shows_as_info_and_does_not_count_toward_badge(self):
        bv._write_revolut_batch("Revolut — Макс — EUR", ["101", "102"])
        result = bv.get_attention()
        self.assertEqual(result["count"], 0)  # info, не action — не раздувает бейдж
        item = result["items"][0]
        self.assertEqual(item["kind"], "revolut_batch")
        self.assertEqual(item["severity"], "info")
        self.assertEqual(item["action"], "revolut_undo")
        self.assertIn("2", item["detail"])  # count записанных транзакций

    def test_both_pending_review_and_batch_can_show_at_once(self):
        # Не взаимоисключающие случаи: Макс мог подтвердить один прогон
        # (создав батч) и тут же загрузить новый файл для другого счёта.
        bv._write_revolut_batch("Revolut — Макс — EUR", ["101"])
        analysis = {"missing": [missing_row("2026-08-10", 5.0)], "ambiguous": [],
                    "other_account": {}, "currency_mismatch": {},
                    "skipped": {"income": 0, "transfer_exchange": 0, "no_amount": 0, "other": 0},
                    "matched_count": 0}
        bv.start_revolut_review("Revolut — Макс — USD", analysis)
        result = bv.get_attention()
        kinds = {it["kind"] for it in result["items"]}
        self.assertEqual(kinds, {"revolut_pending_review", "revolut_batch"})
        self.assertEqual(result["count"], 1)  # только pending_review — action

    def test_missing_reconciliation_item_carries_account_name_for_the_tap_hint(self):
        # 2026-08-23, прямая просьба Макса: тап по «Счёт без сверки» должен
        # давать чёткую рекомендацию — фронтенду для этого нужно ИМЯ счёта
        # отдельным полем, не выковыривать его из текста detail regex'ом.
        # Патч ВЛОЖЕННЫЙ, поверх уже активного из setUp (return_value=[]) —
        # он подхватится этим тестом и сам размотается своим stop(), не
        # мешая tearDown штатно остановить оригинальный патчер setUp.
        with mock.patch.object(bv, "get_accounts_missing_reconciliation",
                                return_value=["Кошелёк с наличными"]):
            result = bv.get_attention()
        item = next(it for it in result["items"] if it["kind"] == "missing_reconciliation")
        self.assertEqual(item["account"], "Кошелёк с наличными")
        self.assertIsNone(item["tx"])


def bill_page(data, total=None, total_pages=1):
    return FakeResp({
        "data": data,
        "meta": {"pagination": {"total": total if total is not None else len(data), "total_pages": total_pages}},
    })


def bill_tx(date_str):
    return {"attributes": {"transactions": [{"date": date_str}]}}


def bill_item(id_, name="Google AI", active=True, amount_min="9.99", amount_max="9.99",
              currency_symbol="€", next_expected_match=None, repeat_freq="monthly", skip=0):
    return {
        "id": id_,
        "attributes": {
            "name": name, "active": active,
            "amount_min": amount_min, "amount_max": amount_max,
            "currency_symbol": currency_symbol,
            "next_expected_match": next_expected_match,
            "repeat_freq": repeat_freq, "skip": skip,
        },
    }


class TestBillPaymentStatus(unittest.TestCase):
    """41-2, 2026-08-24, прямая просьба Макса: "надо сделать 41ый" (оплата
    подписки, следующий шаг после того, как вопрос PIN и сверки закрылись).
    ЗАМЕРЕНО живым пробником на Pi (research/probe_bill_transactions.py,
    затем probe_bill_transactions2.py — положительный контроль): GET
    /api/v1/bills/{id}/transactions РЕАЛЬНО фильтрует (счётчик вырос ровно
    на 1 после создания тестовой операции с этим bill_id, вернулся к 0
    после удаления) — bill_id как query-параметр обычного /transactions,
    наоборот, молча игнорировался (223 = 223 без фильтра)."""

    def test_no_linked_transactions_gives_zero_and_none(self):
        with mock.patch.object(bv.req_lib, "get", return_value=bill_page([], total=0)):
            result = bv.get_bill_payment_status("5")
        self.assertEqual(result, {"count": 0, "last_date": None})

    def test_last_date_is_the_maximum_not_the_first_or_last_item(self):
        # Порядок ответа Firefly нигде не подтверждён пробником — не
        # полагаемся на него, макс считаем сами по всем строкам страницы.
        data = [bill_tx("2026-08-10"), bill_tx("2026-08-24"), bill_tx("2026-07-01")]
        with mock.patch.object(bv.req_lib, "get", return_value=bill_page(data, total=3)):
            result = bv.get_bill_payment_status("5")
        self.assertEqual(result, {"count": 3, "last_date": "2026-08-24"})

    def test_paginates_across_multiple_pages(self):
        page1 = bill_page([bill_tx("2026-06-01")], total=2, total_pages=2)
        page2 = bill_page([bill_tx("2026-08-24")], total=2, total_pages=2)
        with mock.patch.object(bv.req_lib, "get", side_effect=[page1, page2]):
            result = bv.get_bill_payment_status("5")
        self.assertEqual(result, {"count": 2, "last_date": "2026-08-24"})

    def test_http_error_returns_minus_one_not_zero(self):
        # -1, не 0 — "не удалось узнать" и "точно ни разу не платили" не одно
        # и то же; вызывающий код (get_subscription_issues) должен уметь их
        # различить и не объявлять подписку "без единого платежа" по ошибке сети.
        with mock.patch.object(bv.req_lib, "get", return_value=FakeResp({}, ok=False)):
            result = bv.get_bill_payment_status("5")
        self.assertEqual(result, {"count": -1, "last_date": None})


class TestSubscriptionIssues(unittest.TestCase):
    """41-2: три проверки подписок для «Внимания» — к оплате / пропущена /
    без единого платежа. Источник правды для последних двух — РЕАЛЬНЫЕ
    привязанные транзакции (get_bill_payment_status), не next_expected_match/
    paid_dates самого Firefly (те уже задокументированы как ненадёжные)."""

    def _today_plus(self, days):
        return (bv.datetime.date.today() + bv.datetime.timedelta(days=days)).isoformat()

    def test_due_within_seven_days(self):
        bills = bill_page([bill_item("5", next_expected_match=self._today_plus(5))])
        with mock.patch.object(bv.req_lib, "get", return_value=bills), \
             mock.patch.object(bv, "get_bill_payment_status",
                                return_value={"count": 3, "last_date": self._today_plus(-2)}):
            result = bv.get_subscription_issues()
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["kind"], "subscription_due")
        self.assertEqual(result[0]["days_left"], 5)
        self.assertEqual(result[0]["bill_id"], "5")

    def test_not_due_when_more_than_seven_days_away(self):
        bills = bill_page([bill_item("5", next_expected_match=self._today_plus(20))])
        with mock.patch.object(bv.req_lib, "get", return_value=bills), \
             mock.patch.object(bv, "get_bill_payment_status",
                                return_value={"count": 3, "last_date": self._today_plus(-2)}):
            result = bv.get_subscription_issues()
        self.assertEqual(result, [])

    def test_missed_when_last_payment_older_than_period_times_1_5(self):
        # monthly, skip=0 → период ~30.4 дня × 1.5 ≈ 45.6 — 100 дней назад
        # уверенно за порогом.
        bills = bill_page([bill_item("5", repeat_freq="monthly", skip=0,
                                      next_expected_match=self._today_plus(100))])
        with mock.patch.object(bv.req_lib, "get", return_value=bills), \
             mock.patch.object(bv, "get_bill_payment_status",
                                return_value={"count": 5, "last_date": self._today_plus(-100)}):
            result = bv.get_subscription_issues()
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["kind"], "subscription_missed")
        self.assertEqual(result[0]["last_paid"], self._today_plus(-100))

    def test_not_missed_when_last_payment_within_period(self):
        bills = bill_page([bill_item("5", repeat_freq="monthly", skip=0,
                                      next_expected_match=self._today_plus(20))])
        with mock.patch.object(bv.req_lib, "get", return_value=bills), \
             mock.patch.object(bv, "get_bill_payment_status",
                                return_value={"count": 5, "last_date": self._today_plus(-10)}):
            result = bv.get_subscription_issues()
        self.assertEqual(result, [])

    def test_unpaid_short_circuits_due_check_even_if_next_date_is_close(self):
        # Без единого платежа побеждает — остальные две проверки для такой
        # подписки бессмысленны (нечего сравнивать с датой платежа).
        bills = bill_page([bill_item("5", next_expected_match=self._today_plus(3))])
        with mock.patch.object(bv.req_lib, "get", return_value=bills), \
             mock.patch.object(bv, "get_bill_payment_status",
                                return_value={"count": 0, "last_date": None}):
            result = bv.get_subscription_issues()
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["kind"], "subscription_unpaid")

    def test_inactive_bill_is_excluded(self):
        bills = bill_page([bill_item("5", active=False, next_expected_match=self._today_plus(1))])
        with mock.patch.object(bv.req_lib, "get", return_value=bills), \
             mock.patch.object(bv, "get_bill_payment_status",
                                return_value={"count": 0, "last_date": None}):
            result = bv.get_subscription_issues()
        self.assertEqual(result, [])

    def test_unrecognized_repeat_freq_is_not_guessed_into_missed(self):
        # Тот же принцип, что get_bills_annual_summary: неузнанный repeat_freq
        # не получает угаданный период — просто пропускает проверку "пропущена",
        # не считается автоматически просроченной.
        bills = bill_page([bill_item("5", repeat_freq="fortnightly",
                                      next_expected_match=self._today_plus(30))])
        with mock.patch.object(bv.req_lib, "get", return_value=bills), \
             mock.patch.object(bv, "get_bill_payment_status",
                                return_value={"count": 5, "last_date": self._today_plus(-200)}):
            result = bv.get_subscription_issues()
        self.assertEqual(result, [])  # не "пропущена" (неузнанный период) и не "к оплате" (>7 дней)

    def test_payment_status_error_excludes_the_bill_entirely(self):
        # count=-1 (ошибка чтения) — не гадаем, эта подписка просто не
        # попадает ни в одну из трёх проверок в этом проходе.
        bills = bill_page([bill_item("5", next_expected_match=self._today_plus(1))])
        with mock.patch.object(bv.req_lib, "get", return_value=bills), \
             mock.patch.object(bv, "get_bill_payment_status",
                                return_value={"count": -1, "last_date": None}):
            result = bv.get_subscription_issues()
        self.assertEqual(result, [])


class TestAttentionSubscriptionItems(unittest.TestCase):
    """41-2: как три новых пункта get_subscription_issues() выглядят внутри
    get_attention() — формулировки, severity, count."""

    def setUp(self):
        self.patchers = [
            mock.patch.object(bv, "get_uncategorized_expenses", return_value=[]),
            mock.patch.object(bv, "get_accounts_missing_reconciliation", return_value=[]),
            mock.patch.object(bv, "get_piggy_banks", return_value=[]),
        ]
        for p in self.patchers:
            p.start()

    def tearDown(self):
        for p in self.patchers:
            p.stop()

    def test_due_item_wording_and_severity(self):
        with mock.patch.object(bv, "get_subscription_issues", return_value=[
            {"kind": "subscription_due", "name": "Google AI", "amount": 9.99,
             "currency": "€", "next_date": "2026-09-01", "days_left": 5, "bill_id": "5"},
        ]):
            result = bv.get_attention()
        item = result["items"][0]
        self.assertEqual(item["severity"], "action")
        self.assertEqual(item["title"], "Подписка к оплате")
        self.assertIn("Google AI", item["detail"])
        self.assertIn("5 дней", item["detail"])
        self.assertIn("9.99", item["detail"])
        self.assertEqual(item["bill_id"], "5")
        self.assertIsNone(item["action"])
        self.assertEqual(result["count"], 1)

    def test_missed_item_wording(self):
        with mock.patch.object(bv, "get_subscription_issues", return_value=[
            {"kind": "subscription_missed", "name": "Netflix", "amount": 12.0,
             "currency": "€", "next_date": None, "last_paid": "2026-06-01", "bill_id": "7"},
        ]):
            result = bv.get_attention()
        item = result["items"][0]
        self.assertEqual(item["title"], "Подписка пропущена")
        self.assertIn("Netflix", item["detail"])
        self.assertIn("2026-06-01", item["detail"])

    def test_unpaid_item_wording(self):
        with mock.patch.object(bv, "get_subscription_issues", return_value=[
            {"kind": "subscription_unpaid", "name": "Spotify", "amount": 5.0,
             "currency": "€", "next_date": None, "bill_id": "9"},
        ]):
            result = bv.get_attention()
        item = result["items"][0]
        self.assertEqual(item["title"], "Подписка без платежей")
        self.assertIn("Spotify", item["detail"])

    def test_days_left_pluralization(self):
        for n, word in [(1, "1 день"), (2, "2 дня"), (5, "5 дней"), (21, "21 день")]:
            with mock.patch.object(bv, "get_subscription_issues", return_value=[
                {"kind": "subscription_due", "name": "X", "amount": 1.0, "currency": "€",
                 "next_date": "2026-09-01", "days_left": n, "bill_id": "1"},
            ]):
                result = bv.get_attention()
            self.assertIn(word, result["items"][0]["detail"], f"n={n}")


class TestPinGracePeriod(unittest.TestCase):
    """2026-08-23, прямая просьба Макса: «если PIN вводился, то на ближайший
    час его приложение больше не спрашивает при изменении; при удалении
    записей еще пусть спрашивает». Тестируются чистые функции сессии
    (new_session/session_mark_pin_confirmed/session_pin_grace_active) —
    сами HTTP-обработчики (_handle_edit_transaction и т.п.) в этом файле
    нигде не вызываются напрямую (см. остальные тесты), поэтому граница
    покрытия — тот же уровень, что и у остального модуля."""

    def setUp(self):
        # _sessions — общий модульный словарь; чистим только то, что создаём
        # сами, чтобы не задеть другие тесты (ни один другой тест его не
        # трогает, но чистота ради будущего важнее).
        self.tokens = []

    def tearDown(self):
        for t in self.tokens:
            bv._sessions.pop(t, None)

    def _new(self, user="Макс"):
        token = bv.new_session(user)
        self.tokens.append(token)
        return token

    def test_login_itself_starts_the_grace_window(self):
        # «Вход — это и есть успешный ввод PIN» (комментарий в new_session).
        token = self._new()
        self.assertTrue(bv.session_pin_grace_active(token))

    def test_grace_window_expires_after_pin_grace_seconds(self):
        token = self._new()
        base = time.time()
        with mock.patch.object(bv.time, "time", return_value=base + bv.PIN_GRACE_SECONDS + 1):
            self.assertFalse(bv.session_pin_grace_active(token))

    def test_grace_window_still_active_just_before_expiry(self):
        token = self._new()
        base = time.time()
        with mock.patch.object(bv.time, "time", return_value=base + bv.PIN_GRACE_SECONDS - 1):
            self.assertTrue(bv.session_pin_grace_active(token))

    def test_mark_pin_confirmed_pushes_the_window_forward(self):
        token = self._new()
        base = time.time()
        # Прыгаем почти к концу первого окна, затем подтверждаем PIN ещё раз —
        # окно должно сдвинуться на PIN_GRACE_SECONDS от НОВОГО текущего
        # момента, а не остаться от входа.
        near_end = base + bv.PIN_GRACE_SECONDS - 5
        with mock.patch.object(bv.time, "time", return_value=near_end):
            bv.session_mark_pin_confirmed(token)
        far_after_login_but_within_new_window = base + bv.PIN_GRACE_SECONDS + 100
        with mock.patch.object(bv.time, "time",
                                return_value=far_after_login_but_within_new_window):
            self.assertTrue(bv.session_pin_grace_active(token))

    def test_unknown_or_missing_token_has_no_grace(self):
        self.assertFalse(bv.session_pin_grace_active(None))
        self.assertFalse(bv.session_pin_grace_active("no-such-token"))

    def test_mark_pin_confirmed_is_a_noop_for_unknown_token(self):
        # Не должно бросать исключение и не должно создавать запись сессии.
        bv.session_mark_pin_confirmed("no-such-token")
        self.assertNotIn("no-such-token", bv._sessions)
        bv.session_mark_pin_confirmed(None)  # тоже не должно падать


if __name__ == "__main__":
    unittest.main(verbosity=2)
