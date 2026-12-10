from __future__ import annotations

import sys
import tempfile
import types
import importlib.util
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

SOURCE = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SOURCE))

from model_jobs import ModelRequestRequired
from bookkeeping.point_rewards import process_due_point_rewards
from bookkeeping.storage import Database


def load_ledger_runtime_for_test():
    """Load the Worker module with inert crypto imports without polluting siblings."""
    module_name = "ledger_runtime_scheduled_points_fixture"
    spec = importlib.util.spec_from_file_location(module_name, SOURCE / "ledger_runtime.py")
    module = importlib.util.module_from_spec(spec)
    crypto = types.ModuleType("secret_crypto")
    crypto.decrypt_text = lambda *_args, **_kwargs: ""
    crypto.encrypt_text = lambda *_args, **_kwargs: ""
    sys.modules[module_name] = module
    try:
        with patch.dict(sys.modules, {"secret_crypto": crypto}):
            spec.loader.exec_module(module)
    finally:
        sys.modules.pop(module_name, None)
    return module


class DuePointCatchupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Database(Path(self.temp.name) / "scheduled-points.sqlite3")
        self.addCleanup(self.db.close)
        self.db.initialize()
        self.payment_id = self.db.add_account(
            name="Test Card", account_type="credit", currency="JPY",
            opening_balance=0, opening_date="2026-01-01",
        )
        self.points_id = self.db.add_account(
            name="Test Points", account_type="points", currency="JPY",
            opening_balance=0, opening_date="2026-01-01",
        )
        self.purchase_id = self.db.add_transaction(
            occurred_on="2026-11-24", kind="expense", amount="1000", currency="JPY",
            account_name="Test Card", category_name="餐饮", description="Scheduled reward purchase",
        )
        now = "2026-11-24T00:00:00+00:00"
        with self.db.connection:
            self.db.connection.execute(
                """INSERT INTO point_reward_schedules
                   (purchase_transaction_id,payment_account_id,points_account_id,amount_minor,due_date,
                    calculation_mode,rate_bps,step_jpy,points_per_step,timing,timing_value,rule_id,created_at,updated_at)
                   VALUES (?,?,?,?,?,'rate',100,0,0,'after_days',1,?,?,?)""",
                (self.purchase_id, self.payment_id, self.points_id, 12, "2026-11-25", "main-rule", now, now),
            )
            self.db.connection.execute(
                """INSERT INTO point_reward_schedule_extras
                   (purchase_transaction_id,rule_id,payment_account_id,points_account_id,amount_minor,due_date,
                    calculation_mode,rate_bps,step_jpy,points_per_step,timing,timing_value,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,'rate',100,0,0,'after_days',2,?,?)""",
                (self.purchase_id, "extra-rule", self.payment_id, self.points_id, 4, "2026-11-26", now, now),
            )
            for due_date, amount in (("2026-11-27", 8), ("2026-11-28", 8), ("2026-12-01", 99)):
                self.db.connection.execute(
                    """INSERT INTO point_calendar_manual_schedules
                       (points_account_id,due_date,amount_minor,created_at,updated_at) VALUES (?,?,?,?,?)""",
                    (self.points_id, due_date, amount, now, now),
                )

    def test_overdue_main_extra_and_manual_plans_post_on_original_dates_once(self):
        events = process_due_point_rewards(self.db, "2026-11-30")

        self.assertEqual(
            [(event["due_date"], event["amount_minor"]) for event in events],
            [("2026-11-25", 12), ("2026-11-26", 4), ("2026-11-27", 8), ("2026-11-28", 8)],
        )
        posted = self.db.connection.execute(
            "SELECT occurred_on,amount_minor FROM transactions WHERE account_id=? AND category_id=? ORDER BY occurred_on",
            (self.points_id, self.db.category("积分返还", "income")["id"]),
        ).fetchall()
        self.assertEqual([(row["occurred_on"], int(row["amount_minor"])) for row in posted], [
            ("2026-11-25", 12), ("2026-11-26", 4), ("2026-11-27", 8), ("2026-11-28", 8),
        ])
        self.assertEqual(process_due_point_rewards(self.db, "2026-11-30"), [])
        self.assertEqual(
            [row["due_date"] for row in self.db.pending_point_reward_schedules()], ["2026-12-01"],
        )
        self.assertEqual(self.db.account_balance_minor(self.points_id), 32)


class _FakeMobile:
    def __init__(self, events):
        self.events = events
        self.pending_ledger_changes = []

    def after_write(self, _user_id):
        self.events.append("after_write")


class _FakeWorkspace:
    def __init__(self, revision, next_revision, events):
        self.revision = revision
        self.next_revision = next_revision
        self.events = events
        self.root = Path(tempfile.gettempdir())

    async def load_config(self, _env):
        return {"timeZone": "Asia/Tokyo"}

    async def load_conversations(self):
        return {}

    def workspace(self, _config, _conversations):
        return _FakeMobile(self.events)

    async def commit(self, _mobile, *, job_id=None, result=None):
        self.events.append(("commit", job_id, result))
        self.revision = self.next_revision

    def cleanup(self):
        self.events.append("cleanup")


