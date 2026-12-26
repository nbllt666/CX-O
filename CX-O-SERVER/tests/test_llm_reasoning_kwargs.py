"""LLM reasoning 通路 + voice_think 语间 CoT 工具单元测试（全程离线）。

覆盖：
1. VLLMClient.chat / stream_chat 请求体：
   - 默认 / reasoning=False 不含 chat_template_kwargs，且与基线 payload 完全相等；
   - reasoning=True 顶层合入 {"chat_template_kwargs": {"enable_thinking": True}}；
   - thinking_field / thinking_param 跟随 voice_assistant.cot 配置。
2. voice_think 工具：
   - master_tools 注册 category="voice"、schema、且 get_tools_for_agent() 零污染；
   - execute_voice_think：消息隔离、reasoning=True 透传、失败/TypeError 回退提示词版 CoT、
     超时、空 question、异常不外抛、结论截断 ≤120 字；
   - tool handler / 注册表调度返回可 json.loads 的字符串。

运行：python -m pytest tests/test_llm_reasoning_kwargs.py -v
"""
import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from server.core.llm.client import VLLMClient


# ================================================================ VLLMClient 请求体
async def _capture_chat_payload(monkeypatch, **chat_kwargs):
    """发起一次 VLLMClient.chat 并捕获实际发送的 JSON 请求体。"""
    captured = {}

    def _handle(request):
        captured["payload"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                "usage": {},
            },
        )

    shared = httpx.AsyncClient(transport=httpx.MockTransport(_handle))
    monkeypatch.setattr("server.core.llm.client.get_shared_http_client", lambda: shared)
    client = VLLMClient(host="http://fake-vllm", model="test-model")
    try:
        await client.chat([{"role": "user", "content": "hi"}], **chat_kwargs)
    finally:
        await shared.aclose()
    return captured["payload"]


