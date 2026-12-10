"""Regression coverage for overlapping note based point reward rules."""
from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path
import sys
import tempfile
from types import ModuleType
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bookkeeping.point_rewards import process_due_point_rewards, reward_due_date
from bookkeeping.backup_scope import DEFAULT_BACKUP_SCOPE
from bookkeeping.github_sync import _missing_point_reward_preferences, restore_sync_bundle
from bookkeeping.payment_preferences import PaymentPromptStore
from bookkeeping.region_time import regional_today
from bookkeeping.sync_snapshot import build_snapshot, materialize_snapshot_bundle
from bookkeeping.storage import Database, LedgerError


class PointRewardRuleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Database(Path(self.temp.name) / "points.sqlite3")
        self.addCleanup(self.db.close)
        self.db.initialize()
        self.payment_id = self.db.add_account(
            name="Mercari Card", account_type="bank", currency="JPY",
            opening_balance="0", opening_date="2020-01-01",
        )
        self.mercari_points_id = self.db.add_account(
            name="Mercari积分", account_type="points", currency="JPY",
            opening_balance="0", opening_date="2020-01-01",
        )
        self.d_points_id = self.db.add_account(
            name="d积分", account_type="points", currency="JPY",
            opening_balance="0", opening_date="2020-01-01",
        )
        self.rate_rule = {
            "rule_id": "rule-mercari-rate",
            "payment_account_id": self.payment_id,
            "points_account_id": self.mercari_points_id,
            "mode": "rate", "rate_bps": 230, "timing": "monthly_day",
            "monthly_day": 16, "note": "仅限煤炉上买东西",
        }
        self.threshold_rule = {
            "rule_id": "rule-d-points-tier",
            "payment_account_id": self.payment_id,
            "points_account_id": self.d_points_id,
            "mode": "threshold", "step_jpy": 1000, "points_per_step": 1,
            "timing": "after_days", "days_after": 5,
            "note": "仅限煤炉上买东西",
        }

    def purchase(self, amount: int, description: str) -> int:
        return self.db.add_transaction(
            occurred_on="2026-11-18", kind="expense", amount=amount, currency="JPY",
            description=description, category_name="其他", account_name="Mercari Card",
        )

    def sync(self, transaction_id: int, rules: list[dict]) -> int:
        # Keep fixtures that expect a next-day schedule stable when the real
        # calendar advances past their fixed November 2026 purchase date.
        with patch("bookkeeping.region_time.regional_today", return_value="2026-11-18"):
            with self.db.connection:
                return self.db._sync_auto_point_reward(transaction_id, rule_overrides=rules)

    def test_999_yen_mercari_purchase_gets_floored_23_percent_reward(self):
        purchase_id = self.purchase(999, "煤炉买手表")
        self.sync(purchase_id, [self.rate_rule, self.threshold_rule])

        plan = self.db.pending_point_reward_schedules()
        self.assertEqual(len(plan), 1)
        self.assertEqual(plan[0]["purchase_transaction_id"], purchase_id)
        self.assertEqual(plan[0]["amount_minor"], 22)
        self.assertEqual(plan[0]["due_date"], "2026-12-16")
        self.assertEqual(plan[0]["points_account_name"], "Mercari积分")

        calendar = self.db.point_calendar_months(self.mercari_points_id, 2026, 12, 1)
        self.assertEqual(calendar["days"]["2026-12-16"]["pending_minor"], "22")
        d_calendar = self.db.point_calendar_months(self.d_points_id, 2026, 12, 1)
        self.assertNotIn("2026-12-16", d_calendar["days"])

    def test_redeeming_credited_points_does_not_rewrite_the_earning_day(self):
        mizuho_points_id = self.db.add_account(
            name="瑞穗积分", account_type="points", currency="JPY",
            opening_balance="0", opening_date="2020-01-01",
        )
        self.db.add_transaction(
            occurred_on="2026-11-04", kind="income", amount=425, currency="JPY",
            description="已到账积分", category_name="积分返还", account_name="Mercari积分",
        )
        self.db.add_transaction(
            occurred_on="2026-11-18", kind="transfer", amount=425, currency="JPY",
            description="兑换为瑞穗积分", account_name="Mercari积分",
            to_account_name="瑞穗积分", to_amount=425,
        )

        source_calendar = self.db.point_calendar_months(self.mercari_points_id, 2026, 11, 1)
        target_calendar = self.db.point_calendar_months(mizuho_points_id, 2026, 11, 1)
        self.assertEqual(source_calendar["days"]["2026-11-04"]["earned_minor"], "425")
        self.assertNotIn("2026-11-18", target_calendar["days"])

        # Historical calendar totals remain manually correctable after redemption.
        self.db.set_point_calendar_total(self.mercari_points_id, "2026-11-04", 430)
        corrected = self.db.point_calendar_months(self.mercari_points_id, 2026, 11, 1)
        self.assertEqual(corrected["days"]["2026-11-04"]["earned_minor"], "430")

    def test_threshold_rewards_only_count_complete_spending_steps(self):
        rule = {
            "rule_id": "paypay-200-yen-tier",
            "payment_account_id": self.payment_id,
            "points_account_id": self.d_points_id,
            "mode": "threshold", "step_jpy": 200, "points_per_step": 2,
            "timing": "immediate", "note": "",
        }
        for amount, expected in ((199, 0), (200, 2), (399, 2), (400, 4)):
            with self.subTest(amount=amount):
                purchase_id = self.purchase(amount, f"满额积分测试 {amount} 日元")
                self.sync(purchase_id, [rule])
                schedule = next(
                    (row for row in self.db.pending_point_reward_schedules()
                     if row["purchase_transaction_id"] == purchase_id),
                    None,
                )
                actual = 0 if schedule is None else int(schedule["amount_minor"])
                self.assertEqual(actual, expected)
                if expected:
                    self.assertEqual(schedule["due_date"], "2026-11-19")
                posted = self.db.connection.execute(
                    "SELECT 1 FROM transactions WHERE source LIKE ?",
                    (f"auto_point_reward:{purchase_id}:%",),
                ).fetchone()
                self.assertIsNone(posted)

    def test_immediate_reward_waits_for_the_next_local_midnight_and_posts_once(self):
        rule = {
            "rule_id": "next-midnight-default",
            "payment_account_id": self.payment_id,
            "points_account_id": self.mercari_points_id,
            "mode": "rate", "rate_bps": 100, "timing": "immediate", "note": "",
        }
        purchase_id = self.purchase(500, "日常消费")
        self.sync(purchase_id, [rule])

        schedule = next(row for row in self.db.pending_point_reward_schedules()
                        if row["purchase_transaction_id"] == purchase_id)
        self.assertEqual((schedule["amount_minor"], schedule["due_date"]), (5, "2026-11-19"))
        self.assertEqual(process_due_point_rewards(self.db, "2026-11-18"), [])
        self.assertEqual(process_due_point_rewards(self.db, "2026-11-19")[0]["amount_minor"], 5)
        self.assertEqual(process_due_point_rewards(self.db, "2026-11-19"), [])
        reward = self.db.connection.execute(
            "SELECT occurred_on,amount_minor FROM transactions WHERE source LIKE ?",
            (f"auto_point_reward:{purchase_id}:%",),
        ).fetchone()
        self.assertEqual((reward["occurred_on"], int(reward["amount_minor"])), ("2026-11-19", 5))

    def test_calendar_can_create_edit_cancel_and_settle_a_blank_future_day(self):
        created = self.db.set_point_calendar_pending_total(self.mercari_points_id, "2026-12-20", 8)
        self.assertTrue(created["manual_schedule"])
        pending = self.db.pending_point_reward_schedules()
        self.assertEqual(len(pending), 1)
        schedule_id = int(pending[0]["schedule_id"])
        self.assertEqual((pending[0]["schedule_kind"], pending[0]["amount_minor"],
                          pending[0]["due_date"]), ("manual", 8, "2026-12-20"))
        self.assertEqual(
            self.db.point_calendar_months(self.mercari_points_id, 2026, 12, 1)
            ["days"]["2026-12-20"]["pending_minor"],
            "8",
        )

        edited = self.db.set_point_calendar_pending_total(self.mercari_points_id, "2026-12-20", 11)
        self.assertEqual(edited["previous_pending_minor"], 8)
        self.assertEqual(len(self.db.pending_point_reward_schedules()), 1)
        self.assertEqual(self.db.pending_point_reward_schedules()[0]["schedule_id"], schedule_id)
        self.assertEqual(self.db.pending_point_reward_schedules()[0]["amount_minor"], 11)

        self.assertEqual(process_due_point_rewards(self.db, "2026-12-19"), [])
        settled = process_due_point_rewards(self.db, "2026-12-20")
        self.assertEqual(len(settled), 1)
        self.assertEqual((settled[0]["purchase_transaction_id"], settled[0]["amount_minor"]), (None, 11))
        self.assertEqual(settled[0]["due_date"], "2026-12-20")
        self.assertEqual(process_due_point_rewards(self.db, "2026-12-20"), [])
        self.assertEqual(self.db.pending_point_reward_schedules(), [])
        reward = self.db.connection.execute(
            "SELECT occurred_on,amount_minor,source,description FROM transactions WHERE source LIKE 'manual_point_reward:%'"
        ).fetchone()
        self.assertEqual((reward["occurred_on"], int(reward["amount_minor"])), ("2026-12-20", 11))
        self.assertIn("积分日历手动设置", reward["description"])

    def test_blank_future_day_with_zero_does_not_create_a_schedule(self):
        result = self.db.set_point_calendar_pending_total(self.mercari_points_id, "2026-12-21", 0)
        self.assertFalse(result["manual_schedule"])
        self.assertEqual(result["pending_minor"], 0)
        self.assertEqual(self.db.pending_point_reward_schedules(), [])

    def test_calendar_rejects_received_and_pending_points_before_account_opening(self):
        today = date.fromisoformat(regional_today(self.db.time_zone))
        earned_on = (today - timedelta(days=2)).isoformat()
        pending_on = (today + timedelta(days=1)).isoformat()
        opening_on = (today + timedelta(days=2)).isoformat()
        late_opening_id = self.db.add_account(
            name="Late opening points", account_type="points", currency="JPY",
            opening_balance="0", opening_date=opening_on,
        )
        with self.assertRaisesRegex(LedgerError, "早于积分账户期初日期"):
            self.db.set_point_calendar_total(late_opening_id, earned_on, 4)
        with self.assertRaisesRegex(LedgerError, "早于积分账户期初日期"):
            self.db.set_point_calendar_pending_total(late_opening_id, pending_on, 3)
        self.assertEqual(
            self.db.connection.execute(
                "SELECT COUNT(*) FROM transactions WHERE account_id=?", (late_opening_id,),
            ).fetchone()[0],
            0,
        )
        self.assertEqual(self.db.pending_point_reward_schedules(), [])
        with self.db.connection:
            self.db.connection.execute(
                "INSERT INTO point_calendar_manual_schedules "
                "(points_account_id,due_date,amount_minor,created_at,updated_at) VALUES (?,?,?,?,?)",
                (late_opening_id, pending_on, 3, "fixture", "fixture"),
            )
        cancelled = self.db.set_point_calendar_pending_total(late_opening_id, pending_on, 0)
        self.assertEqual(cancelled["cancelled_schedule_count"], 1)
        self.assertEqual(self.db.pending_point_reward_schedules(), [])

    def test_due_point_reward_stays_unposted_if_account_opening_date_was_moved_forward(self):
        points_id = self.db.add_account(
            name="Future opening points", account_type="points", currency="JPY",
            opening_balance="0", opening_date="2026-11-19",
        )
        self.db.connection.execute(
            "INSERT INTO point_calendar_manual_schedules "
            "(points_account_id,due_date,amount_minor,created_at,updated_at) VALUES (?,?,?,?,?)",
            (points_id, "2026-11-18", 4, "fixture", "fixture"),
        )

        events = process_due_point_rewards(self.db, "2026-11-20")

        self.assertEqual(events[0]["status"], "before_account_opening")
        self.assertIsNone(events[0]["transaction_id"])
        self.assertEqual(
            self.db.connection.execute(
                "SELECT COUNT(*) FROM transactions WHERE account_id=?", (points_id,),
            ).fetchone()[0],
            0,
        )

    def test_zero_cancels_a_manual_future_plan(self):
        self.db.set_point_calendar_pending_total(self.mercari_points_id, "2026-12-22", 6)
        result = self.db.set_point_calendar_pending_total(self.mercari_points_id, "2026-12-22", 0)
        self.assertEqual(result["previous_pending_minor"], 6)
        self.assertEqual(result["cancelled_schedule_count"], 1)
        self.assertFalse(any(row["due_date"] == "2026-12-22"
                             for row in self.db.pending_point_reward_schedules()))

    def test_manual_future_plan_is_included_in_and_respects_backup_scope(self):
        self.db.set_point_calendar_pending_total(self.mercari_points_id, "2026-12-23", 7)

        class EmptySkillStore:
            def load(self):
                return None

        class EmptyPaymentStore:
            def load(self):
                return {"version": 2, "profiles": []}

        args = {
            "payment_store": EmptyPaymentStore(),
            "bookkeeping_skill_store": EmptySkillStore(),
            "food_skill_store": EmptySkillStore(),
            "include_receipt_images": False,
        }
        full_snapshot = build_snapshot(self.db.path, **args)
        manual_rows = [
            json.loads(body)
            for name, body in full_snapshot.files.items()
            if "/point_calendar_manual_schedules/" in name
        ]
        self.assertEqual(len(manual_rows), 1)
        self.assertEqual(manual_rows[0]["row"]["amount_minor"], 7)
        self.assertEqual(manual_rows[0]["row"]["due_date"], "2026-12-23")

        bills_excluded = {**DEFAULT_BACKUP_SCOPE, "bills": False}
        scoped_snapshot = build_snapshot(self.db.path, include_scope=bills_excluded, **args)
        self.assertFalse(any("point_calendar_manual_schedules" in name
                             for name in scoped_snapshot.files))

    def test_reward_rules_remain_in_snapshot_when_optional_settings_are_excluded(self):
        rules = [self.rate_rule, self.threshold_rule]
        self.db.set_setting("point_reward_rules_v1", json.dumps(rules, ensure_ascii=False))
        self.db.set_setting("delete_linked_point_rewards_v1", "false")
        self.db.set_setting("ui_language", "en")

        class EmptySkillStore:
            def load(self):
                return None

        class EmptyPaymentStore:
            def load(self):
                return {"version": 2, "profiles": []}

        scope = {**DEFAULT_BACKUP_SCOPE, "settings": False}
        snapshot = build_snapshot(
            self.db.path,
            payment_store=EmptyPaymentStore(),
            bookkeeping_skill_store=EmptySkillStore(),
            food_skill_store=EmptySkillStore(),
            include_receipt_images=False,
            include_scope=scope,
        )
        settings = {
            row["key"]: row["value"]
            for body in snapshot.files.values()
            if (record := json.loads(body)).get("table") == "settings"
            for row in [record["row"]]
        }
        self.assertEqual(json.loads(settings["point_reward_rules_v1"]), rules)
        self.assertEqual(settings["delete_linked_point_rewards_v1"], "false")
        self.assertNotIn("ui_language", settings)

        class EmptySkillStore:
            def load(self):
                return None

        restored_path = Path(self.temp.name) / "restored.sqlite3"
        restored_db = Database(restored_path)
        restored_db.initialize()
        restored_db.close()
        bundle = materialize_snapshot_bundle(snapshot.manifest, snapshot.files)
        restore_sync_bundle(
            bundle,
            restored_path,
            payment_store=PaymentPromptStore(Path(self.temp.name) / "payment-prompts.json"),
            bookkeeping_skill_store=EmptySkillStore(),
            food_skill_store=EmptySkillStore(),
            receipt_image_directory=Path(self.temp.name) / "restored-receipts",
            backup_directory=Path(self.temp.name) / "restore-backups",
        )
        restored_db = Database(restored_path)
        restored_db.initialize()
        self.addCleanup(restored_db.close)
        self.assertEqual(json.loads(restored_db.get_setting("point_reward_rules_v1")), rules)
        self.assertEqual(restored_db.get_setting("delete_linked_point_rewards_v1"), "false")

    def test_restore_preserves_reward_rules_missing_from_an_older_backup_but_honors_explicit_empty(self):
        rules_json = json.dumps([self.rate_rule], ensure_ascii=False)
        self.db.set_setting("point_reward_rules_v1", rules_json)
        self.db.set_setting("delete_linked_point_rewards_v1", "false")
        incoming_path = Path(self.temp.name) / "older-backup.sqlite3"
        incoming = Database(incoming_path)
        incoming.initialize()
        self.addCleanup(incoming.close)

        preserved = {row[0]: row for row in _missing_point_reward_preferences(self.db.path, incoming_path)}
        self.assertEqual(preserved["point_reward_rules_v1"][1], rules_json)
        self.assertEqual(preserved["delete_linked_point_rewards_v1"][1], "false")

        incoming.set_setting("point_reward_rules_v1", "[]")
        preserved = {row[0]: row for row in _missing_point_reward_preferences(self.db.path, incoming_path)}
        self.assertNotIn("point_reward_rules_v1", preserved)
        self.assertIn("delete_linked_point_rewards_v1", preserved)

    def test_immediate_due_date_rolls_over_at_year_end(self):
        self.assertEqual(reward_due_date("2026-12-31", "immediate"), "2027-01-01")

    def test_multiple_matching_rules_keep_separate_accounts_and_due_dates(self):
        purchase_id = self.purchase(1000, "煤炉买手表")
        with patch("bookkeeping.region_time.regional_today", return_value="2026-11-22"):
            with self.db.connection:
                expected = self.db._sync_auto_point_reward(
                    purchase_id, rule_overrides=[self.rate_rule, self.threshold_rule],
                )
        self.assertEqual(expected, 24)  # 1000*2.3% floors to 23, plus one tier point.

        schedules = self.db.pending_point_reward_schedules()
        self.assertEqual(
            sorted((row["points_account_name"], row["amount_minor"], row["due_date"]) for row in schedules),
            [("Mercari积分", 23, "2026-12-16"), ("d积分", 1, "2026-11-23")],
        )
        self.assertEqual(
            self.db.point_calendar_months(self.mercari_points_id, 2026, 12, 1)["days"]["2026-12-16"]["pending_minor"],
            "23",
        )

        posted = process_due_point_rewards(self.db, "2026-11-23")
        self.assertEqual(len(posted), 1)
        self.assertEqual(posted[0]["purchase_transaction_id"], purchase_id)
        self.assertEqual(posted[0]["amount_minor"], 1)
        self.assertEqual(posted[0]["points_account_name"], "d积分")
        self.assertEqual(process_due_point_rewards(self.db, "2026-11-23"), [])
        remaining = self.db.pending_point_reward_schedules()
        self.assertEqual([(row["points_account_name"], row["amount_minor"]) for row in remaining], [("Mercari积分", 23)])

    def test_calendar_edit_updates_multiple_rules_for_the_same_day(self):
        first_id = self.purchase(999, "煤炉买手表 A")
        second_id = self.purchase(1000, "煤炉买手表 B")
        self.sync(first_id, [self.rate_rule, self.threshold_rule])
        self.sync(second_id, [self.rate_rule, self.threshold_rule])
        result = self.db.set_point_calendar_pending_total(self.mercari_points_id, "2026-12-16", 50)
        self.assertEqual(result["previous_pending_minor"], 45)
        self.assertEqual(result["pending_minor"], 50)
        calendar = self.db.point_calendar_months(self.mercari_points_id, 2026, 12, 1)
        self.assertEqual(calendar["days"]["2026-12-16"]["pending_minor"], "50")
        self.assertEqual(sum(row["amount_minor"] for row in self.db.pending_point_reward_schedules()
                             if row["points_account_name"] == "Mercari积分"), 50)
        cleared = self.db.set_point_calendar_pending_total(self.mercari_points_id, "2026-12-16", 0)
        self.assertEqual(cleared["cancelled_schedule_count"], 2)
        self.assertFalse(any(row["points_account_name"] == "Mercari积分"
                             for row in self.db.pending_point_reward_schedules()))

    def test_conditional_note_prevents_an_early_fallback_reward(self):
        fallback = {
            "rule_id": "blank-note-default", "payment_account_id": self.payment_id,
            "points_account_id": self.mercari_points_id, "mode": "rate", "rate_bps": 100,
            "timing": "immediate", "note": "",
        }
        self.db.set_setting("point_reward_rules_v1", json.dumps([fallback, self.rate_rule], ensure_ascii=False))
        purchase_id = self.purchase(999, "煤炉买手表")
        # The condition is evaluated asynchronously; it must not post the 1% default early.
        self.assertEqual(self.db.pending_point_reward_schedules(), [])
        self.assertEqual(self.db.connection.execute(
            "SELECT COUNT(*) FROM transactions WHERE source LIKE 'auto_point_reward:%'"
        ).fetchone()[0], 0)

    def test_background_agent_applies_every_rule_in_a_matched_note_group(self):
        user_id = "fixture-user"
        root = Path(self.temp.name) / "worker"
        config = {
            "profiles": [{"id": "bookkeeping", "api_url": "https://model.example/v1/chat/completions",
                          "api_key": "synthetic-key", "model": "fixture-model"}],
            "agents": {"bookkeeping": "bookkeeping"},
            "timeZone": "Asia/Tokyo", "pointRewardWarnings": [],
        }
        fake_crypto = ModuleType("secret_crypto")
        async def fake_encrypt(*_args, **_kwargs):
            return ""
        async def fake_decrypt(*_args, **_kwargs):
            return "{}"
        fake_crypto.encrypt_text = fake_encrypt
        fake_crypto.decrypt_text = fake_decrypt
        runtime_was_loaded = "ledger_runtime" in sys.modules
        with patch.dict(sys.modules, {"secret_crypto": fake_crypto}):
            from ledger_runtime import WorkerMobileWorkspace
        runtime = WorkerMobileWorkspace(root, user_id, config, {})
        db = Database(runtime.db_path(user_id))
        db.initialize()
        payment_id = db.add_account(
            name="Mercari Card", account_type="bank", currency="JPY",
            opening_balance="0", opening_date="2020-01-01",
        )
        mercari_points_id = db.add_account(
            name="Mercari积分", account_type="points", currency="JPY",
            opening_balance="0", opening_date="2020-01-01",
        )
        d_points_id = db.add_account(
            name="d积分", account_type="points", currency="JPY",
            opening_balance="0", opening_date="2020-01-01",
        )
        rate_rule = {**self.rate_rule, "payment_account_id": payment_id,
                     "points_account_id": mercari_points_id}
        threshold_rule = {**self.threshold_rule, "payment_account_id": payment_id,
                          "points_account_id": d_points_id}
        fallback_rule = {
            "rule_id": "blank-note-default", "payment_account_id": payment_id,
            "points_account_id": mercari_points_id, "mode": "rate", "rate_bps": 100,
            "timing": "immediate", "note": "",
        }
        db.set_setting("point_reward_rules_v1", json.dumps(
            [fallback_rule, rate_rule, threshold_rule], ensure_ascii=False,
        ))
        purchase_id = db.add_transaction(
            occurred_on="2026-11-18", kind="expense", amount=999, currency="JPY",
            description="煤炉买手表", category_name="其他", account_name="Mercari Card",
        )
        fallback_purchase_id = db.add_transaction(
            occurred_on="2026-11-18", kind="expense", amount=500, currency="JPY",
            description="日常消费买饮料", category_name="其他", account_name="Mercari Card",
        )
        db.close()

        seen_purchases = []

        class FakeModelClient:

            def __init__(self, *_args, **_kwargs):
                self.usage = {"prompt_tokens": 0, "completion_tokens": 0}

            def complete(self, messages, **_kwargs):
                nonlocal purchase_id
                request = json.loads(messages[-1]["content"])
                purchases = request["purchases"]
                seen_purchases.extend(purchases)
                matches = []
                for purchase in purchases:
                    selected = [condition["condition_id"] for condition in purchase["conditions"]
                                if "煤炉" in purchase["description"]
                                and condition["note"] == "仅限煤炉上买东西"]
                    matches.append({"transaction_id": purchase["transaction_id"],
                                    "condition_ids": selected})
                return json.dumps({"matches": matches})

            def usage_snapshot(self):
                return self.usage

        try:
            with patch("bookkeeping.natural_language.OpenAICompatibleClient", FakeModelClient):
                with patch(
                    "bookkeeping.region_time.regional_today",
                    return_value="2026-11-18",
                ):
                    result = runtime._point_reward_agent(user_id, {
                        "transactionIds": [purchase_id, fallback_purchase_id],
                        "sourceText": "煤炉上买手表999日元；日常消费买饮料500日元，用Mercari Card付款",
                    })
        finally:
            if not runtime_was_loaded:
                sys.modules.pop("ledger_runtime", None)
        self.assertEqual(result["processed"], 2)
        self.assertEqual(len(seen_purchases[0]["conditions"]), 1)
        self.assertEqual(seen_purchases[0]["conditions"][0]["rule_count"], 2)

        check = Database(runtime.db_path(user_id))
        try:
            schedules = check.pending_point_reward_schedules()
            self.assertEqual(
                sorted((row["purchase_transaction_id"], row["amount_minor"], row["due_date"],
                        row["points_account_name"]) for row in schedules),
                sorted(((purchase_id, 22, "2026-12-16", "Mercari积分"),
                        (fallback_purchase_id, 5, "2026-11-19", "Mercari积分"))),
            )
            immediate_rewards = check.connection.execute(
                "SELECT amount_minor FROM transactions WHERE source LIKE 'auto_point_reward:%'",
            ).fetchall()
            self.assertEqual(immediate_rewards, [])
            self.assertEqual(process_due_point_rewards(check, "2026-11-18"), [])
            self.assertEqual(len(process_due_point_rewards(check, "2026-11-19")), 1)
            self.assertEqual(len(process_due_point_rewards(check, "2026-12-16")), 1)
        finally:
            check.close()


if __name__ == "__main__":
    unittest.main()
