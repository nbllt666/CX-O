"""DreamTalk 服务门面测试：不启动 FastAPI、不依赖真实 LLM / SQLite / 网络。

覆盖：
1. 创建 → 插话 → 醒来 → recall 全链路与档案回读；
2. 空内容等价「继续做梦」；
3. ``dreamless`` 零 LLM 调用；
4. 显式 ``memory`` 空素材抛 ``NoMemoryMaterial``（不建会话、不调 LLM）；
5. 非法模式抛 ``InvalidMode``（采集前短路）；
6. 不存在会话抛 ``SessionNotFound``、重复 wake 抛 ``SessionEnded``；
7. agent 隔离（A 的会话 B 不可见）；
8. 连续两场不继承（第二场 messages 不含第一场哨兵文本）；
9. 事件 3 类各至少一次，事件失败不影响梦境推进；
10. ``get_status()`` 的 idle / disabled 口径与素材只采集一次。

运行：python -m pytest tests/test_dreamtalk_service.py -q
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Sequence

import pytest

from server.autonomy.dreamtalk import CONTRACT_VERSION, DreamTalkService
from server.autonomy.dreamtalk.adapters import (
    ManualMemorySource,
    MemorySessionStore,
    MockLLMClient,
)
from server.autonomy.dreamtalk.core.dialogue import DialogueConfig
from server.autonomy.dreamtalk.core.errors import (
    InvalidMode,
    NoMemoryMaterial,
    SessionEnded,
    SessionNotFound,
)
from server.autonomy.dreamtalk.core.models import (
    STATUS_ENDED,
    DreamRecall,
    MemoryMaterial,
)

_SENTINEL = "第一场-哨兵-ALPHA"


# --------------------------------------------------------------------------- #
# 测试替身
# --------------------------------------------------------------------------- #


class _FixedRng:
    """固定随机源：0.0 在有权重时最可能落到记忆梦。"""

    def __init__(self, value: float = 0.0):
        self.value = value

    def random(self) -> float:
        """返回固定随机值。"""
        return self.value


class _FixedClock:
    """每次调用递增一秒的固定时钟，保证时间戳可预期。"""

    def __init__(self, start: str = "2026-11-22T22:00:00"):
        self._now = datetime.fromisoformat(start)

    def now(self) -> datetime:
        """返回当前固定时间并前进一秒。"""
        current = self._now
        self._now = self._now + timedelta(seconds=1)
        return current


class _RecordingLLM:
    """记录每次 messages 并委托 ``MockLLMClient`` 生成确定性文本。"""

    def __init__(self, seed: int = 0):
        self._inner = MockLLMClient(seed=seed)
        self.calls: List[List[Any]] = []

    async def chat(self, messages: Sequence[Any], *, temperature: float = 0.0) -> str:
        """记录消息快照后返回 Mock 文本。"""
        self.calls.append(list(messages))
        return await self._inner.chat(messages, temperature=temperature)

    def texts(self) -> str:
        """把已记录的全部消息内容拼成一段文本，便于哨兵检索。"""
        return "\n".join(
            str(getattr(message, "content", ""))
            for call in self.calls
            for message in call
        )


class _CountingMemorySource:
    """统计 ``collect`` 调用次数，并返回固定素材。"""

    def __init__(self, material: Optional[MemoryMaterial] = None):
        self.material = material or MemoryMaterial(source="manual")
        self.calls = 0

    async def collect(self, agent_id: str = "default") -> MemoryMaterial:
        """返回素材副本并计数。"""
        self.calls += 1
        return self.material


class _SequenceMemorySource:
    """按调用顺序返回不同素材，用于验证连续两场互不继承。"""

    def __init__(self, *materials: MemoryMaterial):
        self._materials = list(materials)
        self.calls = 0

    async def collect(self, agent_id: str = "default") -> MemoryMaterial:
        """返回第 N 次调用对应的素材。"""
        index = min(self.calls, len(self._materials) - 1)
        self.calls += 1
        return self._materials[index]


class _RecordingEventSink:
    """记录全部事件的测试事件出口。"""

    def __init__(self):
        self.events: List[Any] = []

    async def emit(self, event_type: str, data: Dict[str, Any]) -> None:
        """记录事件类型与载荷。"""
        self.events.append((event_type, dict(data or {})))

    def types(self) -> List[str]:
        """返回事件类型序列。"""
        return [event_type for event_type, _ in self.events]


class _ExplodingEventSink:
    """总是抛错的事件出口，用于验证异常隔离。"""

    async def emit(self, event_type: str, data: Dict[str, Any]) -> None:
        """模拟事件推送失败。"""
        raise RuntimeError("事件出口不可用")


# --------------------------------------------------------------------------- #
# 构造辅助
# --------------------------------------------------------------------------- #


def _material(memories: Sequence[str] = ("午后便利店的旧歌",), entities=("旧钥匙",)):
    """构造一份含当天记忆的素材快照。"""
    return MemoryMaterial(
        day_memories=list(memories), entities=list(entities), source="manual"
    )


def _make_service(
    *,
    memory_source: Any = None,
    events: Any = None,
    max_rounds: int = 8,
    enabled: bool = True,
) -> SimpleNamespace:
    """构造只依赖测试替身的服务实例。"""
    store = MemorySessionStore()
    dreamer = _RecordingLLM(seed=1)
    director = _RecordingLLM(seed=4)
    sink = events if events is not None else _RecordingEventSink()
    source = memory_source if memory_source is not None else ManualMemorySource(_material())
    service = DreamTalkService(
        dreamer=dreamer,
        director=director,
        store=store,
        memory_source=source,
        events=sink,
        rng=_FixedRng(0.0),
        clock=_FixedClock(),
        dialogue_config=DialogueConfig(max_rounds=max_rounds),
        enabled=enabled,
    )
    return SimpleNamespace(
        service=service,
        store=store,
        dreamer=dreamer,
        director=director,
        sink=sink,
        source=source,
    )


# --------------------------------------------------------------------------- #
# 1. 全链路
# --------------------------------------------------------------------------- #


def test_full_flow_start_interject_wake_recall():
    """创建 → 插话 → 醒来 → recall → 档案回读全链路可用。"""

    async def scenario():
        ctx = _make_service()
        view = await ctx.service.start_session("default", "memory")
        assert [turn.speaker for turn in view.turns] == ["director", "dreamer"]
        assert [turn.seq for turn in view.turns] == [1, 2]
        session_id = view.session.id

        view = await ctx.service.interject(session_id, "我伸手推开那扇门")
        speakers = [turn.speaker for turn in view.turns]
        assert speakers[-3:] == ["awakened", "director", "dreamer"]
        assert [turn.seq for turn in view.turns] == list(range(1, len(view.turns) + 1))

        view = await ctx.service.wake(session_id)
        assert view.session.status == STATUS_ENDED
        assert view.session.title
        assert view.session.summary
        assert isinstance(view.recall, DreamRecall)

        recall = await ctx.service.get_recall(session_id)
        assert recall.session_id == session_id
        assert len(recall.title) <= 12
        assert len(recall.summary) <= 120
        assert set(recall.emotion_residue) == {"valence", "arousal"}

        archive = await ctx.service.get_session(session_id)
        assert len(archive.turns) == 5
        assert archive.session.status == STATUS_ENDED

        recalls = await ctx.service.list_recalls("default")
        assert [item.session_id for item in recalls] == [session_id]

    asyncio.run(scenario())


def test_empty_content_continues_without_awakened_turn():
    """空内容（插话 / advance）只推进一轮，不产生醒者回合。"""

    async def scenario():
        ctx = _make_service()
        view = await ctx.service.start_session("default", "memory")
        session_id = view.session.id

        view = await ctx.service.interject(session_id, "   ")
        assert [turn.speaker for turn in view.turns][-2:] == ["director", "dreamer"]
        assert "awakened" not in [turn.speaker for turn in view.turns]

        view = await ctx.service.advance(session_id)
        assert [turn.speaker for turn in view.turns][-2:] == ["director", "dreamer"]
        assert len(view.turns) == 6
        assert [turn.seq for turn in view.turns] == list(range(1, 7))

    asyncio.run(scenario())


# --------------------------------------------------------------------------- #
# 2. 无梦与素材校验
# --------------------------------------------------------------------------- #


def test_dreamless_session_uses_zero_llm_calls():
    """一夜无梦：零 LLM 调用、无回合、立即结束且带固定摘要。"""

    async def scenario():
        ctx = _make_service()
        view = await ctx.service.start_session("default", "dreamless")
        assert view.turns == []
        assert view.session.status == STATUS_ENDED
        assert view.session.summary
        assert view.recall is not None
        assert ctx.dreamer.calls == []
        assert ctx.director.calls == []
        assert ctx.sink.types() == [
            "dream.session_started",
            "dream.session_completed",
        ]

    asyncio.run(scenario())


def test_explicit_memory_without_material_rejected():
    """显式 memory 且素材无当天记忆：抛 NoMemoryMaterial，不建会话、不调 LLM。"""

    async def scenario():
        source = _CountingMemorySource(MemoryMaterial(source="manual"))
        ctx = _make_service(memory_source=source)
        with pytest.raises(NoMemoryMaterial):
            await ctx.service.start_session("default", "memory")
        assert source.calls == 1
        assert ctx.dreamer.calls == []
        assert ctx.director.calls == []
        assert await ctx.service.list_sessions("default") == []
        assert ctx.sink.events == []

    asyncio.run(scenario())


def test_invalid_mode_rejected_before_collect():
    """非法模式在素材采集前短路，抛 InvalidMode。"""

    async def scenario():
        source = _CountingMemorySource(_material())
        ctx = _make_service(memory_source=source)
        with pytest.raises(InvalidMode):
            await ctx.service.start_session("default", "lucid")
        assert source.calls == 0
        assert ctx.dreamer.calls == []
        assert await ctx.service.list_sessions("default") == []

    asyncio.run(scenario())


def test_memory_collected_once_per_session():
    """一场会话只在入睡时采集一次素材。"""

    async def scenario():
        source = _CountingMemorySource(_material())
        ctx = _make_service(memory_source=source)
        view = await ctx.service.start_session("default", "memory")
        await ctx.service.interject(view.session.id, "我继续向前走")
        await ctx.service.wake(view.session.id)
        assert source.calls == 1

    asyncio.run(scenario())


# --------------------------------------------------------------------------- #
# 3. 错误语义
# --------------------------------------------------------------------------- #


def test_missing_session_raises_not_found():
    """不存在会话：插话 / 醒来 / 读档案 / 读摘要均抛 SessionNotFound。"""

    async def scenario():
        ctx = _make_service()
        with pytest.raises(SessionNotFound):
            await ctx.service.interject("missing", "有人吗")
        with pytest.raises(SessionNotFound):
            await ctx.service.advance("missing")
        with pytest.raises(SessionNotFound):
            await ctx.service.wake("missing")
        with pytest.raises(SessionNotFound):
            await ctx.service.get_session("missing")
        with pytest.raises(SessionNotFound):
            await ctx.service.get_recall("missing")

    asyncio.run(scenario())


def test_duplicate_wake_and_interject_after_end_raise_session_ended():
    """重复 wake 与结束后插话均抛 SessionEnded。"""

    async def scenario():
        ctx = _make_service()
        view = await ctx.service.start_session("default", "wild")
        session_id = view.session.id
        await ctx.service.wake(session_id)

        with pytest.raises(SessionEnded):
            await ctx.service.wake(session_id)
        with pytest.raises(SessionEnded):
            await ctx.service.interject(session_id, "再让我做梦")

    asyncio.run(scenario())


def test_recall_before_wake_raises_session_ended():
    """会话尚未结束时读摘要抛 SessionEnded。"""

    async def scenario():
        ctx = _make_service()
        view = await ctx.service.start_session("default", "wild")
        with pytest.raises(SessionEnded):
            await ctx.service.get_recall(view.session.id)

    asyncio.run(scenario())


# --------------------------------------------------------------------------- #
# 4. 隔离
# --------------------------------------------------------------------------- #


def test_agent_isolation_between_sessions():
    """A 的会话在 B 的列表与摘要中不可见。"""

    async def scenario():
        ctx = _make_service()
        view_a = await ctx.service.start_session("agent-A", "wild")
        await ctx.service.start_session("agent-B", "wild")

        sessions_a = await ctx.service.list_sessions("agent-A")
        sessions_b = await ctx.service.list_sessions("agent-B")
        assert [item.agent_id for item in sessions_a] == ["agent-A"]
        assert [item.agent_id for item in sessions_b] == ["agent-B"]

        await ctx.service.wake(view_a.session.id)
        assert len(await ctx.service.list_recalls("agent-A")) == 1
        assert await ctx.service.list_recalls("agent-B") == []
        assert await ctx.service.list_sessions("agent-C") == []

    asyncio.run(scenario())


def test_consecutive_sessions_do_not_inherit_context():
    """连续两场不继承：第二场 messages 不含第一场哨兵素材。"""

    async def scenario():
        source = _SequenceMemorySource(
            _material([_SENTINEL]),
            _material(["第二场的风声"]),
        )
        ctx = _make_service(memory_source=source)

        await ctx.service.start_session("default", "memory")
        assert _SENTINEL in ctx.dreamer.texts() + ctx.director.texts()

        ctx.dreamer.calls.clear()
        ctx.director.calls.clear()
        await ctx.service.start_session("default", "memory")
        second_texts = ctx.dreamer.texts() + ctx.director.texts()
        assert "第二场的风声" in second_texts
        assert _SENTINEL not in second_texts
        assert source.calls == 2

    asyncio.run(scenario())


# --------------------------------------------------------------------------- #
# 5. 事件与状态
# --------------------------------------------------------------------------- #


def test_events_three_types_emitted_once_per_transition():
    """事件 3 类齐全：started 1 次、turn_added 逐回合、completed 1 次。"""

    async def scenario():
        ctx = _make_service()
        view = await ctx.service.start_session("default", "memory")
        session_id = view.session.id
        await ctx.service.interject(session_id, "我伸手推开那扇门")
        await ctx.service.wake(session_id)

        types = ctx.sink.types()
        assert types.count("dream.session_started") == 1
        assert types.count("dream.session_completed") == 1
        assert types.count("dream.turn_added") == 5

        started = ctx.sink.events[0]
        assert started[0] == "dream.session_started"
        assert started[1]["session_id"] == session_id
        assert started[1]["mode"] == "memory"
        assert "agent_id" in started[1]

        turn_event = [item for item in ctx.sink.events if item[0] == "dream.turn_added"][0]
        assert turn_event[1]["session_id"] == session_id
        assert turn_event[1]["turn"]["seq"] == 1
        assert turn_event[1]["turn"]["speaker"] == "director"

        completed = ctx.sink.events[-1]
        assert completed[0] == "dream.session_completed"
        assert completed[1]["status"] == STATUS_ENDED
        assert completed[1]["summary"]

    asyncio.run(scenario())


def test_event_sink_failure_does_not_break_dream():
    """事件出口抛错时梦境链路仍可完成。"""

    async def scenario():
        ctx = _make_service(events=_ExplodingEventSink())
        view = await ctx.service.start_session("default", "memory")
        assert view.session.status != STATUS_ENDED
        view = await ctx.service.wake(view.session.id)
        assert view.session.status == STATUS_ENDED
        assert view.recall is not None

    asyncio.run(scenario())


def test_get_status_idle_and_disabled():
    """get_status 返回 idle / disabled 口径与契约版本。"""

    async def scenario():
        ctx = _make_service()
        status = ctx.service.get_status()
        assert status == {
            "status": "idle",
            "enabled": True,
            "contract_version": CONTRACT_VERSION,
            "sessions": 0,
        }
        await ctx.service.start_session("default", "dreamless")
        assert ctx.service.get_status()["sessions"] == 1

        disabled = _make_service(enabled=False).service.get_status()
        assert disabled["status"] == "disabled"
        assert disabled["enabled"] is False
        assert disabled["contract_version"] == "1.0"

    asyncio.run(scenario())
