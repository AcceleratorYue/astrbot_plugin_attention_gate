"""Regression tests for followup attribution misfire ('假的吧' replying to another bot's earlier claim)."""

from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import followup as fu  # noqa: E402
from main import AttentionGatePlugin  # noqa: E402


class LookupTriggerSourceTests(unittest.TestCase):
    def test_target_message_id_beats_recent_mentions_of_bot(self) -> None:
        p = object.__new__(AttentionGatePlugin)
        now = 1798456460.0
        p._last_self_id = "10000"
        state = {
            "buffer": [
                {"message_id": "m_mention", "sender_id": "111", "sender_name": "路人A", "content": "@10000 出来玩", "ts": now - 90, "presence": {"at_bot": True}},
                {"message_id": "1203853283", "sender_id": "2578344993", "sender_name": "GPT Astra 6.3 Ultrafast", "is_bot": True, "is_other_bot": True, "content": "2027 年世界大战？补药啊", "ts": now - 15, "presence": {}},
                {"message_id": "m_chat", "sender_id": "222", "sender_name": "余晚", "content": "拍手就拍手", "ts": now - 5, "presence": {}},
            ]
        }
        ti = p._lookup_followup_trigger_info(state, "别打，显卡还要涨价呢", target_message_id="1203853283")
        self.assertEqual(ti["sender"], "GPT Astra 6.3 Ultrafast")
        self.assertIn("2027 年世界大战", ti["content"])
        self.assertIn("2027 年世界大战", ti["context_lines"])
        self.assertIn("[Bot]", ti["context_lines"])

    def test_fallback_picks_last_speaker_before_bot_not_stale_mention(self) -> None:
        p = object.__new__(AttentionGatePlugin)
        now = 1798456460.0
        state = {
            "buffer": [
                {"message_id": "m_mention", "sender_id": "111", "sender_name": "路人A", "content": "@10000 出来玩", "ts": now - 120, "presence": {"at_bot": True}},
                {"message_id": "m_last", "sender_id": "333", "sender_name": "锦上添", "content": "世界大战的话题", "ts": now - 3, "presence": {}},
            ]
        }
        ti = p._lookup_followup_trigger_info(state, "别打，显卡还要涨价呢", target_message_id="nonexistent")
        self.assertEqual(ti["content"], "世界大战的话题")
        self.assertEqual(ti["sender"], "锦上添")


class FollowUpPromptAttributionTests(unittest.TestCase):
    def test_replyer_prompt_is_neutral_and_contains_live_context_not_judge_hint(self) -> None:
        rp = fu.build_followup_reply_prompt(
            "别打，显卡还要涨价呢",
            "[19:14:46 #1423351220 _(´_`」 ∠)_] 假的吧",
            "新消息紧随机器人关于显卡涨价的调侃提出质疑",
            trigger_sender="GPT Astra 6.3 Ultrafast",
            trigger_content="2027 年世界大战？补药啊",
            live_context_text="[19:14] [Bot] GPT Astra: 2027 年世界大战？补药啊\n[19:14] (我) 星澜: 别打，显卡还要涨价呢",
        )
        self.assertIn("GPT Astra", rp)
        self.assertIn("2027 年世界大战", rp)
        self.assertIn("(我)", rp)
        # must NOT include judge's guess as authoritative clue or presumptuous header
        self.assertNotIn("群友在接你刚才的话】", rp)
        self.assertNotIn("接话线索：", rp)
        self.assertNotIn("新消息紧随机器人关于显卡涨价的调侃提出质疑", rp)
        self.assertIn("keep_silent", rp)

    def test_judge_prompt_has_short_skeptical_rule_and_negative_time_hint(self) -> None:
        sysp, usr = fu.build_judge_prompts(
            bot_names=["星澜"],
            bot_text="别打，显卡还要涨价呢",
            batch_text="[19:14:46 上句后-10.0s #1 某群友] 假的吧",
            trigger_sender="GPT Astra 6.3 Ultrafast",
            trigger_content="2027 年世界大战？补药啊",
            trigger_context="[Bot] GPT Astra: 2027 年世界大战？补药啊",
            self_qq="10000",
        )
        self.assertIn("悬空短句质疑", sysp)
        self.assertIn("上句后-10.0s", usr)
        self.assertIn("2027 年世界大战", usr)
        self.assertIn("（这句话前后的群聊现场）", usr)


