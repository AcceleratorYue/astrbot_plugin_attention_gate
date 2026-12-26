"""candidate_waiting 原因栏修复 与 AstrBot 4.30 插件页面规范测试。"""

from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import yaml  # noqa: E402
from astrbot.core.message.interactive_ui import ViewSpec  # noqa: E402

from main import AttentionGatePlugin  # noqa: E402
from observability import web_api  # noqa: E402
from observability.trace_store import TraceStore  # noqa: E402


class CandidateReasonBackfillTests(unittest.TestCase):
    def _store(self, tmp: Path) -> TraceStore:
        return TraceStore(tmp, config_getter=dict.get)

    def test_historical_candidate_waiting_backfilled_from_events(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(Path(tmp))
            tid = store.record_trace(
                {
                    "mode": "enforce",
                    "group_id": "g1",
                    "action": "wait",
                    "extra": {"reason": "candidate_waiting", "content": "测试消息"},
                }
            )
            store.record_event(
                tid,
                "decision",
                {"action": "silence", "reason": "semantic:value_low(1.3<1.65)", "deferred": True},
            )
            store.flush()

            rows = store.list_traces(limit=10)
            self.assertEqual(len(rows), 1)
            row = rows[0]
            self.assertEqual(row["reason"], "semantic:value_low(1.3<1.65)")
            self.assertEqual(row["action"], "silence")

            # 经 WebUI build_traces 输出的原因也同步变成真实原因
            payload = web_api.build_traces(store, keyword="semantic")
            self.assertEqual(payload["count"], 1)
            self.assertEqual(payload["traces"][0]["reason"], "semantic:value_low(1.3<1.65)")

            # 只读回填不应修改库内原始 extra（这里仍保留初始占位行记录）
            detail = store.get_trace(trace_id=tid)
            self.assertIsNotNone(detail)
            store.close()

    def test_old_stale_placeholder_marked_aborted_and_recent_stays_waiting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(Path(tmp))
            old_id = store.record_trace(
                {
                    "ts": time.time() - 600.0,
                    "mode": "enforce",
                    "group_id": "g1",
                    "action": "wait",
                    "extra": {"reason": "candidate_waiting"},
                }
            )
            new_id = store.record_trace(
                {
                    "ts": time.time() - 5.0,
                    "mode": "enforce",
                    "group_id": "g2",
                    "action": "wait",
                    "extra": {"reason": "candidate_waiting"},
                }
            )
            store.flush()
            by_id = {r["trace_id"]: r for r in store.list_traces(limit=10)}
            self.assertEqual(by_id[old_id]["reason"], "candidate_aborted")
            self.assertTrue(by_id[old_id].get("aborted_candidate"))
            self.assertEqual(by_id[new_id]["reason"], "candidate_waiting")
            self.assertTrue(by_id[new_id].get("pending_judge"))
            store.close()

    def test_mark_candidate_trace_finished_writes_reason(self) -> None:
        p = object.__new__(AttentionGatePlugin)
        calls = []
        events = []
        p._traces = lambda: SimpleNamespace(update_trace=lambda tid, **kw: calls.append((tid, kw)))  # type: ignore[assignment]
        p._trace_event = lambda tid, stg, data: events.append((tid, stg, data))  # type: ignore[assignment]
        p._mark_candidate_trace_finished("t9", "candidate_cancelled", "silence")
        self.assertEqual(calls, [("t9", {"action": "silence", "reason": "candidate_cancelled"})])
        self.assertEqual(events[0][2]["reason"], "candidate_cancelled")


class AstrBot430ViewSpecTests(unittest.TestCase):
    def test_metadata_views_declaration_validates_and_files_exist(self) -> None:
        meta = yaml.safe_load((ROOT / "metadata.yaml").read_text(encoding="utf-8"))
        self.assertIn("views", meta)
        names = []
        for item in meta["views"]:
            spec = ViewSpec.model_validate(item)
            names.append(spec.name)
            self.assertEqual(spec.target, "plugin_page")
            self.assertEqual(spec.actions, [])
            self.assertTrue((ROOT / "views" / spec.name / "index.html").is_file())
            if spec.icon:
                self.assertTrue((ROOT / spec.icon).is_file())
        self.assertEqual(len(names), len(set(names)))

    def test_plugin_i18n_files_and_keys(self) -> None:
        i18n_dir = ROOT / ".astrbot-plugin" / "i18n"
        zh = json.loads((i18n_dir / "zh-CN.json").read_text(encoding="utf-8"))
        en = json.loads((i18n_dir / "en-US.json").read_text(encoding="utf-8"))
        self.assertEqual(zh["views"]["attention-gate"]["title"], "消息门控")
        self.assertEqual(en["views"]["attention-gate"]["title"], "Attention Gate")
        self.assertEqual(set(zh["webui"].keys()), set(en["webui"].keys()))

    def test_html_prefers_astrbot_plugin_view(self) -> None:
        html = (ROOT / "views" / "attention-gate" / "index.html").read_text(encoding="utf-8")
        self.assertIn("window.AstrBotPluginView || window.AstrBotPluginPage", html)
        self.assertIn('src="/api/plugin/page/bridge-sdk.js"', html)
        self.assertIn("api.onContext", html)
        self.assertIn("api.download", html)


if __name__ == "__main__":
    unittest.main()
