"""Payment allocation modes are persisted, restored, and honored by the Agent."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
import json
import shutil
import sys
import subprocess
import tempfile
import unittest
from contextlib import nullcontext

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bookkeeping.backup_scope import DEFAULT_BACKUP_SCOPE
from bookkeeping.github_sync import restore_sync_bundle
from bookkeeping.localization import translate
from bookkeeping.natural_language import ImageAttachment, NaturalLanguageSession
from bookkeeping.payment_preferences import PaymentPromptStore
from bookkeeping.storage import Database, LedgerError
from bookkeeping.sync_snapshot import build_snapshot, materialize_snapshot_bundle
from bookkeeping.web_features import MobileWorkspace
from worker_payment_store import WorkerPaymentPromptStore


class FixedIntentClient:
    """Return a deterministic parse so the normal Agent entry stays offline."""

    def complete(self, _messages, **_kwargs):
        return json.dumps({
            "action": "expense", "date": "2026-11-22", "amount": "520",
            "currency": "JPY", "account": None, "to_account": None,
            "to_amount": None, "category": "餐饮", "description": "午饭",
            "purchase_items": [], "memo_only": False, "question": None,
            "reply": None, "payment_profile_index": None, "transactions": None,
        }, ensure_ascii=False)


class FixedReceiptClient:
    """Return a deterministic completed receipt without calling a model API."""

    def complete(self, _messages, **_kwargs):
        return json.dumps({
            "status": "grouped",
            "receipts": [{
                "image_numbers": [1], "merchant": "Test Cafe",
                "date": "2026-11-22", "total": "520", "currency": "JPY",
                "completed": True, "items": ["午饭"],
            }],
        }, ensure_ascii=False)


class PaymentAllocationModeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db_path = self.root / "ledger.sqlite3"
        self.db = Database(self.db_path)
        self.addCleanup(self.db.close)
        self.db.initialize()

    def add_wallet(self, name: str, balance: str, account_type: str = "wallet"):
        return self.db.add_account(
            name=name, account_type=account_type, currency="JPY",
            opening_balance=balance, opening_date="2026-01-01",
        )

    def profile(self, accounts, allocation_mode="whole", payment_method=None, strategies=None):
        profile = {
            "payment_method": payment_method or accounts[0], "purpose": "所有消费",
            "currency": "JPY", "account_order": list(accounts),
        }
        if allocation_mode is not None:
            profile["allocation_mode"] = allocation_mode
        if allocation_mode == "per_source":
            strategies = strategies or {}
            profile["account_order_sources"] = [
                {
                    "account_id": str(self.db.connection.execute(
                        "SELECT id FROM accounts WHERE name=?", (name,),
                    ).fetchone()["id"]),
                    "account_name": name,
                    "insufficient_strategy": strategies.get(name, "partial"),
                }
                for name in accounts
            ]
        return profile

    def route(self, profile, user_text="消费1200日元", account=None):
        session = NaturalLanguageSession(
            self.db, client=object(), payment_hints=[profile],
            request_now=datetime.fromisoformat("2026-11-22T12:00:00+09:00"),
        )
        intent = {
            "action": "expense", "date": "2026-11-22", "amount": "1200",
            "currency": "JPY", "account": account, "to_account": None,
            "to_amount": None, "category": "餐饮", "description": "测试消费",
            "purchase_items": [], "memo_only": False, "question": None,
            "reply": None, "payment_profile_index": None,
        }
        reply = session._record_or_clarify(intent, user_text, context_text=user_text)
        return reply

    def transactions(self):
        return [tuple(row) for row in self.db.connection.execute(
            "SELECT a.name,t.amount_minor,t.currency FROM transactions t "
            "JOIN accounts a ON a.id=t.account_id WHERE t.kind='expense' ORDER BY t.id"
        )]

    def breakfast_fixture(self, card_available="700"):
        points_id = self.add_wallet("Reward Points", "18", "points")
        wallet_id = self.add_wallet("Stored Wallet", "112")
        card_id = self.add_wallet("Primary Card", "0", "credit")
        self.db.add_credit_limit_snapshot("Primary Card", "2026-11-22", "5000", card_available)
        profile = {
            "payment_method": "Primary Card",
            "purpose": "外食；当Stored Wallet余额不足以支付整个账单时，顺延使用下一种付款方式",
            "currency": "JPY",
            "account_order": ["Reward Points", "Stored Wallet", "Primary Card"],
            "allocation_mode": "per_source",
            "account_order_sources": [
                {"account_id": str(points_id), "account_name": "Reward Points", "insufficient_strategy": "partial"},
                {"account_id": str(wallet_id), "account_name": "Stored Wallet", "insufficient_strategy": "skip"},
                {"account_id": str(card_id), "account_name": "Primary Card", "insufficient_strategy": "partial"},
            ],
        }
        return profile, points_id, wallet_id, card_id

    def handle_text(self, profiles, text="午饭520"):
        session = NaturalLanguageSession(
            self.db, client=FixedIntentClient(), payment_hints=profiles,
            request_now=datetime.fromisoformat("2026-11-22T12:00:00+09:00"),
        )
        return session.handle(text)

    def handle_receipt(self, profiles):
        session = NaturalLanguageSession(
            self.db, client=FixedReceiptClient(), payment_hints=profiles,
            request_now=datetime.fromisoformat("2026-11-22T12:00:00+09:00"),
        )
        image = ImageAttachment("isolated-receipt.jpg", "image/jpeg", b"isolated receipt")
        return session.handle("记录已付款午饭小票", images=[image])

    def round_trip_worker_profile(self, profile):
        store = WorkerPaymentPromptStore(self.root / "worker-payment.json")
        _settings, revision = store.load_snapshot()
        store.save_profiles([profile], expected_revision=revision)
        return store.load()["profiles"][0]

    def test_whole_payment_skips_wallet_with_400_and_uses_later_fully_funded_account(self):
        self.add_wallet("PayPay Wallet", "400")
        self.add_wallet("Backup Wallet", "2000")

        reply = self.route(self.profile(["PayPay Wallet", "Backup Wallet"]))

        self.assertIn("已记录消费", reply)
        self.assertEqual(self.transactions(), [("Backup Wallet", 1200, "JPY")])

    def test_whole_payment_accepts_exactly_enough_balance(self):
        self.add_wallet("PayPay Wallet", "1200")
        self.add_wallet("Backup Wallet", "5000")

        reply = self.route(self.profile(["PayPay Wallet", "Backup Wallet"]))

        self.assertIn("已记录消费", reply)
        self.assertEqual(self.transactions(), [("PayPay Wallet", 1200, "JPY")])

    def test_whole_payment_skips_points_and_voucher_before_available_credit(self):
        self.add_wallet("Daily Points", "400", "points")
        self.add_wallet("Gift Voucher", "800", "prepaid")
        self.add_wallet("Daily Card", "0", "credit")
        self.db.add_credit_limit_snapshot("Daily Card", "2026-11-22", "3000", "1500")

        reply = self.route(self.profile(
            ["Daily Points", "Gift Voucher", "Daily Card"], payment_method="Daily Card",
        ))

        self.assertIn("已记录消费", reply)
        self.assertEqual(self.transactions(), [("Daily Card", 1200, "JPY")])

    def test_all_sources_shorter_than_bill_write_nothing(self):
        self.add_wallet("PayPay Wallet", "400")
        self.add_wallet("Backup Wallet", "500")

        reply = self.route(self.profile(["PayPay Wallet", "Backup Wallet"]))

        self.assertIn("未写入流水", reply)
        self.assertIn("确认本次实际付款方式", reply)
        self.assertEqual(self.transactions(), [])

    def test_deferred_shortage_message_is_localized(self):
        message = "整笔顺延检查后，扣款顺序中的每个账户单独都不足以支付{required}。各项余额合计为{available}；未写入流水。请确认本次实际付款方式或拆分金额。"
        self.assertIn("全額繰越", translate(message, "ja-JP"))
        self.assertIn("whole-payment deferral", translate(message, "en-US"))

    def test_each_source_can_be_short_while_combined_amount_is_enough(self):
        self.add_wallet("PayPay Wallet", "700")
        self.add_wallet("Backup Wallet", "800")

        reply = self.route(self.profile(["PayPay Wallet", "Backup Wallet"]))

        self.assertIn("合计为1,500", reply)
        self.assertEqual(self.transactions(), [])

    def test_split_mode_still_uses_multiple_sources_in_saved_order(self):
        self.add_wallet("PayPay Wallet", "400")
        self.add_wallet("Backup Wallet", "800")

        reply = self.route(self.profile(["PayPay Wallet", "Backup Wallet"], "split"))

        self.assertIn("已记录消费", reply)
        self.assertEqual(self.transactions(), [
            ("PayPay Wallet", 400, "JPY"), ("Backup Wallet", 800, "JPY"),
        ])

    def test_per_source_points_then_skips_short_wallet_and_uses_card(self):
        self.add_wallet("Daily Points", "100", "points")
        self.add_wallet("PayPay Wallet", "400")
        self.add_wallet("Daily Card", "0", "credit")
        self.db.add_credit_limit_snapshot("Daily Card", "2026-11-22", "5000", "3000")

        reply = self.route(self.profile(
            ["Daily Points", "PayPay Wallet", "Daily Card"], "per_source", "Daily Card",
            {"Daily Points": "partial", "PayPay Wallet": "skip", "Daily Card": "partial"},
        ))

        self.assertIn("已记录消费", reply)
        self.assertEqual(self.transactions(), [
            ("Daily Points", 100, "JPY"), ("Daily Card", 1100, "JPY"),
        ])

    def test_worker_store_round_trips_mode_and_stable_source_policies(self):
        profile, *_ = self.breakfast_fixture()

        restored = self.round_trip_worker_profile(profile)

        self.assertEqual(restored["allocation_mode"], "per_source")
        self.assertEqual(restored["account_order_sources"], profile["account_order_sources"])

    def test_text_agent_uses_reloaded_per_source_policy_for_520_lunch(self):
        profile, *_ = self.breakfast_fixture()
        restored = self.round_trip_worker_profile(profile)

        reply = self.handle_text([restored])

        self.assertIn("已记录消费", reply)
        self.assertEqual(self.transactions(), [
            ("Reward Points", 18, "JPY"), ("Primary Card", 502, "JPY"),
        ])

    def test_receipt_agent_uses_the_same_reloaded_per_source_policy(self):
        profile, *_ = self.breakfast_fixture()
        restored = self.round_trip_worker_profile(profile)

        reply = self.handle_receipt([restored])

        self.assertIn("已记录消费", reply)
        self.assertEqual(self.transactions(), [
            ("Reward Points", 18, "JPY"), ("Primary Card", 502, "JPY"),
        ])

    def test_agent_selects_the_matching_purpose_when_rules_share_payment_method(self):
        dining_profile, *_ = self.breakfast_fixture()
        other_profile = {
            "payment_method": "Primary Card", "purpose": "买菜和超市购物",
            "currency": "JPY", "account_order": ["Primary Card"],
            "allocation_mode": "split",
        }
        store = WorkerPaymentPromptStore(self.root / "same-method-rules.json")
        _settings, revision = store.load_snapshot()
        store.save_profiles([dining_profile, other_profile], expected_revision=revision)
        restored = store.load()["profiles"]

        reply = self.handle_text(restored)

        self.assertIn("已记录消费", reply)
        self.assertEqual(self.transactions(), [
            ("Reward Points", 18, "JPY"), ("Primary Card", 502, "JPY"),
        ])

    def test_worker_mode_can_be_refreshed_and_read_by_a_new_store_instance(self):
        profile, *_ = self.breakfast_fixture()
        path = self.root / "worker-payment.json"
        first = WorkerPaymentPromptStore(path)
        _settings, revision = first.load_snapshot()
        first.save_profiles([profile], expected_revision=revision)

        refreshed = WorkerPaymentPromptStore(path).load()["profiles"][0]

        self.assertEqual(refreshed["allocation_mode"], "per_source")
        self.assertEqual(
            [(source["account_id"], source["insufficient_strategy"])
             for source in refreshed["account_order_sources"]],
            [(source["account_id"], source["insufficient_strategy"])
             for source in profile["account_order_sources"]],
        )

    def test_worker_round_trip_preserves_legacy_missing_mode_marker(self):
        profile, *_ = self.breakfast_fixture()
        profile.pop("allocation_mode")
        profile.pop("account_order_sources")
        path = self.root / "legacy-worker-payment.json"
        path.write_text(json.dumps({
            "version": 2, "revision": 1, "profiles": [profile], "default_index": None,
        }, ensure_ascii=False), encoding="utf-8")
        store = WorkerPaymentPromptStore(path)
        legacy = store.load()["profiles"][0]

        self.assertEqual(legacy["allocation_mode"], "split")
        self.assertFalse(legacy["_allocation_mode_explicit"])
        _settings, revision = store.load_snapshot()
        store.save_profiles([legacy], expected_revision=revision)

        saved = json.loads(path.read_text(encoding="utf-8"))["profiles"][0]
        self.assertNotIn("allocation_mode", saved)
        self.assertNotIn("_allocation_mode_explicit", saved)
        self.assertFalse(store.load()["profiles"][0]["_allocation_mode_explicit"])

    def test_exact_remaining_balance_is_used_by_wallet_skip_strategy(self):
        points_id = self.add_wallet("Reward Points", "18", "points")
        wallet_id = self.add_wallet("Stored Wallet", "502")
        card_id = self.add_wallet("Primary Card", "0", "credit")
        self.db.add_credit_limit_snapshot("Primary Card", "2026-11-22", "5000", "700")
        profile = {
            "payment_method": "Primary Card", "purpose": "外食",
            "currency": "JPY", "account_order": ["Reward Points", "Stored Wallet", "Primary Card"],
            "allocation_mode": "per_source", "account_order_sources": [
                {"account_id": str(points_id), "account_name": "Reward Points", "insufficient_strategy": "partial"},
                {"account_id": str(wallet_id), "account_name": "Stored Wallet", "insufficient_strategy": "skip"},
                {"account_id": str(card_id), "account_name": "Primary Card", "insufficient_strategy": "partial"},
            ],
        }

        reply = self.handle_text([self.round_trip_worker_profile(profile)])

        self.assertIn("已记录消费", reply)
        self.assertEqual(self.transactions(), [
            ("Reward Points", 18, "JPY"), ("Stored Wallet", 502, "JPY"),
        ])

    def test_legacy_deferral_text_migrates_only_when_mode_was_never_saved(self):
        profile, *_ = self.breakfast_fixture()
        profile.pop("allocation_mode")
        profile.pop("account_order_sources")
        store = WorkerPaymentPromptStore(self.root / "legacy-payment.json")
        store.path.write_text(json.dumps({
            "version": 2, "revision": 1, "profiles": [profile], "default_index": None,
        }, ensure_ascii=False), encoding="utf-8")
        legacy = store.load()["profiles"][0]

        reply = self.handle_text([legacy])

        self.assertIn("已记录消费", reply)
        self.assertEqual(self.transactions(), [
            ("Reward Points", 18, "JPY"), ("Primary Card", 502, "JPY"),
        ])

    def test_ambiguous_legacy_deferral_route_fails_closed_without_partial_writes(self):
        self.add_wallet("Reward Points", "18", "points")
        self.add_wallet("Wallet A", "112")
        self.add_wallet("Wallet B", "100")
        self.add_wallet("Primary Card", "0", "credit")
        self.db.add_credit_limit_snapshot("Primary Card", "2026-11-22", "5000", "700")
        profile = {
            "payment_method": "Primary Card",
            "purpose": "外食；当余额不足以支付整个账单时，顺延使用下一种付款方式",
            "currency": "JPY",
            "account_order": ["Reward Points", "Wallet A", "Wallet B", "Primary Card"],
        }
        store = WorkerPaymentPromptStore(self.root / "ambiguous-legacy-payment.json")
        store.path.write_text(json.dumps({
            "version": 2, "revision": 1, "profiles": [profile], "default_index": None,
        }, ensure_ascii=False), encoding="utf-8")
        legacy = store.load()["profiles"][0]

        reply = self.handle_text([legacy])

        self.assertIn("无法唯一确认具体顺延来源", reply)
        self.assertIn("尚未写入", reply)
        self.assertEqual(self.transactions(), [])

    def test_explicit_split_mode_is_not_overridden_by_legacy_wording(self):
        profile, *_ = self.breakfast_fixture()
        profile["allocation_mode"] = "split"
        profile.pop("account_order_sources")
        store = PaymentPromptStore(self.root / "explicit-split-payment.json")
        store.path.write_text(json.dumps({
            "version": 2, "revision": 1, "profiles": [profile], "default_index": None,
        }, ensure_ascii=False), encoding="utf-8")
        explicit_split = store.load()["profiles"][0]

        reply = self.handle_text([explicit_split])

        self.assertIn("已记录消费", reply)
        self.assertEqual(self.transactions(), [
            ("Reward Points", 18, "JPY"), ("Stored Wallet", 112, "JPY"),
            ("Primary Card", 390, "JPY"),
        ])

    def test_explicit_actual_account_overrides_the_saved_per_source_route(self):
        profile, *_ = self.breakfast_fixture()

        reply = self.handle_text([self.round_trip_worker_profile(profile)], "午饭520用Primary Card支付")

        self.assertIn("已记录消费", reply)
        self.assertEqual(self.transactions(), [("Primary Card", 520, "JPY")])

    def test_text_agent_writes_nothing_when_complete_per_source_route_is_short(self):
        profile, *_ = self.breakfast_fixture(card_available="400")
        restored = self.round_trip_worker_profile(profile)

        reply = self.handle_text([restored])

        self.assertIn("未写入任何流水", reply)
        self.assertEqual(self.transactions(), [])

    def test_per_source_wallet_pays_exact_remaining_amount(self):
        self.add_wallet("Daily Points", "100", "points")
        self.add_wallet("PayPay Wallet", "1100")
        self.add_wallet("Daily Card", "0", "credit")
        self.db.add_credit_limit_snapshot("Daily Card", "2026-11-22", "5000", "3000")

        reply = self.route(self.profile(
            ["Daily Points", "PayPay Wallet", "Daily Card"], "per_source", "Daily Card",
            {"Daily Points": "partial", "PayPay Wallet": "skip", "Daily Card": "partial"},
        ))

        self.assertIn("已记录消费", reply)
        self.assertEqual(self.transactions(), [
            ("Daily Points", 100, "JPY"), ("PayPay Wallet", 1100, "JPY"),
        ])

    def test_per_source_without_points_uses_partial_wallet_then_card(self):
        self.add_wallet("PayPay Wallet", "400")
        self.add_wallet("Daily Card", "0", "credit")
        self.db.add_credit_limit_snapshot("Daily Card", "2026-11-22", "5000", "3000")

        reply = self.route(self.profile(
            ["PayPay Wallet", "Daily Card"], "per_source", "Daily Card",
            {"PayPay Wallet": "partial", "Daily Card": "skip"},
        ))

        self.assertIn("已记录消费", reply)
        self.assertEqual(self.transactions(), [
            ("PayPay Wallet", 400, "JPY"), ("Daily Card", 800, "JPY"),
        ])

    def test_per_source_points_cover_the_entire_bill(self):
        self.add_wallet("Daily Points", "1500", "points")
        self.add_wallet("PayPay Wallet", "0")
        self.add_wallet("Daily Card", "0", "credit")
        self.db.add_credit_limit_snapshot("Daily Card", "2026-11-22", "5000", "0")

        reply = self.route(self.profile(
            ["Daily Points", "PayPay Wallet", "Daily Card"], "per_source", "Daily Card",
        ))

        self.assertIn("已记录消费", reply)
        self.assertEqual(self.transactions(), [("Daily Points", 1200, "JPY")])

    def test_per_source_later_short_sources_leave_the_whole_transaction_unwritten(self):
        self.add_wallet("Daily Points", "100", "points")
        self.add_wallet("PayPay Wallet", "400")
        self.add_wallet("Daily Card", "0", "credit")
        self.db.add_credit_limit_snapshot("Daily Card", "2026-11-22", "5000", "600")

        reply = self.route(self.profile(
            ["Daily Points", "PayPay Wallet", "Daily Card"], "per_source", "Daily Card",
            {"Daily Points": "partial", "PayPay Wallet": "skip", "Daily Card": "partial"},
        ))

        self.assertIn("未写入任何流水", reply)
        self.assertIn("还差500", reply)
        self.assertEqual(self.transactions(), [])

    def test_per_source_can_continue_across_multiple_later_sources(self):
        self.add_wallet("Daily Points", "100", "points")
        self.add_wallet("PayPay Wallet", "400")
        self.add_wallet("Gift Voucher", "700", "prepaid")
        self.add_wallet("Daily Card", "0", "credit")
        self.db.add_credit_limit_snapshot("Daily Card", "2026-11-22", "5000", "3000")

        reply = self.route(self.profile(
            ["Daily Points", "PayPay Wallet", "Gift Voucher", "Daily Card"], "per_source", "Daily Card",
            {"Daily Points": "partial", "PayPay Wallet": "skip", "Gift Voucher": "partial", "Daily Card": "partial"},
        ))

        self.assertIn("已记录消费", reply)
        self.assertEqual(self.transactions(), [
            ("Daily Points", 100, "JPY"), ("Gift Voucher", 700, "JPY"), ("Daily Card", 400, "JPY"),
        ])

    def test_legacy_rule_without_mode_keeps_split_behavior(self):
        self.add_wallet("PayPay Wallet", "400")
        self.add_wallet("Backup Wallet", "800")

        reply = self.route(self.profile(["PayPay Wallet", "Backup Wallet"], None))

        self.assertIn("已记录消费", reply)
        self.assertEqual(self.transactions(), [
            ("PayPay Wallet", 400, "JPY"), ("Backup Wallet", 800, "JPY"),
        ])

    def test_explicitly_named_account_still_overrides_whole_payment_rule(self):
        self.add_wallet("PayPay Wallet", "400")
        self.add_wallet("Backup Wallet", "2000")

        reply = self.route(
            self.profile(["PayPay Wallet", "Backup Wallet"]),
            user_text="用PayPay Wallet支付1200日元", account="PayPay Wallet",
        )

        self.assertIn("已记录消费", reply)
        self.assertEqual(self.transactions(), [("PayPay Wallet", 1200, "JPY")])

    def test_rule_action_persists_mode_and_returns_new_revision(self):
        self.add_wallet("PayPay Wallet", "400")
        store = PaymentPromptStore(self.root / "payment.json")
        workspace = object.__new__(MobileWorkspace)
        workspace.locks = {}
        workspace.db_path = lambda _uid: self.db_path
        workspace.stores = lambda _uid: {"payment_store": store}
        workspace.after_write = lambda _uid: None
        workspace.lock = lambda _uid: nullcontext()
        _current, revision = store.load_snapshot()

        result = workspace._action(
            "fixture-user", "payment_rules",
            {"profiles": [self.profile(["PayPay Wallet"])], "revision": revision},
        )

        saved, saved_revision = store.load_snapshot()
        self.assertEqual(result["revision"], saved_revision)
        self.assertEqual(saved["profiles"][0]["allocation_mode"], "whole")
        with self.assertRaisesRegex(LedgerError, "其他设备更新"):
            workspace._action(
                "fixture-user", "payment_rules",
                {"profiles": [self.profile(["PayPay Wallet"], "split")], "revision": revision},
            )
        self.assertEqual(store.load()["profiles"][0]["allocation_mode"], "whole")

    def test_rule_action_normalizes_source_names_by_stable_account_id(self):
        points_id = self.add_wallet("Daily Points", "100", "points")
        wallet_id = self.add_wallet("Daily Wallet", "400")
        self.add_wallet("Primary Wallet", "0")
        store = PaymentPromptStore(self.root / "payment.json")
        workspace = object.__new__(MobileWorkspace)
        workspace.locks = {}
        workspace.db_path = lambda _uid: self.db_path
        workspace.stores = lambda _uid: {"payment_store": store}
        workspace.after_write = lambda _uid: None
        workspace.lock = lambda _uid: nullcontext()
        _current, revision = store.load_snapshot()
        profile = self.profile(
            ["Daily Points", "Daily Wallet"], "per_source", "Daily Wallet",
            {"Daily Points": "partial", "Daily Wallet": "skip"},
        )
        self.db.rename_account(wallet_id, "Renamed Wallet")
        profile["payment_method"] = "Renamed Wallet"

        result = workspace._action(
            "fixture-user", "payment_rules", {"profiles": [profile], "revision": revision},
        )

        saved, saved_revision = store.load_snapshot()
        self.assertEqual(result["revision"], saved_revision)
        self.assertEqual(saved["profiles"][0]["account_order"], ["Daily Points", "Renamed Wallet"])
        self.assertEqual(saved["profiles"][0]["account_order_sources"], [
            {"account_id": str(points_id), "account_name": "Daily Points", "insufficient_strategy": "partial"},
            {"account_id": str(wallet_id), "account_name": "Renamed Wallet", "insufficient_strategy": "skip"},
        ])

    def test_per_source_rule_routes_by_stable_id_after_account_rename(self):
        self.add_wallet("Daily Points", "100", "points")
        wallet_id = self.add_wallet("Daily Wallet", "400")
        self.add_wallet("Daily Card", "0", "credit")
        self.db.add_credit_limit_snapshot("Daily Card", "2026-11-22", "5000", "3000")
        profile = self.profile(
            ["Daily Points", "Daily Wallet", "Daily Card"], "per_source", "Daily Card",
            {"Daily Points": "partial", "Daily Wallet": "skip", "Daily Card": "partial"},
        )
        self.db.rename_account(wallet_id, "Renamed Wallet")

        reply = self.route(profile)

        self.assertIn("已记录消费", reply)
        self.assertEqual(self.transactions(), [
            ("Daily Points", 100, "JPY"), ("Daily Card", 1100, "JPY"),
        ])

    def test_deleted_source_reference_is_not_rebound_to_recreated_account_name(self):
        old_id = self.add_wallet("PayPay Wallet", "400")
        self.add_wallet("Primary Wallet", "0")
        profile = self.profile(
            ["PayPay Wallet", "Primary Wallet"], "per_source", "Primary Wallet",
            {"PayPay Wallet": "skip", "Primary Wallet": "partial"},
        )
        with self.db.connection:
            self.db.connection.execute("DELETE FROM accounts WHERE id=?", (old_id,))
        new_id = self.add_wallet("PayPay Wallet", "400")
        self.assertNotEqual(old_id, new_id)
        store = PaymentPromptStore(self.root / "payment.json")
        workspace = object.__new__(MobileWorkspace)
        workspace.locks = {}
        workspace.db_path = lambda _uid: self.db_path
        workspace.stores = lambda _uid: {"payment_store": store}
        workspace.after_write = lambda _uid: None
        workspace.lock = lambda _uid: nullcontext()
        _current, revision = store.load_snapshot()

        with self.assertRaisesRegex(LedgerError, "账户已删除"):
            workspace._action(
                "fixture-user", "payment_rules", {"profiles": [profile], "revision": revision},
            )

    def test_legacy_store_profile_defaults_to_split_and_new_mode_is_validated(self):
        legacy = PaymentPromptStore._parse_settings({
            "version": 1, "profiles": [{"payment_method": "Wallet", "purpose": "food"}],
            "default_index": None,
        })
        self.assertEqual(legacy["profiles"][0]["allocation_mode"], "split")
        self.assertNotIn("_allocation_mode_explicit", legacy["profiles"][0])
        with self.assertRaises(ValueError):
            PaymentPromptStore._parse_settings({
                "version": 2, "profiles": [{"payment_method": "Wallet", "purpose": "food",
                                               "allocation_mode": "partial"}],
                "default_index": None,
            })

    def test_per_source_store_rejects_duplicate_stable_account_references(self):
        with self.assertRaises(ValueError):
            PaymentPromptStore._parse_settings({
                "version": 2,
                "profiles": [{
                    "payment_method": "Wallet", "purpose": "food", "allocation_mode": "per_source",
                    "account_order": ["Wallet", "Points"],
                    "account_order_sources": [
                        {"account_id": "1", "account_name": "Wallet", "insufficient_strategy": "partial"},
                        {"account_id": 1, "account_name": "Points", "insufficient_strategy": "skip"},
                    ],
                }],
                "default_index": None,
            })

    def test_github_and_gitee_backup_restore_preserve_mode(self):
        self.add_wallet("PayPay Wallet", "400")
        source_store = PaymentPromptStore(self.root / "source-payment.json")
        whole_profile = self.profile(["PayPay Wallet"], "whole")
        per_source_profile = self.profile(
            ["PayPay Wallet"], "per_source", strategies={"PayPay Wallet": "skip"},
        )
        source_store.save_profiles([whole_profile, per_source_profile])
        snapshot = build_snapshot(
            self.db_path, payment_store=source_store,
            include_scope=DEFAULT_BACKUP_SCOPE, include_receipt_images=False,
            created_at="2026-11-22T03:00:00+00:00",
        )
        bundle = materialize_snapshot_bundle(snapshot.manifest, snapshot.files)

        for provider in ("github", "gitee"):
            with self.subTest(provider=provider):
                target_dir = self.root / provider
                target_dir.mkdir()
                target_database = target_dir / "ledger.sqlite3"
                target_db = Database(target_database)
                target_db.initialize()
                target_db.close()
                target_store = PaymentPromptStore(target_dir / "payment.json")
                restore_sync_bundle(
                    bundle, target_database, payment_store=target_store,
                    backup_directory=target_dir / "backups", backup_provider=provider,
                )
                self.assertEqual(target_store.load()["profiles"][0]["allocation_mode"], "whole")
                restored = target_store.load()["profiles"][1]
                self.assertEqual(restored["allocation_mode"], "per_source")
                self.assertEqual(restored["account_order_sources"], per_source_profile["account_order_sources"])

    def test_web_asset_exposes_three_language_mode_choices_and_captures_draft(self):
        public = Path(__file__).resolve().parents[2] / "public" / "mobile.js"
        source = public.read_text(encoding="utf-8")
        self.assertIn('data-rule-key="allocation_mode"', source)
        self.assertIn('m("按顺序分摊","順に分割","Split in order")', source)
        self.assertIn('m("余额不足时整笔顺延","残高不足時は全額を次へ","Defer the whole payment if short")', source)
        self.assertIn('"per_source"', source)
        self.assertIn('rule.account_order_sources', source)
        self.assertIn('m("不足以付清剩余时跳过"', source)
        self.assertIn('allocation_mode:"split"', source)
        self.assertIn('rule._allocation_mode_explicit=true', source)
        if not shutil.which("node"):
            self.skipTest("Node is required for the frontend draft capture check")
        script = r'''
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const mobile=fs.readFileSync('cloudflare-full/public/mobile.js','utf8');
const start=mobile.indexOf('function capturePaymentRulesDraft(');
const end=mobile.indexOf('function captureRuleEditorFocus(',start);
const fields=[
 {dataset:{ruleKey:'allocation_mode'},value:'whole'},
 {dataset:{ruleKey:'payment_method'},value:'PayPay Wallet'},
 {dataset:{ruleKey:'purpose'},value:'all groceries'},
 {dataset:{ruleKey:'currency'},value:'JPY'},
];
const node={dataset:{rule:'0'}};
const sourceInput=(name,id,strategy)=>({value:name,selectedOptions:[{dataset:{accountId:id}}],closest:()=>({nextElementSibling:{querySelector:()=>({value:strategy})}})});
let orderInputs=[sourceInput('PayPay Wallet','11','partial'),sourceInput('Backup Wallet','22','skip')];
const ctx={paymentRulesDraft:[{}],paymentRulesDraftDirty:false,paymentRulesDraftRevision:'r1',
 paymentRulesConflict:false,paymentRulesActiveIndex:0,selectedPage:'more',moreTab:'rules',
 workspace:{preferences:{paymentRules:[{allocation_mode:'split'}],paymentRevision:'r1'}},
 deepCopy:value=>JSON.parse(JSON.stringify(value)),$$(selector,scope){
 if(selector==='#modulePanel [data-rule]')return [node];
 if(selector==='[data-rule-key]')return fields;
 if(selector==='[data-order]')return orderInputs;
 return [];
}};
vm.createContext(ctx);vm.runInContext(mobile.slice(start,end),ctx);
ctx.capturePaymentRulesDraft();
assert.equal(ctx.paymentRulesDraft[0].allocation_mode,'whole');
assert.deepEqual(ctx.paymentRulesDraft[0].account_order,['PayPay Wallet','Backup Wallet']);
assert.deepEqual(ctx.paymentRulesDraft[0].account_order_sources,[
 {account_id:'11',account_name:'PayPay Wallet',insufficient_strategy:'partial'},
 {account_id:'22',account_name:'Backup Wallet',insufficient_strategy:'skip'},
]);
orderInputs=[orderInputs[1],orderInputs[0]];
ctx.capturePaymentRulesDraft();
assert.deepEqual(ctx.paymentRulesDraft[0].account_order,['Backup Wallet','PayPay Wallet']);
assert.deepEqual(ctx.paymentRulesDraft[0].account_order_sources.map(source=>[source.account_id,source.insufficient_strategy]),[['22','skip'],['11','partial']]);
ctx.paymentRulesDraftDirty=true;
ctx.syncPaymentRulesDraftFromWorkspace({preferences:{paymentRules:[{allocation_mode:'split'}],paymentRevision:'r2'}});
assert.equal(ctx.paymentRulesDraft[0].allocation_mode,'whole');
assert.equal(ctx.paymentRulesConflict,true);
'''
        result = subprocess.run(
            [shutil.which("node"), "-e", script],
            cwd=Path(__file__).resolve().parents[3],
            capture_output=True, encoding="utf-8", timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
