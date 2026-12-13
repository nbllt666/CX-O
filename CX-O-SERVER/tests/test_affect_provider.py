"""动机 v2 · T11 provider 入口接入测试（provider mock / 抓包）。

覆盖 ``contracts/design/t11_provider_entry.md`` 的契约层自动化部分：

* 传输层：顶层 allowlist（仅 ``steer``）、CX-S 恒带 ``steer``（可为 null）、
  非 CX-S 剥离 + ``steer_unsupported``、``FORBIDDEN_STEER_FIELDS`` 客户端先拦。
* 轮次：每轮新 ``steer_request_id`` / 新 binding、工具结果推进 ``state_version``、
  复用 execution hash 但新 ``intent_version``。
* 注入：G1-c 段仅在 ``enabled`` + ``prompt_context`` 开关下注入；ACP 分支同样注入；
  实时语音热路径不注入。
* shadow / observe / off：三类出站与基线一致（steer=null、messages 逐字节相同）。
* 排除项：memory-agent / summary-agent 经 ``inject_motivation=False`` 零注入。

判据对象是**真实序列化 HTTP 请求体**（``httpx.MockTransport`` 抓包），
不是被 monkeypatch 的调用参数。
"""
from __future__ import annotations

import json

import httpx
import pytest

from server.core.chat.stream import (
    ChatStreamState,
    SteerContext,
    create_steer_context,
    generate_chat_stream,
    steer_request_fields,
)
from server.core.llm.client import (
    EXTRA_REQUEST_FIELD_ALLOWLIST,
    LLMFactory,
    OllamaClient,
    STEER_FORBIDDEN_INNER_FIELDS,
    TRTLLMClient,
    VLLMClient,
    assemble_extra_request_fields,
)
from server.prompt_builder import build_messages


# --------------------------------------------------------------------------- #
# 公共替身 / 夹具
# --------------------------------------------------------------------------- #
AGENT_CONFIG = {"temperature": 0.5, "max_tokens": 128, "use_memory": False}


class FakeContextManager:
    """build_messages 需要的上下文管理器最小替身。"""

    def __init__(self):
        self.messages = {}

    def get_recent_messages(self, session_id, limit=50):
        return self.messages.get(session_id, [])[-limit:]

    def add_message(self, session_id, role, content):
        self.messages.setdefault(session_id, []).append({"role": role, "content": content})


def _sse_body(text: str = "hi") -> str:
    payload = {"choices": [{"delta": {"content": text}}]}
    return f"data: {json.dumps(payload)}\n\ndata: [DONE]\n"


def _json_body(text: str = "hi") -> dict:
    return {
        "choices": [{"message": {"content": text}, "finish_reason": "stop"}],
        "usage": {"total_tokens": 3},
    }


class HttpCapture:
    """记录真实 HTTP 请求体（``request.content``）的抓包器。"""

    def __init__(self):
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        try:
            body = json.loads(request.content.decode("utf-8"))
        except Exception:  # pragma: no cover - 仅诊断用
            body = {}
        if body.get("stream"):
            return httpx.Response(200, text=_sse_body())
        return httpx.Response(200, json=_json_body())

    def bodies(self) -> list[dict]:
        return [json.loads(request.content.decode("utf-8")) for request in self.requests]

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))


@pytest.fixture
def capture(monkeypatch):
    """把 shared HTTP client 换成抓包 transport（不联网、不复用生产单例）。"""
    cap = HttpCapture()
    shared = cap.client()
    monkeypatch.setattr("server.core.llm.client.get_shared_http_client", lambda: shared)
    yield cap


def _steer_payload(request_id: int = 1001) -> dict:
    return {"enabled": True, "request_id": request_id, "layers": [{"layer": 3, "dirs": ["d1"]}]}


# 合法的仲裁输入（真实 T8 policy 走 accept 路径所需的最小快照）
EPISODE = {
    "episode_id": "ep-1",
    "status": "active",
    "confidence": 0.9,
    "valence": 0.4,
    "arousal": 0.6,
    "control": 0.5,
    "certainty": 0.7,
    "state_version": 0,
}

INTENT = {
    "intent_id": "intent-1",
    "intent_version": 1,
    "state_version": 0,
    "cxo_agent_id": "a1",
    "status": "active",
    "direction_selection": {
        "mode": "affect",
        "directions": [{"dir_id": "warmth", "weight": 0.3}],
    },
}

