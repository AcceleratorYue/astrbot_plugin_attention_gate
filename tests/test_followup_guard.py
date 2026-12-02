"""私聊原生 follow-up capture 绕过保护测试。"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from astrbot.core.star.star_handler import (  # noqa: E402
    EventType,
    star_handlers_registry,
)

from main import AttentionGatePlugin  # noqa: E402
from send_gate.followup_guard import (  # noqa: E402
    BLOCK_FOLLOWUP_EXTRA,
    guard_capture,
    install_guard,
    should_mark_private_followup,
)


class FakeConfig:
    def __init__(self, values: dict | None = None) -> None:
        self.values = values or {}

    def get(self, key, default=None):
        return self.values.get(key, default)


class FakeEvent:
    def __init__(self, *, private: bool = True) -> None:
        self.extras: dict = {}
        self.private = private

    def is_private_chat(self) -> bool:
        return self.private

    def get_extra(self, key, default=None):
        return self.extras.get(key, default)

    def set_extra(self, key, value) -> None:
        self.extras[key] = value


class GuardFunctionTests(unittest.TestCase):
    def test_marked_event_is_not_captured(self) -> None:
        event = FakeEvent()
        event.set_extra(BLOCK_FOLLOWUP_EXTRA, True)
        called = []
        self.assertIsNone(guard_capture(event, lambda _e: called.append(1)))
        self.assertEqual(called, [])

    def test_unmarked_event_uses_original(self) -> None:
        event = FakeEvent()
        self.assertEqual(guard_capture(event, lambda e: ("ok", e)), ("ok", event))

    def test_should_mark_only_for_private_enforce(self) -> None:
        base = dict(
            enabled=True,
            gate_mode="enforce",
            send_gate_enable=True,
            enforce_private=True,
            block_enabled=True,
        )
        self.assertTrue(should_mark_private_followup(**base))
        for key, value in (
            ("enabled", False),
            ("gate_mode", "shadow"),
            ("send_gate_enable", False),
            ("enforce_private", False),
            ("block_enabled", False),
        ):
            values = dict(base)
            values[key] = value
            self.assertFalse(should_mark_private_followup(**values), key)

    def test_install_guard_is_idempotent_and_honors_marker(self) -> None:
        class FakeInternal:
            @staticmethod
            def try_capture_follow_up(event):
                return ("captured", event)

        class FakeFollowUp:
            @staticmethod
            def try_capture_follow_up(event):
                return ("captured", event)

        internal = FakeInternal()
        follow_up = FakeFollowUp()
        self.assertTrue(
            install_guard(
                internal_module=internal,
                follow_up_module=follow_up,
            )
        )
        first = internal.try_capture_follow_up
        self.assertEqual(getattr(first, "_attention_gate_followup_guard_version", 0), 1)
        event = FakeEvent()
        event.set_extra(BLOCK_FOLLOWUP_EXTRA, True)
        self.assertIsNone(internal.try_capture_follow_up(event))
        plain = FakeEvent()
        self.assertEqual(internal.try_capture_follow_up(plain), ("captured", plain))
        # 再次安装不应重复包装。
        self.assertTrue(
            install_guard(
                internal_module=internal,
                follow_up_module=follow_up,
            )
        )
        self.assertIs(internal.try_capture_follow_up, first)


class PluginHandlerTests(unittest.IsolatedAsyncioTestCase):
    def _plugin(self, values: dict) -> AttentionGatePlugin:
        plugin = object.__new__(AttentionGatePlugin)
        plugin.config = FakeConfig(values)
        return plugin

    async def test_private_enforce_marks_event(self) -> None:
        plugin = self._plugin(
            {
                "enable": True,
                "gate_mode": "enforce",
                "send_gate_enable": True,
                "send_gate_enforce_private": True,
                "send_gate_block_native_followup_private": True,
            }
        )
        event = FakeEvent(private=True)
        await plugin.mark_private_followup_guard(event)
        self.assertTrue(event.get_extra(BLOCK_FOLLOWUP_EXTRA))

    async def test_shadow_or_group_does_not_mark(self) -> None:
        plugin = self._plugin(
            {
                "enable": True,
                "gate_mode": "shadow",
                "send_gate_enable": True,
                "send_gate_enforce_private": True,
            }
        )
        event = FakeEvent(private=True)
        await plugin.mark_private_followup_guard(event)
        self.assertIsNone(event.get_extra(BLOCK_FOLLOWUP_EXTRA))

        plugin = self._plugin(
            {
                "enable": True,
                "gate_mode": "enforce",
                "send_gate_enable": True,
                "send_gate_enforce_private": True,
            }
        )
        group_event = FakeEvent(private=False)
        await plugin.mark_private_followup_guard(group_event)
        self.assertIsNone(group_event.get_extra(BLOCK_FOLLOWUP_EXTRA))

    async def test_block_disabled_restores_native_behavior(self) -> None:
        plugin = self._plugin(
            {
                "enable": True,
                "gate_mode": "enforce",
                "send_gate_enable": True,
                "send_gate_enforce_private": True,
                "send_gate_block_native_followup_private": False,
            }
        )
        event = FakeEvent(private=True)
        await plugin.mark_private_followup_guard(event)
        self.assertIsNone(event.get_extra(BLOCK_FOLLOWUP_EXTRA))

    def test_handler_is_registered(self) -> None:
        handlers = star_handlers_registry.get_handlers_by_event_type(
            EventType.AdapterMessageEvent
        )
        names = {handler.handler_name for handler in handlers}
        self.assertIn("mark_private_followup_guard", names)

    def test_schema_has_block_switch(self) -> None:
        schema = json.loads(
            (ROOT / "_conf_schema.json").read_text(encoding="utf-8")
        )
        self.assertIn("send_gate_block_native_followup_private", schema)
        self.assertIs(
            schema["send_gate_block_native_followup_private"]["default"], True
        )


if __name__ == "__main__":
    unittest.main()
