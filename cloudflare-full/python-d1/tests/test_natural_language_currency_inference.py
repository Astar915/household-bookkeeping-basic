"""Regression tests for deterministic natural-language currency inference."""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bookkeeping.fx_rates import JpyRate
from bookkeeping.natural_language import (
    NaturalLanguageSession,
    _explicit_amount_currency,
    _unambiguous_decimal_amount,
)
from bookkeeping.storage import Database


class NaturalLanguageCurrencyInferenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Database(Path(self.temp.name) / "currency-inference.sqlite3")
        self.addCleanup(self.db.close)
        self.db.initialize()

    def _transfer_session(self):
        self.db.add_account(
            name="USD Wallet", account_type="wallet", currency="USD",
            opening_balance="1000.00", opening_date="2020-01-01",
        )
        self.db.add_account(
            name="CNY Wallet", account_type="wallet", currency="CNY",
            opening_balance="1000.00", opening_date="2020-01-01",
        )
        self.db.add_account(
            name="JPY Bank", account_type="bank", currency="JPY",
            opening_balance="100000", opening_date="2020-01-01",
        )
        return NaturalLanguageSession(
            self.db, client=object(),
            request_now=datetime.fromisoformat("2026-11-19T12:00:00+09:00"),
        )

    @staticmethod
    def _transfer_intent(source, target, amount=None, currency=None, to_amount=None):
        return {
            "action": "transfer", "date": "2026-11-19", "amount": amount,
            "currency": currency, "account": source, "to_account": target,
            "to_amount": to_amount, "category": None, "description": "currency transfer",
            "purchase_items": [], "memo_only": False, "question": None,
            "reply": None, "payment_profile_index": None,
        }

    def _stored_transfer(self):
        return self.db.connection.execute(
            "SELECT t.amount_minor,t.currency,t.to_amount_minor,ta.currency AS to_currency "
            "FROM transactions t JOIN accounts ta ON ta.id=t.to_account_id"
        ).fetchone()

    def test_cross_currency_transfer_uses_each_directional_amount(self):
        session = self._transfer_session()
        text = "从 USD Wallet 转出 100 USD，转入 CNY Wallet，到账 720.50 CNY"
        intent = self._transfer_intent("USD Wallet", "CNY Wallet", "720.50", "USD", "100")

        reply = session._record_or_clarify(intent, text, context_text=text)

        self.assertIn("已记录转账/还款", reply)
        row = self._stored_transfer()
        self.assertEqual(
            (row["amount_minor"], row["currency"], row["to_amount_minor"], row["to_currency"]),
            (10000, "USD", 72050, "CNY"),
        )

    def test_reverse_cross_currency_transfer_keeps_source_and_destination_sides(self):
        session = self._transfer_session()
        text = "从 CNY Wallet 转出 720.50 CNY，转入 USD Wallet，到账 100 USD"
        intent = self._transfer_intent("CNY Wallet", "USD Wallet", "100", "USD", "720.50")

        reply = session._record_or_clarify(intent, text, context_text=text)

        self.assertIn("已记录转账/还款", reply)
        row = self._stored_transfer()
        self.assertEqual(
            (row["amount_minor"], row["currency"], row["to_amount_minor"], row["to_currency"]),
            (72050, "CNY", 10000, "USD"),
        )

    def test_jpy_to_usd_single_decimal_is_not_used_as_source_amount(self):
        session = self._transfer_session()
        text = "从 JPY Bank 转出到 USD Wallet，到账 5.25 USD"
        intent = self._transfer_intent("JPY Bank", "USD Wallet", "5.25", "USD")

        reply = session._record_or_clarify(intent, text, context_text=text)

        self.assertIn("补充按JPY计价的转出金额", reply)
        self.assertEqual(self.db.connection.execute("SELECT COUNT(*) FROM transactions").fetchone()[0], 0)

    def test_cross_currency_missing_or_contradictory_amounts_write_nothing(self):
        session = self._transfer_session()
        missing = "从 USD Wallet 转出 100 USD 到 CNY Wallet"
        reply = session._record_or_clarify(
            self._transfer_intent("USD Wallet", "CNY Wallet", "100", "USD"),
            missing, context_text=missing,
        )
        self.assertIn("补充实际转入金额", reply)
        contradictory = "从 USD Wallet 转出 100 CNY 到 CNY Wallet，到账 720.50 CNY"
        reply = session._record_or_clarify(
            self._transfer_intent("USD Wallet", "CNY Wallet", "720.50", "CNY", "100"),
            contradictory, context_text=contradictory,
        )
        self.assertIn("方向/币种不一致", reply)
        self.assertEqual(self.db.connection.execute("SELECT COUNT(*) FROM transactions").fetchone()[0], 0)

    def test_pending_transfer_answer_cannot_replace_source_amount(self):
        class TransferReplyClient:
            def complete(self, messages, **kwargs):
                return (
                    '{"action":"transfer","date":"2026-11-19","amount":"720.50",'
                    '"currency":"CNY","account":"USD Wallet","to_account":"CNY Wallet",'
                    '"to_amount":"720.50","category":null,"description":"transfer",'
                    '"purchase_items":[],"memo_only":false,"question":null,"reply":null,'
                    '"payment_profile_index":null,"transactions":null}'
                )

        self._transfer_session()
        session = NaturalLanguageSession(
            self.db, client=TransferReplyClient(),
            request_now=datetime.fromisoformat("2026-11-19T12:00:00+09:00"),
        )
        session.pending_state = {
            "intent": self._transfer_intent("USD Wallet", "CNY Wallet", "100", "USD"),
            "original_text": "从 USD Wallet 转出 100 USD 到 CNY Wallet",
            "question": "这是跨币种转账，请补充实际转入金额。",
            "awaiting_slot": "to_amount",
        }

        reply = session.handle("到账 720.50 CNY")

        self.assertIn("已记录转账/还款", reply)
        row = self._stored_transfer()
        self.assertEqual((row["amount_minor"], row["to_amount_minor"]), (10000, 72050))

    def test_batch_transfer_candidate_uses_same_two_sided_validation(self):
        session = self._transfer_session()
        candidate = self._transfer_intent("JPY Bank", "USD Wallet", "5.25", "USD")
        candidate["source_text"] = "从 JPY Bank 转出到 USD Wallet，到账 5.25 USD"

        reply = session._process_batch_intents(
            [candidate], candidate["source_text"],
            datetime.fromisoformat("2026-11-19T12:00:00+09:00"),
        )

        self.assertIn("补充按JPY计价的转出金额", reply)
        self.assertEqual(self.db.connection.execute("SELECT COUNT(*) FROM transactions").fetchone()[0], 0)
        self.assertEqual(session.pending_state["intent"]["action"], "transfer")

    def test_same_currency_transfer_keeps_single_amount_behavior(self):
        self.db.add_account(
            name="JPY Wallet A", account_type="wallet", currency="JPY",
            opening_balance="10000", opening_date="2020-01-01",
        )
        self.db.add_account(
            name="JPY Wallet B", account_type="wallet", currency="JPY",
            opening_balance="0", opening_date="2020-01-01",
        )
        session = NaturalLanguageSession(self.db, client=object())
        text = "JPY Wallet A 转到 JPY Wallet B 500日元"

        reply = session._record_or_clarify(
            self._transfer_intent("JPY Wallet A", "JPY Wallet B", "500", "JPY", "999"),
            text, context_text=text,
        )

        self.assertIn("已记录转账/还款", reply)
        row = self.db.connection.execute(
            "SELECT amount_minor,to_amount_minor FROM transactions"
        ).fetchone()
        self.assertEqual((row["amount_minor"], row["to_amount_minor"]), (500, 500))

    def test_plain_decimal_amount_is_unambiguous_and_dates_are_ignored(self):
        self.assertEqual(
            _unambiguous_decimal_amount("2026-11-19 买了57.71日用品"), "57.71"
        )
        self.assertEqual(
            _unambiguous_decimal_amount("购买1,234.56日用品"), "1234.56"
        )
        self.assertIsNone(_unambiguous_decimal_amount("买200日用品"))
        self.assertIsNone(_unambiguous_decimal_amount("返还2.3%积分"))
        self.assertIsNone(_unambiguous_decimal_amount("汇率7.2，金额57.71"))

    def test_explicit_currency_is_not_replaced_by_decimal_heuristic(self):
        self.assertEqual(_explicit_amount_currency("57.71日元"), ("57.71", "JPY"))
        self.assertEqual(_explicit_amount_currency("57.71人民币"), ("57.71", "CNY"))
        self.assertEqual(_explicit_amount_currency("CNY 57.71日用品"), ("57.71", "CNY"))
        self.assertEqual(_explicit_amount_currency("消费CNY57.71日用品"), ("57.71", "CNY"))

    def test_decimal_expense_uses_unique_cny_payment_rule_instead_of_model_jpy(self):
        self.db.add_account(
            name="CNY Wallet", account_type="wallet", currency="CNY",
            opening_balance="1000.00", opening_date="2020-01-01",
        )
        self.db.add_account(
            name="Rakuten Card", account_type="credit", currency="JPY",
            opening_balance="0", opening_date="2020-01-01",
        )
        session = NaturalLanguageSession(
            self.db,
            client=object(),
            payment_hints=[{
                "payment_method": "CNY Wallet",
                "purpose": "默认所有人民币消费",
                "account_order": ["CNY Wallet"],
                "currency": "CNY",
            }],
            request_now=datetime.fromisoformat("2026-11-19T12:00:00+09:00"),
        )
        # Simulate the model's current failure mode: it returns a JPY default
        # and guesses the wrong card, despite the user's unmarked decimal.
        intent = {
            "action": "expense", "date": "2026-11-19", "amount": "57.71",
            "currency": "JPY", "account": "Rakuten Card", "to_account": None,
            "to_amount": None, "category": "日用品", "description": "日用品",
            "purchase_items": [], "memo_only": False, "question": None,
            "reply": None, "payment_profile_index": 1,
        }
        with patch(
            "bookkeeping.fx_rates.resolve_jpy_rate",
            return_value=JpyRate(Decimal("20"), "2026-11-19", "test rate"),
        ):
            reply = session._record_or_clarify(intent, "57.71日用品")

        self.assertIn("已记录消费", reply)
        row = self.db.connection.execute(
            "SELECT t.amount_minor,t.currency,a.name AS account_name "
            "FROM transactions t JOIN accounts a ON a.id=t.account_id"
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual((row["amount_minor"], row["currency"], row["account_name"]),
                         (5771, "CNY", "CNY Wallet"))

    def test_decimal_expense_routes_to_unique_usd_payment_rule(self):
        self.db.add_account(
            name="USD Wallet", account_type="wallet", currency="USD",
            opening_balance="1000.00", opening_date="2020-01-01",
        )
        session = NaturalLanguageSession(
            self.db,
            client=object(),
            payment_hints=[{
                "payment_method": "USD Wallet",
                "purpose": "默认所有美元消费",
                "account_order": ["USD Wallet"],
                "currency": "USD",
            }],
            request_now=datetime.fromisoformat("2026-11-19T12:00:00+09:00"),
        )
        intent = {
            "action": "expense", "date": "2026-11-19", "amount": "57.71",
            "currency": "JPY", "account": None, "to_account": None,
            "to_amount": None, "category": "日用品", "description": "日用品",
            "purchase_items": [], "memo_only": False, "question": None,
            "reply": None, "payment_profile_index": None,
        }
        with patch(
            "bookkeeping.fx_rates.resolve_jpy_rate",
            return_value=JpyRate(Decimal("150"), "2026-11-19", "test rate"),
        ):
            reply = session._record_or_clarify(intent, "57.71日用品")

        self.assertIn("已记录消费", reply)
        row = self.db.connection.execute(
            "SELECT t.amount_minor,t.currency,a.name AS account_name "
            "FROM transactions t JOIN accounts a ON a.id=t.account_id"
        ).fetchone()
        self.assertEqual((row["amount_minor"], row["currency"], row["account_name"]),
                         (5771, "USD", "USD Wallet"))

    def test_decimal_expense_uses_model_matched_usd_rule_outside_local_scene_vocabulary(self):
        self.db.add_account(
            name="USD Wallet", account_type="wallet", currency="USD",
            opening_balance="1000.00", opening_date="2020-01-01",
        )
        session = NaturalLanguageSession(
            self.db,
            client=object(),
            payment_hints=[{
                "payment_method": "USD Wallet",
                "purpose": "仅限北美网站的特定商品购买",
                "account_order": ["USD Wallet"],
                "currency": "USD",
            }],
            request_now=datetime.fromisoformat("2026-11-19T12:00:00+09:00"),
        )
        intent = {
            "action": "expense", "date": "2026-11-19", "amount": "57.71",
            "currency": "JPY", "account": None, "to_account": None,
            "to_amount": None, "category": "日用品", "description": "日用品",
            "purchase_items": [], "memo_only": False, "question": None,
            "reply": None, "payment_profile_index": 1,
        }
        with patch(
            "bookkeeping.fx_rates.resolve_jpy_rate",
            return_value=JpyRate(Decimal("150"), "2026-11-19", "test rate"),
        ):
            reply = session._record_or_clarify(
                intent, "在北美网站买了日用品57.71"
            )

        self.assertIn("已记录消费", reply)
        row = self.db.connection.execute(
            "SELECT t.amount_minor,t.currency,a.name AS account_name "
            "FROM transactions t JOIN accounts a ON a.id=t.account_id"
        ).fetchone()
        self.assertEqual((row["amount_minor"], row["currency"], row["account_name"]),
                         (5771, "USD", "USD Wallet"))

    def test_decimal_expense_uses_explicit_usd_account(self):
        self.db.add_account(
            name="USD Wallet", account_type="wallet", currency="USD",
            opening_balance="1000.00", opening_date="2020-01-01",
        )
        session = NaturalLanguageSession(self.db, client=object())
        intent = {
            "action": "expense", "date": "2026-11-19", "amount": "57.71",
            "currency": "JPY", "account": None, "to_account": None,
            "to_amount": None, "category": "日用品", "description": "日用品",
            "purchase_items": [], "memo_only": False, "question": None,
            "reply": None, "payment_profile_index": None,
        }

        reply = session._record_or_clarify(
            intent,
            "57.71日用品，用USD Wallet付款",
            context_text="57.71日用品，用USD Wallet付款",
        )

        self.assertIn("已记录消费", reply)
        row = self.db.connection.execute(
            "SELECT t.amount_minor,t.currency,a.name AS account_name "
            "FROM transactions t JOIN accounts a ON a.id=t.account_id"
        ).fetchone()
        self.assertEqual((row["amount_minor"], row["currency"], row["account_name"]),
                         (5771, "USD", "USD Wallet"))

    def test_unmarked_decimal_asks_when_usd_and_cny_rules_both_match(self):
        for name, currency in (("USD Wallet", "USD"), ("CNY Wallet", "CNY")):
            self.db.add_account(
                name=name, account_type="wallet", currency=currency,
                opening_balance="1000.00", opening_date="2020-01-01",
            )
        session = NaturalLanguageSession(
            self.db,
            client=object(),
            payment_hints=[
                {
                    "payment_method": "USD Wallet",
                    "purpose": "默认所有美元消费",
                    "account_order": ["USD Wallet"],
                    "currency": "USD",
                },
                {
                    "payment_method": "CNY Wallet",
                    "purpose": "默认所有人民币消费",
                    "account_order": ["CNY Wallet"],
                    "currency": "CNY",
                },
            ],
        )
        intent = {
            "action": "expense", "date": "2026-11-19", "amount": "57.71",
            "currency": "JPY", "account": None, "to_account": None,
            "to_amount": None, "category": "日用品", "description": "日用品",
            "purchase_items": [], "memo_only": False, "question": None,
            "reply": None, "payment_profile_index": None,
        }

        reply = session._record_or_clarify(intent, "57.71日用品")

        self.assertIn("不能只凭小数点判断", reply)
        self.assertEqual(
            self.db.connection.execute("SELECT COUNT(*) FROM transactions").fetchone()[0], 0
        )
        self.assertIsNone(intent["currency"])

    def test_explicit_jpy_account_keeps_its_currency_and_rejects_decimal(self):
        self.db.add_account(
            name="Rakuten Card", account_type="credit", currency="JPY",
            opening_balance="0", opening_date="2020-01-01",
        )
        session = NaturalLanguageSession(self.db, client=object())
        intent = {
            "action": "expense", "date": "2026-11-19", "amount": "57.71",
            "currency": "CNY", "account": "Rakuten Card", "to_account": None,
            "to_amount": None, "category": "日用品", "description": "日用品",
            "purchase_items": [], "memo_only": False, "question": None,
            "reply": None, "payment_profile_index": None,
        }
        reply = session._record_or_clarify(
            intent, "57.71日用品，用Rakuten Card付款"
        )
        self.assertNotIn("已记录消费", reply)
        self.assertEqual(
            self.db.connection.execute("SELECT COUNT(*) FROM transactions").fetchone()[0], 0
        )
        self.assertEqual(intent["currency"], "JPY")

    def test_unmarked_decimal_does_not_guess_from_a_stale_jpy_payment_rule(self):
        self.db.add_account(
            name="Rakuten Card", account_type="credit", currency="JPY",
            opening_balance="0", opening_date="2020-01-01",
        )
        session = NaturalLanguageSession(
            self.db,
            client=object(),
            payment_hints=[{
                "payment_method": "Rakuten Card",
                "purpose": "日用品消费",
                "account_order": ["Rakuten Card"],
                "currency": "JPY",
            }],
        )
        intent = {
            "action": "expense", "date": "2026-11-19", "amount": "57.71",
            "currency": "JPY", "account": "Rakuten Card", "to_account": None,
            "to_amount": None, "category": "日用品", "description": "日用品",
            "purchase_items": [], "memo_only": False, "question": None,
            "reply": None, "payment_profile_index": 1,
        }

        reply = session._record_or_clarify(intent, "57.71日用品")

        self.assertNotIn("已记录消费", reply)
        self.assertIn("不能只凭小数点判断", reply)
        self.assertIsNone(intent["currency"])
        self.assertIsNone(intent["payment_profile_index"])
        self.assertEqual(
            self.db.connection.execute("SELECT COUNT(*) FROM transactions").fetchone()[0], 0
        )


if __name__ == "__main__":
    unittest.main()