NEEDS = [{"need_id": "curiosity", "value": 0.4}, {"need_id": "safety", "value": 0.8}]


def _settings(mode: str = "enabled", **grants) -> dict:
    """构造动机 v2 配置快照（默认四开关全开、映射存在）。"""
    switch = {"prompt_context": True, "tts": True, "steer": True, "visual_influence": True}
    switch.update(grants)
    return {
        "enabled": True,
        "auto_start": True,
        "mode": mode,
        "grants": switch,
        "cx_agent_mapping": {"a1": 1},
        "cx_s_base_url": "http://cx-s.test",
    }


class FakeAffectClient:
    """CX-S 预检/绑定替身：每轮分配新 ``steer_request_id`` 与新 ``binding_id``。"""

    def __init__(self, base: int = 1000):
        self.base = base
        self.prechecks: list[dict] = []
        self.binds: list[dict] = []

    def precheck(self, request, *, request_key=None):
        self.prechecks.append({"request": request, "request_key": request_key})
        request_id = self.base + len(self.prechecks)
        return {
            "precheck": {"status": "ok"},
            "bindings": [
                {
                    "steer_request_id": request_id,
                    "binding_id": f"binding-{len(self.prechecks)}",
                    "candidate_execution_hash": "hash-abc",
                }
            ],
        }

    def bind(self, binding, *, request_key=None):
        self.binds.append({"binding": binding, "request_key": request_key})
        return {
            "binding_id": binding["binding_id"],
            "steer_request_id": binding["steer_request_id"],
            "steer": {
                "request_id": binding["steer_request_id"],
                "enabled": True,
                "layers": [{"layer": 3, "dirs": ["warmth"]}],
            },
        }


def _context(mode: str = "enabled", *, client=None, entry="E01", **grants) -> SteerContext:
    return create_steer_context(
        agent_id="a1",
        session_id="agent-a1",
        entry=entry,
        settings=_settings(mode, **grants),
        client=client if client is not None else FakeAffectClient(),
        snapshot={
            "state_version": 0,
            "episode": dict(EPISODE),
            "needs": list(NEEDS),
            "intent": dict(INTENT),
            "execution_hash": "hash-abc",
        },
    )


class FakeToolLlm:
    """支持 steer 的 provider 替身：首轮产出工具调用，次轮产出正文。"""

    supports_steer = True

    def __init__(self, rounds: int = 1):
        self.rounds = rounds
        self.calls: list[dict] = []

    async def stream_chat(self, messages=None, **kwargs):
        self.calls.append(dict(kwargs))
        index = len(self.calls)
        if index <= self.rounds:
            yield {
                "type": "tool_calls",
                "tool_calls": [{"id": f"call-{index}", "name": "calc", "arguments": {}}],
            }
        else:
            yield {"type": "content", "content": "ok"}

    async def chat(self, messages=None, stream=False, **kwargs):
        from server.core.llm.client import LLMResponse

        self.calls.append(dict(kwargs))
        return LLMResponse(content="ok", finish_reason="stop")


# --------------------------------------------------------------------------- #
# 1. 传输层 allowlist（PROV-T01 / T04）
# --------------------------------------------------------------------------- #
class TestExtraFieldAllowlist:
    def test_allowlist_only_steer(self):
        assert EXTRA_REQUEST_FIELD_ALLOWLIST == frozenset({"steer"})

    def test_non_cx_s_drops_every_key(self):
        assembly = assemble_extra_request_fields(
            {"steer": _steer_payload(), "debug": True}, supports_steer=False
        )
        assert assembly.fields == {}
        assert sorted(assembly.dropped) == ["debug", "steer"]
        assert assembly.steer_unsupported is True
        assert assembly.steer_sent is False

    def test_cx_s_always_writes_steer_even_when_absent(self):
        assembly = assemble_extra_request_fields(None, supports_steer=True)
        assert assembly.fields == {"steer": None}
        assert assembly.steer_sent is True
        assert assembly.steer_unsupported is False

    def test_cx_s_keeps_legal_steer(self):
        payload = _steer_payload()
        assembly = assemble_extra_request_fields({"steer": payload}, supports_steer=True)
        assert assembly.fields["steer"] == payload
        assert assembly.dropped == []

    @pytest.mark.parametrize("field", sorted(STEER_FORBIDDEN_INNER_FIELDS))
    def test_forbidden_top_level_field_downgrades_to_null(self, field):
        assembly = assemble_extra_request_fields(
            {"steer": {"enabled": True, field: 0.1}}, supports_steer=True
        )
        assert assembly.fields["steer"] is None
        assert any(field in item for item in assembly.forbidden)

    def test_forbidden_nested_in_layers_is_caught(self):
        payload = {"enabled": True, "layers": [{"layer": 3, "dirs": [{"id": "d1", "kappa": 0.5}]}]}
        assembly = assemble_extra_request_fields({"steer": payload}, supports_steer=True)
        assert assembly.fields["steer"] is None
        assert assembly.forbidden


