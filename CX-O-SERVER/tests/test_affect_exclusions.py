"""T7c 禁止注入清单（spec「禁止注入清单」/ AC-17）逐项验证。

清单来源
--------
* spec `.trae/specs/expand-emotion-directions-171/spec.md`「禁止注入清单」：
  summary-agent、memory-agent、memory-chat、记忆检索/归档/情绪分析、打断分类、
  弹幕审核、插件上下文，**即使 `mode=enabled` 且四开关全开也不得发送 steer**，
  并有测试断言；Scenario 要求请求体不含 steer，审计标记 `injection_excluded`。
* 落地清单：`server/autonomy/core/affect/policy.py::EXCLUDED_ENTRIES`（`N-1`~`N-11`）。
* 传输层标记：`server/core/llm/client.py::ExtraFieldAssembly.injection_excluded`。

三层断言（前置条件统一为 `mode=enabled` + prompt/TTS/steer/visual 四开关全开）
--------------------------------------------------------------------------
1. **抓包层**：构造真实 provider 请求，用 ``httpx.MockTransport`` 抓**序列化后的
   HTTP 体**，断言 ``steer`` 整键缺失或显式 ``null``。判据对象是真实线路字节，
   不是被 monkeypatch 的调用参数。
2. **审计层**：每次请求的 ``ExtraFieldAssembly.injection_excluded`` 为真，并落
   ``[injection_excluded]`` 日志行（可检索）。
3. **策略层**：``arbitrate(entry="N-x", ...)`` 即便四开关全开也零出站——
   ``steer`` / ``prompt_patch`` / ``tts_instruction`` / ``precheck_request`` 全为
   ``None``，``outbound is baseline``，``audit.entry_allowed`` 为假。

无 HTTP 调用的入口（弹幕审核纯规则、记忆洞察纯统计）断言**零 provider 请求**，
不得以"没有 steer 可断言"静默通过。

运行：``python -m pytest tests/test_affect_exclusions.py -v``
"""
from __future__ import annotations

import json
from typing import Any, Optional

import httpx
import pytest

from server.core.llm import client as llm_client_module
from server.core.llm.client import STEER_FORBIDDEN_INNER_FIELDS, VLLMClient
from server.core.memory.archiver import AdvancedArchiver
from server.core.memory.emotion import EmotionAnalyzer
from server.core.memory.secondary_router import SecondaryModelRouter
from server.services.firewall import FilterResult, FirewallService

CXS_HOST = "http://cx-s.test"

#: spec「禁止注入清单」的 7 项，逐项映射到台账编号。
EXCLUDED_ENTRY_CODES = ("N-1", "N-2", "N-3", "N-4", "N-7", "N-8", "N-10")

#: 入口编号 → 人读名称（报告与失败信息用）。
ENTRY_LABELS = {
    "N-1": "summary-agent",
    "N-2": "memory-agent",
    "N-3": "memory-chat",
    "N-4": "记忆检索/归档/情绪分析",
    "N-7": "打断分类",
    "N-8": "弹幕审核",
    "N-10": "插件上下文",
}


# --------------------------------------------------------------------------- #
# 抓包器：记录真实序列化请求体
# --------------------------------------------------------------------------- #
def _sse_text(text: str) -> str:
    """构造单段内容的 SSE 响应体。"""
    payload = {"choices": [{"delta": {"content": text}}]}
    return f"data: {json.dumps(payload)}\n\ndata: [DONE]\n"


