from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_manager import route_assistant_turn
from bookkeeping.natural_language import NaturalLanguageSession, parse_received_points
from bookkeeping.storage import Database


class ReceivedPointsTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Database(Path(folder.name) / "test.db")
        self.addCleanup(self.db.close)
        self.db.initialize()

    def account(self, name, kind="points"):
        return self.db.add_account(name=name, account_type=kind, currency="JPY",
                                   opening_balance="0", opening_date="2020-01-01")

    def test_screenshot_phrase_routes_and_posts_four_points(self):
        self.account("d积分")
        with patch("agent_manager.OpenAICompatibleClient", side_effect=AssertionError("must not call model")):
            route = route_assistant_turn({}, "获得4点 d point", "zh-CN", [], [], opener=None)
        self.assertEqual(route["route"], "bookkeeping")
        reply = NaturalLanguageSession(self.db, client=object()).handle("获得4点 d point")
        self.assertIn("已记录收入", reply)
        row = self.db.connection.execute(
            "SELECT t.kind,t.currency,t.amount_minor,a.name,c.name "
            "FROM transactions t JOIN accounts a ON a.id=t.account_id "
            "JOIN categories c ON c.id=t.category_id"
        ).fetchone()
        self.assertEqual(tuple(row), ("income", "JPY", 4, "d积分", "积分返还"))

    def test_missing_or_ambiguous_points_account_never_writes(self):
        self.account("d point", "wallet")
        session = NaturalLanguageSession(self.db, client=object())
        self.assertIn("没有唯一匹配", session.handle("获得4点 d point"))
        self.account("d积分")
        self.account("dポイント")
        self.assertIn("没有唯一匹配", session.handle("获得4点 d point"))
        self.assertEqual(self.db.connection.execute("SELECT COUNT(*) FROM transactions").fetchone()[0], 0)

    def test_questions_and_future_points_stay_out_of_direct_write_path(self):
        for text in ("我有多少 d point", "获得4点 d point？", "预计获得4点 d point",
                     "怎么获得4点 d point", "获得4.5点 d point", "活动可以获得4点 d point"):
            with self.subTest(text=text):
                self.assertIsNone(parse_received_points(text))
