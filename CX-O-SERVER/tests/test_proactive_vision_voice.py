"""Task 5 单测：服务端主动视觉帧缓存 + 实时语音多模态 image-first 消息组装（全离线）。

覆盖：
- accept_vision_frame：seq 相等接受 / 缺失 seq 宽容一次计 frame_seq_inferred /
  seq 不相等（含 ±1）丢弃计 dropped_seq / 超 max_bytes 计 dropped_size /
  超 max_age_ms 计 dropped_expired（含毫秒时间戳）/ 同 utterance 第二帧计
  dropped_duplicate 且保留首帧 / enabled=False 不接受且不污染统计 / 日志不含 base64；
- on_vad_speech_start 自增 seq 仅 +1 且清空上一轮帧；finish() 释放帧；
- prompt_builder 实时语音 image-first（image 在 text 之前）；三重门控 →
  无图/门控关闭与基线逐字节一致；非实时 text-first 零回归；
- _run_pipeline：三重门控、同 utterance 两次请求复用同一帧同一位置、
  多模态失败单次回退纯文本、普通错误不吞；
- handle_voice_dual_stream：vision_frame 不误报 INVALID_REQUEST/SESSION_NOT_FOUND；
  vad_status speech_start 带 utterance_seq，speech_end 保持既有字段；
- prefill_on_frame 默认 false 不发任何预填请求；开启时 max_tokens=1 预填一次；
- 隐私：帧不写上下文历史、不落盘、日志不含 base64。

全程离线：LLM / TTS / 上下文管理 / 配置均以 fake 或 monkeypatch 隔离。
"""
import asyncio
import base64
import copy
import time
import types

import pytest

from server.handlers import audio as audio_mod
from server.handlers.audio import DualStreamSession
from server.prompt_builder import build_messages

# 日志断言用的可识别 base64 载荷片段（不含真实图像）
_B64_MARKER = "SECRETB64PAYLOADMARKER"
_IMG_URL = f"data:image/jpeg;base64,{_B64_MARKER}"


# --------------------------------------------------------------------------- #
# fake 依赖
# --------------------------------------------------------------------------- #
class FakeManager:
    """最小 fake manager：采集消息 + 支持 action handler 注册。"""

    def __init__(self):
        self.sent = []
        self.handlers = {}
        self.connections = set()

    def register_handler(self, action, handler):
        self.handlers[action] = handler

    def register_action_handler(self, action, handler):
        self.handlers[action] = handler

    async def send_message(self, client_id, message):
        self.sent.append((client_id, message))


class FakeTTS:
    """最小 fake TTS：消费 token 流并产出固定音频块。"""

    def __init__(self):
        self.calls = []
        self._chunks = [
            {"text_segment": "好", "audio_data": b"a"},
            {"is_final": True},
        ]

    async def synthesize_stream_fine(self, token_stream=None, **kwargs):
        self.calls.append({"kwargs": kwargs})
        if token_stream is not None:
            async for _tok in token_stream:
                pass
        for chunk in self._chunks:
            yield chunk


class FakeLLM:
    """最小 fake LLM：记录 stream_chat 调用并产出固定文本。"""

    def __init__(self, stream_text="好的"):
        self.stream_text = stream_text
        self.stream_calls = []
        self.chat_calls = []

    def stream_chat(self, messages=None, **kwargs):
        self.stream_calls.append({"messages": messages, "kwargs": kwargs})

        async def _gen():
            if self.stream_text:
                yield self.stream_text

        return _gen()

    async def chat(self, messages=None, stream=False, **kwargs):
        self.chat_calls.append({"messages": messages, "kwargs": kwargs})
        return types.SimpleNamespace(content="工具后续")


class SnapshotLLM(FakeLLM):
    """stream_chat 调用时对 messages 做深拷贝快照（防回退原地替换影响断言）。"""

    def __init__(self, stream_text="好的"):
        super().__init__(stream_text=stream_text)
        self.snapshots = []

    def stream_chat(self, messages=None, **kwargs):
        self.snapshots.append(copy.deepcopy(messages))
        return super().stream_chat(messages=messages, **kwargs)


class FakeContextManager:
    """最小 fake 上下文管理器：记录写入并提供空历史查询。"""

    def __init__(self):
        self.messages = []

    def get_recent_messages(self, session_id, limit):
        return []

    def get_message_count(self, session_id):
        return 0

    def get_messages(self, session_id, limit=None, offset=0):
        return []

    async def ensure_session_async(self, *args, **kwargs):
        return None

    async def add_message_async(self, *args, **kwargs):
        self.messages.append(dict(kwargs))


class FakeStreamProcessor:
    """最小 fake 音频流处理器：按序返回预设结果（供 handler VAD 状态测试）。"""

    def __init__(self, results):
        self._results = list(results)

    async def process_audio_chunk(self, audio_data, **kwargs):
        return self._results.pop(0)


