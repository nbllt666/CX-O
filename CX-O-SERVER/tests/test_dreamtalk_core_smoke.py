"""DreamTalk 核心层冒烟测试：不启动 HTTP / 不依赖真实 LLM 与数据库。

覆盖：
1. 核心层可导入且契约版本为 "1.0"；
2. ``select_mode`` 无素材时绝不选中记忆梦、显式记忆梦无素材被拒、非法模式被拒；
3. ``check_text`` 六类事实断言命中与正常梦境放行；
4. ``DreamDialogue.build_messages`` 只接受 DreamContext（无 history 参数）；
5. 模型 ``to_dict`` / ``from_row`` 纯转换（含 agent_id）；
6. 双 LLM 编排：无梦零调用、最大轮数自动结束、结束插话 409、越界重写一次。

运行：python -m pytest tests/test_dreamtalk_core_smoke.py -q
"""

from __future__ import annotations

import asyncio
import inspect
from datetime import datetime, timedelta
from typing import Any, Dict, List, Sequence

import pytest

from server.autonomy.dreamtalk import CONTRACT_VERSION
from server.autonomy.dreamtalk.core.dialogue import DialogueConfig, DreamDialogue
from server.autonomy.dreamtalk.core.errors import InvalidMode, NoMemoryMaterial, SessionEnded
from server.autonomy.dreamtalk.core.filter import DREAM_BROKEN_TEXT, check_text
from server.autonomy.dreamtalk.core.modes import ModeWeights, select_mode
from server.autonomy.dreamtalk.core.models import (
    MODE_DREAMLESS,
    MODE_MEMORY,
    MODE_WILD,
    STATUS_ENDED,
    DreamSession,
    Emotion,
    MemoryMaterial,
    Message,
    Turn,
)


class _FixedRandom:
    """固定随机源。"""

    def __init__(self, value: float):
        self.value = value

    def random(self) -> float:
        return self.value


class _FixedClock:
    """每次调用递增一秒的固定时钟。"""

    def __init__(self, start: str = "2026-11-22T22:00:00"):
        self._now = datetime.fromisoformat(start)

    def now(self) -> datetime:
        current = self._now
        self._now = self._now + timedelta(seconds=1)
        return current


class _MemoryStore:
    """测试用内存存储替身（实现 SessionStore 端口）。"""

    def __init__(self):
        self._sessions: Dict[str, DreamSession] = {}
        self._turns: Dict[str, List[Turn]] = {}
        self._order: List[str] = []

    def create_session(self, session: DreamSession) -> None:
        self._sessions[session.id] = session
        self._turns[session.id] = []
        self._order.append(session.id)

    def get_session(self, session_id: str):
        return self._sessions.get(session_id)

    def list_sessions(self, agent_id: str = "default", limit: int = 20) -> List[DreamSession]:
        ids = [sid for sid in reversed(self._order) if self._sessions[sid].agent_id == agent_id]
        return [self._sessions[sid] for sid in ids[: max(int(limit), 0)]]

    def append_turn(
        self,
        session_id: str,
        speaker: str,
        content: str,
        flagged: bool = False,
        created_at: str = "",
    ) -> Turn:
        turns = self._turns.setdefault(session_id, [])
        turn = Turn(
            seq=len(turns) + 1,
            speaker=speaker,
            content=content,
            flagged=flagged,
            created_at=created_at,
            id="{0}-{1}".format(session_id, len(turns) + 1),
            session_id=session_id,
        )
        turns.append(turn)
        return turn

    def get_turns(self, session_id: str) -> List[Turn]:
        return list(self._turns.get(session_id, []))

    def end_session(
        self,
        session_id: str,
        *,
        title: str,
        summary: str,
        emotion_residue: Dict[str, float],
        ended_at: str,
    ) -> None:
        session = self._sessions[session_id]
        session.status = STATUS_ENDED
        session.title = title
        session.summary = summary
        session.emotion_residue = dict(emotion_residue or {})
        session.ended_at = ended_at

    def update_summary(
        self,
        session_id: str,
        *,
        title: str,
        summary: str,
        emotion_residue: Dict[str, float],
    ) -> None:
        session = self._sessions[session_id]
        session.title = title
        session.summary = summary
        session.emotion_residue = dict(emotion_residue or {})

    def last_mode(self):
        if not self._order:
            return None
        return self._sessions[self._order[-1]].mode


class _RecordingLLM:
    """按序返回预设文本并记录每次 messages 的确定性客户端。"""

    def __init__(self, texts: Sequence[str]):
        self._texts = list(texts)
        self.calls: List[List[Message]] = []
        self.temperatures: List[float] = []

    async def chat(self, messages: Sequence[Message], *, temperature: float) -> str:
        self.calls.append([Message(role=m.role, content=m.content) for m in messages])
        self.temperatures.append(temperature)
        if self._texts:
            return self._texts.pop(0)
        return "我沿着灯影继续向前，脚下没有声音。"


