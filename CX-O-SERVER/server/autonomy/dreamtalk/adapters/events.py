"""DreamTalk 事件出口适配器：默认空实现与 CX-O WebSocket 广播。

事件载荷只含会话状态与回合，不含梦外上下文；推送失败仅告警，不影响梦境推进。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict

logger = logging.getLogger(__name__)


class NullEventSink:
    """默认事件出口：静默丢弃事件。"""

    async def emit(self, event_type: str, data: Dict[str, Any]) -> None:
        """空实现，不推送任何事件。"""
        return None


class WSEventSink:
    """把 DreamTalk 事件转发到 CX-O WebSocket 管理器。

    Args:
        ws_manager: 具备 ``async broadcast(message)`` 的 WebSocket 管理器
    """

    def __init__(self, ws_manager: Any):
        self._ws_manager = ws_manager

    async def emit(self, event_type: str, data: Dict[str, Any]) -> None:
        """广播 ``{"type": event_type, "data": data}``；异常隔离只告警。"""
        try:
            await self._ws_manager.broadcast(
                {"type": str(event_type), "data": dict(data or {})}
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 事件推送失败不得影响梦境
            logger.warning("梦境事件推送失败: %s (%s)", event_type, exc)
