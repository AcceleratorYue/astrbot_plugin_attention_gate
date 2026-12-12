"""注意力门控的纯逻辑测试。"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from astrbot.api.message_components import Plain  # noqa: E402

from main import (  # noqa: E402
    ACTIVE_CANDIDATE_EXTRA,
    DEFAULT_GROUP_TOPIC_SCHEMES,
    DEFAULT_QUESTIONS,
    POOL_EXTRA,
    VERSION,
    AttentionGatePlugin,
    cosine_similarity,
    decide_answers,
    extract_nouls,
    impulse_cue,
    normalize_group_schemes,
    normalize_interest_groups,
    normalize_interests,
    parse_topic_lines,
    profile_text,
    question_schemes_to_questions,
)


class FakeConfig:
    def __init__(self, values: dict | None = None) -> None:
        self.values = values or {}

    def get(self, key: str, default=None):
        return self.values.get(key, default)


class FakeMessage:
    def __init__(
        self, text: str = "今天摸鱼好开心", message_id: str = "123456"
    ) -> None:
        self.text = text  # type: ignore[assignment]
        self.message_id = message_id
        self.raw_message = {"message_id": message_id}


class FakeEvent:
    def __init__(
        self, text: str = "今天摸鱼好开心", message_id: str = "123456"
    ) -> None:
        self.message_str = text
        self.message_obj = FakeMessage(text, message_id)
        self.is_at_or_wake_command = False
        self.is_wake = False
        self.unified_msg_origin = "napcat:GroupMessage:123456789"
        self.session_id = "session"
        self.bot = None
        self.extras: dict[str, object] = {}
        self.requests: list[object] = []
        self._messages = [Plain(text)]

    def is_private_chat(self) -> bool:
        return False

    def is_stopped(self) -> bool:
        return False

    def get_group_id(self) -> str:
        return "123456789"

    def get_self_id(self) -> str:
        return "10000"

    def get_sender_id(self) -> str:
        return "10001"

    def get_sender_name(self) -> str:
        return "张三"

    def get_platform_id(self) -> str:
        return "napcat"

    def get_messages(self):
        return self._messages

    def get_extra(self, key: str, default=None):
        return self.extras.get(key, default)

    def set_extra(self, key: str, value) -> None:
        self.extras[key] = value

    def request_llm(self, **kwargs):
        request = {"kwargs": kwargs}
        self.requests.append(request)
        return request

    def get_result(self):
        return None


class FakeConversationManager:
    async def get_curr_conversation_id(self, umo):
        return "cid"

    async def get_conversation(self, umo, cid):
        return object()


class FakeContext:
    def __init__(self) -> None:
        self.conversation_manager = FakeConversationManager()


class HandlerTests(unittest.IsolatedAsyncioTestCase):
    async def test_act_sets_quote_target_and_request(self) -> None:
        plugin = object.__new__(AttentionGatePlugin)
        plugin.config = FakeConfig(
            {
                "enabled_groups": ["123456789"],
                "dry_run": False,
                "api_key": "test",
                "quote_target_enabled": True,
                "cooldown_seconds": 120,
                "hourly_limit": 15,
                "active_reply_settle_seconds": 0,
            }
        )
        plugin.context = FakeContext()
        plugin._states = {}
        plugin._warned_no_key = False
        plugin._data_dir = None
        plugin._ledger = lambda record: None

        async def fake_call_jev(state, questions, **kwargs):
            return {
                "answers": {
                    "is_persona_fit": {"type": "noul", "noul": 0.9},
                    "is_group_topic_fit": {"type": "noul", "noul": 0.8},
                    "is_good_moment": {"type": "noul", "noul": 0.9},
                    "is_risky": {"type": "noul", "noul": 0.1},
                    "is_continuation": {"type": "noul", "noul": 0.1},
                    "reply_value": {"type": "score", "score": 2.0},
                }
            }

        plugin._call_jev = fake_call_jev  # type: ignore[assignment]
        event = FakeEvent()
        requests = []
        async for request in plugin.on_group_message(event):
            requests.append(request)

        self.assertEqual(len(requests), 1)
        # auto 模式不强制引用：只记账目标 ID，交给模型自己选形式。
        self.assertEqual(event.get_extra("attention_proactive_target"), "123456")
        self.assertIsNone(event.get_extra("attention_quote_target"))
        self.assertTrue(event.get_extra("active_reply_triggered"))
        state = plugin._state("123456789")
        self.assertGreater(state["cooldown_until"], 0)
        self.assertEqual(len(state["dispatches"]), 1)

    async def test_direct_message_is_buffered_but_not_judged(self) -> None:
        plugin = object.__new__(AttentionGatePlugin)
        plugin.config = FakeConfig(
            {
                "enabled_groups": ["123456789"],
                "dry_run": False,
                "api_key": "test",
            }
        )
        plugin.context = FakeContext()
        plugin._states = {}
        plugin._warned_no_key = False
        plugin._data_dir = None
        plugin._ledger = lambda record: None

        calls = []

        async def fake_call_jev(state, questions, **kwargs):
            calls.append(1)
            return {"answers": {}}

        plugin._call_jev = fake_call_jev  # type: ignore[assignment]
        event = FakeEvent()
        event.is_at_or_wake_command = True
        async for _ in plugin.on_group_message(event):
            pass
        self.assertEqual(calls, [])
        self.assertEqual(len(plugin._state("123456789")["buffer"]), 1)


class DecideTests(unittest.TestCase):
    def test_persona_interest_can_act(self) -> None:
        act, reason = decide_answers(
            {
                "is_persona_fit": 0.9,
                "is_group_topic_fit": 0.1,
                "is_good_moment": 0.8,
                "is_risky": 0.1,
                "is_continuation": 0.1,
            },
            1.8,
            continuation=False,
        )
        self.assertTrue(act)
        self.assertIn("value", reason)

    def test_group_topic_can_act(self) -> None:
        act, _ = decide_answers(
            {
                "is_persona_fit": 0.1,
                "is_group_topic_fit": 0.9,
                "is_good_moment": 0.8,
                "is_risky": 0.1,
            },
            1.8,
            continuation=False,
        )
        self.assertTrue(act)

    def test_both_interests_low_passes(self) -> None:
        act, _ = decide_answers(
            {
                "is_persona_fit": 0.1,
                "is_group_topic_fit": 0.1,
                "is_good_moment": 0.9,
                "is_risky": 0.1,
            },
            2.5,
            continuation=False,
        )
        self.assertFalse(act)

    def test_risk_passes(self) -> None:
        act, reason = decide_answers(
            {
                "is_persona_fit": 0.9,
                "is_group_topic_fit": 0.9,
                "is_good_moment": 0.9,
                "is_risky": 0.8,
            },
            3.0,
            continuation=False,
        )
        self.assertFalse(act)
        self.assertIn("risk", reason)

    def test_bad_moment_passes(self) -> None:
        act, reason = decide_answers(
            {
                "is_persona_fit": 0.9,
                "is_group_topic_fit": 0.9,
                "is_good_moment": 0.1,
                "is_risky": 0.1,
            },
            3.0,
            continuation=False,
        )
        self.assertFalse(act)
        self.assertIn("moment", reason)

    def test_directed_to_other_passes_even_with_high_value(self) -> None:
        act, reason = decide_answers(
            {
                "is_mentioned": 0.9,
                "is_persona_fit": 0.9,
                "is_group_topic_fit": 0.9,
                "is_good_moment": 0.9,
                "is_risky": 0.1,
                "is_directed_elsewhere": 0.9,
                "has_reply_hook": 0.3,
            },
            2.8,
            continuation=False,
        )
        self.assertFalse(act)
        self.assertIn("directed_elsewhere", reason)

    def test_low_reply_hook_passes(self) -> None:
        act, reason = decide_answers(
            {
                "is_persona_fit": 0.9,
                "is_group_topic_fit": 0.9,
                "is_good_moment": 0.9,
                "is_risky": 0.1,
                "has_reply_hook": 0.2,
            },
            2.8,
            continuation=False,
        )
        self.assertFalse(act)
        self.assertIn("no_reply_hook", reason)

    def test_high_value_with_hook_and_no_direction_acts(self) -> None:
        act, reason = decide_answers(
            {
                "is_persona_fit": 0.9,
                "is_group_topic_fit": 0.9,
                "is_good_moment": 0.9,
                "is_risky": 0.1,
                "is_directed_elsewhere": 0.2,
                "has_reply_hook": 0.8,
            },
            2.8,
            continuation=False,
        )
        self.assertTrue(act)
        self.assertIn("value", reason)

    def test_addressed_to_bot_by_name_bypasses_directed_gate(self) -> None:
        act, reason = decide_answers(
            {
                "is_persona_fit": 0.9,
                "is_group_topic_fit": 0.9,
                "is_good_moment": 0.9,
                "is_risky": 0.1,
                "is_directed_elsewhere": 0.95,
                "has_reply_hook": 0.2,
            },
            2.8,
            continuation=False,
            addressed_to_bot=True,
        )
        self.assertTrue(act)
        self.assertIn("value", reason)

    def test_answer_seeking_passes(self) -> None:
        act, reason = decide_answers(
            {
                "is_persona_fit": 0.9,
                "is_group_topic_fit": 0.9,
                "is_good_moment": 0.9,
                "is_risky": 0.1,
                "is_directed_elsewhere": 0.2,
                "has_reply_hook": 0.9,
                "is_answer_seeking": 0.9,
            },
            2.8,
            continuation=False,
        )
        self.assertFalse(act)
        self.assertIn("answer_seeking", reason)

    def test_answer_seeking_ignored_when_named(self) -> None:
        act, reason = decide_answers(
            {
                "is_persona_fit": 0.9,
                "is_group_topic_fit": 0.9,
                "is_good_moment": 0.9,
                "is_risky": 0.1,
                "is_directed_elsewhere": 0.2,
                "has_reply_hook": 0.9,
                "is_answer_seeking": 0.9,
            },
            2.8,
            continuation=False,
            addressed_to_bot=True,
        )
        self.assertTrue(act)
        self.assertIn("value", reason)

    def test_incomplete_turn_passes(self) -> None:
        act, reason = decide_answers(
            {
                "is_persona_fit": 0.9,
                "is_group_topic_fit": 0.9,
                "is_good_moment": 0.9,
                "is_risky": 0.1,
                "is_directed_elsewhere": 0.2,
                "has_reply_hook": 0.9,
                "is_answer_seeking": 0.1,
                "is_complete_turn": 0.2,
            },
            2.8,
            continuation=False,
        )
        self.assertFalse(act)
        self.assertIn("incomplete_turn", reason)

    def test_incomplete_turn_ignored_when_named(self) -> None:
        act, reason = decide_answers(
            {
                "is_persona_fit": 0.9,
                "is_group_topic_fit": 0.9,
                "is_good_moment": 0.9,
                "is_risky": 0.1,
                "is_directed_elsewhere": 0.2,
                "has_reply_hook": 0.9,
                "is_answer_seeking": 0.1,
                "is_complete_turn": 0.2,
            },
            2.8,
            continuation=False,
            addressed_to_bot=True,
        )
        self.assertTrue(act)
        self.assertIn("value", reason)

    def test_continuation_can_act_with_lower_value(self) -> None:
        act, _ = decide_answers(
            {
                "is_persona_fit": 0.7,
                "is_group_topic_fit": 0.2,
                "is_good_moment": 0.8,
                "is_risky": 0.1,
                "is_continuation": 0.9,
            },
            1.2,
            continuation=True,
        )
        self.assertTrue(act)

    def test_mention_can_act(self) -> None:
        act, _ = decide_answers(
            {
                "is_mentioned": 0.9,
                "is_persona_fit": 0.1,
                "is_group_topic_fit": 0.1,
                "is_good_moment": 0.8,
                "is_risky": 0.1,
            },
            1.2,
            continuation=False,
        )
        self.assertTrue(act)

    def test_low_value_passes(self) -> None:
        act, _ = decide_answers(
            {
                "is_persona_fit": 0.9,
                "is_group_topic_fit": 0.9,
                "is_good_moment": 0.9,
                "is_risky": 0.1,
            },
            0.8,
            continuation=False,
        )
        self.assertFalse(act)

    def test_impulse_can_act_without_interest(self) -> None:
        act, reason = decide_answers(
            {
                "is_persona_fit": 0.1,
                "is_group_topic_fit": 0.1,
                "is_good_moment": 0.8,
                "is_risky": 0.1,
                "is_impulse": 0.9,
            },
            1.4,
            continuation=False,
        )
        self.assertTrue(act)
        self.assertIn("impulse", reason)

    def test_impulse_high_risk_passes(self) -> None:
        act, _ = decide_answers(
            {
                "is_persona_fit": 0.1,
                "is_group_topic_fit": 0.1,
                "is_good_moment": 0.9,
                "is_risky": 0.4,
                "is_impulse": 0.9,
            },
            2.0,
            continuation=False,
        )
        self.assertFalse(act)


class ParsingTests(unittest.TestCase):
    def test_cosine_similarity(self) -> None:
        self.assertAlmostEqual(cosine_similarity([1.0, 0.0], [1.0, 0.0]), 1.0)
        self.assertAlmostEqual(cosine_similarity([1.0, 0.0], [0.0, 1.0]), 0.0)
        self.assertEqual(cosine_similarity([], [1.0]), 0.0)

    def test_impulse_cue(self) -> None:
        self.assertTrue(impulse_cue("哈哈哈哈这什么鬼"))
        self.assertTrue(impulse_cue("这也太离谱了吧？"))
        self.assertFalse(impulse_cue("今天开会讨论一下项目进度"))

    def test_normalize_interests(self) -> None:
        result = normalize_interests(
            [{"name": "游戏", "weight": "80", "keywords": ["MC", ""]}]
        )
        self.assertEqual(result[0]["name"], "游戏")
        self.assertEqual(result[0]["weight"], 80.0)
        self.assertEqual(result[0]["keywords"], ["MC"])
        self.assertIn("游戏", profile_text(result))

    def test_extract_nouls_and_score(self) -> None:
        nouls, score = extract_nouls(
            {
                "is_persona_fit": {"type": "noul", "noul": 0.7},
                "reply_value": {"type": "score", "score": 2},
                "ignore": {"type": "other"},
            }
        )
        self.assertEqual(nouls["is_persona_fit"], 0.7)
        self.assertEqual(score, 2.0)

    def test_interest_group_template_parsing(self) -> None:
        result = normalize_interest_groups(
            [
                {
                    "name": "鲸鱼",
                    "enabled": True,
                    "weight": 90,
                    "keywords": ["鲸", "摸鱼"],
                    "aliases": "鲸鱼=大肥鱼,小肥鱼",
                },
                {"name": "关闭方向", "enabled": False, "keywords": ["x"]},
            ]
        )
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["aliases"]["鲸鱼"], ["大肥鱼", "小肥鱼"])

    def test_passive_interest_flag(self) -> None:
        result = normalize_interest_groups(
            [
                {
                    "name": "解题",
                    "enabled": True,
                    "keywords": ["题"],
                    "proactive": False,
                },
                {"name": "鲸鱼", "enabled": True, "keywords": ["鲸"]},
            ]
        )
        self.assertFalse(result[0]["proactive"])
        self.assertTrue(result[1]["proactive"])

    def test_passive_topic_flag(self) -> None:
        topics = parse_topic_lines(["游戏|85|MC,开黑", "群友日常|45|今天,上班|被动"])
        self.assertTrue(topics[0]["proactive"])
        self.assertFalse(topics[1]["proactive"])

    def test_group_topic_scheme_parsing(self) -> None:
        schemes = normalize_group_schemes(
            [
                {
                    "group_id": "123456789",
                    "enabled": True,
                    "topics": ["游戏|85|游戏,MC", "AI|75|模型,token"],
                }
            ]
        )
        topics = schemes["123456789"]["topics"]
        self.assertEqual(topics[0]["name"], "游戏")
        self.assertEqual(topics[1]["keywords"], ["模型", "token"])

    def test_topic_lines_ignore_bad_lines(self) -> None:
        topics = parse_topic_lines(["游戏|80|MC", "bad line", "# comment"])
        self.assertEqual(len(topics), 1)

    def test_question_template_parsing(self) -> None:
        questions = question_schemes_to_questions(
            [
                {
                    "id": "is_impulse",
                    "enabled": True,
                    "type": "noul",
                    "instructions": "是否想接？",
                    "true_criteria": "想",
                    "false_criteria": "不想",
                },
                {
                    "id": "reply_value",
                    "enabled": True,
                    "type": "score",
                    "instructions": "价值",
                    "score_levels": ["低", "中", "高"],
                },
            ]
        )
        self.assertEqual(questions["is_impulse"]["criteria"]["true"], "想")
        self.assertEqual(questions["reply_value"]["criteria"], ["低", "中", "高"])

    def test_questions_have_two_interest_layers(self) -> None:
        self.assertIn("is_persona_fit", DEFAULT_QUESTIONS)
        self.assertIn("is_group_topic_fit", DEFAULT_QUESTIONS)
        self.assertIn("is_impulse", DEFAULT_QUESTIONS)
        # 内置默认值不包含任何个人群号或话题模板，部署者按需配置。
        self.assertEqual(DEFAULT_GROUP_TOPIC_SCHEMES, [])


class EndpointTests(unittest.TestCase):
    def _endpoint(self, value: str) -> str:
        plugin = object.__new__(AttentionGatePlugin)
        plugin.config = FakeConfig({"jev_provider_url": value})
        return plugin._endpoint_url()

    def test_root_url_adds_systemone(self) -> None:
        self.assertEqual(
            self._endpoint("http://127.0.0.1:8080"),
            "http://127.0.0.1:8080/v1/systemone",
        )

    def test_v1_url_adds_systemone(self) -> None:
        self.assertEqual(
            self._endpoint("http://127.0.0.1:8080/v1"),
            "http://127.0.0.1:8080/v1/systemone",
        )

    def test_full_systemone_url_is_kept(self) -> None:
        url = "http://127.0.0.1:8080/v1/systemone"
        self.assertEqual(self._endpoint(url), url)

    def test_full_decision_url_is_kept(self) -> None:
        url = "http://127.0.0.1:8080/v1/decision"
        self.assertEqual(self._endpoint(url), url)


class ActiveCandidateCooldownTests(unittest.IsolatedAsyncioTestCase):
    def _plugin(
        self, cooldown_prev: float = 5.0
    ) -> tuple[AttentionGatePlugin, object, dict]:
        plugin = object.__new__(AttentionGatePlugin)
        plugin.config = FakeConfig({"cooldown_seconds": 120})
        plugin._states = {}
        plugin._data_dir = None
        plugin._ledger = lambda record: None
        event = FakeEvent()
        event.set_extra(
            ACTIVE_CANDIDATE_EXTRA,
            {
                "group_id": "123456789",
                "message_id": "123456",
                "cooldown_prev": cooldown_prev,
            },
        )
        state = plugin._state("123456789")
        state["cooldown_until"] = 999.0
        return plugin, event, state

    async def test_restore_is_idempotent(self) -> None:
        plugin, event, state = self._plugin()
        plugin._restore_active_candidate_cooldown(event)
        self.assertEqual(state["cooldown_until"], 5.0)
        state["cooldown_until"] = 123.0
        plugin._restore_active_candidate_cooldown(event)
        self.assertEqual(state["cooldown_until"], 123.0)

    async def test_plain_event_restore_is_noop(self) -> None:
        plugin = object.__new__(AttentionGatePlugin)
        plugin.config = FakeConfig({})
        plugin._states = {}
        plugin._ledger = lambda record: None
        state = plugin._state("123456789")
        state["cooldown_until"] = 100.0
        event = FakeEvent()
        plugin._restore_active_candidate_cooldown(event)
        self.assertEqual(state["cooldown_until"], 100.0)

    async def test_candidate_pending_timeout_restores_previous_cooldown(self) -> None:
        plugin = object.__new__(AttentionGatePlugin)
        plugin.config = FakeConfig({"send_gate_candidate_pending_timeout_seconds": 10})
        plugin._states = {}
        plugin._ledger = lambda record: None
        state = plugin._state("123456789")
        state["cooldown_until"] = 999.0
        state["active_candidate_pending"] = {
            "id": "p1",
            "at": 100.0,
            "prev": 5.0,
            "reserved_until": 999.0,
        }
        plugin._expire_candidate_pending(state, 1000.0)
        self.assertEqual(state["cooldown_until"], 5.0)
        self.assertIsNone(state["active_candidate_pending"])

    async def test_restore_does_not_clobber_newer_dispatch(self) -> None:
        plugin, event, state = self._plugin()
        payload = event.get_extra(ACTIVE_CANDIDATE_EXTRA)
        payload["cooldown_reserved_until"] = 999.0
        payload["cooldown_prev"] = 5.0
        event.set_extra(ACTIVE_CANDIDATE_EXTRA, payload)
        state["cooldown_until"] = 1234.0
        plugin._restore_active_candidate_cooldown(event)
        self.assertEqual(state["cooldown_until"], 1234.0)

    async def test_cancelled_judge_restores_cooldown(self) -> None:
        plugin, event, state = self._plugin(cooldown_prev=7.0)
        target = {"message_id": "123456", "sender_id": "10001", "content": "x"}
        plugin._find_buffer_record = lambda group_id, message_id: target  # type: ignore[assignment]
        plugin._judge = lambda *args, **kwargs: _raise_cancelled()  # type: ignore[assignment]
        with self.assertRaises(asyncio.CancelledError):
            await plugin._send_gate_active_judge(
                event, SimpleNamespace(prompt="x"), object()
            )
        self.assertEqual(state["cooldown_until"], 7.0)


async def _raise_cancelled():
    raise asyncio.CancelledError


class JevRequestTests(unittest.TestCase):
    def test_no_key_omits_authorization_and_uses_configured_model(self) -> None:
        import urllib.request
        from unittest.mock import patch

        plugin = object.__new__(AttentionGatePlugin)
        plugin.config = FakeConfig(
            {
                "jev_provider_url": "http://127.0.0.1:8080",
                "model": "NeoHorse-Jev-4B",
                "api_key": "",
            }
        )
        captured = {}

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return b'{"answers": {}}'

        def fake_urlopen(request, timeout=0):
            captured["url"] = request.full_url
            captured["headers"] = dict(request.header_items())
            captured["body"] = request.data
            return Response()

        with patch.object(urllib.request, "urlopen", fake_urlopen):
            plugin._call_jev_sync({"state": "x"}, {"q": {"type": "noul"}})

        self.assertEqual(captured["url"], "http://127.0.0.1:8080/v1/systemone")
        self.assertNotIn("Authorization", captured["headers"])
        self.assertEqual(
            captured["headers"].get("User-agent"),
            f"astrbot-plugin-attention-gate/{VERSION}",
        )
        self.assertIn(b"NeoHorse-Jev-4B", captured["body"])
        payload = json.loads(captured["body"].decode("utf-8"))
        self.assertIsInstance(payload["state"], str)


class JevTimeoutTests(unittest.IsolatedAsyncioTestCase):
    async def test_send_gate_budget_clamps_configured_timeout(self) -> None:
        plugin = object.__new__(AttentionGatePlugin)
        plugin.config = FakeConfig({"jev_timeout_seconds": 25.0})
        captured = {}

        def fake_sync(state, questions, timeout=30.0):
            captured["timeout"] = timeout
            return {"answers": {}}

        plugin._call_jev_sync = fake_sync  # type: ignore[assignment]
        await plugin._call_jev({}, {}, timeout=1.5)
        self.assertGreater(captured["timeout"], 0)
        self.assertLessEqual(captured["timeout"], 1.5)
        # 默认 25 秒不能让发送窗口里的请求一直占到最后。
        self.assertLess(captured["timeout"], 25.0)


class PrefilterTests(unittest.IsolatedAsyncioTestCase):
    def _plugin(self) -> AttentionGatePlugin:
        plugin = object.__new__(AttentionGatePlugin)
        plugin.config = FakeConfig(
            {
                "prefilter_enabled": True,
                "embedding_threshold": 0.42,
                "embedding_low_threshold": 0.30,
                "impulse_enabled": True,
                "global_interests": [
                    {
                        "name": "测试兴趣",
                        "weight": 50,
                        "keywords": ["alpha"],
                        "proactive": True,
                    }
                ],
            }
        )
        plugin._msg_embedding_cache = {}
        plugin._profile_embedding_cache = {}
        return plugin

    async def test_embedding_low_skips_plain_chat(self) -> None:
        plugin = self._plugin()

        async def fake_msg(text):
            return [1.0, 0.0]

        async def fake_profiles(group_id, docs):
            return [[0.0, 1.0]]

        plugin._get_message_embedding = fake_msg  # type: ignore[assignment]
        plugin._get_profile_embeddings = fake_profiles  # type: ignore[assignment]
        ok, reason = await plugin._prefilter(
            "123456789",
            {"content": "zzzzz", "sender_name": "张三"},
        )
        self.assertFalse(ok)
        self.assertIn("prefilter_low", reason)

    async def test_embedding_high_passes(self) -> None:
        plugin = self._plugin()

        async def fake_msg(text):
            return [1.0, 0.0]

        async def fake_profiles(group_id, docs):
            return [[1.0, 0.0]]

        plugin._get_message_embedding = fake_msg  # type: ignore[assignment]
        plugin._get_profile_embeddings = fake_profiles  # type: ignore[assignment]
        ok, reason = await plugin._prefilter(
            "123456789",
            {"content": "zzzzz", "sender_name": "张三"},
        )
        self.assertTrue(ok)
        self.assertIn("embedding_high", reason)

    async def test_impulse_cue_bypasses_low_match(self) -> None:
        plugin = self._plugin()

        async def fake_msg(text):
            return [1.0, 0.0]

        async def fake_profiles(group_id, docs):
            return [[0.0, 1.0]]

        plugin._get_message_embedding = fake_msg  # type: ignore[assignment]
        plugin._get_profile_embeddings = fake_profiles  # type: ignore[assignment]
        ok, reason = await plugin._prefilter(
            "123456789",
            {"content": "zzzzz？？哈哈", "sender_name": "张三"},
        )
        self.assertTrue(ok)
        self.assertIn("impulse_cue_bypass", reason)

    async def test_profile_embedding_splits_batches(self) -> None:
        plugin = self._plugin()
        plugin.config = FakeConfig({"embedding_batch_size": 10})
        calls = []

        class Provider:
            async def get_embeddings(self, docs):
                calls.append(len(docs))
                return [[1.0, 0.0] for _ in docs]

        plugin._embedding_provider = lambda: Provider()  # type: ignore[assignment]
        docs = [f"doc{i}" for i in range(12)]
        vectors = await plugin._get_profile_embeddings("g", docs)
        self.assertIsNotNone(vectors)
        self.assertEqual(calls, [10, 2])
        self.assertEqual(len(vectors), 12)


class ProviderSelectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_forces_main_chat_provider(self) -> None:
        plugin = object.__new__(AttentionGatePlugin)
        plugin.config = FakeConfig({"use_main_chat_provider": True})

        class FakeContext:
            async def get_current_chat_provider_id(self, umo):
                return "main/model"

        class FakeEvent:
            unified_msg_origin = "napcat:GroupMessage:123456789"

            def __init__(self):
                self.extras = {}

            def set_extra(self, key, value):
                self.extras[key] = value

        plugin.context = FakeContext()
        event = FakeEvent()
        provider_id = await plugin._force_main_chat_provider(event)
        self.assertEqual(provider_id, "main/model")
        self.assertEqual(event.extras["selected_provider"], "main/model")


class PresenceTests(unittest.TestCase):
    """@ / 引用要按「裸@单人 / 裸@多人 / 引用」分开，不能一概而论。"""

    E = "10000"  # bot 自己

    def _event(self, comps):
        event = FakeEvent()
        event._messages = comps
        return event

    def _comp(self, kind, qq="20000"):
        from astrbot.api.message_components import At, Plain, Reply

        if kind == "at":
            return At(qq=qq)
        if kind == "reply":
            return Reply(id="1", chain=[], sender_id=qq)
        return Plain("x")

    def test_classification(self) -> None:
        from main import AttentionGatePlugin

        cases = {
            "direct_bot": ([self._comp("at", self.E)], "direct_bot"),
            "quote_to_bot": ([self._comp("reply", self.E)], "direct_bot"),
            "at_one": ([self._comp("at")], "at_one"),
            "at_many": ([self._comp("at"), self._comp("at", "20001")], "at_many"),
            "quote_bare": ([self._comp("reply")], "quote_bare"),
            "quote_same": ([self._comp("reply"), self._comp("at")], "quote_same"),
            "quote_mixed_other": (
                [self._comp("reply"), self._comp("at", "20009")],
                "quote_mixed",
            ),
            "quote_mixed_extra": (
                [self._comp("reply"), self._comp("at"), self._comp("at", "20001")],
                "quote_mixed",
            ),
            "none": ([self._comp("plain")], "none"),
        }
        for name, (comps, expect) in cases.items():
            got = AttentionGatePlugin._presence(self._event(comps), self.E)
            self.assertEqual(got["kind"], expect, name)

    def test_quote_same_is_weak_directed(self) -> None:
        """引用 + @ 同一个人只是弱指定，不是裸 @。"""

        from main import AttentionGatePlugin

        got = AttentionGatePlugin._presence(
            self._event([self._comp("reply"), self._comp("at")]), self.E
        )
        self.assertTrue(got["weak_directed"])
        self.assertEqual(got["quoted_id"], "20000")

    def test_quote_mixed_is_not_weak(self) -> None:
        from main import AttentionGatePlugin

        got = AttentionGatePlugin._presence(
            self._event([self._comp("reply"), self._comp("at", "20009")]), self.E
        )
        self.assertFalse(got["weak_directed"])
        self.assertEqual(got["kind"], "quote_mixed")

    def test_at_count(self) -> None:
        from main import AttentionGatePlugin

        got = AttentionGatePlugin._presence(
            self._event([self._comp("at"), self._comp("at", "20001")]), self.E
        )
        self.assertEqual(got["at_others"], 2)

    def test_skip_only_single_bare_at(self) -> None:
        plugin = object.__new__(AttentionGatePlugin)
        plugin.config = FakeConfig({"skip_directed_messages": True})
        self.assertTrue(plugin._should_skip_presence({"kind": "at_one"}))
        for kind in (
            "at_many",
            "quote_same",
            "quote_mixed",
            "quote_bare",
            "none",
            "direct_bot",
        ):
            self.assertFalse(plugin._should_skip_presence({"kind": kind}), kind)

    def test_master_switch_and_single_switch(self) -> None:
        plugin = object.__new__(AttentionGatePlugin)
        plugin.config = FakeConfig({"skip_directed_messages": False})
        self.assertFalse(plugin._should_skip_presence({"kind": "at_one"}))

        plugin.config = FakeConfig(
            {"skip_directed_messages": True, "skip_single_at_messages": False}
        )
        self.assertFalse(plugin._should_skip_presence({"kind": "at_one"}))

    def test_state_carries_presence_facts(self) -> None:
        plugin = object.__new__(AttentionGatePlugin)
        plugin.config = FakeConfig({"context_window": 5})
        plugin._states = {}
        target = {
            "message_id": "123",
            "sender_name": "张三",
            "content": "测试",
            "presence": {"kind": "at_many", "at_others": 3, "quoted_other": False},
        }
        state = plugin._build_state(FakeEvent(), "g", {"buffer": []}, target)
        self.assertEqual(state["presence"]["kind"], "at_many")
        self.assertEqual(state["presence"]["at_other_count"], 3)
        self.assertIn("发起话题", state["presence"]["hint"])

    def test_state_hints_for_quote_variants(self) -> None:
        from main import AttentionGatePlugin

        cases = {
            "quote_same": "弱指定",
            "quote_mixed": "发问或讨论",
            "quote_bare": "泛回复",
        }
        for kind, needle in cases.items():
            view = AttentionGatePlugin._presence_view(
                {"sender_id": "20000", "presence": {"kind": kind}}, "g"
            )
            self.assertIn(needle, view["hint"], kind)


class CandidatePoolTests(unittest.IsolatedAsyncioTestCase):
    """候选池灰测：只记录、不派发。"""

    def _plugin(self, values: dict) -> AttentionGatePlugin:
        plugin = object.__new__(AttentionGatePlugin)
        plugin.config = FakeConfig({"enable": True, **values})
        plugin._states = {}
        plugin._data_dir = None
        return plugin

    def test_off_mode_collects_nothing(self) -> None:
        plugin = self._plugin({"candidate_pool_mode": "off"})
        state = plugin._state("g")
        plugin._candidate_pool_observe(state, {"message_id": "1", "content": "x"}, "g")
        self.assertIsNone(state.get("candidate_pool"))

    def test_shadow_mode_collects(self) -> None:
        plugin = self._plugin({"candidate_pool_mode": "shadow"})
        state = plugin._state("g")
        plugin._candidate_pool_observe(
            state, {"message_id": "1", "content": "今天好累"}, "g"
        )
        self.assertIsInstance(state.get("candidate_pool"), dict)
        self.assertEqual(len(state["candidate_pool"]["items"]), 1)

    def test_score_prefers_keyword_and_bot_name(self) -> None:
        plugin = self._plugin({})
        plain, _ = plugin._pool_score({"content": "嗯"}, "g")
        impulse, sig = plugin._pool_score({"content": "笑死我了哈哈"}, "g")
        self.assertIn("impulse", sig)
        self.assertGreater(impulse, plain)

    def test_score_quote_variants(self) -> None:
        plugin = self._plugin({})
        same, _ = plugin._pool_score(
            {"content": "对", "presence": {"kind": "quote_same"}}, "g"
        )
        mixed, _ = plugin._pool_score(
            {"content": "对", "presence": {"kind": "quote_mixed"}}, "g"
        )
        self.assertGreater(same, 0)
        self.assertGreater(mixed, 0)

    def test_window_cap(self) -> None:
        plugin = self._plugin(
            {"candidate_pool_mode": "shadow", "candidate_pool_max": 2}
        )
        state = plugin._state("g")
        for i in range(5):
            plugin._candidate_pool_observe(
                state, {"message_id": str(i), "content": "x"}, "g"
            )
        self.assertLessEqual(len(state["candidate_pool"]["items"]), 2)

    async def test_finalize_writes_ranked_choice(self) -> None:
        plugin = self._plugin(
            {"candidate_pool_mode": "shadow", "candidate_pool_window_seconds": 0.01}
        )
        state = plugin._state("g")
        plugin._candidate_pool_observe(
            state, {"message_id": "a", "content": "嗯", "sender_name": "甲"}, "g"
        )
        plugin._candidate_pool_observe(
            state,
            {
                "message_id": "b",
                "content": "笑死我了哈哈哈哈哈",
                "sender_name": "乙",
                "presence": {"kind": "quote_same"},
            },
            "g",
        )
        pool = state["candidate_pool"]
        task = pool.get("task")
        self.assertIsNotNone(task)
        await task
        self.assertIsNone(state.get("candidate_pool"))

    async def test_enforce_only_winner_proceeds(self) -> None:
        """enforce：同一窗口里只有池选 top1 继续走预筛，其余直接静默。"""

        plugin = object.__new__(AttentionGatePlugin)
        plugin.config = FakeConfig(
            {
                "enabled_groups": ["123456789"],
                "dry_run": False,
                "api_key": "test",
                "cooldown_seconds": 0,
                "hourly_limit": 15,
                "active_reply_settle_seconds": 0,
                "candidate_pool_mode": "enforce",
                "candidate_pool_groups": ["123456789"],
                "candidate_pool_window_seconds": 2.0,
            }
        )
        plugin.context = FakeContext()
        plugin._states = {}
        plugin._warned_no_key = False
        plugin._data_dir = None
        plugin._ledger = lambda record: None

        seen: list[str] = []

        async def fake_prefilter(group_id, record):
            seen.append(str(record.get("message_id")))
            return False, "prefilter_low(test)"

        plugin._prefilter = fake_prefilter  # type: ignore[assignment]

        async def run(message_id: str, text: str, sender: str) -> None:
            event = FakeEvent(text=text, message_id=message_id)
            event.get_sender_id = lambda: sender  # type: ignore[method-assign]
            async for _ in plugin.on_group_message(event):
                pass

        # 三个不同发送者：低分先到、高分后到；窗口内只应放行高分那条。
        # 用不同发送者是为了避免触发同发送者合并。
        await asyncio.gather(
            run("100", "嗯", "u1"),
            run("101", "笑死我了哈哈哈哈哈哈哈哈哈哈哈哈", "u2"),
            run("102", "哦", "u3"),
        )
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0], "101")

    async def test_enforce_winner_is_highest_score(self) -> None:
        plugin = object.__new__(AttentionGatePlugin)
        plugin.config = FakeConfig(
            {
                "candidate_pool_mode": "enforce",
                "candidate_pool_groups": ["g"],
                "candidate_pool_window_seconds": 0.05,
            }
        )
        plugin._states = {}
        plugin._data_dir = None
        state = plugin._state("g")
        low = plugin._candidate_pool_observe(
            state, {"message_id": "a", "content": "嗯"}, "g"
        )
        high = plugin._candidate_pool_observe(
            state, {"message_id": "b", "content": "笑死我了哈哈哈哈哈哈哈哈"}, "g"
        )
        self.assertIsNotNone(low)
        self.assertIsNotNone(high)
        pool = state["candidate_pool"]
        task = pool["task"]
        await asyncio.wait_for(task, timeout=5)
        self.assertTrue(high["chosen"])
        self.assertFalse(low["chosen"])

    def test_override_guard_rejects_marginal(self) -> None:
        """分差不到阈值且无强信号时，保留先到那条。"""

        plugin = self._plugin({})
        first = {"message_id": "a", "score": 0.30, "signals": ["len9"]}
        top = {"message_id": "b", "score": 0.35, "signals": ["len4", "media"]}
        override, reason = plugin._pool_override(first, top)
        self.assertFalse(override)
        self.assertIn("marginal", reason)

    def test_override_guard_allows_margin(self) -> None:
        plugin = self._plugin({})
        first = {"message_id": "a", "score": 0.1, "signals": ["len1"]}
        top = {"message_id": "b", "score": 1.2, "signals": ["len36"]}
        override, reason = plugin._pool_override(first, top)
        self.assertTrue(override)
        self.assertIn("margin", reason)

    def test_override_guard_allows_strong_signal(self) -> None:
        plugin = self._plugin({})
        first = {"message_id": "a", "score": 0.2, "signals": ["len10"]}
        top = {"message_id": "b", "score": 0.25, "signals": ["quote_same", "len8"]}
        override, reason = plugin._pool_override(first, top)
        self.assertTrue(override)
        self.assertEqual(reason, "strong_signal")

    def test_override_guard_keeps_first_when_top_has_no_strong(self) -> None:
        plugin = self._plugin({})
        first = {"message_id": "a", "score": 0.2, "signals": ["keyword"]}
        top = {"message_id": "b", "score": 0.3, "signals": ["len20"]}
        override, _ = plugin._pool_override(first, top)
        self.assertFalse(override)

    def test_override_guard_never_overrides_self(self) -> None:
        plugin = self._plugin({})
        first = {"message_id": "a", "score": 1.0, "signals": ["keyword"]}
        override, reason = plugin._pool_override(first, first)
        self.assertFalse(override)
        self.assertEqual(reason, "same")

    async def test_finalize_applies_guard(self) -> None:
        """窗口内分差很小且无强信号时，实际放行的是先到那条。"""

        plugin = self._plugin(
            {
                "candidate_pool_mode": "enforce",
                "candidate_pool_groups": ["g"],
                "candidate_pool_window_seconds": 0.05,
            }
        )
        state = plugin._state("g")
        low = plugin._candidate_pool_observe(
            state, {"message_id": "a", "content": "嗯嗯"}, "g"
        )
        high = plugin._candidate_pool_observe(
            state, {"message_id": "b", "content": "哦哦哦"}, "g"
        )
        pool = state["candidate_pool"]
        await asyncio.wait_for(pool["task"], timeout=5)
        # 两条都是普通短句：先到的那条应当被保留。
        self.assertTrue(low["chosen"])
        self.assertFalse(high["chosen"])

    async def test_timeout_only_first_fails_open(self) -> None:
        """结算没唤醒时，只有先到的那条放行，其余丢弃。"""

        plugin = self._plugin(
            {"candidate_pool_mode": "enforce", "candidate_pool_groups": ["g"]}
        )
        state = plugin._state("g")
        first = plugin._candidate_pool_observe(
            state, {"message_id": "a", "content": "嗯"}, "g"
        )
        second = plugin._candidate_pool_observe(
            state, {"message_id": "b", "content": "哦"}, "g"
        )
        # 取消结算任务，模拟结算失败。
        state["candidate_pool"]["task"].cancel()
        self.assertTrue(await plugin._candidate_pool_wait(first, 0.01))
        self.assertFalse(await plugin._candidate_pool_wait(second, 0.01))
        self.assertTrue(second.get("fallback"))

    async def test_finalize_exception_falls_back_to_first(self) -> None:
        plugin = self._plugin(
            {
                "candidate_pool_mode": "enforce",
                "candidate_pool_groups": ["g"],
                "candidate_pool_window_seconds": 0.01,
            }
        )
        state = plugin._state("g")
        first = plugin._candidate_pool_observe(
            state, {"message_id": "a", "content": "嗯"}, "g"
        )
        second = plugin._candidate_pool_observe(
            state, {"message_id": "b", "content": "哦"}, "g"
        )
        plugin._pool_override = lambda *a, **k: (_ for _ in ()).throw(  # type: ignore[assignment]
            RuntimeError("boom")
        )
        task = state["candidate_pool"]["task"]
        await asyncio.wait_for(task, timeout=5)
        self.assertTrue(first.get("chosen"))
        self.assertFalse(second.get("chosen"))
        self.assertTrue(first["event"].is_set())
        self.assertTrue(second["event"].is_set())

    def test_pool_fields_in_ledger(self) -> None:
        plugin = self._plugin({})
        event = FakeEvent()
        event.set_extra(
            POOL_EXTRA, {"pool_id": "p1", "chosen": "m2", "fallback": False}
        )
        self.assertEqual(
            plugin._pool_ledger_fields(event),
            {"pool_id": "p1", "pool_choice_id": "m2", "pool_fallback": False},
        )
        self.assertIsNone(plugin._pool_info(SimpleNamespace()))

    def test_trim_compresses_persona_before_dropping_conversation(self) -> None:
        """体积超限时先压人格，不应先丢对话。"""

        plugin = self._plugin({})
        state = {
            "bot_persona": "人" * 3000,
            "recent_conversation": ["消息一", "消息二", "消息三"],
            "target_message": {"content": "目标"},
        }
        fitted = plugin._fit_jev_state(state, max_chars=1500)
        self.assertLessEqual(len(fitted["bot_persona"]), 1200)
        self.assertEqual(len(fitted["recent_conversation"]), 3)

    def test_trim_protects_target_and_turn(self) -> None:
        plugin = self._plugin({})
        state = {
            "bot_persona": "人" * 3000,
            "recent_conversation": ["长" * 300 for _ in range(20)],
            "recent_unanswered": [{"content": "长" * 200} for _ in range(6)],
            "target_message": {
                "content": "目标内容" * 60,
                "turn": [{"content": "长" * 300} for _ in range(6)],
                "wait_batch": [{"content": "长" * 200} for _ in range(10)],
            },
        }
        fitted = plugin._fit_jev_state(state, max_chars=2000)
        target = fitted["target_message"]
        self.assertTrue(target.get("content"))
        self.assertGreaterEqual(len(target.get("turn") or []), 2)
        self.assertLessEqual(plugin._jev_state_size(fitted), 2000)

    def test_same_sender_consecutive_messages_merge(self) -> None:
        """同一个人连续发两句，应合并成一个候选并合并评分文本。"""

        plugin = self._plugin(
            {"candidate_pool_mode": "shadow", "candidate_pool_merge_seconds": 6.0}
        )
        state = plugin._state("g")
        first = plugin._candidate_pool_observe(
            state, {"message_id": "a", "sender_id": "u1", "content": "前半句"}, "g"
        )
        second = plugin._candidate_pool_observe(
            state, {"message_id": "b", "sender_id": "u1", "content": "后半句"}, "g"
        )
        self.assertEqual(len(state["candidate_pool"]["items"]), 1)
        self.assertTrue(first.get("superseded"))
        self.assertEqual(second["merged_count"], 2)
        self.assertIn("前半句", second["text"])
        self.assertIn("后半句", second["text"])
        self.assertTrue(second["first_arrival"])

    def test_merge_does_not_cross_senders(self) -> None:
        plugin = self._plugin(
            {"candidate_pool_mode": "shadow", "candidate_pool_merge_seconds": 6.0}
        )
        state = plugin._state("g")
        plugin._candidate_pool_observe(
            state, {"message_id": "a", "sender_id": "u1", "content": "甲"}, "g"
        )
        plugin._candidate_pool_observe(
            state, {"message_id": "b", "sender_id": "u2", "content": "乙"}, "g"
        )
        self.assertEqual(len(state["candidate_pool"]["items"]), 2)

    def test_merge_disabled_keeps_separate(self) -> None:
        plugin = self._plugin(
            {"candidate_pool_mode": "shadow", "candidate_pool_merge_seconds": 0}
        )
        state = plugin._state("g")
        plugin._candidate_pool_observe(
            state, {"message_id": "a", "sender_id": "u1", "content": "甲"}, "g"
        )
        plugin._candidate_pool_observe(
            state, {"message_id": "b", "sender_id": "u1", "content": "乙"}, "g"
        )
        self.assertEqual(len(state["candidate_pool"]["items"]), 2)

    def test_merged_candidate_scores_combined_text(self) -> None:
        """合并后用整段文字评分，长句应比单句分高。"""

        plugin = self._plugin(
            {"candidate_pool_mode": "shadow", "candidate_pool_merge_seconds": 6.0}
        )
        state = plugin._state("g")
        plugin._candidate_pool_observe(
            state, {"message_id": "a", "sender_id": "u1", "content": "嗯"}, "g"
        )
        merged = plugin._candidate_pool_observe(
            state,
            {
                "message_id": "b",
                "sender_id": "u1",
                "content": "笑死我了哈哈哈哈哈哈哈哈",
            },
            "g",
        )
        solo = plugin._pool_score({"content": "嗯"}, "g")
        self.assertGreater(merged["score"], solo[0])

    async def test_superseded_handler_is_woken_and_not_chosen(self) -> None:
        plugin = self._plugin(
            {
                "candidate_pool_mode": "enforce",
                "candidate_pool_groups": ["g"],
                "candidate_pool_window_seconds": 0.05,
                "candidate_pool_merge_seconds": 6.0,
            }
        )
        state = plugin._state("g")
        first = plugin._candidate_pool_observe(
            state, {"message_id": "a", "sender_id": "u1", "content": "前半句"}, "g"
        )
        second = plugin._candidate_pool_observe(
            state, {"message_id": "b", "sender_id": "u1", "content": "后半句"}, "g"
        )
        task = state["candidate_pool"]["task"]
        await asyncio.wait_for(task, timeout=5)
        self.assertFalse(await plugin._candidate_pool_wait(first, 0.05))
        self.assertTrue(await plugin._candidate_pool_wait(second, 0.05))

    async def test_message_flow_collects_candidate(self) -> None:
        """线上入口确实会喂候选池：on_group_message 跑一遍后池里有这条。"""

        plugin = object.__new__(AttentionGatePlugin)
        plugin.config = FakeConfig(
            {
                "enabled_groups": ["123456789"],
                "dry_run": False,
                "api_key": "test",
                "cooldown_seconds": 0,
                "hourly_limit": 15,
                "active_reply_settle_seconds": 0,
                "candidate_pool_mode": "shadow",
                "candidate_pool_window_seconds": 5.0,
            }
        )
        plugin.context = FakeContext()
        plugin._states = {}
        plugin._warned_no_key = False
        plugin._data_dir = None
        plugin._ledger = lambda record: None

        async def fake_prefilter(group_id, record):
            return False, "prefilter_low(test)"

        plugin._prefilter = fake_prefilter  # type: ignore[assignment]
        event = FakeEvent()
        async for _ in plugin.on_group_message(event):
            pass
        pool = plugin._state("123456789").get("candidate_pool")
        self.assertIsInstance(pool, dict)
        self.assertEqual(len(pool["items"]), 1)
        task = pool.get("task")
        if task is not None and not task.done():
            task.cancel()

    async def test_finalize_never_touches_cooldown(self) -> None:
        plugin = self._plugin(
            {"candidate_pool_mode": "shadow", "candidate_pool_window_seconds": 0.01}
        )
        state = plugin._state("g")
        plugin._candidate_pool_observe(state, {"message_id": "a", "content": "嗯"}, "g")
        await state["candidate_pool"]["task"]
        self.assertEqual(state.get("cooldown_until", 0.0), 0.0)


class PromptTests(unittest.TestCase):
    def test_auto_prompt_lets_model_choose_form(self) -> None:
        plugin = object.__new__(AttentionGatePlugin)
        plugin.config = FakeConfig({"prompt_context_mode": "full", "context_window": 5})
        prompt = plugin._dispatch_prompt(
            "123456789",
            {"buffer": []},
            {"message_id": "123", "sender_name": "张三", "content": "测试"},
            "value(1.8)",
        )
        self.assertIn("自己判断用哪种形式", prompt)
        self.assertIn("[quote]", prompt)
        self.assertIn("[at:张三]", prompt)
        self.assertNotIn("不要输出 [quote]", prompt)

    def test_locked_quote_prompt_forbids_tags(self) -> None:
        plugin = object.__new__(AttentionGatePlugin)
        plugin.config = FakeConfig(
            {
                "prompt_context_mode": "full",
                "context_window": 5,
                "proactive_reply_mode": "quote",
            }
        )
        prompt = plugin._dispatch_prompt(
            "123456789",
            {"buffer": []},
            {"message_id": "123", "sender_name": "张三", "content": "测试"},
            "value(1.8)",
        )
        self.assertIn("不要输出 [quote]", prompt)
        self.assertIn("系统会自动引用目标消息", prompt)

    def test_auto_prompt_reminds_after_quote_streak(self) -> None:
        plugin = object.__new__(AttentionGatePlugin)
        plugin.config = FakeConfig({"prompt_context_mode": "full", "context_window": 5})
        prompt = plugin._dispatch_prompt(
            "123456789",
            {"buffer": [], "consecutive_quote": 3, "consecutive_quote_at": time.time()},
            {"message_id": "123", "sender_name": "张三", "content": "测试"},
            "value(1.8)",
        )
        self.assertIn("这条可以不加引用", prompt)

    def test_auto_prompt_counts_intervening_messages(self) -> None:
        plugin = object.__new__(AttentionGatePlugin)
        plugin.config = FakeConfig({"prompt_context_mode": "full", "context_window": 5})
        buffer = [
            {"message_id": "123", "ts": 1.0, "content": "测试"},
            {"message_id": "124", "ts": 2.0, "content": "插话"},
        ]
        prompt = plugin._dispatch_prompt(
            "123456789",
            {"buffer": buffer},
            buffer[0],
            "value(1.8)",
        )
        self.assertIn("已经有 1 条别人插话", prompt)

    def test_at_mode_prompt_mentions_at(self) -> None:
        plugin = object.__new__(AttentionGatePlugin)
        plugin.config = FakeConfig(
            {"enable": True, "proactive_reply_mode": "at", "bot_names": []}
        )
        prompt = plugin._dispatch_prompt(
            "123456789",
            {"buffer": []},
            {"message_id": "123", "sender_name": "张三", "content": "测试"},
            "value(1.8)",
        )
        self.assertIn("系统会自动 @", prompt)
        self.assertNotIn("不要输出 [quote]", prompt)

    def test_none_mode_prompt_has_no_reference_hint(self) -> None:
        plugin = object.__new__(AttentionGatePlugin)
        plugin.config = FakeConfig(
            {"enable": True, "proactive_reply_mode": "none", "bot_names": []}
        )
        prompt = plugin._dispatch_prompt(
            "123456789",
            {"buffer": []},
            {"message_id": "123", "sender_name": "张三", "content": "测试"},
            "value(1.8)",
        )
        self.assertIn("不引用也不 @", prompt)


class MentionTests(unittest.IsolatedAsyncioTestCase):
    def _plugin(self, values: dict) -> AttentionGatePlugin:
        plugin = object.__new__(AttentionGatePlugin)
        plugin.config = FakeConfig({"enable": True, **values})
        return plugin

    def _event(self, payload: dict | None) -> object:
        from astrbot.api.message_components import Reply  # noqa: F401

        class Result:
            def __init__(self):
                self.chain = [Plain("ok")]

        class Event:
            def __init__(self):
                self.extras = (
                    {} if payload is None else {"attention_proactive_mention": payload}
                )
                self.result = Result()

            def get_extra(self, key, default=None):
                return self.extras.get(key, default)

            def get_result(self):
                return self.result

        return Event()

    async def test_quote_mode_inserts_reply(self) -> None:
        from astrbot.api.message_components import Reply

        plugin = self._plugin({"proactive_reply_mode": "quote"})
        event = self._event(
            {"mode": "quote", "message_id": "123456", "sender_id": "u1"}
        )
        await plugin.apply_proactive_mention(event)
        self.assertIsInstance(event.result.chain[0], Reply)
        self.assertEqual(str(event.result.chain[0].id), "123456")

    async def test_at_mode_inserts_at_only(self) -> None:
        from astrbot.api.message_components import At, Reply

        plugin = self._plugin({"proactive_reply_mode": "at"})
        event = self._event({"mode": "at", "message_id": "123456", "sender_id": "u1"})
        await plugin.apply_proactive_mention(event)
        self.assertIsInstance(event.result.chain[0], At)
        self.assertEqual(str(event.result.chain[0].qq), "u1")
        self.assertFalse(any(isinstance(comp, Reply) for comp in event.result.chain))

    async def test_none_mode_leaves_plain_chain(self) -> None:
        from astrbot.api.message_components import At, Reply

        plugin = self._plugin({"proactive_reply_mode": "none"})
        event = self._event({"mode": "none", "message_id": "1", "sender_id": "u1"})
        await plugin.apply_proactive_mention(event)
        self.assertEqual(len(event.result.chain), 1)
        self.assertFalse(
            any(isinstance(comp, (At, Reply)) for comp in event.result.chain)
        )

    async def test_missing_extra_does_nothing(self) -> None:
        plugin = self._plugin({})
        event = self._event(None)
        await plugin.apply_proactive_mention(event)
        self.assertEqual(len(event.result.chain), 1)

    async def test_at_mode_without_sender_is_skipped(self) -> None:
        from astrbot.api.message_components import At

        plugin = self._plugin({"proactive_reply_mode": "at"})
        event = self._event({"mode": "at", "message_id": "1", "sender_id": ""})
        await plugin.apply_proactive_mention(event)
        self.assertFalse(any(isinstance(comp, At) for comp in event.result.chain))

    def test_mode_falls_back_to_legacy_switch(self) -> None:
        # 新配置缺省即 auto：模型自选，不强制任何形式。
        self.assertEqual(self._plugin({})._proactive_reply_mode(), "auto")
        self.assertEqual(
            self._plugin({"proactive_reply_mode": "auto"})._proactive_reply_mode(),
            "auto",
        )
        self.assertEqual(
            self._plugin(
                {"proactive_reply_mode": "at", "quote_target_enabled": True}
            )._proactive_reply_mode(),
            "at",
        )
        # 非法值回退旧开关：旧字段开=quote，关=none。
        self.assertEqual(
            self._plugin(
                {"proactive_reply_mode": "bogus", "quote_target_enabled": True}
            )._proactive_reply_mode(),
            "quote",
        )
        # 旧字段未配置时按旧默认（开）处理。
        self.assertEqual(
            self._plugin({"proactive_reply_mode": "bogus"})._proactive_reply_mode(),
            "quote",
        )
        self.assertEqual(
            self._plugin(
                {"proactive_reply_mode": "bogus", "quote_target_enabled": False}
            )._proactive_reply_mode(),
            "none",
        )


class LogCleanupHookTests(unittest.TestCase):
    """插件层的按日日志清理：启动强制扫一次，运行时每小时最多一次。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _plugin(self, values: dict) -> AttentionGatePlugin:
        plugin = object.__new__(AttentionGatePlugin)
        plugin.config = FakeConfig(values)
        plugin._data_dir = self.root
        return plugin

    def _touch(self, name: str) -> Path:
        path = self.root / name
        path.write_text("{}\n", encoding="utf-8")
        return path

    def test_force_cleanup_removes_expired(self) -> None:
        plugin = self._plugin({"log_retention_days": 3})
        old = self._touch("decisions_20260101.jsonl")
        plugin._cleanup_daily_logs(force=True)
        self.assertFalse(old.exists())

    def test_zero_disables(self) -> None:
        plugin = self._plugin({"log_retention_days": 0})
        old = self._touch("decisions_20260101.jsonl")
        plugin._cleanup_daily_logs(force=True)
        self.assertTrue(old.exists())

    def test_rate_limited_without_force(self) -> None:
        plugin = self._plugin({"log_retention_days": 3})
        plugin._cleanup_daily_logs(force=True)
        later = self._touch("decisions_20260102.jsonl")
        plugin._cleanup_daily_logs()  # 一小时内不重复扫描
        self.assertTrue(later.exists())


class StateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.plugin = object.__new__(AttentionGatePlugin)
        self.plugin.config = FakeConfig({"hourly_limit": 2, "cooldown_seconds": 120})
        self.plugin._states = {}

    def test_empty_whitelist_means_all_groups(self) -> None:
        self.plugin.config = FakeConfig({"enabled_groups": []})
        self.assertTrue(self.plugin._group_allowed("123456"))
        self.plugin.config = FakeConfig({"enabled_groups": ["123456789"]})
        self.assertTrue(self.plugin._group_allowed("123456789"))
        self.assertFalse(self.plugin._group_allowed("123456"))

    def test_missing_group_topics_removes_group_topic_question(self) -> None:
        self.plugin.config = FakeConfig(
            {
                "judge_questions": [
                    {"id": "is_persona_fit", "type": "noul", "instructions": "a"},
                    {"id": "is_group_topic_fit", "type": "noul", "instructions": "b"},
                ],
                "group_topic_schemes": [],
            }
        )
        questions = self.plugin._questions("1", "999999")
        self.assertIn("is_persona_fit", questions)
        self.assertNotIn("is_group_topic_fit", questions)

    def test_group_topics_keep_group_topic_question(self) -> None:
        self.plugin.config = FakeConfig(
            {
                "judge_questions": [
                    {"id": "is_persona_fit", "type": "noul", "instructions": "a"},
                    {"id": "is_group_topic_fit", "type": "noul", "instructions": "b"},
                ],
                "group_topic_schemes": [
                    {"group_id": "999999", "topics": ["游戏|80|游戏,MC"]}
                ],
            }
        )
        questions = self.plugin._questions("1", "999999")
        self.assertIn("is_group_topic_fit", questions)

    def test_hourly_limit(self) -> None:
        state = self.plugin._state("g")
        self.assertFalse(self.plugin._hour_limit_reached(state, 1000.0))
        state["dispatches"].extend([1000.0, 1001.0])
        self.assertTrue(self.plugin._hour_limit_reached(state, 1002.0))
        self.assertFalse(self.plugin._hour_limit_reached(state, 1001.0 + 3601.0))

    def test_cooldown(self) -> None:
        state = self.plugin._state("g")
        state["cooldown_until"] = 100.0
        self.assertTrue(self.plugin._in_cooldown(state, 99.0))
        self.assertFalse(self.plugin._in_cooldown(state, 100.0))

    def test_density_limit(self) -> None:
        self.plugin.config = FakeConfig(
            {"density_window_seconds": 900, "density_max_dispatches": 2}
        )
        state = self.plugin._state("g")
        state["dispatches"].extend([1000.0, 1100.0])
        self.assertTrue(self.plugin._density_limit_reached(state, 1200.0))
        self.assertFalse(self.plugin._density_limit_reached(state, 1901.0))

    def test_unanswered_cache(self) -> None:
        state = self.plugin._state("g")
        self.plugin._note_unanswered(
            state,
            {"message_id": "1", "sender_name": "张三", "content": "还没接的话"},
        )
        self.plugin._note_unanswered(
            state,
            {
                "message_id": "2",
                "sender_name": "机器人",
                "content": "自己",
                "is_self": True,
            },
        )
        self.assertEqual(len(state["unanswered"]), 1)
        self.assertEqual(state["unanswered"][0]["content"], "还没接的话")

    def test_post_reply_penalty(self) -> None:
        self.plugin.config = FakeConfig(
            {
                "reply_value_threshold": 1.8,
                "post_reply_penalty_seconds": 600,
                "post_reply_threshold_penalty": 0.2,
            }
        )
        state = self.plugin._state("g")
        state["last_proactive_at"] = __import__("time").time()
        th = self.plugin._thresholds_for_state(state)
        self.assertAlmostEqual(th["reply_value"], 2.0)

    def test_user_attention_penalty(self) -> None:
        self.plugin.config = FakeConfig(
            {
                "reply_value_threshold": 1.8,
                "user_attention_window_seconds": 1800,
                "user_repeat_penalty": 0.15,
            }
        )
        state = self.plugin._state("g")
        state["user_dispatches"]["u1"] = __import__("collections").deque(
            [__import__("time").time()]
        )
        th = self.plugin._thresholds_for_state(state, "u1")
        self.assertAlmostEqual(th["reply_value"], 1.95)
        self.assertAlmostEqual(
            self.plugin._thresholds_for_state(state, "u2")["reply_value"], 1.8
        )

    def test_jev_state_is_bounded(self) -> None:
        self.plugin.config = FakeConfig({"jev_max_state_chars": 2200})
        state = {
            "recent_conversation": [f"消息{i} " + "长" * 200 for i in range(20)],
            "recent_unanswered": [{"content": "长" * 200} for _ in range(6)],
            "target_message": {
                "content": "长" * 500,
                "turn": [{"content": "长" * 300} for _ in range(6)],
                "wait_batch": [{"content": "长" * 200} for _ in range(20)],
            },
        }
        result = self.plugin._fit_jev_state(state)
        self.assertLessEqual(
            len(__import__("json").dumps(result, ensure_ascii=False)), 2200
        )

    def test_jev_state_budget_uses_wire_size(self) -> None:
        """预算按真正发出去的序列化算（state_as_text 带缩进），不是紧凑串。"""

        self.plugin.config = FakeConfig({"jev_max_state_chars": 2200})
        state = {
            "bot_persona": "人" * 3000,
            "recent_conversation": [f"消息{i} " + "长" * 200 for i in range(20)],
            "recent_unanswered": [{"content": "长" * 200} for _ in range(6)],
            "target_message": {
                "content": "长" * 500,
                "turn": [{"content": "长" * 300} for _ in range(6)],
                "wait_batch": [{"content": "长" * 200} for _ in range(20)],
            },
        }
        result = self.plugin._fit_jev_state(state)
        self.assertLessEqual(self.plugin._jev_state_size(result), 2200)
        self.assertLessEqual(len(result["bot_persona"]), 1200)

    def test_questions_eat_into_state_budget(self) -> None:
        """预算按 state + questions 合计算：问题越大，留给 state 的越少。"""

        self.plugin.config = FakeConfig(
            {"jev_max_total_chars": 7000, "jev_max_state_chars": 10000}
        )
        big_questions = {"q": {"instructions": "问" * 3000}}
        state = {"recent_conversation": ["长" * 300 for _ in range(20)]}
        fitted = self.plugin._fit_jev_state(state, questions=big_questions)
        q_size = len(json.dumps(big_questions, ensure_ascii=False))
        self.assertLessEqual(self.plugin._jev_state_size(fitted) + q_size, 7000)

    def test_state_budget_without_questions(self) -> None:
        self.plugin.config = FakeConfig(
            {"jev_max_total_chars": 7000, "jev_max_state_chars": 10000}
        )
        state = {"recent_conversation": ["长" * 300 for _ in range(20)]}
        fitted = self.plugin._fit_jev_state(state)
        self.assertLessEqual(self.plugin._jev_state_size(fitted), 7000)

    def test_jev_state_size_compact_when_not_text(self) -> None:
        self.plugin.config = FakeConfig({"state_as_text": False})
        state = {"a": [1, 2, 3], "b": "x" * 100}
        self.assertEqual(
            self.plugin._jev_state_size(state),
            len(json.dumps(state, ensure_ascii=False)),
        )

    def test_judge_budget_prefers_explicit_timeout(self) -> None:
        plugin = object.__new__(AttentionGatePlugin)
        plugin.config = FakeConfig({"jev_timeout_seconds": 9.0})
        self.assertAlmostEqual(plugin._judge_budget(2.5), 2.5)
        self.assertAlmostEqual(plugin._judge_budget(None), 9.0)
        self.assertAlmostEqual(plugin._judge_budget(0.0), 0.2)

    def test_target_turn_groups_same_sender(self) -> None:
        state = self.plugin._state("g")
        state["buffer"].extend(
            [
                {"message_id": "1", "sender_id": "a", "content": "前半句", "ts": 100.0},
                {"message_id": "2", "sender_id": "b", "content": "插话", "ts": 101.0},
                {"message_id": "3", "sender_id": "a", "content": "后半句", "ts": 102.0},
            ]
        )
        target = {"message_id": "3", "sender_id": "a", "content": "后半句", "ts": 102.0}
        turn = self.plugin._target_turn(state, target)
        self.assertEqual([x["content"] for x in turn], ["后半句"])


