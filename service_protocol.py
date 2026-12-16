"""AttentionGate 官方插件间服务协议（AstrBot 4.30.4+）。"""

from __future__ import annotations

from typing import Any, Protocol

try:
    from .service_compat import service_contract
except ImportError:  # pragma: no cover - 顶层测试导入兜底
    from service_compat import service_contract  # type: ignore[no-redef]


@service_contract("sendgate-control")
class SendGateControlService(Protocol):
    """供撤回取消、观测等插件控制与查询发送门控缓冲。"""

    async def drop_buffered_message(self, session_id: str, message_id: str) -> bool:
        """从发送门控缓冲和未回复记录中移除已撤回的消息。"""
        ...

    async def stats(self) -> dict[str, Any]:
        """返回发送门控当前运行统计快照。"""
        ...