# --------------------------------------------------------------------------- #
# 夹具与工具
# --------------------------------------------------------------------------- #
@pytest.fixture(autouse=True)
def _clean_tts_state():
    audio_mod._tts_playing_clients.clear()
    yield
    audio_mod._tts_playing_clients.clear()


@pytest.fixture(autouse=True)
def _identity_text_smoother(monkeypatch):
    """隔离 TextSmoother 窗口聚合（恒等透传更确定）。"""
    monkeypatch.setattr(
        "server.services.text_smoother.TextSmoother.smooth",
        staticmethod(lambda stream, **kw: stream),
    )


@pytest.fixture(autouse=True)
def _clean_sessions():
    yield
    audio_mod._dual_stream_sessions.clear()


def _patch_vision_cfg(
    monkeypatch, enabled=True, max_bytes=409600, max_age_ms=1500, prefill_on_frame=False
):
    """monkeypatch server.config.get_settings 返回带 voice_assistant 配置的对象。"""
    pv = types.SimpleNamespace(
        enabled=enabled, max_bytes=max_bytes, max_age_ms=max_age_ms,
        prefill_on_frame=prefill_on_frame,
    )
    at = types.SimpleNamespace(enabled=False, max_pending=2, flush_on_gap=True)
    settings = types.SimpleNamespace(
        config=types.SimpleNamespace(
            voice_assistant=types.SimpleNamespace(proactive_vision=pv, async_tools=at)
        )
    )
    monkeypatch.setattr("server.config.get_settings", lambda: settings)
    return pv


def _make_session(tts=None, mgr=None):
    mgr = mgr or FakeManager()
    tts = tts or FakeTTS()
    session = DualStreamSession(
        client_id="c1", agent_id="a1", request_id="r1",
        manager=mgr, tts_service=tts,
    )
    # 隔离动机 TTS 通道（恒等，避免配置读取）
    session._tts_affect_stream = lambda s: s
    return session, mgr, tts


def _frame_payload(seq=0, image=_IMG_URL, source="screen", ts=None):
    payload = {"source": source, "image": image}
    if seq is not None:
        payload["utterance_seq"] = seq
    if ts is not None:
        payload["ts"] = ts
    return payload


async def _async_return(value):
    return value


def _patch_pipeline_deps(monkeypatch, ctx=None, llm=None, agent_config=None):
    """统一 patch _run_pipeline 外部依赖。"""
    fake_ctx = ctx or FakeContextManager()
    llm = llm or FakeLLM()

    async def _fake_set_tts_playing(client_id, playing):
        return None

    monkeypatch.setattr(audio_mod, "set_tts_playing", _fake_set_tts_playing)
    monkeypatch.setattr("server.dependencies.get_context_manager", lambda: fake_ctx)
    monkeypatch.setattr("server.chat_helpers.get_agent_config", lambda agent_id: agent_config)
    monkeypatch.setattr(
        "server.chat_helpers.get_llm_client_for_agent", lambda cfg: llm
    )
    monkeypatch.setattr(
        "server.prompt_builder.load_history_snapshot",
        lambda *a, **k: _async_return([]),
    )
    return fake_ctx, llm