def _material(memories: Sequence[str] = ("午后便利店的旧歌",)) -> MemoryMaterial:
    return MemoryMaterial(day_memories=list(memories), entities=["旧钥匙"], source="cxo")


def _dialogue(*, dreamer_texts, director_texts, max_rounds: int = 8):
    """构造一个只依赖内存替身的编排器。"""
    store = _MemoryStore()
    dreamer = _RecordingLLM(dreamer_texts)
    director = _RecordingLLM(director_texts)
    dialogue = DreamDialogue(
        dreamer=dreamer,
        director=director,
        store=store,
        rng=_FixedRandom(0.0),
        clock=_FixedClock(),
        config=DialogueConfig(max_rounds=max_rounds),
    )
    return dialogue, store, dreamer, director


# --------------------------------------------------------------------------- #
# 1. 导入与契约版本
# --------------------------------------------------------------------------- #


def test_core_layer_imports():
    """核心层可导入且契约版本为 1.0。"""
    assert CONTRACT_VERSION == "1.0"


# --------------------------------------------------------------------------- #
# 2. 模式决策
# --------------------------------------------------------------------------- #


def test_select_mode_without_memories_never_memory():
    """无素材时自动模式绝不选中记忆梦。"""
    for roll in (0.0, 0.1, 0.5, 0.9, 0.999):
        mode, reason = select_mode(
            [], Emotion(), ModeWeights(), _FixedRandom(roll)
        )
        assert mode in {MODE_WILD, MODE_DREAMLESS}
        assert "记忆梦" not in reason or "没有" in reason


def test_forced_memory_without_material_rejected():
    """显式记忆梦缺少素材时抛 NoMemoryMaterial。"""
    with pytest.raises(NoMemoryMaterial):
        select_mode([], Emotion(), ModeWeights(), _FixedRandom(0.0), forced=MODE_MEMORY)


def test_invalid_forced_mode_rejected():
    """非法模式抛 InvalidMode。"""
    with pytest.raises(InvalidMode):
        select_mode(["a"], Emotion(), ModeWeights(), _FixedRandom(0.0), forced="normal")


def test_high_emotion_biases_wild():
    """高情绪强度偏向天马行空。"""
    mode, reason = select_mode(
        ["地铁里有人吹口哨", "雨停在半空", "钥匙找不到锁"],
        Emotion(valence=-0.4, arousal=0.5),
        ModeWeights(),
        _FixedRandom(0.5),
    )
    assert mode == MODE_WILD
    assert "情绪翻涌" in reason


# --------------------------------------------------------------------------- #
# 3. 事实性断言闸门
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "text",
    [
        "你昨天答应过我要一起去看海。",
        "你刚才明明站在门口。",
        "你说过那盏灯不会灭。",
        "你曾经把它埋在树下。",
        "你做了那件谁都不愿提起的事。",
        "我记得你把钥匙放进了杯子。",
    ],
)
def test_check_text_blocks_factual_assertions(text: str):
    """六类事实性断言均被命中。"""
    assert check_text(text)


@pytest.mark.parametrize(
    "text",
    [
        "雾从地板缝里升起来，走廊尽头有一盏不断换色的灯。",
        "我把影子折成纸船，放进铁轨之间的水里。",
        "",
    ],
)
def test_check_text_passes_normal_dream_text(text: str):
    """正常梦境文本与空文本放行。"""
    assert check_text(text) == []


# --------------------------------------------------------------------------- #
# 4. 上下文隔离：build_messages 只接受 DreamContext
# --------------------------------------------------------------------------- #


def test_build_messages_signature_has_no_history():
    """build_messages(context, role) 不含任何外部历史参数。"""
    params = list(inspect.signature(DreamDialogue.build_messages).parameters)
    assert params == ["self", "context", "role"]
    assert "history" not in params


# --------------------------------------------------------------------------- #
# 5. 模型纯转换
# --------------------------------------------------------------------------- #


