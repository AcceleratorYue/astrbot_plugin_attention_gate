"""按日 JSONL 日志保留期清理测试。"""

from __future__ import annotations

import datetime
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from observability.log_retention import cleanup_daily_logs  # noqa: E402


class LogRetentionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.today = datetime.date(2026, 12, 13)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _touch(self, name: str) -> Path:
        path = self.root / name
        path.write_text("{}\n", encoding="utf-8")
        return path

    def test_removes_only_expired_daily_logs(self) -> None:
        old_decisions = self._touch("decisions_20261201.jsonl")
        old_pool = self._touch("candidate_pool_20261202.jsonl")
        old_gate = self._touch("send_gate_dryrun_20261203.jsonl")
        fresh = self._touch("decisions_20261212.jsonl")
        boundary = self._touch("decisions_20261206.jsonl")  # 7 天前，保留

        removed = cleanup_daily_logs(self.root, 7, today=self.today)

        self.assertEqual(
            sorted(p.name for p in removed),
            sorted([old_decisions.name, old_pool.name, old_gate.name]),
        )
        self.assertFalse(old_decisions.exists())
        self.assertFalse(old_pool.exists())
        self.assertFalse(old_gate.exists())
        self.assertTrue(fresh.exists())
        self.assertTrue(boundary.exists())

    def test_zero_retention_disables_cleanup(self) -> None:
        old = self._touch("decisions_20260101.jsonl")
        self.assertEqual(cleanup_daily_logs(self.root, 0, today=self.today), [])
        self.assertTrue(old.exists())

    def test_ignores_unrelated_and_malformed_files(self) -> None:
        unrelated = [
            self._touch("trace.db"),
            self._touch("config_snapshot.json"),
            self._touch("decisions_2026.jsonl"),
            self._touch("decisions_20261332.jsonl"),  # 非法日期
            self._touch("notes_20261201.jsonl"),
        ]
        removed = cleanup_daily_logs(self.root, 3, today=self.today)
        self.assertEqual(removed, [])
        for path in unrelated:
            self.assertTrue(path.exists(), path.name)

    def test_missing_directory_is_safe(self) -> None:
        missing = self.root / "not-there"
        self.assertEqual(cleanup_daily_logs(missing, 7, today=self.today), [])

    def test_retention_counts_from_today(self) -> None:
        # 保留 1 天时，昨天的保留、前天的删除。
        yesterday = self._touch("decisions_20261212.jsonl")
        before = self._touch("decisions_20261211.jsonl")
        cleanup_daily_logs(self.root, 1, today=self.today)
        self.assertTrue(yesterday.exists())
        self.assertFalse(before.exists())


if __name__ == "__main__":
    unittest.main()