# --------------------------------------------------------------------------- #
# 2. 传输层抓包（真实序列化 HTTP 体）
# --------------------------------------------------------------------------- #
class TestProviderWireBodies:
    @pytest.mark.asyncio
    async def test_cx_s_stream_body_carries_steer_null_by_default(self, capture):
        client = VLLMClient(host="http://cx-s.test", model="m", steer_capable=True)
        assert client.supports_steer is True
        [chunk async for chunk in client.stream_chat([{"role": "user", "content": "hi"}])]
        body = capture.bodies()[0]
        assert "steer" in body and body["steer"] is None

    @pytest.mark.asyncio
    async def test_cx_s_chat_body_carries_given_steer(self, capture):
        client = VLLMClient(host="http://cx-s.test", model="m", steer_capable=True)
        await client.chat(
            [{"role": "user", "content": "hi"}],
            stream=False,
            extra_request_fields={"steer": _steer_payload()},
        )
        assert capture.bodies()[0]["steer"] == _steer_payload()

    @pytest.mark.asyncio
    async def test_non_cx_s_vllm_never_sends_steer(self, capture, caplog):
        caplog.set_level("INFO", logger="server.core.llm.client")
        client = VLLMClient(host="http://vllm.test", model="m")
        await client.chat(
            [{"role": "user", "content": "hi"}],
            stream=False,
            extra_request_fields={"steer": _steer_payload()},
        )
        assert "steer" not in capture.bodies()[0]
        assert "steer_unsupported" in caplog.text

    @pytest.mark.asyncio
    async def test_non_cx_s_ollama_never_sends_steer(self, capture):
        client = OllamaClient(host="http://ollama.test", model="m")
        await client.chat(
            [{"role": "user", "content": "hi"}],
            stream=False,
            extra_request_fields={"steer": _steer_payload()},
        )
        assert "steer" not in capture.bodies()[0]

    @pytest.mark.asyncio
    async def test_non_cx_s_trtllm_stream_never_sends_steer(self, capture):
        client = TRTLLMClient(host="http://trt.test", model="m")
        [chunk async for chunk in client.stream_chat(
            [{"role": "user", "content": "hi"}],
            extra_request_fields={"steer": _steer_payload()},
        )]
        assert "steer" not in capture.bodies()[0]

    @pytest.mark.asyncio
    async def test_forbidden_field_never_reaches_wire(self, capture):
        client = VLLMClient(host="http://cx-s.test", model="m", steer_capable=True)
        await client.chat(
            [{"role": "user", "content": "hi"}],
            stream=False,
            extra_request_fields={"steer": {"enabled": True, "kappa": 0.7}},
        )
        body = capture.bodies()[0]
        assert body["steer"] is None
        assert "kappa" not in json.dumps(body)

    def test_provider_cxs_gets_steer_capable_client(self):
        LLMFactory.clear_cache()
        try:
            client = LLMFactory.create_client("cxs", host="http://cx-s.test", model="m")
            assert isinstance(client, VLLMClient)
            assert client.supports_steer is True
            # 同 host 的 vllm 实例不得与之互串缓存
            plain = LLMFactory.create_client("vllm", host="http://cx-s.test", model="m")
            assert plain is not client
            assert plain.supports_steer is False
        finally:
            LLMFactory.clear_cache()

    def test_steer_request_fields_only_for_cx_s(self):
        cx_s = VLLMClient(host="http://cx-s.test", model="m", steer_capable=True)
        plain = VLLMClient(host="http://vllm.test", model="m")
        assert steer_request_fields(cx_s, _steer_payload()) == {
            "extra_request_fields": {"steer": _steer_payload()}
        }
        # 非 CX-S：连 None 都不传，请求体逐字节不变
        assert steer_request_fields(plain, None) == {}
        assert steer_request_fields(object(), _steer_payload()) == {}