class _FakeLedgerDatabase:
    def __init__(self, _path):
        self.connection = object()

    def initialize(self):
        pass

    def close(self):
        pass


class ScheduledPointIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def test_regular_tick_keeps_a_single_snapshot_when_no_points_are_due(self):
        runtime = load_ledger_runtime_for_test()
        events = []
        state = _FakeWorkspace("rev-1", "rev-2", events)
        open_state = AsyncMock(return_value=state)

        with (
            patch.object(runtime.LedgerWorkspace, "open", new=open_state),
            patch("bookkeeping.storage.Database", _FakeLedgerDatabase),
            patch("bookkeeping.point_rewards.process_due_point_rewards", return_value=[]),
            patch("bookkeeping.credit_management.process_due_credit_repayments", return_value=[]),
            patch("bookkeeping.recurring_transactions.process_due_recurring_transactions", return_value=[]),
            patch(
                "bookkeeping.region_time.regional_now",
                return_value=datetime(2026, 11, 30, 0, 1, tzinfo=ZoneInfo("Asia/Tokyo")),
            ),
        ):
            result = await runtime.process_scheduled_entries(object(), object(), "synthetic-user")

        open_state.assert_awaited_once()
        self.assertEqual(result, {"credit": [], "recurring": [], "points": []})
        self.assertEqual(sum(1 for event in events if isinstance(event, tuple) and event[0] == "commit"), 1)

    async def test_points_commit_before_recurring_fx_request_and_replay_uses_new_revision(self):
        runtime = load_ledger_runtime_for_test()
        events = []
        point_state = _FakeWorkspace("rev-1", "rev-2", events)
        schedules_state = _FakeWorkspace("rev-2", "rev-3", events)
        opener = SimpleNamespace(ledger_revision="rev-1")

        async def open_state(_database, _user_id):
            state = point_state if events.count("open") == 0 else schedules_state
            events.append("open")
            return state

        def points(_db, local_date):
            events.append(("points", local_date))
            return [{"status": "posted", "transaction_id": 101}]

        def credit(_db, local_date, _time):
            events.append(("credit", local_date))
            return []

        def recurring(_db, local_date):
            events.append(("recurring", local_date))
            raise ModelRequestRequired({"requestHash": "fx-request"})

        with (
            patch.object(runtime.LedgerWorkspace, "open", new=AsyncMock(side_effect=open_state)),
            patch("bookkeeping.storage.Database", _FakeLedgerDatabase),
            patch("bookkeeping.point_rewards.process_due_point_rewards", side_effect=points),
            patch("bookkeeping.credit_management.process_due_credit_repayments", side_effect=credit),
            patch("bookkeeping.recurring_transactions.process_due_recurring_transactions", side_effect=recurring),
            patch(
                "bookkeeping.region_time.regional_now",
                return_value=datetime(2026, 11, 30, 0, 1, tzinfo=ZoneInfo("Asia/Tokyo")),
            ),
        ):
            with self.assertRaises(ModelRequestRequired):
                await runtime.process_scheduled_entries(
                    object(), object(), "synthetic-user", provider_opener=opener, expected_revision="rev-1",
                )

        self.assertEqual(events[0], "open")
        self.assertIn(("points", "2026-11-30"), events)
        point_commit = next(index for index, event in enumerate(events)
                            if isinstance(event, tuple) and event[0] == "commit")
        recurring_attempt = events.index(("recurring", "2026-11-30"))
        self.assertLess(point_commit, recurring_attempt)
        self.assertEqual(opener.ledger_revision, "rev-2")
        self.assertEqual(sum(1 for event in events if isinstance(event, tuple) and event[0] == "commit"), 1)

    async def test_credit_failure_does_not_undo_already_committed_points(self):
        runtime = load_ledger_runtime_for_test()
        events = []
        point_state = _FakeWorkspace("rev-1", "rev-2", events)
        schedules_state = _FakeWorkspace("rev-2", "rev-3", events)

        async def open_state(_database, _user_id):
            state = point_state if events.count("open") == 0 else schedules_state
            events.append("open")
            return state

        def points(_db, _local_date):
            return [{"status": "posted", "transaction_id": 101}]

        def credit(_db, _local_date, _time):
            raise RuntimeError("synthetic unrelated schedule failure")

        with (
            patch.object(runtime.LedgerWorkspace, "open", new=AsyncMock(side_effect=open_state)),
            patch("bookkeeping.storage.Database", _FakeLedgerDatabase),
            patch("bookkeeping.point_rewards.process_due_point_rewards", side_effect=points),
            patch("bookkeeping.credit_management.process_due_credit_repayments", side_effect=credit),
            patch("bookkeeping.recurring_transactions.process_due_recurring_transactions") as recurring,
            patch(
                "bookkeeping.region_time.regional_now",
                return_value=datetime(2026, 11, 30, 0, 1, tzinfo=ZoneInfo("Asia/Tokyo")),
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "synthetic unrelated"):
                await runtime.process_scheduled_entries(object(), object(), "synthetic-user")

        self.assertTrue(any(isinstance(event, tuple) and event[0] == "commit" for event in events))
        recurring.assert_not_called()


if __name__ == "__main__":
    unittest.main()
