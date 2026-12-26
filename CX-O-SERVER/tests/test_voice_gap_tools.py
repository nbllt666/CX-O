"""Task 4 单测：全双工间隙异步工具任务 + 增量语音文本三态回填（全离线）。

覆盖：
- async_tools 禁用开关回归：旧同步路径逐字等价、不创建工具任务；
- 启用开关：_voice_stream_with_tools 收集到 tool_calls 后立即返回（不 await 工具），
  后台 job 已创建且 job_id 格式为 f"{utterance_seq}:{turn_id}:{attempt}"；
- 生命周期：工具执行中 on_partial_result / on_vad_speech_start /
  _cancel_stale_pipeline / _interrupt_pipeline 均不取消 job；
- 三态：空闲即播 / 说话中或回复中入槽 / 新 utterance 并入下一轮 messages / 失败空结果；
- flush_on_gap=False 仅并入下一轮；job 幂等消费；max_pending 并发上限与有界队列；
- finish() 取消并回收在途 job 与 pending；_tool_stats 统计断言；
- 日志断言（[ASYNC-TOOLS] 前缀）。

全程离线：所有外部依赖（LLM / TTS / 工具执行 / 上下文管理 / 配置）均以 fake 或 monkeypatch 隔离。
"""
import asyncio
import time
import types

import pytest

from server.handlers import audio as audio_mod
from server.handlers.audio import DualStreamSession, ToolJob


# --------------------------------------------------------------------------- #
# fake 依赖
# --------------------------------------------------------------------------- #
class FakeManager:
    """最小 fake manager：仅采集发出的消息。"""

    def __init__(self):
        self.sent = []

    async def send_message(self, client_id, message):
        self.sent.append((client_id, message))


class FakeTTS:
    """最小 fake TTS：记录调用与调用瞬间 TTS 播放态，并可消费 token 流。"""

    def __init__(self, chunks=None):
        self.calls = []
        self.session = None
        self.playing_during_call = []
        self._chunks = chunks if chunks is not None else [
            {"text_segment": "增", "audio_data": b"a"},
            {"text_segment": "量", "audio_data": b"b"},
            {"is_final": True},
        ]

    async def synthesize_stream_fine(self, token_stream=None, **kwargs):
        self.calls.append({"kwargs": kwargs})
        if self.session is not None:
            self.playing_during_call.append(
                self.session.client_id in audio_mod._tts_playing_clients
            )
        if token_stream is not None:
            async for _tok in token_stream:
                pass
        for chunk in self._chunks:
            yield chunk


class FakeLLM:
    """最小 fake LLM：stream_chat 返回 async 生成器，chat 返回带 content 的响应。"""

    def __init__(self, stream_text="", chat_text="后台结果"):
        self.stream_text = stream_text
        self.chat_text = chat_text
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
        return types.SimpleNamespace(content=self.chat_text)


class FakeContextManager:
    """最小 fake 上下文管理器：记录 ensure_session / add_message 调用。"""

    def __init__(self):
        self.ensured = []
        self.messages = []

    async def ensure_session_async(self, *args, **kwargs):
        self.ensured.append({"args": args, "kwargs": kwargs})

    async def add_message_async(self, *args, **kwargs):
        self.messages.append(dict(kwargs))


# --------------------------------------------------------------------------- #
# 公共夹具与工具函数
# --------------------------------------------------------------------------- #
@pytest.fixture(autouse=True)
def _clean_tts_state():
    """每个用例前后清空模块级 TTS 播放态，避免跨用例污染。"""
    audio_mod._tts_playing_clients.clear()
    yield
    audio_mod._tts_playing_clients.clear()


@pytest.fixture(autouse=True)
def _identity_text_smoother(monkeypatch):
    """隔离 TextSmoother 窗口聚合（窗口聚合非本任务测试对象，恒等透传更确定）。"""
    monkeypatch.setattr(
        "server.services.text_smoother.TextSmoother.smooth",
        staticmethod(lambda stream, **kw: stream),
    )


async def _async_return(value):
    """返回固定值的协程桩（用于 monkeypatch awaitable 依赖）。"""
    return value


