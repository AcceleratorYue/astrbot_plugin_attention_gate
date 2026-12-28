"""Integration tests for LLM Planner active reply pipeline (offline, mocked llm_generate)."""

from __future__ import annotations

import json
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from astrbot.api.message_components import Plain  # noqa: E402

from main import AttentionGatePlugin  # noqa: E402


class _Cfg(dict):
    def get(self, k, default=None):
        return super().get(k, default)

    def save_config(self):
        pass


def _make_plugin(cfg_overrides: dict | None = None, llm_reply: str = '{"thought": "开放梗有意思，想接一句", "action": "reply", "reply_intent": "接开放梗"}') -> tuple[AttentionGatePlugin, dict]:
    cfg = _Cfg(
        {
            "enable": True,
            "gate_mode": "enforce",
            "judge_provider_id": "starryapi_kimi/kimi-k3.2-flash",
            "judge_timeout_seconds": 15.0,
            "candidate_pool_mode": "off",
            "active_reply_settle_seconds": 0,
            "cooldown_seconds": 120,
            "hourly_limit": 10,
            "followup_enabled": False,
            "other_bot_ids": [],
        }
    )
    if cfg_overrides:
        cfg.update(cfg_overrides)

    calls: dict[str, Any] = {"llm_generate": [], "queue": []}

    class _Queue:
        async def put(self, item):
            calls["queue"].append(item)

    ctx = SimpleNamespace(
        conversation_manager=SimpleNamespace(
            get_curr_conversation_id=lambda umo: _coro("cid-1"),
            get_conversation=lambda umo, cid: _coro(object()),
        ),
        get_provider_by_id=lambda pid: object() if pid in ("starryapi_kimi/kimi-k3.2-flash", "custom/judge") else None,
        get_current_chat_provider_id=lambda umo: _coro("starryapi_kimi/kimi-k3.2-flash"),
        llm_generate=lambda **kw: _planner_llm(calls, llm_reply, **kw),
        get_event_queue=lambda: _Queue(),
    )
    p = object.__new__(AttentionGatePlugin)
    p.context = ctx
    p.config = cfg
    p._states = {}
    p._data_dir = None
    p._ledger = lambda r: calls.setdefault("ledgers", []).append(r)

    async def _force(ev):
        return "main/chat-model"
    p._force_main_chat_provider = _force  # type: ignore[assignment]
    return p, calls


async def _coro(v):
    return v


def _planner_llm(calls, reply_text, **kw):
    async def _run():
        calls["llm_generate"].append(kw)
        return SimpleNamespace(completion_text=reply_text)
    return _run()


class _Msg:
    def __init__(self, text: str, mid: str):
        self.message_id = mid
        self.message = [Plain(text)]
        self.raw_message = {"message_id": mid}


class _Ev:
    def __init__(self, text: str, mid: str = "1001", sender: str = "2001", group: str = "3001"):
        self.message_str = text
        self.message_obj = _Msg(text, mid)
        self.is_at_or_wake_command = False
        self.unified_msg_origin = f"napcat:GroupMessage:{group}"
        self.session_id = "s1"
        self.extras: dict[str, Any] = {}
        self.requests: list[Any] = []
        self._mid = mid
        self._sender = sender
        self._group = group

    def is_private_chat(self) -> bool:
        return False

    def is_stopped(self) -> bool:
        return False

    def get_group_id(self) -> str:
        return self._group

    def get_sender_id(self) -> str:
        return self._sender

    def get_sender_name(self) -> str:
        return f"用户{self._sender}"

    def get_self_id(self) -> str:
        return "9999"

    def get_messages(self):
        return self.message_obj.message

    def get_extra(self, k, default=None):
        return self.extras.get(k, default)

    def set_extra(self, k, v):
        self.extras[k] = v

    def request_llm(self, **kw):
        self.requests.append(kw)
        return kw

    def get_result(self):
        return None