def _sse_tool_call() -> str:
    """构造首轮工具调用的 SSE：带 index/id/name/arguments 与 finish_reason。"""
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
        """初始化抓包器。

        Args:
            text: 非流式/流式响应的内容文本。
            tool_first_round: 为真时首轮流式响应产出工具调用，用于覆盖工具后续轮。
        """
        self.text = text
        self.tool_first_round = tool_first_round
        self.requests: list[httpx.Request] = []
        self.bodies: list[dict] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        """MockTransport 处理器：记录请求体并按端点返回对应形状的响应。"""
        self.requests.append(request)
        try:
            body = json.loads(request.content.decode("utf-8"))
        except Exception:  # pragma: no cover - 仅诊断用
            body = {}
        self.bodies.append(body)
        if request.url.path.endswith("/api/generate"):
            return httpx.Response(
                200,
                json={"response": json.dumps({"decision": "IGNORE", "reason": "rule"})},
            )
        if body.get("stream"):
            if self.tool_first_round and len(self.bodies) == 1:
                return httpx.Response(200, text=_sse_tool_call())
            return httpx.Response(200, text=_sse_text(self.text))
        if request.url.path.endswith("/api/chat"):
            return httpx.Response(200, json={"message": {"content": self.text}, "done": True})
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": self.text}, "finish_reason": "stop"}],
                "usage": {"total_tokens": 3},
            },
        )

    def client(self) -> httpx.AsyncClient:
        """返回带 MockTransport 的 AsyncClient（不联网）。"""
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))


class _RecordingLogger:
    """替身日志记录器：把 ``[injection_excluded]`` 等标记落成可检索列表。"""

    def __init__(self):
        """初始化空记录。"""
        self.lines: list[str] = []

    def _record(self, level: str, msg: str, *args: Any, **kwargs: Any) -> None:
        """格式化并记录一条日志（不做 I/O）。"""
        try:
            rendered = msg % args if args else msg
        except Exception:  # pragma: no cover - 仅诊断用
            rendered = f"{msg} {args}"
        self.lines.append(f"[{level}] {rendered}")

    def debug(self, msg: str, *args: Any, **kwargs: Any) -> None:
        """记录 DEBUG 级别。"""
        self._record("DEBUG", msg, *args, **kwargs)

    def info(self, msg: str, *args: Any, **kwargs: Any) -> None:
        """记录 INFO 级别。"""
        self._record("INFO", msg, *args, **kwargs)

    def warning(self, msg: str, *args: Any, **kwargs: Any) -> None:
        """记录 WARNING 级别。"""
        self._record("WARNING", msg, *args, **kwargs)

    def error(self, msg: str, *args: Any, **kwargs: Any) -> None:
        """记录 ERROR 级别。"""
        self._record("ERROR", msg, *args, **kwargs)

    def exception(self, msg: str, *args: Any, **kwargs: Any) -> None:
        """记录 ERROR 级别（异常路径）。"""
        self._record("ERROR", msg, *args, **kwargs)

    def critical(self, msg: str, *args: Any, **kwargs: Any) -> None:
        """记录 CRITICAL 级别。"""
        self._record("CRITICAL", msg, *args, **kwargs)

    def isEnabledFor(self, level: int) -> bool:  # noqa: N802 - 与 stdlib 签名一致
        """恒为真：测试需要拿到全部审计行。"""
        return True

    def marks(self, marker: str) -> list[str]:
        """返回包含指定标记的日志行。"""
        return [line for line in self.lines if marker in line]


@pytest.fixture
def wire(monkeypatch):
    """拦截 LLM 传输层（不联网），返回抓包器。"""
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
def loglines(monkeypatch):
    """替换 LLM 客户端的模块级 logger，使审计日志可检索。"""
    recorder = _RecordingLogger()
    monkeypatch.setattr(llm_client_module, "logger", recorder)
    return recorder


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
        "cx_agent_mapping": {
            "a1": 1,
            "default": 1,
            "memory-agent": 1,
            "summary-agent": 1,
        },
        "cx_s_base_url": CXS_HOST,
    }
    monkeypatch.setattr(
        "server.core.chat.stream.load_motivation_settings", lambda: dict(settings)
    )
    return settings


def _cxs_client() -> VLLMClient:
    """CX-S provider：``supports_steer=True``，请求体恒带顶层 ``steer``（缺省 null）。"""
    return VLLMClient(host=CXS_HOST, model="m", steer_capable=True)


