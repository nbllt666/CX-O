"""DreamTalk 双 LLM 编排测试：只依赖 Mock 客户端 + 内存存储 + 固定时钟 / 随机源。

按 CX-O 的实现签名编写（``DreamDialogue.build_messages(context, role)``，
``start(material, mode, mode_reason, agent_id=...)``），不启动 HTTP、不触碰 SQLite。

覆盖：
1. 开场顺序 director → dreamer；
2. 插话顺序 awakened → director → dreamer；
3. 空内容只推进一轮，不产生醒者回合；
4. dreamless 零 LLM 调用、无回合、立即结束并带摘要；
5. 达到 ``max_rounds`` 自动结束并生成摘要；
6. 重复 wake 与会话结束后插话抛 ``SessionEnded``（409）；
7. 摘要 LLM 失败时本地截断降级，仍返回摘要；
8. 梦外哨兵文本不进入 messages（``build_messages`` 只吃 ``DreamContext``）；
9. 连续两场不继承（第二场 messages 不含第一场素材 / 醒者哨兵）；
10. ``build_messages`` 参数顺序为 ``(context, role)``，无外部历史参数。

运行：python -m pytest tests/test_dreamtalk_dialogue.py -q
"""

from __future__ import annotations

import asyncio
import inspect
from datetime import datetime, timedelta
from typing import Any, Dict, List, Sequence

import pytest

from server.autonomy.dreamtalk.adapters import MemorySessionStore, MockLLMClient
from server.autonomy.dreamtalk.core.dialogue import DialogueConfig, DreamDialogue
from server.autonomy.dreamtalk.core.errors import SessionEnded
from server.autonomy.dreamtalk.core.models import (
    MODE_DREAMLESS,
    MODE_MEMORY,
    MODE_WILD,
    SPEAKER_AWAKENED,
    SPEAKER_DIRECTOR,
    SPEAKER_DREAMER,
    STATUS_ACTIVE,
    STATUS_ENDED,
    DreamContext,
    MemoryMaterial,
    Turn,
)

_SUMMARY_MARKER = "梦醒后的记录者"
_SENTINEL_FIRST = "第一场-素材-哨兵-ALPHA"
_SENTINEL_AWAKENED = "第一场-醒者-哨兵-BETA"
_SENTINEL_OUTSIDE = "梦外-聊天-哨兵-GAMMA"


# --------------------------------------------------------------------------- #
# 测试替身
# --------------------------------------------------------------------------- #


class _FixedRandom:
    """固定随机源；编排本身不消耗随机性，仅保持端口签名一致。"""

    def __init__(self, value: float = 0.0):
        self.value = value

    def random(self) -> float:
        """返回固定随机值。"""
        return self.value


class _FixedClock:
    """每次调用递增一秒的固定时钟，保证时间戳可预期且单调。"""

    def __init__(self, start: str = "2026-11-22T22:00:00"):
        self._now = datetime.fromisoformat(start)

    def now(self) -> datetime:
        """返回当前固定时间并前进一秒。"""
        current = self._now
        self._now = self._now + timedelta(seconds=1)
        return current


class _RecordingLLM:
    """记录每次 messages 与温度，并委托 ``MockLLMClient`` 生成确定性文本。"""

    def __init__(self, seed: int = 0):
        self._inner = MockLLMClient(seed=seed)
        self.calls: List[List[Any]] = []
        self.temperatures: List[float] = []

    async def chat(self, messages: Sequence[Any], *, temperature: float = 0.0) -> str:
        """记录消息快照后返回 Mock 文本。"""
        self.calls.append(list(messages))
        self.temperatures.append(float(temperature))
        return await self._inner.chat(messages, temperature=temperature)

    def flat_text(self) -> str:
        """把已记录的全部消息内容拼成一段文本，便于哨兵检索。"""
        return "\n".join(
            str(getattr(message, "content", ""))
            for call in self.calls
            for message in call
        )


class _FailingSummaryLLM:
    """回合正常生成，但摘要调用抛错，用于验证醒来摘要的本地降级。"""

    def __init__(self, seed: int = 2):
        self._inner = MockLLMClient(seed=seed)
        self.calls: List[List[Any]] = []
        self.summary_attempts = 0

    async def chat(self, messages: Sequence[Any], *, temperature: float = 0.0) -> str:
        """摘要请求抛错，其余请求委托 Mock 客户端。"""
        self.calls.append(list(messages))
        if _SUMMARY_MARKER in _system_text(messages):
            self.summary_attempts += 1
            raise RuntimeError("摘要模型不可用")
        return await self._inner.chat(messages, temperature=temperature)


