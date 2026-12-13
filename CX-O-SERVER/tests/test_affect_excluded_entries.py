"""禁止注入清单（排除入口）端到端验证。

清单来源
--------
* spec FR-11：「仅记忆管理命令 ``memory_chat``、记忆摘要、蒸馏、Dream/后台总结等
  非用户角色生成可排除」——排除必须留下可审计的代码事实，不得靠"恰好没走那条路"。
* 落实为 ``server/autonomy/core/affect/policy.py::EXCLUDED_ENTRIES``（``N-1``~``N-11``）。
* 设计定稿：``.trae/specs/implement-motivation-affect-engine/contracts/design/
  t11_provider_entry.md`` §7.1.4（``X1``~``X6``）。

本文件覆盖任务点名的 7 项
-------------------------
``N-1`` summary-agent、``N-2`` memory-agent、``N-3`` memory-chat、
``N-4`` 记忆二级/归档/情绪分析、``N-7`` 打断分类、``N-8`` 弹幕审核、
``N-10`` 插件上下文。

断言口径（前置条件：``mode=enabled`` 且四开关全开）
-------------------------------------------------
1. 每个入口构造真实 provider 请求，序列化 HTTP 体**无 ``steer``** 或**显式 ``steer=null``**；
2. 客户端审计标 ``injection_excluded=True``（``ExtraFieldAssembly``）并落
   ``[injection_excluded]`` 日志；
3. 纯规则入口（弹幕审核）**零 provider 请求**；
4. 工具后续轮、流式与非流式分别覆盖。

判据对象是**真实序列化 HTTP 请求体**（``httpx.MockTransport`` 抓包），
不是被 monkeypatch 的调用参数。

运行：``python -m pytest tests/test_affect_excluded_entries.py -v``
"""
from __future__ import annotations

import json

import httpx
import pytest

from server.core.llm import client as llm_client_module
from server.core.llm.client import VLLMClient
from server.core.memory.archiver import AdvancedArchiver
from server.core.memory.emotion import EmotionAnalyzer
from server.core.memory.secondary_router import SecondaryModelRouter
from server.services.firewall import FirewallService, FilterResult

CXS_HOST = "http://cx-s.test"


# --------------------------------------------------------------------------- #
# 抓包器：记录真实序列化请求体（与 tests/test_affect_provider.py 同口径）
# --------------------------------------------------------------------------- #
def _sse_text(text: str) -> str:
    payload = {"choices": [{"delta": {"content": text}}]}
    return f"data: {json.dumps(payload)}\n\ndata: [DONE]\n"


def _sse_tool_call() -> str:
    """首轮工具调用的 SSE：带 index/id/name/arguments 与 finish_reason=tool_calls。"""
    delta = {
        "choices": [
            {
                "delta": {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call-1",
                            "type": "function",
                            "function": {"name": "calc", "arguments": "{}"},
                        }
                    ]
                },
                "finish_reason": None,
            }
        ]
    }
    end = {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}
    return f"data: {json.dumps(delta)}\n\ndata: {json.dumps(end)}\n\ndata: [DONE]\n"


class WireCapture:
    """把共享 HTTP client 换成抓包 transport，并记录每个请求体。"""

    def __init__(self, text: str = "hi", tool_first_round: bool = False):
        self.text = text
        self.tool_first_round = tool_first_round
        self.requests: list[httpx.Request] = []
        self.bodies: list[dict] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        try:
            body = json.loads(request.content.decode("utf-8"))
        except Exception:  # pragma: no cover - 仅诊断用
            body = {}
        self.bodies.append(body)
        if body.get("stream"):
            if self.tool_first_round and len(self.bodies) == 1:
                return httpx.Response(200, text=_sse_tool_call())
            return httpx.Response(200, text=_sse_text(self.text))
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": self.text}, "finish_reason": "stop"}],
                "usage": {"total_tokens": 3},
            },
        )

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))


@pytest.fixture
def wire(monkeypatch):
    """拦截 LLM 传输层（不联网）。"""
    cap = WireCapture()
    shared = cap.client()
    monkeypatch.setattr(llm_client_module, "get_shared_http_client", lambda: shared)
    return cap


@pytest.fixture
def audit(monkeypatch):
    """记录每次请求的 ``ExtraFieldAssembly``（``injection_excluded`` 审计标）。"""
    original = llm_client_module.assemble_extra_request_fields
    records = []

    def _wrapper(extra_request_fields, *, supports_steer):
        assembly = original(extra_request_fields, supports_steer=supports_steer)
        records.append(assembly)
        return assembly

    monkeypatch.setattr(llm_client_module, "assemble_extra_request_fields", _wrapper)
    return records