class PlannerPipelineTests(unittest.IsolatedAsyncioTestCase):
    async def test_planner_yes_dispatches_to_replyer_with_planner_clue(self) -> None:
        p, calls = _make_plugin(llm_reply='{"thought": "群友在问问题，挺想答的", "action": "reply", "reply_intent": "回应问题"}')
        ev = _Ev("晚上吃什么好呢", "m1")
        out = [x async for x in p.on_group_message(ev)]
        self.assertEqual(len(out), 1, "Planner YES should trigger main chat pipeline")
        self.assertEqual(len(calls["llm_generate"]), 1)
        self.assertEqual(calls["llm_generate"][0]["chat_provider_id"], "starryapi_kimi/kimi-k3.2-flash")
        # Replyer prompt contains Planner clue and target
        self.assertIn("引起了你的注意", out[0]["prompt"])
        self.assertIn("你的想法是", out[0]["prompt"])
        self.assertIn("晚上吃什么好呢", out[0]["prompt"])

    async def test_planner_no_never_invokes_replyer_and_restores_cooldown(self) -> None:
        p, calls = _make_plugin(llm_reply='{"thought": "大家在互相聊，不关我的事", "action": "no_reply"}')
        ev = _Ev("别理我", "m2")
        st = p._state("3001")
        before_cd = st["cooldown_until"]
        out = [x async for x in p.on_group_message(ev)]
        self.assertEqual(out, [], "Planner NO must NOT yield request_llm to Replyer")
        self.assertEqual(len(calls["llm_generate"]), 1, "Planner called once")
        self.assertAlmostEqual(st["cooldown_until"], before_cd, delta=0.01, msg="cooldown must be rolled back after Planner NO")

    async def test_planner_timeout_or_bad_json_is_fail_silent_no_reply(self) -> None:
        p, _ = _make_plugin(llm_reply="我觉得可以回复吧我觉得可以回复吧")
        ev = _Ev("哈哈", "m3")
        out = [x async for x in p.on_group_message(ev)]
        self.assertEqual(out, [])

        # exception path
        async def boom(**kw):
            raise TimeoutError("slow provider")
        p.context.llm_generate = boom  # type: ignore[assignment]
        out2 = [x async for x in p.on_group_message(_Ev("另一个话题", "m4"))]
        self.assertEqual(out2, [])

    async def test_planner_provider_falls_back_to_followup_config_when_unset(self) -> None:
        p, calls = _make_plugin({"judge_provider_id": "", "followup_judge_provider_id": "custom/judge"}, llm_reply='{"thought": "不凑话", "action": "no_reply"}')
        await p._judge(_Ev("hi", "m5"), "3001", p._state("3001"), {"message_id": "m5", "sender_id": "2001", "sender_name": "甲", "content": "hi"})
        self.assertEqual(calls["llm_generate"][0]["chat_provider_id"], "custom/judge")

    async def test_unified_judge_provider_used_by_followup_too(self) -> None:
        p, calls = _make_plugin({"judge_provider_id": "custom/judge"}, llm_reply='{"thought": "不接", "action": "no_reply", "target_message_id": ""}')
        res = await p._followup_judge("3001", "机器人上一句", [{"message_id": "m1", "content": "接话", "sender_name": "乙", "ts": time.time()}])
        self.assertFalse(res["should_reply"])
        self.assertEqual(calls["llm_generate"][0]["chat_provider_id"], "custom/judge")

    def test_schema_has_no_jev_keys_and_76_total_and_de_personalized(self) -> None:
        schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8-sig"))
        self.assertEqual(len(schema), 76)
        for forbidden in ("model", "jev_provider_url", "judge_questions", "local_gate_mode", "vision_provider_id", "embedding_provider_id", "rerank_provider_id", "api_key"):
            self.assertNotIn(forbidden, schema, f"Jev legacy key still in schema: {forbidden}")
        raw = json.dumps(schema, ensure_ascii=False)
        for bad in ("starryapi", "moark_", "星澜", "751966140", "910170207"):
            self.assertNotIn(bad, raw)
        self.assertEqual(schema["gate_mode"]["default"], "auto")


if __name__ == "__main__":
    unittest.main()


class GuardOnNewPrecheckTests(unittest.TestCase):
    def _run_precheck(self, *, policy: str = "guard_on_new", new_msgs: list[str] | None = None, chain_plain: str = "刚刚那句挺有意思的") -> tuple[dict, list]:
        from send_gate import evaluate_precheck
        from send_gate.precheck import ACTION_DROP

        after_texts = new_msgs or []
        outcome = evaluate_precheck(
            target_message_id="m1",
            completion_text=chain_plain,
            quote_target_id="m1",
            policies={"new_message": policy},
            new_message_count=len(after_texts),
            new_messages_text=" | ".join(after_texts),
        )
        # simulate main.py event.chain handling
        from astrbot.api.message_components import Plain as P
        from astrbot.api.message_components import Reply
        chain = [Reply(id="m1"), P(chain_plain)]
        if outcome["action"] == ACTION_DROP:
            return outcome, []
        if outcome["action"] == "strip_quote":
            return outcome, [c for c in chain if not (isinstance(c, Reply) and str(getattr(c, "id", "")) == "m1")]
        return outcome, chain

    def test_guard_on_new_keeps_normal_natural_addition_with_quote(self) -> None:
        o, chain = self._run_precheck(new_msgs=["嗯嗯"])
        self.assertEqual(o["action"], "keep")
        self.assertEqual(len(chain), 2, "normal small addition keeps natural quote")

    def test_guard_on_new_drops_when_target_says_forget_it_or_goodnight(self) -> None:
        for closing in ("算了，不说了", "没事了哈哈", "晚安各位"):
            o, chain = self._run_precheck(new_msgs=[closing])
            self.assertEqual(o["action"], "drop")
            self.assertEqual(chain, [], f"closing message '{closing}' must cancel late reply")

    def test_guard_on_new_strips_stale_quote_when_many_new_messages_arrived(self) -> None:
        o, chain = self._run_precheck(new_msgs=["新话题A", "新话题B", "新话题C"])
        self.assertEqual(o["action"], "strip_quote")
        self.assertTrue(all(not hasattr(c, "id") or getattr(c, "id", None) != "m1" for c in chain))
        self.assertEqual(len(chain), 1)

    def test_planner_prompt_contains_incomplete_turn_rule(self) -> None:
        import planner as pm
        sp = pm.build_planner_system_prompt(persona="测试", bot_names=["Bot"])
        self.assertIn("动作描述", sp)

    def test_schema_defaults_8s_debounce_and_guard_on_new(self) -> None:
        sc = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8-sig"))
        self.assertEqual(sc["send_gate_min_wait_seconds"]["default"], 8)
        self.assertEqual(sc["precheck_new_message_policy"]["default"], "guard_on_new")
