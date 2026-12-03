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


class FakeOpenAIProvider(FakeDecisionProvider):
    def __init__(self) -> None:
        self.provider_config = {"type": "openai_decision", "model": "m"}


class FakeSystemOneProvider(FakeDecisionProvider):
    def __init__(self) -> None:
        self.provider_config = {
            "type": "system_one_decision",
            "api_base": "https://example.test/v1/decision/",
            "model": "demo-model",
            "key": "demo-key",
            "proxy": "",
            "custom_headers": {"X-Test": "1"},
        }
        self.base_url = "https://example.test/v1/decision"
        self.model = "demo-model"


class FakeProviderManager:
    def __init__(
        self,
        provider: object | None = None,
        *,
        configs: list[dict] | None = None,
        default_provider_id: str = "",
    ) -> None:
        self.provider = provider
        self.providers_config = (
            configs
            if configs is not None
            else [
                {"id": "dec_a", "provider_type": "decision", "enable": True},
                {"id": "dec_b", "provider_type": "decision", "enable": False},
                {"id": "chat_a", "provider_type": None, "enable": True},
            ]
        )
        self.decision_provider_insts = [provider] if provider is not None else []
        self.curr_decision_provider_inst = (
            SimpleNamespace(provider_config={"id": default_provider_id})
            if default_provider_id
            else None
        )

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


class WritableConfig(dict):
    """可写插件配置，模拟 AstrBotConfig 的保存接口。"""

    def __init__(self, values: dict | None = None) -> None:
        super().__init__(values or {})
        self.save_calls = 0

    def get(self, key, default=None):
        return dict.get(self, key, default)

    async def save_config_async(self) -> bool:
        self.save_calls += 1
        return True


def make_plugin(
    values: dict | None = None,
    *,
    config: WritableConfig | None = None,
    provider: object | None = None,
    service: FakeDecisionService | None = None,
    manager: FakeProviderManager | None = None,
) -> AttentionGatePlugin:
    plugin = object.__new__(AttentionGatePlugin)
    plugin.config = config if config is not None else FakeConfig(values or {})
    plugin.context = SimpleNamespace(
        provider_manager=manager or FakeProviderManager(provider),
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
            provider=FakeOpenAIProvider(),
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
            provider=FakeOpenAIProvider(),
            service=service,
        )
        await plugin._call_astrbot_decision(
            {"text": "hello"},
            {"is_mentioned": {"type": "noul", "instructions": "点名？"}},
        )
        self.assertIsNone(service.last_call["provider_id"])
        self.assertEqual(service.last_call["state"], {"text": "hello"})

    async def test_empty_questions_raise(self) -> None:
        plugin = make_plugin(provider=FakeOpenAIProvider())
        with self.assertRaises(ValueError):
            await plugin._call_astrbot_decision({}, {})

    async def test_systemone_provider_uses_native_request(self) -> None:
        service = FakeDecisionService(
            answers={"ignored": DecisionBooleanAnswer(probability=0.1)}
        )
        plugin = make_plugin(
            {"decision_provider_id": "dec_a", "jev_timeout_seconds": 4.0},
            provider=FakeSystemOneProvider(),
            service=service,
        )
        captured: dict = {}

        def fake_sync(state, questions, timeout, **kwargs):
            captured.update(kwargs)
            captured["timeout"] = timeout
            return {"answers": {"is_mentioned": {"type": "noul", "noul": 0.8}}}

        plugin._call_jev_sync = fake_sync
        result = await plugin._call_astrbot_decision(
            {"text": "hi"},
            {"is_mentioned": {"type": "noul", "instructions": "点名？"}},
        )
        self.assertEqual(result["answers"]["is_mentioned"]["noul"], 0.8)
        self.assertEqual(captured["endpoint"], "https://example.test/v1/decision")
        self.assertEqual(captured["model"], "demo-model")
        self.assertEqual(captured["api_key"], "demo-key")
        self.assertEqual(captured["extra_headers"], {"X-Test": "1"})
        # 不经过 DecisionService 的严格答案校验。
        self.assertEqual(service.last_call, {})

    def test_systemone_endpoint_resolution(self) -> None:
        fn = AttentionGatePlugin._systemone_endpoint
        self.assertEqual(
            fn("https://example.test/v1"), "https://example.test/v1/systemone"
        )
        self.assertEqual(
            fn("https://example.test/v1/decision/"),
            "https://example.test/v1/decision",
        )
        self.assertEqual(
            fn("https://example.test/v1/systemone"),
            "https://example.test/v1/systemone",
        )
        self.assertEqual(fn(""), "")