# --------------------------------------------------------------------------- #
# 1. accept_vision_frame 校验与计数
# --------------------------------------------------------------------------- #
class TestAcceptVisionFrame:
    def test_accept_equal_seq(self, monkeypatch):
        _patch_vision_cfg(monkeypatch, enabled=True)
        session, _mgr, _tts = _make_session()
        session._utterance_seq = 1
        ok = session.accept_vision_frame(_frame_payload(seq=1, ts=time.time()))
        assert ok is True
        assert session._frame_stats["attached"] == 1
        frame = session._proactive_frame
        assert frame["image"] == _IMG_URL
        assert frame["source"] == "screen"
        assert frame["utterance_seq"] == 1
        assert isinstance(frame["ts_received"], float)

    def test_missing_seq_inferred_once_then_duplicate(self, monkeypatch):
        _patch_vision_cfg(monkeypatch, enabled=True)
        session, _mgr, _tts = _make_session()
        session._utterance_seq = 2
        assert session.accept_vision_frame(_frame_payload(seq=None)) is True
        assert session._frame_stats["attached"] == 1
        assert session._frame_stats["frame_seq_inferred"] == 1
        # 同 utterance 第二帧（仍缺失 seq）→ 按重复处理，inferred 不再累加
        assert session.accept_vision_frame(_frame_payload(seq=None)) is False
        assert session._frame_stats["dropped_duplicate"] == 1
        assert session._frame_stats["frame_seq_inferred"] == 1

    def test_seq_mismatch_dropped(self, monkeypatch):
        _patch_vision_cfg(monkeypatch, enabled=True)
        for delta in (-1, 1):
            session, _mgr, _tts = _make_session()
            session._utterance_seq = 3
            assert session.accept_vision_frame(_frame_payload(seq=3 + delta)) is False
            assert session._frame_stats["dropped_seq"] == 1
            assert session._proactive_frame is None

    def test_non_int_seq_dropped(self, monkeypatch):
        _patch_vision_cfg(monkeypatch, enabled=True)
        session, _mgr, _tts = _make_session()
        session._utterance_seq = 1
        assert session.accept_vision_frame(_frame_payload(seq="1")) is False
        assert session._frame_stats["dropped_seq"] == 1
        assert session.accept_vision_frame(_frame_payload(seq=True)) is False
        assert session._frame_stats["dropped_seq"] == 2

    def test_oversize_dropped(self, monkeypatch):
        _patch_vision_cfg(monkeypatch, enabled=True, max_bytes=1024)
        session, _mgr, _tts = _make_session()
        big = "data:image/jpeg;base64," + ("A" * 2000)
        assert session.accept_vision_frame(_frame_payload(seq=0, image=big)) is False
        assert session._frame_stats["dropped_size"] == 1
        assert session._proactive_frame is None

    def test_expired_dropped_seconds_and_ms(self, monkeypatch):
        _patch_vision_cfg(monkeypatch, enabled=True, max_age_ms=1500)
        session, _mgr, _tts = _make_session()
        old_s = time.time() - 10
        assert session.accept_vision_frame(_frame_payload(seq=0, ts=old_s)) is False
        assert session._frame_stats["dropped_expired"] == 1
        old_ms = (time.time() - 10) * 1000.0
        assert session.accept_vision_frame(_frame_payload(seq=0, ts=old_ms)) is False
        assert session._frame_stats["dropped_expired"] == 2
        # 新鲜毫秒时间戳应接受
        fresh_ms = time.time() * 1000.0
        assert session.accept_vision_frame(_frame_payload(seq=0, ts=fresh_ms)) is True
        assert session._frame_stats["attached"] == 1

    def test_missing_ts_accepted(self, monkeypatch):
        _patch_vision_cfg(monkeypatch, enabled=True)
        session, _mgr, _tts = _make_session()
        assert session.accept_vision_frame(_frame_payload(seq=0, ts=None)) is True
        assert session._frame_stats["attached"] == 1

    def test_duplicate_keeps_first(self, monkeypatch):
        _patch_vision_cfg(monkeypatch, enabled=True)
        session, _mgr, _tts = _make_session()
        first = "data:image/png;base64,FIRST"
        second = "data:image/png;base64,SECOND"
        assert session.accept_vision_frame(_frame_payload(seq=0, image=first)) is True
        assert session.accept_vision_frame(_frame_payload(seq=0, image=second)) is False
        assert session._frame_stats["dropped_duplicate"] == 1
        assert session._frame_stats["attached"] == 1
        assert session._proactive_frame["image"] == first

    def test_disabled_not_accepted_and_no_stats(self, monkeypatch):
        _patch_vision_cfg(monkeypatch, enabled=False)
        session, _mgr, _tts = _make_session()
        assert session.accept_vision_frame(_frame_payload(seq=0)) is False
        assert session._proactive_frame is None
        assert all(v == 0 for v in session._frame_stats.values())

    def test_invalid_payload_no_exception(self, monkeypatch):
        _patch_vision_cfg(monkeypatch, enabled=True)
        session, _mgr, _tts = _make_session()
        for bad in (None, {}, {"image": 123}, {"image": "http://x/y.jpg"}, {"image": ""}):
            assert session.accept_vision_frame(bad) is False
        assert session._proactive_frame is None
        # 格式非法不计入丢弃统计（不污染计数）
        assert all(v == 0 for v in session._frame_stats.values())

    def test_log_never_contains_base64(self, monkeypatch, caplog):
        _patch_vision_cfg(monkeypatch, enabled=True)
        session, _mgr, _tts = _make_session()
        with caplog.at_level("DEBUG", logger="server.handlers.audio"):
            assert session.accept_vision_frame(_frame_payload(seq=0, ts=time.time())) is True
            # 再触发一条限流 warning（重复帧）
            session._vision_warn_last = 0.0
            session.accept_vision_frame(_frame_payload(seq=0))
        assert _B64_MARKER not in caplog.text
        assert any("[VISION] attached" in rec.message for rec in caplog.records)