class BotTsUpdateAndBatchFilterTests(unittest.IsolatedAsyncioTestCase):
    async def test_bot_ts_updates_after_followup_sent_and_earlier_messages_go_to_background(self) -> None:
        clock_now = [1000.0]
        sleeps: list[float] = []
        judge_calls: list[tuple[list[dict], dict]] = []

        async def fake_sleep(sec: float) -> None:
            sleeps.append(sec)
            clock_now[0] += float(sec)
            if len(sleeps) == 1:
                clock_now[0] = 1030.0
                mgr.on_user_message("123", {"message_id": "1", "content": "假的吧", "sender_name": "群友甲", "ts": 1030.0})

        async def fake_judge(group_id: str, bot_text: str, batch: list[dict], extra: dict) -> dict:
            judge_calls.append((batch, dict(extra)))
            if len(judge_calls) == 1:
                return {"should_reply": True, "target_message_id": "1", "reason": "yes1"}
            return {"should_reply": False, "target_message_id": "", "reason": "no"}

        sent_texts: list[str] = []

        async def fake_reply(group_id: str, umo: str, prompt: str, token: str, *args, **kw) -> None:
            sent_texts.append(prompt)
            # Simulate "锦上添" saying "大师" at 19:14:59 WHILE bot's followup is still generating (before bot sends at 19:15:15)
            clock_now[0] = 1050.0
            mgr.on_user_message(group_id, {"message_id": "2", "content": "大师", "sender_name": "锦上添", "ts": 1050.0})
            # Also simulate a message arriving AFTER bot sends (handled in next sleep instead)
            clock_now[0] = 1055.0
            mgr.on_bot_sent(group_id, f"Bot回复第{len(sent_texts)}句", ts=1055.0, fu_token=token, is_proactive=False, umo=umo)

        cfg_map = {
            "followup_enabled": True,
            "followup_backoff_seconds": [30, 60],
            "followup_max_chain_rounds": 3,
            "followup_reply_timeout_seconds": 10,
        }
        mgr = fu.FollowUpManager(
            cfg=lambda k, d=None: cfg_map.get(k, d),
            judge_fn=fake_judge,
            reply_fn=fake_reply,
            sleep_func=fake_sleep,
            now_func=lambda: clock_now[0],
        )
        mgr.on_bot_sent("123", "别打，显卡还要涨价呢", ts=1000.0, umo="napcat:GroupMessage:123", is_proactive=True)
        # run until done (fake_sleep advances fake clock instantly)
        await asyncio.wait_for(mgr._sessions["123"]["task"], timeout=5.0)

        # 1) "大师" arrived before bot finished speaking -> archived to bg_msgs, NO extra LLM call triggered!
        self.assertEqual(len(judge_calls), 1, f"messages from before bot spoke should not trigger another judge call; got {len(judge_calls)}")

        # 2) Now simulate a followup chain where a NEW message arrives AFTER bot's followup is sent (during next backoff sleep)
        clock2 = [2000.0]
        calls2 = []
        step = [0]
        async def sleep2(sec):
            step[0] += 1
            clock2[0] += sec
            if step[0] == 1:
                mgr2.on_user_message("g2", {"message_id": "a1", "content": "假的吧", "ts": clock2[0]})
            elif step[0] == 2:
                # after bot's followup (sent at ts=2020), someone really replies to bot AFTER 2020
                clock2[0] = 2050.0
                mgr2.on_user_message("g2", {"message_id": "a2", "content": "这句是真正在你发完之后说的", "ts": 2050.0})
        async def judge2(g, b, batch, extra):
            calls2.append((batch, dict(extra)))
            return {"should_reply": len(calls2) == 1, "target_message_id": "a1", "reason": "r"}
        async def reply2(g, umo, prompt, token, *a, **kw):
            # "大师" arrives while bot generating (ts=2015), then bot sends at 2020
            clock2[0] = 2015.0
            mgr2.on_user_message(g, {"message_id": "a_mid", "content": "大师", "ts": 2015.0})
            clock2[0] = 2020.0
            mgr2.on_bot_sent(g, "续聊句", ts=2020.0, fu_token=token, is_proactive=False, umo=umo)

        mgr2 = fu.FollowUpManager(
            cfg=lambda k, d=None: {"followup_enabled": True, "followup_backoff_seconds": [30, 60], "followup_max_chain_rounds": 3, "followup_reply_timeout_seconds": 10}.get(k, d),
            judge_fn=judge2, reply_fn=reply2, sleep_func=sleep2, now_func=lambda: clock2[0],
        )
        mgr2.on_bot_sent("g2", "第一版上句", ts=2000.0, umo="u", is_proactive=True)
        await asyncio.wait_for(mgr2.session("g2")["task"], timeout=5.0)

        self.assertEqual(len(calls2), 2)
        batch2, extra2 = calls2[1]
        # bot_ts must be updated to 2020 (when followup was sent), NOT old 2000
        self.assertAlmostEqual(float(extra2["bot_ts"]), 2020.0, delta=0.01)
        # batch2 only contains the message that arrived AFTER bot spoke (a2), not "大师" (a_mid)
        self.assertEqual([x["message_id"] for x in batch2], ["a2"])
        # "大师" is available in bg_msgs for context understanding
        self.assertTrue(any(x["message_id"] == "a_mid" for x in extra2["bg_msgs"]))
        # trigger_info for round 2 points to who followup replied to
        self.assertIn("content", extra2["trigger_info"])

if __name__ == "__main__":
    unittest.main()
