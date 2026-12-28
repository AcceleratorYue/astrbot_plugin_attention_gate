"""Bot-protection hard rules for attention_gate v0.16.1 (never reply to other_bot_ids)."""

from __future__ import annotations

import asyncio
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from astrbot.api.message_components import At, Plain  # noqa: E402

import followup as fu  # noqa: E402
from main import AttentionGatePlugin  # noqa: E402

BOT_QQ = "597985915"  # 星糖与芙芙
SELF_QQ = "3909610392"


class _MsgObj:
    def __init__(self, text: str, mid: str, chain: list):
        self.message_id = mid
        self.message = chain
        self.message_str = text
        self.raw_message = {"message_id": mid}


class _Ev:
    def __init__(self, text: str, sender_id: str, mid: str, chain: list | None = None, is_wake: bool = False):
        self.message_str = text
        self._chain = chain if chain is not None else [Plain(text)]
        self.message_obj = _MsgObj(text, mid, self._chain)
        self.is_at_or_wake_command = is_wake
        self.unified_msg_origin = "napcat:GroupMessage:751966140"
        self.session_id = "s1"
        self._sender = sender_id
        self._stopped = False
        self.extras: dict[str, Any] = {}

    def is_private_chat(self) -> bool:
        return False

    def is_stopped(self) -> bool:
        return self._stopped

    def stop_event(self) -> None:
        self._stopped = True

    def get_group_id(self) -> str:
        return "751966140"

    def get_sender_id(self) -> str:
        return self._sender

    def get_sender_name(self) -> str:
        return "星糖与芙芙" if self._sender == BOT_QQ else "真人阿白"

    def get_self_id(self) -> str:
        return SELF_QQ

    def get_messages(self):
        return self._chain

    def get_extra(self, k, d=None):
        return self.extras.get(k, d)

    def set_extra(self, k, v):
        self.extras[k] = v


def _make_plugin(other_bots=None) -> AttentionGatePlugin:
    p = object.__new__(AttentionGatePlugin)
    p._states = {}
    p._last_self_id = SELF_QQ
    p._ledger = lambda *a, **k: None
    cfg = {
        "enable": True,
        "gate_mode": "enforce",
        "other_bot_ids": other_bots or [BOT_QQ],
        "followup_enabled": True,
        "judge_provider_id": "mock_judge",
        "cooldown_seconds": 0,
        "judge_timeout_seconds": 10,
    }
    p.config = SimpleNamespace(get=lambda k, d=None: cfg.get(k, d))
    llm_calls: list = []

    class _Ctx:
        def get_provider_by_id(self, pid):
            return object() if pid == "mock_judge" else None

        async def get_current_chat_provider_id(self, umo):
            return "mock_judge"

        async def llm_generate(self, **kw):
            llm_calls.append(kw)
            return SimpleNamespace(completion_text='{"thought": "想接", "action": "reply", "reply_intent": "接一句"}')

    p.context = _Ctx()
    p._llm_calls = llm_calls
    # fresh followup manager in memory
    p._followup = fu.FollowUpManager(
        cfg=lambda k, d=None: p.config.get(k, d),
        judge_fn=p._followup_judge,
        reply_fn=lambda *a, **k: None,
    )
    return p


class InboundBotGuardTests(unittest.TestCase):
    def test_bot_direct_at_stopped_before_mainline_and_not_in_followup_batch(self) -> None:
        p = _make_plugin()
        # open a fake active followup session
        mgr = p._followup
        mgr._start_session("751966140", "我刚才说了一句话", time.time() - 5, "napcat:GroupMessage:751966140", None)
        # Bot @s our bot -> must be stopped at guard_other_bot_inbound and only enter buffer as context, NOT followup batch
        ev_bot = _Ev("星澜你也来聊聊", BOT_QQ, "b1", chain=[At(qq=SELF_QQ), Plain("星澜你也来聊聊")], is_wake=True)
        asyncio.run(p.guard_other_bot_inbound(ev_bot))
        self.assertTrue(ev_bot.is_stopped(), "名单 Bot @ 我们的消息必须在最高优先级直接 stop_event，防主线唤醒")

        # Now on_group_message runs on stopped event -> returns immediately without adding to followup target batch
        out = list(asyncio.run(_collect(p.on_group_message(ev_bot))))
        self.assertEqual(out, [])
        sess = mgr.session("751966140")
        self.assertFalse(any(x["sender_id"] == BOT_QQ for x in sess.get("buffer", [])), "Bot 消息不得进入续聊待判目标池")

    def test_real_human_at_not_stopped(self) -> None:
        p = _make_plugin()
        ev_human = _Ev("星澜在吗", "12345678", "h1", chain=[At(qq=SELF_QQ), Plain("星澜在吗")], is_wake=True)
        asyncio.run(p.guard_other_bot_inbound(ev_human))
        self.assertFalse(ev_human.is_stopped(), "真人 @ 绝不能被误拦")


