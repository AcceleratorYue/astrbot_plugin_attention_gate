"""阻止 AstrBot 原生 follow-up 抢在发送门控合并之前消费私聊消息。

AstrBot 4.29.x 会在 ``OnWaitingLLMRequestEvent`` 之前把同一发送者的新消息
capture 进正在运行的 Agent 轮次；4.30 起 capture 改为 runtime steering：
新消息会打断当前生成并在同一轮里重新请求模型。两条路径下被 capture 的消息
都不会再产生独立 LLM 请求，因此也不会经过本插件的发送门控。

但只有“发送门控还捏着 root 请求、尚未释放给模型”的这段时间需要拦截：
此时新消息应该作为 follower 交给门控合并进同一个请求，避免 steering 提前
把它吃掉、门控永远看不到。root 一旦释放、模型开始生成，就应该放行框架
steering，让追加消息合并进当前轮次（只回一条），而不是排成下一轮。

处理方式：
- 私聊消息在插件消息处理器里检查门控窗口：只有窗口内还有未释放的 root 时
  才给事件打 extra 标记；
- 对 AstrBot 的 ``try_capture_follow_up`` 做一次幂等包装：带标记时返回 None，
  让消息按正常流程进入 ``OnWaitingLLMRequestEvent``，由发送门控合并；
- 没有标记时完全走原逻辑（4.30 下即 steering 合并进当前轮）。

包装只在插件启用时安装；没有标记时完全走原逻辑，因此不会影响未启用私聊门控
或其它插件的正常 follow-up。
"""

from __future__ import annotations

from typing import Any, Callable

from astrbot.api import logger

BLOCK_FOLLOWUP_EXTRA = "_attention_gate_block_native_followup"
_GUARD_VERSION = 1
_MARKER_ATTR = "_attention_gate_followup_guard_version"
_PREDICATE_ATTR = "_attention_gate_followup_block_predicate"

CapturePredicate = Callable[[Any], bool]


def should_mark_private_followup(
    *,
    enabled: bool,
    gate_mode: str,
    send_gate_enable: bool,
    enforce_private: bool,
    block_enabled: bool,
    window_pending: bool,
) -> bool:
    """只有门控窗口仍需要合并私聊消息时才阻止原生 capture。"""

    return bool(
        enabled
        and block_enabled
        and send_gate_enable
        and enforce_private
        and gate_mode == "enforce"
        and window_pending
    )


def guard_capture(
    event: Any,
    original: Callable[..., Any],
    *args: Any,
    predicate: CapturePredicate | None = None,
    **kwargs: Any,
) -> Any:
    """包装后的 capture 入口：门控仍在等合并时交回正常请求流程。"""

    try:
        blocked = bool(event.get_extra(BLOCK_FOLLOWUP_EXTRA))
        if blocked and predicate is not None:
            # 事件打标到真正 capture 之间可能刚好释放了 root，重新确认一次。
            blocked = bool(predicate(event))
    except Exception:
        blocked = False
    if blocked:
        logger.info(
            "[attention_gate] 发送窗口仍在合并，阻止 steering 消费私聊消息: umo=%s",
            getattr(event, "unified_msg_origin", ""),
        )
        return None
    return original(event, *args, **kwargs)


def install_guard(
    *,
    internal_module: Any = None,
    follow_up_module: Any = None,
    predicate: CapturePredicate | None = None,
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
        # 插件热重载：包装函数还在进程里，只更新判断谓词即可，避免重复套娃。
        try:
            setattr(original, _PREDICATE_ATTR, predicate)
        except Exception:
            pass
        return True

    def guarded(event: Any, *args: Any, **kwargs: Any) -> Any:
        current = getattr(guarded, _PREDICATE_ATTR, predicate)
        return guard_capture(event, original, *args, predicate=current, **kwargs)

    setattr(guarded, _MARKER_ATTR, _GUARD_VERSION)
    setattr(guarded, _PREDICATE_ATTR, predicate)
    internal_module.try_capture_follow_up = guarded
    try:
        follow_up_module.try_capture_follow_up = guarded
    except Exception:
        pass
    setattr(internal_module, _MARKER_ATTR, _GUARD_VERSION)
    logger.info(
        "[attention_gate] 已启用私聊 follow-up 保护（门控窗口内阻止 capture，"
        "窗口外放行 steering）"
    )
    return True
