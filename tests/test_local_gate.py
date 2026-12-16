"""本地二筛（local gate）：特征/模型纯函数与插件接入测试。"""

from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import local_gate  # noqa: E402
from main import POOL_EXTRA, AttentionGatePlugin  # noqa: E402


class FakeConfig:
    def __init__(self, values: dict | None = None) -> None:
        self.values = values or {}

    def get(self, key: str, default=None):
        return self.values.get(key, default)


class FakeEvent:
    def __init__(self, extras: dict | None = None) -> None:
        self.extras = extras or {}

    def get_self_id(self) -> str:
        return "10000"

    def get_sender_id(self) -> str:
        return "10001"

    def get_extra(self, key: str, default=None):
        return self.extras.get(key, default)

    def set_extra(self, key: str, value) -> None:
        self.extras[key] = value


def _zero_model(**overrides):
    model = {
        "schema": local_gate.MODEL_SCHEMA,
        "features": list(local_gate.FEATURE_NAMES),
        "mu": [0.0] * len(local_gate.FEATURE_NAMES),
        "sd": [1.0] * len(local_gate.FEATURE_NAMES),
        "w": [0.0] * len(local_gate.FEATURE_NAMES),
        "b": 0.0,
        "trained_on": "test",
    }
    model.update(overrides)
    return model


class LocalGateFunctionTests(unittest.TestCase):
    def test_parse_prefilter_variants(self) -> None:
        self.assertEqual(local_gate.parse_prefilter("rerank_high(0.42)"), ("rerank_high", 0.42))
        self.assertEqual(local_gate.parse_prefilter("embedding_high(0.51)"), ("embedding_high", 0.51))
        self.assertEqual(local_gate.parse_prefilter("media_pass"), ("media_pass", 0.0))
        self.assertEqual(local_gate.parse_prefilter("keyword_hit"), ("keyword_hit", 0.0))
        self.assertEqual(
            local_gate.parse_prefilter("impulse_cue_bypass(0.22)"),
            ("impulse_cue_bypass", 0.22),
        )
        self.assertEqual(
            local_gate.parse_prefilter("impulse_cue_bypass(rerank=0.45)"),
            ("impulse_cue_bypass", 0.45),
        )
        self.assertEqual(local_gate.parse_prefilter(None), ("none", 0.0))

    def test_build_features_order_and_values(self) -> None:
        idx = {name: i for i, name in enumerate(local_gate.FEATURE_NAMES)}
        feats = local_gate.build_features(
            content="[引用:123]@12345678 你们在聊什么？",
            prefilter_reason="rerank_high(0.45)",
            signals={"is_question": True, "others_talking": 0.3},
            pool={"score": 1.2, "signals": ["keyword", "bot_name"], "merged_count": 2},
            idle={
                "seconds_since_last_proactive": 1800,
                "messages_since_last_proactive": 50,
                "last_proactive_got_reply": True,
            },
            bot_names=["星澜"],
        )
        self.assertEqual(len(feats), len(local_gate.FEATURE_NAMES))
        self.assertEqual(feats[idx["pf_rerank_high"]], 1.0)
        self.assertEqual(feats[idx["pf_embedding_high"]], 0.0)
        self.assertEqual(feats[idx["pf_score"]], 0.45)
        self.assertEqual(feats[idx["quote"]], 1.0)
        self.assertEqual(feats[idx["at"]], 1.0)
        self.assertEqual(feats[idx["qmark"]], 1.0)
        self.assertEqual(feats[idx["pool_keyword"]], 1.0)
        self.assertEqual(feats[idx["pool_bot_name"]], 1.0)
        self.assertEqual(feats[idx["pool_impulse"]], 0.0)
        self.assertEqual(feats[idx["has_pool"]], 1.0)
        self.assertAlmostEqual(feats[idx["pool_score"]], 1.2 / 2.0)
        self.assertEqual(feats[idx["idle_got_reply"]], 1.0)
        self.assertAlmostEqual(feats[idx["idle_sec"]], 0.5)

    def test_build_features_defaults(self) -> None:
        feats = local_gate.build_features(
            content="[图片]", prefilter_reason="media_pass", bot_names=["星澜"]
        )
        idx = {name: i for i, name in enumerate(local_gate.FEATURE_NAMES)}
        self.assertEqual(len(feats), len(local_gate.FEATURE_NAMES))
        self.assertEqual(feats[idx["pf_media_pass"]], 1.0)
        self.assertEqual(feats[idx["is_media"]], 1.0)
        self.assertEqual(feats[idx["is_img"]], 1.0)
        self.assertEqual(feats[idx["has_pool"]], 0.0)
        self.assertEqual(feats[idx["pool_merged"]], 0.2)  # 缺省 merged=1 → 1/5

    def test_predict_and_load_validation(self) -> None:
        model = _zero_model()
        self.assertAlmostEqual(local_gate.predict_proba(model, [0.0] * 36), 0.5)
        with self.assertRaises(ValueError):
            local_gate.predict_proba(model, [0.0])

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "m.json"
            path.write_text(json.dumps(model), encoding="utf-8")
            self.assertIsNotNone(local_gate.load_model(path))
            for bad in (
                {**model, "schema": 2},
                {**model, "features": list(local_gate.FEATURE_NAMES)[:-1]},
                {**model, "w": [0.0]},
                {**model, "sd": [0.0] * len(local_gate.FEATURE_NAMES)},
            ):
                path.write_text(json.dumps(bad), encoding="utf-8")
                self.assertIsNone(local_gate.load_model(path), bad.get("schema"))
            path.write_text("{not json", encoding="utf-8")
            self.assertIsNone(local_gate.load_model(path))


class LocalGatePluginTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name)
        self.model_path = self.data_dir / "gate.json"
        self.model_path.write_text(json.dumps(_zero_model()), encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _plugin(self, values: dict | None = None) -> AttentionGatePlugin:
        plugin = object.__new__(AttentionGatePlugin)
        config = {
            "local_gate_mode": "enforce",
            "local_gate_threshold": 0.6,
            "local_gate_model_path": "gate.json",
            "bot_names": ["星澜"],
        }
        config.update(values or {})
        plugin.config = FakeConfig(config)
        plugin._data_dir = self.data_dir
        plugin._states = {}
        plugin._warned_no_key = False
        return plugin

    def _target(self) -> dict:
        return {
            "message_id": "m1",
            "sender_id": "u1",
            "sender_name": "群友",
            "content": "今天摸鱼好开心",
            "ts": time.time(),
            "presence": {"kind": "none"},
        }

    def _state(self, target: dict | None = None) -> dict:
        target = target or self._target()
        return {
            "buffer": [target],
            "unanswered": [],
            "last_bot_reply": "",
            "last_proactive_at": 0.0,
            "created_at": time.time() - 100,
            "messages_since_proactive": 10,
            "last_proactive_got_reply": False,
        }

    def test_mode_off_returns_none(self) -> None:
        plugin = self._plugin({"local_gate_mode": "off"})
        target = self._target()
        info, signals = plugin._local_gate_evaluate(
            FakeEvent(), "g1", self._state(target), target, "media_pass"
        )
        self.assertIsNone(info)
        self.assertIsNone(signals)

    def test_missing_or_bad_model_fails_open(self) -> None:
        plugin = self._plugin({"local_gate_model_path": "missing.json"})
        target = self._target()
        info, signals = plugin._local_gate_evaluate(
            FakeEvent(), "g1", self._state(target), target, "media_pass"
        )
        self.assertIsNone(info)
        self.assertIsNone(signals)
        # 损坏的模型同样按未启用处理
        self.model_path.write_text("{bad", encoding="utf-8")
        plugin2 = self._plugin()
        info, signals = plugin2._local_gate_evaluate(
            FakeEvent(), "g1", self._state(target), target, "media_pass"
        )
        self.assertIsNone(info)

    def test_shadow_and_pool_features(self) -> None:
        plugin = self._plugin({"local_gate_mode": "shadow", "local_gate_threshold": 0.6})
        target = self._target()
        event = FakeEvent(
            {
                POOL_EXTRA: {
                    "pool_id": "p1",
                    "chosen": "m1",
                    "fallback": False,
                    "score": 1.5,
                    "signals": ["keyword", "bot_name"],
                    "merged_count": 2,
                }
            }
        )
        info, signals = plugin._local_gate_evaluate(
            event, "g1", self._state(target), target, "embedding_high(0.55)"
        )
        self.assertIsNotNone(info)
        self.assertEqual(info["mode"], "shadow")
        self.assertAlmostEqual(info["score"], 0.5)
        self.assertTrue(info["would_skip"])
        self.assertIsInstance(signals, dict)
        self.assertIn("is_question", signals)

    async def test_enforce_low_score_skips_jev(self) -> None:
        plugin = self._plugin()
        target = self._target()
        state = self._state(target)
        called = []

        async def fake_jev(*args, **kwargs):
            called.append(1)
            return {"answers": {}}

        plugin._call_jev = fake_jev  # type: ignore[assignment]
        act, reason, detail = await plugin._judge(
            FakeEvent(), "g1", state, target, prefilter_reason="media_pass"
        )
        self.assertFalse(act)
        self.assertEqual(reason, "local_gate_low(0.50<0.60)")
        self.assertEqual(called, [])
        self.assertEqual(detail["local_gate"]["mode"], "enforce")
        self.assertEqual(detail["decision"]["action"], "silence")
        self.assertEqual(detail["decision"]["reason"], reason)
        self.assertEqual(detail["decision"]["decision_policy"], "local_gate")

    async def test_enforce_high_score_proceeds_to_jev(self) -> None:
        plugin = self._plugin({"local_gate_threshold": 0.2})
        target = self._target()
        state = self._state(target)
        called = []

        async def fake_jev(state_view, questions, **kwargs):
            called.append(1)
            answers = {
                key: {"type": "noul", "noul": 0.9}
                for key in questions
                if questions[key].get("type") == "noul"
            }
            if "reply_value" in questions:
                answers["reply_value"] = {"type": "score", "score": 2.0}
            return {"answers": answers}

        plugin._call_jev = fake_jev  # type: ignore[assignment]
        act, reason, detail = await plugin._judge(
            FakeEvent(), "g1", state, target, prefilter_reason="media_pass"
        )
        self.assertEqual(called, [1])
        self.assertEqual(detail["local_gate"]["mode"], "enforce")
        self.assertFalse(detail["local_gate"]["would_skip"])
        self.assertIn("nouls", detail)


if __name__ == "__main__":
    unittest.main()