class DecisionUiTests(unittest.IsolatedAsyncioTestCase):
    def _plugin(
        self, values: dict | None = None, *, manager=None
    ) -> AttentionGatePlugin:
        config = WritableConfig(values or {})
        return make_plugin(
            config=config,
            manager=manager
            or FakeProviderManager(
                configs=[
                    {"id": "dec_a", "provider_type": "decision", "enable": True},
                    {"id": "dec_b", "provider_type": "decision", "enable": False},
                    {"id": "dec_a", "model": "m1", "type": "system_one_decision"},
                ]
            ),
        )

    def test_state_lists_decision_providers(self) -> None:
        manager = FakeProviderManager(
            provider=FakeDecisionProvider(),
            configs=[
                {
                    "id": "dec_a",
                    "provider_type": "decision",
                    "type": "system_one_decision",
                    "model": "m1",
                    "enable": True,
                },
                {
                    "id": "dec_b",
                    "provider_type": "decision",
                    "type": "openai_decision",
                    "model": "m2",
                    "enable": False,
                },
                {"id": "chat_a", "provider_type": None},
            ],
            default_provider_id="dec_a",
        )
        plugin = self._plugin(
            {"decision_backend": "auto", "decision_provider_id": "dec_a"},
            manager=manager,
        )
        state = plugin._decision_ui_state()
        self.assertEqual(state["backend"], "auto")
        self.assertEqual(state["provider_id"], "dec_a")
        self.assertEqual(state["default_provider_id"], "dec_a")
        self.assertEqual(
            [item["id"] for item in state["providers"]], ["dec_a", "dec_b"]
        )
        self.assertTrue(state["providers"][0]["enabled"])
        self.assertFalse(state["providers"][1]["enabled"])
        self.assertIn("endpoint", state["legacy"])

    async def test_save_updates_config_and_returns_state(self) -> None:
        plugin = self._plugin()
        result = await plugin._save_decision_ui_settings(
            {"backend": "astrbot", "provider_id": "dec_a"}
        )
        self.assertEqual(plugin.config["decision_backend"], "astrbot")
        self.assertEqual(plugin.config["decision_provider_id"], "dec_a")
        self.assertEqual(plugin.config.save_calls, 1)
        self.assertEqual(result["backend"], "astrbot")

    async def test_save_rejects_unknown_provider(self) -> None:
        plugin = self._plugin()
        with self.assertRaises(ValueError):
            await plugin._save_decision_ui_settings(
                {"backend": "astrbot", "provider_id": "missing"}
            )

    async def test_save_rejects_astrbot_without_providers(self) -> None:
        plugin = self._plugin(manager=FakeProviderManager(configs=[]))
        with self.assertRaises(ValueError):
            await plugin._save_decision_ui_settings(
                {"backend": "astrbot", "provider_id": ""}
            )

    async def test_legacy_save_does_not_require_provider(self) -> None:
        plugin = self._plugin(manager=FakeProviderManager(configs=[]))
        await plugin._save_decision_ui_settings(
            {"backend": "legacy", "provider_id": ""}
        )
        self.assertEqual(plugin.config["decision_backend"], "legacy")

    async def test_tester_uses_astrbot_path(self) -> None:
        plugin = self._plugin()
        calls: list = []

        async def available():
            return True

        async def call(state, questions, *, timeout=None):
            calls.append(questions)
            return {"answers": {"connectivity": {"type": "noul", "noul": 0.67}}}

        plugin._astrbot_decision_available = available
        plugin._call_astrbot_decision = call
        result = await plugin._test_decision_provider_ui()
        self.assertEqual(result["backend"], "astrbot")
        self.assertAlmostEqual(result["probability"], 0.67)
        self.assertEqual(len(calls), 1)

    async def test_tester_falls_back_to_legacy(self) -> None:
        plugin = self._plugin({"decision_backend": "auto"})

        async def available():
            return False

        async def legacy(state, questions, *, timeout=None):
            return {"answers": {"connectivity": {"type": "noul", "noul": 0.1}}}

        plugin._astrbot_decision_available = available
        plugin._call_legacy_jev = legacy
        result = await plugin._test_decision_provider_ui()
        self.assertEqual(result["backend"], "legacy")

    async def test_tester_astrbot_backend_without_provider_raises(self) -> None:
        plugin = self._plugin({"decision_backend": "astrbot"})

        async def available():
            return False

        plugin._astrbot_decision_available = available
        with self.assertRaises(RuntimeError):
            await plugin._test_decision_provider_ui()


class SchemaTests(unittest.TestCase):
    def test_schema_has_decision_fields(self) -> None:
        schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        backend = schema["decision_backend"]
        self.assertEqual(backend["default"], "auto")
        self.assertEqual(backend["options"], ["auto", "astrbot", "legacy"])
        self.assertEqual(schema["decision_provider_id"]["default"], "")


if __name__ == "__main__":
    unittest.main()