# --------------------------------------------------------------------------- #
# 2. on_vad_speech_start / finish
# --------------------------------------------------------------------------- #
class TestFrameLifecycle:
    @pytest.mark.asyncio
    async def test_speech_start_increments_once_and_clears(self, monkeypatch):
        _patch_vision_cfg(monkeypatch, enabled=True)
        session, _mgr, _tts = _make_session()
        assert session._utterance_seq == 0
        assert session.accept_vision_frame(_frame_payload(seq=0)) is True
        session.consume_round_frame()
        assert session._round_frame is not None

        await session.on_vad_speech_start()

        # 仅 +1（Task 4 已有自增，Task 5 不重复自增）
        assert session._utterance_seq == 1
        assert session._proactive_frame is None
        assert session._round_frame is None
        # 累计统计保留
        assert session._frame_stats["attached"] == 1

    @pytest.mark.asyncio
    async def test_finish_releases_frame(self, monkeypatch):
        _patch_vision_cfg(monkeypatch, enabled=True)
        session, _mgr, _tts = _make_session()
        assert session.accept_vision_frame(_frame_payload(seq=0)) is True
        session.consume_round_frame()
        assert session._proactive_frame is not None
        assert session._round_frame is not None

        await session.finish()

        assert session._proactive_frame is None
        assert session._round_frame is None


# --------------------------------------------------------------------------- #
# 3. prompt_builder：实时语音 image-first + 门控 + 非实时零回归
# --------------------------------------------------------------------------- #
_AGENT = {
    "system_prompt": "你是测试人设",
    "model": "main",
    "use_memory": True,
    "vision_enabled": True,
}
_HISTORY = [
    {"role": "user", "content": "u1"},
    {"role": "assistant", "content": "a1"},
]


class TestPromptBuilderImageFirst:
    def test_realtime_image_before_text(self):
        msgs = build_messages(
            _AGENT, None, "s", "看看画面",
            images=["data:image/png;base64,AAAABBBB"],
            is_realtime_voice=True, history=[],
        )
        user_msg = msgs[-1]
        assert user_msg["role"] == "user"
        assert isinstance(user_msg["content"], list)
        assert user_msg["content"][0]["type"] == "image_url"
        assert "image/png" in user_msg["content"][0]["image_url"]["url"]
        assert user_msg["content"][-1] == {"type": "text", "text": "看看画面"}

    def test_realtime_multiple_images_all_before_text(self):
        msgs = build_messages(
            _AGENT, None, "s", "hi",
            images=["data:image/jpeg;base64,A", "data:image/jpeg;base64,B"],
            is_realtime_voice=True, history=[],
        )
        content = msgs[-1]["content"]
        assert [c["type"] for c in content] == ["image_url", "image_url", "text"]

    def test_realtime_gates_byte_equal_to_baseline(self):
        baseline = build_messages(
            _AGENT, None, "s", "你好", images=None,
            is_realtime_voice=True, history=_HISTORY,
        )
        # 无图（images=[]）
        empty = build_messages(
            _AGENT, None, "s", "你好", images=[],
            is_realtime_voice=True, history=_HISTORY,
        )
        assert empty == baseline
        # agent vision_enabled=False
        no_vision_agent = dict(_AGENT, vision_enabled=False)
        disabled = build_messages(
            no_vision_agent, None, "s", "你好",
            images=["data:image/jpeg;base64,AAA"],
            is_realtime_voice=True, history=_HISTORY,
        )
        assert disabled == baseline
        assert baseline[-1] == {"role": "user", "content": "你好"}

    def test_non_realtime_still_text_first(self):
        msgs = build_messages(
            _AGENT, None, "s", "看看这张图",
            images=["data:image/png;base64,AAAABBBB"],
            history=[],
        )
        user_msg = msgs[-1]
        assert isinstance(user_msg["content"], list)
        assert user_msg["content"][0]["type"] == "text"
        assert user_msg["content"][1]["type"] == "image_url"