@pytest.fixture
def enabled_settings(monkeypatch):
    """前置条件：``mode=enabled`` 且四开关全开（排除入口仍不得注入）。"""
    settings = {
        "enabled": True,
        "auto_start": True,
        "mode": "enabled",
        "grants": {
            "prompt_context": True,
            "tts": True,
            "steer": True,
            "visual_influence": True,
        },
        "cx_agent_mapping": {"a1": 1, "default": 1, "memory-agent": 1, "summary-agent": 1},
        "cx_s_base_url": CXS_HOST,
    }
    monkeypatch.setattr(
        "server.core.chat.stream.load_motivation_settings", lambda: dict(settings)
    )
    return settings


def _cxs_client() -> VLLMClient:
    """CX-S provider：``supports_steer=True``，请求体恒带顶层 ``steer``（缺省 null）。"""
    return VLLMClient(host=CXS_HOST, model="m", steer_capable=True)


def _assert_no_steer_payload(cap: WireCapture, assemblies: list) -> None:
    """核心断言：请求体无 ``steer`` 或显式 ``steer=null``，且审计标 ``injection_excluded``。"""
    assert cap.bodies, "该入口未发出任何 provider 请求，无法证明注入边界"
    for body in cap.bodies:
        # 「无 steer」与「显式 null」都算不注入；CX-S provider 必须显式 null。
        assert body.get("steer", None) is None
        assert "kappa" not in json.dumps(body)
    assert assemblies, "未捕获到 ExtraFieldAssembly，审计标记缺失"
    assert len(assemblies) == len(cap.bodies)
    assert all(item.injection_excluded for item in assemblies)


