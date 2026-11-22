"""DreamTalk 适配器测试：LLM / 记忆源 / 存储 / 事件。

覆盖：
1. ``MockLLMClient`` 确定性、调用计数、摘要 JSON 形状；
2. ``CXOModelRouterAdapter`` 成功（``.content`` 与纯字符串）与失败 / 空内容降级；
3. ``CXOMemorySource`` 的 dataclass / dict 快照映射与采集异常空快照；
4. ``SQLiteSessionStore`` 建库 / WAL / 创建 / 读取 / agent 隔离 / seq 单调 /
   get_turns 顺序 / end_session / update_summary / last_mode；
5. ``MemorySessionStore`` 同签名替身；
6. ``NullEventSink`` / ``WSEventSink`` 广播与异常隔离。

运行：python -m pytest tests/test_dreamtalk_adapters.py -q
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from types import SimpleNamespace
from typing import Any, List

import pytest

from server.autonomy.dream.collector import DreamMaterialSnapshot
from server.autonomy.dreamtalk.adapters import (
    CXOMemorySource,
    CXOModelRouterAdapter,
    ManualMemorySource,
    MemorySessionStore,
    MockLLMClient,
    NullEventSink,
    SQLiteSessionStore,
    WSEventSink,
)
from server.autonomy.dreamtalk.core.models import (
    STATUS_ACTIVE,
    STATUS_ENDED,
    DreamSession,
    Emotion,
    MemoryMaterial,
    Message,
)

_DIRECTOR_SYSTEM = "【你的身份：潜意识导演】"
_SUMMARY_SYSTEM = "你是梦醒后的记录者。只输出 JSON。"


# --------------------------------------------------------------------------- #
# 辅助
# --------------------------------------------------------------------------- #


class _FakeLLMClient:
    """记录调用参数的假 CX-O 模型客户端。"""

    def __init__(self, response: Any):
        self._response = response
        self.calls = 0
        self.last_messages: List[dict] = []
        self.last_stream = None
        self.last_temperature = None

    async def chat(self, messages, stream=False, temperature=0.0):
        self.calls += 1
        self.last_messages = list(messages)
        self.last_stream = stream
        self.last_temperature = temperature
        return self._response


class _FakeRouter:
    """鸭子类型的模型路由替身。"""

    def __init__(self, client: Any):
        self._client = client
        self.requested: List[str] = []

    def get_client(self, model: str):
        self.requested.append(model)
        return self._client


def _session(
    session_id: str = "s1",
    agent_id: str = "a1",
    created_at: str = "2026-11-22T22:00:00",
    mode: str = "memory",
    status: str = STATUS_ACTIVE,
) -> DreamSession:
    """构造一场带素材的测试会话。"""
    return DreamSession(
        id=session_id,
        agent_id=agent_id,
        created_at=created_at,
        mode=mode,
        mode_reason="手动指定：记忆梦",
        status=status,
        material=MemoryMaterial(
            day_memories=["边缘碎片"],
            entities=["旧钥匙"],
            emotion=Emotion(valence=0.2, arousal=0.4),
            source="cxo",
        ),
    )


# --------------------------------------------------------------------------- #
# 1. MockLLMClient
# --------------------------------------------------------------------------- #


def test_mock_llm_deterministic_and_counts_calls():
    """相同 seed 与调用序列产生相同文本，并累计 calls。"""
    first = MockLLMClient(seed=0)
    second = MockLLMClient(seed=0)
    messages = [Message(role="system", content=_DIRECTOR_SYSTEM)]

    text_first = asyncio.run(first.chat(messages, temperature=0.8))
    text_second = asyncio.run(second.chat(messages, temperature=0.8))

    assert text_first == text_second
    assert text_first.strip()
    assert first.calls == 1
    assert second.calls == 1


def test_mock_llm_summary_returns_json_contract():
    """摘要提示返回含 title / summary / emotion_residue 的 JSON。"""
    client = MockLLMClient(seed=0)
    raw = asyncio.run(
        client.chat([Message(role="system", content=_SUMMARY_SYSTEM)], temperature=0.4)
    )
    payload = json.loads(raw)
    assert set(payload.keys()) == {"title", "summary", "emotion_residue"}
    assert payload["title"] and payload["summary"]
    assert set(payload["emotion_residue"].keys()) == {"valence", "arousal"}


def test_mock_llm_dreamer_text_for_non_director_prompt():
    """非导演 / 非摘要提示返回梦者文本，且与导演文本不同。"""
    client = MockLLMClient(seed=0)
    text = asyncio.run(
        client.chat([Message(role="system", content="【你的身份：梦者】")], temperature=0.9)
    )
    director_text = asyncio.run(
        MockLLMClient(seed=0).chat(
            [Message(role="system", content=_DIRECTOR_SYSTEM)], temperature=0.9
        )
    )
    assert text.strip()
    assert text != director_text


# --------------------------------------------------------------------------- #
# 2. CXOModelRouterAdapter
# --------------------------------------------------------------------------- #


def test_router_adapter_success_with_content_attribute():
    """响应对象带 ``.content`` 时直接返回文本，并以正确参数调用 CX-O 客户端。"""
    client = _FakeLLMClient(SimpleNamespace(content="梦里的走廊没有尽头。"))
    router = _FakeRouter(client)
    adapter = CXOModelRouterAdapter(router, "dream")

    text = asyncio.run(
        adapter.chat([Message(role="user", content="继续")], temperature=0.7)
    )

    assert text == "梦里的走廊没有尽头。"
    assert router.requested == ["dream"]
    assert client.last_messages == [{"role": "user", "content": "继续"}]
    assert client.last_stream is False
    assert client.last_temperature == pytest.approx(0.7)


def test_router_adapter_success_with_plain_string_response():
    """响应为纯字符串时同样兼容。"""
    adapter = CXOModelRouterAdapter(_FakeRouter(_FakeLLMClient("纯文本回复")), "dream")
    text = asyncio.run(adapter.chat([Message(role="user", content="继续")], temperature=0.5))
    assert text == "纯文本回复"


def test_router_adapter_falls_back_when_client_missing():
    """模型不可用时降级到 fallback，且 calls 记为一次。"""
    fallback = MockLLMClient(seed=0)
    adapter = CXOModelRouterAdapter(_FakeRouter(None), "dream", fallback=fallback)

    text = asyncio.run(adapter.chat([Message(role="user", content="继续")], temperature=0.7))

    assert text.strip()
    assert fallback.calls == 1


def test_router_adapter_falls_back_on_empty_content():
    """空内容视为失败并降级。"""
    fallback = MockLLMClient(seed=0)
    adapter = CXOModelRouterAdapter(
        _FakeRouter(_FakeLLMClient(SimpleNamespace(content="   "))),
        "dream",
        fallback=fallback,
    )

    text = asyncio.run(adapter.chat([Message(role="user", content="继续")], temperature=0.7))

    assert text.strip()
    assert fallback.calls == 1


def test_router_adapter_falls_back_on_error_attribute():
    """响应带 error 字段时降级。"""
    fallback = MockLLMClient(seed=0)
    adapter = CXOModelRouterAdapter(
        _FakeRouter(_FakeLLMClient(SimpleNamespace(content="", error="connection refused"))),
        "dream",
        fallback=fallback,
    )

    text = asyncio.run(adapter.chat([Message(role="user", content="继续")], temperature=0.7))

    assert text.strip()
    assert fallback.calls == 1


# --------------------------------------------------------------------------- #
# 3. CXOMemorySource / ManualMemorySource
# --------------------------------------------------------------------------- #


def test_memory_source_maps_dataclass_snapshot():
    """dataclass 快照映射：memories.content / isolated_entities / emotion_baseline 数值。"""
    calls: List[str] = []

    class _Collector:
        async def collect(self, agent_id: str):
            calls.append(agent_id)
            return DreamMaterialSnapshot(
                memories=[
                    {"content": " 边缘一 "},
                    {"content": ""},
                    {"content": "边缘二"},
                ],
                isolated_entities=["旧钥匙", " 门牌 "],
                emotion_baseline=0.6,
                agent_id=agent_id,
            )

    material = asyncio.run(CXOMemorySource(_Collector()).collect("a1"))

    assert calls == ["a1"]
    assert material.day_memories == ["边缘一", "边缘二"]
    assert material.entities == ["旧钥匙", "门牌"]
    assert material.emotion.valence == pytest.approx(0.6)
    assert material.emotion.arousal == pytest.approx(0.0)
    assert material.source == "cxo"


def test_memory_source_maps_dict_snapshot_with_emotion_mapping():
    """dict 快照映射：emotion_baseline 为 dict 时取 valence / arousal。"""
    snapshot = {
        "memories": [{"content": "dict 碎片"}],
        "isolated_entities": ["甲", "乙"],
        "emotion_baseline": {"valence": 0.3, "arousal": 0.4},
    }

    class _Collector:
        def collect(self, agent_id: str):
            return snapshot

    material = asyncio.run(CXOMemorySource(_Collector()).collect("a1"))

    assert material.day_memories == ["dict 碎片"]
    assert material.entities == ["甲", "乙"]
    assert material.emotion.valence == pytest.approx(0.3)
    assert material.emotion.arousal == pytest.approx(0.4)


def test_memory_source_handles_none_baseline():
    """emotion_baseline 为 None 时情绪回退为 0 / 0。"""
    class _Collector:
        def collect(self, agent_id: str):
            return {"memories": [{"content": "碎片"}], "isolated_entities": [], "emotion_baseline": None}

    material = asyncio.run(CXOMemorySource(_Collector()).collect("a1"))

    assert material.emotion.valence == pytest.approx(0.0)
    assert material.emotion.arousal == pytest.approx(0.0)


def test_memory_source_returns_empty_snapshot_on_collector_error():
    """采集异常返回空快照，不抛出。"""
    class _Boom:
        async def collect(self, agent_id: str):
            raise RuntimeError("memory db down")

    material = asyncio.run(CXOMemorySource(_Boom()).collect("a1"))

    assert material.is_empty()
    assert material.source == "cxo"


def test_manual_memory_source_returns_copies():
    """手动素材源返回副本，调用方修改不影响源素材。"""
    original = MemoryMaterial(
        day_memories=["原碎片"],
        entities=["原实体"],
        emotion=Emotion(valence=0.1, arousal=0.2),
        source="manual",
    )
    source = ManualMemorySource(original)

    first = asyncio.run(source.collect())
    second = asyncio.run(source.collect())
    first.day_memories.append("被改动")

    assert first is not second
    assert original.day_memories == ["原碎片"]
    assert second.day_memories == ["原碎片"]


# --------------------------------------------------------------------------- #
# 4. SQLiteSessionStore
# --------------------------------------------------------------------------- #


def test_sqlite_store_creates_db_with_wal(tmp_path):
    """构造后数据库文件存在且启用 WAL。"""
    db_path = tmp_path / "dreamtalk.db"
    SQLiteSessionStore(db_path)

    assert db_path.is_file()
    with sqlite3.connect(str(db_path)) as conn:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert str(mode).lower() == "wal"


def test_sqlite_store_session_roundtrip_and_agent_isolation(tmp_path):
    """会话创建 / 读取 / 素材还原 / 列表按 agent 过滤与倒序。"""
    store = SQLiteSessionStore(tmp_path / "dreamtalk.db")
    store.create_session(_session("s1", "a1", "2026-11-22T22:00:00"))
    store.create_session(_session("s2", "a2", "2026-11-22T22:10:00"))
    store.create_session(_session("s3", "a1", "2026-11-22T23:00:00", mode="wild"))

    loaded = store.get_session("s1")
    assert loaded is not None
    assert loaded.agent_id == "a1"
    assert loaded.mode == "memory"
    assert loaded.material.day_memories == ["边缘碎片"]
    assert loaded.material.entities == ["旧钥匙"]
    assert loaded.material.emotion.valence == pytest.approx(0.2)
    assert loaded.material.source == "cxo"

    a1_sessions = store.list_sessions("a1")
    assert [item.id for item in a1_sessions] == ["s3", "s1"]
    assert [item.id for item in store.list_sessions("a2")] == ["s2"]
    assert store.list_sessions("none") == []
    assert store.get_session("missing") is None


def test_sqlite_store_turns_seq_monotonic_and_ordered(tmp_path):
    """回合 seq 在会话内单调递增，get_turns 按 seq 升序，跨会话各自从 1 开始。"""
    store = SQLiteSessionStore(tmp_path / "dreamtalk.db")
    store.create_session(_session("s1", "a1"))
    store.create_session(_session("s2", "a2"))

    first = store.append_turn("s1", "director", "第一段", created_at="2026-11-22T22:01:00")
    second = store.append_turn(
        "s1", "dreamer", "第二段", flagged=True, created_at="2026-11-22T22:02:00"
    )
    other = store.append_turn("s2", "director", "另一场第一段")

    assert [first.seq, second.seq] == [1, 2]
    assert first.id == "s1:1"
    assert first.session_id == "s1"
    assert other.seq == 1

    turns = store.get_turns("s1")
    assert [turn.seq for turn in turns] == [1, 2]
    assert [turn.speaker for turn in turns] == ["director", "dreamer"]
    assert turns[1].flagged is True
    assert turns[1].created_at == "2026-11-22T22:02:00"


def test_sqlite_store_end_and_update_summary(tmp_path):
    """end_session 写入摘要并置 ended；update_summary 只改摘要不改状态。"""
    store = SQLiteSessionStore(tmp_path / "dreamtalk.db")
    store.create_session(_session("s1", "a1"))
    store.append_turn("s1", "director", "第一段")
    store.append_turn("s1", "dreamer", "第二段")

    store.end_session(
        "s1",
        title="倒挂的窗",
        summary="潮水退去后，窗里长出一片森林。",
        emotion_residue={"valence": 0.1, "arousal": 0.2},
        ended_at="2026-11-22T23:00:00",
    )
    ended = store.get_session("s1")
    assert ended.status == STATUS_ENDED
    assert ended.title == "倒挂的窗"
    assert ended.turn_count == 2
    assert ended.emotion_residue["valence"] == pytest.approx(0.1)

    store.update_summary(
        "s1",
        title="新的标题",
        summary="新的余韵。",
        emotion_residue={"valence": -0.1, "arousal": 0.5},
    )
    updated = store.get_session("s1")
    assert updated.status == STATUS_ENDED
    assert updated.title == "新的标题"
    assert updated.summary == "新的余韵。"
    assert updated.ended_at == "2026-11-22T23:00:00"


def test_sqlite_store_last_mode_filters_by_agent(tmp_path):
    """last_mode 仅返回指定 agent 最近一场会话的模式。"""
    store = SQLiteSessionStore(tmp_path / "dreamtalk.db")
    store.create_session(_session("s1", "a1", "2026-11-22T22:00:00", mode="memory"))
    store.create_session(_session("s2", "a1", "2026-11-22T23:00:00", mode="wild"))
    store.create_session(_session("s3", "a2", "2026-11-22T23:30:00", mode="dreamless"))

    assert store.last_mode("a1") == "wild"
    assert store.last_mode("a2") == "dreamless"
    assert store.last_mode("none") is None


# --------------------------------------------------------------------------- #
# 5. MemorySessionStore
# --------------------------------------------------------------------------- #


def test_memory_store_matches_port_contract():
    """内存替身：创建 / 读取 / 隔离 / seq / 结束 / 摘要更新 / last_mode。"""
    store = MemorySessionStore()
    store.create_session(_session("s1", "a1"))
    store.create_session(_session("s2", "a2", mode="wild"))

    loaded = store.get_session("s1")
    assert loaded is not None and loaded.agent_id == "a1"
    loaded.material.day_memories.append("篡改")
    assert store.get_session("s1").material.day_memories == ["边缘碎片"]

    assert [item.id for item in store.list_sessions("a1")] == ["s1"]
    assert [item.id for item in store.list_sessions("a2")] == ["s2"]
    assert store.list_sessions("none") == []

    first = store.append_turn("s1", "director", "第一段")
    second = store.append_turn("s1", "dreamer", "第二段")
    assert [first.seq, second.seq] == [1, 2]
    assert [turn.seq for turn in store.get_turns("s1")] == [1, 2]

    store.end_session(
        "s1",
        title="标题",
        summary="余韵",
        emotion_residue={"valence": 0.0, "arousal": 0.1},
        ended_at="2026-11-22T23:00:00",
    )
    ended = store.get_session("s1")
    assert ended.status == STATUS_ENDED and ended.turn_count == 2

    store.update_summary(
        "s1",
        title="新标题",
        summary="新余韵",
        emotion_residue={"valence": 0.2, "arousal": 0.3},
    )
    updated = store.get_session("s1")
    assert updated.title == "新标题" and updated.status == STATUS_ENDED

    assert store.last_mode("a1") == "memory"
    assert store.last_mode("a2") == "wild"
    assert store.last_mode("none") is None


# --------------------------------------------------------------------------- #
# 6. 事件出口
# --------------------------------------------------------------------------- #


def test_ws_event_sink_broadcasts_typed_payload():
    """WSEventSink 按 {type, data} 广播。"""
    class _WS:
        def __init__(self):
            self.messages: List[dict] = []

        async def broadcast(self, message):
            self.messages.append(message)

    ws = _WS()
    asyncio.run(WSEventSink(ws).emit("dream.turn_added", {"session_id": "s1"}))

    assert ws.messages == [
        {"type": "dream.turn_added", "data": {"session_id": "s1"}}
    ]


def test_ws_event_sink_isolates_broadcast_failure():
    """广播异常只告警，不向调用方抛出；NullEventSink 静默返回。"""
    class _Boom:
        async def broadcast(self, message):
            raise RuntimeError("socket closed")

    asyncio.run(WSEventSink(_Boom()).emit("dream.session_completed", {}))
    assert asyncio.run(NullEventSink().emit("dream.session_started", {})) is None