async def _wait_until(predicate, timeout=1.0):
    """轮询等待条件成立（用于等待后台播报任务完成）。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("等待条件满足超时")


def _patch_async_tools(monkeypatch, enabled=False, max_pending=2, flush_on_gap=True):
    """monkeypatch server.config.get_settings 返回带 voice_assistant.async_tools 的对象。"""
    async_cfg = types.SimpleNamespace(
        enabled=enabled, max_pending=max_pending, flush_on_gap=flush_on_gap
    )
    settings = types.SimpleNamespace(
        config=types.SimpleNamespace(
            voice_assistant=types.SimpleNamespace(async_tools=async_cfg)
        )
    )
    monkeypatch.setattr("server.config.get_settings", lambda: settings)
    return async_cfg


def _make_session(tts=None, mgr=None):
    """构造最小 DualStreamSession（manager / tts 均为 fake，隔离真实依赖）。"""
    mgr = mgr or FakeManager()
    tts = tts or FakeTTS()
    session = DualStreamSession(
        client_id="c1", agent_id="a1", request_id="r1",
        manager=mgr, tts_service=tts,
    )
    # 隔离动机 TTS 通道（默认未启用即原样返回，这里显式固定为恒等，避免配置读取）
    session._tts_affect_stream = lambda s: s
    tts.session = session
    return session, mgr, tts


def _make_job(session, text="工具结果", utterance_seq=None, turn_id=0, attempt=1):
    """构造一个手动 ToolJob 并登记进 _tool_jobs（用于直接驱动三态分流）。"""
    seq = session._utterance_seq if utterance_seq is None else utterance_seq
    job = ToolJob(
        job_id=f"{seq}:{turn_id}:{attempt}",
        utterance_seq=seq,
        turn_id=turn_id,
        attempt=attempt,
        tool_calls=[],
        messages_snapshot=[],
        llm=FakeLLM(chat_text=text),
        temperature=0.7,
        max_tokens=128,
        started_at=time.time(),
        user_text="用户问题",
    )
    session._tool_jobs[job.job_id] = job
    return job


async def _wait_tool_jobs(session, timeout=3.0):
    """等待所有在途 / 排队工具任务执行完成（含 _pump_tool_pending 新启动的与补播任务）。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        running = [
            j.task for j in list(session._tool_jobs.values())
            if j.task is not None and not j.task.done()
        ]
        if running:
            await asyncio.gather(*running, return_exceptions=True)
            await asyncio.sleep(0)
            continue
        if not session._tool_jobs and not session._tool_pending:
            # 队列清空后回收可能存在的增量补播任务（避免悬挂任务）
            playback = session._pipeline_task
            if playback is not None and not playback.done():
                await asyncio.gather(playback, return_exceptions=True)
                await asyncio.sleep(0)
                continue
            return
        await asyncio.sleep(0.005)
    raise AssertionError("等待工具任务完成超时")


def _incremental_events(mgr):
    """过滤 voice.incremental_text raw 事件。"""
    return [
        m for (_cid, m) in mgr.sent
        if isinstance(m, dict) and m.get("type") == "voice.incremental_text"
    ]


# --------------------------------------------------------------------------- #
# 1. 禁用开关回归
# --------------------------------------------------------------------------- #
class TestDisabledRegression:
    @pytest.mark.asyncio
    async def test_disabled_inline_executes_and_yields(self, monkeypatch):
        """async_tools.enabled=False：旧同步路径逐字等价（内联 await 工具 + 二次生成）。"""
        _patch_async_tools(monkeypatch, enabled=False)
        session, _mgr, _tts = _make_session()
        executed = []

        async def fake_execute(tool_calls, messages):
            executed.append(tool_calls)
            messages.append({"role": "assistant", "content": None, "tool_calls": tool_calls})
            messages.append({"role": "tool", "tool_call_id": "c1", "name": "search", "content": "[]"})

        monkeypatch.setattr(
            "server.core.tools.builtin.execute_tool_calls_async", fake_execute
        )
        llm = FakeLLM(chat_text="旧同步结果")
        messages = [{"role": "user", "content": "查一下"}]

        async def source():
            yield {"tool_calls": [{"name": "search"}]}

        out = []
        async for chunk in session._voice_stream_with_tools(
            source(), messages, llm, 0.7, 128
        ):
            out.append(chunk)

        assert executed, "禁用开关下应内联执行工具"
        assert out == ["旧同步结果"]
        assert llm.chat_calls, "禁用开关下应内联二次生成"
        # 禁用开关不创建异步工具任务
        assert session._tool_jobs == {}
        assert session._tool_stats["started"] == 0
        # 旧路径直接在传入 messages 上追加（与变更前一致）
        assert len(messages) == 3


