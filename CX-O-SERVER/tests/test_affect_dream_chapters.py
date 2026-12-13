"""T7b Dream 章节拐点注入测试（spec AC-16 / TR-7b.1 / TR-7b.2）。

覆盖口径：

| 组 | 覆盖点 |
|---|---|
| A | 章节切分器：每 N 回合 / 剧情转折 / 情绪转折阈值 / 拐点关闭 / 无章节结构降级 |
| B | 章节绑定器：三章以上每章独立记录、章内稳定、判定失败回退上一章或 null |
| C | DreamTalk 门面接入：逐章记录与发布、章内不重复判定、失败不阻断生成、关闭拐点整篇一个方向 |

运行：``& 'c:\\CX-O\\py311\\Scripts\\python.exe' -m pytest -q tests/test_affect_dream_chapters.py``
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional, Sequence

from server.autonomy.core.affect.dream_chapters import (
    CHAPTER_TRIGGER_EMOTION_TURN,
    CHAPTER_TRIGGER_PLOT_TURN,
    CHAPTER_TRIGGER_SESSION_START,
    CHAPTER_TRIGGER_TURN_COUNT,
    CHAPTER_TRIGGER_WHOLE_SESSION,
    SOURCE_DECIDER,
    SOURCE_DECIDER_UNAVAILABLE,
    SOURCE_FALLBACK_PREVIOUS,
    ChapterBinder,
    ChapterRule,
    next_chapter,
    split_chapters,
)
from server.autonomy.dreamtalk.adapters import MemorySessionStore, MockLLMClient
from server.autonomy.dreamtalk.core.dialogue import DialogueConfig
from server.autonomy.dreamtalk.core.models import STATUS_ENDED
from server.autonomy.dreamtalk.service import DreamTalkService

# --------------------------------------------------------------------------- #
# 测试替身
# --------------------------------------------------------------------------- #


class _SpyDecider:
    """记录每次判定载荷，按调用序号返回递增方向；可在指定序号抛错。

    Args:
        fail_on: 第几次调用（1 基）抛错；``0`` 表示从不失败
    """

    def __init__(self, fail_on: int = 0):
        self.calls: List[Dict[str, Any]] = []
        self.fail_on = int(fail_on)

    def __call__(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """返回 ``direction/intensity/knob/intent_id`` 四件套。"""
        self.calls.append(dict(payload))
        index = len(self.calls)
        if self.fail_on and index == self.fail_on:
            raise RuntimeError("CX-S 判定不可用")
        return {
            "direction": f"dir_{index}",
            "intensity": round(0.1 * index, 3),
            "knob": 0.25,
            "intent_id": f"intent_{index}",
        }


class _NullDecider:
    """总是返回空映射的判定（模拟"判定存在但给不出方向"）。"""

    def __init__(self):
        self.calls = 0

    def __call__(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """返回空映射。"""
        self.calls += 1
        return {}


class _RecordingInjector:
    """记录章节绑定发布内容。"""

    def __init__(self, fail: bool = False):
        self.records: List[Dict[str, Any]] = []
        self.fail = bool(fail)

    def __call__(self, record: Dict[str, Any]) -> None:
        """记录发布载荷；``fail=True`` 时抛错验证隔离。"""
        self.records.append(dict(record))
        if self.fail:
            raise RuntimeError("T12 注入通道不可用")


# --------------------------------------------------------------------------- #
# 构造辅助
# --------------------------------------------------------------------------- #


def _turns(count: int, *, text: str = "梦继续向前") -> List[Dict[str, str]]:
    """构造 ``count`` 个回合（导演 / 梦者交替）。"""
    return [
        {
            "speaker": "director" if index % 2 == 0 else "dreamer",
            "content": text,
        }
        for index in range(count)
    ]


def _make_service(
    *,
    rule: Optional[Any] = None,
    decider: Optional[Any] = None,
    injector: Optional[Any] = None,
    max_rounds: int = 8,
) -> DreamTalkService:
    """构造只依赖确定性 Mock LLM 与内存存储的 DreamTalk 门面。"""
    return DreamTalkService(
        dreamer=MockLLMClient(seed=1),
        director=MockLLMClient(seed=4),
        store=MemorySessionStore(),
        dialogue_config=DialogueConfig(max_rounds=max_rounds),
        chapter_rule=rule,
        chapter_decider=decider,
        chapter_injector=injector,
    )


# =========================================================================== #
# A 章节切分器
# =========================================================================== #


def test_split_by_turn_count_yields_three_chapters():
    """每 4 回合切一章：12 回合 → 3 章，章号/起止/触发规则逐字正确。"""
    chapters = split_chapters(
        _turns(12), rule=ChapterRule(turns_per_chapter=4), session_id="s1"
    )
    assert [
        (item.chapter_id, item.start_turn, item.end_turn, item.trigger)
        for item in chapters
    ] == [
        ("s1:c1", 0, 3, CHAPTER_TRIGGER_SESSION_START),
        ("s1:c2", 4, 7, CHAPTER_TRIGGER_TURN_COUNT),
        ("s1:c3", 8, 11, CHAPTER_TRIGGER_TURN_COUNT),
    ]


def test_disabled_switch_gives_single_chapter():
    """拐点关闭：整篇一个 chapter，触发规则为 whole_session。"""
    chapters = split_chapters(
        _turns(12), rule=ChapterRule(enabled=False, turns_per_chapter=2), session_id="s1"
    )
    assert len(chapters) == 1
    chapter = chapters[0]
    assert (chapter.chapter_id, chapter.start_turn, chapter.end_turn) == ("s1:c1", 0, 11)
    assert chapter.trigger == CHAPTER_TRIGGER_WHOLE_SESSION


def test_plot_marker_splits_chapter():
    """剧情转折：上一回合命中标记即在下一个位置开新章。"""
    turns = _turns(6)
    turns[2]["content"] = "走廊尽头忽然传来纸张翻动的声音"
    chapters = split_chapters(
        turns, rule=ChapterRule(turns_per_chapter=100), session_id="s1"
    )
    assert [(item.start_turn, item.trigger) for item in chapters] == [
        (0, CHAPTER_TRIGGER_SESSION_START),
        (3, CHAPTER_TRIGGER_PLOT_TURN),
    ]


def test_emotion_turn_threshold_splits_chapter():
    """情绪转折：|Δvalence| + |Δarousal| 越过阈值即开新章，未越过不切。"""
    rule = ChapterRule(
        turns_per_chapter=100, plot_markers=(), emotion_turn_threshold=0.45
    )
    emotions = [
        {"valence": 0.0, "arousal": 0.1},
        {"valence": 0.05, "arousal": 0.1},
        {"valence": 0.9, "arousal": 0.5},
        {"valence": 0.92, "arousal": 0.5},
    ]
    chapters = split_chapters(_turns(4), rule=rule, session_id="s1", emotions=emotions)
    assert [(item.start_turn, item.trigger) for item in chapters] == [
        (0, CHAPTER_TRIGGER_SESSION_START),
        (3, CHAPTER_TRIGGER_EMOTION_TURN),
    ]


def test_emotion_without_evidence_does_not_split():
    """无逐回合情绪证据时情绪规则不生效（不凭猜测切章）。"""
    rule = ChapterRule(
        turns_per_chapter=100, plot_markers=(), emotion_turn_threshold=0.1
    )
    assert len(split_chapters(_turns(5), rule=rule, session_id="s1")) == 1


def test_missing_turn_structure_degrades_to_single_chapter():
    """无章节结构（空回合 / 无 speaker·content 的对象）降级为整篇一章一个方向。"""
    rule = ChapterRule(turns_per_chapter=2)
    empty = next_chapter([], rule=rule, session_id="s1")
    assert empty is not None
    assert (empty.chapter_id, empty.start_turn, empty.end_turn) == ("s1:c1", 0, None)
    opaque = split_chapters([object(), object(), object()], rule=rule, session_id="s1")
    assert [(item.start_turn, item.end_turn) for item in opaque] == [(0, 1), (2, 2)]


def test_rule_from_mapping_normalizes_illegal_values():
    """配置映射非法值归一：开关布尔化、N 至少 1、阈值收拢到 0~2、标记去空。"""
    rule = ChapterRule.from_mapping(
        {
            "enabled": 0,
            "turns_per_chapter": 0,
            "plot_markers": ["", "忽然"],
            "emotion_turn_threshold": 9,
        }
    )
    assert rule.enabled is False
    assert rule.turns_per_chapter == 1
    assert rule.plot_markers == ("忽然",)
    assert rule.emotion_turn_threshold == 2.0


# =========================================================================== #
# B 章节绑定器
# =========================================================================== #


def test_binder_three_chapters_each_has_own_binding():
    """三章以上梦境：每章独立方向/强度记录，章号与起止位置可核对。"""
    binder = ChapterBinder(ChapterRule(turns_per_chapter=4, plot_markers=()))
    decider = _SpyDecider()
    turns = _turns(12)
    for position in (0, 2, 4, 6, 8, 10):
        binder.bind("s1", turns[:position], decider=decider)
    binder.close("s1", 11)

    records = binder.bindings("s1")
    assert [item["chapter_id"] for item in records] == ["s1:c1", "s1:c2", "s1:c3"]
    assert [item["start_turn"] for item in records] == [0, 4, 8]
    assert [item["end_turn"] for item in records] == [3, 7, 11]
    assert [item["direction"] for item in records] == ["dir_1", "dir_2", "dir_3"]
    assert [item["intent_id"] for item in records] == ["intent_1", "intent_2", "intent_3"]
    assert all(item["source"] == SOURCE_DECIDER for item in records)
    assert len(decider.calls) == 3


def test_binder_reuses_binding_inside_chapter():
    """章内稳定：同一章重复绑定不再调用判定。"""
    binder = ChapterBinder(ChapterRule(turns_per_chapter=4, plot_markers=()))
    decider = _SpyDecider()
    turns = _turns(8)
    first = binder.bind("s1", turns[:0], decider=decider)
    for position in (0, 1, 2, 3):
        same = binder.bind("s1", turns[:position], decider=decider)
        assert same.chapter_id == first.chapter_id
        assert same.direction == first.direction
    assert len(decider.calls) == 1


def test_binder_switch_failure_falls_back_to_previous_chapter():
    """切章判定失败：回退上一章方向，标记 fallback，不抛错；后续章恢复。"""
    binder = ChapterBinder(ChapterRule(turns_per_chapter=4, plot_markers=()))
    decider = _SpyDecider(fail_on=2)
    turns = _turns(12)
    for position in (0, 2, 4, 6, 8, 10):
        binder.bind("s1", turns[:position], decider=decider)
    binder.close("s1", 11)

    records = binder.bindings("s1")
    assert [item["chapter_id"] for item in records] == ["s1:c1", "s1:c2", "s1:c3"]
    assert records[1]["direction"] == "dir_1"
    assert records[1]["fallback"] is True
    assert records[1]["source"] == SOURCE_FALLBACK_PREVIOUS
    assert records[2]["direction"] == "dir_3"
    assert records[2]["fallback"] is False


def test_binder_without_decider_gives_null_binding():
    """无判定可用：绑定为 null，来源标注 decider_unavailable，不阻断后续章节。"""
    binder = ChapterBinder(ChapterRule(turns_per_chapter=4, plot_markers=()))
    turns = _turns(8)
    binder.bind("s1", turns[:0], decider=None)
    binder.bind("s1", turns[:4], decider=None)
    records = binder.bindings("s1")
    assert [item["chapter_id"] for item in records] == ["s1:c1", "s1:c2"]
    assert all(item["direction"] is None for item in records)
    assert all(item["source"] == SOURCE_DECIDER_UNAVAILABLE for item in records)


def test_binder_invalid_decider_output_falls_back():
    """判定返回空映射（给不出方向）按不可用降级，不写入伪方向。"""
    binder = ChapterBinder(ChapterRule(turns_per_chapter=100, plot_markers=()))
    decider = _NullDecider()
    binding = binder.bind("s1", _turns(2), decider=decider)
    assert binding.direction is None
    assert binding.fallback is True
    assert decider.calls == 1


def test_binder_disabled_switch_keeps_one_direction_for_whole_dream():
    """拐点关闭：整篇一个方向，判定只调用一次。"""
    binder = ChapterBinder(ChapterRule(enabled=False))
    decider = _SpyDecider()
    turns = _turns(12)
    for position in (0, 4, 8, 12):
        binding = binder.bind("s1", turns[:position], decider=decider)
    records = binder.bindings("s1")
    assert len(records) == 1
    assert records[0]["trigger"] == CHAPTER_TRIGGER_WHOLE_SESSION
    assert binding.direction == "dir_1"
    assert len(decider.calls) == 1


# =========================================================================== #
# C DreamTalk 门面接入
# =========================================================================== #


def test_service_records_three_chapters_independently():
    """整场梦（8 轮 / 16 回合）按 4 回合切 4 章，每章独立记录并各发布一次。"""

    async def scenario():
        decider = _SpyDecider()
        injector = _RecordingInjector()
        service = _make_service(
            rule=ChapterRule(turns_per_chapter=4, plot_markers=()),
            decider=decider,
            injector=injector,
            max_rounds=8,
        )
        view = await service.start_session("default", "wild")
        session_id = view.session.id
        for _ in range(7):
            view = await service.advance(session_id)

        assert view.session.status == STATUS_ENDED
        assert len(view.turns) == 16
        records = service.list_chapters(session_id)
        assert [item["chapter_id"] for item in records] == [
            f"{session_id}:c1",
            f"{session_id}:c2",
            f"{session_id}:c3",
            f"{session_id}:c4",
        ]
        assert [item["start_turn"] for item in records] == [0, 4, 8, 12]
        assert [item["end_turn"] for item in records] == [3, 7, 11, 15]
        assert [item["direction"] for item in records] == [
            "dir_1",
            "dir_2",
            "dir_3",
            "dir_4",
        ]
        assert all(item["intensity"] > 0 for item in records)
        assert all(item["knob"] == 0.25 for item in records)
        assert all(item["intent_id"] for item in records)
        assert len(decider.calls) == 4
        assert [item["chapter_id"] for item in injector.records] == [
            item["chapter_id"] for item in records
        ]

    asyncio.run(scenario())


def test_service_chapter_stable_across_rounds_inside_chapter():
    """章内稳定：2 回合一章时，一轮内两次绑定只判定一次。"""

    async def scenario():
        decider = _SpyDecider()
        service = _make_service(
            rule=ChapterRule(turns_per_chapter=4, plot_markers=()),
            decider=decider,
            max_rounds=4,
        )
        view = await service.start_session("default", "wild")
        session_id = view.session.id
        first = service.list_chapters(session_id)
        assert len(first) == 1

        await service.advance(session_id)  # 回合 2 → 4：仍在第 1 章（位置 4 才开新章）
        records = service.list_chapters(session_id)
        assert len(records) == 1
        assert records[0]["direction"] == first[0]["direction"]
        await service.advance(session_id)  # 位置 4 → 第 2 章
        records = service.list_chapters(session_id)
        assert len(records) == 2
        assert records[1]["direction"] != records[0]["direction"]

    asyncio.run(scenario())


def test_service_switch_failure_does_not_block_generation():
    """切章失败：梦境照常推进，失败章沿用上一章方向并标记 fallback。"""

    async def scenario():
        decider = _SpyDecider(fail_on=2)
        service = _make_service(
            rule=ChapterRule(turns_per_chapter=4, plot_markers=()),
            decider=decider,
            max_rounds=6,
        )
        view = await service.start_session("default", "wild")
        session_id = view.session.id
        for _ in range(5):
            view = await service.advance(session_id)

        assert len(view.turns) == 12
        records = service.list_chapters(session_id)
        assert [item["chapter_id"] for item in records] == [
            f"{session_id}:c1",
            f"{session_id}:c2",
            f"{session_id}:c3",
        ]
        assert records[1]["direction"] == records[0]["direction"]
        assert records[1]["fallback"] is True
        assert records[2]["direction"] == "dir_3"

    asyncio.run(scenario())


def test_service_without_decider_still_generates():
    """无判定接入（默认）：梦境照常生成，章节记录为 null 方向。"""

    async def scenario():
        service = _make_service(
            rule=ChapterRule(turns_per_chapter=4, plot_markers=()), max_rounds=4
        )
        view = await service.start_session("default", "wild")
        session_id = view.session.id
        for _ in range(3):
            view = await service.advance(session_id)

        records = service.list_chapters(session_id)
        assert len(view.turns) == 8
        assert [item["chapter_id"] for item in records] == [
            f"{session_id}:c1",
            f"{session_id}:c2",
        ]
        assert all(item["direction"] is None for item in records)
        assert all(item["source"] == SOURCE_DECIDER_UNAVAILABLE for item in records)

    asyncio.run(scenario())


def test_service_disabled_switch_keeps_single_direction():
    """拐点关闭：整场梦只有一条章节记录、一个方向。"""

    async def scenario():
        decider = _SpyDecider()
        service = _make_service(
            rule=ChapterRule(enabled=False), decider=decider, max_rounds=6
        )
        view = await service.start_session("default", "wild")
        session_id = view.session.id
        for _ in range(5):
            view = await service.advance(session_id)

        records = service.list_chapters(session_id)
        assert len(records) == 1
        assert records[0]["trigger"] == CHAPTER_TRIGGER_WHOLE_SESSION
        assert records[0]["direction"] == "dir_1"
        assert records[0]["end_turn"] == len(view.turns) - 1
        assert len(decider.calls) == 1

    asyncio.run(scenario())


def test_service_injector_failure_is_isolated():
    """注入通道抛错：章节记录仍完整，梦境回合不受影响。"""

    async def scenario():
        injector = _RecordingInjector(fail=True)
        service = _make_service(
            rule=ChapterRule(turns_per_chapter=4, plot_markers=()),
            decider=_SpyDecider(),
            injector=injector,
            max_rounds=4,
        )
        view = await service.start_session("default", "wild")
        session_id = view.session.id
        for _ in range(3):
            view = await service.advance(session_id)

        assert len(view.turns) == 8
        assert len(service.list_chapters(session_id)) == 2
        assert len(injector.records) == 2

    asyncio.run(scenario())


def test_service_without_chapter_rule_defaults_to_default_rule():
    """未传规则：按默认规则（每 4 回合 / 默认剧情标记）绑定，不抛错。"""

    async def scenario():
        decider = _SpyDecider()
        service = _make_service(decider=decider, max_rounds=4)
        view = await service.start_session("default", "wild")
        session_id = view.session.id
        for _ in range(3):
            view = await service.advance(session_id)

        records = service.list_chapters(session_id)
        assert records, "默认规则下应至少记录一章"
        assert records[0]["chapter_id"] == f"{session_id}:c1"
        assert len(view.turns) == 8

    asyncio.run(scenario())
