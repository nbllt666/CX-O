"""voice_think 独立 endpoint 真实回环 HTTP 集成测试（纯离线，仅 127.0.0.1）。

在测试内启动真实本地 HTTP 桩服务（ThreadingHTTPServer 绑定 127.0.0.1 随机空闲端口），
实现 OpenAI 兼容聊天补全接口（同时接受 /v1/chat/completions 与 /chat/completions），
通过 monkeypatch server.config.get_settings 让 voice_assistant.cot 指向该桩服务，
驱动 execute_voice_think 真实经由 VLLMClient 发出本机回环 HTTP 请求。

覆盖：
a. 独立端点成功路径：请求体 model / messages（隔离历史副本 + 当前文本 + 问题）、
   reasoning=True 首轮注入 chat_template_kwargs.enable_thinking、返回 {ok, answer, elapsed_ms}；
b. CoT 参数不支持回退：桩对带 chat_template_kwargs 的请求返回 400 → 自动仅重试一次，
   第二轮无 CoT 字段且 system 追加提示词版 CoT 指令，请求总数=2；
c. 超时降级：桩 sleep 超过 timeout_ms → {ok: False, error: "timeout"}，不抛异常；
d. 上游 500 / 非法 JSON / 空内容 → ok=False（empty/unavailable），不外抛；
e. contextvar 带图路径与独立 endpoint 组合：最终 user content 为 image-first 数组。

运行：python -m pytest tests/test_voice_think_endpoint_integration.py -q
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from server.config import VoiceCotConfig
from server.services.voice_context import (
    get_active_round_frame,
    reset_active_round_frame,
    set_active_round_frame,
)
from server.services.voice_think import _FALLBACK_COT_HINT, execute_voice_think

# 桩服务的合法聊天补全路径（VLLMClient 实际请求 /v1/chat/completions）
_CHAT_PATHS = ("/v1/chat/completions", "/chat/completions")

# 模块级共享事件循环：复用同一 loop 绑定的共享 HTTP 客户端，避免每个用例重复
# 承担首次构造开销（Windows 上 httpx/SSL 上下文首次构造耗时数秒）
pytestmark = pytest.mark.asyncio(loop_scope="module")


def _completion(content):
    """构造 OpenAI 兼容聊天补全响应体。"""
    return {
        "choices": [
            {"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}
        ],
        "usage": {},
    }


class _StubState:
    """桩服务行为开关与请求记录（线程安全写入，读侧返回副本）。"""

    def __init__(self):
        self.requests = []
        self.lock = threading.Lock()
        self.mode = "ok"
        self.content = "明天多云转晴，出门带伞。"
        self.delay = 0.0

    def record(self, path, body):
        """记录一次请求的路径与 JSON 体。"""
        with self.lock:
            self.requests.append({"path": path, "body": body})

    def bodies(self):
        """返回按到达顺序排列的请求体列表。"""
        with self.lock:
            return [dict(r["body"]) for r in self.requests]


class _StubHandler(BaseHTTPRequestHandler):
    """最小 OpenAI 兼容桩：按 state.mode 返回成功 / 400 / 500 / 非法 JSON / 空内容。"""

    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # noqa: A003 - 静默桩服务访问日志
        """静默访问日志，避免污染 pytest 输出。"""
        return

    def _write_raw(self, status, raw):
        """写出原始响应字节；客户端已超时断开时吞掉写错误。"""
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        except OSError:
            return

    def _send_json(self, status, payload):
        """序列化并写出 JSON 响应。"""
        self._write_raw(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"))

    def do_POST(self):  # noqa: N802 - BaseHTTPRequestHandler 约定
        """接收聊天补全请求并按 state 行为应答。"""
        state = self.server.state
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError:
            body = {"_raw": raw.decode("utf-8", errors="replace")}
        state.record(self.path, body)
        if self.path not in _CHAT_PATHS:
            self._send_json(404, {"error": "not found"})
            return
        if state.delay:
            time.sleep(state.delay)
        mode = state.mode
        if mode == "ok":
            self._send_json(200, _completion(state.content))
        elif mode == "reject_thinking":
            # 模拟后端不支持 chat_template_kwargs：带该字段即 400
            if "chat_template_kwargs" in body:
                self._send_json(400, {"error": "chat_template_kwargs not supported"})
            else:
                self._send_json(200, _completion(state.content))
        elif mode == "http_500":
            self._send_json(500, {"error": "internal server error"})
        elif mode == "invalid_json":
            self._write_raw(200, b"not-a-json{{{")
        elif mode == "empty":
            self._send_json(200, _completion(""))
        else:
            self._send_json(500, {"error": f"unknown mode {mode}"})


class _StubServer(ThreadingHTTPServer):
    """线程化本地桩服务：守护线程 + 吞掉客户端断开导致的 handle_error 噪声。"""

    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address):
        """客户端超时取消连接等场景不输出堆栈，保持测试输出干净。"""
        return


@pytest.fixture()
def stub_endpoint():
    """启动绑定 127.0.0.1 随机空闲端口的桩服务，测试结束后彻底关闭。"""
    state = _StubState()
    server = _StubServer(("127.0.0.1", 0), _StubHandler)
    server.state = state
    port = server.server_address[1]
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    try:
        yield SimpleNamespace(base_url=f"http://127.0.0.1:{port}", state=state)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _patch_cot_settings(monkeypatch, **cot_kwargs):
    """monkeypatch server.config.get_settings，使 voice_assistant.cot 指向桩服务。"""
    cot = VoiceCotConfig(**cot_kwargs)
    fake_settings = SimpleNamespace(
        config=SimpleNamespace(voice_assistant=SimpleNamespace(cot=cot))
    )
    monkeypatch.setattr("server.config.get_settings", lambda: fake_settings)
    return cot


def _warm_shared_http_client():
    """预热共享 HTTP 客户端：剥离首次构造耗时，避免污染 timeout_ms 相关断言。"""
    from server.core.utils import get_shared_http_client

    get_shared_http_client()


def _endpoint_cot(monkeypatch, base_url, **overrides):
    """构造指向桩服务的 cot 配置并完成 settings monkeypatch。"""
    kwargs = {
        "enabled": True,
        "endpoint": base_url,
        "model": "stub-model",
        "timeout_ms": 3000,
        "max_tokens": 64,
    }
    kwargs.update(overrides)
    return _patch_cot_settings(monkeypatch, **kwargs)


async def test_real_loopback_http_success(monkeypatch, stub_endpoint):
    """a. 独立 endpoint 成功路径：真实发出回环 HTTP 请求并返回结论。"""
    state = stub_endpoint.state
    _warm_shared_http_client()
    cot = _endpoint_cot(monkeypatch, stub_endpoint.base_url)
    assert cot.model == "stub-model"

    history = [
        {"role": "user", "content": "旧问题1"},
        {"role": "assistant", "content": "旧回答1"},
        {"role": "user", "content": "旧问题2"},
        {"role": "assistant", "content": "旧回答2"},
        {"role": "user", "content": "旧问题3"},
        {"role": "assistant", "content": "旧回答3"},
    ]
    snapshot = [dict(m) for m in history]

    result = await execute_voice_think(
        "明天天气如何",
        "brief",
        history=history,
        current_user_text="明天天气如何",
    )

    assert result["ok"] is True
    assert result["answer"] == state.content
    assert len(result["answer"]) <= 120
    assert isinstance(result["elapsed_ms"], int)

    # 桩服务实际收到一次本机回环 HTTP 请求（VLLMClient 的 /v1/chat/completions）
    assert len(state.requests) == 1
    req = state.requests[0]
    assert req["path"] == "/v1/chat/completions"
    body = req["body"]
    assert body["model"] == "stub-model"
    assert body["max_tokens"] == 64
    assert body["stream"] is False
    # reasoning=True 首轮注入原生 CoT 顶层字段
    assert body["chat_template_kwargs"] == {"enable_thinking": True}
    assert "reasoning" not in body

    messages = body["messages"]
    assert [m["role"] for m in messages] == [
        "system", "user", "assistant", "user", "assistant", "user"
    ]
    assert "逐步推理" in messages[0]["content"]
    # 最近 2 轮历史（隔离副本，过滤 system）
    assert messages[1] == {"role": "user", "content": "旧问题2"}
    assert messages[2] == {"role": "assistant", "content": "旧回答2"}
    assert messages[3] == {"role": "user", "content": "旧问题3"}
    assert messages[4] == {"role": "assistant", "content": "旧回答3"}
    # 当前用户文本 + 问题拼入最终 user 消息
    assert "当前用户说：明天天气如何" in messages[-1]["content"]
    assert "需要思考的问题：明天天气如何" in messages[-1]["content"]
    # 历史隔离：原 history 未被修改
    assert history == snapshot


async def test_cot_unsupported_falls_back_to_prompt_cot(monkeypatch, stub_endpoint):
    """b. 后端对 chat_template_kwargs 返回 400 → 自动仅重试一次提示词版 CoT。"""
    state = stub_endpoint.state
    _warm_shared_http_client()
    state.mode = "reject_thinking"
    state.content = "提示词版回退结论"
    _endpoint_cot(monkeypatch, stub_endpoint.base_url)

    result = await execute_voice_think("明天天气如何", "brief")

    assert result["ok"] is True
    assert result["answer"] == "提示词版回退结论"
    assert len(state.requests) == 2
    first, second = state.bodies()
    assert first["chat_template_kwargs"] == {"enable_thinking": True}
    assert "chat_template_kwargs" not in second
    assert "reasoning" not in second
    assert _FALLBACK_COT_HINT not in first["messages"][0]["content"]
    assert _FALLBACK_COT_HINT in second["messages"][0]["content"]
    assert "逐步推理" in second["messages"][0]["content"]


async def test_timeout_degrades_without_raising(monkeypatch, stub_endpoint):
    """c. 桩 sleep 超 timeout_ms → {ok: False, error: "timeout"}，不抛异常。"""
    state = stub_endpoint.state
    _warm_shared_http_client()
    state.delay = 1.0
    _endpoint_cot(monkeypatch, stub_endpoint.base_url, timeout_ms=300)

    start = time.monotonic()
    result = await asyncio.wait_for(execute_voice_think("慢问题", "brief"), timeout=3.0)
    elapsed = time.monotonic() - start

    assert result["ok"] is False
    assert result["error"] == "timeout"
    assert isinstance(result["elapsed_ms"], int)
    # 在 timeout_ms 附近返回，远小于桩 sleep 与回退重试的累计耗时
    assert elapsed < 1.0


@pytest.mark.parametrize("mode", ["http_500", "invalid_json", "empty"])
async def test_upstream_failures_degrade_without_raising(
    monkeypatch, stub_endpoint, mode
):
    """d. 500 / 非法 JSON / 空内容 → ok=False（empty/unavailable），不外抛。"""
    state = stub_endpoint.state
    _warm_shared_http_client()
    state.mode = mode
    _endpoint_cot(monkeypatch, stub_endpoint.base_url)

    result = await execute_voice_think("问题", "brief")

    assert result["ok"] is False
    assert result["error"] in {"unavailable", "empty"}
    assert isinstance(result["elapsed_ms"], int)
    # 首轮原生 CoT 失败后仅回退一次，总请求数固定为 2
    assert len(state.requests) == 2


async def test_endpoint_with_active_round_frame_image_first(monkeypatch, stub_endpoint):
    """e. contextvar 带图 + 独立 endpoint：最终 user content 为 image-first 数组。"""
    state = stub_endpoint.state
    _warm_shared_http_client()
    _endpoint_cot(monkeypatch, stub_endpoint.base_url)
    data_url = "data:image/jpeg;base64,QUJD"

    assert get_active_round_frame() is None
    token = set_active_round_frame(data_url)
    try:
        result = await execute_voice_think("下一步怎么办", "brief")
    finally:
        reset_active_round_frame(token)

    assert result["ok"] is True
    assert get_active_round_frame() is None
    assert len(state.requests) == 1
    content = state.bodies()[0]["messages"][-1]["content"]
    assert isinstance(content, list)
    assert content[0] == {"type": "image_url", "image_url": {"url": data_url}}
    assert content[-1]["type"] == "text"
    assert "下一步怎么办" in content[-1]["text"]
