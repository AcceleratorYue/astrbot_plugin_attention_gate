"""阻止 AstrBot 原生 follow-up capture 在私聊中绕过发送门控。

AstrBot 4.29.x 会在 ``OnWaitingLLMRequestEvent`` 之前把同一发送者的新消息
capture 进正在运行的 Agent 轮次；被消费的消息不会再产生 LLM 请求，因此也
不会经过本插件的发送门控。私聊是一对一且发送者恒定，最容易命中这条路径。

处理方式：
- 私聊事件在插件消息处理器里先打一个 extra 标记；
- 对 AstrBot 的 ``try_capture_follow_up`` 做一次幂等包装，看到标记就返回 None，
  让消息按正常流程进入 ``OnWaitingLLMRequestEvent``，由发送门控接管。

包装只在插件启用时安装；没有标记时完全走原逻辑，因此不会影响未启用私聊门控
或其它插件的正常 follow-up。
"""

from __future__ import annotations

from typing import Any, Callable

from astrbot.api import logger

BLOCK_FOLLOWUP_EXTRA = "_attention_gate_block_native_followup"
_GUARD_VERSION = 1
_MARKER_ATTR = "_attention_gate_followup_guard_version"


def should_mark_private_followup(
    *,
    enabled: bool,
    gate_mode: str,
    send_gate_enable: bool,
    enforce_private: bool,
    block_enabled: bool,
) -> bool:
    """只有真正会拦截私聊时才阻止原生 capture。"""

    return bool(
        enabled
        and block_enabled
        and send_gate_enable
        and enforce_private
        and gate_mode == "enforce"
    )


def guard_capture(
    event: Any,
    original: Callable[[Any], Any],
) -> Any:
    """包装后的 capture 入口：带标记的事件交回正常请求流程。"""

    try:
        if event.get_extra(BLOCK_FOLLOWUP_EXTRA):
            logger.info(
                "[attention_gate] 阻止原生 follow-up capture，交回发送门控: umo=%s",
                getattr(event, "unified_msg_origin", ""),
            )
            return None
    except Exception:
        pass
    return original(event)


def install_guard(
    *,
    internal_module: Any = None,
    follow_up_module: Any = None,
) -> bool:
    """幂等安装 follow-up capture 包装，返回是否可用。"""

    try:
        if internal_module is None:
            from astrbot.core.pipeline.process_stage.method.agent_sub_stages import (
                internal as internal_module,
            )
        if follow_up_module is None:
            from astrbot.core.pipeline.process_stage import (
                follow_up as follow_up_module,
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("[attention_gate] 无法安装 follow-up 保护: %s", exc)
        return False

    original = getattr(internal_module, "try_capture_follow_up", None)
    if not callable(original):
        logger.warning("[attention_gate] follow-up API 不存在，跳过保护安装")
        return False
    if getattr(original, _MARKER_ATTR, 0) == _GUARD_VERSION:
        return True

    def guarded(event: Any) -> Any:
        return guard_capture(event, original)

    setattr(guarded, _MARKER_ATTR, _GUARD_VERSION)
    internal_module.try_capture_follow_up = guarded
    try:
        follow_up_module.try_capture_follow_up = guarded
    except Exception:
        pass
    setattr(internal_module, _MARKER_ATTR, _GUARD_VERSION)
    logger.info("[attention_gate] 已启用私聊 follow-up capture 保护")
    return True