# --------------------------------------------------------------------------- #
# 前置条件控制组：同一套 enabled+四开关下，纳入入口确实会带 steer
# --------------------------------------------------------------------------- #
_EPISODE = {
    "episode_id": "ep-1",
    "status": "active",
    "confidence": 0.9,
    "valence": 0.4,
    "arousal": 0.6,
    "control": 0.5,
    "certainty": 0.7,
    "state_version": 0,
}
_INTENT = {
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
_NEEDS = [{"need_id": "curiosity", "value": 0.4}, {"need_id": "safety", "value": 0.8}]


class _FakeAffectClient:
    """CX-S 预检/绑定替身：每轮分配 ``steer_request_id`` 与 binding。"""

    def __init__(self):
        self.prechecks: list[dict] = []

    def precheck(self, request, *, request_key=None):
        self.prechecks.append({"request": request, "request_key": request_key})
        return {
            "precheck": {"status": "ok"},
            "bindings": [
                {
                    "steer_request_id": 1000 + len(self.prechecks),
                    "binding_id": f"binding-{len(self.prechecks)}",
                    "candidate_execution_hash": "hash-abc",
                }
            ],
        }

    def bind(self, binding, *, request_key=None):
        return {
            "binding_id": binding["binding_id"],
            "steer_request_id": binding["steer_request_id"],
            "steer": {
                "request_id": binding["steer_request_id"],
                "enabled": True,
                "layers": [{"layer": 3, "dirs": ["warmth"]}],
            },
        }


class TestEnabledFixtureIsLive:
    """控制组：证明前置条件真的生效（否则"零注入"断言会平凡通过）。"""

    @pytest.mark.asyncio
    async def test_wired_entry_injects_under_same_settings(
        self, wire, audit, enabled_settings
    ):
        from server.core.chat.stream import create_steer_context, generate_chat_stream

        affect = _FakeAffectClient()
        ctx = create_steer_context(
            agent_id="a1",
            session_id="agent-a1",
            entry="E01",
            client=affect,
            snapshot={
                "state_version": 0,
                "episode": dict(_EPISODE),
                "needs": list(_NEEDS),
                "intent": dict(_INTENT),
                "execution_hash": "hash-abc",
            },
        )
        assert await ctx.prepare() is not None

        wire.tool_first_round = False
        [chunk async for chunk in generate_chat_stream(
            _cxs_client(),
            [{"role": "user", "content": "hi"}],
            {"temperature": 0.5, "max_tokens": 32},
            steer_ctx=ctx,
        )]
        body = wire.bodies[0]
        assert isinstance(body.get("steer"), dict)
        assert body["steer"]["enabled"] is True
        assert audit[0].injection_excluded is False
        assert affect.prechecks, "纳入入口必须向 CX-S 预检申请 request id"


# --------------------------------------------------------------------------- #
# N-1 / N-2：summary-agent、memory-agent（HTTP 流式，走 _generate_chat_events）
# --------------------------------------------------------------------------- #
class _FakeContextManager:
    def __init__(self):
        self.sessions: dict = {}
        self.messages: dict = {}

    def get_session(self, session_id):
        return self.sessions.get(session_id)

    def ensure_session(self, session_id, workspace_id="default", title="", metadata=None):
        self.sessions.setdefault(session_id, {"id": session_id, "title": title})
        return session_id

    def add_message(self, session_id, role, content):
        self.messages.setdefault(session_id, []).append({"role": role, "content": content})

    def get_recent_messages(self, session_id, limit=50):
        return self.messages.get(session_id, [])[-limit:]


class _FakeModelRouter:
    def __init__(self, client):
        self._client = client

    def get_client(self, model_type="main"):
        return self._client


class _FakeAgentContextManager:
    def load_context(self, agent_id, limit=20):
        return []

    def append_message(self, agent_id, role, content):
        return None


def _chat_app(monkeypatch, llm):
    """装载真实 ``chat`` 路由，只替换外部依赖（DB / 模型 / 工具注册表）。"""
    from fastapi import FastAPI

    from server.api.routers.chat import router as chat_router

    async def _fake_agent_config(agent_id):
        return {
            "id": agent_id, "name": agent_id, "system_prompt": "p",
            "temperature": 0.3, "max_tokens": 32, "use_memory": False,
        }

    monkeypatch.setattr("server.api.routers.chat.get_agent_config_async", _fake_agent_config)
    monkeypatch.setattr("server.dependencies.get_context_manager", lambda: _FakeContextManager())
    monkeypatch.setattr("server.dependencies.get_model_router", lambda: _FakeModelRouter(llm))
    monkeypatch.setattr(
        "server.core.context.agent_context_manager.get_agent_context_manager",
        lambda: _FakeAgentContextManager(),
    )
    monkeypatch.setattr(
        "server.core.tools.graph_tools.set_current_agent_id", lambda agent_id: None
    )
    monkeypatch.setattr("server.core.tools.builtin.get_builtin_tools", lambda: [])
    monkeypatch.setattr(
        "server.core.tools.tool_registry.list_openai_functions",
        lambda include_builtin=True, category=None: [],
    )
    app = FastAPI()
    app.include_router(chat_router)
    return app


async def _post_stream(app, path: str, payload: dict) -> tuple[int, str]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        async with client.stream("POST", path, json=payload) as response:
            body = (await response.aread()).decode("utf-8")
            return response.status_code, body


class TestSummaryAgentExclusion:
    """N-1：``POST /summary-agent/chat/stream``（``inject_motivation=False``）。"""

    @pytest.mark.asyncio
    async def test_summary_agent_stream_sends_no_steer(
        self, monkeypatch, wire, audit, enabled_settings
    ):
        app = _chat_app(monkeypatch, _cxs_client())
        status, body = await _post_stream(app, "/summary-agent/chat/stream", {"message": "总结一下"})
        assert status == 200
        assert '"type": "content"' in body
        # CX-S provider：显式 null（顶层缺键会被 CX-S 判 400）
        assert wire.bodies[0]["steer"] is None
        _assert_no_steer_payload(wire, audit)


class TestMemoryAgentExclusion:
    """N-2：``POST /memory-agent/chat/stream``（``inject_motivation=False``）。"""

    @pytest.mark.asyncio
    async def test_memory_agent_stream_sends_no_steer(
        self, monkeypatch, wire, audit, enabled_settings
    ):
        app = _chat_app(monkeypatch, _cxs_client())
        status, body = await _post_stream(app, "/memory-agent/chat/stream", {"message": "查重"})
        assert status == 200
        assert '"type": "content"' in body
        assert wire.bodies[0]["steer"] is None
        _assert_no_steer_payload(wire, audit)

    @pytest.mark.asyncio
    async def test_memory_agent_tool_followup_round_sends_no_steer(
        self, monkeypatch, wire, audit, enabled_settings
    ):
        """工具后续轮：第二轮同样不得凭空补上 steer。"""
        async def _fake_execute(tool_calls, messages):
            messages.append({"role": "tool", "content": "{}", "tool_call_id": "call-1"})

        monkeypatch.setattr(
            "server.core.tools.builtin.execute_tool_calls_async", _fake_execute
        )
        wire.tool_first_round = True
        app = _chat_app(monkeypatch, _cxs_client())
        status, body = await _post_stream(app, "/memory-agent/chat/stream", {"message": "算一下"})
        assert status == 200
        assert len(wire.bodies) == 2, "首轮工具调用后必须发起第二轮生成"
        assert all(item.get("steer") is None for item in wire.bodies)
        _assert_no_steer_payload(wire, audit)


# --------------------------------------------------------------------------- #
# N-3：memory-chat（``MemoryConversationEngine.generate`` 单 prompt、非流式）
# --------------------------------------------------------------------------- #
class _CxSWithGenerate(VLLMClient):
    """测试适配器：``MemoryConversationEngine`` 调 ``llm_client.generate(prompt)``。

    现行真实客户端（Ollama/VLLM/TRT-LLM）只有 ``chat``/``stream_chat``，没有
    ``generate``；该适配器只把引擎发出的 ``generate(prompt)`` 原样转发到真实
    ``chat()`` 线路，以便抓包断言"引擎没有 steer 通道"。它不新增任何注入参数。
    """

    async def generate(self, prompt):
        response = await self.chat(
            messages=[{"role": "user", "content": prompt}], stream=False
        )
        return {"text": response.content or ""}


class _FakeMemoryManager:
    def __init__(self):
        self.updated: list[dict] = []

    def get_memory(self, memory_id):
        return {"id": memory_id, "content": "原始记忆内容"}

    async def update_memory_async(self, **kwargs):
        self.updated.append(kwargs)


class TestMemoryChatExclusion:
    """N-3：``POST /memory-chat`` → ``MemoryConversationEngine.process_message``。"""

    @pytest.mark.asyncio
    async def test_memory_chat_never_carries_steer(self, wire, audit, enabled_settings):
        from server.core.memory.conversation import MemoryConversationEngine

        engine = MemoryConversationEngine(
            memory_manager=_FakeMemoryManager(), llm_client=_CxSWithGenerate(
                host=CXS_HOST, model="m", steer_capable=True
            )
        )
        result = await engine.process_message("今天心情不错", "s1")
        assert result["status"] == "success"
        assert wire.bodies[0]["steer"] is None
        _assert_no_steer_payload(wire, audit)


# --------------------------------------------------------------------------- #
# N-4：记忆二级 / 归档 / 情绪分析（均经 ``llm_client.chat`` 非流式）
# --------------------------------------------------------------------------- #
class TestMemorySecondaryExclusion:
    """N-4（记忆二级）：``SecondaryModelRouter`` 的摘要路径。"""

    @pytest.mark.asyncio
    async def test_secondary_summarize_never_carries_steer(
        self, wire, audit, enabled_settings
    ):
        memory_manager = _FakeMemoryManager()
        router = SecondaryModelRouter(
            memory_manager=memory_manager, llm_client=_cxs_client()
        )
        result = await router._summarize_memory({"memory_id": 1, "max_length": 40})
        assert result.status == "success"
        assert memory_manager.updated, "摘要结果必须回写记忆元数据"
        assert wire.bodies[0]["steer"] is None
        _assert_no_steer_payload(wire, audit)


class TestMemoryArchiveExclusion:
    """N-4（归档）：``AdvancedArchiver._compress_content``。"""

    @pytest.mark.asyncio
    async def test_archiver_compress_never_carries_steer(
        self, wire, audit, enabled_settings
    ):
        archiver = AdvancedArchiver(
            memory_manager=_FakeMemoryManager(), llm_client=_cxs_client()
        )
        compressed = await archiver._compress_content("一段需要压缩归档的记忆", 1)
        assert compressed == "hi"
        assert wire.bodies[0]["steer"] is None
        _assert_no_steer_payload(wire, audit)


class TestMemoryEmotionExclusion:
    """N-4（情绪分析）：``EmotionAnalyzer.analyze`` 的 LLM 分支。"""

    @pytest.mark.asyncio
    async def test_emotion_analysis_never_carries_steer(self, wire, audit, enabled_settings):
        wire.text = (
            '{"polarity": 0.5, "intensity": 0.6, "emotion_type": "positive", '
            '"confidence": 0.9, "keywords": ["开心"]}'
        )
        analyzer = EmotionAnalyzer(use_llm=True, llm_client=_cxs_client())
        result = await analyzer.analyze("今天很开心")
        assert result.emotion_type == "positive"
        assert wire.bodies[0]["steer"] is None
        _assert_no_steer_payload(wire, audit)


# --------------------------------------------------------------------------- #
# N-7：打断分类（services/interrupt_llm.py，非流式主 LLM + 独立小模型）
# --------------------------------------------------------------------------- #
class TestInterruptClassificationExclusion:
    """N-7：打断判定只回判定，不产出角色回复文本。"""

    @pytest.mark.asyncio
    async def test_main_llm_interrupt_probe_never_carries_steer(
        self, monkeypatch, wire, audit, enabled_settings
    ):
        from server.services.interrupt_llm import InterruptModuleBase

        monkeypatch.setattr("server.dependencies.get_llm_client", lambda: _cxs_client())
        module = InterruptModuleBase()
        module.set_context_manager(type("_Ctx", (), {"get_context": lambda self, sid: []})())
        module.set_session_id("s1")

        text = await module._call_main_llm("这个可以打断吗")
        assert text == "hi"
        assert wire.bodies[0]["steer"] is None
        _assert_no_steer_payload(wire, audit)

    @pytest.mark.asyncio
    async def test_independent_decision_llm_has_no_steer_key(self, wire, audit, enabled_settings):
        """独立小模型走 Ollama ``/api/generate`` 固定体：连 steer 键都不存在。"""
        from server.services import interrupt_llm

        # 该模块在导入时绑定 get_shared_http_client，需 patch 模块级名字
        shared = wire.client()
        monkeypatch_target = "server.services.interrupt_llm.get_shared_http_client"
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(monkeypatch_target, lambda: shared)
            result = await interrupt_llm.call_ollama_decision(
                endpoint="http://ollama.test", model="qwen-small", prompt="判定"
            )
        assert result["decision"] in {"CONTINUE", "IGNORE", "INTERRUPT"}
        assert "steer" not in wire.bodies[0]


# --------------------------------------------------------------------------- #
# N-8：弹幕审核（services/firewall.py，纯规则，零 provider 请求）
# --------------------------------------------------------------------------- #
class TestDanmakuReviewExclusion:
    """N-8：审核只回 ``FilterResult``，不得复用角色回复管线。"""

    @pytest.mark.asyncio
    async def test_danmaku_review_issues_zero_provider_requests(
        self, wire, audit, enabled_settings
    ):
        firewall = FirewallService()
        firewall.config.length_filter_enabled = True
        firewall.config.max_message_length = 20
        result = firewall.filter_message("这是一条弹幕", user_id="u1", username="u")
        assert isinstance(result, FilterResult)
        assert result.allowed is True
        # 超长弹幕被纯规则拦截（证明审核链路真的跑过，而不是被跳过）
        blocked = firewall.filter_message("x" * 5000, user_id="u1")
        assert blocked.allowed is False and "too long" in blocked.reason
        assert wire.requests == [], "弹幕审核不得发起任何 provider 请求"
        assert audit == [], "无请求即无注入装配，审计不得伪造标记"


# --------------------------------------------------------------------------- #
# N-10：插件上下文（core/plugins/context.py::PluginContext.chat）
# --------------------------------------------------------------------------- #
class TestPluginContextExclusion:
    """N-10：插件通过 ``PluginContext.chat`` 取模型，不参与角色表达。"""

    @pytest.mark.asyncio
    async def test_plugin_context_chat_never_carries_steer(
        self, wire, audit, enabled_settings
    ):
        from server.core.plugins.context import PluginContext

        plugin = PluginContext(
            plugin_id="demo", plugin_name="演示插件", _llm_client=_cxs_client()
        )
        text = await plugin.chat([{"role": "user", "content": "插件调用"}])
        assert text == "hi"
        assert wire.bodies[0]["steer"] is None
        _assert_no_steer_payload(wire, audit)


# --------------------------------------------------------------------------- #
# 清单一致性：本文件覆盖的编号必须仍被策略列为排除项
# --------------------------------------------------------------------------- #
COVERED_ENTRIES = ["N-1", "N-2", "N-3", "N-4", "N-7", "N-8", "N-10"]


class TestExcludedEntryLedger:
    @pytest.mark.parametrize("entry", COVERED_ENTRIES)
    def test_entry_is_listed_as_excluded(self, entry):
        from server.autonomy.core.affect.policy import EXCLUDED_ENTRIES, entry_affect_allowed

        assert entry in EXCLUDED_ENTRIES
        assert entry_affect_allowed(entry) is False

    def test_unlisted_entry_stays_allowed(self):
        from server.autonomy.core.affect.policy import entry_affect_allowed

        assert entry_affect_allowed("E01") is True
        assert entry_affect_allowed(None) is True
