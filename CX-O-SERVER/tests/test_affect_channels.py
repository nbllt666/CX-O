"""T12 通道接入测试：ASR / 既有视觉摘要 / 自主规划 / TTS / DreamTalk / 直播 / 会议。

覆盖口径（对齐 tasks.md T12 的 TR-12.1 / TR-12.2 与 ``contracts/design/t11_provider_entry.md`` §7.1.4）：

| 组 | 覆盖点 |
|---|---|
| A | 每类事件只经单点入库（8 个通道逐条断言事件类型与条数） |
| B | 闸门：``event_emit_enabled=false`` / ``mode=off`` / 未授权声学 / 缺身份 / 缺 payload 均零入库 |
| C | 故障隔离：ASR、TTS、事件库、规划上下文任一失败都不阻断聊天主路径 |
| D | 自主规划：``prompt_context`` 关＝v1 逐字一致；开＝含 needs/emotion/reason；不增权限 |
| E | TTS 三态（开 / 关 / 失败）与 shadow 与基线一致（``payload is baseline``） |
| F | DreamTalk 插话与续梦都入库 |
| G | 直播 E19-A（文本帧）与 E19-B（弹幕→会议）两条链路 |
| H | 会议三分支（responder / session.speak / 模型直呼）在通道故障下仍产出回复 |

运行：``& 'c:\\CX-O\\py311\\Scripts\\python.exe' -m pytest -q tests/test_affect_channels.py``
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

from server.autonomy.core.affect.events import EventStore
from server.services import emotion_instruction_service as eis
from server.services.emotion_instruction_service import (
    AFFECT_EVENT_CHANNELS,
    AffectChannel,
    reset_affect_channel,
    set_affect_channel,
)

AGENT = "agent-1"
SESSION = "session-1"

_ENABLED_CONFIG: Dict[str, Any] = {
    "enabled": True,
    "auto_start": True,
    "mode": "enabled",
    "prompt_context_enabled": True,
    "tts_enabled": True,
    "steer_enabled": True,
    "event_emit_enabled": True,
    "event_retention_days": 30,
}

_VISUAL_PAYLOAD = {
    "visual_evidence": {"visual_status": "observed", "content_sha256": None},
    "mode": "shadow",
    "fusion_delta": 0.0,
}
_ACTION_PAYLOAD = {"action_id": "read_news", "outcome": "success", "tool_name": "read_news"}

_EPISODE = {
    "episode_id": "ep-1",
    "status": "active",
    "valence": 0.42,
    "arousal": 0.71,
    "control": 0.55,
    "certainty": 0.6,
    "confidence": 0.8,
}


# ================================================================ 夹具与工具
@pytest.fixture(autouse=True)
def _isolate_channel():
    """每个用例前后都清空进程级通道单例（避免跨用例串状态）。"""
    reset_affect_channel()
    yield
    reset_affect_channel()


@pytest.fixture
def store() -> EventStore:
    """内存事件库（不落盘，不触碰真实数据目录）。"""
    return EventStore(":memory:")


def _install(store: EventStore, **overrides: Any) -> AffectChannel:
    """按给定开关装配通道并挂到进程级单例。"""
    config = {**_ENABLED_CONFIG, **overrides}
    channel = AffectChannel(store=store, config=config)
    set_affect_channel(channel)
    return channel


def _events(store: EventStore, agent: str = AGENT, session: str = SESSION) -> List[Any]:
    """读取某 (agent, session) 已落库事件。"""
    return store.replay(agent, session)


# ================================================================ A 每类事件单点入库
_EVENT_CASES = [
    ("asr_final", {"text": "帮我看下这个方案"}, "observation.asr"),
    ("asr_acoustic", {"text": "帮我看下这个方案", "authorized": True}, "observation.asr"),
    ("visual_summary", {"payload": _VISUAL_PAYLOAD}, "observation.visual"),
    ("action_result", {"payload": _ACTION_PAYLOAD}, "action.result"),
    ("meeting_message", {"text": "大家觉得呢"}, "observation.text"),
    ("dreamtalk_turn", {"text": "我想继续看看那把旧钥匙"}, "observation.text"),
    ("live_danmaku", {"text": "主播好呀"}, "observation.text"),
    ("live_text", {"text": "今天聊点什么"}, "observation.text"),
]


class TestSingleIngress:
    @pytest.mark.parametrize("channel_name,kwargs,event_type", _EVENT_CASES)
    def test_each_channel_records_exactly_once(
        self, store: EventStore, channel_name: str, kwargs: Dict[str, Any], event_type: str
    ) -> None:
        """8 个通道各自调用一次 → 恰好 1 条事件，类型逐字正确。"""
        channel = _install(store)
        result = channel.record_event(
            channel_name, agent_id=AGENT, session_id=SESSION, **kwargs
        )
        assert result["recorded"] is True, result
        assert result["type"] == event_type
        events = _events(store)
        assert len(events) == 1
        assert events[0].type == event_type
        assert events[0].seq == 1

    def test_channels_are_closed_set(self) -> None:
        """通道表就是白名单：未知通道名零入库。"""
        assert set(AFFECT_EVENT_CHANNELS) == {case[0] for case in _EVENT_CASES}

    def test_seq_and_state_version_advance(self, store: EventStore) -> None:
        """同一会话连续入库：seq 1,2,3 且 state_version 严格递增。"""
        channel = _install(store)
        for text in ("一", "二", "三"):
            channel.record_event("asr_final", agent_id=AGENT, session_id=SESSION, text=text)
        events = _events(store)
        assert [e.seq for e in events] == [1, 2, 3]
        versions = [e.state_version for e in events]
        assert versions == sorted(versions) and len(set(versions)) == 3

    def test_duplicate_event_id_is_not_double_counted(self, store: EventStore) -> None:
        """显式 event_id 重投只生效一次（幂等交给 T3，不在此重造）。"""
        channel = _install(store)
        first = channel.record_event(
            "asr_final", agent_id=AGENT, session_id=SESSION, text="同一句", event_id="evt-fixed"
        )
        second = channel.record_event(
            "asr_final", agent_id=AGENT, session_id=SESSION, text="同一句", event_id="evt-fixed"
        )
        assert first["recorded"] is True
        assert second["recorded"] is False
        assert len(_events(store)) == 1

    def test_asr_payload_fields(self, store: EventStore) -> None:
        """ASR payload 只带 schema 允许的键（text/lang/confidence/duration_ms/is_final）。"""
        channel = _install(store)
        channel.record_event(
            "asr_final",
            agent_id=AGENT,
            session_id=SESSION,
            text="识别文本",
            lang="zh",
            confidence=0.93,
            duration_ms=1200.0,
        )
        payload = _events(store)[0].payload
        assert payload == {
            "text": "识别文本",
            "lang": "zh",
            "confidence": 0.93,
            "duration_ms": 1200.0,
            "is_final": True,
        }

    def test_action_result_rejects_illegal_outcome(self, store: EventStore) -> None:
        """``action.result.outcome`` 非法时不落库（由 T3 载荷校验拦截）。"""
        channel = _install(store)
        result = channel.record_event(
            "action_result",
            agent_id=AGENT,
            session_id=SESSION,
            payload={"action_id": "x", "outcome": "probably"},
        )
        assert result["recorded"] is False
        assert _events(store) == []


# ================================================================ B 闸门
class TestGates:
    def test_event_emit_disabled_is_zero_ingress(self, store: EventStore) -> None:
        """``event_emit_enabled=false``（默认态）＝零采集，绝不因升级开始采集。"""
        channel = _install(store, event_emit_enabled=False)
        result = channel.record_event("asr_final", agent_id=AGENT, session_id=SESSION, text="hi")
        assert result["recorded"] is False and result["reason"] == "event_emit_disabled"
        assert _events(store) == []

    def test_mode_off_is_zero_ingress(self, store: EventStore) -> None:
        """``mode=off`` 或启停闸门压平 → 零入库。"""
        channel = _install(store, mode="off")
        result = channel.record_event("asr_final", agent_id=AGENT, session_id=SESSION, text="hi")
        assert result["recorded"] is False and result["reason"] == "mode_off"
        assert _events(store) == []

    def test_disabled_autonomy_is_zero_ingress(self, store: EventStore) -> None:
        """``autonomy.enabled=false`` 即便 mode=enabled 也不采集（闸门求交）。"""
        channel = _install(store, enabled=False)
        result = channel.record_event("asr_final", agent_id=AGENT, session_id=SESSION, text="hi")
        assert result["recorded"] is False and result["reason"] == "mode_off"
        assert _events(store) == []

    def test_unauthorized_acoustic_is_dropped(self, store: EventStore) -> None:
        """未授权的声学事件不得入库（授权声学＝注册声纹命中）。"""
        channel = _install(store)
        result = channel.record_event(
            "asr_acoustic", agent_id=AGENT, session_id=SESSION, text="hi", authorized=False
        )
        assert result["recorded"] is False and result["reason"] == "unauthorized"
        assert _events(store) == []

    def test_missing_identity_is_dropped(self, store: EventStore) -> None:
        """缺 agent/session 的事件直接丢弃（不写半成品信封）。"""
        channel = _install(store)
        result = channel.record_event("asr_final", agent_id="", session_id="", text="hi")
        assert result["recorded"] is False and result["reason"] == "missing_identity"
        assert _events(store) == []

    def test_missing_payload_is_dropped(self, store: EventStore) -> None:
        """视觉/行动通道缺 payload → 不入库，也不伪造默认值。"""
        channel = _install(store)
        for name in ("visual_summary", "action_result"):
            result = channel.record_event(name, agent_id=AGENT, session_id=SESSION)
            assert result["recorded"] is False and result["reason"] == "payload_invalid"
        assert _events(store) == []

    def test_blank_text_is_dropped(self, store: EventStore) -> None:
        """文本通道空串不入库（schema text minLength=1）。"""
        channel = _install(store)
        result = channel.record_event("live_danmaku", agent_id=AGENT, session_id=SESSION, text="   ")
        assert result["recorded"] is False
        assert _events(store) == []


# ================================================================ C 故障隔离
class _BrokenStore:
    """追加即抛错的存储替身：验证事件通道不会把异常带给主路径。"""

    state_version = 0

    def checkpoint(self, agent_id: str, session_id: str) -> int:
        """前缀永远从 0 起算。"""
        return -1

    def append(self, event: Any) -> Any:
        """强制失败。"""
        raise RuntimeError("store down")


class _FakeManager:
    """WebSocket 管理器替身：记录下行消息。"""

    def __init__(self) -> None:
        self.sent: List[Dict[str, Any]] = []

    async def send_message(self, client_id: str, payload: Dict[str, Any]) -> None:
        """记录发送内容。"""
        self.sent.append({"client_id": client_id, "payload": payload})

    async def broadcast_to_channel(self, channel: str, payload: Dict[str, Any]) -> None:
        """记录广播内容。"""
        self.sent.append({"channel": channel, "payload": payload})


def _audio_session():
    """构造只依赖替身的双流式语音会话。"""
    from server.handlers.audio import DualStreamSession

    return DualStreamSession(
        client_id="c1",
        agent_id="agent-voice",
        request_id="req-1",
        manager=_FakeManager(),
        tts_service=SimpleNamespace(),
    )


class TestFaultIsolation:
    @pytest.mark.asyncio
    async def test_asr_ok_when_store_down(self, monkeypatch) -> None:
        """事件库不可用：ASR 终稿照常推进，不抛异常。"""
        set_affect_channel(AffectChannel(store=_BrokenStore(), config=dict(_ENABLED_CONFIG)))
        session = _audio_session()
        session._has_triggered_this_utterance = True
        await session.on_final_result({"text": "这是一句话", "is_final": True})
        assert session._final_user_text == "这是一句话"

    @pytest.mark.asyncio
    async def test_asr_ok_when_bridge_raises(self, monkeypatch) -> None:
        """通道整体抛错：ASR 终稿仍完成（单点接入的失败被吞掉）。"""
        def _boom(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("bridge down")

        monkeypatch.setattr(eis, "record_affect_event", _boom)
        session = _audio_session()
        session._has_triggered_this_utterance = True
        await session.on_final_result({"text": "第二句话", "is_final": True})
        assert session._final_user_text == "第二句话"

    def test_tts_failure_keeps_baseline_payload(self, store: EventStore) -> None:
        """TTS 通道内部异常：返回基线同一对象，不抛给调用方。"""
        channel = _install(store)
        baseline = {"ref_audio_path": "/tmp/a.wav", "char_threshold": 2}
        monkeypatch_target = channel._config_snapshot
        channel._config_snapshot = lambda: (_ for _ in ()).throw(RuntimeError("cfg down"))  # type: ignore[method-assign]
        try:
            result = channel.tts(baseline)
        finally:
            channel._config_snapshot = monkeypatch_target  # type: ignore[method-assign]
        assert result.payload is baseline
        assert result.reason == "error"
        assert baseline == {"ref_audio_path": "/tmp/a.wav", "char_threshold": 2}

    def test_tts_stream_untouched_on_failure(self, monkeypatch) -> None:
        """语音链路：TTS 通道失败时原样返回 token 流（不复制、不注入）。"""
        def _boom(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("tts channel down")

        monkeypatch.setattr(eis, "resolve_affect_tts", _boom)
        session = _audio_session()
        stream = _FakeTokenStream()
        assert session._tts_affect_stream(stream) is stream

    @pytest.mark.asyncio
    async def test_planner_ok_when_context_channel_raises(self, monkeypatch) -> None:
        """规划上下文通道失败：规划仍返回合法决策（v1 行为）。"""
        def _boom(**kwargs: Any) -> Optional[str]:
            raise RuntimeError("context down")

        monkeypatch.setattr(eis, "resolve_affect_prompt_context", _boom)
        from server.autonomy.core.planner.action_planner import ActionPlanner

        planner = ActionPlanner(llm_client=_FakePlannerClient(_decision_json("wait")))
        decision = await planner.plan({"motivations": {"curiosity": 0.2}})
        assert decision["action"] in ("wait", "search")


class _FakeTokenStream:
    """最小 token 流替身（用于身份断言，不实际迭代）。"""


# ================================================================ D 自主规划
def _decision_json(action: str = "search") -> str:
    """构造规划器期望的 JSON 决策文本。"""
    return json.dumps(
        {
            "action": action,
            "target": "AI 芯片",
            "payload": {},
            "reason": "好奇心驱动",
            "expected_outcome": "获得素材",
            "focus": {"topic": "AI 芯片", "level": 0.7},
        },
        ensure_ascii=False,
    )


class _FakePlannerClient:
    """规划器 LLM 替身：固定返回一条响应并记录 kwargs（用于权限断言）。"""

    def __init__(self, content: str) -> None:
        self.content = content
        self.calls: List[Dict[str, Any]] = []

    async def chat(self, messages: Any, stream: bool = False, **kwargs: Any) -> Any:
        """返回 ``LLMResponse`` 形状的固定响应。"""
        from server.core.llm.client import LLMResponse

        self.calls.append({"messages": messages, "kwargs": dict(kwargs)})
        return LLMResponse(content=self.content, finish_reason="stop", error=None, tool_calls=[])


class TestAutonomyPlanning:
    @pytest.mark.asyncio
    async def test_prompt_context_off_matches_v1(self, store: EventStore) -> None:
        """``prompt_context_enabled=false``：user 消息与 v1 逐字一致（无动机段）。"""
        _install(store, prompt_context_enabled=False)
        from server.autonomy.core.planner.action_planner import ActionPlanner

        client = _FakePlannerClient(_decision_json("search"))
        planner = ActionPlanner(llm_client=client)
        await planner.plan({"motivations": {"curiosity": 0.7}, "phase": "active"})
        user_message = client.calls[0]["messages"][1]["content"]
        assert "动机上下文" not in user_message
        assert "情绪:" not in user_message

    @pytest.mark.asyncio
    async def test_prompt_context_on_contains_needs_emotion_reason(self, store: EventStore) -> None:
        """``prompt_context_enabled=true``：规划上下文含 needs / emotion / reason。"""
        channel = _install(store)
        channel.set_episode(_EPISODE)
        from server.autonomy.core.planner.action_planner import ActionPlanner

        client = _FakePlannerClient(_decision_json("read_news"))
        planner = ActionPlanner(llm_client=client)
        await planner.plan(
            {
                "motivations": {"curiosity": 0.7, "fatigue": 0.2},
                "phase": "active",
                "reason": "上次搜索没有结果",
            }
        )
        user_message = client.calls[0]["messages"][1]["content"]
        assert "【动机上下文】" in user_message
        assert "curiosity=0.70" in user_message
        assert "情绪:" in user_message
        assert "决策理由: 上次搜索没有结果" in user_message

    @pytest.mark.asyncio
    async def test_prompt_context_does_not_grant_new_permissions(self, store: EventStore) -> None:
        """自主规划不增权限：allowed_actions 与 tools 在开关前后完全一致。"""
        _install(store, prompt_context_enabled=False)
        from server.autonomy.core.planner.action_planner import ActionPlanner

        off_client = _FakePlannerClient(_decision_json("search"))
        off_planner = ActionPlanner(llm_client=off_client)
        await off_planner.plan({"motivations": {"curiosity": 0.7}})

        _install(store, prompt_context_enabled=True)
        on_client = _FakePlannerClient(_decision_json("search"))
        on_planner = ActionPlanner(llm_client=on_client)
        await on_planner.plan({"motivations": {"curiosity": 0.7}})

        assert on_planner.allowed_actions == off_planner.allowed_actions
        assert on_client.calls[0]["kwargs"].get("tools") == off_client.calls[0]["kwargs"].get("tools")
        assert on_planner._build_tools() == off_planner._build_tools()

    @pytest.mark.asyncio
    async def test_plan_success_records_unknown_outcome(self, store: EventStore) -> None:
        """规划成功只记 ``outcome=unknown``（真实执行结果不得由模型自报）。"""
        _install(store)
        from server.autonomy.core.planner.action_planner import ActionPlanner

        planner = ActionPlanner(llm_client=_FakePlannerClient(_decision_json("search")))
        await planner.plan({"motivations": {"curiosity": 0.7}})
        events = _events(store, agent="autonomy", session="autonomy")
        assert len(events) == 1
        assert events[0].type == "action.result"
        assert events[0].payload["outcome"] == "unknown"

    @pytest.mark.asyncio
    async def test_plan_failure_records_failure_outcome(self, store: EventStore) -> None:
        """规划失败记 ``outcome=failure`` 与真实错误码。"""
        _install(store)
        from server.autonomy.core.planner.action_planner import ActionPlanner

        planner = ActionPlanner(llm_client=_FakePlannerClient("不是 JSON"))
        decision = await planner.plan({"motivations": {"curiosity": 0.7}})
        assert decision == {"action": "wait", "reason": "parse_failed"}
        events = _events(store, agent="autonomy", session="autonomy")
        assert len(events) == 1
        assert events[0].payload["outcome"] == "failure"
        assert events[0].payload["error_code"] == "plan_parse_failed"


# ================================================================ E TTS 三态
class TestTtsChannel:
    def _baseline(self) -> Dict[str, Any]:
        """基线 TTS 参数（v1 老路径构造完成的对象）。"""
        return {"ref_audio_path": "/tmp/ref.wav", "char_threshold": 2, "agent_id": "agent-1"}

    def test_enabled_applies_instruction(self, store: EventStore) -> None:
        """开启：返回合并后的 payload，基线对象不被修改。"""
        channel = _install(store)
        channel.set_episode(_EPISODE)
        baseline = self._baseline()
        result = channel.tts(baseline)
        assert result.applied is True and result.enabled is True
        assert result.payload is not baseline
        assert result.payload["tts_instruction"]["text"]
        assert result.payload["affect_source"] == "motivation_v2"
        assert baseline == self._baseline()

    def test_disabled_keeps_baseline_identity(self, store: EventStore) -> None:
        """关闭：``payload is baseline``（TR-12.2 的对象身份断言）。"""
        channel = _install(store, tts_enabled=False)
        channel.set_episode(_EPISODE)
        baseline = self._baseline()
        result = channel.tts(baseline)
        assert result.payload is baseline
        assert result.applied is False and result.reason == "switch_disabled"

    def test_shadow_keeps_baseline_identity(self, store: EventStore) -> None:
        """shadow：候选照算但出站仍是基线同一对象（与基线 TTS payload 一致）。"""
        channel = _install(store, mode="shadow")
        channel.set_episode(_EPISODE)
        baseline = self._baseline()
        result = channel.tts(baseline)
        assert result.payload is baseline
        assert result.applied is False
        assert result.reason == "shadow"
        assert result.candidate is not None and result.candidate["emotion"]

    def test_off_keeps_baseline_identity(self, store: EventStore) -> None:
        """off：不计算候选、不改 TTS。"""
        channel = _install(store, mode="off")
        channel.set_episode(_EPISODE)
        baseline = self._baseline()
        result = channel.tts(baseline)
        assert result.payload is baseline
        assert result.candidate is None
        assert result.reason == "mode_off"

    def test_no_episode_keeps_baseline(self, store: EventStore) -> None:
        """无活动 episode：TTS 保持基线（不伪造中性指令）。"""
        channel = _install(store)
        baseline = self._baseline()
        result = channel.tts(baseline)
        assert result.payload is baseline and result.reason == "no_episode"

    def test_malformed_episode_keeps_baseline(self, store: EventStore) -> None:
        """episode 缺字段导致候选不可构造：保持基线（失败不影响文本与 STEER）。"""
        channel = _install(store)
        channel.set_episode({"episode_id": "ep-bad"})
        baseline = self._baseline()
        result = channel.tts(baseline)
        assert result.payload is baseline

    def test_tts_and_steer_switches_are_independent(self, store: EventStore) -> None:
        """TTS 关闭不影响 steer 开关位（两通道独立）。"""
        channel = _install(store, tts_enabled=False, steer_enabled=True)
        channel.set_episode(_EPISODE)
        baseline = self._baseline()
        assert channel.tts(baseline).payload is baseline
        cfg = channel._config_snapshot()
        assert cfg["steer_enabled"] is True


class TestAudioTtsInjection:
    """语音接入点：只有 applied 时才前置注入 ``<tts_instruction>``。"""

    @pytest.mark.asyncio
    async def test_enabled_injects_instruction_prefix(self, store: EventStore) -> None:
        """开启：流前缀是一条合法 ``<tts_instruction>`` 块，正文块原样跟随。"""
        channel = _install(store)
        channel.set_episode(_EPISODE)
        session = _audio_session()

        async def _origin():
            yield "你好"
            yield "世界"

        collected = [chunk async for chunk in session._tts_affect_stream(_origin())]
        assert len(collected) == 3
        assert collected[0].startswith("<tts_instruction>")
        assert collected[0].endswith("</tts_instruction>")
        assert collected[1:] == ["你好", "世界"]
        payload = json.loads(collected[0][len("<tts_instruction>"):-len("</tts_instruction>")])
        assert payload["text"]

    @pytest.mark.asyncio
    async def test_shadow_does_not_touch_stream(self, store: EventStore) -> None:
        """shadow：接入点原样返回流对象（TTS payload 与基线一致）。"""
        channel = _install(store, mode="shadow")
        channel.set_episode(_EPISODE)
        session = _audio_session()

        async def _origin():
            yield "你好"

        stream = _origin()
        assert session._tts_affect_stream(stream) is stream

    @pytest.mark.asyncio
    async def test_disabled_does_not_touch_stream(self, store: EventStore) -> None:
        """关闭：接入点原样返回流对象。"""
        channel = _install(store, tts_enabled=False)
        channel.set_episode(_EPISODE)
        session = _audio_session()

        async def _origin():
            yield "你好"

        stream = _origin()
        assert session._tts_affect_stream(stream) is stream


# ================================================================ F DreamTalk
class TestDreamTalkChannel:
    def _service(self):
        """构造只依赖测试替身的 DreamTalk 门面（core 保持零基础设施依赖）。"""
        from server.autonomy.dreamtalk.adapters import MemorySessionStore, MockLLMClient
        from server.autonomy.dreamtalk.core.dialogue import DialogueConfig
        from server.autonomy.dreamtalk.service import DreamTalkService

        return DreamTalkService(
            dreamer=MockLLMClient(seed=1),
            director=MockLLMClient(seed=4),
            store=MemorySessionStore(),
            dialogue_config=DialogueConfig(max_rounds=12),
        )

    @pytest.mark.asyncio
    async def test_interject_and_continue_both_recorded(self, store: EventStore) -> None:
        """插话与续梦（共用入口）各入库一次，text 分别为用户原文与占位。"""
        _install(store)
        service = self._service()
        view = await service.start_session(agent_id="dream-1", mode="wild")
        session_id = view.session.id

        await service.interject(session_id, "我好像见过这把钥匙")
        await service.advance(session_id)

        events = _events(store, agent="dreamtalk", session=session_id)
        assert len(events) == 2
        assert all(e.type == "observation.text" for e in events)
        assert events[0].payload["text"] == "我好像见过这把钥匙"
        assert events[1].payload["text"] == "继续做梦"

    @pytest.mark.asyncio
    async def test_dreamtalk_survives_store_failure(self) -> None:
        """事件库不可用：梦境回合照常推进。"""
        set_affect_channel(AffectChannel(store=_BrokenStore(), config=dict(_ENABLED_CONFIG)))
        service = self._service()
        view = await service.start_session(agent_id="dream-1", mode="wild")
        after = await service.interject(view.session.id, "继续讲下去")
        assert after.turns


# ================================================================ G 直播两条链路
class _FakeContextManager:
    """直播上下文管理器替身。"""

    def __init__(self) -> None:
        self.messages: List[Any] = []

    def get_context(self, session_id: str) -> List[Dict[str, Any]]:
        """返回空历史。"""
        return list(self.messages)

    def add_message(self, session_id: str, message: Dict[str, Any]) -> None:
        """记录写入。"""
        self.messages.append(message)

    def add_danmaku_message(self, session_id: str, data: Dict[str, Any]) -> None:
        """记录弹幕写入。"""
        self.messages.append(data)


def _live_handler() -> Any:
    """构造直播处理器替身（manager / 上下文全部替换，不建 WS）。"""
    from server.services.live_client import LiveClientHandler

    handler = LiveClientHandler(
        manager=_FakeManager(), client_id="live-1", client_config={"agent_id": "agent-live"}
    )
    handler.context_manager = _FakeContextManager()
    handler._session_id = "live-session"
    return handler


class TestLiveChannels:
    @pytest.mark.asyncio
    async def test_e19a_text_frame_records_once(self, store: EventStore, monkeypatch) -> None:
        """E19-A：``/ws/live`` 文本帧 → 恰好 1 条 observation.text。"""
        _install(store)
        handler = _live_handler()
        scheduled: List[str] = []
        monkeypatch.setattr(handler, "_schedule_reply", lambda text, history=None: scheduled.append(text))

        await handler._handle_text(None, {"data": {"text": "今晚聊点什么"}})

        events = _events(store, agent="agent-live", session="live-session")
        assert len(events) == 1
        assert events[0].type == "observation.text"
        assert events[0].payload["text"] == "今晚聊点什么"
        assert scheduled == ["今晚聊点什么"]

    @pytest.mark.asyncio
    async def test_e19b_danmaku_records_and_forwards(self, store: EventStore, monkeypatch) -> None:
        """E19-B：弹幕接入点记 1 条事件并原样转发会议协调器（只记事件不注入表达）。"""
        _install(store)
        handler = _live_handler()
        forwarded: List[str] = []

        async def _noop(*args: Any, **kwargs: Any) -> None:
            return None

        async def _forward(content: str, user_id: str, username: str) -> None:
            forwarded.append(content)

        monkeypatch.setattr(handler, "_safe_feedback_danmaku", _noop)
        monkeypatch.setattr(handler, "_forward_danmaku_to_meeting", _forward)

        await handler._handle_danmaku(
            None, {"data": {"content": "主播好呀", "user": {"uid": "u1", "username": "观众"}}}
        )

        events = _events(store, agent="agent-live", session="live-session")
        assert len(events) == 1
        assert events[0].payload["text"] == "主播好呀"
        assert forwarded == ["主播好呀"]

    @pytest.mark.asyncio
    async def test_e19b_default_audience_off_is_zero_request(self, store: EventStore) -> None:
        """E19-B 默认态（观众席关闭）：不进入会议消息流，零事件。"""
        _install(store)
        from server.core.meeting.coordinator import MeetingCoordinator

        coord = MeetingCoordinator(relay_pause_sec=0.001)
        await coord.start_meeting(user="主播", agents=[], room_id="live-room")
        assert await coord.process_audience_message("弹幕内容", userid="u1", username="观众") is None
        assert _events(store, agent="meeting", session="live-room") == []

    @pytest.mark.asyncio
    async def test_e19b_audience_on_records_meeting_event(self, store: EventStore) -> None:
        """E19-B 条件满足（IN_MEETING && audience_enabled）：弹幕进入会议并记 1 条事件。"""
        _install(store)
        from server.core.meeting.coordinator import MeetingCoordinator
        from server.core.meeting.models import AgentMember

        coord = MeetingCoordinator(relay_pause_sec=0.001)
        await coord.start_meeting(
            user="主播", agents=[AgentMember("A")], room_id="live-room", audience_enabled=True
        )
        result = await coord.process_audience_message("弹幕内容", userid="u1", username="观众")
        assert result is not None
        events = _events(store, agent="meeting", session="live-room")
        assert len(events) == 1
        assert events[0].payload["text"] == "弹幕内容"


# ================================================================ H 会议三分支
class TestMeetingBranches:
    def _coordinator(self):
        """构造轻量协调器（无 responder / 无 model_router 时走占位）。"""
        from server.core.meeting.coordinator import MeetingCoordinator

        return MeetingCoordinator(relay_pause_sec=0.001)

    @pytest.mark.asyncio
    async def test_three_branches_survive_channel_failure(self, monkeypatch) -> None:
        """通道抛错时三分支各自仍产出回复（故障隔离，三态互不影响）。"""
        from server.core.meeting.models import AgentMember

        def _boom(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("channel down")

        monkeypatch.setattr(eis, "record_affect_event", _boom)

        # 分支 1：注入 responder
        async def _responder(room: Any, agent_id: str, text: str) -> str:
            return "responder回复"

        coord1 = self._coordinator()
        await coord1.start_meeting(user="用户", agents=[AgentMember("A")], room_id="r1")
        room1 = coord1.get_room("r1")
        assert await coord1._generate_reply(room1, "A", "你好", _responder) == "responder回复"

        # 分支 2：session.speak
        class _SpeakSession:
            async def speak(self, text: str) -> str:
                return "speak回复"

        coord2 = self._coordinator()
        await coord2.start_meeting(
            user="用户", agents=[AgentMember("B", session=_SpeakSession())], room_id="r2"
        )
        room2 = coord2.get_room("r2")
        assert await coord2._generate_reply(room2, "B", "你好", None) == "speak回复"

        # 分支 3：模型直呼
        class _Client:
            async def chat(self, messages: Any, stream: bool = False) -> Any:
                return SimpleNamespace(content="模型回复", error=None)

        class _Router:
            def get_client(self, name: str) -> _Client:
                return _Client()

        coord3 = self._coordinator()
        await coord3.start_meeting(user="用户", agents=[AgentMember("C")], room_id="r3")
        coord3.model_router = _Router()
        room3 = coord3.get_room("r3")
        assert await coord3._generate_reply(room3, "C", "你好", None) == "模型回复"

    @pytest.mark.asyncio
    async def test_process_user_speech_records_single_event(self, store: EventStore) -> None:
        """会议用户发言：主流程每条消息只入库 1 次（单点）。"""
        _install(store)
        from server.core.meeting.models import AgentMember

        async def _responder(room: Any, agent_id: str, text: str) -> str:
            return "回应"

        coord = self._coordinator()
        coord.responder = _responder
        await coord.start_meeting(
            user="用户", agents=[AgentMember("A", relevance=0.9, desire_to_speak=0.9)], room_id="r4"
        )
        await coord.process_user_speech("r4", "大家觉得呢")
        events = _events(store, agent="meeting", session="r4")
        assert len(events) == 1
        assert events[0].payload["text"] == "大家觉得呢"