# --------------------------------------------------------------------------- #
# 2. 启用开关：立即返回 + 后台 job
# --------------------------------------------------------------------------- #
class TestAsyncEnabledStart:
    @pytest.mark.asyncio
    async def test_returns_immediately_and_job_id_format(self, monkeypatch):
        _patch_async_tools(monkeypatch, enabled=True)
        fake_ctx = FakeContextManager()
        monkeypatch.setattr(
            "server.dependencies.get_context_manager", lambda: fake_ctx
        )
        session, mgr, tts = _make_session()
        session._utterance_seq = 1
        session._turn_counter = 2
        session._current_user_text = "帮我查"

        started_evt = asyncio.Event()
        release_evt = asyncio.Event()

        async def gated_execute(tool_calls, messages):
            started_evt.set()
            await release_evt.wait()
            messages.append({"role": "assistant", "content": None, "tool_calls": tool_calls})
            messages.append({"role": "tool", "tool_call_id": "c1", "name": "search", "content": "42"})

        monkeypatch.setattr(
            "server.core.tools.builtin.execute_tool_calls_async", gated_execute
        )
        llm = FakeLLM(chat_text="后台结果")
        original_messages = [{"role": "user", "content": "帮我查"}]

        async def source():
            yield {"tool_calls": [{"name": "search"}]}

        out = []
        async for chunk in session._voice_stream_with_tools(
            source(), original_messages, llm, 0.3, 64
        ):
            out.append(chunk)

        # 不 await 工具：立即返回且不 yield 任何文本
        assert out == []
        assert len(session._tool_jobs) == 1
        job = next(iter(session._tool_jobs.values()))
        assert job.job_id == "1:2:1"
        assert job.job_id == f"{job.utterance_seq}:{job.turn_id}:{job.attempt}"
        assert session._tool_stats["started"] == 1
        # messages 快照为深拷贝（与调用方列表不是同一对象）
        assert job.messages_snapshot == original_messages
        assert job.messages_snapshot is not original_messages

        # 后台任务已开始执行（但被 gate 阻塞）
        await asyncio.wait_for(started_evt.wait(), timeout=1.0)
        assert not job.task.done()

        # 放行：job 完成（空闲态 1 → 即时播报）
        release_evt.set()
        await asyncio.wait_for(job.task, timeout=1.0)
        await _wait_tool_jobs(session)

        # 工具结果写入 chat 调用且快照含 tool 消息；原 messages 未被后台任务修改
        assert llm.chat_calls, "应执行二次生成"
        snapshot = llm.chat_calls[0]["messages"]
        assert any(m.get("role") == "tool" for m in snapshot)
        assert original_messages == [{"role": "user", "content": "帮我查"}]
        # 完成即消费并移除
        assert job.consumed is True
        assert session._tool_jobs == {}
        assert session._tool_stats["completed"] == 1

    @pytest.mark.asyncio
    async def test_job_id_unique_across_same_turn(self, monkeypatch):
        """同一 turn / 同一 utterance 多次启动：attempt 递增 → job_id 唯一。"""
        _patch_async_tools(monkeypatch, enabled=True, max_pending=4)
        session, _mgr, _tts = _make_session()
        session._utterance_seq = 0
        session._turn_counter = 0
        gate = asyncio.Event()

        async def blocked_execute(tool_calls, messages):
            await gate.wait()

        monkeypatch.setattr(
            "server.core.tools.builtin.execute_tool_calls_async", blocked_execute
        )
        llm = FakeLLM(chat_text="结果")
        jobs = [
            session._start_tool_job([{"name": "t"}], [], llm, 0.7, 64)
            for _ in range(3)
        ]
        ids = [j.job_id for j in jobs]
        assert ids == ["0:0:1", "0:0:2", "0:0:3"]
        assert len(set(ids)) == 3
        gate.set()
        await _wait_tool_jobs(session)


