"""observability.trace_store 的标准库单元测试。

不依赖 AstrBot 运行时；后台线程写入一律先 flush 再断言，不 sleep。
"""

from __future__ import annotations

import hashlib
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from observability.trace_store import TraceStore  # noqa: E402


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


class FakeClock:
    """可手动拨动的时钟，避免测试 sleep 依赖竞态。"""

    def __init__(self, value: float = 1_000_000.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


class FakeLogger:
    def __init__(self) -> None:
        self.messages: list[tuple[str, str]] = []

    def debug(self, message, *args) -> None:
        self.messages.append(("debug", message % args if args else str(message)))

    def info(self, message, *args) -> None:
        self.messages.append(("info", message % args if args else str(message)))

    def warning(self, message, *args) -> None:
        self.messages.append(("warning", message % args if args else str(message)))


class BadRepr:
    """repr/str 都抛异常的不可序列化对象。"""

    def __repr__(self) -> str:
        raise RuntimeError("bad repr")

    def __str__(self) -> str:
        raise RuntimeError("bad str")


class TraceStoreTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.data_dir = Path(self._tmp.name)
        self.clock = FakeClock()
        self.logger = FakeLogger()
        self.stores: list[TraceStore] = []

    def make_store(
        self,
        config: dict | None = None,
        data_dir: Path | None = None,
        now=None,
    ) -> TraceStore:
        values = dict(config or {})
        store = TraceStore(
            self.data_dir if data_dir is None else data_dir,
            config_getter=values.get,
            logger=self.logger,
            now=self.clock if now is None else now,
        )
        self.stores.append(store)
        return store

    def tearDown(self) -> None:
        for store in reversed(self.stores):
            store.close()

    def db_rows(self, sql: str) -> list[tuple]:
        conn = sqlite3.connect(str(self.data_dir / "trace.db"))
        try:
            return conn.execute(sql).fetchall()
        finally:
            conn.close()


class BasicReadWriteTests(TraceStoreTestBase):
    def test_new_trace_id_is_uuid4_hex(self):
        ids = {TraceStore.new_trace_id() for _ in range(50)}
        self.assertEqual(len(ids), 50)
        for value in ids:
            self.assertEqual(len(value), 32)
            int(value, 16)

    def test_default_config_without_getter(self):
        store = TraceStore(
            str(self.data_dir),
            logger=self.logger,
            now=self.clock,
        )
        self.stores.append(store)
        self.assertTrue(store.enabled)
        trace_id = store.record_trace({"content": "默认配置也脱敏"})
        store.flush()
        trace = store.get_trace(trace_id)
        self.assertIsNotNone(trace)
        self.assertEqual(trace["content_hash"], content_hash("默认配置也脱敏"))

    def test_config_getter_errors_fall_back_to_defaults(self):
        def broken_getter(key, default):
            raise RuntimeError("config boom")

        store = TraceStore(
            self.data_dir,
            config_getter=broken_getter,
            logger=self.logger,
            now=self.clock,
        )
        self.stores.append(store)
        self.assertTrue(store.enabled)
        trace_id = store.record_trace({"action": "reply"})
        store.flush()
        self.assertIsNotNone(store.get_trace(trace_id))

    def test_empty_store_reads(self):
        store = self.make_store()
        self.assertTrue(store.enabled)
        self.assertTrue((self.data_dir / "trace.db").exists())
        self.assertIsNone(store.get_trace("missing"))
        self.assertEqual(store.list_traces(), [])
        self.assertEqual(store.prune(), 0)
        stats = store.stats()
        self.assertEqual(stats["total"], 0)
        self.assertEqual(stats["by_action"], {})
        self.assertEqual(stats["by_mode"], {})
        self.assertEqual(stats["send_ok"], 0)
        self.assertEqual(stats["send_failed"], 0)
        self.assertIsNone(stats["avg_score"])

    def test_schema_wal_and_indexes(self):
        store = self.make_store()
        self.assertTrue(store.enabled)
        db_path = self.data_dir / "trace.db"
        conn = sqlite3.connect(str(db_path))
        try:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(str(mode).lower(), "wal")
        indexes = {
            row[0]
            for row in self.db_rows(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            )
        }
        for name in (
            "idx_traces_ts",
            "idx_traces_group",
            "idx_traces_action",
            "idx_events_trace",
        ):
            self.assertIn(name, indexes)

    def test_record_trace_and_get_trace(self):
        store = self.make_store()
        trace_id = store.record_trace(
            {
                "mode": "chat",
                "umo": "test:GroupMessage:1",
                "group_id": "g1",
                "sender_id": "u1",
                "kind": "chat",
                "target_message_id": "m1",
                "action": "reply",
                "score": 0.75,
                "hard_vetoes": [{"name": "quiet_hours"}],
                "soft_vetoes": [],
                "send_ok": True,
                "sent_at": 1234.5,
                "error": "",
                "custom_field": "自定义值",
            }
        )
        self.assertEqual(len(trace_id), 32)
        store.flush()
        trace = store.get_trace(trace_id)
        self.assertIsNotNone(trace)
        self.assertEqual(trace["trace_id"], trace_id)
        self.assertEqual(trace["ts"], self.clock.value)
        self.assertEqual(trace["mode"], "chat")
        self.assertEqual(trace["umo"], "test:GroupMessage:1")
        self.assertEqual(trace["group_id"], "g1")
        self.assertEqual(trace["sender_id"], "u1")
        self.assertEqual(trace["kind"], "chat")
        self.assertEqual(trace["target_message_id"], "m1")
        self.assertEqual(trace["action"], "reply")
        self.assertEqual(trace["score"], 0.75)
        self.assertEqual(trace["hard_vetoes"], [{"name": "quiet_hours"}])
        self.assertEqual(trace["soft_vetoes"], [])
        self.assertIs(trace["send_ok"], True)
        self.assertEqual(trace["sent_at"], 1234.5)
        self.assertEqual(trace["error"], "")
        self.assertEqual(trace["custom_field"], "自定义值")
        self.assertEqual(trace["extra"]["custom_field"], "自定义值")
        self.assertEqual(trace["events"], [])

    def test_record_trace_keeps_caller_trace_id(self):
        store = self.make_store()
        self.assertEqual(store.record_trace({"trace_id": "fixed-id"}), "fixed-id")
        store.flush()
        trace = store.get_trace("fixed-id")
        self.assertIsNotNone(trace)
        self.assertEqual(trace["trace_id"], "fixed-id")

    def test_record_events_in_order(self):
        store = self.make_store()
        trace_id = store.record_trace({"action": "reply"})
        for stage in ("a", "b", "c"):
            self.clock.advance(1.0)
            store.record_event(trace_id, stage, {"step": stage})
        store.flush()
        trace = store.get_trace(trace_id)
        self.assertIsNotNone(trace)
        self.assertEqual(
            [event["stage"] for event in trace["events"]],
            ["a", "b", "c"],
        )
        self.assertEqual(
            [event["data"]["step"] for event in trace["events"]],
            ["a", "b", "c"],
        )
        ids = [event["id"] for event in trace["events"]]
        self.assertEqual(ids, sorted(ids))


class QueryTests(TraceStoreTestBase):
    def test_list_traces_filters_limit_since(self):
        store = self.make_store()
        first = store.record_trace({"group_id": "g1", "action": "reply"})
        self.clock.advance(100.0)
        second = store.record_trace({"group_id": "g1", "action": "ignore"})
        self.clock.advance(100.0)
        third = store.record_trace({"group_id": "g2", "action": "reply"})
        store.flush()

        self.assertEqual(
            [row["trace_id"] for row in store.list_traces()],
            [third, second, first],
        )
        self.assertEqual(
            [row["trace_id"] for row in store.list_traces(limit=2)],
            [third, second],
        )
        self.assertEqual(
            [row["trace_id"] for row in store.list_traces(group_id="g1")],
            [second, first],
        )
        self.assertEqual(
            [row["trace_id"] for row in store.list_traces(action="reply")],
            [third, first],
        )
        self.clock.advance(-100.0)
        self.assertEqual(
            [row["trace_id"] for row in store.list_traces(since=self.clock.value)],
            [third, second],
        )
        self.assertEqual(
            [
                row["trace_id"]
                for row in store.list_traces(group_id="g2", action="reply")
            ],
            [third],
        )

    def test_stats_counts_and_window(self):
        store = self.make_store()
        store.record_trace(
            {"action": "reply", "mode": "chat", "score": 0.6, "send_ok": True}
        )
        store.record_trace(
            {
                "action": "reply",
                "mode": "chat_private",
                "score": 0.8,
                "send_ok": False,
            }
        )
        store.record_trace({"action": "ignore", "mode": "proactive"})
        store.flush()

        stats = store.stats(window_seconds=3600)
        self.assertEqual(stats["total"], 3)
        self.assertEqual(stats["by_action"], {"reply": 2, "ignore": 1})
        self.assertEqual(
            stats["by_mode"],
            {"chat": 1, "chat_private": 1, "proactive": 1},
        )
        self.assertEqual(stats["send_ok"], 1)
        self.assertEqual(stats["send_failed"], 1)
        self.assertAlmostEqual(stats["avg_score"], 0.7, places=6)

        self.clock.advance(7200.0)
        store.record_trace(
            {"action": "reply", "mode": "chat", "score": 0.5, "send_ok": True}
        )
        store.flush()
        window = store.stats(window_seconds=3600)
        self.assertEqual(window["total"], 1)
        self.assertAlmostEqual(window["avg_score"], 0.5, places=6)
        self.assertEqual(store.stats(window_seconds=86400)["total"], 4)

    def test_prune_removes_old_and_keeps_new(self):
        store = self.make_store()
        old_id = store.record_trace({"action": "reply"})
        store.record_event(old_id, "old-stage", {"x": 1})
        store.flush()
        self.clock.advance(10 * 86400)
        new_id = store.record_trace({"action": "reply"})
        store.record_event(new_id, "new-stage", {"x": 2})
        store.flush()

        removed = store.prune(days=3)
        self.assertEqual(removed, 1)
        self.assertIsNone(store.get_trace(old_id))
        self.assertIsNotNone(store.get_trace(new_id))
        self.assertEqual(self.db_rows("SELECT COUNT(*) FROM traces"), [(1,)])
        self.assertEqual(self.db_rows("SELECT COUNT(*) FROM events"), [(1,)])
        self.assertEqual(store.prune(days=3), 0)
        self.assertEqual(store.prune(), 0)

    def test_auto_prune_runs_on_startup(self):
        store = self.make_store({"trace_retention_days": 1})
        old_id = store.record_trace({"action": "ignored"})
        store.record_event(old_id, "stage", {"x": 1})
        store.flush()
        store.close()

        self.clock.advance(10 * 86400)
        reopened = self.make_store({"trace_retention_days": 1})
        reopened.flush()
        self.assertIsNone(reopened.get_trace(old_id))
        self.assertEqual(reopened.stats(window_seconds=0)["total"], 0)
        self.assertEqual(self.db_rows("SELECT COUNT(*) FROM traces"), [(0,)])
        self.assertEqual(self.db_rows("SELECT COUNT(*) FROM events"), [(0,)])


class PrivacyTests(TraceStoreTestBase):
    def test_content_redacted_by_default(self):
        store = self.make_store()
        trace_id = store.record_trace(
            {"action": "reply", "content": "今天天气真好"}
        )
        store.record_event(
            trace_id,
            "llm",
            {
                "content": "模型输出正文",
                "image_urls": [
                    "https://example.com/a.png?token=secret&w=1",
                    "https://example.com/b.png",
                ],
                "note": "ok",
            },
        )
        store.flush()
        trace = store.get_trace(trace_id)
        self.assertIsNotNone(trace)
        self.assertNotIn("content", trace)
        self.assertEqual(trace["content_hash"], content_hash("今天天气真好"))
        self.assertEqual(trace["content_len"], 6)
        self.assertEqual(trace["extra"]["content_hash"], trace["content_hash"])
        self.assertNotIn("content", trace["extra"])

        event_data = trace["events"][0]["data"]
        self.assertNotIn("content", event_data)
        self.assertEqual(event_data["content_hash"], content_hash("模型输出正文"))
        self.assertEqual(event_data["content_len"], 6)
        self.assertEqual(
            event_data["image_urls"],
            ["https://example.com/a.png", "https://example.com/b.png"],
        )
        self.assertEqual(event_data["note"], "ok")

        traces = self.db_rows(
            "SELECT extra_json, hard_vetoes_json, soft_vetoes_json FROM traces"
        )
        events = self.db_rows("SELECT data_json FROM events")
        blob = " ".join(str(row) for row in traces + events)
        self.assertNotIn("今天天气真好", blob)
        self.assertNotIn("模型输出正文", blob)
        self.assertNotIn("secret", blob)

    def test_content_kept_and_truncated_when_enabled(self):
        store = self.make_store({"trace_store_content": True})
        long_text = "长" * 600
        trace_id = store.record_trace({"action": "reply", "content": long_text})
        store.record_event(trace_id, "llm", {"text": "短文本"})
        store.flush()
        trace = store.get_trace(trace_id)
        self.assertIsNotNone(trace)
        self.assertEqual(trace["content"], long_text[:500])
        self.assertEqual(len(trace["content"]), 500)
        self.assertEqual(trace["content_hash"], content_hash(long_text))
        self.assertEqual(trace["content_len"], 600)
        event_data = trace["events"][0]["data"]
        self.assertEqual(event_data["text"], "短文本")
        self.assertEqual(event_data["content_len"], 3)

    def test_unserializable_payload_is_contained(self):
        store = self.make_store()
        cyclic: list = []
        cyclic.append(cyclic)
        trace_id = store.record_trace(
            {
                "action": "reply",
                "hard_vetoes": [BadRepr(), {"reason": BadRepr()}],
                "extra": {
                    "obj": object(),
                    "raw": BadRepr(),
                    "blob": b"bytes",
                    "cyclic": cyclic,
                },
            }
        )
        store.record_event(
            trace_id,
            "weird",
            {"set": {"b", "a"}, "bytes": b"\x00\x01", "bad": BadRepr()},
        )
        store.flush()
        trace = store.get_trace(trace_id)
        self.assertIsNotNone(trace)
        self.assertIsInstance(trace["hard_vetoes"], list)
        self.assertEqual(len(trace["hard_vetoes"]), 2)
        self.assertIn("unrepr", trace["hard_vetoes"][0])
        event_data = trace["events"][0]["data"]
        self.assertIsInstance(event_data, dict)
        self.assertEqual(event_data["set"], ["a", "b"])
        self.assertIsInstance(event_data["bad"], str)


class RobustnessTests(TraceStoreTestBase):
    def test_update_trace_fields_and_extra(self):
        store = self.make_store()
        trace_id = store.record_trace(
            {"action": "pending", "mode": "chat", "extra": {"note": "a"}}
        )
        store.flush()
        store.update_trace(
            trace_id,
            action="sent",
            send_ok=True,
            sent_at=self.clock.value,
            score=0.9,
            error="",
            text="新正文",
            custom=123,
        )
        store.flush()
        trace = store.get_trace(trace_id)
        self.assertIsNotNone(trace)
        self.assertEqual(trace["action"], "sent")
        self.assertIs(trace["send_ok"], True)
        self.assertEqual(trace["sent_at"], self.clock.value)
        self.assertEqual(trace["score"], 0.9)
        self.assertEqual(trace["error"], "")
        self.assertEqual(trace["content_hash"], content_hash("新正文"))
        self.assertEqual(trace["content_len"], 3)
        self.assertEqual(trace["extra"]["note"], "a")
        self.assertEqual(trace["custom"], 123)
        self.assertEqual(trace["extra"]["custom"], 123)

        store.update_trace("missing-id", action="x")
        store.flush()
        self.assertIsNone(store.get_trace("missing-id"))

    def test_flush_persists_queued_batch(self):
        store = self.make_store()
        for index in range(150):
            store.record_trace(
                {
                    "action": "bulk",
                    "mode": "chat",
                    "target_message_id": str(index),
                }
            )
        store.flush()
        self.assertEqual(store.stats(window_seconds=0)["total"], 150)
        self.assertEqual(len(store.list_traces(limit=200)), 150)

    def test_disabled_store_is_fully_noop(self):
        store = self.make_store({"trace_enable": False})
        self.assertFalse(store.enabled)
        trace_id = store.record_trace({"content": "不该落库"})
        self.assertEqual(len(trace_id), 32)
        store.update_trace(trace_id, action="x")
        store.record_event(trace_id, "stage", {"content": "也不该落库"})
        store.flush()
        self.assertIsNone(store.get_trace(trace_id))
        self.assertEqual(store.list_traces(), [])
        stats = store.stats()
        self.assertEqual(stats["total"], 0)
        self.assertEqual(store.prune(), 0)
        self.assertFalse((self.data_dir / "trace.db").exists())
        store.close()

    def test_record_methods_swallow_exceptions(self):
        store = self.make_store()

        class BoomDict(dict):
            def items(self):
                raise RuntimeError("boom items")

        trace_id = store.record_trace(BoomDict({"action": "reply"}))
        self.assertEqual(len(trace_id), 32)
        store.record_event(trace_id, "stage", BoomDict())
        store.flush()
        self.assertTrue(self.logger.messages)
        self.assertIsNone(store.get_trace(trace_id))

    def test_invalid_data_dir_degrades_without_raising(self):
        blocker = self.data_dir / "blocker"
        blocker.write_text("not a dir", encoding="utf-8")
        store = self.make_store(data_dir=blocker / "nested")
        self.assertFalse(store.enabled)
        trace_id = store.record_trace({"content": "x"})
        self.assertEqual(len(trace_id), 32)
        store.flush()
        self.assertIsNone(store.get_trace(trace_id))
        store.close()

    def test_close_is_idempotent_and_safe(self):
        store = self.make_store()
        trace_id = store.record_trace({"action": "reply"})
        store.flush()
        store.close()
        self.assertFalse(store.enabled)
        self.assertEqual(len(store.record_trace({"action": "after"})), 32)
        store.update_trace(trace_id, action="after")
        store.record_event(trace_id, "after", {"x": 1})
        store.flush()
        store.close()
        self.assertIsNotNone(store.get_trace(trace_id))


if __name__ == "__main__":
    unittest.main()
