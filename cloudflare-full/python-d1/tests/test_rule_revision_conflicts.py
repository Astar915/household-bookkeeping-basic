"""Rule saves reject stale editors without discarding their newer server state."""
from __future__ import annotations

import hashlib
import json
from contextlib import nullcontext
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bookkeeping.payment_preferences import PaymentPromptStore
from bookkeeping.storage import Database, LedgerError
from bookkeeping.web_features import MobileWorkspace


class RuleRevisionConflictTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.db_path = root / "ledger.sqlite3"
        db = Database(self.db_path)
        try:
            db.initialize()
            self.payment_id = db.add_account(
                name="Daily Card", account_type="bank", currency="JPY",
                opening_balance="0", opening_date="2026-01-01",
            )
            self.points_id = db.add_account(
                name="Daily Points", account_type="points", currency="JPY",
                opening_balance="0", opening_date="2026-01-01",
            )
        finally:
            db.close()
        self.payment_store = PaymentPromptStore(root / "payment.json")
        self.workspace = object.__new__(MobileWorkspace)
        self.workspace.locks = {}
        self.workspace.db_path = lambda _uid: self.db_path
        self.workspace.stores = lambda _uid: {"payment_store": self.payment_store}
        self.workspace.after_write = lambda _uid: None
        self.workspace.lock = lambda _uid: nullcontext()

    def test_point_rules_use_revision_check_and_preserve_disabled_state(self):
        db = Database(self.db_path)
        try:
            old_raw = db.get_setting("point_reward_rules_v1", "[]")
        finally:
            db.close()
        old_revision = hashlib.sha256(old_raw.encode("utf-8")).hexdigest()
        rule = {
            "rule_id": "stable-rule-id", "payment_account_id": self.payment_id,
            "points_account_id": self.points_id, "mode": "rate", "rate_bps": 125,
            "timing": "after_days", "days_after": 7, "enabled": False,
        }
        saved = self.workspace._action(
            "fixture-user", "point_rewards", {"rules": [rule], "revision": old_revision},
        )
        db = Database(self.db_path)
        try:
            saved_raw = db.get_setting("point_reward_rules_v1")
        finally:
            db.close()
        saved_rule = json.loads(saved_raw)[0]
        self.assertEqual(saved_rule["rule_id"], "stable-rule-id")
        self.assertFalse(saved_rule["enabled"])
        self.assertEqual(saved["revision"], hashlib.sha256(saved_raw.encode("utf-8")).hexdigest())

        db = Database(self.db_path)
        try:
            db.set_setting("point_reward_rules_v1", '[{"rule_id":"other-device"}]')
        finally:
            db.close()
        with self.assertRaisesRegex(LedgerError, "其他设备更新"):
            self.workspace._action(
                "fixture-user", "point_rewards", {"rules": [rule], "revision": saved["revision"]},
            )
        db = Database(self.db_path)
        try:
            self.assertEqual(db.get_setting("point_reward_rules_v1"), '[{"rule_id":"other-device"}]')
        finally:
            db.close()

    def test_payment_rule_stale_revision_returns_actionable_conflict(self):
        _saved, old_revision = self.payment_store.load_snapshot()
        profile = {"payment_method": "Daily Card", "purpose": "food", "currency": "JPY",
                   "account_order": ["Daily Card"]}
        self.payment_store.save_profiles([profile], expected_revision=old_revision)
        with self.assertRaisesRegex(LedgerError, "其他设备更新"):
            self.workspace._action(
                "fixture-user", "payment_rules", {"profiles": [profile], "revision": old_revision},
            )
        _current, current_revision = self.payment_store.load_snapshot()
        result = self.workspace._action(
            "fixture-user", "payment_rules", {"profiles": [profile], "revision": current_revision},
        )
        _current, saved_revision = self.payment_store.load_snapshot()
        self.assertEqual(result["revision"], saved_revision)


if __name__ == "__main__":
    unittest.main()