# --------------------------------------------------------------------------- #
# 3. 生命周期边界：在途工具不被用户开口 / pipeline 取消
# --------------------------------------------------------------------------- #
class TestInFlightNotCancelled:
    @pytest.mark.asyncio
    async def test_partial_speech_start_and_pipeline_cancel_keep_job(self, monkeypatch):
        _patch_async_tools(monkeypatch, enabled=True)
        session, _mgr, _tts = _make_session()
        session._utterance_seq = 0

        started_evt = asyncio.Event()
        release_evt = asyncio.Event()

        async def gated_execute(tool_calls, messages):
            started_evt.set()
            await release_evt.wait()
            messages.append({"role": "tool", "tool_call_id": "c1", "name": "search", "content": "x"})

        monkeypatch.setattr(
            "server.core.tools.builtin.execute_tool_calls_async", gated_execute
        )
        llm = FakeLLM(chat_text="后台结果")
        job = session._start_tool_job([{"name": "search"}], [], llm, 0.7, 128)
        await asyncio.wait_for(started_evt.wait(), timeout=1.0)
        assert job.task is not None and not job.task.done()

        # _cancel_stale_pipeline / _interrupt_pipeline 只取消 _pipeline_task
        async def dummy_pipeline():
            await asyncio.sleep(10)

        session._pipeline_task = asyncio.create_task(dummy_pipeline())
        await asyncio.sleep(0)
        await session._cancel_stale_pipeline()
        assert session._pipeline_task is None
        assert not job.task.done()

        session._pipeline_task = asyncio.create_task(dummy_pipeline())
        await asyncio.sleep(0)
        await session._interrupt_pipeline()
        assert session._pipeline_task.done()
        assert not job.task.done()

        # on_partial_result（已触发态仅转发 partial）+ on_vad_speech_start（自增 seq）
        session._partial_confirmed = True
        session._has_triggered_this_utterance = True
        await session.on_partial_result({"text": "你好", "is_final": False})
        assert not job.task.done()
        await session.on_vad_speech_start()
        assert session._utterance_seq == 1
        assert not job.task.done()

        # 放行：job 仍产出结果（seq 变化 → 态 3 并入单槽，不单独播）
        release_evt.set()
        await asyncio.wait_for(job.task, timeout=1.0)
        assert job.result_text == "后台结果"
        assert job.consumed is True
        assert session._tool_jobs == {}
        assert session._incremental_text == "后台结果"
        assert _incremental_events(_mgr) == []


