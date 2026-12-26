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
            {"ts": self.now - 9, "reason": "rerank_low(0.0001)", "act": False},
            {"ts": self.now - 8, "reason": "prefilter_low(0.21)", "act": False},
            {"ts": self.now - 7, "reason": "local_gate_low(0.01<0.04)", "act": False, "judge": {"local_gate": {"would_skip": True, "score": 0.01}}},
            {"ts": self.now - 6, "reason": "semantic:veto(interest_low)", "act": False, "judge": {"local_gate": {"would_skip": False, "score": 0.2}}},
            {"ts": self.now - 5, "reason": "semantic:score(2.0>=1.65)", "act": True, "judge": {"local_gate": {"would_skip": False, "score": 0.3}}},
            {"ts": self.now - 4, "reason": "jev_error:TimeoutError", "act": False},
            {"ts": self.now - 3, "reason": "followup_judge_yes", "act": True},
            {"ts": self.now - 2, "reason": "followup_judge_no", "act": False},
            {"ts": self.now - 1, "reason": "followup_judge_error", "act": False},
        ]
        self._write_jsonl(f"decisions_{day}.jsonl", rows)
        f = web_api.build_funnel(self.root, window="1h", now=self.now)
        self.assertTrue(f["ok"])
        self.assertEqual(f["pool_not_chosen"], 1)
        self.assertEqual(f["prefilter_blocked"], 2)
        self.assertEqual(f["local_gate_skipped"], 1)
        self.assertEqual(f["local_gate_would_skip"], 1)
        self.assertEqual(f["local_gate_scored"], 3)
        self.assertEqual(f["jev_judged"], 3)  # veto + score + jev_error
        self.assertEqual(f["jev_acts"], 1)
        self.assertEqual(f["jev_errors"], 1)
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
                    {"trace_id": "t1", "reason": "local_gate_low(0.01<0.04)", "action": "silence"},
                    {"trace_id": "t2", "reason": "semantic:score", "action": "reply"},
                ]

        res = web_api.build_traces(FakeStore(), keyword="local_gate")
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
        updates = web_api.normalize_module_settings(
            {
                "local_gate_mode": "enforce",
                "local_gate_threshold": "0.05",
                "followup_enabled": "false",
                "followup_backoff_seconds": "25, 50, 75",
                "followup_max_chain_rounds": "3",
                "followup_judge_provider_id": "chat_ok",
            },
            ["chat_ok"],
        )
        self.assertEqual(updates["local_gate_mode"], "enforce")
        self.assertAlmostEqual(updates["local_gate_threshold"], 0.05)
        self.assertIs(updates["followup_enabled"], False)
        self.assertEqual(updates["followup_backoff_seconds"], [25, 50, 75])
        self.assertEqual(updates["followup_max_chain_rounds"], 3)

        for bad in (
            {"is_admin": True},
            {"local_gate_mode": "force"},
            {"local_gate_threshold": 5},
            {"followup_backoff_seconds": []},
            {"followup_backoff_seconds": [0, 30]},
            {"followup_judge_provider_id": "not_a_chat_provider"},
            {},
        ):
            with self.assertRaises(ValueError, msg=str(bad)):
                web_api.normalize_module_settings(bad, ["chat_ok"])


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
        p = object.__new__(AttentionGatePlugin)
        cfg = FakeConfig()
        p.config = cfg
        p._chat_providers_for_ui = lambda: [{"id": "chat1", "model": "m1", "enabled": True}]  # type: ignore[assignment]

        res = await p._save_module_ui_settings({"followup_enabled": True, "local_gate_threshold": 0.06})
        self.assertTrue(res["ok"] if "ok" in res else True)
        self.assertEqual(res["saved"], ["followup_enabled", "local_gate_threshold"])
        self.assertEqual(cfg.data["local_gate_threshold"], 0.06)
        self.assertEqual(cfg.saved, 1)

        # 非法字段导致整批拒绝，不会部分写入
        with self.assertRaises(ValueError):
            await p._save_module_ui_settings({"local_gate_mode": "shadow", "hack_key": 1})
        self.assertNotIn("local_gate_mode", cfg.data)

    def test_local_gate_ui_status_handles_missing_model(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = object.__new__(AttentionGatePlugin)
            p.config = FakeConfig()
            p.config.data["local_gate_model_path"] = "missing.json"
            p.config.data["local_gate_mode"] = "shadow"
            p._data_dir = Path(tmp)
            st = p._local_gate_ui_status()
            self.assertFalse(st["model_exists"])
            self.assertFalse(st["model_valid"])
            self.assertEqual(st["mode"], "shadow")


if __name__ == "__main__":
    unittest.main()
