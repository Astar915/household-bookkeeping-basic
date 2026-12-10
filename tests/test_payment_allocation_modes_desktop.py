from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from bookkeeping.natural_language import NaturalLanguageSession
from bookkeeping.payment_preferences import PaymentPromptStore
from bookkeeping.storage import Database, seed_demo_data


class FixedIntentClient:
    def complete(self, _messages, **_kwargs):
        return json.dumps({
            "action": "expense", "date": "2026-11-25", "amount": "520",
            "currency": "JPY", "account": None, "to_account": None,
            "to_amount": None, "category": "餐饮", "description": "午饭",
            "purchase_items": [], "memo_only": False, "question": None,
            "reply": None, "payment_profile_index": 1,
        }, ensure_ascii=False)


class DesktopPaymentAllocationModeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.database = Database(self.root / "isolated-ledger.sqlite3")
        self.addCleanup(self.database.close)
        self.database.initialize()
        seed_demo_data(self.database)
        self.points_id = self.database.add_account(
            name="Reward Points", account_type="points", currency="JPY",
            opening_balance="18", opening_date="2026-01-01",
        )
        self.wallet_id = self.database.add_account(
            name="Stored Wallet", account_type="wallet", currency="JPY",
            opening_balance="112", opening_date="2026-01-01",
        )
        self.card_id = self.database.add_account(
            name="Primary Card", account_type="credit", currency="JPY",
            opening_balance="0", opening_date="2026-01-01",
        )
        self.database.add_credit_limit_snapshot(
            "Primary Card", "2026-11-25", "5000", "502",
        )

    def profile(self, mode: str = "per_source", available: int = 502) -> dict[str, object]:
        if available != 502:
            self.database.connection.execute(
                "UPDATE credit_limit_snapshots SET available_minor=? WHERE account_id=? AND snapshot_date=?",
                (available, self.card_id, "2026-11-25"),
            )
        return {
            "payment_method": "Primary Card",
            "purpose": "午饭",
            "currency": "JPY",
            "account_order": ["Reward Points", "Stored Wallet", "Primary Card"],
            "allocation_mode": mode,
            "account_order_sources": [
                {"account_id": str(self.points_id), "account_name": "Reward Points", "insufficient_strategy": "partial"},
                {"account_id": str(self.wallet_id), "account_name": "Stored Wallet", "insufficient_strategy": "skip"},
                {"account_id": str(self.card_id), "account_name": "Primary Card", "insufficient_strategy": "partial"},
            ],
        }

    def run_expense(self, profiles: list[dict[str, object]]) -> str:
        session = NaturalLanguageSession(
            self.database, FixedIntentClient(), payment_hints=profiles,
        )
        return session.handle("今天午饭520日元")

    def transactions(self) -> list[tuple[str, int]]:
        return [
            (str(row["name"]), int(row["amount_minor"]))
            for row in self.database.connection.execute(
                "SELECT a.name,t.amount_minor FROM transactions t "
                "JOIN accounts a ON a.id=t.account_id "
                "WHERE t.source='natural_language_api' AND t.kind='expense' ORDER BY t.id"
            )
        ]

    def test_per_source_skip_wallet_and_use_card_for_remaining_502(self) -> None:
        config = PaymentPromptStore(self.root / "payment_prompts.json")
        config.save_profiles([self.profile()])
        loaded_profile = config.all_profiles()[0]

        reply = self.run_expense([loaded_profile])

        self.assertIn("已记录消费", reply)
        self.assertEqual(self.transactions(), [("Reward Points", 18), ("Primary Card", 502)])

    def test_per_source_short_total_writes_no_partial_transactions(self) -> None:
        config = PaymentPromptStore(self.root / "payment_prompts.json")
        config.save_profiles([self.profile(available=501)])

        reply = self.run_expense(config.all_profiles())

        self.assertIn("还差1", reply)
        self.assertIn("未写入任何流水", reply)
        self.assertEqual(self.transactions(), [])

    def test_whole_mode_defers_when_no_single_source_covers_the_bill(self) -> None:
        profile = self.profile(mode="whole")

        reply = self.run_expense([profile])

        self.assertIn("每个账户单独都不足", reply)
        self.assertIn("未写入流水", reply)
        self.assertEqual(self.transactions(), [])

    def test_stable_account_ids_survive_account_rename(self) -> None:
        profile = self.profile()
        with self.database.connection:
            self.database.connection.execute("UPDATE accounts SET name='Renamed Points' WHERE id=?", (self.points_id,))
            self.database.connection.execute("UPDATE accounts SET name='Renamed Wallet' WHERE id=?", (self.wallet_id,))
            self.database.connection.execute("UPDATE accounts SET name='Renamed Card' WHERE id=?", (self.card_id,))

        reply = self.run_expense([profile])

        self.assertIn("已记录消费", reply)
        self.assertEqual(self.transactions(), [("Renamed Points", 18), ("Renamed Card", 502)])

    def test_explicit_split_is_not_changed_by_legacy_deferral_words(self) -> None:
        profile = self.profile(mode="split")
        profile["purpose"] = "午饭；当Stored Wallet余额不足以支付整个账单时，顺延使用下一种付款方式"
        profile.pop("account_order_sources")

        reply = self.run_expense([profile])

        self.assertIn("已记录消费", reply)
        self.assertEqual(self.transactions(), [
            ("Reward Points", 18), ("Stored Wallet", 112), ("Primary Card", 390),
        ])

    def test_unambiguous_legacy_deferral_is_inferred_as_per_source_skip(self) -> None:
        profile = self.profile()
        profile["purpose"] = "午饭；当Stored Wallet余额不足以支付整个账单时，顺延使用下一种付款方式"
        profile.pop("allocation_mode")
        profile.pop("account_order_sources")
        config = PaymentPromptStore(self.root / "legacy-payment.json")
        config.save_profiles([profile])

        reply = self.run_expense(config.all_profiles())

        self.assertIn("已记录消费", reply)
        self.assertEqual(self.transactions(), [("Reward Points", 18), ("Primary Card", 502)])

    def test_ambiguous_legacy_deferral_fails_closed_without_writes(self) -> None:
        self.database.add_account(
            name="Second Wallet", account_type="wallet", currency="JPY",
            opening_balance="100", opening_date="2026-01-01",
        )
        profile = {
            "payment_method": "Primary Card",
            "purpose": "午饭；当钱包余额不足以支付整个账单时，顺延使用下一种付款方式",
            "account_order": ["Reward Points", "Stored Wallet", "Second Wallet", "Primary Card"],
        }

        reply = self.run_expense([profile])

        self.assertIn("无法唯一确认具体顺延来源", reply)
        self.assertEqual(self.transactions(), [])


if __name__ == "__main__":
    unittest.main()