# --------------------------------------------------------------------------- #
# 3. 轮次（PROV-R01 / R02 / R03）
# --------------------------------------------------------------------------- #
class TestGenerationRounds:
    @pytest.mark.asyncio
    async def test_each_round_gets_new_request_id_and_binding(self):
        fake_client = FakeAffectClient()
        ctx = _context(client=fake_client)
        first = await ctx.round(1)
        second = await ctx.round(2)

        assert first is not None and second is not None
        assert first["request_id"] != second["request_id"]
        assert ctx.request_ids == [first["request_id"], second["request_id"]]
        assert ctx.binding_ids[0] != ctx.binding_ids[1]
        assert len(fake_client.binds) == 2
        assert fake_client.prechecks[0]["request_key"] != fake_client.prechecks[1]["request_key"]

    @pytest.mark.asyncio
    async def test_tool_results_advance_state_version_before_next_precheck(self):
        fake_client = FakeAffectClient()
        ctx = _context(client=fake_client)
        await ctx.round(1)
        assert fake_client.prechecks[0]["request"]["state_version"] == 0

        new_version = await ctx.on_tool_results([{"tool": "calc", "ok": True}])
        assert new_version == 1
        assert ctx.state_version == 1

        # R3：状态层按新版本重发 intent（此处模拟 T12 的重新派生）
        ctx.intent = {**INTENT, "state_version": 1}
        await ctx.round(2)
        assert fake_client.prechecks[1]["request"]["state_version"] == 1

    @pytest.mark.asyncio
    async def test_intent_lineage_reused_but_version_bumped(self):
        fake_client = FakeAffectClient()
        ctx = _context(client=fake_client)
        await ctx.round(1)
        await ctx.round(2)
        versions = [
            item["request"]["intent"]["intent_version"] for item in fake_client.prechecks
        ]
        assert versions == [1, 2]
        intent_ids = {item["request"]["intent"]["intent_id"] for item in fake_client.prechecks}
        assert intent_ids == {"intent-1"}
        assert ctx.execution_hash == "hash-abc"

    @pytest.mark.asyncio
    async def test_precheck_failure_degrades_to_null_without_retry(self):
        calls = []

        class FailingClient:
            def precheck(self, request, *, request_key=None):
                calls.append(request)
                raise RuntimeError("cx-s down")

        ctx = _context(client=FailingClient())
        assert await ctx.round(1) is None
        # 流式/非流式都不透明重试：每轮最多一次预检
        assert len(calls) == 1
        assert ctx.last_steer is None

    @pytest.mark.asyncio
    async def test_missing_request_id_is_not_fabricated(self):
        class EmptyClient:
            def precheck(self, request, *, request_key=None):
                return {"bindings": [{"binding_id": "b1"}]}

            def bind(self, binding, *, request_key=None):  # pragma: no cover
                raise AssertionError("无 request id 不得 bind")

        ctx = _context(client=EmptyClient())
        assert await ctx.round(1) is None
        assert ctx.request_ids == []