# --------------------------------------------------------------------------- #
# 4. 三重门控 → _run_pipeline 消息与基线一致性 / 帧复用 / 回退
# --------------------------------------------------------------------------- #
class TestPipelineVision:
    def _agent(self, **over):
        cfg = {
            "system_prompt": "你是测试人设",
            "model": "main",
            "use_memory": True,
            "vision_enabled": True,
            "voice_memory_fast": True,
            "temperature": 0.7,
            "max_tokens": 4096,
        }
        cfg.update(over)
        return cfg

    @pytest.mark.asyncio
    async def test_round_images_triple_gate(self, monkeypatch):
        _patch_vision_cfg(monkeypatch, enabled=True)
        session, _mgr, _tts = _make_session()
        assert session._round_images({"vision_enabled": True}) is None
        assert session.accept_vision_frame(_frame_payload(seq=0)) is True
        session.consume_round_frame()
        assert session._round_images({"vision_enabled": True}) == [_IMG_URL]
        assert session._round_images({"vision_enabled": False}) is None
        assert session._round_images({}) is None
        # 后端开关关闭 → 门控拒绝
        _patch_vision_cfg(monkeypatch, enabled=False)
        assert session._round_images({"vision_enabled": True}) is None

    @pytest.mark.asyncio
    async def test_no_frame_messages_equal_baseline(self, monkeypatch):
        _patch_vision_cfg(monkeypatch, enabled=True)
        agent_config = self._agent()

        # 基线：无帧
        session0, _m0, _t0 = _make_session()
        session0._resolve_voice_tools = lambda: None
        _ctx0, llm0 = _patch_pipeline_deps(monkeypatch, llm=FakeLLM(), agent_config=agent_config)
        await session0._run_pipeline("你好")
        baseline_msgs = copy.deepcopy(llm0.stream_calls[0]["messages"])

        # agent vision_enabled=False：即使有帧也不带图
        session1, _m1, _t1 = _make_session()
        session1._resolve_voice_tools = lambda: None
        assert session1.accept_vision_frame(_frame_payload(seq=0)) is True
        _ctx1, llm1 = _patch_pipeline_deps(
            monkeypatch, llm=FakeLLM(), agent_config=self._agent(vision_enabled=False)
        )
        await session1._run_pipeline("你好")
        assert llm1.stream_calls[0]["messages"] == baseline_msgs

        # 后端 proactive_vision.enabled=False：帧未被接受 → 与基线一致
        session2, _m2, _t2 = _make_session()
        session2._resolve_voice_tools = lambda: None
        _patch_vision_cfg(monkeypatch, enabled=False)
        assert session2.accept_vision_frame(_frame_payload(seq=0)) is False
        _ctx2, llm2 = _patch_pipeline_deps(
            monkeypatch, llm=FakeLLM(), agent_config=self._agent()
        )
        await session2._run_pipeline("你好")
        assert llm2.stream_calls[0]["messages"] == baseline_msgs

    @pytest.mark.asyncio
    async def test_pipeline_attaches_image_once_and_reuses_round_frame(self, monkeypatch):
        _patch_vision_cfg(monkeypatch, enabled=True)
        agent_config = self._agent()
        session, _mgr, _tts = _make_session()
        session._resolve_voice_tools = lambda: None
        assert session.accept_vision_frame(_frame_payload(seq=0, ts=time.time())) is True
        _ctx, llm = _patch_pipeline_deps(monkeypatch, llm=FakeLLM(), agent_config=agent_config)

        # 同 utterance 内两次请求（首 partial 主请求 + 后续工具续写）
        await session._run_pipeline("第一段")
        await session._run_pipeline("第二段续写")

        assert len(llm.stream_calls) == 2
        for call in llm.stream_calls:
            last = call["messages"][-1]
            assert last["role"] == "user"
            assert isinstance(last["content"], list)
            # 图像固定在 content[0]，位于文本之前
            assert last["content"][0]["type"] == "image_url"
            assert last["content"][0]["image_url"]["url"] == _IMG_URL
            assert last["content"][-1]["type"] == "text"
        # 两次请求图像完全一致（_round_frame 快照复用）
        assert session._round_frame is not None
        assert session._round_frame["image"] == _IMG_URL
        assert session._vision_round_llm_calls == 2
        # 帧不写入上下文历史
        assert _ctx.messages == []

    @pytest.mark.asyncio
    async def test_multimodal_error_falls_back_plain_text_once(self, monkeypatch):
        _patch_vision_cfg(monkeypatch, enabled=True)
        agent_config = self._agent()

        class FlakyLLM(SnapshotLLM):
            def stream_chat(self, messages=None, **kwargs):
                self.snapshots.append(copy.deepcopy(messages))
                idx = len(self.stream_calls)
                self.stream_calls.append({"messages": messages, "kwargs": kwargs})
                if idx == 0:
                    async def _bad():
                        raise RuntimeError("HTTP 400: image input not supported")
                        yield ""  # pragma: no cover
                    return _bad()

                async def _good():
                    yield "回退回答"

                return _good()

        session, mgr, _tts = _make_session()
        session._resolve_voice_tools = lambda: None
        assert session.accept_vision_frame(_frame_payload(seq=0)) is True
        llm = FlakyLLM()
        _patch_pipeline_deps(monkeypatch, llm=llm, agent_config=agent_config)

        await session._run_pipeline("你好")

        assert len(llm.stream_calls) == 2
        # 首次带图
        assert llm.snapshots[0][-1]["content"][0]["type"] == "image_url"
        # 回退后纯文本
        assert llm.snapshots[1][-1]["content"] == "你好"
        # 未发 PIPELINE_ERROR
        assert not any(
            m.get("type") == "error" for _cid, m in mgr.sent
        )

    @pytest.mark.asyncio
    async def test_plain_error_not_swallowed(self, monkeypatch):
        _patch_vision_cfg(monkeypatch, enabled=True)
        agent_config = self._agent()

        class BoomLLM(FakeLLM):
            def stream_chat(self, messages=None, **kwargs):
                self.stream_calls.append({"messages": messages, "kwargs": kwargs})

                async def _bad():
                    raise RuntimeError("connection reset")
                    yield ""  # pragma: no cover

                return _bad()

        session, mgr, _tts = _make_session()
        session._resolve_voice_tools = lambda: None
        assert session.accept_vision_frame(_frame_payload(seq=0)) is True
        llm = BoomLLM()
        _patch_pipeline_deps(monkeypatch, llm=llm, agent_config=agent_config)

        await session._run_pipeline("你好")

        # 非多模态异常不重试、正常冒泡到 PIPELINE_ERROR
        assert len(llm.stream_calls) == 1
        assert any(
            m.get("type") == "error"
            and m.get("error", {}).get("code") == "PIPELINE_ERROR"
            for _cid, m in mgr.sent
        )


