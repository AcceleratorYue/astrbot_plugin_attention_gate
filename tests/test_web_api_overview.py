"""新版 WebUI（overview / settings / 漏斗与候选池统计）测试。"""

from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from main import AttentionGatePlugin  # noqa: E402
from observability import web_api  # noqa: E402


class OverviewBuilderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.now = time.time()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _write_jsonl(self, name: str, rows: list[dict]) -> None:
        (self.root / name).write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
            encoding="utf-8",
        )

    def test_build_funnel_categorizes_pipeline_stages(self) -> None:
        day = time.strftime("%Y%m%d", time.localtime(self.now))
        old_ts = self.now - 7200
        rows = [
            {"ts": old_ts, "reason": "pool_not_chosen", "act": False},
            {"ts": self.now - 10, "reason": "pool_not_chosen", "act": False},
            {"ts": self.now - 9, "reason": "prefilter_low(0.21)", "act": False},
            {"ts": self.now - 8, "reason": "explicit_stop_cue", "act": False},
            {"ts": self.now - 6, "reason": "planner:no(私聊)", "act": False, "judge": {"engine": "llm_planner"}},
            {"ts": self.now - 5, "reason": "planner:yes(开放话题)", "act": True, "judge": {"engine": "llm_planner"}},
            {"ts": self.now - 4, "reason": "planner_error:TimeoutError", "act": False},
            {"ts": self.now - 3, "reason": "followup_judge_yes", "act": True},
            {"ts": self.now - 2, "reason": "followup_judge_no", "act": False},
            {"ts": self.now - 1, "reason": "followup_judge_error", "act": False},
        ]
        self._write_jsonl(f"decisions_{day}.jsonl", rows)
        f = web_api.build_funnel(self.root, window="1h", now=self.now)
        self.assertTrue(f["ok"])
        self.assertEqual(f["pool_not_chosen"], 1)
        self.assertEqual(f["prefilter_blocked"], 2)
        self.assertEqual(f["planner_judged"], 3)
        self.assertEqual(f["planner_acts"], 1)
        self.assertEqual(f["planner_errors"], 1)
        self.assertEqual(f["followup_judge_yes"], 1)
        self.assertEqual(f["followup_judge_no"], 1)
        self.assertEqual(f["followup_judge_error"], 1)

    def test_build_pool_stats(self) -> None:
        day = time.strftime("%Y%m%d", time.localtime(self.now))
        rows = [
            {"ts": self.now - 5, "candidate_count": 3, "ranked": [{}, {}, {}], "override": True},
            {"ts": self.now - 4, "candidate_count": 1, "ranked": [{}], "override": False},
            {"ts": self.now - 8000, "candidate_count": 5, "ranked": [{}, {}], "override": True},
        ]
        self._write_jsonl(f"candidate_pool_{day}.jsonl", rows)
        p = web_api.build_pool_stats(self.root, window="1h", now=self.now)
        self.assertEqual(p["windows"], 2)
        self.assertEqual(p["multi_windows"], 1)
        self.assertEqual(p["override_windows"], 1)

    def test_build_traces_keyword_filter(self) -> None:
        class FakeStore:
            def get_trace(self, **kwargs):
                return {"events": [1]}
            def list_traces(self, **kwargs):
                return [
                    {"trace_id": "t1", "reason": "planner:no(两人私聊)", "action": "silence"},
                    {"trace_id": "t2", "reason": "planner:yes(可接)", "action": "reply"},
                ]
        res = web_api.build_traces(FakeStore(), keyword="私聊")
        self.assertEqual(res["count"], 1)
        self.assertEqual(res["traces"][0]["trace_id"], "t1")

    def test_build_overview_integrates_sections(self) -> None:
        cfg = {
            "judge_questions": [{"id": f"q{i}"} for i in range(11)],
            "candidate_pool_mode": "enforce",
            "followup_enabled": True,
            "followup_after_main_reply": True,
            "followup_backoff_seconds": [30, 60, 90],
            "followup_judge_provider_id": "",
        }
        ov = web_api.build_overview(
            data_dir_getter=lambda: self.root,
            config_getter=cfg.get,
            mode="enforce",
            version="0.13.0",
            local_gate_status_getter=lambda: {"mode": "enforce", "threshold": 0.04, "model_valid": True},
            followup_snapshot_getter=lambda: {
                "stats": {"judge_yes": 2, "followup_sent": 1},
                "bot_filter": {"other_bot_ids_count": 42},
                "sessions": [
                    {"group_id": "g1", "chain_depth": 0, "segment_seconds": 30.0, "elapsed_in_segment_s": 10.0, "buffer_count": 3, "pending_reply": False}
                ],
            },
            chat_providers_getter=lambda: [{"id": "chat1", "model": "m1", "enabled": True}],
            now=self.now,
        )
        self.assertTrue(ov["ok"])
        self.assertEqual(ov["version"], "0.13.0")
        self.assertEqual(ov["judge"]["question_count"], 11)
        self.assertEqual(ov["local_gate"]["mode"], "enforce")
        self.assertEqual(ov["followup"]["config"]["judge_provider_label"], "跟随当前主聊模型")
        self.assertEqual(ov["followup"]["active_sessions"][0]["next_judge_in_s"], 20.0)
        self.assertEqual(ov["followup"]["stats"]["judge_yes"], 2)
        self.assertEqual(ov["followup"]["bot_filter"]["other_bot_ids_count"], 42)
        self.assertEqual(ov["chat_providers"][0]["id"], "chat1")