def _system_text(messages: Sequence[Any]) -> str:
    """提取第一条 system 消息内容；缺失时返回空串。"""
    for message in messages:
        if str(getattr(message, "role", "")) == "system":
            return str(getattr(message, "content", ""))
    return ""


# --------------------------------------------------------------------------- #
# 构造辅助
# --------------------------------------------------------------------------- #


def _material(memories: Sequence[str] = ("午后便利店的旧歌",), entities=("旧钥匙",)):
    """构造一份含当天记忆的素材快照。"""
    return MemoryMaterial(
        day_memories=list(memories), entities=list(entities), source="manual"
    )


def _make_dialogue(
    *,
    dreamer=None,
    director=None,
    store=None,
    max_rounds: int = 8,
):
    """构造只依赖测试替身的编排器。"""
    store = store if store is not None else MemorySessionStore()
    dreamer = dreamer if dreamer is not None else _RecordingLLM(seed=1)
    director = director if director is not None else _RecordingLLM(seed=4)
    dialogue = DreamDialogue(
        dreamer=dreamer,
        director=director,
        store=store,
        rng=_FixedRandom(),
        clock=_FixedClock(),
        config=DialogueConfig(max_rounds=max_rounds),
    )
    return dialogue, store, dreamer, director


def _start(dialogue, material=None, mode: str = MODE_MEMORY, reason: str = "手动指定：记忆梦"):
    """启动一场会话。"""
    return asyncio.run(
        dialogue.start(
            material if material is not None else _material(),
            mode,
            reason,
            agent_id="default",
        )
    )


# --------------------------------------------------------------------------- #
# 1. 开场与插话顺序
# --------------------------------------------------------------------------- #


def test_start_opens_with_director_then_dreamer():
    """开场严格为 director → dreamer，seq 连续，会话处于进行中。"""
    dialogue, store, dreamer, director = _make_dialogue()
    view = _start(dialogue)

    assert [turn.speaker for turn in view.turns] == [SPEAKER_DIRECTOR, SPEAKER_DREAMER]
    assert [turn.seq for turn in view.turns] == [1, 2]
    assert all(turn.content.strip() for turn in view.turns)
    assert view.session.status == STATUS_ACTIVE
    assert len(store.get_turns(view.session.id)) == 2

    assert "【你的身份：潜意识导演】" in _system_text(director.calls[0])
    assert "【你的身份：梦者】" in _system_text(dreamer.calls[0])
    assert "午后便利店的旧歌" in _system_text(director.calls[0])


def test_interject_inserts_awakened_then_full_round():
    """插话顺序严格为 awakened → director → dreamer，且序号连续。"""
    dialogue, _store, _dreamer, _director = _make_dialogue()
    view = _start(dialogue)

    advanced = asyncio.run(dialogue.interject(view.session.id, "我伸手推开那扇门"))
    speakers = [turn.speaker for turn in advanced.turns]
    assert speakers[-3:] == [SPEAKER_AWAKENED, SPEAKER_DIRECTOR, SPEAKER_DREAMER]
    assert advanced.turns[-3].content == "我伸手推开那扇门"
    assert [turn.seq for turn in advanced.turns] == list(range(1, 6))


def test_empty_content_only_advances_one_round():
    """空内容等价「继续做梦」，只推进一轮且不产生醒者回合。"""
    dialogue, _store, _dreamer, _director = _make_dialogue()
    view = _start(dialogue)

    advanced = asyncio.run(dialogue.interject(view.session.id, "   "))
    speakers = [turn.speaker for turn in advanced.turns]
    assert speakers == [SPEAKER_DIRECTOR, SPEAKER_DREAMER, SPEAKER_DIRECTOR, SPEAKER_DREAMER]
    assert SPEAKER_AWAKENED not in speakers
    assert [turn.seq for turn in advanced.turns] == [1, 2, 3, 4]


# --------------------------------------------------------------------------- #
# 2. 无梦、最大轮数与结束语义
# --------------------------------------------------------------------------- #


def test_dreamless_uses_zero_llm_calls():
    """一夜无梦：零 LLM 调用、无回合、立即结束且带固定摘要。"""
    dialogue, _store, dreamer, director = _make_dialogue()
    view = _start(
        dialogue,
        _material([]),
        MODE_DREAMLESS,
        "意识沉入安静的深水，今夜无梦",
    )

    assert view.turns == []
    assert view.session.status == STATUS_ENDED
    assert view.session.title == "一夜无梦"
    assert view.session.summary
    assert view.recall is not None
    assert dreamer.calls == []
    assert director.calls == []