class FollowUpBotTargetFilterTests(unittest.TestCase):
    def test_followup_judge_skips_model_call_when_batch_only_contains_bots(self) -> None:
        p = _make_plugin()
        bot_rec = {
            "message_id": "b1", "sender_id": BOT_QQ, "sender_name": "星糖与芙芙",
            "content": "刚才你自己不也复读了一条", "ts": time.time(), "is_other_bot": True,
        }
        res = asyncio.run(p._followup_judge("751966140", "我的上句", [bot_rec], {"bot_ts": time.time() - 30}))
        self.assertFalse(res["should_reply"])
        self.assertEqual(p._llm_calls, [], "批次全是名单 Bot 时应零 LLM 调用直接判 no_reply")

    def test_followup_judge_only_receives_real_targets_even_with_bot_bg(self) -> None:
        p = _make_plugin()
        # Override llm to capture user prompt and ensure bot context is marked [Bot] while target is human
        captured = {}

        async def spy_llm(**kw):
            captured["user"] = kw["prompt"]
            return SimpleNamespace(completion_text='{"thought":"接真人这句","action":"reply","target_message_id":"m2","reply_intent":"接真人"}')

        p.context.llm_generate = spy_llm
        # Seed buffer via on_user_message: bot msg + human msg (non-direct so window stays open)
        mgr = p._followup
        mgr._start_session("751966140", "我的上句", time.time() - 10, "napcat:GroupMessage:751966140", None)
        mgr.on_user_message("751966140", {"message_id": "bm", "sender_id": BOT_QQ, "sender_name": "星糖与芙芙", "content": "你也跟风了", "ts": time.time()}, other_bot=True)
        mgr.on_user_message("751966140", {"message_id": "hm", "sender_id": "12345678", "sender_name": "真人阿白", "content": "星澜你怎么看", "ts": time.time()})

        batch = list(mgr.session("751966140").get("buffer") or [])
        self.assertEqual(len(batch), 1, "续聊待判 buffer 里只能有真人的消息")
        self.assertEqual(batch[0]["message_id"], "hm")

        res = asyncio.run(p._followup_judge("751966140", "我的上句", batch, {"bot_ts": time.time() - 10}))
        self.assertTrue(res["should_reply"])
        self.assertNotEqual(res["target_message_id"], "bm")

    def test_followup_reply_hard_blocks_bot_target_record(self) -> None:
        p = _make_plugin()
        q_items: list = []

        class Q:
            async def put(self, x):
                q_items.append(x)

        p.context.get_event_queue = lambda: Q()
        p.context.get_platform_inst = lambda pid: SimpleNamespace(meta=lambda: SimpleNamespace())
        p._proactive_reply_mode = lambda: "auto"
        bot_target = {"message_id": "bm9", "sender_id": BOT_QQ, "sender_name": "星糖与芙芙", "content": "逗你一下", "is_other_bot": True}
        asyncio.run(p._followup_reply("751966140", "napcat:GroupMessage:751966140", "prompt", "tok1", None, None, bot_target))
        self.assertEqual(q_items, [], "即使上游误传了 Bot 目标，_followup_reply 也必须硬拒投递")


async def _collect(gen):
    out = []
    async for x in gen:
        out.append(x)
    return out


if __name__ == "__main__":
    unittest.main()
