"""v0.10 判定策略、本地语义信号与 gate_mode 迁移测试。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from decision import (  # noqa: E402
    ACTION_REPLY,
    ACTION_SILENCE,
    ACTION_WAIT,
    decide_legacy,
    decide_semantic,
    local_semantic_signals,
    make_result,
)
from main import AttentionGatePlugin  # noqa: E402


class FakeConfig:
    def __init__(self, values: dict | None = None) -> None:
        self.values = values or {}

    def get(self, key: str, default=None):
        return self.values.get(key, default)


def _nouls(**overrides):
    base = {
        "is_risky": 0.10,
        "is_good_moment": 0.80,
        "is_persona_fit": 0.90,
        "is_group_topic_fit": 0.10,
        "is_mentioned": 0.10,
        "is_continuation": 0.10,
        "is_impulse": 0.10,
        "is_directed_elsewhere": 0.10,
        "is_answer_seeking": 0.10,
        "is_complete_turn": 1.00,
        "has_reply_hook": 0.90,
    }
    base.update(overrides)
    return base


def _signals(**overrides):
    base = {
        "explicit_stop": False,
        "conversation_closed": 0.0,
        "already_answered": 0.0,
        "others_talking": 0.0,
        "repetition": 0.0,
        "new_value_hint": 0.0,
    }
    base.update(overrides)
    return base


def _decide(nouls, score, *, signals=None, addressed=False, continuation=False):
    return decide_semantic(
        nouls,
        score,
        continuation,
        addressed_to_bot=addressed,
        context={"signals": signals or _signals()},
    )


def _record(
    message_id: str,
    sender_id: str,
    content: str,
    *,
    reply_to: str = "",
    ts: float = 0.0,
    **extra,
):
    return {
        "message_id": message_id,
        "sender_id": sender_id,
        "content": content,
        "reply_to": reply_to,
        "ts": ts,
        **extra,
    }


class SemanticPolicyTests(unittest.TestCase):
    def test_high_risk_stays_hard(self) -> None:
        result = _decide(_nouls(is_risky=0.95), 3.0)
        self.assertEqual(result.action, ACTION_SILENCE)
        self.assertTrue(result.hard_vetoes)
        self.assertIn("risk", result.reason)

    def test_explicit_stop_is_hard(self) -> None:
        result = _decide(
            _nouls(), 3.0, signals=_signals(explicit_stop=True)
        )
        self.assertEqual(result.action, ACTION_SILENCE)
        self.assertIn("explicit_stop", result.hard_vetoes)

    def test_question_with_interest_can_reply(self) -> None:
        """旧策略里 answer_seeking 会一票否决，新策略只作为正向证据。"""

        nouls = _nouls(is_answer_seeking=0.90, is_persona_fit=0.90)
        result = _decide(nouls, 1.60)
        self.assertEqual(result.action, ACTION_REPLY)
        self.assertIn("semantic:score", result.reason)

    def test_unresolved_question_gets_rescue_below_value_threshold(self) -> None:
        nouls = _nouls(is_answer_seeking=0.85, is_persona_fit=0.80)
        result = _decide(nouls, 1.40)
        self.assertEqual(result.action, ACTION_REPLY)
        self.assertIn("semantic:question", result.reason)

    def test_question_without_interest_or_impulse_is_not_rescued(self) -> None:
        nouls = _nouls(
            is_answer_seeking=0.85,
            is_persona_fit=0.10,
            is_group_topic_fit=0.10,
            is_impulse=0.20,
        )
        result = _decide(nouls, 1.40)
        self.assertEqual(result.action, ACTION_SILENCE)

    def test_near_threshold_non_question_is_not_inflated(self) -> None:
        """人格/钩子/时机不能普遍加分，否则回复量会失控。"""

        nouls = _nouls(is_answer_seeking=0.10)
        result = _decide(nouls, 1.55)
        self.assertEqual(result.action, ACTION_SILENCE)

    def test_question_keeps_high_value_but_not_interest(self) -> None:
        nouls = _nouls(
            is_answer_seeking=0.95,
            is_persona_fit=0.10,
            is_group_topic_fit=0.10,
        )
        result = _decide(nouls, 1.80)
        self.assertEqual(result.action, ACTION_SILENCE)
        self.assertTrue(
            any(item["name"] == "interest_low" for item in result.soft_vetoes)
        )

    def test_directed_elsewhere_is_soft_veto(self) -> None:
        nouls = _nouls(
            is_directed_elsewhere=0.90,
            has_reply_hook=0.50,
            is_persona_fit=0.20,
            is_group_topic_fit=0.20,
        )
        result = _decide(nouls, 1.80)
        self.assertEqual(result.action, ACTION_SILENCE)
        veto = next(
            item
            for item in result.soft_vetoes
            if item["name"] == "directed_elsewhere"
        )
        self.assertFalse(veto["overridden_by"])

    def test_mentioned_can_override_directed_elsewhere(self) -> None:
        nouls = _nouls(
            is_directed_elsewhere=0.90,
            has_reply_hook=0.50,
            is_mentioned=0.95,
            is_persona_fit=0.20,
            is_group_topic_fit=0.20,
        )
        result = _decide(nouls, 1.80, addressed=True)
        self.assertEqual(result.action, ACTION_REPLY)
        veto = next(
            item
            for item in result.soft_vetoes
            if item["name"] == "directed_elsewhere"
        )
        self.assertEqual(veto["overridden_by"], "mentioned")

    def test_incomplete_turn_waits(self) -> None:
        result = _decide(_nouls(is_complete_turn=0.20), 1.80)
        self.assertEqual(result.action, ACTION_WAIT)
        self.assertIn("semantic:wait", result.reason)

    def test_low_hook_with_high_impulse_can_reply(self) -> None:
        nouls = _nouls(
            has_reply_hook=0.20,
            is_impulse=0.85,
            is_persona_fit=0.10,
            is_group_topic_fit=0.10,
        )
        result = _decide(nouls, 1.30)
        self.assertEqual(result.action, ACTION_REPLY)
        self.assertIn("semantic:impulse", result.reason)

    def test_already_answered_without_value_is_silence(self) -> None:
        nouls = _nouls()
        result = _decide(
            nouls,
            1.80,
            signals=_signals(
                already_answered=0.65,
                already_answered_reason="answer_like",
            ),
        )
        self.assertEqual(result.action, ACTION_SILENCE)
        veto = next(
            item
            for item in result.soft_vetoes
            if item["name"] == "already_answered"
        )
        self.assertFalse(veto["overridden_by"])

    def test_already_answered_with_new_value_can_reply(self) -> None:
        nouls = _nouls()
        result = _decide(
            nouls,
            1.80,
            signals=_signals(already_answered=0.65, new_value_hint=0.70),
        )
        self.assertEqual(result.action, ACTION_REPLY)
        veto = next(
            item
            for item in result.soft_vetoes
            if item["name"] == "already_answered"
        )
        self.assertEqual(veto["overridden_by"], "new_value")

    def test_others_talking_is_soft_veto(self) -> None:
        nouls = _nouls()
        result = _decide(nouls, 1.80, signals=_signals(others_talking=0.90))
        self.assertEqual(result.action, ACTION_SILENCE)

    def test_legacy_policy_keeps_old_hard_gate(self) -> None:
        act, reason = decide_legacy(
            _nouls(is_answer_seeking=0.90), 1.60, continuation=False
        )
        self.assertFalse(act)
        self.assertIn("answer_seeking", reason)


class LocalSignalTests(unittest.TestCase):
    def test_explicit_stop_detected(self) -> None:
        signals = local_semantic_signals(_record("m1", "u1", "别说了"), [])
        self.assertTrue(signals["explicit_stop"])
        self.assertEqual(signals["conversation_closed"], 1.0)

    def test_closing_marker_is_soft(self) -> None:
        signals = local_semantic_signals(_record("m1", "u1", "晚安"), [])
        self.assertFalse(signals["explicit_stop"])
        self.assertGreater(signals["conversation_closed"], 0.0)
        self.assertLess(signals["conversation_closed"], 1.0)

    def test_answer_like_message_marks_answered(self) -> None:
        target = _record("m1", "u1", "这个报错怎么解决？")
        after = [_record("m2", "u2", "先点设置，再把缓存清掉")]
        signals = local_semantic_signals(target, after)
        self.assertGreaterEqual(signals["already_answered"], 0.6)
        self.assertEqual(signals["already_answered_reason"], "answer_like")

    def test_direct_reply_answer_is_strong(self) -> None:
        target = _record("m1", "u1", "这个报错怎么解决？")
        after = [
            _record("m2", "u2", "先清缓存再重启", reply_to="m1"),
        ]
        signals = local_semantic_signals(target, after)
        self.assertEqual(signals["already_answered"], 1.0)

    def test_mutual_reply_counts_as_others_talking(self) -> None:
        target = _record("m1", "u1", "今天好热")
        after = [
            _record("m2", "u2", "确实", ts=10.0),
            _record("m3", "u3", "开空调啊", ts=12.0, reply_to="m2"),
        ]
        signals = local_semantic_signals(target, after)
        self.assertGreaterEqual(signals["others_talking"], 0.9)

    def test_repeat_of_bot_reply_is_flagged(self) -> None:
        target = _record("m1", "u1", "我先去吃饭了")
        signals = local_semantic_signals(
            target, [], last_bot_reply="我先去吃饭了"
        )
        self.assertGreater(signals["repetition"], 0.0)


class GateModeTests(unittest.TestCase):
    def _plugin(self, values: dict) -> AttentionGatePlugin:
        plugin = object.__new__(AttentionGatePlugin)
        plugin.config = FakeConfig(values)
        return plugin

    def test_legacy_dry_run_maps_to_shadow(self) -> None:
        plugin = self._plugin({"dry_run": True})
        self.assertEqual(plugin._gate_mode(), "shadow")

    def test_legacy_live_maps_to_enforce(self) -> None:
        plugin = self._plugin(
            {"dry_run": False, "send_gate_enable": True, "send_gate_dry_run": False}
        )
        self.assertEqual(plugin._gate_mode(), "enforce")

    def test_disabled_maps_to_off(self) -> None:
        plugin = self._plugin({"enable": False})
        self.assertEqual(plugin._gate_mode(), "off")

    def test_explicit_mode_wins(self) -> None:
        plugin = self._plugin({"gate_mode": "shadow", "dry_run": False})
        self.assertEqual(plugin._gate_mode(), "shadow")

    def test_invalid_mode_falls_back_to_legacy(self) -> None:
        plugin = self._plugin({"gate_mode": "bogus", "dry_run": False})
        self.assertEqual(plugin._gate_mode(), "enforce")

    def test_decision_policy_fallback(self) -> None:
        plugin = self._plugin({"decision_policy": "bogus"})
        self.assertEqual(plugin._decision_policy(), "balanced")

    def test_buffer_after_target(self) -> None:
        plugin = object.__new__(AttentionGatePlugin)
        state = {
            "buffer": [
                _record("m1", "u1", "a"),
                _record("m2", "u2", "b"),
                _record("m3", "u1", "c"),
            ]
        }
        after = plugin._buffer_after(state, {"message_id": "m2"})
        self.assertEqual([item["message_id"] for item in after], ["m3"])


class ResultShapeTests(unittest.TestCase):
    def test_result_to_dict_is_json_safe(self) -> None:
        result = make_result(
            ACTION_REPLY,
            1.9,
            "semantic:score",
            confidence=0.8,
            positive_signals=["mention"],
            details={"signals": {"already_answered": 0.0}},
        )
        payload = result.to_dict()
        json.dumps(payload, ensure_ascii=False)
        self.assertEqual(payload["action"], ACTION_REPLY)
        self.assertEqual(payload["policy_version"], result.policy_version)

    def test_schema_has_new_mode_fields(self) -> None:
        schema = json.loads(
            (ROOT / "_conf_schema.json").read_text(encoding="utf-8")
        )
        self.assertIn("gate_mode", schema)
        self.assertIn("decision_policy", schema)
        self.assertIn("decision_explicit_stop_hard", schema)
        self.assertIn("shadow", schema["gate_mode"]["options"])
        self.assertIn("enforce", schema["gate_mode"]["options"])


class _FakeVision:
    enabled = True

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def observe(self, urls, *, text="", source="target", timeout=None):
        self.calls.append((list(urls), text, source, timeout))
        return [
            {
                "source": source,
                "summary": "一张游戏截图",
                "visible_text": "胜利",
                "relevance": "high",
                "confidence": 0.8,
            }
        ]


class VisionIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def _plugin(self):
        plugin = object.__new__(AttentionGatePlugin)
        plugin.config = FakeConfig({"vision_enable": True})
        plugin._states = {}
        plugin._data_dir = None
        return plugin

    def _event(self):
        return SimpleNamespace(
            get_self_id=lambda: "bot",
            get_sender_id=lambda: "u1",
            unified_msg_origin="aiocqhttp:GroupMessage:g",
        )

    async def test_judge_injects_image_observations(self) -> None:
        plugin = self._plugin()
        vision = _FakeVision()
        plugin._vision = vision
        captured = {}

        async def fake_jev(state, questions, timeout=None):
            captured["state"] = state
            return {
                "answers": {
                    "is_risky": {"type": "noul", "noul": 0.1},
                    "is_good_moment": {"type": "noul", "noul": 0.8},
                    "is_persona_fit": {"type": "noul", "noul": 0.9},
                    "reply_value": {"type": "score", "score": 1.8},
                }
            }

        plugin._call_jev = fake_jev  # type: ignore[assignment]
        state = plugin._state("g")
        target = {
            "message_id": "m1",
            "sender_id": "u1",
            "sender_name": "张三",
            "content": "看这个",
            "image_urls": ["https://example.com/a.jpg"],
        }
        state["buffer"].append(target)
        state["unanswered"].append(target)
        act, reason, detail = await plugin._judge(
            self._event(), "g", state, target
        )
        self.assertTrue(act)
        self.assertEqual(vision.calls[0][0], ["https://example.com/a.jpg"])
        self.assertEqual(
            captured["state"]["image_observations"][0]["summary"],
            "一张游戏截图",
        )
        self.assertEqual(detail["image_observations"][0]["visible_text"], "胜利")

    async def test_judge_without_vision_keeps_state_clean(self) -> None:
        plugin = self._plugin()
        captured = {}

        async def fake_jev(state, questions, timeout=None):
            captured["state"] = state
            return {"answers": {}}

        plugin._call_jev = fake_jev  # type: ignore[assignment]
        state = plugin._state("g")
        target = {
            "message_id": "m1",
            "sender_id": "u1",
            "sender_name": "张三",
            "content": "看这个",
            "image_urls": ["https://example.com/a.jpg"],
        }
        state["buffer"].append(target)
        await plugin._judge(self._event(), "g", state, target)
        self.assertNotIn("image_observations", captured["state"])


class SendGateModeTests(unittest.TestCase):
    def _observer(self, values: dict, mode: str):
        from send_gate import SendGateObserver

        class Logger:
            def debug(self, *args, **kwargs):
                pass

            def warning(self, *args, **kwargs):
                pass

        return SendGateObserver(
            config=FakeConfig(values),
            data_dir_getter=lambda: Path(tempfile.gettempdir()),
            logger=Logger(),
            mode_getter=lambda: mode,
        )

    def test_mode_getter_shadow_disables_enforce(self) -> None:
        observer = self._observer(
            {
                "send_gate_enable": True,
                "send_gate_enforce": True,
                "send_gate_dry_run": False,
            },
            "shadow",
        )
        self.assertEqual(observer._gate_mode(), "shadow")
        self.assertTrue(observer._dryrun_enabled())
        self.assertFalse(observer._enforce_enabled())

    def test_mode_getter_enforce(self) -> None:
        observer = self._observer(
            {"send_gate_enable": True, "send_gate_dry_run": True},
            "enforce",
        )
        self.assertEqual(observer._gate_mode(), "enforce")
        self.assertFalse(observer._dryrun_enabled())
        self.assertTrue(observer._enforce_enabled())


class TraceIntegrationTests(unittest.TestCase):
    def test_decision_trace_is_written_and_redacted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plugin = object.__new__(AttentionGatePlugin)
            plugin.config = FakeConfig({"trace_enable": True})
            plugin._data_dir = Path(tmp)
            event = SimpleNamespace(
                unified_msg_origin="aiocqhttp:GroupMessage:123",
                extras={},
            )
            event.set_extra = (
                lambda key, value: event.extras.__setitem__(key, value)
            )
            ledger = {
                "policy": "balanced",
                "reason": "semantic:score(1.90>=1.65)",
                "signals": {"is_question": True},
                "decision": {
                    "score": 1.9,
                    "hard_vetoes": [],
                    "soft_vetoes": [{"name": "moment", "severity": 0.1}],
                },
            }
            trace_id = plugin._record_decision_trace(
                event,
                "123",
                {"sender_id": "u1", "message_id": "m1", "content": "测试正文"},
                "shadow",
                ACTION_REPLY,
                ledger,
            )
            self.assertTrue(trace_id)
            self.assertEqual(event.extras["attention_trace_id"], trace_id)
            store = plugin._traces()
            store.flush()
            trace = store.get_trace(trace_id)
            self.assertIsNotNone(trace)
            self.assertEqual(trace["action"], ACTION_REPLY)
            self.assertEqual(trace["group_id"], "123")
            self.assertEqual(trace["events"][0]["stage"], "decision")
            # 默认不落正文，只保存哈希/长度。
            self.assertNotIn("测试正文", json.dumps(trace, ensure_ascii=False))
            self.assertGreater(trace.get("content_len", 0), 0)
            store.close()


class TrimmedQuestionTests(unittest.TestCase):
    """自定义 judge_questions（精简题数）时：缺题必须按中性处理，不能误杀。"""

    def test_missing_moment_does_not_veto(self) -> None:
        nouls = _nouls()
        nouls.pop("is_good_moment")
        result = _decide(nouls, 1.80)
        self.assertEqual(result.action, ACTION_REPLY)
        names = [item["name"] for item in result.soft_vetoes]
        self.assertNotIn("moment", names)

    def test_missing_moment_low_value_gives_value_low_not_moment_veto(self) -> None:
        nouls = _nouls()
        nouls.pop("is_good_moment")
        result = _decide(nouls, 0.50)
        self.assertEqual(result.action, ACTION_SILENCE)
        self.assertIn("semantic:value_low", result.reason)
        self.assertNotIn("moment", [item["name"] for item in result.soft_vetoes])

    def test_missing_both_interest_questions_skips_interest_veto(self) -> None:
        nouls = _nouls()
        nouls.pop("is_persona_fit")
        nouls.pop("is_group_topic_fit")
        result = _decide(nouls, 1.80)
        self.assertEqual(result.action, ACTION_REPLY)
        self.assertNotIn("interest_low", [item["name"] for item in result.soft_vetoes])
        low = _decide(nouls, 0.80)
        self.assertEqual(low.action, ACTION_SILENCE)
        self.assertIn("semantic:value_low", low.reason)

    def test_legacy_missing_moment_and_interest_are_neutral(self) -> None:
        nouls = _nouls()
        nouls.pop("is_good_moment")
        nouls.pop("is_persona_fit")
        nouls.pop("is_group_topic_fit")
        act, reason = decide_legacy(nouls, 2.0, False)
        self.assertTrue(act, reason)
        act, reason = decide_legacy(nouls, 1.0, False)
        self.assertFalse(act)
        self.assertIn("value_low", reason)

    def test_eight_question_set_replies_and_waits_normally(self) -> None:
        kept = (
            "is_mentioned",
            "is_directed_elsewhere",
            "has_reply_hook",
            "is_answer_seeking",
            "is_persona_fit",
            "is_group_topic_fit",
            "is_risky",
        )
        trimmed = {k: _nouls()[k] for k in kept}
        # 8 题时没有 is_complete_turn：缺省按“已说完”，不再产生 wait。
        result = _decide(trimmed, 1.80)
        self.assertEqual(result.action, ACTION_REPLY)
        # 低价值且无钩子时仍然正常否决。
        trimmed["has_reply_hook"] = 0.20
        result = _decide(trimmed, 1.80)
        self.assertEqual(result.action, ACTION_SILENCE)
        self.assertIn("low_reply_hook", result.reason)


if __name__ == "__main__":
    unittest.main()