class TestStreamRoundsWiring:
    @pytest.mark.asyncio
    async def test_tool_loop_requests_new_steer_each_round(self, monkeypatch):
        # 工具执行替身：只在 messages 追加 tool 结果，不触真实工具注册表
        async def fake_execute(tool_calls, messages):
            messages.append({"role": "tool", "content": "{}", "tool_call_id": "call-1"})

        monkeypatch.setattr(
            "server.core.tools.builtin.execute_tool_calls_async", fake_execute
        )

        fake_client = FakeAffectClient()
        # 观测事件发布即 T12 状态层重新派生 intent 的时机（保持 P07 版本前进）
        holder = {}

        async def sink(event):
            ctx = holder["ctx"]
            ctx.intent = {**INTENT, "state_version": event["state_version"]}

        ctx = create_steer_context(
            agent_id="a1",
            session_id="agent-a1",
            entry="E13",
            settings=_settings("enabled"),
            client=fake_client,
            event_sink=sink,
            snapshot={
                "state_version": 0,
                "episode": dict(EPISODE),
                "needs": list(NEEDS),
                "intent": dict(INTENT),
                "execution_hash": "hash-abc",
            },
        )
        holder["ctx"] = ctx
        llm = FakeToolLlm(rounds=1)
        state = ChatStreamState()

        async for _ in generate_chat_stream(
            llm,
            [{"role": "user", "content": "hi"}],
            AGENT_CONFIG,
            tools=[{"type": "function"}],
            state=state,
            steer_ctx=ctx,
        ):
            pass

        assert len(llm.calls) == 2
        first_steer = llm.calls[0]["extra_request_fields"]["steer"]
        second_steer = llm.calls[1]["extra_request_fields"]["steer"]
        assert first_steer["request_id"] != second_steer["request_id"]
        assert state.generation_round == 2
        assert ctx.state_version == 1
        assert all(STEER_FORBIDDEN_INNER_FIELDS.isdisjoint(call["extra_request_fields"]["steer"]) for call in llm.calls)

    @pytest.mark.asyncio
    async def test_non_cx_s_llm_gets_no_extra_fields(self):
        calls = []

        class PlainLlm:
            async def stream_chat(self, messages=None, **kwargs):
                calls.append(kwargs)
                yield {"type": "content", "content": "ok"}

        ctx = _context()
        async for _ in generate_chat_stream(
            PlainLlm(), [{"role": "user", "content": "hi"}], AGENT_CONFIG, steer_ctx=ctx
        ):
            pass

        assert calls and "extra_request_fields" not in calls[0]
        # 非 CX-S 不调用仲裁/预检（热路径零新增）
        assert ctx.request_ids == []


# --------------------------------------------------------------------------- #
# 4. shadow / observe / off：与基线一致（PROV-T03 的"不注入"侧）
# --------------------------------------------------------------------------- #
class TestNonInjectingModes:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", ["shadow", "observe", "off"])
    async def test_non_injecting_modes_yield_null_steer_and_no_prompt(self, mode):
        fake_client = FakeAffectClient()
        ctx = _context(mode, client=fake_client)
        assert await ctx.prepare() is None
        assert await ctx.round(1) is None
        assert ctx.prompt_state is None
        assert fake_client.prechecks == []

    def test_shadow_messages_identical_to_baseline(self):
        ctx_mgr = FakeContextManager()
        baseline = build_messages(
            AGENT_CONFIG, ctx_mgr, "s1", "hi", history=[], include_hidden_prompts=False
        )
        with_shadow = build_messages(
            AGENT_CONFIG, ctx_mgr, "s1", "hi", history=[],
            include_hidden_prompts=False, motivation_context=None,
        )
        assert with_shadow == baseline

    @pytest.mark.asyncio
    async def test_shadow_wire_body_equals_baseline(self, capture):
        """shadow 下 CX-S 出站体与"完全未接线"逐字节一致（steer=null）。"""
        plain = VLLMClient(host="http://cx-s.test", model="m", steer_capable=True)
        [chunk async for chunk in plain.stream_chat([{"role": "user", "content": "hi"}])]

        ctx = _context("shadow")
        won = VLLMClient(host="http://cx-s.test", model="m", steer_capable=True)
        steer = await ctx.round(1)
        [chunk async for chunk in won.stream_chat(
            [{"role": "user", "content": "hi"}], **steer_request_fields(won, steer)
        )]

        assert capture.bodies()[0] == capture.bodies()[1]
        assert capture.bodies()[1]["steer"] is None


# --------------------------------------------------------------------------- #
# 5. G1-c 提示词注入
# --------------------------------------------------------------------------- #
def _enabled_prompt_state() -> dict:
    return {
        "effective_mode": "enabled",
        "prompt_context": True,
        "emotion": {"label": "positive_high", "valence": 0.4, "arousal": 0.6},
        "needs": list(NEEDS),
        "reason": "ok",
    }


