"""Tests for persona & interest-layer alignment without hard topic bans (v0.15.3)."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import followup as fu  # noqa: E402
import planner as pm  # noqa: E402
from main import AttentionGatePlugin  # noqa: E402


class InterestProfileTests(unittest.TestCase):
    def _plugin(self, cfg: dict) -> AttentionGatePlugin:
        p = object.__new__(AttentionGatePlugin)
        p.config = cfg
        p._states = {}
        return p

    def test_interest_profile_separates_preference_and_casual_without_banning(self) -> None:
        p = self._plugin(
            {
                "interest_groups": [
                    {"name": "解题与琢磨", "weight": 75, "keywords": ["为什么", "原理"], "proactive": True},
                    {"name": "轻松闲聊", "weight": 45, "keywords": ["梗", "笑死"], "proactive": True},
                ],
                "group_topic_schemes": [
                    {
                        "group_id": "12345",
                        "enabled": True,
                        "topics": ["AI技术|80|模型,插件", "群友日常|45|今天,好累|被动"],
                    }
                ],
            }
        )
        txt = p._planner_interest_profile("12345")
        self.assertIn("解题与琢磨(权重75", txt)
        self.assertIn("偏爱主动聊的方向", txt)
        self.assertIn("轻松闲聊(权重45", txt)
        self.assertIn("一般/随缘兴趣", txt)
        # passive group topic is included as casual topic, NOT hard-banned
        self.assertIn("群友日常", txt)
        self.assertNotIn("严禁", txt)
        self.assertIn("被动", txt)

    def test_planner_prompt_injects_interest_block_and_anti_parrot_rules(self) -> None:
        ib = "偏爱主动聊的方向：鲸鱼与摸鱼(权重70)\n本群被动/随缘话题：群友日常(权重45)"
        sp = pm.build_planner_system_prompt(
            persona="我是鲸鱼娘，喜欢海与星星", bot_names=["星澜"], interest_block=ib
        )
        self.assertIn("鲸鱼与摸鱼(权重70)", sp)
        self.assertIn("引力参考，不是话题禁区", sp)
        self.assertIn("【不是禁区】", sp)
        self.assertIn("反接梗机器", sp)
        self.assertIn("万能客套", sp)
        self.assertIn("冷场就让它冷着", sp)

    def test_planner_prompt_degrades_cleanly_when_interest_empty(self) -> None:
        sp = pm.build_planner_system_prompt(persona="普通助手", bot_names=["Bot"], interest_block="")
        self.assertNotIn("她的兴趣偏好", sp)
        self.assertIn("普通助手", sp)

    def test_followup_judge_receives_persona_and_interest_summary(self) -> None:
        sysp, _ = fu.build_judge_prompts(
            bot_names=["星澜"],
            bot_text="刚才说深海",
            batch_text="[19:00 群友] 深海里面有什么",
            persona="嘴硬心软的鲸鱼娘",
            interest_summary="偏爱：鲸鱼与深海",
        )
        self.assertIn("嘴硬心软的鲸鱼娘", sysp)
        self.assertIn("鲸鱼与深海", sysp)

    def test_schema_72_keys_all_grouped_and_no_removed_dead_keys(self) -> None:
        sc = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8-sig"))
        self.assertEqual(len(sc), 72)
        for gone in ("followup_judge_timeout_seconds", "send_gate_revalidate_proactive", "send_gate_revalidate_failure_policy", "api_key", "model", "judge_questions"):
            self.assertNotIn(gone, sc)
        for k, v in sc.items():
            self.assertTrue(str(v.get("description") or "").startswith("【"), f"{k} missing group prefix")
            self.assertNotIn("Jev", json.dumps(v, ensure_ascii=False), f"{k} still mentions Jev")


if __name__ == "__main__":
    unittest.main()
