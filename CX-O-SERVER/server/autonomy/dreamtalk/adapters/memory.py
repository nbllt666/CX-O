"""DreamTalk 记忆源适配器：CX-O 只读采集器兼容层与测试用手动素材源。

``CXOMemorySource`` 包装 ``DreamMaterialCollector``，在入睡时只读采集一次快照；
梦境回合期间不再访问记忆库 / 图谱。采集失败降级为空素材，不阻断入睡。
``ManualMemorySource`` 仅供测试或服务内注入，API 不可达。
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import logging
from typing import Any, List, Mapping, Optional

from ..core.models import Emotion, MemoryMaterial

logger = logging.getLogger(__name__)


class CXOMemorySource:
    """把 CX-O 梦境素材采集快照映射为 ``MemoryMaterial``。

    Args:
        collector: 具备 ``collect(agent_id)`` 的素材采集器（同步或异步均可）
    """

    def __init__(self, collector: Any):
        self._collector = collector

    async def collect(self, agent_id: str = "default") -> MemoryMaterial:
        """只读采集一次快照；异常或非法快照返回空素材。"""
        try:
            snapshot = self._collector.collect(agent_id or "default")
            if inspect.isawaitable(snapshot):
                snapshot = await snapshot
            return _snapshot_to_material(snapshot)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 采集失败降级为空素材
            logger.warning("CX-O 记忆采集失败，返回空素材: %s", exc)
            return MemoryMaterial(source="cxo")


class ManualMemorySource:
    """手动记忆源：返回构造时给定素材的副本（仅测试 / 服务内注入）。"""

    def __init__(self, material: Optional[MemoryMaterial] = None):
        self._material = material or MemoryMaterial(source="manual")

    async def collect(self, agent_id: str = "default") -> MemoryMaterial:
        """返回素材副本，避免调用方修改共享快照。"""
        return copy.deepcopy(self._material)


def _snapshot_to_material(snapshot: Any) -> MemoryMaterial:
    """兼容 dataclass 与 dict 两种快照形态，映射为记忆素材。"""
    memories = _field(snapshot, "memories", []) or []
    entities = _field(snapshot, "isolated_entities", None)
    if entities is None:
        entities = _field(snapshot, "entities", []) or []
    baseline = _field(snapshot, "emotion_baseline", None)
    return MemoryMaterial(
        day_memories=_memory_lines(memories),
        entities=[str(entity).strip() for entity in entities if str(entity).strip()],
        emotion=_emotion_from_baseline(baseline),
        source="cxo",
    )


def _field(obj: Any, name: str, default: Any) -> Any:
    """兼容 dict 与 dataclass / 普通对象的字段读取。"""
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _memory_lines(memories: Any) -> List[str]:
    """把记忆条目映射为 ``memories[*].content`` 文本列表。"""
    lines: List[str] = []
    for memory in memories or []:
        if isinstance(memory, Mapping):
            content = str(memory.get("content") or "").strip()
        else:
            content = str(memory or "").strip()
        if content:
            lines.append(content)
    return lines


def _emotion_from_baseline(value: Any) -> Emotion:
    """把情绪基调（dict / 数值 / None）映射为 ``Emotion``。"""
    if isinstance(value, Mapping):
        return Emotion(
            valence=_to_float(value.get("valence"), 0.0),
            arousal=_to_float(value.get("arousal"), 0.0),
        ).clamped()
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return Emotion()
    return Emotion(valence=_to_float(value, 0.0), arousal=0.0).clamped()


def _to_float(value: Any, default: float) -> float:
    """安全转浮点，失败返回默认值。"""
    try:
        return float(value)
    except (TypeError, ValueError):
        return default