# --------------------------------------------------------------------------- #
# 5. prefill_on_frame
# --------------------------------------------------------------------------- #
class TestPrefillOnFrame:
    @pytest.mark.asyncio
    async def test_default_false_sends_no_prefill(self, monkeypatch):
        _patch_vision_cfg(monkeypatch, enabled=True, prefill_on_frame=False)
        agent_config = {
            "system_prompt": "你是测试人设", "model": "main",
            "use_memory": True, "vision_enabled": True, "voice_memory_fast": True,
        }
        llm = FakeLLM()
        monkeypatch.setattr("server.dependencies.get_context_manager", lambda: FakeContextManager())
        monkeypatch.setattr("server.chat_helpers.get_agent_config", lambda aid: agent_config)
        monkeypatch.setattr("server.chat_helpers.get_llm_client_for_agent", lambda cfg: llm)
        monkeypatch.setattr(
            "server.prompt_builder.load_history_snapshot",
            lambda *a, **k: _async_return([]),
        )

        session, _mgr, _tts = _make_session()
        assert session.accept_vision_frame(_frame_payload(seq=0)) is True
        await asyncio.sleep(0.02)

        assert llm.stream_calls == []
        assert len(session._background_tasks) == 0

    @pytest.mark.asyncio
    async def test_enabled_sends_prefill_only_request(self, monkeypatch):
        _patch_vision_cfg(monkeypatch, enabled=True, prefill_on_frame=True)
        agent_config = {
            "system_prompt": "你是测试人设", "model": "main",
            "use_memory": True, "vision_enabled": True, "voice_memory_fast": True,
            "temperature": 0.7,
        }
        llm = FakeLLM()
        monkeypatch.setattr("server.dependencies.get_context_manager", lambda: FakeContextManager())
        monkeypatch.setattr("server.chat_helpers.get_agent_config", lambda aid: agent_config)
        monkeypatch.setattr("server.chat_helpers.get_llm_client_for_agent", lambda cfg: llm)
        monkeypatch.setattr(
            "server.prompt_builder.load_history_snapshot",
            lambda *a, **k: _async_return([]),
        )

        session, _mgr, _tts = _make_session()
        assert session.accept_vision_frame(_frame_payload(seq=0)) is True
        # 等待后台预填任务完成
        for _ in range(100):
            if llm.stream_calls:
                break
            await asyncio.sleep(0.005)
        assert len(llm.stream_calls) == 1
        call = llm.stream_calls[0]
        assert call["kwargs"].get("max_tokens") == 1
        last = call["messages"][-1]
        assert last["content"][0]["type"] == "image_url"