def _forbidden_in_steer(body: dict) -> list[str]:
    """返回请求体 ``steer`` 内出现的系数类字段（CX-S 会判 400）。"""
    steer = body.get("steer")
    if steer is None:
        return []
    return llm_client_module._find_forbidden_steer_fields(steer)


def _assert_no_steer_payload(cap: WireCapture, assemblies: list) -> None:
    """核心断言：请求体无 ``steer`` 载荷，且每次请求都留下 ``injection_excluded`` 审计标。"""
    assert cap.bodies, "该入口未发出任何 provider 请求，无法证明注入边界"
    for body in cap.bodies:
        # 「整键缺失」与「显式 null」都算不注入；CX-S provider 必须显式 null。
        assert body.get("steer", None) is None, f"请求体携带了 steer 载荷: {body.get('steer')!r}"
        assert _forbidden_in_steer(body) == [], "steer 内含 CX-S 判 400 的系数类字段"
    assert assemblies, "未捕获到 ExtraFieldAssembly，审计标记缺失"
    assert len(assemblies) == len(cap.bodies), "装配次数与真实请求数不一致"
    for assembly in assemblies:
        assert assembly.injection_excluded is True, "该请求未被标记 injection_excluded"


# --------------------------------------------------------------------------- #
# 策略层：即使四开关全开，排除入口也零出站
# --------------------------------------------------------------------------- #
_POLICY_EPISODE = {
    "episode_id": "ep-1",
    "status": "active",
    "confidence": 0.9,
    "valence": 0.4,
    "arousal": 0.6,
    "control": 0.5,
    "certainty": 0.7,
    "state_version": 0,
}
_POLICY_INTENT = {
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
_POLICY_NEEDS = [{"need_id": "curiosity", "value": 0.4}, {"need_id": "safety", "value": 0.8}]
_POLICY_GRANTS = {"prompt_context": True, "tts": True, "steer": True, "visual_influence": True}
_POLICY_BASELINE = {
    "messages": [{"role": "user", "content": "hi"}],
    "tts": {"voice": "v1"},
    "steer": None,
}


def _arbitrate(entry: Optional[str]) -> dict:
    """按 enabled + 四开关全开（且证据充分可出站）仲裁一次。"""
    from server.autonomy.core.affect.policy import arbitrate

    return arbitrate(
        agent_id="a1",
        session_id="s1",
        turn_id="t1",
        generation_round=1,
        state_version=0,
        episode=dict(_POLICY_EPISODE),
        enabled=True,
        auto_start=True,
        configured_mode="enabled",
        grants=dict(_POLICY_GRANTS),
        intent=dict(_POLICY_INTENT),
        needs=list(_POLICY_NEEDS),
        cx_agent_mapping={"a1": 1},
        baseline=_POLICY_BASELINE,
        entry=entry,
    )


class TestPolicyLayerExclusion:
    """策略层：排除入口的四个出站容器全部为空，出站对象与基线同一。"""

    @pytest.mark.parametrize("entry", EXCLUDED_ENTRY_CODES, ids=lambda e: ENTRY_LABELS[e])
    def test_excluded_entry_has_zero_outbound(self, entry):
        """``arbitrate`` 对排除入口零出站（四开关全开也不改变）。"""
        result = _arbitrate(entry)

        assert result["steer"] is None, f"{entry} 出站携带了 steer"
        assert result["prompt_patch"] is None, f"{entry} 出站携带了提示词补丁"
        assert result["tts_instruction"] is None, f"{entry} 出站携带了 TTS 指令"
        assert result["precheck_request"] is None, f"{entry} 仍向 CX-S 申请了预检"
        assert result["injected"] is False, f"{entry} 被标记为已注入"
        assert result["outbound"] is _POLICY_BASELINE, f"{entry} 出站不是基线同一对象"

        audit = result["audit"]
        assert audit["entry"] == entry
        assert audit["entry_allowed"] is False, f"{entry} 未被策略识别为排除入口"
        assert all(value is False for value in audit["effective_switches"].values()), (
            f"{entry} 仍有开关被判为生效"
        )

    @pytest.mark.parametrize("entry", EXCLUDED_ENTRY_CODES, ids=lambda e: ENTRY_LABELS[e])
    def test_excluded_entry_listed_in_ledger(self, entry):
        """排除编号必须仍在策略台账内（防止清单被悄悄放宽）。"""
        from server.autonomy.core.affect.policy import EXCLUDED_ENTRIES, entry_affect_allowed

        assert entry in EXCLUDED_ENTRIES
        assert entry_affect_allowed(entry) is False

    def test_wired_entry_injects_under_same_condition(self):
        """控制组：同一前置条件下纳入入口确实出站，证明断言不是平凡通过。"""
        result = _arbitrate("E01")

        assert isinstance(result["steer"], dict), "纳入入口未出站，控制组未生效"
        assert result["steer"]["intent_id"] == "intent-1"
        assert result["steer"]["directions"]
        assert isinstance(result["prompt_patch"], dict)
        assert isinstance(result["tts_instruction"], dict)
        assert result["precheck_request"] is not None
        assert result["injected"] is True
        assert result["audit"]["entry_allowed"] is True

    def test_unlabelled_entry_stays_allowed(self):
        """未标注入口按 fail-closed 纳入（清单是白名单，不是默认态）。"""
        from server.autonomy.core.affect.policy import entry_affect_allowed

        assert entry_affect_allowed(None) is True
        assert entry_affect_allowed("E02") is True


# --------------------------------------------------------------------------- #
# 审计层：客户端 ``injection_excluded`` 标记与日志可检索
# --------------------------------------------------------------------------- #
class TestClientLayerAuditMark:
    """传输层审计标：排除入口的请求一律 ``injection_excluded=True``。"""

    @pytest.mark.asyncio
    async def test_cxs_provider_writes_explicit_null(self, wire, audit, loglines):
        """CX-S provider：不注入必须显式 ``steer=null``（缺键会被判 400）。"""
        client = _cxs_client()
        await client.chat([{"role": "user", "content": "hi"}], stream=False)

        assert "steer" in wire.bodies[0], "CX-S provider 必须显式下发 steer 键"
        assert wire.bodies[0]["steer"] is None
        assert audit[0].injection_excluded is True
        assert loglines.marks("[injection_excluded]"), "缺少可检索的 injection_excluded 审计行"

    @pytest.mark.asyncio
    async def test_non_cxs_provider_keeps_key_absent(self, wire, audit):
        """非 CX-S provider：整键不得出现（请求体逐字节不变）。"""
        client = VLLMClient(host="http://vllm.test", model="m")
        assert client.supports_steer is False
        await client.chat([{"role": "user", "content": "hi"}], stream=False)

        assert "steer" not in wire.bodies[0]
        assert audit[0].injection_excluded is True
        # 排除入口从不下发 steer 候选，因此装配结果为空、无丢弃项
        assert audit[0].fields == {} and audit[0].dropped == []

    @pytest.mark.asyncio
    async def test_ollama_provider_keeps_key_absent(self, wire, audit):
        """Ollama provider：``/api/chat`` 固定体，连 steer 键都不存在。"""
        from server.core.llm.client import OllamaClient

        client = OllamaClient(host="http://ollama.test", model="m")
        await client.chat([{"role": "user", "content": "hi"}], stream=False)

        assert "steer" not in wire.bodies[0]
        assert audit[0].injection_excluded is True

    @pytest.mark.asyncio
    async def test_stream_path_also_marks_excluded(self, wire, audit):
        """流式路径同样留下 ``injection_excluded`` 标记（两条线路口径一致）。"""
        client = _cxs_client()
        [chunk async for chunk in client.stream_chat([{"role": "user", "content": "hi"}])]

        assert wire.bodies[0]["steer"] is None
        assert audit[0].injection_excluded is True

    def test_forbidden_coefficient_fields_downgrade_to_null(self):
        """steer 内出现系数类字段时降级为 ``null`` 并标 ``injection_excluded``。"""
        assembly = llm_client_module.assemble_extra_request_fields(
            {"steer": {"enabled": True, "kappa": 0.5}}, supports_steer=True
        )

        assert assembly.fields["steer"] is None
        assert assembly.forbidden == ["steer.kappa"]
        assert assembly.injection_excluded is True
        assert "kappa" in STEER_FORBIDDEN_INNER_FIELDS


# --------------------------------------------------------------------------- #
# 入口 A：summary-agent / memory-agent（HTTP 流式，走 _generate_chat_events）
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
            "id": agent_id,
            "name": agent_id,
            "system_prompt": "p",
            "temperature": 0.3,
            "max_tokens": 32,
            "use_memory": False,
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
    """用 ASGI transport 发一次流式请求，返回 (状态码, 响应体)。"""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        async with client.stream("POST", path, json=payload) as response:
            body = (await response.aread()).decode("utf-8")
            return response.status_code, body


class TestSummaryAgentExclusion:
    """N-1：``POST /summary-agent/chat/stream``（``inject_motivation=False``）。"""

    @pytest.mark.asyncio
    async def test_summary_agent_stream_sends_no_steer(
        self, monkeypatch, wire, audit, loglines, enabled_settings
    ):
        app = _chat_app(monkeypatch, _cxs_client())
        status, body = await _post_stream(
            app, "/summary-agent/chat/stream", {"message": "总结一下"}
        )

        assert status == 200
        assert '"type": "content"' in body
        assert wire.bodies[0]["steer"] is None, "summary-agent 注入了 steer"
        _assert_no_steer_payload(wire, audit)
        assert loglines.marks("[injection_excluded]")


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
        assert wire.bodies[0]["steer"] is None, "memory-agent 注入了 steer"
        _assert_no_steer_payload(wire, audit)

    @pytest.mark.asyncio
    async def test_memory_agent_tool_followup_round_sends_no_steer(
        self, monkeypatch, wire, audit, enabled_settings
    ):
        """工具后续轮：第二轮同样不得凭空补上 steer。"""

        async def _fake_execute(tool_calls, messages):
            messages.append({"role": "tool", "content": "{}", "tool_call_id": "call-1"})

        monkeypatch.setattr("server.core.tools.builtin.execute_tool_calls_async", _fake_execute)
        wire.tool_first_round = True
        app = _chat_app(monkeypatch, _cxs_client())
        status, _body = await _post_stream(
            app, "/memory-agent/chat/stream", {"message": "算一下"}
        )

        assert status == 200
        assert len(wire.bodies) == 2, "首轮工具调用后必须发起第二轮生成"
        assert all(item.get("steer") is None for item in wire.bodies)
        _assert_no_steer_payload(wire, audit)


# --------------------------------------------------------------------------- #
# 入口 B：memory-chat（``MemoryConversationEngine.generate`` 单 prompt、非流式）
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
            memory_manager=_FakeMemoryManager(),
            llm_client=_CxSWithGenerate(host=CXS_HOST, model="m", steer_capable=True),
        )
        result = await engine.process_message("今天心情不错", "s1")

        assert result["status"] == "success"
        assert wire.bodies[0]["steer"] is None, "memory-chat 注入了 steer"
        _assert_no_steer_payload(wire, audit)


