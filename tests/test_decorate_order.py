"""on_decorating_result 排序回归：主动提及 hook 必须排在 smart_reply_tag 之后、precheck 之前。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from astrbot.core.star.star_handler import star_handlers_registry  # noqa: E402

import main  # noqa: E402,F401  # 触发 handler 注册

# 外部插件 astrbot_plugin_smart_reply_tag 的 on_decorating_result 约定值
SMART_REPLY_TAG_PRIORITY = 100000
PRECHECK_PRIORITY = 90000


def _priority(name: str) -> int:
    for handler in star_handlers_registry:
        if (
            getattr(handler, "handler_name", "") == name
            and getattr(handler, "handler_module_path", "") == "main"
        ):
            return int((getattr(handler, "extras_configs", {}) or {}).get("priority", 0))
    raise AssertionError(f"handler not found: {name}")


class DecorateOrderTests(unittest.TestCase):
    def test_proactive_mention_runs_after_smart_reply_tag(self) -> None:
        priority = _priority("apply_proactive_mention")
        self.assertLess(priority, SMART_REPLY_TAG_PRIORITY)
        self.assertGreater(priority, PRECHECK_PRIORITY)

    def test_precheck_priority_unchanged(self) -> None:
        self.assertEqual(_priority("precheck_outgoing_result"), PRECHECK_PRIORITY)


if __name__ == "__main__":
    unittest.main()