# --------------------------------------------------------------------------- #
# 6. handle_voice_dual_stream 协议增量
# --------------------------------------------------------------------------- #
class TestDualStreamHandlerVision:
    def _register(self):
        mgr = FakeManager()
        audio_mod.register_audio_handlers(mgr, asr_service=None, tts_service=FakeTTS())
        return mgr.handlers, mgr

    @pytest.mark.asyncio
    async def test_vision_frame_not_treated_as_invalid(self, monkeypatch):
        _patch_vision_cfg(monkeypatch, enabled=True)
        h, mgr = self._register()
        handler = h[audio_mod.VoiceActions.DUAL_STREAM]
        await handler(None, {"request_id": "r0", "data": {"init": True, "agent_id": "a1"}}, "c1")
        session = audio_mod._dual_stream_sessions["c1"]
        mgr.sent.clear()

        await handler(
            None,
            {"request_id": "r1", "data": {"vision_frame": _frame_payload(seq=0, ts=time.time())}},
            "c1",
        )

        assert session._proactive_frame is not None
        assert session._proactive_frame["image"] == _IMG_URL
        assert not any(
            m.get("type") == "error" for _cid, m in mgr.sent
        ), "vision_frame 不得触发 INVALID_REQUEST / SESSION_NOT_FOUND"

    @pytest.mark.asyncio
    async def test_vad_status_speech_start_carries_seq(self, monkeypatch):
        _patch_vision_cfg(monkeypatch, enabled=True)
        h, mgr = self._register()
        handler = h[audio_mod.VoiceActions.DUAL_STREAM]
        await handler(None, {"request_id": "r0", "data": {"init": True, "agent_id": "a1"}}, "c1")
        session = audio_mod._dual_stream_sessions["c1"]

        fake_proc = FakeStreamProcessor([
            {
                "vad": {"state_changed": True, "is_speaking": True, "speech_duration_ms": 120},
                "asr": None,
            },
            {
                "vad": {"state_changed": True, "is_speaking": False, "speech_duration_ms": 500},
                "asr": None,
            },
        ])
        monkeypatch.setattr(
            audio_mod, "ensure_stream_processor_configured", lambda client_id: fake_proc
        )
        # speech_end 前已触发主管线（避免触发兜底 pipeline）
        session._has_triggered_this_utterance = True
        mgr.sent.clear()

        audio_b64 = base64.b64encode(b"\x00" * 16).decode("utf-8")
        await handler(None, {"request_id": "r1", "data": {"audio": audio_b64}}, "c1")
        await handler(None, {"request_id": "r2", "data": {"audio": audio_b64}}, "c1")

        vad_statuses = [
            m["data"] for _cid, m in mgr.sent if m.get("type") == "vad_status"
        ]
        assert len(vad_statuses) == 2
        start, end = vad_statuses
        assert start["status"] == "speech_start"
        assert start["utterance_seq"] == 1
        assert session._utterance_seq == 1
        assert "speech_duration_ms" in start
        # speech_end 字段保持既有不变（不带 utterance_seq）
        assert end["status"] == "speech_end"
        assert "utterance_seq" not in end
        assert "speech_duration_ms" in end

        # 客户端按 vad_status 回填的 seq 可被接受
        assert session.accept_vision_frame(_frame_payload(seq=start["utterance_seq"])) is True
        assert session._frame_stats["attached"] == 1


# --------------------------------------------------------------------------- #
# 7. P0-1：voice_think 复用本轮 _round_frame（image-first，同帧同位置）
# --------------------------------------------------------------------------- #
_COT_CFG = {
    "enabled": True,
    "max_tokens": 64,
    "max_concurrent": 1,
    "timeout_ms": 3000,
    "model": "",
}
_VISION_AGENT = {
    "system_prompt": "你是测试人设",
    "model": "main",
    "use_memory": True,
    "vision_enabled": True,
    "voice_memory_fast": True,
    "temperature": 0.7,
    "max_tokens": 4096,
}