class JudgeBudgetTests(unittest.IsolatedAsyncioTestCase):
    """判定内部预算：视觉、Jev、422 重试共享一个 deadline。"""

    async def test_judge_retries_once_on_422(self) -> None:
        plugin = object.__new__(AttentionGatePlugin)
        plugin.config = FakeConfig({"jev_max_state_chars": 10000})
        plugin._states = {}
        calls: list[int] = []

        plugin._build_state = lambda *a, **k: {"target_message": {"content": "x"}}  # type: ignore[assignment]
        plugin._questions = lambda *a, **k: {"q": {"type": "noul"}}  # type: ignore[assignment]

        async def fake_call(state, questions, *, timeout=None):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError('HTTP 422: {"code":"JEV_UPSTREAM_REJECTED"}')
            return {"answers": {}}

        plugin._call_jev = fake_call  # type: ignore[assignment]
        event = FakeEvent()
        await plugin._judge(
            event,
            "123456789",
            plugin._state("123456789"),
            {"message_id": "1", "sender_name": "张三", "content": "测试"},
        )
        self.assertEqual(len(calls), 2)

    async def test_judge_gives_up_after_retry(self) -> None:
        plugin = object.__new__(AttentionGatePlugin)
        plugin.config = FakeConfig({"jev_max_state_chars": 10000})
        plugin._states = {}
        plugin._build_state = lambda *a, **k: {"target_message": {"content": "x"}}  # type: ignore[assignment]
        plugin._questions = lambda *a, **k: {"q": {"type": "noul"}}  # type: ignore[assignment]

        async def always_422(state, questions, *, timeout=None):
            raise RuntimeError("HTTP 422: nope")

        plugin._call_jev = always_422  # type: ignore[assignment]
        event = FakeEvent()
        act, reason, _ = await plugin._judge(
            event,
            "123456789",
            plugin._state("123456789"),
            {"message_id": "1", "sender_name": "张三", "content": "测试"},
        )
        self.assertFalse(act)
        self.assertTrue(reason.startswith("jev_error"))

    async def test_judge_budget_exhausted_skips_model(self) -> None:
        """前置阶段吃掉预算后，不再发起模型调用。"""

        plugin = object.__new__(AttentionGatePlugin)
        plugin.config = FakeConfig({"jev_timeout_seconds": 8.0})
        plugin._states = {}
        calls: list[int] = []

        plugin._questions = lambda *a, **k: {"q": {"type": "noul"}}  # type: ignore[assignment]

        def slow_build(*a, **k):
            time.sleep(0.45)
            return {"target_message": {"content": "x"}}

        plugin._build_state = slow_build  # type: ignore[assignment]

        async def fake_call(state, questions, *, timeout=None):
            calls.append(1)
            return {"answers": {}}

        plugin._call_jev = fake_call  # type: ignore[assignment]
        event = FakeEvent()
        act, reason, _ = await plugin._judge(
            event,
            "123456789",
            plugin._state("123456789"),
            {"message_id": "1", "sender_name": "张三", "content": "测试"},
            timeout=0.5,
        )
        self.assertFalse(act)
        self.assertEqual(reason, "budget_exhausted")
        self.assertEqual(calls, [])

    async def test_judge_shares_budget_with_vision(self) -> None:
        plugin = object.__new__(AttentionGatePlugin)
        plugin.config = FakeConfig({"jev_timeout_seconds": 8.0})
        plugin._states = {}
        plugin._questions = lambda *a, **k: {"q": {"type": "noul"}}  # type: ignore[assignment]
        plugin._build_state = lambda *a, **k: {"target_message": {"content": "x"}}  # type: ignore[assignment]

        seen: dict[str, float] = {}

        class Vision:
            enabled = True

            async def observe(self, urls, text="", source="", timeout=None):
                seen["vision"] = float(timeout or 0)
                return []

        plugin._vision = Vision()
        jev_timeout: list[float] = []

        async def fake_call(state, questions, *, timeout=None):
            jev_timeout.append(float(timeout or 0))
            return {"answers": {}}

        plugin._call_jev = fake_call  # type: ignore[assignment]
        event = FakeEvent()
        await plugin._judge(
            event,
            "123456789",
            plugin._state("123456789"),
            {
                "message_id": "1",
                "sender_name": "张三",
                "content": "测试",
                "image_urls": ["http://x/1.png"],
            },
            timeout=1.0,
        )
        self.assertLessEqual(seen["vision"], 0.4 + 1e-6)
        self.assertLessEqual(jev_timeout[0], 1.0)

    async def test_judge_skips_retry_when_budget_spent(self) -> None:
        plugin = object.__new__(AttentionGatePlugin)
        plugin.config = FakeConfig({"jev_timeout_seconds": 8.0})
        plugin._states = {}
        plugin._questions = lambda *a, **k: {"q": {"type": "noul"}}  # type: ignore[assignment]
        plugin._build_state = lambda *a, **k: {"target_message": {"content": "x"}}  # type: ignore[assignment]
        calls: list[int] = []

        async def slow_422(state, questions, *, timeout=None):
            calls.append(1)
            time.sleep(0.45)
            raise RuntimeError('HTTP 422: {"code":"JEV_UPSTREAM_REJECTED"}')

        plugin._call_jev = slow_422  # type: ignore[assignment]
        event = FakeEvent()
        act, reason, _ = await plugin._judge(
            event,
            "123456789",
            plugin._state("123456789"),
            {"message_id": "1", "sender_name": "张三", "content": "测试"},
            timeout=0.5,
        )
        self.assertFalse(act)
        self.assertEqual(reason, "budget_exhausted")
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
