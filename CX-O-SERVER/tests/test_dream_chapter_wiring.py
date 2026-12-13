"""T7b 生产装配测试：DreamTalk 章节拐点的接线点、配置键与零侵入回归。

覆盖：
1. ``dreamtalk.chapters`` 配置键默认值（enabled=false）与非法值拒绝；
2. 装配点 ``_dreamtalk_chapter_wiring``：关闭时三项全 ``None``（与未接章节拐点逐字等价），
   开启时注入 ``chapter_rule`` + ``chapter_decider`` + ``chapter_injector``；
3. 开启后一场梦按 ``turns_per_chapter`` 切出三章记录并经注入入口发布；
4. decider 不可用（无 affect episode / 非法快照）时回退不阻断梦境推进；
5. 发布入口经既有 WS 通道广播 ``dream_chapter_bound``。

运行：``& 'c:\\CX-O\\py311\\Scripts\\python.exe' -m pytest -q tests/test_dream_chapter_wiring.py``
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List

import pytest
from pydantic import ValidationError

from server.autonomy.core.affect.dream_chapters import (
    DEFAULT_PLOT_MARKERS,
    ChapterRule,
    SOURCE_DECIDER_INVALID,
)
from server.autonomy.dreamtalk.adapters import MemorySessionStore, MockLLMClient
from server.autonomy.dreamtalk.core.dialogue import DialogueConfig
from server.autonomy.dreamtalk.service import DreamTalkService
from server.config import DreamChaptersSection, DreamTalkSection
from server.main import (
    _build_chapter_decider,
    _build_chapter_injector,
    _chapter_rule_mapping,
    _dreamtalk_chapter_wiring,
)


# --------------------------------------------------------------------------- #
# 测试替身
# --------------------------------------------------------------------------- #


class _RecordingInjector:
    """记录章节发布载荷（模拟 T12 发布入口）。"""

    def __init__(self) -> None:
        self.records: List[Dict[str, Any]] = []

    def __call__(self, record: Dict[str, Any]) -> None:
        """追加一条章节记录副本。"""
        self.records.append(dict(record))


class _FixedDecider:
    """恒定返回方向/强度的判定（模拟 CX-S 判定可用）。"""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """返回四件套；``payload`` 只记录调用次数。"""
        self.calls += 1
        return {
            "direction": f"dir_{self.calls}",
            "intensity": 0.5,
            "knob": 0.4,
            "intent_id": f"intent_{self.calls}",
        }


class _FakeWebSocketManager:
    """收集广播载荷的 WS 管理器替身。"""

    def __init__(self) -> None:
        self.payloads: List[Dict[str, Any]] = []

    async def broadcast(self, payload: Dict[str, Any]) -> None:
        """记录一次广播。"""
        self.payloads.append(dict(payload))


def _make_service(
    *,
    rule: Any = None,
    decider: Any = None,
    injector: Any = None,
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


# --------------------------------------------------------------------------- #
# 1. 配置键
# --------------------------------------------------------------------------- #


def test_chapters_config_disabled_by_default():
    """默认 dreamtalk.chapters 关闭，且四个键与 ChapterRule 口径一致。"""
    chapters = DreamTalkSection().chapters
    assert isinstance(chapters, DreamChaptersSection)
    assert chapters.enabled is False
    assert chapters.turns_per_chapter == 4
    assert chapters.emotion_threshold == 0.45
    # 与章节纯逻辑模块的默认标记逐字一致（漂移守护）
    assert tuple(chapters.plot_markers) == DEFAULT_PLOT_MARKERS


def test_chapters_config_rejects_illegal_values():
    """已知字段的非法取值在构造时被拒绝（越界 / 类型错误）。"""
    with pytest.raises(ValidationError):
        DreamChaptersSection(turns_per_chapter=0)
    with pytest.raises(ValidationError):
        DreamChaptersSection(turns_per_chapter=51)
    with pytest.raises(ValidationError):
        DreamChaptersSection(emotion_threshold=-0.1)
    with pytest.raises(ValidationError):
        DreamChaptersSection(emotion_threshold=2.1)
    with pytest.raises(ValidationError):
        DreamChaptersSection(plot_markers="忽然")
    with pytest.raises(ValidationError):
        DreamChaptersSection(unexpected_field=1)


# --------------------------------------------------------------------------- #
# 2. 装配点
# --------------------------------------------------------------------------- #


def test_wiring_off_injects_nothing():
    """缺省配置（enabled=false）→ 三项全 None，装配结果与现状逐字等价。"""
    wiring = _dreamtalk_chapter_wiring(DreamTalkSection().chapters)
    assert wiring == {"chapter_rule": None, "chapter_decider": None, "chapter_injector": None}
    # 配置节缺失（旧 config.json 未写 chapters）同样按关闭处理
    assert _dreamtalk_chapter_wiring(None) == wiring


def test_wiring_on_builds_rule_decider_and_injector():
    """开启后注入规则（含键名映射）+ 判定 callable + 发布 callable。"""
    chapters = DreamChaptersSection(
        enabled=True,
        turns_per_chapter=2,
        plot_markers=["坠落"],
        emotion_threshold=0.9,
    )
    wiring = _dreamtalk_chapter_wiring(chapters)

    rule = wiring["chapter_rule"]
    assert isinstance(rule, ChapterRule)
    assert rule.enabled is True
    assert rule.turns_per_chapter == 2
    assert rule.plot_markers == ("坠落",)
    # 配置键 emotion_threshold → 章节规则 emotion_turn_threshold
    assert rule.emotion_turn_threshold == 0.9
    assert callable(wiring["chapter_decider"])
    assert callable(wiring["chapter_injector"])
    assert _chapter_rule_mapping(chapters)["emotion_turn_threshold"] == 0.9


def test_wiring_enabled_keeps_decider_optional():
    """判定不可用时不阻断装配：decider 返回 None，规则与发布入口照常就位。"""
    wiring = _dreamtalk_chapter_wiring(DreamChaptersSection(enabled=True))
    decider = wiring["chapter_decider"]
    # 无 affect episode（默认通道无快照）→ 显式 None（绑定器按判定不可用降级）
    assert decider({"chapter": {}, "rule": {}, "context": {}}) is None


# --------------------------------------------------------------------------- #
# 3. 开启后三章记录
# --------------------------------------------------------------------------- #


def test_enabled_three_chapters_recorded_and_published():
    """开启后 12 回合按每 4 回合切三章，章节记录与发布次数一致。"""
    decider = _FixedDecider()
    injector = _RecordingInjector()
    wiring = _dreamtalk_chapter_wiring(
        DreamChaptersSection(enabled=True, turns_per_chapter=4, plot_markers=[])
    )
    service = _make_service(
        rule=wiring["chapter_rule"], decider=decider, injector=injector, max_rounds=8
    )

    view = asyncio.run(service.start_session("default", "wild"))
    session_id = view.session.id
    for _ in range(5):
        asyncio.run(service.advance(session_id))

    records = service.list_chapters(session_id)
    assert [item["chapter_id"] for item in records] == [
        f"{session_id}:c1",
        f"{session_id}:c2",
        f"{session_id}:c3",
    ]
    assert [item["trigger"] for item in records] == [
        "session_start",
        "turn_count",
        "turn_count",
    ]
    # 判定可用：每章一次、章内复用，方向被记录
    assert [item["direction"] for item in records] == ["dir_1", "dir_2", "dir_3"]
    assert all(item["fallback"] is False for item in records)
    # 发布入口收到的记录与读取到的章节一一对应
    assert [item["chapter_id"] for item in injector.records] == [
        item["chapter_id"] for item in records
    ]


# --------------------------------------------------------------------------- #
# 4. 判定不可用时回退不阻断
# --------------------------------------------------------------------------- #


def test_decider_unavailable_falls_back_without_blocking(monkeypatch):
    """decider 无证据 / 快照非法 → None，梦境照常推进，章节记录标注回退。"""

    class _BrokenChannel:
        """返回非法 episode 快照的通道替身。"""

        def current_episode(self) -> Dict[str, Any]:
            """返回无法转成数值的 episode。"""
            return {"valence": "坏值", "arousal": None}

    import server.services.emotion_instruction_service as affect_service

    monkeypatch.setattr(affect_service, "get_affect_channel", lambda: _BrokenChannel())

    decider = _build_chapter_decider()
    assert decider({"chapter": {}}) is None

    injector = _RecordingInjector()
    wiring = _dreamtalk_chapter_wiring(
        DreamChaptersSection(enabled=True, turns_per_chapter=2, plot_markers=[])
    )
    service = _make_service(rule=wiring["chapter_rule"], decider=decider, injector=injector)

    view = asyncio.run(service.start_session("default", "wild"))
    session_id = view.session.id
    asyncio.run(service.advance(session_id))

    records = service.list_chapters(session_id)
    assert records, "判定不可用时仍应记录章节（不阻断）"
    assert all(item["direction"] is None for item in records)
    assert all(item["fallback"] is True for item in records)
    assert all(item["source"] == SOURCE_DECIDER_INVALID for item in records)
    assert view.session.status == "active"


def test_decider_reads_affect_episode(monkeypatch):
    """有 episode 快照时按 policy 标签口径给出方向/强度/旋钮。"""

    class _Channel:
        """返回合法 episode 快照的通道替身。"""

        def current_episode(self) -> Dict[str, Any]:
            """效价为正、唤醒度高 → positive_high。"""
            return {"valence": 0.8, "arousal": 0.6}

    import server.services.emotion_instruction_service as affect_service

    monkeypatch.setattr(affect_service, "get_affect_channel", lambda: _Channel())

    result = _build_chapter_decider()({"chapter": {}})
    assert result["direction"] == "positive_high"
    assert result["intensity"] == pytest.approx(0.7)
    assert result["knob"] == pytest.approx(0.7)
    assert result["intent_id"] is None


# --------------------------------------------------------------------------- #
# 5. 发布入口
# --------------------------------------------------------------------------- #


def test_injector_broadcasts_chapter_event(monkeypatch):
    """发布入口经既有 WS 通道广播 dream.chapter_bound，载荷为章节记录。"""
    manager = _FakeWebSocketManager()
    import server.core.websocket.manager as ws_manager

    monkeypatch.setattr(ws_manager, "get_websocket_manager", lambda: manager)

    record = {"chapter_id": "s1:c1", "direction": "positive_high", "session_id": "s1"}
    _build_chapter_injector()(record)

    assert manager.payloads == [{"type": "dream.chapter_bound", "data": record}]


def test_default_config_keeps_service_unchanged():
    """缺省配置装配出的服务与现状一致：无发布入口，梦境内容/模式/章节口径不变。"""
    wiring = _dreamtalk_chapter_wiring(DreamTalkSection().chapters)
    assert wiring["chapter_injector"] is None

    service = _make_service(
        rule=wiring["chapter_rule"],
        decider=wiring["chapter_decider"],
        injector=wiring["chapter_injector"],
    )
    baseline = _make_service()

    view = asyncio.run(service.start_session("default", "wild"))
    reference = asyncio.run(baseline.start_session("default", "wild"))

    assert [turn.content for turn in view.turns] == [turn.content for turn in reference.turns]
    assert view.session.mode == reference.session.mode
    # 关闭时装配不注入判定/发布：章节口径退化为既有默认（单章、无外部事件）
    assert [
        (item["trigger"], item["source"]) for item in service.list_chapters(view.session.id)
    ] == [
        (item["trigger"], item["source"])
        for item in baseline.list_chapters(reference.session.id)
    ]