class TestVoiceThinkRoundFrame:
    @pytest.mark.asyncio
    async def test_image_first_content_when_image_given(self):
        """显式 image → 最终 user 消息为 image-first 内容数组；无图/非法格式→纯文本基线。"""
        from server.services.voice_think import execute_voice_think

        data_url = "data:image/jpeg;base64,AAAA"
        llm_img = FakeLLM()
        res = await execute_voice_think(
            "下一步怎么办", llm=llm_img, config=_COT_CFG, image=data_url
        )
        assert res["ok"] is True
        content = llm_img.chat_calls[0]["messages"][-1]["content"]
        assert isinstance(content, list)
        assert content[0] == {"type": "image_url", "image_url": {"url": data_url}}
        assert content[-1]["type"] == "text"
        assert "下一步怎么办" in content[-1]["text"]

        # 无 image → 纯文本字符串消息（基线）
        llm_plain = FakeLLM()
        await execute_voice_think("下一步怎么办", llm=llm_plain, config=_COT_CFG)
        assert isinstance(llm_plain.chat_calls[0]["messages"][-1]["content"], str)

        # 裸 base64 归一化为 jpeg data url
        llm_raw = FakeLLM()
        await execute_voice_think("q", llm=llm_raw, config=_COT_CFG, image="AAAA")
        raw_content = llm_raw.chat_calls[0]["messages"][-1]["content"]
        assert raw_content[0]["image_url"]["url"] == "data:image/jpeg;base64,AAAA"

        # 非法格式（非 image data url / 非 base64）→ 回落纯文本
        for bad in ("data:text/plain,xx", "http://x/y.jpg", "", "   "):
            llm_bad = FakeLLM()
            await execute_voice_think("q", llm=llm_bad, config=_COT_CFG, image=bad)
            assert isinstance(llm_bad.chat_calls[0]["messages"][-1]["content"], str)

    @pytest.mark.asyncio
    async def test_contextvar_round_frame_reuse_and_reset(self):
        """contextvar 路径：设置后在 execute_voice_think 内自动复用；复位后回落纯文本。"""
        from server.services.voice_context import (
            get_active_round_frame,
            reset_active_round_frame,
            set_active_round_frame,
        )
        from server.services.voice_think import execute_voice_think

        assert get_active_round_frame() is None
        token = set_active_round_frame(_IMG_URL)
        try:
            llm1 = FakeLLM()
            await execute_voice_think("q", llm=llm1, config=_COT_CFG)
            content = llm1.chat_calls[0]["messages"][-1]["content"]
            assert isinstance(content, list)
            assert content[0] == {"type": "image_url", "image_url": {"url": _IMG_URL}}
            assert content[-1]["type"] == "text"
        finally:
            reset_active_round_frame(token)

        assert get_active_round_frame() is None
        llm2 = FakeLLM()
        await execute_voice_think("q", llm=llm2, config=_COT_CFG)
        assert isinstance(llm2.chat_calls[0]["messages"][-1]["content"], str)

    @pytest.mark.asyncio
    async def test_pipeline_voice_think_reuses_same_frame_and_resets(self, monkeypatch):
        """集成：_run_pipeline 带图运行时，假 llm 流内调 voice_think 复用同帧同位置；结束复位。"""
        from server.services.voice_context import get_active_round_frame
        from server.services.voice_think import execute_voice_think

        _patch_vision_cfg(monkeypatch, enabled=True)
        think_llm = FakeLLM()
        observed = {}

        class ThinkCallingLLM(FakeLLM):
            def stream_chat(self, messages=None, **kwargs):
                self.stream_calls.append({"messages": messages, "kwargs": kwargs})

                async def _gen():
                    observed["frame_in_stream"] = get_active_round_frame()
                    observed["think_res"] = await execute_voice_think(
                        "要不要继续", llm=think_llm, config=_COT_CFG
                    )
                    yield "好的"

                return _gen()

        session, _mgr, _tts = _make_session()
        session._resolve_voice_tools = lambda: None
        assert session.accept_vision_frame(_frame_payload(seq=0, ts=time.time())) is True
        llm = ThinkCallingLLM()
        _patch_pipeline_deps(monkeypatch, llm=llm, agent_config=_VISION_AGENT)

        await session._run_pipeline("看看屏幕")

        # 主请求带图（image-first）
        main_last = llm.stream_calls[0]["messages"][-1]
        assert main_last["content"][0] == {
            "type": "image_url", "image_url": {"url": _IMG_URL}
        }
        # 主请求执行期间 contextvar 已设置为本轮帧
        assert observed["frame_in_stream"] == _IMG_URL
        # voice_think 请求复用同一帧、同一位置（content[0] 图像 + 末尾文本）
        assert observed["think_res"]["ok"] is True
        think_last = think_llm.chat_calls[0]["messages"][-1]
        assert isinstance(think_last["content"], list)
        assert think_last["content"][0] == main_last["content"][0]
        assert think_last["content"][-1]["type"] == "text"
        # 仅主请求计一次带图调用（voice_think 走独立 llm）
        assert session._vision_round_llm_calls == 1
        # pipeline 结束后 contextvar 已复位
        assert get_active_round_frame() is None

    @pytest.mark.asyncio
    async def test_pipeline_gate_closed_does_not_set_round_frame(self, monkeypatch):
        """三重门控关闭（agent vision_enabled=False）→ 不设置帧 contextvar，voice_think 纯文本。"""
        from server.services.voice_context import get_active_round_frame
        from server.services.voice_think import execute_voice_think

        _patch_vision_cfg(monkeypatch, enabled=True)
        think_llm = FakeLLM()
        observed = {}

        class GateProbeLLM(FakeLLM):
            def stream_chat(self, messages=None, **kwargs):
                self.stream_calls.append({"messages": messages, "kwargs": kwargs})

                async def _gen():
                    observed["frame_in_stream"] = get_active_round_frame()
                    observed["think_res"] = await execute_voice_think(
                        "要不要继续", llm=think_llm, config=_COT_CFG
                    )
                    yield "好的"

                return _gen()

        session, _mgr, _tts = _make_session()
        session._resolve_voice_tools = lambda: None
        assert session.accept_vision_frame(_frame_payload(seq=0, ts=time.time())) is True
        llm = GateProbeLLM()
        _patch_pipeline_deps(
            monkeypatch,
            llm=llm,
            agent_config=dict(_VISION_AGENT, vision_enabled=False),
        )

        await session._run_pipeline("你好")

        assert isinstance(llm.stream_calls[0]["messages"][-1]["content"], str)
        assert observed["frame_in_stream"] is None
        assert observed["think_res"]["ok"] is True
        assert isinstance(
            think_llm.chat_calls[0]["messages"][-1]["content"], str
        )
        assert get_active_round_frame() is None
