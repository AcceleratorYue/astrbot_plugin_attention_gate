"""发送前复核（precheck）测试。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from send_gate.precheck import (  # noqa: E402
    ACTION_DROP,
    ACTION_KEEP,
    ACTION_STRIP_QUOTE,
    evaluate_precheck,
)


def _run(**kwargs):
    base = {
        "target_message_id": "m1",
        "completion_text": "这个先清缓存再重启就行",
        "quote_target_id": "m1",
    }
    base.update(kwargs)
    return evaluate_precheck(**base)


class PrecheckTests(unittest.TestCase):
    def test_duplicate_target_drops(self) -> None:
        outcome = _run(duplicate_target=True)
        self.assertEqual(outcome["action"], ACTION_DROP)
        self.assertIn("duplicate_target", outcome["reasons"])

    def test_recalled_target_strips_quote(self) -> None:
        outcome = _run(recalled=True)
        self.assertEqual(outcome["action"], ACTION_STRIP_QUOTE)
        self.assertIn("target_recalled", outcome["reasons"])

    def test_recalled_target_can_drop(self) -> None:
        outcome = _run(
            recalled=True,
            policies={"recall": "drop"},
        )
        self.assertEqual(outcome["action"], ACTION_DROP)

    def test_recalled_target_without_quote_keeps(self) -> None:
        outcome = _run(recalled=True, quote_target_id="")
        self.assertEqual(outcome["action"], ACTION_KEEP)

    def test_already_answered_supplement_is_kept(self) -> None:
        outcome = _run(
            answer_texts=["先点设置，再把缓存清掉"],
            completion_text="补充一下，清完缓存最好重启一次",
        )
        self.assertEqual(outcome["action"], ACTION_KEEP)
        self.assertIn("already_answered", " ".join(outcome["reasons"]))

    def test_already_answered_duplicate_is_dropped(self) -> None:
        outcome = _run(
            answer_texts=["先清缓存再重启"],
            completion_text="先清缓存再重启",
        )
        self.assertEqual(outcome["action"], ACTION_DROP)
        self.assertIn("duplicate_answer", outcome["reasons"])

    def test_answered_policy_drop(self) -> None:
        outcome = _run(
            answer_texts=["完全不同的回答内容"],
            policies={"answered": "drop"},
        )
        self.assertEqual(outcome["action"], ACTION_DROP)

    def test_closed_topic_drops(self) -> None:
        outcome = _run(closed=True)
        self.assertEqual(outcome["action"], ACTION_DROP)

    def test_closed_keep_policy(self) -> None:
        outcome = _run(closed=True, policies={"closed": "keep"})
        self.assertEqual(outcome["action"], ACTION_KEEP)

    def test_new_message_default_guard_keeps_normal_additions(self) -> None:
        outcome = _run(new_message_count=2)
        self.assertEqual(outcome["action"], ACTION_KEEP)
        self.assertEqual(outcome["details"].get("guard_on_new"), "keep_natural")

    def test_explicit_revalidate_policy_still_only_records(self) -> None:
        outcome = _run(new_message_count=2, policies={"new_message": "revalidate"})
        self.assertEqual(outcome["action"], ACTION_KEEP)
        self.assertIn("revalidate_recorded", outcome["reasons"])

    def test_similarity_is_reported(self) -> None:
        outcome = _run(
            answer_texts=["先清缓存再重启"],
            completion_text="先清缓存再重启吧",
        )
        self.assertIn("max_answer_similarity", outcome["details"])
        self.assertGreaterEqual(outcome["details"]["max_answer_similarity"], 0.5)


if __name__ == "__main__":
    unittest.main()