# --------------------------------------------------------------------------- #
# 4. 三态：态 1 空闲即播
# --------------------------------------------------------------------------- #
class TestStateMachine:
    @pytest.mark.asyncio
    async def test_idle_plays_event_and_records_context_once(self, monkeypatch):
        _patch_async_tools(monkeypatch, enabled=True, flush_on_gap=True)
        fake_ctx = FakeContextManager()
        monkeypatch.setattr(
            "server.dependencies.get_context_manager", lambda: fake_ctx
        )
        session, mgr, tts = _make_session()
        session._utterance_seq = 1
        session._current_user_text = "查一下"

        async def fake_execute(tool_calls, messages):
            messages.append({"role": "tool", "tool_call_id": "c1", "name": "search", "content": "42"})

        monkeypatch.setattr(
            "server.core.tools.builtin.execute_tool_calls_async", fake_execute
        )
        llm = FakeLLM(chat_text="结果是42")
        job = session._start_tool_job([{"name": "search"}], [], llm, 0.7, 128)
        await asyncio.wait_for(job.task, timeout=1.0)

        # 态 1 启动播报任务占 _pipeline_task 槽，并等待播报 + 上下文记录完成
        await _wait_until(
            lambda: len(tts.calls) == 1
            and len(fake_ctx.messages) == 2
            and session._pipeline_task is None
        )

        assert len(tts.calls) == 1
        assert tts.playing_during_call == [True], "播报期间应置 TTS 播放态"
        assert session.client_id not in audio_mod._tts_playing_clients

        events = _incremental_events(mgr)
        assert len(events) == 1
        data = events[0]["data"]
        assert data["text"] == "结果是42"
        assert data["reason"] == "tool_result"
        assert data["session_id"] == session.session_id
        assert "timestamp" in data

        # 上下文完整一轮且仅一次
        assert len(fake_ctx.messages) == 2
        assert fake_ctx.messages[0]["role"] == "user"
        assert fake_ctx.messages[0]["content"] == "查一下"
        assert fake_ctx.messages[1]["role"] == "assistant"
        assert fake_ctx.messages[1]["content"] == "结果是42"

        # 幂等：重复消费返回 False，重复完成处理不产生重复事件/上下文/TTS
        assert session._consume_tool_job(job) is False
        await session._handle_tool_job_completion(job, "结果是42")
        assert len(_incremental_events(mgr)) == 1
        assert len(fake_ctx.messages) == 2
        assert len(tts.calls) == 1

        stats = session._tool_stats
        assert stats["started"] == 1
        assert stats["completed"] == 1
        assert stats["failed"] == 0
        assert stats["played"] == 1
        assert stats["merged"] == 0
        assert set(stats.keys()) == {
            "started", "completed", "failed", "dropped_pending",
            "played", "queued", "merged",
        }

    @pytest.mark.asyncio
    async def test_speaking_queues_slot_override_and_gap_flush(self, monkeypatch):
        _patch_async_tools(monkeypatch, enabled=True, flush_on_gap=True)
        fake_ctx = FakeContextManager()
        monkeypatch.setattr(
            "server.dependencies.get_context_manager", lambda: fake_ctx
        )
        session, mgr, tts = _make_session()
        session._utterance_seq = 1
        session.user_speech_active = lambda: True  # 用户正在说话

        # 第一次完成 → 入槽，不抢话、不发声、不发事件
        job1 = _make_job(session, utterance_seq=1, attempt=1)
        await session._handle_tool_job_completion(job1, "第一段结果")
        assert session._incremental_text == "第一段结果"
        assert session._incremental_drops == 0
        assert _incremental_events(mgr) == []
        assert tts.calls == []
        assert session._pipeline_task is None

        # 第二次完成 → 后到覆盖先到并计数
        job2 = _make_job(session, utterance_seq=1, attempt=2)
        await session._handle_tool_job_completion(job2, "第二段结果")
        assert session._incremental_text == "第二段结果"
        assert session._incremental_drops == 1
        assert _incremental_events(mgr) == []
        assert tts.calls == []

        # 用户仍在说话 → 间隙条件不满足，槽保持且不补播
        await session._maybe_flush_incremental_on_gap()
        assert session._incremental_text == "第二段结果"
        assert session._pipeline_task is None
        assert tts.calls == []

        # 回到间隙 → 补播一次，槽清空
        session.user_speech_active = lambda: False
        await session._maybe_flush_incremental_on_gap()
        playback = session._pipeline_task
        assert playback is not None
        await asyncio.wait_for(asyncio.shield(playback), timeout=1.0)

        assert session._incremental_text == ""
        assert len(tts.calls) == 1
        events = _incremental_events(mgr)
        assert len(events) == 1
        assert events[0]["data"]["text"] == "第二段结果"
        assert events[0]["data"]["reason"] == "tool_result_gap"
        # 间隙补播上下文仅追加 assistant 一条
        assert len(fake_ctx.messages) == 1
        assert fake_ctx.messages[0]["role"] == "assistant"
        assert fake_ctx.messages[0]["content"] == "第二段结果"
        assert session._tool_stats["played"] == 1

    @pytest.mark.asyncio
    async def test_new_utterance_merges_into_next_pipeline_messages(self, monkeypatch):
        _patch_async_tools(monkeypatch, enabled=True, flush_on_gap=True)
        fake_ctx = FakeContextManager()
        monkeypatch.setattr(
            "server.dependencies.get_context_manager", lambda: fake_ctx
        )
        session, mgr, tts = _make_session()
        session._utterance_seq = 1

        # 新 utterance 到来（seq 变化）
        job = _make_job(session, utterance_seq=1, attempt=1)
        session._utterance_seq = 2
        await session._handle_tool_job_completion(job, "补充信息")

        # 不单独播报、不发事件、无 TTS
        assert session._incremental_text == "补充信息"
        assert session._pipeline_task is None
        assert tts.calls == []
        assert _incremental_events(mgr) == []
        assert session._tool_stats["played"] == 0

        # 下一轮主回复构建 messages 后吸收单槽文本
        llm_client = FakeLLM(stream_text="好的")
        monkeypatch.setattr(
            "server.chat_helpers.get_agent_config",
            lambda agent_id: {
                "voice_memory_fast": True,
                "temperature": 0.7,
                "max_tokens": 4096,
            },
        )
        monkeypatch.setattr(
            "server.chat_helpers.get_llm_client_for_agent",
            lambda cfg: llm_client,
        )
        monkeypatch.setattr(
            "server.prompt_builder.load_history_snapshot",
            lambda *a, **k: _async_return([]),
        )
        monkeypatch.setattr(
            "server.prompt_builder.build_messages",
            lambda *a, **k: [
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "新一轮问题"},
            ],
        )
        session._resolve_voice_tools = lambda: None

        await session._run_pipeline("新一轮问题")

        assert llm_client.stream_calls, "应调用 llm.stream_chat"
        sent_messages = llm_client.stream_calls[0]["messages"]
        # 末尾含系统补充片段，且最后一条仍是 user
        tail = sent_messages[-2:]
        assert any(
            m.get("role") == "system" and "[工具结果补充] 补充信息" in (m.get("content") or "")
            for m in tail
        )
        assert sent_messages[-1]["role"] == "user"
        # 槽已清空并计 merged
        assert session._incremental_text == ""
        assert session._tool_stats["merged"] == 1

    @pytest.mark.asyncio
    async def test_failure_and_empty_result_no_event_no_tts(self, monkeypatch, caplog):
        _patch_async_tools(monkeypatch, enabled=True)
        session, mgr, tts = _make_session()
        session._utterance_seq = 1

        # 工具执行抛异常 → 失败仅统计/日志
        async def boom_execute(tool_calls, messages):
            raise RuntimeError("工具炸了")

        monkeypatch.setattr(
            "server.core.tools.builtin.execute_tool_calls_async", boom_execute
        )
        with caplog.at_level("WARNING", logger="server.handlers.audio"):
            job1 = session._start_tool_job(
                [{"name": "bad"}], [], FakeLLM(), 0.7, 128
            )
            await asyncio.wait_for(job1.task, timeout=1.0)

        assert job1.failed is True
        assert job1.consumed is True
        assert session._tool_stats["failed"] == 1
        assert _incremental_events(mgr) == []
        assert tts.calls == []
        assert session._incremental_text == ""
        assert session._tool_jobs == {}
        assert any("[ASYNC-TOOLS]" in rec.message for rec in caplog.records)

        # 空结果 → 失败仅统计/日志
        async def ok_execute(tool_calls, messages):
            return None

        monkeypatch.setattr(
            "server.core.tools.builtin.execute_tool_calls_async", ok_execute
        )
        job2 = session._start_tool_job(
            [{"name": "search"}], [], FakeLLM(chat_text="   "), 0.7, 128
        )
        await asyncio.wait_for(job2.task, timeout=1.0)
        assert job2.failed is True
        assert session._tool_stats["failed"] == 2
        assert _incremental_events(mgr) == []
        assert tts.calls == []
        assert session._tool_jobs == {}

    @pytest.mark.asyncio
    async def test_flush_on_gap_false_only_merges_next_turn(self, monkeypatch):
        _patch_async_tools(monkeypatch, enabled=True, flush_on_gap=False)
        session, mgr, tts = _make_session()
        session._utterance_seq = 1
        # 空闲且用户未说话，但 flush_on_gap=False → 仍只并入下一轮
        job = _make_job(session, utterance_seq=1, attempt=1)
        await session._handle_tool_job_completion(job, "结果A")

        assert session._incremental_text == "结果A"
        assert session._pipeline_task is None
        assert tts.calls == []
        assert _incremental_events(mgr) == []

        # 间隙补播被开关关闭 → no-op
        await session._maybe_flush_incremental_on_gap()
        assert session._incremental_text == "结果A"
        assert tts.calls == []
        assert session._tool_stats["played"] == 0

        # 并入下一轮 messages 并清空槽
        base = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "下一轮"},
        ]
        merged = session._absorb_incremental_into_messages(base)
        assert len(merged) == 3
        assert merged[-1]["role"] == "user"
        assert merged[-2]["role"] == "system"
        assert "[工具结果补充] 结果A" in merged[-2]["content"]
        assert session._incremental_text == ""
        assert session._tool_stats["merged"] == 1
        # 原列表不被原地修改
        assert len(base) == 2


