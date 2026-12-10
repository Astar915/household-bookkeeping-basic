from datetime import datetime
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bookkeeping.natural_language import ImageAttachment, NaturalLanguageSession
from bookkeeping.product_learning import (
    remember_category_correction,
    retrieve_category_correction,
    retrieve_transaction_category,
)
from bookkeeping.storage import Database


class VisionStub:
    def __init__(self, receipts, status="grouped"):
        self.response = json.dumps({"status": status, "receipts": receipts})
        self.image_count = None

    def complete(self, messages, **kwargs):
        self.image_count = len(messages[-1]["images"])
        return self.response


def receipt(numbers, total="120", date="2026-11-17", **overrides):
    return {
        "image_numbers": numbers, "merchant": "スーパー", "date": date,
        "total": total, "currency": "JPY", "completed": True, "items": ["食材 牛肉"],
        **overrides,
    }


class ReceiptImagePostingTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Database(Path(temp.name) / "test.sqlite3")
        self.addCleanup(self.db.close)
        self.db.initialize()
        self.db.add_account(name="Sample Wallet", account_type="wallet", currency="JPY",
                            opening_balance="10000", opening_date="2020-01-01")
        self.images = [ImageAttachment("a.jpg", "image/jpeg", b"receipt-a"),
                       ImageAttachment("b.jpg", "image/jpeg", b"receipt-b")]

    def session(self, receipts, status="grouped", **options):
        return NaturalLanguageSession(
            self.db, client=VisionStub(receipts, status),
            request_now=datetime.fromisoformat("2026-11-20T12:00:00+09:00"), **options,
        )

    def expenses(self):
        return [tuple(row) for row in self.db.connection.execute(
            "SELECT occurred_on,amount_minor FROM transactions WHERE kind='expense' ORDER BY id"
        )]

    def test_independent_receipts_post_directly_in_upload_order(self):
        agent = self.session([receipt([2], "340", "2026-11-18"), receipt([1])])
        reply = agent.handle("用Sample Wallet付款", images=self.images)
        self.assertEqual(reply.count("已记录消费"), 2, reply)
        self.assertEqual(self.expenses(), [("2026-11-17", 120), ("2026-11-18", 340)])
        self.assertIsNone(agent.pending_state)

    def test_same_receipt_fragments_are_one_purchase(self):
        agent = self.session([receipt([1, 2])])
        reply = agent.handle("用Sample Wallet付款", images=self.images)
        self.assertIn("已记录消费", reply)
        self.assertEqual(self.expenses(), [("2026-11-17", 120)])

    def test_clear_groceries_take_priority_over_wrong_history_and_shared_product_memory(self):
        old_items = ["高原の詩", "しいたけ", "鶏もも肉", "その他"]
        self.db.add_transaction(
            occurred_on="2026-11-16", kind="expense", amount="120", currency="JPY",
            category_name="娱乐", account_name="Sample Wallet", description="、".join(old_items),
        )
        self.assertEqual(retrieve_transaction_category(self.db, old_items, amount="120"), "娱乐")
        agent = self.session([receipt([1], items=old_items)])
        reply = agent.handle("用Sample Wallet付款", images=self.images[:1])
        self.assertIn("食材", reply)
        self.assertNotIn("娱乐", reply)

        remember_category_correction(
            self.db, old_description="高原の詩", new_description="高原の詩", category_name="娱乐",
        )
        self.assertEqual(retrieve_category_correction(self.db, ["高原の詩"]), "娱乐")
        agent = self.session([receipt([1], items=["高原の詩", "その他", "鶏むね肉", "白菜"])])
        reply = agent.handle("用Sample Wallet付款", images=self.images[:1])
        self.assertIn("食材", reply)
        self.assertNotIn("娱乐", reply)

    def test_explicit_category_and_nonfood_receipt_still_work(self):
        agent = self.session([receipt([1], items=["鶏むね肉", "白菜"])])
        reply = agent.handle("用Sample Wallet付款，记为娱乐", images=self.images[:1])
        self.assertIn("娱乐", reply)

        agent = self.session([receipt([1], items=["ゲームソフト"])])
        reply = agent.handle("用Sample Wallet付款", images=self.images[:1])
        self.assertIn("娱乐", reply)

    def test_identical_files_are_only_sent_to_vision_once(self):
        agent = self.session([receipt([1])])
        agent.handle("用Sample Wallet付款", images=[self.images[0], self.images[0]])
        self.assertEqual(agent.client.image_count, 1)
        self.assertEqual(len(self.expenses()), 1)

    def test_distinct_receipts_with_same_amount_and_date_still_post_twice(self):
        agent = self.session([receipt([1]), receipt([2])])
        agent.handle("用Sample Wallet付款", images=self.images)
        self.assertEqual(len(self.expenses()), 2)

    def test_image_only_posts_when_a_saved_payment_rule_resolves_account(self):
        agent = self.session([receipt([1])], payment_hints=[{
            "payment_method": "Sample Wallet", "account_order": ["Sample Wallet"],
            "purpose": "所有日元消费", "currency": "JPY",
        }])
        reply = agent.handle("", images=self.images[:1])
        self.assertIn("已记录消费", reply)
        self.assertEqual(len(self.expenses()), 1)

    def test_missing_payment_account_asks_and_continues_batch_on_answer(self):
        agent = self.session([receipt([1]), receipt([2], "340")])
        reply = agent.handle("", images=self.images)
        self.assertIn("账户", reply)
        self.assertEqual(self.expenses(), [])
        self.assertEqual(agent.pending_state["awaiting_slot"], "account")
        reply = agent.handle("用Sample Wallet付款")
        self.assertIn("已记录消费", reply)
        self.assertIn("第2笔", reply)
        self.assertEqual(len(self.expenses()), 1)
        reply = agent.handle("用Sample Wallet付款")
        self.assertIn("已记录消费", reply)
        self.assertEqual(self.expenses(), [("2026-11-17", 120), ("2026-11-17", 340)])

    def test_receipt_dates_use_printed_date_or_regional_today_per_receipt(self):
        self.db.time_zone = "America/Los_Angeles"
        agent = self.session([receipt([1], date="2026/11/18"), receipt([2], "340", date=None)])
        reply = agent.handle("用Sample Wallet付款", images=self.images)
        self.assertEqual(reply.count("已记录消费"), 2, reply)
        self.assertEqual(self.expenses(), [("2026-11-18", 120), ("2026-11-19", 340)])

    def test_unusable_receipt_date_uses_date_from_user(self):
        agent = self.session([receipt([1], date="2026-11-31")])
        reply = agent.handle("昨天用Sample Wallet付款", images=self.images[:1])
        self.assertIn("已记录消费", reply)
        self.assertEqual(self.expenses(), [("2026-11-19", 120)])

    def test_uncertain_or_incomplete_cover_never_partially_posts(self):
        cases = [
            ("uncertain", [receipt([1, 2])]),
            ("grouped", [receipt([1])]),
            ("grouped", [receipt([1, 2]), receipt([2])]),
        ]
        for status, receipts in cases:
            with self.subTest(status=status, receipts=receipts):
                reply = self.session(receipts, status).handle("用Sample Wallet付款", images=self.images)
                self.assertIn("账本未修改", reply)
                self.assertEqual(self.expenses(), [])

    def test_invalid_receipt_reports_only_failed_checks_and_keeps_the_batch_unposted(self):
        cases = [
            (receipt([2], completed=False, date=None), "未能确认已付款"),
            (receipt([2], currency=None), "币种缺失或不受支持"),
            (receipt([2], "¥1,280"), "实付金额缺失或格式无效"),
            (receipt([2], "100", subtotal="120", discount="0", tax_included=True),
             "实付金额与小票明细不一致"),
            (receipt([2], total=None, currency=None, date=None),
             "币种缺失或不受支持、实付金额缺失或格式无效"),
        ]
        for invalid_receipt, details in cases:
            with self.subTest(details=details):
                agent = self.session([receipt([1]), invalid_receipt])
                reply = agent.handle("用Sample Wallet付款", images=self.images)
                self.assertEqual(reply, f"第2张图：{details}。账本未修改。")
                self.assertEqual(self.expenses(), [])