def test_session_to_dict_and_from_row_roundtrip():
    """会话 to_dict / from_row 纯转换保留 agent_id 与摘要字段。"""
    session = DreamSession(
        id="s-1",
        agent_id="cxo",
        created_at="2026-11-22T22:00:00",
        mode=MODE_MEMORY,
        mode_reason="手动指定：记忆梦",
        status=STATUS_ENDED,
        material=_material(),
        title="雾中的门",
        summary="醒来时只剩一点潮湿的光。",
        emotion_residue={"valence": 0.1, "arousal": 0.2},
        ended_at="2026-11-22T22:10:00",
        turn_count=2,
    )
    payload = session.to_dict()
    assert payload["agent_id"] == "cxo"
    assert payload["turn_count"] == 2

    restored = DreamSession.from_row(
        {
            "id": payload["id"],
            "agent_id": payload["agent_id"],
            "created_at": payload["created_at"],
            "mode": payload["mode"],
            "mode_reason": payload["mode_reason"],
            "status": payload["status"],
            "seeds_json": '["午后便利店的旧歌"]',
            "entities_json": '["旧钥匙"]',
            "emotion_json": '{"valence": 0.3, "arousal": 0.4}',
            "material_source": "cxo",
            "title": payload["title"],
            "summary": payload["summary"],
            "emotion_residue_json": '{"valence": 0.1, "arousal": 0.2}',
            "ended_at": payload["ended_at"],
            "turn_count": payload["turn_count"],
        }
    )
    assert restored.agent_id == "cxo"
    assert restored.material.day_memories == ["午后便利店的旧歌"]
    assert restored.material.emotion.valence == 0.3
    assert restored.to_dict() == payload


# --------------------------------------------------------------------------- #
# 6. 双 LLM 编排
# --------------------------------------------------------------------------- #


def test_dreamless_session_uses_zero_llm_calls():
    """一夜无梦不调用任何 LLM，直接结束并带摘要。"""
    dialogue, store, dreamer, director = _dialogue(
        dreamer_texts=[], director_texts=[]
    )
    view = asyncio.run(
        dialogue.start(_material([]), MODE_DREAMLESS, "手动指定：一夜无梦", agent_id="cxo")
    )
    assert view.turns == []
    assert view.session.status == STATUS_ENDED
    assert view.session.agent_id == "cxo"
    assert view.session.summary
    assert view.recall is not None
    assert dreamer.calls == [] and director.calls == []
    assert store.get_session(view.session.id).status == STATUS_ENDED


def test_start_opens_with_director_then_dreamer():
    """记忆梦开场顺序为 导演 → 梦者，提示词不含梦外哨兵。"""
    dialogue, store, dreamer, director = _dialogue(
        dreamer_texts=["我推开那扇没有把手的门。"],
        director_texts=["走廊尽头的灯一盏一盏亮起。"],
    )
    view = asyncio.run(
        dialogue.start(_material(), MODE_MEMORY, "手动指定：记忆梦", agent_id="cxo")
    )
    assert [turn.speaker for turn in view.turns] == ["director", "dreamer"]
    assert [turn.seq for turn in view.turns] == [1, 2]
    assert view.session.status == "active"
    flat = "\n".join(
        message.content for call in dreamer.calls + director.calls for message in call
    )
    assert "午后便利店的旧歌" in flat
    assert "梦外-哨兵" not in flat
    assert len(store.get_turns(view.session.id)) == 2


def test_max_rounds_ends_session_and_rejects_more_turns():
    """达到最大轮数自动结束；结束后插话返回 409 语义。"""
    dialogue, _store, _dreamer, _director = _dialogue(
        dreamer_texts=["我向前走，脚下的地板像水面一样泛起涟漪。"],
        director_texts=["雾把四周的轮廓擦掉了。"],
        max_rounds=1,
    )
    view = asyncio.run(dialogue.start(_material(), MODE_MEMORY, "手动指定：记忆梦"))
    assert view.session.status == STATUS_ENDED
    assert view.session.title
    assert view.session.summary
    assert len(view.session.summary) <= 120
    assert view.recall is not None

    with pytest.raises(SessionEnded):
        asyncio.run(dialogue.interject(view.session.id, "还想继续"))


def test_empty_text_retries_then_placeholder():
    """空文本重试一次后以固定占位收尾。"""
    dialogue, _store, dreamer, _director = _dialogue(
        dreamer_texts=["", ""],
        director_texts=["雾把站台的轮廓擦掉了。"],
    )
    view = asyncio.run(dialogue.start(_material(["雾"]), MODE_MEMORY, "手动指定：记忆梦"))
    dreamer_turn = [turn for turn in view.turns if turn.speaker == "dreamer"][0]
    assert dreamer_turn.content == DREAM_BROKEN_TEXT
    assert len(dreamer.calls) == 2


def test_factual_assertion_is_rewritten_once():
    """首次越界触发一次纠正重写，重写后放行且不标记。"""
    dialogue, _store, dreamer, _director = _dialogue(
        dreamer_texts=[
            "你昨天答应过我，会在雪停之前回来。",
            "雪落在没有门牌的房间，我把约定折成一只纸鸟。",
        ],
        director_texts=["站台空无一人，雪越下越大。"],
    )
    view = asyncio.run(dialogue.start(_material(["雪"]), MODE_MEMORY, "手动指定：记忆梦"))
    dreamer_turn = [turn for turn in view.turns if turn.speaker == "dreamer"][0]
    assert dreamer_turn.flagged is False
    assert "你昨天" not in dreamer_turn.content
    assert len(dreamer.calls) == 2
    assert "梦的契约" in dreamer.calls[1][-1].content