class FollowupHistoryTests(unittest.TestCase):
    def test_build_followup_history_filters_and_time_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            now = time.time()
            day = time.strftime("%Y%m%d", time.localtime(now))
            rows = [
                {"ts": now - 5000, "reason": "followup_judge_no", "group": "g1", "followup": {"batch_count": 1, "judge_reason": "旧NO", "provider_id": "p/a"}},
                {"ts": now - 100, "reason": "semantic:score(2.0)", "group": "g1", "action": "candidate_dispatch"},
                {"ts": now - 60, "reason": "followup_judge_yes", "group": "g1", "act": True, "followup": {"batch_count": 2, "judge_reason": "接梗", "provider_id": "p/a", "bot_text_preview": "上句内容", "batch_preview": "摘要内容"}},
                {"ts": now - 30, "reason": "followup_judge_error", "group": "g2", "act": False, "followup": {"batch_count": 3, "error": "TimeoutError", "provider_id": "p/b"}},
                {"ts": now - 10, "reason": "followup_judge_no", "group": "g2", "act": False, "followup": {"batch_count": 1, "judge_reason": "新NO"}},
            ]
            (root / f"decisions_{day}.jsonl").write_text(
                "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                encoding="utf-8",
            )
            res = web_api.build_followup_history(root, window="24h", now=now)
            self.assertTrue(res["ok"])
            self.assertEqual(res["count"], 4)
            self.assertEqual(res["items"][0]["verdict"], "no")
            self.assertEqual(res["items"][1]["verdict"], "error")
            self.assertEqual(res["items"][2]["batch_preview"], "摘要内容")
            self.assertTrue(res["items"][-1]["time"])  # 无 time 字段的老记录用 ts 兜底
            self.assertEqual(res["items"][-1]["verdict"], "no")

            only_yes = web_api.build_followup_history(root, window="24h", verdict="yes", now=now)
            self.assertEqual(only_yes["count"], 1)
            self.assertEqual(only_yes["items"][0]["judge_reason"], "接梗")

            only_g2_err = web_api.build_followup_history(root, window="24h", verdict="error", group="g2", now=now)
            self.assertEqual(only_g2_err["count"], 1)
            self.assertEqual(only_g2_err["items"][0]["judge_reason"], "TimeoutError")

            # 1h 窗口排除 5000 秒前老记录
            one_h = web_api.build_followup_history(root, window="1h", now=now)
            self.assertEqual(one_h["total_matched"], 3)


class ModuleSettingsValidationTests(unittest.TestCase):
    def test_whitelist_and_types(self) -> None:
        import importlib
        wa = importlib.import_module("observability.web_api")
        out = wa.normalize_module_settings({"judge_provider_id": "kimi/k2", "judge_timeout_seconds": 15, "candidate_pool_mode": "enforce"}, ["kimi/k2"])
        self.assertEqual(out["judge_provider_id"], "kimi/k2")
        self.assertEqual(out["judge_timeout_seconds"], 15)
        with self.assertRaises(ValueError):
            wa.normalize_module_settings({"followup_judge_provider_id": "x"}, [])


class FakeConfig:
    def __init__(self) -> None:
        self.data: dict = {}
        self.saved = 0

    def __getitem__(self, k):
        return self.data[k]

    def __setitem__(self, k, v):
        self.data[k] = v

    def get(self, k, default=None):
        return self.data.get(k, default)

    async def save_config_async(self):
        self.saved += 1


class HostSettingsSaveTests(unittest.IsolatedAsyncioTestCase):
    async def test_save_module_ui_settings_whitelist_and_persistence(self) -> None:
        class _Cfg(dict):
            def __init__(self, d):
                super().__init__(d)
                self.saved = 0
            def save_config(self):
                self.saved += 1
        c = _Cfg({})
        p = object.__new__(AttentionGatePlugin)
        p.config = c
        p._chat_providers_for_ui = lambda: [{"id": "kimi", "enabled": True}]
        r = await p._save_module_ui_settings({"candidate_pool_mode": "enforce", "judge_timeout_seconds": 18})
        self.assertTrue(r["ok"])
        self.assertEqual(c["candidate_pool_mode"], "enforce")
        self.assertEqual(c["judge_timeout_seconds"], 18)
        self.assertEqual(c.saved, 1)
        with self.assertRaises(ValueError):
            await p._save_module_ui_settings({"local_gate_mode": "shadow"})
        self.assertNotIn("local_gate_mode", c)


if __name__ == "__main__":
    unittest.main()
