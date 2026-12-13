"""Dream 章节切分与「章节级方向绑定」纯逻辑（T7b / spec AC-16）。

本模块只做两件事，且**不产生任何 I/O**：

1. 按配置规则把一段梦境回合序列切成 ``chapter``（每 N 回合 / 剧情转折 / 情绪转折阈值），
   拐点关闭时整篇一个 chapter；
2. 在每章开始时经注入的判定 callable 取一次方向/强度并缓存，章内复用；判定缺失或失败
   时回退上一章绑定或 ``null``，绝不阻断梦境生成。

口径：
- 回合位置用 **0 基位置索引**（``start_turn`` / ``end_turn``），与 ``Turn.seq``（1 基）差 1。
- 拐点判据基于"已生成回合"：位置 ``i`` 是否开新章，由位置 ``i-1`` 的回合内容（剧情标记）
  与 ``i-2 → i-1`` 的情绪跳变（情绪阈值）决定，因此判定可以在生成 ``i`` 之前完成。
- 触发优先级：``emotion_turn`` > ``plot_turn`` > ``turn_count``；首章固定 ``session_start``。
- 判定 callable 协议：``decider(payload: dict) -> Mapping``，期望返回
  ``direction`` / ``intensity`` / ``knob`` / ``intent_id``（兼容 ``dir_id`` / ``emotion_word``
  与 ``intent.intent_id``）；返回非映射、缺字段或抛异常都按"判定不可用"降级。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

__all__ = [
    "CHAPTER_TRIGGER_EMOTION_TURN",
    "CHAPTER_TRIGGER_PLOT_TURN",
    "CHAPTER_TRIGGER_SESSION_START",
    "CHAPTER_TRIGGER_TURN_COUNT",
    "CHAPTER_TRIGGER_WHOLE_SESSION",
    "ChapterBinder",
    "ChapterBinding",
    "ChapterRule",
    "DreamChapter",
    "next_chapter",
    "split_chapters",
]

#: 首章触发：会话开始
CHAPTER_TRIGGER_SESSION_START = "session_start"
#: 拐点关闭：整篇一个方向
CHAPTER_TRIGGER_WHOLE_SESSION = "whole_session"
#: 每 N 回合触发
CHAPTER_TRIGGER_TURN_COUNT = "turn_count"
#: 剧情转折（上一回合命中标记）
CHAPTER_TRIGGER_PLOT_TURN = "plot_turn"
#: 情绪转折（上一回合相对更早回合的效价+唤醒跳变超阈值）
CHAPTER_TRIGGER_EMOTION_TURN = "emotion_turn"

#: 默认剧情转折标记（可在配置中整体覆盖）
DEFAULT_PLOT_MARKERS: Tuple[str, ...] = (
    "忽然",
    "突然",
    "猛然",
    "转身",
    "坠落",
    "醒来",
    "推开门",
)

#: 判定来源标注
SOURCE_DECIDER = "decider"
SOURCE_DECIDER_UNAVAILABLE = "decider_unavailable"
SOURCE_DECIDER_INVALID = "decider_invalid"
SOURCE_DECIDER_FAILED = "decider_failed"
SOURCE_FALLBACK_PREVIOUS = "fallback_previous"
SOURCE_WHOLE_SESSION = "whole_session"


@dataclass(frozen=True)
class ChapterRule:
    """章节拐点规则（可整体从配置映射构造，非法值归一而非抛错）。

    Args:
        enabled: 拐点开关；``False`` 时整篇一个 chapter、一个方向
        turns_per_chapter: 每 N 回合强制切章（最小 1）
        plot_markers: 剧情转折标记；上一回合内容命中即切章
        emotion_turn_threshold: 情绪转折阈值（|Δvalence| + |Δarousal|，收拢到 0~2）
    """

    enabled: bool = True
    turns_per_chapter: int = 4
    plot_markers: Tuple[str, ...] = DEFAULT_PLOT_MARKERS
    emotion_turn_threshold: float = 0.45

    def __post_init__(self) -> None:
        """归一字段：开关布尔化、N ≥ 1、阈值 0~2、标记去空去重保序。"""
        object.__setattr__(self, "enabled", bool(self.enabled))
        try:
            turns = int(self.turns_per_chapter)
        except (TypeError, ValueError):
            turns = 4
        object.__setattr__(self, "turns_per_chapter", max(1, turns))
        markers: List[str] = []
        source_markers = (
            (self.plot_markers,) if isinstance(self.plot_markers, str) else (self.plot_markers or ())
        )
        for marker in source_markers:
            text = str(marker or "").strip()
            if text and text not in markers:
                markers.append(text)
        object.__setattr__(self, "plot_markers", tuple(markers))
        object.__setattr__(
            self, "emotion_turn_threshold", _clamp(_as_float(self.emotion_turn_threshold, 0.45), 0.0, 2.0)
        )

    @classmethod
    def from_mapping(cls, raw: Any) -> "ChapterRule":
        """从配置映射构造；非映射按默认规则。"""
        if not isinstance(raw, Mapping):
            return cls()
        markers = raw.get("plot_markers")
        if isinstance(markers, str):
            markers = (markers,)
        elif not isinstance(markers, (list, tuple)):
            markers = DEFAULT_PLOT_MARKERS
        return cls(
            enabled=raw.get("enabled", True),
            turns_per_chapter=raw.get("turns_per_chapter", 4),
            plot_markers=tuple(markers),
            emotion_turn_threshold=raw.get("emotion_turn_threshold", 0.45),
        )

    def to_dict(self) -> Dict[str, Any]:
        """转为 JSON 友好字典（写章节记录与配置回显）。"""
        return {
            "enabled": self.enabled,
            "turns_per_chapter": self.turns_per_chapter,
            "plot_markers": list(self.plot_markers),
            "emotion_turn_threshold": self.emotion_turn_threshold,
        }


@dataclass(frozen=True)
class DreamChapter:
    """一个梦境章节：章节号、起止回合位置与触发规则。

    ``end_turn`` 为 ``None`` 表示该章仍在进行（尚未被下一章顶替或梦境未结束）。
    """

    chapter_id: str
    start_turn: int
    end_turn: Optional[int]
    trigger: str

    def to_dict(self) -> Dict[str, Any]:
        """转为 JSON 友好字典。"""
        return {
            "chapter_id": self.chapter_id,
            "start_turn": int(self.start_turn),
            "end_turn": None if self.end_turn is None else int(self.end_turn),
            "trigger": str(self.trigger),
        }


@dataclass(frozen=True)
class ChapterBinding:
    """章节级方向绑定记录：一章一条，章内稳定。

    Args:
        chapter_id / start_turn / end_turn / trigger: 章节结构
        direction: 方向标识（情绪词 / dir_id）；``None`` = 未绑定（注入 null）
        intensity: 情绪强度（0~1）
        knob: 注入强度旋钮（0~1）
        intent_id: CX-S 签发的 intent 标识（无判定时为 ``None``）
        fallback: 是否走了回退路径（判定失败或缺失）
        source: 绑定来源（见 ``SOURCE_*``）
    """

    chapter_id: str
    start_turn: int
    end_turn: Optional[int]
    trigger: str
    direction: Optional[str] = None
    intensity: float = 0.0
    knob: float = 0.0
    intent_id: Optional[str] = None
    fallback: bool = False
    source: str = SOURCE_DECIDER

    def to_dict(self) -> Dict[str, Any]:
        """转为 JSON 友好字典（章节记录落盘口径）。"""
        return {
            "chapter_id": str(self.chapter_id),
            "start_turn": int(self.start_turn),
            "end_turn": None if self.end_turn is None else int(self.end_turn),
            "trigger": str(self.trigger),
            "direction": self.direction,
            "intensity": float(self.intensity),
            "knob": float(self.knob),
            "intent_id": self.intent_id,
            "fallback": bool(self.fallback),
            "source": str(self.source),
        }


def split_chapters(
    turns: Sequence[Any],
    *,
    rule: Optional[ChapterRule] = None,
    session_id: str = "",
    emotions: Optional[Sequence[Optional[Mapping[str, Any]]]] = None,
) -> List[DreamChapter]:
    """把一段回合序列切成章节列表（末章 ``end_turn`` 为最后一个位置）。

    Args:
        turns: 回合序列；元素可为 ``Turn`` 或含 ``speaker`` / ``content`` 的映射
        rule: 拐点规则；缺省 ``ChapterRule()``
        session_id: 章节号前缀（``<session>:c1``）
        emotions: 与回合对齐的逐回合情绪快照（``{"valence", "arousal"}``）；
            缺省时情绪转折规则不生效（无证据不切章）

    Returns:
        章节列表；空回合返回单章（``end_turn=None``），拐点关闭返回整篇一章。
    """
    active = rule or ChapterRule()
    items = _turn_items(turns)
    prefix = _prefix(session_id)
    if not active.enabled:
        return [
            DreamChapter(
                chapter_id=f"{prefix}:c1",
                start_turn=0,
                end_turn=(len(items) - 1) if items else None,
                trigger=CHAPTER_TRIGGER_WHOLE_SESSION,
            )
        ]
    if not items:
        return [
            DreamChapter(
                chapter_id=f"{prefix}:c1",
                start_turn=0,
                end_turn=None,
                trigger=CHAPTER_TRIGGER_SESSION_START,
            )
        ]
    starts: List[Tuple[int, str]] = [(0, CHAPTER_TRIGGER_SESSION_START)]
    for index in range(1, len(items)):
        trigger = _boundary_trigger(items, index, active, emotions)
        if trigger is not None:
            starts.append((index, trigger))
    chapters: List[DreamChapter] = []
    for position, (start, trigger) in enumerate(starts):
        closed = position + 1 < len(starts)
        end = starts[position + 1][0] - 1 if closed else len(items) - 1
        chapters.append(
            DreamChapter(
                chapter_id=f"{prefix}:c{position + 1}",
                start_turn=start,
                end_turn=end,
                trigger=trigger,
            )
        )
    return chapters


def next_chapter(
    turns: Sequence[Any],
    *,
    rule: Optional[ChapterRule] = None,
    session_id: str = "",
    emotions: Optional[Sequence[Optional[Mapping[str, Any]]]] = None,
) -> Optional[DreamChapter]:
    """取"下一个回合所属"的章节（``end_turn=None``，表示仍在进行）。

    在下一次生成之前调用即可判定是否需要开新章并触发一次判定；拐点关闭时恒为同一章，
    从而整篇只有一个方向。
    """
    active = rule or ChapterRule()
    prefix = _prefix(session_id)
    if not active.enabled:
        return DreamChapter(
            chapter_id=f"{prefix}:c1",
            start_turn=0,
            end_turn=None,
            trigger=CHAPTER_TRIGGER_WHOLE_SESSION,
        )
    items = _turn_items(turns)
    chapters = split_chapters(items, rule=active, session_id=session_id, emotions=emotions)
    if not chapters:
        return None
    length = len(items)
    trigger = _boundary_trigger(items, length, active, emotions) if length > 0 else None
    if trigger is None:
        last = chapters[-1]
        return DreamChapter(
            chapter_id=last.chapter_id,
            start_turn=last.start_turn,
            end_turn=None,
            trigger=last.trigger,
        )
    return DreamChapter(
        chapter_id=f"{prefix}:c{len(chapters) + 1}",
        start_turn=length,
        end_turn=None,
        trigger=trigger,
    )


class ChapterBinder:
    """章节绑定器：每章判定一次并缓存，章内复用，失败回退不阻断。

    只持有内存态（进程内章节记录），不做任何 I/O；同一 ``session_id`` 的记录按章节顺序追加。

    Args:
        rule: 拐点规则；缺省 ``ChapterRule()``
    """

    def __init__(self, rule: Optional[ChapterRule] = None):
        self._rule = rule or ChapterRule()
        self._records: Dict[str, List[ChapterBinding]] = {}

    @property
    def rule(self) -> ChapterRule:
        """当前拐点规则。"""
        return self._rule

    def bind(
        self,
        session_id: str,
        turns: Sequence[Any],
        *,
        decider: Optional[Callable[[Dict[str, Any]], Any]] = None,
        context: Optional[Mapping[str, Any]] = None,
        emotions: Optional[Sequence[Optional[Mapping[str, Any]]]] = None,
    ) -> Optional[ChapterBinding]:
        """绑定"下一个回合所属章节"的方向/强度；章内重复调用直接返回既有绑定。

        Args:
            session_id: 会话标识（记录按会话隔离）
            turns: 已生成的回合序列
            decider: 判定 callable（``payload -> Mapping``）；``None`` = 无判定，绑定为 null
            context: 传给判定的上下文（agent_id / session_id 等只读信息）
            emotions: 逐回合情绪快照（情绪转折规则用）

        Returns:
            该章的绑定；无法判定章节结构时返回 ``None``。
        """
        key = str(session_id or "dreamtalk")
        chapter = next_chapter(
            turns, rule=self._rule, session_id=key, emotions=emotions
        )
        if chapter is None:
            return None
        records = self._records.setdefault(key, [])
        for record in records:
            if record.chapter_id == chapter.chapter_id:
                return record
        previous: Optional[ChapterBinding] = None
        if records:
            previous = records[-1]
            records[-1] = replace(previous, end_turn=chapter.start_turn - 1)
            previous = records[-1]
        binding = self._resolve(chapter, decider, context, previous)
        records.append(binding)
        return binding

    def close(self, session_id: str, end_turn: int) -> None:
        """梦境结束时回填末章 ``end_turn``（无记录时静默忽略）。"""
        records = self._records.get(str(session_id or "dreamtalk"))
        if not records:
            return
        records[-1] = replace(records[-1], end_turn=max(int(end_turn), records[-1].start_turn))

    def current(self, session_id: str) -> Optional[ChapterBinding]:
        """取该会话当前（最后一章）绑定。"""
        records = self._records.get(str(session_id or "dreamtalk")) or []
        return records[-1] if records else None

    def bindings(self, session_id: str) -> List[Dict[str, Any]]:
        """取该会话全部章节记录（按章节顺序，字典副本）。"""
        records = self._records.get(str(session_id or "dreamtalk")) or []
        return [record.to_dict() for record in records]

    def reset(self, session_id: Optional[str] = None) -> None:
        """清空记录（指定会话或全部）。"""
        if session_id is None:
            self._records.clear()
            return
        self._records.pop(str(session_id or "dreamtalk"), None)

    # ------------------------------------------------------------------ 内部
    def _resolve(
        self,
        chapter: DreamChapter,
        decider: Optional[Callable[[Dict[str, Any]], Any]],
        context: Optional[Mapping[str, Any]],
        previous: Optional[ChapterBinding],
    ) -> ChapterBinding:
        """调用判定并归一为绑定；任何失败都降级为回退/空绑定。"""
        base = ChapterBinding(
            chapter_id=chapter.chapter_id,
            start_turn=chapter.start_turn,
            end_turn=None,
            trigger=chapter.trigger,
        )
        if not self._rule.enabled:
            base = replace(base, source=SOURCE_WHOLE_SESSION)
        if decider is None:
            return replace(
                base,
                fallback=previous is not None,
                source=SOURCE_DECIDER_UNAVAILABLE,
                **_inherit(previous),
            )
        payload: Dict[str, Any] = {
            "chapter": chapter.to_dict(),
            "rule": self._rule.to_dict(),
            "context": dict(context or {}),
        }
        try:
            raw = decider(payload)
        except Exception:  # noqa: BLE001 - 判定失败绝不阻断梦境生成
            return self._fallback(base, previous, SOURCE_DECIDER_FAILED)
        if not isinstance(raw, Mapping):
            return self._fallback(base, previous, SOURCE_DECIDER_INVALID)
        direction = _first_text(raw.get("direction"), raw.get("dir_id"), raw.get("emotion_word"))
        intent_id = _first_text(
            raw.get("intent_id"),
            (raw.get("intent") or {}).get("intent_id") if isinstance(raw.get("intent"), Mapping) else None,
        )
        intensity = _clamp(_as_float(raw.get("intensity"), 0.0), 0.0, 1.0)
        knob = _clamp(_as_float(raw.get("knob"), 0.0), 0.0, 1.0)
        if direction is None:
            return self._fallback(base, previous, SOURCE_DECIDER_INVALID)
        return replace(
            base,
            direction=direction,
            intensity=intensity,
            knob=knob,
            intent_id=intent_id,
            fallback=False,
            source=base.source,
        )

    @staticmethod
    def _fallback(
        base: ChapterBinding,
        previous: Optional[ChapterBinding],
        source: str,
    ) -> ChapterBinding:
        """判定失败：优先沿用上一章方向，否则给出 null 绑定。"""
        return replace(
            base,
            fallback=True,
            source=SOURCE_FALLBACK_PREVIOUS if _inherit(previous)["direction"] else source,
            **_inherit(previous),
        )


# ---------------------------------------------------------------------- 工具
def _prefix(session_id: str) -> str:
    """章节号前缀：会话标识或 ``dream``。"""
    return str(session_id or "dream").strip() or "dream"


def _turn_items(turns: Sequence[Any]) -> List[Tuple[str, str]]:
    """归一回合序列为 ``(speaker, content)``；容忍映射、对象与 ``None`` 元素。"""
    items: List[Tuple[str, str]] = []
    for turn in turns or ():
        if isinstance(turn, Mapping):
            speaker = turn.get("speaker")
            content = turn.get("content")
        else:
            speaker = getattr(turn, "speaker", "")
            content = getattr(turn, "content", "")
        items.append((str(speaker or ""), str(content or "")))
    return items


def _boundary_trigger(
    items: Sequence[Tuple[str, str]],
    index: int,
    rule: ChapterRule,
    emotions: Optional[Sequence[Optional[Mapping[str, Any]]]],
) -> Optional[str]:
    """位置 ``index``（>0）是否开新章，返回触发规则名或 ``None``。"""
    if index <= 0:
        return None
    delta = _emotion_delta(emotions, index)
    if delta is not None and delta >= rule.emotion_turn_threshold:
        return CHAPTER_TRIGGER_EMOTION_TURN
    if index - 1 < len(items) and _has_plot_marker(items[index - 1][1], rule.plot_markers):
        return CHAPTER_TRIGGER_PLOT_TURN
    if index % rule.turns_per_chapter == 0:
        return CHAPTER_TRIGGER_TURN_COUNT
    return None


def _has_plot_marker(content: str, markers: Sequence[str]) -> bool:
    """回合文本是否命中任一剧情转折标记。"""
    text = str(content or "")
    return bool(text) and any(marker in text for marker in markers)


def _emotion_delta(
    emotions: Optional[Sequence[Optional[Mapping[str, Any]]]],
    index: int,
) -> Optional[float]:
    """``index-2 → index-1`` 的 |Δvalence| + |Δarousal|；证据不足返回 ``None``。"""
    if not emotions or index < 2 or index - 1 >= len(emotions):
        return None
    latest = _emotion_point(emotions[index - 1])
    earlier = _emotion_point(emotions[index - 2])
    if latest is None or earlier is None:
        return None
    return abs(latest[0] - earlier[0]) + abs(latest[1] - earlier[1])


def _emotion_point(raw: Optional[Mapping[str, Any]]) -> Optional[Tuple[float, float]]:
    """情绪快照 → ``(valence, arousal)``；缺失或非数值返回 ``None``。"""
    if not isinstance(raw, Mapping):
        return None
    valence = raw.get("valence")
    arousal = raw.get("arousal")
    if isinstance(valence, bool) or isinstance(arousal, bool):
        return None
    if not isinstance(valence, (int, float)) or not isinstance(arousal, (int, float)):
        return None
    return float(valence), float(arousal)


def _inherit(previous: Optional[ChapterBinding]) -> Dict[str, Any]:
    """上一章的方向/强度/旋钮/intent 继承字段（无上一章或未绑定方向时为空）。"""
    if previous is None or previous.direction is None:
        return {"direction": None, "intensity": 0.0, "knob": 0.0, "intent_id": None}
    return {
        "direction": previous.direction,
        "intensity": float(previous.intensity),
        "knob": float(previous.knob),
        "intent_id": previous.intent_id,
    }


def _first_text(*values: Any) -> Optional[str]:
    """取第一个非空文本（去首尾空白）。"""
    for value in values:
        if value is None:
            continue
        text = str(value).strip()
        if text:
            return text
    return None


def _as_float(value: Any, default: float) -> float:
    """安全转浮点；``bool`` / 非数值 / 非有限值回落到默认值。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return float(default)
    number = float(value)
    if number != number or number in (float("inf"), float("-inf")):
        return float(default)
    return number


def _clamp(value: float, low: float, high: float) -> float:
    """收拢到 ``[low, high]``。"""
    return max(float(low), min(float(high), float(value)))