async def _capture_stream_payload(monkeypatch, **stream_kwargs):
    """发起一次 VLLMClient.stream_chat 并捕获实际发送的 JSON 请求体。"""
    captured = {}
    lines = [
        "data: " + json.dumps({"choices": [{"delta": {"content": "结论"}, "finish_reason": None}]}),
        "data: [DONE]",
    ]

    def _handle(request):
        captured["payload"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(200, text="\n\n".join(lines))

    shared = httpx.AsyncClient(transport=httpx.MockTransport(_handle))
    monkeypatch.setattr("server.core.llm.client.get_shared_http_client", lambda: shared)
    client = VLLMClient(host="http://fake-vllm", model="test-model")
    try:
        chunks = [
            chunk
            async for chunk in client.stream_chat(
                [{"role": "user", "content": "hi"}], **stream_kwargs
            )
        ]
    finally:
        await shared.aclose()
    return captured["payload"], chunks


@pytest.mark.asyncio
async def test_vllm_chat_default_payload_has_no_thinking_field(monkeypatch):
    """默认调用与显式 reasoning=False 的请求体逐字节等价，且不含 CoT 字段。"""
    baseline = await _capture_chat_payload(monkeypatch)
    explicit_false = await _capture_chat_payload(monkeypatch, reasoning=False)

    assert explicit_false == baseline
    assert set(baseline.keys()) == {"model", "messages", "stream", "temperature", "max_tokens"}
    assert "chat_template_kwargs" not in baseline
    assert "reasoning" not in baseline


@pytest.mark.asyncio
async def test_vllm_chat_reasoning_true_injects_thinking_field(monkeypatch):
    """显式 reasoning=True 时顶层注入 chat_template_kwargs.enable_thinking=True。"""
    payload = await _capture_chat_payload(monkeypatch, reasoning=True)

    assert payload["chat_template_kwargs"] == {"enable_thinking": True}
    # reasoning 只在 VLLMClient 内部消费，不得泄漏进 HTTP JSON
    assert "reasoning" not in payload


@pytest.mark.asyncio
async def test_vllm_chat_reasoning_respects_configured_field(monkeypatch):
    """thinking_field / thinking_param 跟随 voice_assistant.cot 配置。"""
    fake_settings = SimpleNamespace(
        config=SimpleNamespace(
            voice_assistant=SimpleNamespace(
                cot=SimpleNamespace(thinking_field="custom_thinking", thinking_param="enable_cot")
            )
        )
    )
    monkeypatch.setattr("server.config.get_settings", lambda: fake_settings)

    payload = await _capture_chat_payload(monkeypatch, reasoning=True)

    assert payload["custom_thinking"] == {"enable_cot": True}
    assert "chat_template_kwargs" not in payload


@pytest.mark.asyncio
async def test_vllm_stream_chat_reasoning_field(monkeypatch):
    """stream_chat：默认与 reasoning=False 一致，reasoning=True 注入 CoT 字段。"""
    baseline, chunks = await _capture_stream_payload(monkeypatch)
    explicit_false, _ = await _capture_stream_payload(monkeypatch, reasoning=False)
    with_reasoning, _ = await _capture_stream_payload(monkeypatch, reasoning=True)

    assert explicit_false == baseline
    assert "chat_template_kwargs" not in baseline
    assert "reasoning" not in baseline
    assert with_reasoning["chat_template_kwargs"] == {"enable_thinking": True}
    assert "reasoning" not in with_reasoning
    assert "结论" in chunks


# ================================================================ voice_think 替身
class FakeResponse:
    """最小 LLMResponse 替身。"""

    def __init__(self, content="", error=None, thinking=None):
        self.content = content
        self.error = error
        self.thinking = thinking


class RecordingLLM:
    """记录 chat 调用参数与 messages 的假 LLM；支持预设响应序列 / 抛异常 / 延迟。"""

    def __init__(self, responses=None, exc=None, delay=0.0):
        self.calls = []
        self._responses = list(responses or [])
        self._exc = exc
        self._delay = delay

    async def chat(self, messages, stream=False, **kwargs):
        # 记录时保存调用实参引用，供断言隔离性/透传参数
        self.calls.append({"messages": messages, "stream": stream, "kwargs": kwargs})
        if self._delay:
            await asyncio.sleep(self._delay)
        if self._exc:
            raise self._exc
        if self._responses:
            return self._responses.pop(0)
        return FakeResponse(content="默认结论")


class StrictNoReasoningLLM:
    """不接受 reasoning 形参的假 LLM：验证 TypeError 回退提示词版 CoT。"""

    def __init__(self, answer="提示词版结论"):
        self.calls = []
        self._answer = answer

    async def chat(self, messages, stream=False, max_tokens=None):
        self.calls.append({"messages": messages, "stream": stream, "max_tokens": max_tokens})
        return FakeResponse(content=self._answer)


def _fake_cot(**overrides):
    """构造 voice_assistant.cot 配置替身（dict 形态同样被 _cfg 支持）。"""
    base = {
        "enabled": True,
        "tool_name": "voice_think",
        "endpoint": "",
        "model": "",
        "timeout_ms": 4000,
        "max_tokens": 128,
        "max_concurrent": 1,
        "thinking_field": "chat_template_kwargs",
        "thinking_param": "enable_thinking",
    }
    base.update(overrides)
    return SimpleNamespace(**base)


# ================================================================ 注册表 / 零污染
def test_master_tools_registers_voice_think_with_voice_category():
    """master_tools 注册 voice_think：category="voice"、schema 完整。"""
    from server.core.tools import master_tools, tool_registry

    master_tools.register_master_tools()
    tool = tool_registry.get_tool("voice_think")

    assert tool is not None
    assert tool.enabled is True
    assert tool.category == "voice"
    assert "voice" in (tool.tags or [])
    assert "cot" in (tool.tags or [])
    params = tool.parameters
    assert params["type"] == "object"
    assert "question" in params["properties"]
    assert "style" in params["properties"]
    assert params["properties"]["style"]["enum"] == ["brief", "deep"]
    assert params["required"] == ["question"]
    fn = tool.to_openai_function()
    assert fn["function"]["name"] == "voice_think"
    assert "内部思考" in fn["function"]["description"]


def test_get_tools_for_agent_excludes_voice_think(monkeypatch):
    """category="voice" 不属于 main_tool_names / cxfc 白名单 → get_tools_for_agent 零污染。"""
    from server.core.tools import builtin as builtin_mod
    from server.core.tools import master_tools
    from server.chat_helpers import get_tools_for_agent

    master_tools.register_master_tools()
    monkeypatch.setattr(builtin_mod, "get_builtin_tools", lambda: [])

    tools = get_tools_for_agent()
    names = {
        t.get("name") or t.get("function", {}).get("name")
        for t in tools
    }
    assert "voice_think" not in names


# ================================================================ execute_voice_think
@pytest.mark.asyncio
async def test_execute_voice_think_isolates_history_and_passes_reasoning():
    """假 llm 收到 reasoning=True 与隔离 messages；原 history 未被修改。"""
    import server.services.voice_think as vt

    history = [
        {"role": "user", "content": "旧问题1"},
        {"role": "assistant", "content": "旧回答1"},
        {"role": "system", "content": "不应注入的系统消息"},
        {"role": "user", "content": "旧问题2"},
        {"role": "assistant", "content": "旧回答2"},
    ]
    snapshot = [dict(m) for m in history]
    fake = RecordingLLM(responses=[FakeResponse(content="长" * 200)])

    result = await vt.execute_voice_think(
        "明天适合做什么？",
        "deep",
        history=history,
        current_user_text="你好呀",
        llm=fake,
        config=_fake_cot(max_tokens=64),
    )

    assert result["ok"] is True
    assert isinstance(result["elapsed_ms"], int)
    # 结论按字符截断到 ≤120 字
    assert len(result["answer"]) == vt.MAX_ANSWER_CHARS == 120

    # 原 history 未被就地修改（隔离）
    assert history == snapshot
    # 仅一次调用，且首轮带 reasoning=True / max_tokens
    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert call["kwargs"].get("reasoning") is True
    assert call["kwargs"].get("max_tokens") == 64
    assert call["stream"] is False

    messages = call["messages"]
    # system + 最近 4 条 user/assistant（过滤 system）+ user
    assert [m["role"] for m in messages] == [
        "system", "user", "assistant", "user", "assistant", "user"
    ]
    assert "逐步推理" in messages[0]["content"]
    assert "不超过 120 字" in messages[0]["content"]
    assert messages[1] == {"role": "user", "content": "旧问题1"}
    assert messages[4] == {"role": "assistant", "content": "旧回答2"}
    # 消息对象是独立副本而非 history 元素引用
    assert messages[1] is not history[0]
    # user 消息包含当前用户文本与待思考问题
    assert "你好呀" in messages[-1]["content"]
    assert "明天适合做什么？" in messages[-1]["content"]
    # 不写回：history 条数不变
    assert len(history) == len(snapshot)


@pytest.mark.asyncio
async def test_execute_voice_think_falls_back_to_prompt_cot_on_error():
    """首轮 reasoning=True 返回 error → 回退提示词版 CoT 仅重试一次（无 reasoning）。"""
    import server.services.voice_think as vt

    fake = RecordingLLM(
        responses=[
            FakeResponse(content="", error="HTTP 400"),
            FakeResponse(content="回退后的结论"),
        ]
    )

    result = await vt.execute_voice_think(
        "问题", "brief", llm=fake, config=_fake_cot()
    )

    assert result["ok"] is True
    assert result["answer"] == "回退后的结论"
    assert len(fake.calls) == 2

    first, second = fake.calls
    assert first["kwargs"].get("reasoning") is True
    assert "reasoning" not in second["kwargs"]
    # 回退轮 system 追加了提示词版 CoT 指令
    fallback_system = second["messages"][0]["content"]
    assert "逐步推理" in fallback_system
    assert vt._FALLBACK_COT_HINT in fallback_system
    # 首轮 system 不含回退提示词（确认回退只在第二轮发生）
    assert vt._FALLBACK_COT_HINT not in first["messages"][0]["content"]


@pytest.mark.asyncio
async def test_execute_voice_think_falls_back_on_reasoning_typeerror():
    """假 llm 不接受 reasoning 形参 → TypeError 触发提示词版 CoT 回退。"""
    import server.services.voice_think as vt

    fake = StrictNoReasoningLLM(answer="严格客户端结论")

    result = await vt.execute_voice_think(
        "问题", "brief", llm=fake, config=_fake_cot(max_tokens=32)
    )

    assert result["ok"] is True
    assert result["answer"] == "严格客户端结论"
    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert "reasoning" not in call
    assert call["max_tokens"] == 32
    assert vt._FALLBACK_COT_HINT in call["messages"][0]["content"]


@pytest.mark.asyncio
async def test_execute_voice_think_timeout_returns_timeout(monkeypatch):
    """假 llm 睡眠超过 monkeypatch 后的 timeout_ms → timeout，不挂死。"""
    import server.services.voice_think as vt

    cot = _fake_cot(timeout_ms=30, max_tokens=32, max_concurrent=1)
    fake_settings = SimpleNamespace(
        config=SimpleNamespace(voice_assistant=SimpleNamespace(cot=cot))
    )
    monkeypatch.setattr("server.config.get_settings", lambda: fake_settings)

    fake = RecordingLLM(responses=[FakeResponse(content="永远不会返回")], delay=1.0)
    result = await asyncio.wait_for(
        vt.execute_voice_think("慢问题", llm=fake), timeout=2.0
    )

    assert result["ok"] is False
    assert result["error"] == "timeout"
    assert isinstance(result["elapsed_ms"], int)


@pytest.mark.asyncio
async def test_execute_voice_think_invalid_question_no_llm_call():
    """空 question → invalid_question，且不触发任何 LLM 调用。"""
    import server.services.voice_think as vt

    fake = RecordingLLM()
    result = await vt.execute_voice_think("   ", llm=fake, config=_fake_cot())

    assert result == {"ok": False, "error": "invalid_question", "elapsed_ms": 0}
    assert fake.calls == []


@pytest.mark.asyncio
async def test_execute_voice_think_llm_exception_returns_unavailable():
    """假 llm 两次都抛异常 → unavailable，异常不外抛。"""
    import server.services.voice_think as vt

    fake = RecordingLLM(exc=RuntimeError("boom"))
    result = await vt.execute_voice_think("问题", llm=fake, config=_fake_cot())

    assert result["ok"] is False
    assert result["error"] == "unavailable"
    assert isinstance(result["elapsed_ms"], int)
    # 首轮原生 + 一次提示词版回退，共两次
    assert len(fake.calls) == 2
    assert fake.calls[0]["kwargs"].get("reasoning") is True
    assert "reasoning" not in fake.calls[1]["kwargs"]


@pytest.mark.asyncio
async def test_execute_voice_think_empty_content_returns_empty():
    """两轮均返回空内容 → empty。"""
    import server.services.voice_think as vt

    fake = RecordingLLM(
        responses=[FakeResponse(content="  "), FakeResponse(content="")]
    )
    result = await vt.execute_voice_think("问题", llm=fake, config=_fake_cot())

    assert result["ok"] is False
    assert result["error"] == "empty"
    assert len(fake.calls) == 2


@pytest.mark.asyncio
async def test_execute_voice_think_style_normalization():
    """未知 style 回落 brief。"""
    import server.services.voice_think as vt

    fake = RecordingLLM(responses=[FakeResponse(content="结论")])
    await vt.execute_voice_think("问题", "verbose", llm=fake, config=_fake_cot())

    system_content = fake.calls[0]["messages"][0]["content"]
    assert "style=brief" in system_content
    assert "当前 style=brief" in system_content


# ================================================================ handler / 注册表调度
@pytest.mark.asyncio
async def test_voice_think_handler_returns_json_string(monkeypatch):
    """handler 返回可 json.loads 的 JSON 字符串，并把 question/style 传给执行层。"""
    import server.services.voice_think as vt
    import server.services.agent_interrupt_user as aiu
    import server.services.voice_context as vctx

    captured = {}

    async def _fake_execute(question, style="brief", **kwargs):
        captured.update({"question": question, "style": style, **kwargs})
        return {"ok": True, "answer": "简短结论", "elapsed_ms": 3}

    monkeypatch.setattr(vt, "execute_voice_think", _fake_execute)
    monkeypatch.setattr(vctx, "get_active_client_id", lambda: None)
    monkeypatch.setattr(
        aiu, "get_agent_interrupt_module", lambda client_id=None: SimpleNamespace(user_current_text="")
    )

    raw = await vt.voice_think_tool_handler(question="怎么选？", style="deep")
    assert isinstance(raw, str)
    payload = json.loads(raw)
    assert payload == {"ok": True, "answer": "简短结论", "elapsed_ms": 3}
    assert captured["question"] == "怎么选？"
    assert captured["style"] == "deep"
    assert captured["history"] == []

    # 同时兼容 dict 入参形态
    raw_dict = await vt.voice_think_tool_handler({"question": "问2", "style": "brief"})
    assert json.loads(raw_dict)["ok"] is True
    assert captured["question"] == "问2"
    assert captured["style"] == "brief"


@pytest.mark.asyncio
async def test_voice_think_registry_dispatch_async(monkeypatch):
    """经 tool_registry.call_tool_async 按名称调度 voice_think，结果内含 JSON 字符串。"""
    import server.services.voice_think as vt
    import server.services.agent_interrupt_user as aiu
    import server.services.voice_context as vctx
    from server.core.tools import master_tools, tool_registry

    master_tools.register_master_tools()

    async def _fake_execute(question, style="brief", **kwargs):
        return {"ok": True, "answer": f"{question}|{style}", "elapsed_ms": 1}

    monkeypatch.setattr(vt, "execute_voice_think", _fake_execute)
    monkeypatch.setattr(vctx, "get_active_client_id", lambda: None)
    monkeypatch.setattr(
        aiu, "get_agent_interrupt_module", lambda client_id=None: SimpleNamespace(user_current_text="")
    )

    result = await tool_registry.call_tool_async(
        "voice_think", {"question": "q1", "style": "brief"}
    )
    assert result["success"] is True
    payload = json.loads(result["result"])
    assert payload["answer"] == "q1|brief"