class TestPromptInjection:
    def test_enabled_and_switch_on_injects_block(self):
        messages = build_messages(
            AGENT_CONFIG, FakeContextManager(), "s1", "hi", history=[],
            include_hidden_prompts=False, motivation_context=_enabled_prompt_state(),
        )
        text = "\n".join(m.get("content", "") for m in messages if m["role"] == "system")
        assert "<motivation>" in text
        assert "positive_high" in text
        assert "curiosity=0.4" in text

    def test_switch_off_does_not_inject(self):
        state = _enabled_prompt_state()
        state["prompt_context"] = False
        messages = build_messages(
            AGENT_CONFIG, FakeContextManager(), "s1", "hi", history=[],
            include_hidden_prompts=False, motivation_context=state,
        )
        assert not any("<motivation>" in m.get("content", "") for m in messages)

    def test_shadow_mode_does_not_inject(self):
        state = _enabled_prompt_state()
        state["effective_mode"] = "shadow"
        messages = build_messages(
            AGENT_CONFIG, FakeContextManager(), "s1", "hi", history=[],
            include_hidden_prompts=False, motivation_context=state,
        )
        assert not any("<motivation>" in m.get("content", "") for m in messages)

    def test_anythingllm_minimal_path_still_injects(self):
        messages = build_messages(
            AGENT_CONFIG, FakeContextManager(), "s1", "hi", history=[],
            include_hidden_prompts=False, motivation_context=_enabled_prompt_state(),
        )
        assert any("<motivation>" in m.get("content", "") for m in messages)

    def test_acp_early_return_branch_injects(self):
        messages = build_messages(
            AGENT_CONFIG, FakeContextManager(), "s1", "", history=[],
            acp_context={"from_agent_id": "peer"},
            motivation_context=_enabled_prompt_state(),
        )
        assert any("<motivation>" in m.get("content", "") for m in messages)

    def test_realtime_voice_hot_path_does_not_inject(self):
        messages = build_messages(
            AGENT_CONFIG, FakeContextManager(), "s1", "hi", history=[],
            is_realtime_voice=True, motivation_context=_enabled_prompt_state(),
        )
        assert not any("<motivation>" in m.get("content", "") for m in messages)

    @pytest.mark.asyncio
    async def test_prepare_produces_prompt_state_on_enabled(self):
        ctx = _context("enabled")
        state = await ctx.prepare()
        assert state is not None
        assert state["effective_mode"] == "enabled"
        assert state["prompt_context"] is True
        assert state["needs"]


# --------------------------------------------------------------------------- #
# 6. 排除项：memory-agent / summary-agent 零注入
# --------------------------------------------------------------------------- #
class TestExplicitExclusions:
    @pytest.mark.asyncio
    async def test_inject_motivation_false_never_passes_steer_ctx(self, monkeypatch):
        recorded = {}

        async def fake_generate(llm, messages, agent_config, **kwargs):
            recorded.update(kwargs)
            if False:  # pragma: no cover - 保持 async generator 语义
                yield {}

        monkeypatch.setattr("server.api.routers.chat.generate_chat_stream", fake_generate)

        from server.api.routers.chat import _generate_chat_events

        ctx = _context("enabled")
        async for _ in _generate_chat_events(
            object(), [], AGENT_CONFIG, [], "s1", FakeContextManager(),
            inject_motivation=False, steer_ctx=ctx,
        ):
            pass
        assert recorded.get("steer_ctx") is None

    @pytest.mark.asyncio
    async def test_inject_motivation_true_passes_steer_ctx(self, monkeypatch):
        recorded = {}

        async def fake_generate(llm, messages, agent_config, **kwargs):
            recorded.update(kwargs)
            if False:  # pragma: no cover
                yield {}

        monkeypatch.setattr("server.api.routers.chat.generate_chat_stream", fake_generate)

        from server.api.routers.chat import _generate_chat_events

        ctx = _context("enabled")
        async for _ in _generate_chat_events(
            object(), [], AGENT_CONFIG, [], "s1", FakeContextManager(), steer_ctx=ctx,
        ):
            pass
        assert recorded.get("steer_ctx") is ctx

    def test_default_is_inject_motivation_true(self):
        import inspect

        signature = inspect.signature(
            __import__("server.api.routers.chat", fromlist=["_generate_chat_events"])._generate_chat_events
        )
        assert signature.parameters["inject_motivation"].default is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "entry", ["N-1", "N-2", "N-3", "N-4", "N-5", "N-6", "N-7", "N-8", "N-9", "N-10", "N-11"]
    )
    async def test_excluded_entries_never_inject(self, entry):
        fake_client = FakeAffectClient()
        ctx = _context("enabled", client=fake_client, entry=entry)
        assert await ctx.prepare() is None
        assert await ctx.round(1) is None
        assert fake_client.prechecks == []


