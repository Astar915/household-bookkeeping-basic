from __future__ import annotations

import importlib
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path

from bookkeeping.storage import Database as DesktopDatabase
from bookkeeping.sync_snapshot import materialize_snapshot_bundle


PACKAGE_NAME = "web_desktop_snapshot_under_test"
WORKER_SOURCE = Path(__file__).resolve().parents[1] / "cloudflare-full" / "python-d1" / "src"
WORKER_BOOKKEEPING = WORKER_SOURCE / "bookkeeping"
sys.path.insert(0, str(WORKER_SOURCE))
if PACKAGE_NAME not in sys.modules:
    package = types.ModuleType(PACKAGE_NAME)
    package.__path__ = [str(WORKER_BOOKKEEPING)]
    sys.modules[PACKAGE_NAME] = package
worker_storage = importlib.import_module(f"{PACKAGE_NAME}.storage")
worker_snapshots = importlib.import_module(f"{PACKAGE_NAME}.sync_snapshot")
worker_scope = importlib.import_module(f"{PACKAGE_NAME}.backup_scope")
worker_payments = importlib.import_module(f"{PACKAGE_NAME}.payment_preferences")
worker_skills = importlib.import_module(f"{PACKAGE_NAME}.skill_settings")
worker_rates = importlib.import_module(f"{PACKAGE_NAME}.fx_rates")
sys.path.remove(str(WORKER_SOURCE))


class WebDesktopSnapshotCompatibilityTests(unittest.TestCase):
    def test_web_snapshot_restores_to_desktop_and_keeps_shared_backend_data(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            root = Path(temp_name)
            web_path = root / "web.sqlite3"
            web_db = worker_storage.Database(web_path)
            web_db.initialize()
            payment_id = web_db.add_account(
                name="Web Card", account_type="credit", currency="JPY",
                opening_balance=0, opening_date="2026-01-01",
            )
            source_id = web_db.add_account(
                name="Web Bank", account_type="bank", currency="JPY",
                opening_balance=100000, opening_date="2026-01-01",
            )
            points_id = web_db.add_account(
                name="Web Points", account_type="points", currency="JPY",
                opening_balance=0, opening_date="2026-01-01",
            )
            web_db.set_setting("time_zone", "America/Los_Angeles", "Portable region")
            web_db.set_setting("billing_cycle_start_day", "15", "Cycle setting")
            web_db.set_setting("base_currency", "JPY", "Base currency")
            web_db.set_setting("point_reward_rules_v1", json.dumps([{
                "payment_account_id": payment_id,
                "points_account_id": points_id,
                "rate_bps": 100,
                "enabled": True,
            }]))
            purchase_id = web_db.add_transaction(
                occurred_on="2026-11-10", kind="expense", amount="1599", currency="JPY",
                account_name="Web Card", category_name="餐饮", description="Web purchase",
            )
            self.assertEqual(web_db.account_balance_minor(points_id), 15)
            repayment_id = web_db.add_transaction(
                occurred_on="2026-11-20", kind="transfer", amount="2000", currency="JPY",
                account_name="Web Bank", to_account_name="Web Card",
                description="Web card repayment", credit_recovery_date="2026-12-15",
            )
            now = "2026-11-20 00:00:00.000000"
            with web_db.connection:
                cursor = web_db.connection.execute(
                    """INSERT INTO credit_repayment_rules
                       (card_account_id,source_account_id,currency,due_day,next_due_date,due_time,
                        enabled,last_status,created_at,updated_at)
                       VALUES (?,?, 'JPY',27,'2026-12-27','09:00',1,'等待本期金额',?,?)""",
                    (payment_id, source_id, now, now),
                )
                rule_id = int(cursor.lastrowid)
                web_db.connection.execute(
                    """INSERT INTO credit_repayment_recovery_policies
                       (rule_id,recovery_mode,recovery_day) VALUES (?, 'next_month_day', 15)""",
                    (rule_id,),
                )
            web_db.close()

            plan = worker_snapshots.build_snapshot(
                web_path,
                payment_store=worker_payments.PaymentPromptStore(root / "payment.json"),
                bookkeeping_skill_store=worker_skills.BookkeepingSkillStore(
                    root / "bookkeeping.json", default_path=root / "bookkeeping.md"
                ),
                food_skill_store=worker_skills.BookkeepingSkillStore(
                    root / "food.json", default_path=root / "food.md"
                ),
                receipt_image_directory=root / "receipts",
                include_scope=dict(worker_scope.DEFAULT_BACKUP_SCOPE),
            )
            bundle = materialize_snapshot_bundle(plan.manifest, plan.files)
            archive_path = root / "web-snapshot-restore.sqlite3"
            import io
            import zipfile
            with zipfile.ZipFile(io.BytesIO(bundle)) as archive:
                archive_path.write_bytes(archive.read("ledger.sqlite3"))

            desktop_db = DesktopDatabase(archive_path)
            try:
                desktop_db.initialize()
                self.assertEqual(desktop_db.get_time_zone(), "America/Los_Angeles")
                self.assertEqual(desktop_db.get_billing_cycle_start_day(), 15)
                recovery_date = desktop_db.connection.execute(
                    "SELECT recovery_date FROM credit_repayment_recoveries WHERE transaction_id=?",
                    (repayment_id,),
                ).fetchone()
                self.assertEqual(recovery_date["recovery_date"], "2026-12-15")
                recovery_policy = desktop_db.connection.execute(
                    """SELECT p.recovery_mode,p.recovery_day
                       FROM credit_repayment_recovery_policies p
                       JOIN credit_repayment_rules r ON r.id=p.rule_id
                       WHERE r.card_account_id=?""",
                    (payment_id,),
                ).fetchone()
                self.assertEqual(tuple(recovery_policy), ("next_month_day", 15))
                self.assertEqual(json.loads(desktop_db.get_setting("point_reward_rules_v1"))[0]["rate_bps"], 100)
                reward = desktop_db.connection.execute(
                    "SELECT amount_minor FROM transactions WHERE source LIKE ?",
                    (f"auto_point_reward:{purchase_id}:%",),
                ).fetchone()
                self.assertEqual(int(reward["amount_minor"]), 15)

                desktop_db.update_transaction_with_backup(
                    purchase_id, occurred_on="2026-11-10", kind="expense", amount="2099",
                    currency="JPY", account_name="Web Card", category_name="餐饮",
                    description="Edited on desktop",
                )
                updated_reward = desktop_db.connection.execute(
                    "SELECT amount_minor FROM transactions WHERE source LIKE ?",
                    (f"auto_point_reward:{purchase_id}:%",),
                ).fetchone()
                self.assertEqual(int(updated_reward["amount_minor"]), 20)
            finally:
                desktop_db.close()


if __name__ == "__main__":
    unittest.main()
