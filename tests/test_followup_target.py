"""Regression tests: follow-up judge target alignment (no 'judge A, reply B')."""

from __future__ import annotations

import asyncio
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import followup as fu  # noqa: E402


def _msg(mid: str, content: str, name: str, sid: str, *, other_bot: bool = False, kind: str = "") -> dict:
    pres: dict = {}
    if kind:
        pres["kind"] = kind
    return {
        "message_id": mid,
        "content": content,
        "sender_name": name,
        "sender_id": sid,
        "ts": time.time(),
        "time": "21:38:00",
        "is_other_bot": other_bot,
        "presence": pres,
    }


class FollowupTargetSelectionTests(unittest.TestCase):
    def test_parser_extracts_target_message_id_and_cleans_hash(self) -> None:
        d = fu.parse_judge_decision(
            '{"should_reply": true, "target_message_id": "#1269773125", "reason": "接「没关」梗"}'
        )
        self.assertTrue(d["should_reply"])
        self.assertEqual(d["target_message_id"], "1269773125")
        self.assertEqual(d["reason"], "接「没关」梗")

        # missing target_message_id gracefully defaults to ""
        d2 = fu.parse_judge_decision('{"should_reply": true, "reason": "ok"}')
        self.assertTrue(d2["should_reply"])
        self.assertEqual(d2["target_message_id"], "")

    def test_judge_prompt_requests_target_message_id(self) -> None:
        sysp, _ = fu.build_judge_prompts(
            bot_names=["测试Bot"], bot_text="是没关，一直留着当纪念呢", batch_text="[21:37:55 #1269773125 群友甲] 没关就是开了"
        )
        self.assertIn("target_message_id", sysp)
        self.assertIn("# 后的数字", sysp)
        self.assertIn("不要把【此前背景】里的旧消息ID填进来", sysp)

    def test_explicit_target_message_id_from_judge_wins(self) -> None:
        kept = [
            _msg("1847402393", "留着当纪念啊，那这串哈希对你来说就不只是几个字符了呐", "机器人乙", "3855893137", other_bot=True),
            _msg("1269773125", "没关就是开了（", "群友甲", "111111111"),
        ]
        target = fu.select_followup_target(
            kept,
            {"should_reply": True, "target_message_id": "1269773125", "reason": "群友接续“没关”的梗"},
            bot_text="是没关，一直留着当纪念呢",
        )
        self.assertEqual(target["message_id"], "1269773125")
        self.assertEqual(target["sender_name"], "群友甲")

    def test_fallback_without_target_id_avoids_first_bot_reply_and_picks_human_pun(self) -> None:
        """Exact reproduction of user report: bot's joke + [Bot] filler + human pun."""
        bot_text = "是没关，一直留着当纪念呢"
        kept = [
            _msg("1847402393", "留着当纪念啊，那这串哈希对你来说就不只是几个字符了呐", "机器人乙", "3855893137", other_bot=True),
            _msg("1269773125", "没关就是开了（", "群友甲", "111111111"),
        ]
        # Model omitted target_message_id -> heuristic fallback must still pick the human pun
        target = fu.select_followup_target(
            kept,
            {"should_reply": True, "reason": "群友接续本机器人“没关”的话玩“开了”的梗，可放行由主模型决定是否接。"},
            bot_text=bot_text,
        )
        self.assertEqual(target["message_id"], "1269773125")
        self.assertEqual(target["sender_name"], "群友甲")

        # Model hallucinated non-existent ID -> fallback also picks human pun
        target2 = fu.select_followup_target(
            kept,
            {"should_reply": True, "target_message_id": "9999999999", "reason": "接梗"},
            bot_text=bot_text,
        )
        self.assertEqual(target2["message_id"], "1269773125")

    def test_explicit_at_other_person_deprioritized_and_at_bot_preferred(self) -> None:
        kept = [
            _msg("m1", "你这个机器人就是在胡说八道吧", "群友乙", "222", kind="at_one"),
            _msg("m2", "[At:99999] 我没关直播啦", "群友甲", "111", kind="at_bot"),
        ]
        target = fu.select_followup_target(
            kept,
            {"should_reply": True, "reason": "群友回应机器人"},
            bot_text="关掉直播了",
            self_qq="99999",
        )
        self.assertEqual(target["message_id"], "m2")

    def test_safe_judge_preserves_target_message_id_not_stripped(self) -> None:
        """Regression: _safe_judge previously dropped target_message_id so fallback always ran."""

        async def fake_judge(group_id, bot_text, batch, extra=None):
            return {"should_reply": True, "reason": "接图片", "target_message_id": "m_first"}

        mgr = fu.FollowUpManager(cfg=lambda k, d=None: d, judge_fn=fake_judge, reply_fn=None)
        out = asyncio.run(mgr._safe_judge("g", "bt", [{"content": "x"}]))
        self.assertEqual(out.get("target_message_id"), "m_first")

    def test_followup_manager_end_to_end_passes_selected_target_record(self) -> None:
        asyncio.run(self._run_e2e())

    async def _run_e2e(self) -> None:
        bot_text = "是没关，一直留着当纪念呢"
        captured_targets: list[dict] = []
        captured_prompts: list[str] = []

        class FakeClock:
            def __init__(self) -> None:
                self.t = 1000.0
                self.sleeps: list[float] = []
                self.on_sleep = None

            def now(self) -> float:
                return self.t

            async def sleep(self, secs: float) -> None:
                self.sleeps.append(float(secs))
                self.t += float(secs)
                if self.on_sleep is not None:
                    await self.on_sleep(float(secs), self.t)

        clock = FakeClock()
        holder: dict = {}

        async def judge_fn(group_id: str, bt: str, batch: list[dict]) -> dict:
            # Deliberately pick the FIRST message (1847402393) while reason mentions human pun —
            # heuristic fallback would pick 1269773125, so receiving 1847402393 proves passthrough.
            return {
                "should_reply": True,
                "target_message_id": "1847402393",
                "reason": "群友接续“没关”玩梗",
            }

        async def reply_fn(group_id, umo, prompt, token, source_event, stop_signal, target_record):
            captured_targets.append(dict(target_record))
            captured_prompts.append(prompt)
            mgr = holder["mgr"]
            mgr.on_bot_sent(
                group_id,
                "这么理直气壮啊（",
                ts=clock.now(),
                is_proactive=True,
                umo=umo,
                fu_token=token,
            )

        cfg_values = {
            "followup_backoff_seconds": [30, 60, 90],
            "followup_judge_timeout_seconds": 15,
            "followup_reply_timeout_seconds": 5,
        }
        mgr = fu.FollowUpManager(
            cfg=lambda k, d=None: cfg_values.get(k, d),
            judge_fn=judge_fn,
            reply_fn=reply_fn,
            sleep_func=clock.sleep,
            now_func=clock.now,
        )
        holder["mgr"] = mgr
        mgr.on_bot_sent("g1", bot_text, ts=clock.now(), is_proactive=True, umo="napcat:GroupMessage:g1")
        self.assertTrue(mgr.is_active("g1"))

        fed = [False]

        async def feed(secs, t):
            if not fed[0]:
                fed[0] = True
                mgr.on_user_message("g1", _msg("1847402393", "留着当纪念啊，那这串哈希对你来说就不只是几个字符了呐", "机器人乙", "3855893137", other_bot=True))
                mgr.on_user_message("g1", _msg("1269773125", "没关就是开了（", "群友甲", "111111111"))

        clock.on_sleep = feed
        task = mgr.session("g1")["task"]
        try:
            for _ in range(20):
                await asyncio.sleep(0.01)
                if captured_targets:
                    break
        finally:
            await mgr.shutdown()
            try:
                await asyncio.wait_for(task, timeout=2)
            except Exception:
                pass

        self.assertTrue(captured_targets, "follow-up reply_fn should have been called")
        self.assertEqual(captured_targets[0]["message_id"], "1847402393")
        self.assertEqual(captured_targets[0]["sender_name"], "机器人乙")
        self.assertIn("没关就是开了", captured_prompts[0])


if __name__ == "__main__":
    unittest.main()