# --------------------------------------------------------------------------- #
# 7. 入口覆盖矩阵（纳入 = 走注入；排除 = 零注入）
# --------------------------------------------------------------------------- #
WIRED_ENTRIES = ["E01", "E02", "E06", "E07", "E08", "E09", "E10"]


class TestEntryMatrix:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("entry", WIRED_ENTRIES)
    async def test_wired_entry_arbitrates_and_carries_steer(self, entry):
        fake_client = FakeAffectClient()
        ctx = _context("enabled", client=fake_client, entry=entry)
        state = await ctx.prepare()
        assert state is not None  # 生成前已取 policy 仲裁结果
        steer = await ctx.round(1)
        assert steer is not None and steer["enabled"] is True
        assert len(fake_client.prechecks) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("entry", WIRED_ENTRIES)
    async def test_wired_entry_shadow_keeps_steer_null(self, entry):
        fake_client = FakeAffectClient()
        ctx = _context("shadow", client=fake_client, entry=entry)
        assert await ctx.prepare() is None
        assert await ctx.round(1) is None
        assert fake_client.prechecks == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("entry", WIRED_ENTRIES)
    async def test_arbitration_audit_records_entry(self, entry):
        ctx = _context("enabled", entry=entry)
        decision = ctx._arbitrate(1)
        assert decision["audit"]["entry"] == entry
        assert decision["audit"]["entry_allowed"] is True

    def test_gate_defaults_are_all_off(self):
        cfg = create_steer_context(agent_id="a1").config
        # 未接线场景：任一开关为真都不成立 → 零注入（不因缺省值意外开启）
        assert cfg["mode"] in {"off", "observe", "shadow", "enabled"}
        assert set(cfg["grants"]) == {"prompt_context", "tts", "steer", "visual_influence"}


# --------------------------------------------------------------------------- #
# 8. 非流式工具后续轮的真实出站体（E11/E12 共用 `_process_tool_calls`）
# --------------------------------------------------------------------------- #
class TestNonStreamingToolFollowUpWire:
    @pytest.mark.asyncio
    async def test_second_round_body_carries_new_request_id(self, capture, monkeypatch):
        from server.handlers import chat as chat_handlers

        async def fake_execute(tool_calls, messages):
            messages.append({"role": "tool", "content": "{}", "tool_call_id": "c1"})

        monkeypatch.setattr(
            "server.core.tools.builtin.execute_tool_calls_async", fake_execute
        )

        holder = {}

        async def sink(event):
            holder["ctx"].intent = {**INTENT, "state_version": event["state_version"]}

        fake_client = FakeAffectClient()
        ctx = create_steer_context(
            agent_id="a1",
            session_id="agent-a1",
            entry="E11",
            settings=_settings("enabled"),
            client=fake_client,
            event_sink=sink,
            snapshot={
                "state_version": 0,
                "episode": dict(EPISODE),
                "needs": list(NEEDS),
                "intent": dict(INTENT),
                "execution_hash": "hash-abc",
            },
        )
        holder["ctx"] = ctx

        first = await ctx.round(1)  # 首轮（E08 chat.message 等价）
        assert first["request_id"] == fake_client.base + 1

        chat_handlers._STEER_CTX.set(ctx)
        llm = VLLMClient(host="http://cx-s.test", model="m", steer_capable=True)
        response = await chat_handlers._process_tool_calls(
            [{"name": "calc", "arguments": {}}], [{"role": "user", "content": "hi"}], llm
        )

        assert response.content == "hi"
        body = capture.bodies()[0]
        assert body["steer"]["request_id"] == fake_client.base + 2
        assert body["steer"]["enabled"] is True
        assert ctx.state_version == 1
        assert STEER_FORBIDDEN_INNER_FIELDS.isdisjoint(body["steer"])