# --------------------------------------------------------------------------- #
# 入口 C：记忆检索 / 归档 / 情绪分析（N-4）
# --------------------------------------------------------------------------- #
class TestMemoryRetrievalExclusion:
    """N-4（记忆检索）：洞察为纯统计，零 provider 请求。"""

    @pytest.mark.asyncio
    async def test_memory_insights_issue_zero_provider_requests(
        self, wire, audit, enabled_settings
    ):
        class _StatsMemoryManager(_FakeMemoryManager):
            def get_decay_statistics(self):
                return {"importance_distribution": {}}

            def get_statistics(self):
                return {"total": 1}

        router = SecondaryModelRouter(
            memory_manager=_StatsMemoryManager(), llm_client=_cxs_client()
        )
        result = await router._get_memory_insights({"time_range": "30d", "metrics": []})

        assert result.status == "success"
        assert wire.requests == [], "记忆洞察不得发起任何 provider 请求"
        assert audit == [], "无请求即无注入装配，审计不得伪造标记"

    @pytest.mark.asyncio
    async def test_secondary_summarize_never_carries_steer(
        self, wire, audit, enabled_settings
    ):
        """N-4（记忆检索/摘要）：``SecondaryModelRouter._summarize_memory``。"""
        memory_manager = _FakeMemoryManager()
        router = SecondaryModelRouter(memory_manager=memory_manager, llm_client=_cxs_client())
        result = await router._summarize_memory({"memory_id": 1, "max_length": 40})

        assert result.status == "success"
        assert memory_manager.updated, "摘要结果必须回写记忆元数据"
        assert wire.bodies[0]["steer"] is None, "记忆摘要注入了 steer"
        _assert_no_steer_payload(wire, audit)


