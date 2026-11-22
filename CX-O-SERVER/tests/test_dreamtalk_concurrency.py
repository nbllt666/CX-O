"""DreamTalk 门面并发测试：同会话推进串行化与重复 wake 语义。

覆盖：
1. 同会话并发 ``interject``：全部成功、回合序号连续、醒者回合不重复不丢失；
2. 同会话并发 ``wake``：只有一次成功，其余抛 ``SessionEnded``，完成事件只发一次；
3. 结束后并发 ``interject`` 全部抛 ``SessionEnded``，不产生新回合。

运行：python -m pytest tests/test_dreamtalk_concurrency.py -q
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any, Dict, List

from server.autonomy.dreamtalk import DreamTalkService
from server.autonomy.dreamtalk.adapters import (
    ManualMemorySource,
    MemorySessionStore,
    MockLLMClient,
)
from server.autonomy.dreamtalk.core.dialogue import DialogueConfig
from server.autonomy.dreamtalk.core.errors import SessionEnded
from server.autonomy.dreamtalk.core.models import STATUS_ENDED, MemoryMaterial


class _FixedRng:
    """固定随机源。"""

    def random(self) -> float:
        """返回固定随机值。"""
        return 0.0


class _FixedClock:
    """每次调用递增一秒的固定时钟。"""

    def __init__(self, start: str = "2026-11-22T22:00:00"):
        self._now = datetime.fromisoformat(start)

    def now(self) -> datetime:
        """返回当前时间并前进一秒。"""
        current = self._now
        self._now = self._now + timedelta(seconds=1)
        return current


class _RecordingEventSink:
    """记录全部事件的测试事件出口。"""

    def __init__(self):
        self.events: List[Any] = []

    async def emit(self, event_type: str, data: Dict[str, Any]) -> None:
        """记录事件类型与载荷。"""
        self.events.append((event_type, dict(data or {})))

    def count(self, event_type: str) -> int:
        """统计某类事件出现次数。"""
        return sum(1 for item, _ in self.events if item == event_type)


def _make_service() -> SimpleNamespace:
    """构造使用内存存储与确定性 Mock LLM 的服务。"""
    sink = _RecordingEventSink()
    service = DreamTalkService(
        dreamer=MockLLMClient(seed=1),
        director=MockLLMClient(seed=4),
        store=MemorySessionStore(),
        memory_source=ManualMemorySource(
            MemoryMaterial(day_memories=["午后的旧歌"], entities=["旧钥匙"], source="manual")
        ),
        events=sink,
        rng=_FixedRng(),
        clock=_FixedClock(),
        dialogue_config=DialogueConfig(max_rounds=20),
    )
    return SimpleNamespace(service=service, sink=sink)


def test_concurrent_interject_is_serialized():
    """同会话并发插话全部成功，回合序号连续且醒者回合不重复。"""

    async def scenario():
        ctx = _make_service()
        view = await ctx.service.start_session("default", "memory")
        session_id = view.session.id
        contents = ["我伸手推开那扇门", "我走进倒着下的雨里", "我听见有人在叫我的名字"]

        results = await asyncio.gather(
            *[ctx.service.interject(session_id, content) for content in contents],
            return_exceptions=True,
        )
        assert [item for item in results if isinstance(item, BaseException)] == []

        archive = await ctx.service.get_session(session_id)
        speakers = [turn.speaker for turn in archive.turns]
        assert speakers[:2] == ["director", "dreamer"]
        assert len(archive.turns) == 2 + len(contents) * 3
        assert [turn.seq for turn in archive.turns] == list(
            range(1, len(archive.turns) + 1)
        )

        awakened = [turn.content for turn in archive.turns if turn.speaker == "awakened"]
        assert sorted(awakened) == sorted(contents)
        assert ctx.sink.count("dream.turn_added") == len(archive.turns)
        assert ctx.sink.count("dream.session_completed") == 0

    asyncio.run(scenario())


def test_concurrent_wake_succeeds_only_once():
    """并发 wake 只有一次成功，其余抛 SessionEnded，完成事件只发一次。"""

    async def scenario():
        ctx = _make_service()
        view = await ctx.service.start_session("default", "wild")
        session_id = view.session.id

        results = await asyncio.gather(
            ctx.service.wake(session_id),
            ctx.service.wake(session_id),
            return_exceptions=True,
        )
        succeeded = [item for item in results if not isinstance(item, BaseException)]
        failed = [item for item in results if isinstance(item, BaseException)]
        assert len(succeeded) == 1
        assert len(failed) == 1
        assert isinstance(failed[0], SessionEnded)
        assert ctx.sink.count("dream.session_completed") == 1

        archive = await ctx.service.get_session(session_id)
        assert archive.session.status == STATUS_ENDED

    asyncio.run(scenario())


def test_concurrent_interject_after_end_all_rejected():
    """会话结束后并发插话全部抛 SessionEnded，不新增回合。"""

    async def scenario():
        ctx = _make_service()
        view = await ctx.service.start_session("default", "wild")
        session_id = view.session.id
        await ctx.service.wake(session_id)
        before = len((await ctx.service.get_session(session_id)).turns)

        results = await asyncio.gather(
            ctx.service.interject(session_id, "还要继续"),
            ctx.service.interject(session_id, ""),
            ctx.service.advance(session_id),
            return_exceptions=True,
        )
        assert all(isinstance(item, SessionEnded) for item in results)
        after = len((await ctx.service.get_session(session_id)).turns)
        assert after == before
        assert ctx.sink.count("dream.session_completed") == 1

    asyncio.run(scenario())