def test_max_rounds_auto_ends_session():
    """达到 max_rounds 自动结束，并立即具备醒来摘要。"""
    dialogue, _store, _dreamer, _director = _make_dialogue(max_rounds=1)
    view = _start(dialogue)

    assert view.session.status == STATUS_ENDED
    assert view.session.title
    assert view.session.summary
    assert len(view.session.summary) <= 120
    assert view.recall is not None


def test_repeated_wake_and_interject_after_end_raise_conflict():
    """重复 wake 与会话结束后插话抛 SessionEnded（409）。"""
    dialogue, _store, _dreamer, _director = _make_dialogue()
    view = _start(dialogue, mode=MODE_WILD, reason="手动指定：天马行空")
    ended = asyncio.run(dialogue.wake(view.session.id))
    assert ended.session.status == STATUS_ENDED

    with pytest.raises(SessionEnded) as wake_error:
        asyncio.run(dialogue.wake(view.session.id))
    assert wake_error.value.status_code == 409

    with pytest.raises(SessionEnded) as interject_error:
        asyncio.run(dialogue.interject(view.session.id, "再让我做梦"))
    assert interject_error.value.status_code == 409


# --------------------------------------------------------------------------- #
# 3. 摘要降级
# --------------------------------------------------------------------------- #


def test_summary_degrades_locally_when_llm_fails():
    """摘要 LLM 失败时使用本地截断摘要，不抛异常且仍返回 recall。"""
    failing = _FailingSummaryLLM()
    dialogue, _store, dreamer, _director = _make_dialogue(director=failing)
    view = _start(dialogue)

    woken = asyncio.run(dialogue.wake(view.session.id))
    assert failing.summary_attempts == 1
    assert woken.session.status == STATUS_ENDED
    assert woken.session.title == "无名之梦"
    assert woken.session.summary
    assert len(woken.session.summary) <= 120
    assert woken.recall is not None
    assert woken.session.summary == woken.recall.summary
    assert dreamer.calls


# --------------------------------------------------------------------------- #
# 4. 上下文隔离
# --------------------------------------------------------------------------- #


def test_outside_text_never_enters_messages():
    """梦外哨兵文本不进入 messages；消息只由素材、梦内回合与本轮指令构成。"""
    dialogue, _store, _dreamer, _director = _make_dialogue()
    context = DreamContext(
        material=_material(["午后便利店的旧歌"]),
        turns=[
            Turn(seq=1, speaker=SPEAKER_DIRECTOR, content="走廊尽头的灯一盏盏亮起。")
        ],
        mode=MODE_MEMORY,
        session_id="session-1",
    )

    messages = dialogue.build_messages(context, SPEAKER_DREAMER)
    flat = "\n".join(message.content for message in messages)

    assert _SENTINEL_OUTSIDE not in flat
    assert "今夜素材" in messages[0].content
    assert "午后便利店的旧歌" in messages[0].content
    assert messages[1].role == "user"
    assert messages[1].content == "[潜意识导演] 走廊尽头的灯一盏盏亮起。"
    assert len(messages) == 3


def test_consecutive_sessions_do_not_inherit_context():
    """连续两场不继承：第二场 messages 不含第一场素材与醒者哨兵。"""
    dialogue, _store, dreamer, director = _make_dialogue()

    first = _start(dialogue, _material([_SENTINEL_FIRST]))
    asyncio.run(dialogue.interject(first.session.id, _SENTINEL_AWAKENED))
    assert _SENTINEL_FIRST in dreamer.flat_text() + director.flat_text()
    assert _SENTINEL_AWAKENED in dreamer.flat_text() + director.flat_text()

    dreamer.calls.clear()
    director.calls.clear()

    second = _start(dialogue, _material(["第二场的风声"]))
    second_texts = dreamer.flat_text() + director.flat_text()

    assert "第二场的风声" in second_texts
    assert _SENTINEL_FIRST not in second_texts
    assert _SENTINEL_AWAKENED not in second_texts
    assert _SENTINEL_OUTSIDE not in second_texts
    assert second.session.id != first.session.id
    assert [turn.speaker for turn in second.turns] == [
        SPEAKER_DIRECTOR,
        SPEAKER_DREAMER,
    ]


def test_build_messages_signature_matches_cxo_order():
    """CX-O 的 build_messages 参数顺序为 (context, role)，无外部历史参数。"""
    params = list(inspect.signature(DreamDialogue.build_messages).parameters)
    assert params == ["self", "context", "role"]
    assert "history" not in params
