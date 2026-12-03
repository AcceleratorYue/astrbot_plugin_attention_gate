"""私聊原生 follow-up / steering 保护测试。"""

from __future__ import annotations

import json
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from astrbot.core.star.star_handler import (  # noqa: E402
    EventType,
    star_handlers_registry,
)

from main import AttentionGatePlugin  # noqa: E402
from send_gate.dryrun import SendGateObserver, _Lane  # noqa: E402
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


class FakeLogger:
    def debug(self, *args, **kwargs):
        pass

    def info(self, *args, **kwargs):
        pass

    def warning(self, *args, **kwargs):
        pass


class FakeEvent:
    def __init__(self, *, private: bool = True) -> None:
        self.extras: dict = {}
        self.private = private
        self.unified_msg_origin = "test:PrivateMessage:u1"

    def is_private_chat(self) -> bool:
        return self.private

    def get_sender_id(self):
        return "u1"

    def get_extra(self, key, default=None):
        return self.extras.get(key, default)

    def set_extra(self, key, value) -> None:
        self.extras[key] = value


class FakeSendGate:
    def __init__(self, pending: bool) -> None:
        self.pending = pending

    def has_pending_window(self, umo: str, sender_id: str) -> bool:
        return self.pending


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

    def test_marked_event_is_released_when_predicate_says_window_closed(self) -> None:
        event = FakeEvent()
        event.set_extra(BLOCK_FOLLOWUP_EXTRA, True)
        called = []
        self.assertEqual(
            guard_capture(
                event,
                lambda e: ("ok", e),
                predicate=lambda _e: False,
            ),
            ("ok", event),
        )
        self.assertEqual(called, [])

    def test_should_mark_only_for_private_enforce_with_pending_window(self) -> None:
        base = dict(
            enabled=True,
            gate_mode="enforce",
            send_gate_enable=True,
            enforce_private=True,
            block_enabled=True,
            window_pending=True,
        )
        self.assertTrue(should_mark_private_followup(**base))
        for key, value in (
            ("enabled", False),
            ("gate_mode", "shadow"),
            ("send_gate_enable", False),
            ("enforce_private", False),
            ("block_enabled", False),
            ("window_pending", False),
        ):
            values = dict(base)
            values[key] = value
            self.assertFalse(should_mark_private_followup(**values), key)

    def test_install_guard_is_idempotent_and_honors_marker(self) -> None:
        class FakeInternal:
            @staticmethod
            def try_capture_follow_up(event, turn=None):
                return ("captured", event, turn)

        class FakeFollowUp:
            @staticmethod
            def try_capture_follow_up(event, turn=None):
                return ("captured", event, turn)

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
        self.assertEqual(
            internal.try_capture_follow_up(plain, "turn"), ("captured", plain, "turn")
        )
        # 再次安装不应重复包装。
        self.assertTrue(
            install_guard(
                internal_module=internal,
                follow_up_module=follow_up,
            )
        )
        self.assertIs(internal.try_capture_follow_up, first)

    def test_install_guard_updates_predicate(self) -> None:
        class FakeInternal:
            @staticmethod
            def try_capture_follow_up(event, turn=None):
                return ("captured", event)

        internal = FakeInternal()
        self.assertTrue(
            install_guard(
                internal_module=internal,
                follow_up_module=internal,
                predicate=lambda _e: True,
            )
        )
        event = FakeEvent()
        event.set_extra(BLOCK_FOLLOWUP_EXTRA, True)
        self.assertIsNone(internal.try_capture_follow_up(event))
        # 热重载只更新谓词，不重复套娃。
        self.assertTrue(
            install_guard(
                internal_module=internal,
                follow_up_module=internal,
                predicate=lambda _e: False,
            )
        )
        self.assertEqual(internal.try_capture_follow_up(event), ("captured", event))


class PendingWindowTests(unittest.TestCase):
    def _observer(self) -> SendGateObserver:
        return SendGateObserver(
            config=FakeConfig({"send_gate_max_window_seconds": 20}),
            data_dir_getter=lambda: Path("."),
            logger=FakeLogger(),
        )

    def _lane(self, **kwargs) -> _Lane:
        now = time.time()
        values = dict(
            key="test:PrivateMessage:u1|u1",
            first_at=now,
            last_at=now,
            count=1,
            root_message_id="m1",
            last_kind="chat_private",
        )
        values.update(kwargs)
        return _Lane(**values)

    def test_pending_only_before_root_release(self) -> None:
        observer = self._observer()
        key = "test:PrivateMessage:u1|u1"
        observer._lanes[key] = self._lane()
        self.assertTrue(observer.has_pending_window("test:PrivateMessage:u1", "u1"))
        observer._lanes[key].root_seen_llm = True
        self.assertFalse(observer.has_pending_window("test:PrivateMessage:u1", "u1"))

    def test_missing_or_expired_window_is_not_pending(self) -> None:
        observer = self._observer()
        self.assertFalse(observer.has_pending_window("test:PrivateMessage:u1", "u1"))
        key = "test:PrivateMessage:u1|u1"
        observer._lanes[key] = self._lane(first_at=time.time() - 60)
        self.assertFalse(observer.has_pending_window("test:PrivateMessage:u1", "u1"))
        self.assertFalse(observer.has_pending_window("", "u1"))


class PluginHandlerTests(unittest.IsolatedAsyncioTestCase):
    def _plugin(self, values: dict, *, pending: bool = True) -> AttentionGatePlugin:
        plugin = object.__new__(AttentionGatePlugin)
        plugin.config = FakeConfig(values)
        plugin._send_gate = FakeSendGate(pending)
        return plugin

    async def test_private_enforce_marks_event_while_pending(self) -> None:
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

    async def test_window_released_allows_native_steering(self) -> None:
        plugin = self._plugin(
            {
                "enable": True,
                "gate_mode": "enforce",
                "send_gate_enable": True,
                "send_gate_enforce_private": True,
                "send_gate_block_native_followup_private": True,
            },
            pending=False,
        )
        event = FakeEvent(private=True)
        await plugin.mark_private_followup_guard(event)
        self.assertIsNone(event.get_extra(BLOCK_FOLLOWUP_EXTRA))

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
        schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        self.assertIn("send_gate_block_native_followup_private", schema)
        self.assertIs(
            schema["send_gate_block_native_followup_private"]["default"], True
        )


if __name__ == "__main__":
    unittest.main()