# --------------------------------------------------------------------------- #
# 5. 并发上限与有界排队
# --------------------------------------------------------------------------- #
class TestConcurrencyAndQueue:
    @pytest.mark.asyncio
    async def test_max_pending_and_bounded_pending_drop_oldest(self, monkeypatch):
        _patch_async_tools(monkeypatch, enabled=True, max_pending=2)
        session, mgr, _tts = _make_session()
        session._utterance_seq = 0
        session.user_speech_active = lambda: True  # 完成后入槽，避免播报任务干扰
        gate = asyncio.Event()
        started = []

        async def blocked_execute(tool_calls, messages):
            started.append(tool_calls)
            await gate.wait()

        monkeypatch.setattr(
            "server.core.tools.builtin.execute_tool_calls_async", blocked_execute
        )
        llm = FakeLLM(chat_text="统一结果")

        jobs = [
            session._start_tool_job([{"name": f"t{i}"}], [], llm, 0.7, 64)
            for i in range(5)
        ]
        ids = [j.job_id for j in jobs]

        # 运行中 ≤ max_pending，待运行队列长度 ≤ max_pending，超限丢最旧
        assert len(session._tool_jobs) == 2
        assert len(session._tool_pending) == 2
        assert [j.job_id for j in session._tool_pending] == [ids[3], ids[4]]
        assert session._tool_stats["started"] == 2
        assert session._tool_stats["queued"] == 3
        assert session._tool_stats["dropped_pending"] == 1
        assert len(set(ids)) == 5

        # 放行：前两个完成后自动 pump 启动排队中的两个
        gate.set()
        await _wait_tool_jobs(session)
        assert session._tool_jobs == {}
        assert len(session._tool_pending) == 0
        assert session._tool_stats["started"] == 4
        assert session._tool_stats["completed"] == 4
        assert len(started) == 4
        # 被丢弃的 job（job[2]）从未执行
        executed_names = [tc[0]["name"] for tc in started]
        assert "t2" not in executed_names
        assert set(executed_names) == {"t0", "t1", "t3", "t4"}
        assert _incremental_events(mgr) == []


