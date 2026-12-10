from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from bookkeeping.credit_management import (
    credit_card_overview,
    credit_recovery_date,
    process_due_credit_repayments,
    record_credit_card_repayment,
    save_credit_repayment_schedule,
)
from bookkeeping.storage import Database, LedgerError, seed_demo_data


class WebCreditRepaymentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db = Database(self.root / "ledger.sqlite3")
        self.db.initialize()
        seed_demo_data(self.db)
        self.db.time_zone = "Asia/Tokyo"
        self.db.add_account(
            name="Web repayment test bank", account_type="bank", currency="JPY",
            opening_balance="10000", opening_date="2026-01-01",
        )
        self.db.add_account(
            name="Web repayment test card", account_type="credit", currency="JPY",
            opening_balance="0", opening_date="2026-01-01",
        )
        self.card_id = int(self.db.account("Web repayment test card")["id"])
        self.db.add_credit_limit_snapshot(
            "Web repayment test card", "2026-10-15", "100000", "50000",
        )

    def tearDown(self) -> None:
        self.db.close()
        self.temp.cleanup()

    def save_plan(
        self, *, due="2026-11-27", amount="2000", mode="same_day", recovery_day=1,
    ) -> int:
        return save_credit_repayment_schedule(
            self.db, card_name="Web repayment test card",
            source_account_name="Web repayment test bank", first_due_date=due,
            due_time="09:00", amount=amount, recovery_mode=mode,
            recovery_day=recovery_day, today_value="2026-11-01",
        )

    def card_state(self, as_of: str) -> dict:
        return next(
            row for row in credit_card_overview(self.db, as_of)
            if int(row["account_id"]) == self.card_id
        )

    def test_saved_period_posts_at_local_due_time_and_retry_is_idempotent(self) -> None:
        self.save_plan()
        schedule = self.db.connection.execute(
            "SELECT amount_minor,status FROM credit_repayment_periods WHERE due_date='2026-11-27'"
        ).fetchone()
        self.assertEqual((schedule["amount_minor"], schedule["status"]), (2000, "pending"))
        before_cash = self.db.account_balance_minor(
            self.db.account("Web repayment test bank")["id"]
        )

        self.assertEqual(process_due_credit_repayments(self.db, "2026-11-27", "08:59"), [])
        posted = process_due_credit_repayments(self.db, "2026-11-27", "09:00")
        self.assertEqual([row["status"] for row in posted], ["posted"])
        self.assertEqual(posted[0]["due_date"], "2026-11-27")
        transaction = self.db.connection.execute(
            "SELECT occurred_on,kind,amount_minor,source FROM transactions WHERE id=?",
            (posted[0]["transaction_id"],),
        ).fetchone()
        self.assertEqual(tuple(transaction), ("2026-11-27", "transfer", 2000, "scheduled_card_repayment"))
        self.assertEqual(
            self.db.account_balance_minor(self.db.account("Web repayment test bank")["id"]),
            before_cash - 2000,
        )
        self.assertEqual(
            process_due_credit_repayments(self.db, "2026-11-27", "09:01"), [],
        )
        self.assertEqual(self.db.connection.execute(
            "SELECT COUNT(*) FROM transactions WHERE source='scheduled_card_repayment'"
        ).fetchone()[0], 1)

    def test_missing_amount_and_insufficient_balance_have_persisted_status_and_can_retry(self) -> None:
        self.save_plan(amount=None)
        empty = process_due_credit_repayments(self.db, "2026-11-27", "09:00")
        self.assertEqual([row["status"] for row in empty], ["amount_missing"])
        self.assertEqual(self.db.connection.execute(
            "SELECT last_status FROM credit_repayment_rules WHERE card_account_id=?",
            (self.card_id,),
        ).fetchone()[0], "本期金额未填写，未自动记账")
        self.assertEqual(self.db.connection.execute(
            "SELECT COUNT(*) FROM transactions WHERE source='scheduled_card_repayment'"
        ).fetchone()[0], 0)

        save_credit_repayment_schedule(
            self.db, card_name="Web repayment test card",
            source_account_name="Web repayment test bank", first_due_date="2026-11-27",
            due_time="09:00", amount="20000", today_value="2026-11-01",
        )
        insufficient = process_due_credit_repayments(self.db, "2026-11-27", "09:01")
        self.assertEqual([row["status"] for row in insufficient], ["insufficient"])
        self.assertEqual(self.db.connection.execute(
            "SELECT status FROM credit_repayment_periods WHERE due_date='2026-11-27'"
        ).fetchone()[0], "pending")
        self.assertEqual(self.db.connection.execute(
            "SELECT last_status FROM credit_repayment_rules WHERE card_account_id=?",
            (self.card_id,),
        ).fetchone()[0], "余额不足，未自动记账")
        self.assertEqual(
            self.card_state("2026-11-27")["repayment_schedule"]["current_period_status"],
            "insufficient",
        )

        self.db.add_transaction(
            occurred_on="2026-11-27", kind="income", amount="15000", currency="JPY",
            account_name="Web repayment test bank", category_name="工资", description="隔离测试余额补充",
        )
        retried = process_due_credit_repayments(self.db, "2026-11-27", "09:02")
        self.assertEqual([row["status"] for row in retried], ["posted"])

    def test_overdue_period_is_persistently_missed_and_never_backfilled(self) -> None:
        self.save_plan(due="2026-11-16")
        missed = process_due_credit_repayments(self.db, "2026-11-17", "10:00")
        self.assertEqual([row["status"] for row in missed], ["missed"])
        period = self.db.connection.execute(
            "SELECT status,transaction_id FROM credit_repayment_periods WHERE due_date='2026-11-16'"
        ).fetchone()
        self.assertEqual(tuple(period), ("missed", None))
        self.assertEqual(process_due_credit_repayments(self.db, "2026-11-17", "10:01"), [])
        self.assertEqual(self.db.connection.execute(
            "SELECT COUNT(*) FROM transactions WHERE source='scheduled_card_repayment'"
        ).fetchone()[0], 0)
        schedule = self.card_state("2026-11-17")["repayment_schedule"]
        self.assertEqual(schedule["current_period_status"], "amount_missing")
        self.assertIsNone(schedule["current_period_amount_minor"])
        self.assertEqual(schedule["previous_period"]["status"], "missed")
        self.assertEqual(schedule["previous_period"]["amount_minor"], 2000)

    def test_preexisting_manual_repayment_is_not_posted_again(self) -> None:
        self.save_plan()
        record_credit_card_repayment(
            self.db, card_name="Web repayment test card",
            source_account_name="Web repayment test bank", amount="2000",
            occurred_on="2026-11-27",
        )
        result = process_due_credit_repayments(self.db, "2026-11-27", "09:00")
        self.assertEqual([row["status"] for row in result], ["already_paid"])
        self.assertEqual(self.db.connection.execute(
            "SELECT COUNT(*) FROM transactions WHERE to_account_id=? AND occurred_on='2026-11-27'",
            (self.card_id,),
        ).fetchone()[0], 1)
        self.assertEqual(self.db.connection.execute(
            "SELECT status FROM credit_repayment_periods WHERE due_date='2026-11-27'"
        ).fetchone()[0], "posted")

    def test_invalid_account_settings_and_opening_dates_have_visible_statuses(self) -> None:
        self.save_plan()
        self.db.connection.execute(
            "UPDATE credit_repayment_rules SET currency='USD' WHERE card_account_id=?",
            (self.card_id,),
        )
        self.db.connection.commit()
        invalid_settings = process_due_credit_repayments(self.db, "2026-11-27", "09:00")
        self.assertEqual([row["status"] for row in invalid_settings], ["invalid"])
        self.assertEqual(
            self.card_state("2026-11-27")["repayment_schedule"]["current_period_status"],
            "account_invalid",
        )

        self.db.connection.execute(
            "UPDATE credit_repayment_rules SET currency='JPY' WHERE card_account_id=?",
            (self.card_id,),
        )
        self.db.connection.execute(
            "UPDATE accounts SET opening_date='2026-12-01' WHERE name='Web repayment test bank'"
        )
        self.db.connection.commit()
        invalid_opening = process_due_credit_repayments(self.db, "2026-11-27", "09:01")
        self.assertEqual([row["status"] for row in invalid_opening], ["invalid"])
        self.assertEqual(
            self.card_state("2026-11-27")["repayment_schedule"]["current_period_status"],
            "account_not_open",
        )

    def test_delayed_recovery_changes_available_credit_only_on_recovery_date(self) -> None:
        self.save_plan(mode="next_month_day", recovery_day=1)
        result = process_due_credit_repayments(self.db, "2026-11-27", "09:00")
        self.assertEqual(result[0]["recovery_date"], "2026-12-01")
        self.assertEqual(
            self.db.account_balance_minor(self.db.account("Web repayment test bank")["id"]),
            8000,
        )
        self.assertEqual(
            self.db.account_balance_minor(self.card_id), -2000,
            "The debt transfer is posted on the actual repayment date.",
        )
        before_recovery = self.card_state("2026-11-30")
        on_recovery = self.card_state("2026-12-01")
        self.assertEqual(before_recovery["available_minor"], 50000)
        self.assertEqual(on_recovery["available_minor"], 52000)

    def test_card_spend_and_manual_snapshots_do_not_double_restore(self) -> None:
        self.save_plan(mode="next_month_day", recovery_day=1)
        process_due_credit_repayments(self.db, "2026-11-27", "09:00")
        self.db.add_credit_limit_snapshot(
            "Web repayment test card", "2026-11-29", "100000", "50000", note="还款日后、恢复日前核对",
        )
        self.db.add_transaction(
            occurred_on="2026-11-30", kind="expense", amount="1000", currency="JPY",
            account_name="Web repayment test card", category_name="餐饮", description="额度恢复日前消费",
        )
        self.assertEqual(self.card_state("2026-11-30")["available_minor"], 49000)
        self.assertEqual(self.card_state("2026-12-01")["available_minor"], 51000)

        # A manual snapshot dated after the recovery is an authoritative anchor.
        self.db.add_credit_limit_snapshot(
            "Web repayment test card", "2026-12-02", "100000", "51000", note="实际额度快照",
        )
        self.assertEqual(self.card_state("2026-12-05")["available_minor"], 51000)

    def test_one_time_recovery_date_defaults_to_payment_date_and_can_be_delayed(self) -> None:
        immediate = record_credit_card_repayment(
            self.db, card_name="Web repayment test card",
            source_account_name="Web repayment test bank", amount="1000",
            occurred_on="2026-11-20",
        )
        delayed = record_credit_card_repayment(
            self.db, card_name="Web repayment test card",
            source_account_name="Web repayment test bank", amount="2000",
            occurred_on="2026-11-27", recovery_date="2026-12-01",
        )
        self.assertEqual(self.db.connection.execute(
            "SELECT recovery_date FROM credit_repayment_recoveries WHERE transaction_id=?", (immediate,)
        ).fetchone()[0], "2026-11-20")
        self.assertEqual(self.db.connection.execute(
            "SELECT recovery_date FROM credit_repayment_recoveries WHERE transaction_id=?", (delayed,)
        ).fetchone()[0], "2026-12-01")
        self.assertEqual(self.card_state("2026-11-30")["available_minor"], 51000)
        self.assertEqual(self.card_state("2026-12-01")["available_minor"], 53000)
        with self.assertRaisesRegex(LedgerError, "不能早于"):
            record_credit_card_repayment(
                self.db, card_name="Web repayment test card",
                source_account_name="Web repayment test bank", amount="100",
                occurred_on="2026-11-27", recovery_date="2026-11-26",
            )

    def test_edit_and_delete_rebuild_delayed_credit_projection(self) -> None:
        transaction_id = record_credit_card_repayment(
            self.db, card_name="Web repayment test card",
            source_account_name="Web repayment test bank", amount="2000",
            occurred_on="2026-11-27", recovery_date="2026-12-01",
        )
        backup = self.db.update_transaction_with_backup(
            transaction_id, occurred_on="2026-11-28", kind="transfer", amount="3000",
            currency="JPY", description="更正还款金额", account_name="Web repayment test bank",
            to_account_name="Web repayment test card",
        )
        self.assertTrue(backup.exists())
        self.assertEqual(self.card_state("2026-11-30")["available_minor"], 50000)
        self.assertEqual(self.card_state("2026-12-01")["available_minor"], 53000)
        backup = self.db.delete_transaction_with_backup(transaction_id)
        self.assertTrue(backup.exists())
        self.assertEqual(self.db.connection.execute(
            "SELECT COUNT(*) FROM credit_repayment_recoveries WHERE transaction_id=?", (transaction_id,)
        ).fetchone()[0], 0)
        self.assertEqual(self.card_state("2026-12-01")["available_minor"], 50000)

    def test_cycle_clamping_covers_short_month_and_year_boundary(self) -> None:
        self.assertEqual(credit_recovery_date("2026-12-31", "next_month_day", 31), "2027-01-31")
        self.assertEqual(credit_recovery_date("2027-01-31", "next_month_day", 31), "2027-02-28")
        self.assertEqual(credit_recovery_date("2028-01-31", "next_month_day", 31), "2028-02-29")
        self.assertEqual(credit_recovery_date("2026-11-27"), "2026-11-27")

    def test_full_sqlite_backup_preserves_recovery_date(self) -> None:
        transaction_id = record_credit_card_repayment(
            self.db, card_name="Web repayment test card",
            source_account_name="Web repayment test bank", amount="2000",
            occurred_on="2026-11-27", recovery_date="2026-12-01",
        )
        backup = self.root / "cloud-backup.sqlite3"
        self.db.backup(backup)
        restored = Database(backup)
        try:
            restored.initialize()
            self.assertEqual(restored.connection.execute(
                "SELECT recovery_date FROM credit_repayment_recoveries WHERE transaction_id=?",
                (transaction_id,),
            ).fetchone()[0], "2026-12-01")
        finally:
            restored.close()

    def test_unselected_credit_card_backup_scope_drops_recovery_metadata(self) -> None:
        record_credit_card_repayment(
            self.db, card_name="Web repayment test card",
            source_account_name="Web repayment test bank", amount="2000",
            occurred_on="2026-11-27", recovery_date="2026-12-01",
        )
        from bookkeeping.github_sync import DEFAULT_BACKUP_SCOPE, _apply_backup_scope_to_database

        backup = self.root / "scoped-backup.sqlite3"
        self.db.backup(backup)
        scope = dict(DEFAULT_BACKUP_SCOPE)
        scope["credit_cards"] = False
        _apply_backup_scope_to_database(backup, scope)
        connection = sqlite3.connect(backup)
        try:
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM credit_repayment_recoveries"
            ).fetchone()[0], 0)
        finally:
            connection.close()

    def test_reediting_plan_is_compatible_with_worker_row_tracking(self) -> None:
        from ledger_row_deltas import capture_changes, install_change_tracking

        install_change_tracking(self.db.connection)
        rule_id = self.save_plan(amount="2000")
        self.save_plan(amount="3500", mode="next_month_day", recovery_day=1)
        policy = self.db.connection.execute(
            "SELECT recovery_mode,recovery_day FROM credit_repayment_recovery_policies WHERE rule_id=?",
            (rule_id,),
        ).fetchone()
        self.assertEqual(tuple(policy), ("next_month_day", 1))
        policy_changes = [
            row for row in capture_changes(self.db.connection)
            if row["table_name"] == "credit_repayment_recovery_policies"
        ]
        self.assertEqual(len(policy_changes), 1)
        self.assertEqual(policy_changes[0]["operation"], "upsert")


if __name__ == "__main__":
    unittest.main()
