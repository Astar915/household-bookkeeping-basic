"""Regression coverage for safe user-facing backup conflict handling."""
from __future__ import annotations

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from backup_status import (
    classify_backup_failure, classify_backup_job_failure, normalize_legacy_backup_warning,
)
from d1_snapshot_store import SnapshotConflict


class BackupStatusTests(unittest.TestCase):
    def test_snapshot_conflict_is_not_reported_as_internal_error(self):
        kind, message = classify_backup_failure(
            "github", SnapshotConflict("another workspace revision won"),
        )

        self.assertEqual(kind, "conflict")
        self.assertIn("GitHub", message)
        self.assertIn("网页账本有新变更", message)
        self.assertIn("刷新后重新上传", message)
        self.assertIn("账目仍保存在网页版云端", message)
        self.assertNotIn("SnapshotConflict", message)
        self.assertNotIn("内部错误", message)
        self.assertNotIn("联系管理员", message)

    def test_automatic_snapshot_conflict_explains_background_retry(self):
        kind, message = classify_backup_failure(
            "github", SnapshotConflict("another workspace revision won"), automatic=True,
        )

        self.assertEqual(kind, "conflict")
        self.assertIn("稍后自动重试", message)
        self.assertNotIn("刷新后重新上传", message)

    def test_job_classification_uses_manual_or_automatic_next_step(self):
        conflict = SnapshotConflict("another workspace revision won")

        _manual_kind, manual_message = classify_backup_job_failure(
            "cloud_upload", {"automatic": False}, "github", conflict,
        )
        _automatic_kind, automatic_message = classify_backup_job_failure(
            "cloud_auto_sync", {"automatic": True}, "github", conflict,
        )

        self.assertIn("刷新后重新上传", manual_message)
        self.assertIn("稍后自动重试", automatic_message)

    def test_saved_snapshot_conflict_warning_is_upgraded_when_loaded(self):
        kind, message = normalize_legacy_backup_warning(
            "GitHub 上传遇到内部错误（SnapshotConflict），请联系管理员。账目仍保存在网页版云端。",
            "internal_error",
        )

        self.assertEqual(kind, "conflict")
        self.assertIn("刷新后重新上传", message)
        self.assertNotIn("内部错误", message)
        self.assertNotIn("联系管理员", message)


if __name__ == "__main__":
    unittest.main()