# --------------------------------------------------------------------------- #
# 6. finish() 清理
# --------------------------------------------------------------------------- #
class TestFinishCleanup:
    @pytest.mark.asyncio
    async def test_finish_cancels_and_reaps_jobs_and_pending(self, monkeypatch):
        _patch_async_tools(monkeypatch, enabled=True, max_pending=2)
        session, _mgr, _tts = _make_session()
        session._utterance_seq = 0
        session._incremental_text = "待补播文本"
        never = asyncio.Event()

        async def forever_execute(tool_calls, messages):
            await never.wait()
            messages.append({"role": "tool", "tool_call_id": "c", "name": "t", "content": "x"})

        monkeypatch.setattr(
            "server.core.tools.builtin.execute_tool_calls_async", forever_execute
        )
        llm = FakeLLM(chat_text="不会到达")
        jobs = [
            session._start_tool_job([{"name": f"t{i}"}], [], llm, 0.7, 64)
            for i in range(4)
        ]
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert len(session._tool_jobs) == 2
        assert len(session._tool_pending) == 2
        running_tasks = [j.task for j in session._tool_jobs.values() if j.task]
        assert all(not t.done() for t in running_tasks)

        # finish 不抛异常、取消并回收在途任务、清空队列与单槽
        await session.finish()
        assert session._is_active is False
        assert session._tool_jobs == {}
        assert len(session._tool_pending) == 0
        assert session._incremental_text == ""
        assert all(t.done() for t in running_tasks)
        assert all(t.cancelled() for t in running_tasks)
        # finish 后所有 job 均已消费清理
        assert all(j.consumed for j in jobs[:2])
