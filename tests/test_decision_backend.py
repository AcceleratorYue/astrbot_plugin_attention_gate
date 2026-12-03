"""AstrBot 判断模型后端测试。"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from astrbot.api.provider import (  # noqa: E402
    DecisionBooleanAnswer,
    DecisionBooleanQuestion,
    DecisionChoiceAnswer,
    DecisionChoiceQuestion,
    DecisionProvider,
    DecisionScoreAnswer,
    DecisionScoreQuestion,
)

from main import (  # noqa: E402
    AttentionGatePlugin,
    decision_answers_to_payload,
    to_decision_questions,
)


class FakeConfig:
    def __init__(self, values: dict | None = None) -> None:
        self.values = values or {}

    def get(self, key, default=None):
        return self.values.get(key, default)


class FakeDecisionProvider(DecisionProvider):
    def __init__(self) -> None:
        self.provider_config = {}

    async def ask(self, questions, state=None, *, request_max_retries=0):
        return {}


class FakeProviderManager:
    def __init__(self, provider: object | None = None) -> None:
        self.provider = provider
        self.providers_config = [
            {"id": "dec_a", "provider_type": "decision", "enable": True},
            {"id": "dec_b", "provider_type": "decision", "enable": False},
            {"id": "chat_a", "provider_type": None, "enable": True},
        ]
        self.decision_provider_insts = [provider] if provider is not None else []

    async def get_provider_by_id(self, provider_id: str):
        if provider_id == "dec_a":
            return self.provider
        return None


class FakeDecisionService:
    def __init__(self, answers=None, error: Exception | None = None) -> None:
        self.answers = answers or {}
        self.error = error
        self.last_call: dict = {}

    async def ask(self, questions, state=None, *, provider_id=None):
        self.last_call = {
            "questions": questions,
            "state": state,
            "provider_id": provider_id,
        }
        if self.error is not None:
            raise self.error
        return self.answers


def make_plugin(
    values: dict | None = None,
    *,
    provider: object | None = None,
    service: FakeDecisionService | None = None,
) -> AttentionGatePlugin:
    plugin = object.__new__(AttentionGatePlugin)
    plugin.config = FakeConfig(values or {})
    plugin.context = SimpleNamespace(
        provider_manager=FakeProviderManager(provider),
        decision=service or FakeDecisionService(),
    )
    return plugin


class QuestionConversionTests(unittest.TestCase):
    def test_converts_noul_score_and_choice(self) -> None:
        converted = to_decision_questions(
            {
                "is_mentioned": {
                    "type": "noul",
                    "instructions": "是否点名？",
                    "criteria": {
                        "true": "叫了名字",
                        "false": "没叫",
                        "other": "忽略",
                    },
                },
                "reply_value": {
                    "type": "score",
                    "instructions": "回复价值？",
                    "criteria": ["低", "中", "高"],
                },
                "tone": {
                    "type": "choice",
                    "instructions": "语气？",
                    "criteria": {"a": "轻松", "b": "严肃"},
                },
            }
        )
        self.assertIsInstance(converted["is_mentioned"], DecisionBooleanQuestion)
        self.assertEqual(
            converted["is_mentioned"].criteria, {"true": "叫了名字", "false": "没叫"}
        )
        self.assertIsInstance(converted["reply_value"], DecisionScoreQuestion)
        self.assertEqual(converted["reply_value"].criteria, ["低", "中", "高"])
        self.assertIsInstance(converted["tone"], DecisionChoiceQuestion)
        self.assertEqual(converted["tone"].criteria, {"a": "轻松", "b": "严肃"})

    def test_skips_unusable_questions(self) -> None:
        converted = to_decision_questions(
            {
                "no_instructions": {"type": "noul", "instructions": "  "},
                "bad_score": {
                    "type": "score",
                    "instructions": "x",
                    "criteria": ["only"],
                },
                "bad_choice": {"type": "choice", "instructions": "x", "criteria": {}},
                "unknown": {"type": "whatever", "instructions": "x"},
                "not_dict": "x",
            }
        )
        self.assertEqual(converted, {})

    def test_boolean_without_criteria(self) -> None:
        converted = to_decision_questions(
            {"q": {"type": "noul", "instructions": "是吗？"}}
        )
        self.assertIsNone(converted["q"].criteria)


class AnswerConversionTests(unittest.TestCase):
    def test_converts_typed_answers(self) -> None:
        payload = decision_answers_to_payload(
            {
                "is_mentioned": DecisionBooleanAnswer(probability=0.9),
                "reply_value": DecisionScoreAnswer(
                    score=2.4,
                    legend={"0": "低", "1": "中", "2": "高"},
                    probabilities={"0": 0.1, "1": 0.4, "2": 0.5},
                    confidence=0.8,
                ),
                "tone": DecisionChoiceAnswer(
                    choice="a",
                    probability=0.7,
                    probabilities={"a": 0.7, "b": 0.3},
                    confidence=0.6,
                ),
            }
        )
        self.assertEqual(payload["is_mentioned"], {"type": "noul", "noul": 0.9})
        self.assertEqual(payload["reply_value"]["type"], "score")
        self.assertAlmostEqual(payload["reply_value"]["score"], 2.4)
        self.assertEqual(payload["tone"]["choice"], "a")

    def test_ignores_unknown_answers(self) -> None:
        self.assertEqual(decision_answers_to_payload({"x": object()}), {})
        self.assertEqual(decision_answers_to_payload(None), {})


class BackendSelectionTests(unittest.IsolatedAsyncioTestCase):
    def test_backend_normalization(self) -> None:
        plugin = make_plugin({"decision_backend": " ASTRBOT "})
        self.assertEqual(plugin._decision_backend(), "astrbot")
        plugin = make_plugin({"decision_backend": "something"})
        self.assertEqual(plugin._decision_backend(), "auto")

    def test_available_decision_providers_lists_enabled_only(self) -> None:
        plugin = make_plugin()
        self.assertEqual(plugin._available_decision_providers(), ["dec_a"])

    async def test_astrbot_availability(self) -> None:
        provider = FakeDecisionProvider()
        plugin = make_plugin({"decision_provider_id": "dec_a"}, provider=provider)
        self.assertTrue(await plugin._astrbot_decision_available())

        plugin = make_plugin({"decision_provider_id": "missing"}, provider=provider)
        self.assertFalse(await plugin._astrbot_decision_available())

        plugin = make_plugin(provider=provider)
        self.assertTrue(await plugin._astrbot_decision_available())

        plugin = make_plugin()
        self.assertFalse(await plugin._astrbot_decision_available())


class DispatcherTests(unittest.IsolatedAsyncioTestCase):
    def _plugin(self, values: dict, *, available: bool) -> AttentionGatePlugin:
        plugin = make_plugin(values)
        self.legacy_calls: list = []
        self.astrbot_calls: list = []

        async def legacy(state, questions, *, timeout=None):
            self.legacy_calls.append((state, questions, timeout))
            return {"answers": {"legacy": {"type": "noul", "noul": 0.1}}}

        async def available_check():
            return available

        async def astrbot(state, questions, *, timeout=None):
            self.astrbot_calls.append((state, questions, timeout))
            if values.get("_astrbot_fail"):
                raise RuntimeError("boom")
            return {"answers": {"astrbot": {"type": "noul", "noul": 0.9}}}

        plugin._call_legacy_jev = legacy
        plugin._astrbot_decision_available = available_check
        plugin._call_astrbot_decision = astrbot
        return plugin

    async def test_legacy_backend_skips_astrbot(self) -> None:
        plugin = self._plugin({"decision_backend": "legacy"}, available=True)
        result = await plugin._call_jev({}, {})
        self.assertIn("legacy", result["answers"])
        self.assertEqual(self.astrbot_calls, [])

    async def test_astrbot_backend_requires_provider(self) -> None:
        plugin = self._plugin({"decision_backend": "astrbot"}, available=False)
        with self.assertRaises(RuntimeError):
            await plugin._call_jev({}, {})
        self.assertEqual(self.legacy_calls, [])

    async def test_auto_falls_back_when_unavailable(self) -> None:
        plugin = self._plugin({"decision_backend": "auto"}, available=False)
        result = await plugin._call_jev({}, {})
        self.assertIn("legacy", result["answers"])
        self.assertEqual(self.astrbot_calls, [])

    async def test_auto_prefers_astrbot(self) -> None:
        plugin = self._plugin({"decision_backend": "auto"}, available=True)
        result = await plugin._call_jev({}, {})
        self.assertIn("astrbot", result["answers"])
        self.assertEqual(self.legacy_calls, [])

    async def test_auto_falls_back_when_astrbot_fails(self) -> None:
        plugin = self._plugin(
            {"decision_backend": "auto", "_astrbot_fail": True}, available=True
        )
        result = await plugin._call_jev({}, {})
        self.assertIn("legacy", result["answers"])
        self.assertEqual(len(self.astrbot_calls), 1)

    async def test_astrbot_backend_does_not_fallback(self) -> None:
        plugin = self._plugin(
            {"decision_backend": "astrbot", "_astrbot_fail": True}, available=True
        )
        with self.assertRaises(RuntimeError):
            await plugin._call_jev({}, {})
        self.assertEqual(self.legacy_calls, [])


class AstrbotCallTests(unittest.IsolatedAsyncioTestCase):
    async def test_call_passes_typed_questions_and_text_state(self) -> None:
        service = FakeDecisionService(
            answers={"is_mentioned": DecisionBooleanAnswer(probability=0.75)}
        )
        plugin = make_plugin(
            {
                "decision_provider_id": "dec_a",
                "state_as_text": True,
                "jev_timeout_seconds": 3.0,
            },
            service=service,
        )
        result = await plugin._call_astrbot_decision(
            {"text": "hello"},
            {"is_mentioned": {"type": "noul", "instructions": "点名？"}},
        )
        self.assertEqual(result["answers"]["is_mentioned"]["noul"], 0.75)
        self.assertEqual(service.last_call["provider_id"], "dec_a")
        self.assertIsInstance(
            service.last_call["questions"]["is_mentioned"], DecisionBooleanQuestion
        )
        self.assertEqual(json.loads(service.last_call["state"]), {"text": "hello"})

    async def test_call_uses_default_provider_and_structured_state(self) -> None:
        service = FakeDecisionService(
            answers={"is_mentioned": DecisionBooleanAnswer(probability=0.2)}
        )
        plugin = make_plugin(
            {"decision_provider_id": "", "state_as_text": False},
            service=service,
        )
        await plugin._call_astrbot_decision(
            {"text": "hello"},
            {"is_mentioned": {"type": "noul", "instructions": "点名？"}},
        )
        self.assertIsNone(service.last_call["provider_id"])
        self.assertEqual(service.last_call["state"], {"text": "hello"})

    async def test_empty_questions_raise(self) -> None:
        plugin = make_plugin()
        with self.assertRaises(ValueError):
            await plugin._call_astrbot_decision({}, {})


class SchemaTests(unittest.TestCase):
    def test_schema_has_decision_fields(self) -> None:
        schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        backend = schema["decision_backend"]
        self.assertEqual(backend["default"], "auto")
        self.assertEqual(backend["options"], ["auto", "astrbot", "legacy"])
        self.assertEqual(schema["decision_provider_id"]["default"], "")


if __name__ == "__main__":
    unittest.main()