class TestMemoryArchiveExclusion:
    """N-4（归档）：``AdvancedArchiver._compress_content``。"""

    @pytest.mark.asyncio
    async def test_archiver_compress_never_carries_steer(self, wire, audit, enabled_settings):
        archiver = AdvancedArchiver(
            memory_manager=_FakeMemoryManager(), llm_client=_cxs_client()
        )
        compressed = await archiver._compress_content("一段需要压缩归档的记忆", 1)

        assert compressed == "hi"
        assert wire.bodies[0]["steer"] is None, "记忆归档注入了 steer"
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
        assert wire.bodies[0]["steer"] is None, "情绪分析注入了 steer"
        _assert_no_steer_payload(wire, audit)


# --------------------------------------------------------------------------- #
# 入口 D：打断分类（N-7）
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
        assert wire.bodies[0]["steer"] is None, "打断分类注入了 steer"
        _assert_no_steer_payload(wire, audit)

    @pytest.mark.asyncio
    async def test_independent_decision_llm_has_no_steer_key(self, wire, audit):
        """独立小模型走 Ollama ``/api/generate`` 固定体：连 steer 键都不存在。"""
        from server.services import interrupt_llm

        # 该模块在导入时绑定 get_shared_http_client，需 patch 模块级名字
        shared = wire.client()
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(
                "server.services.interrupt_llm.get_shared_http_client", lambda: shared
            )
            result = await interrupt_llm.call_ollama_decision(
                endpoint="http://ollama.test", model="qwen-small", prompt="判定"
            )

        assert result["decision"] in {"CONTINUE", "IGNORE", "INTERRUPT"}
        assert "steer" not in wire.bodies[0]
        assert audit == [], "Ollama 决策端点不经 client 装配，不得出现注入标记"


# --------------------------------------------------------------------------- #
# 入口 E：弹幕审核（N-8，纯规则，零 provider 请求）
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
# 入口 F：插件上下文（N-10）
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
        assert wire.bodies[0]["steer"] is None, "插件上下文注入了 steer"
        _assert_no_steer_payload(wire, audit)


# --------------------------------------------------------------------------- #
# 清单完整性：spec 的 7 项必须都被覆盖且都在策略台账内
# --------------------------------------------------------------------------- #
class TestClauseCoverage:
    """清单覆盖度自检：少一项即视为 AC-17 未闭合。"""

    def test_spec_clause_is_fully_covered(self):
        """spec「禁止注入清单」的 7 项与台账编号一一对应。"""
        from server.autonomy.core.affect.policy import EXCLUDED_ENTRIES

        assert len(EXCLUDED_ENTRY_CODES) == 7
        assert set(EXCLUDED_ENTRY_CODES) <= set(EXCLUDED_ENTRIES)
        # 台账里的每个编号都必须有人读说明（防止空占位）
        for entry in EXCLUDED_ENTRY_CODES:
            assert EXCLUDED_ENTRIES[entry].strip()
            assert entry in ENTRY_LABELS
