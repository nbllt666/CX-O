"""LLM 客户端抽象与 HTTP 实现。

定义统一的 LLMClient 抽象基类、OpenAI 兼容 HTTP 客户端及请求/响应数据
结构，供聊天管线与各类服务调用模型，通过 get_shared_http_client 复用连接池
以避免逐请求建连。
"""
import json
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional

import httpx

from server.core.logging_config import get_contextual_logger
from server.core.utils import get_shared_http_client
# 语音链路延迟采集（spec Task 4）：纯标准库模块，顶层导入无循环依赖风险；
# record_current 内部吞异常，埋点零阻断流式热路径
from server.core.metrics.voice_latency import get_voice_latency_tracker

logger = get_contextual_logger(__name__)


class LLMError(Exception):
    """LLM调用基础错误"""

    def __init__(self, message: str, status_code: int = None, response_text: str = None):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.response_text = response_text

    def __str__(self):
        if self.status_code:
            return f"[HTTP {self.status_code}] {self.message}"
        return self.message


@dataclass
class LLMResponse:
    """LLM 调用结果数据类：封装响应内容、结束原因、用量与错误信息。"""

    content: str
    finish_reason: str
    usage: Dict = None
    error: str = None
    error_details: Dict = field(default_factory=dict)
    tool_calls: List[Dict] = field(default_factory=list)
    thinking: Optional[str] = None


def raise_for_llm_error(response) -> None:
    """模型失败时拒绝成功响应，防止调用方落库空回复或报告成功。"""
    if getattr(response, "error", None) or getattr(response, "finish_reason", None) == "error":
        raise LLMError("模型请求失败，请稍后重试")


class _ToolCallAccumulator:
    """按 index 聚合 OpenAI 工具增量，完整校验后才交给工具执行器。"""

    def __init__(self):
        self.calls = {}

    def add(self, deltas):
        for delta in deltas:
            index = delta.get("index")
            if index is None:
                # 缺省 index 不得并入 0 号桶：并行工具调用会因此合并成一条并污染 id。
                # 自行分配一个在现有桶之后递增的空闲 index，保持各自独立。
                index = max(self.calls) + 1 if self.calls else 0
                call = {
                    "id": "", "type": "function", "function": {"name": "", "arguments": ""}
                }
                self.calls[index] = call
            else:
                call = self.calls.setdefault(index, {
                    "id": "", "type": "function", "function": {"name": "", "arguments": ""}
                })
            # id 是完整标识而非增量片段：仅在为空时赋值，避免拼成重复串
            if delta.get("id") and not call["id"]:
                call["id"] = delta["id"]
            function = delta.get("function") or {}
            name = function.get("name")
            if name:
                # name 按增量拼接；已有同名前缀说明是重复下发，不重复追加
                if not call["function"]["name"].startswith(name):
                    call["function"]["name"] += name
            arguments = function.get("arguments")
            if arguments is not None:
                call["function"]["arguments"] += arguments

    def complete(self, finished):
        if not self.calls:
            return []
        if not finished:
            raise LLMError("工具调用流未完整结束")
        calls = [self.calls[index] for index in sorted(self.calls)]
        for call in calls:
            function = call["function"]
            if not function["name"] or not call["id"]:
                raise LLMError("工具调用缺少名称或标识")
            try:
                arguments = json.loads(function["arguments"])
            except (TypeError, ValueError) as exc:
                raise LLMError("工具调用参数不完整") from exc
            if not isinstance(arguments, dict):
                raise LLMError("工具调用参数必须是对象")
        return calls


# ====================================================================== 动机 v2 传输层
# 顶层额外字段严格 allowlist：未列名键一律丢弃，不进入 HTTP 体（INV-T4）。
# 当前唯一合法键是 `steer`（CX-S provider 的 `/v1/chat/completions` 要求每轮显式下发）。
EXTRA_REQUEST_FIELD_ALLOWLIST = frozenset({"steer"})

# 与 CX-S `cx_steer/adapter.py::FORBIDDEN_STEER_FIELDS` 逐字对齐的系数类字段：
# 出现即被 CX-S 判 400，因此客户端先拦（INV-T5），降级 `steer=null` 而非把 400 送给用户。
STEER_FORBIDDEN_INNER_FIELDS = frozenset(
    {
        "alpha_norm",
        "g_raw",
        "alpha_abs",
        "g",
        "kappa",
        "coeff_override",
        "mode",
        "k_add",
        "opposite",
        "opposite_id",
    }
)


@dataclass
class ExtraFieldAssembly:
    """一次请求的额外顶层字段装配结果（供调用方审计/断言）。"""

    fields: Dict[str, Any] = field(default_factory=dict)
    dropped: List[str] = field(default_factory=list)
    steer_sent: bool = False
    steer_unsupported: bool = False
    forbidden: List[str] = field(default_factory=list)
    #: 本次请求体**未携带任何 steer 载荷**（显式 `null` 或整键缺失）。
    #:
    #: 只陈述传输层事实，不判定原因：排除入口（memory/summary/插件上下文等）、
    #: ``shadow``/``observe``/``off`` 档位、仲裁未出站、非 CX-S provider 均会置真。
    #: 供排除清单用例与审计取证断言"该请求没有注入"。
    injection_excluded: bool = False


def _find_forbidden_steer_fields(value: Any, *, where: str = "steer") -> List[str]:
    """递归查找 `steer` 内（顶层 / `layers[]` / `dirs[]`）的系数类字段。"""
    found: List[str] = []
    if isinstance(value, Mapping):
        for key, inner in value.items():
            if key in STEER_FORBIDDEN_INNER_FIELDS:
                found.append(f"{where}.{key}")
            found.extend(_find_forbidden_steer_fields(inner, where=f"{where}.{key}"))
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            found.extend(_find_forbidden_steer_fields(item, where=f"{where}[{index}]"))
    return found


def assemble_extra_request_fields(
    extra_request_fields: Optional[Mapping[str, Any]], *, supports_steer: bool
) -> ExtraFieldAssembly:
    """按 allowlist 装配请求体额外顶层字段（纯函数，唯一口径）。

    Args:
        extra_request_fields: 调用方下发的候选字段（当前只认 `steer`）。
        supports_steer: 当前 client 是否为 CX-S provider。

    Returns:
        :class:`ExtraFieldAssembly`：`fields` 直接合入 HTTP 体。

    Notes:
        * `supports_steer=True`：**无条件**写 `fields["steer"]`，缺省即 `None`——
          CX-S 侧顶层缺 `steer` 即 400（`steer: null` ≡ `{"enabled": false}`），
          "不注入"必须显式 `null`，不能用"缺省"表达。
        * `supports_steer=False`：一律剥离，并以 `steer_unsupported` 标记该事实；
          请求体保持与既有实现逐字节一致（不得因此失败）。
        * allowlist 之外的键无论 provider 一律丢弃并记入 `dropped`。
        * `injection_excluded` 只描述"该请求体没有 steer 载荷"，不判定原因。
    """
    assembly = ExtraFieldAssembly()
    extra = dict(extra_request_fields or {})

    if supports_steer:
        steer = extra.get("steer")
        forbidden = _find_forbidden_steer_fields(steer) if steer is not None else []
        if forbidden:
            assembly.forbidden = forbidden
            steer = None
        assembly.fields["steer"] = dict(steer) if isinstance(steer, Mapping) else None
        assembly.steer_sent = True
        assembly.dropped = [key for key in extra if key != "steer"]
        assembly.injection_excluded = assembly.fields["steer"] is None
        return assembly

    for key in extra:
        if key in EXTRA_REQUEST_FIELD_ALLOWLIST:
            assembly.steer_unsupported = True
        assembly.dropped.append(key)
    assembly.injection_excluded = True
    return assembly


# 显式 reasoning=True 时的 thinking 顶层字段默认值（与 VoiceCotConfig 默认对齐）。
_DEFAULT_THINKING_FIELD = "chat_template_kwargs"
_DEFAULT_THINKING_PARAM = "enable_thinking"


def resolve_reasoning_fields() -> Dict[str, Any]:
    """按 voice_assistant.cot 配置构造开启原生 CoT 的顶层字段。

    仅在调用方显式传 ``reasoning=True`` 时由 VLLMClient 合入请求体；
    ``reasoning=False``（默认）不注入任何额外字段，保证既有请求体逐字节不变，
    且不扩展 ``EXTRA_REQUEST_FIELD_ALLOWLIST``（INV-T4 不受影响）。
    """
    field = _DEFAULT_THINKING_FIELD
    param = _DEFAULT_THINKING_PARAM
    try:
        from server.config import get_settings

        cot = get_settings().config.voice_assistant.cot
        field = str(getattr(cot, "thinking_field", "") or _DEFAULT_THINKING_FIELD)
        param = str(getattr(cot, "thinking_param", "") or _DEFAULT_THINKING_PARAM)
    except Exception:
        # 配置不可用（独立导入/测试替身）时回退默认字段
        pass
    return {field: {param: True}}


class LLMClient(ABC):
    """LLM 客户端抽象基类：定义聊天、流式聊天、模型名、可用性与嵌入的统一接口。"""

    #: 是否支持动机 v2 的顶层 `steer` 字段（只有 CX-S provider 为 True）。
    supports_steer: bool = False

    def _apply_extra_request_fields(
        self, body: Dict[str, Any], kwargs: Mapping[str, Any]
    ) -> ExtraFieldAssembly:
        """把 allowlist 内的额外顶层字段合入请求体（`steer` 只能按调用传参）。

        `steer` **不得**挂在 client 实例上：`LLMFactory` 缓存 + `ModelRouter` 单例
        共享同一实例，实例级缓存会造成跨请求污染（INV-T3）。
        """
        assembly = assemble_extra_request_fields(
            kwargs.get("extra_request_fields"), supports_steer=self.supports_steer
        )
        if assembly.fields:
            body.update(assembly.fields)
        if assembly.forbidden:
            logger.warning(
                "[steer_forbidden_dropped] provider=%s model=%s fields=%s",
                type(self).__name__,
                getattr(self, "model", "-"),
                assembly.forbidden,
            )
        if assembly.injection_excluded and self.supports_steer:
            # CX-S provider 的"不注入"以显式 `steer=null` 出站：该行是可审计事实，
            # 用于排除清单（summary/memory/记忆二级/打断/插件上下文等）逐项取证。
            logger.info(
                "[injection_excluded] provider=%s model=%s steer_sent=%s reason=%s",
                type(self).__name__,
                getattr(self, "model", "-"),
                assembly.steer_sent,
                "forbidden_field_dropped" if assembly.forbidden else "steer_null",
            )
        if assembly.steer_unsupported and not getattr(
            self, "_steer_unsupported_reported", False
        ):
            # 同实例去重：避免每轮刷屏；该事实同时由 `supports_steer=False` 表达
            self._steer_unsupported_reported = True
            logger.info(
                "[steer_unsupported] provider=%s model=%s dropped=%s",
                type(self).__name__,
                getattr(self, "model", "-"),
                assembly.dropped,
            )
        return assembly

    @abstractmethod
    async def chat(
        self, messages: List[Dict], stream: bool = False, *, reasoning: bool = False, **kwargs
    ) -> LLMResponse:
        """发送聊天请求并返回响应。

        Args:
            reasoning: 显式为 True 时请求开启原生 CoT（仅支持的 provider 消费），默认 False 不改变请求体。
        """
        pass

    @abstractmethod
    async def stream_chat(self, messages: List[Dict], *, reasoning: bool = False, **kwargs):
        """流式聊天：逐块产出内容。

        Args:
            reasoning: 显式为 True 时请求开启原生 CoT（仅支持的 provider 消费），默认 False 不改变请求体。
        """
        pass

    @property
    @abstractmethod
    def model_name(self) -> str:
        """返回当前模型的标识名称。"""
        pass

    @abstractmethod
    async def is_available(self) -> bool:
        """检查模型是否可用

        Returns:
            是否可用
        """

    @abstractmethod
    async def get_embedding(self, text: str) -> Optional[List[float]]:
        """获取文本的向量嵌入

        Args:
            text: 输入文本

        Returns:
            向量列表或None
        """


class OllamaClient(LLMClient):
    """Ollama 客户端：通过 Ollama HTTP API 实现聊天、流式聊天与嵌入。"""

    def __init__(
        self,
        host: str = "http://localhost:11434",
        model: str = "llama3.2",
        temperature: float = 0.7,
        max_tokens: int = 4096,
        dimension: int = 768,
        api_key: str = None,
        top_p: Optional[float] = None,
    ):
        """初始化 Ollama 客户端，保存服务地址与模型参数。"""
        self.host = host.rstrip("/")
        self.model = model
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.dimension = dimension
        self.api_key = api_key
        # 核采样参数：None 表示不启用，请求体中不注入
        self.top_p = top_p

    def _validate_messages(self, messages: List[Dict]) -> None:
        """验证消息格式"""
        if not messages:
            raise ValueError("消息列表不能为空")

        for i, msg in enumerate(messages):
            if not isinstance(msg, dict):
                raise ValueError(f"消息 {i} 必须是字典类型")
            if "role" not in msg:
                raise ValueError(f"消息 {i} 缺少 'role' 字段")
            if "content" not in msg:
                raise ValueError(f"消息 {i} 缺少 'content' 字段")
            if msg["role"] not in ["system", "user", "assistant", "tool"]:
                raise ValueError(f"消息 {i} 的 role 必须是 'system', 'user', 'assistant' 或 'tool'")

    async def chat(self, messages: List[Dict], stream: bool = False, **kwargs) -> LLMResponse:
        """发送聊天请求

        Args:
            messages: 消息列表
            stream: 是否流式响应
            **kwargs: 额外参数，支持 tools (工具列表)

        Returns:
            LLMResponse: 包含响应内容或错误信息
        """
        try:
            # 验证输入
            self._validate_messages(messages)

            # 构建请求体
            request_body = {
                "model": self.model,
                "messages": messages,
                "stream": stream,
                "options": {
                    "temperature": kwargs.get("temperature", self.temperature),
                    "num_predict": kwargs.get("max_tokens", self.max_tokens),
                },
            }

            # 核采样参数：仅当配置或调用方显式提供时注入
            top_p = kwargs.get("top_p", self.top_p)
            if top_p is not None:
                request_body["options"]["top_p"] = top_p

            # 添加工具支持 (如果提供了 tools)
            tools = kwargs.get("tools")
            if tools:
                request_body["tools"] = tools

            # 额外顶层字段（仅 allowlist 内的 steer；非 CX-S provider 一律剥离）
            self._apply_extra_request_fields(request_body, kwargs)

            # A7: 与 stream_chat 对齐补鉴权头（api_key 存在时加 Authorization）
            headers = {"Content-Type": "application/json"}
            if self.api_key:
                headers["Authorization"] = f"Bearer {self.api_key}"

            client = get_shared_http_client()
            response = await client.post(
                f"{self.host}/api/chat", json=request_body, headers=headers, timeout=120.0
            )

            if response.status_code == 200:
                result = response.json()
                message = result.get("message") or {}

                # 检查是否有工具调用
                tool_calls = []
                if message.get("tool_calls"):
                    tool_calls = message["tool_calls"]

                # 优先使用 content，thinking 仅作为推理过程不返回
                content = message.get("content", "")
                # thinking 字段保留但不作为回复内容，仅用于调试
                thinking = message.get("thinking", "")
                if thinking and not content:
                    logger.debug(f"模型返回 thinking 但无 content: {thinking[:100]}...")

                return LLMResponse(
                    content=content,
                    finish_reason=result.get("done_reason", "stop"),
                    usage={"eval_count": result.get("eval_count", 0)},
                    tool_calls=tool_calls,
                    thinking=thinking if thinking else None,
                )
            else:
                # 详细的错误处理
                error_text = response.text[:500] if response.text else "无响应内容"
                logger.error(f"Ollama错误: HTTP {response.status_code}, {error_text}")

                return LLMResponse(
                    content="",
                    finish_reason="error",
                    error=f"HTTP {response.status_code}",
                    error_details={
                        "status_code": response.status_code,
                        "response_text": error_text,
                        "model": self.model,
                        "host": self.host,
                    },
                )

        except httpx.ConnectError as e:
            error_msg = f"无法连接到Ollama服务器: {self.host}"
            logger.error(f"{error_msg}, {e}")
            return LLMResponse(
                content="",
                finish_reason="error",
                error=error_msg,
                error_details={"exception": str(e), "host": self.host},
            )
        except httpx.TimeoutException as e:
            error_msg = "Ollama服务器响应超时"
            logger.error(f"{error_msg}, {e}")
            return LLMResponse(
                content="",
                finish_reason="error",
                error=error_msg,
                error_details={"exception": str(e)},
            )
        except ValueError as e:
            error_msg = f"请求参数错误: {e}"
            logger.error(error_msg)
            return LLMResponse(
                content="",
                finish_reason="error",
                error=error_msg,
                error_details={"exception": str(e)},
            )
        except Exception as e:
            error_msg = f"Ollama调用失败: {e}"
            logger.error(error_msg)
            return LLMResponse(
                content="",
                finish_reason="error",
                error=error_msg,
                error_details={"exception": str(e)},
            )

    async def stream_chat(self, messages: List[Dict], **kwargs):
        """流式聊天：逐块产出内容、思考过程或工具调用。"""
        try:
            request_body = {
                "model": self.model,
                "messages": messages,
                "stream": True,
                "options": {
                    "temperature": kwargs.get("temperature", self.temperature),
                    "num_predict": kwargs.get("max_tokens", self.max_tokens),
                },
            }

            # 核采样参数：仅当配置或调用方显式提供时注入
            top_p = kwargs.get("top_p", self.top_p)
            if top_p is not None:
                request_body["options"]["top_p"] = top_p

            if "tools" in kwargs and kwargs["tools"]:
                request_body["tools"] = kwargs["tools"]

            # 额外顶层字段（仅 allowlist 内的 steer；非 CX-S provider 一律剥离）
            self._apply_extra_request_fields(request_body, kwargs)

            # 添加 Authorization header 如果提供了 API Key
            headers = {"Content-Type": "application/json"}
            if self.api_key:
                headers["Authorization"] = f"Bearer {self.api_key}"

            client = get_shared_http_client()
            async with client.stream(
                "POST", f"{self.host}/api/chat", json=request_body, headers=headers
            ) as response:
                # 显式检查状态码：非 2xx 时 aiter_lines() 不产出，此前被静默吞掉
                # 导致调用方无任何输出，无法与"空输出"区分。参照 VLLMClient 做法。
                # 仅对真实 int 状态码做判定（测试用之 lenient MagicMock 无 status_code 视为成功）。
                if isinstance(response.status_code, int) and response.status_code != 200:
                    error_body = await response.aread()
                    error_text = error_body.decode("utf-8", errors="replace")[:1000]
                    logger.error(
                        f"Ollama stream_chat HTTP {response.status_code}: {error_text}"
                    )
                    yield {
                        "type": "error",
                        "content": f"Ollama HTTP {response.status_code}: {error_text}",
                    }
                    return
                async for line in response.aiter_lines():
                    if line:
                        try:
                            data = json.loads(line)
                            message = data.get("message", {})

                            # 根据 Ollama 文档正确处理 thinking 和 content
                            thinking = message.get("thinking", "")
                            content = message.get("content", "")

                            # 如果 content 存在，作为最终回复
                            if content:
                                yield {"type": "content", "content": content}
                            # 如果 content 为空但 thinking 存在，作为思考过程
                            elif thinking:
                                yield {"type": "thinking", "content": thinking}

                            # A2: tool_calls 提取必须先于 done 判断——Ollama 在收尾
                            # 分片（done=true）携带 tool_calls，先 break 会永久丢失
                            tool_calls = message.get("tool_calls")
                            if tool_calls:
                                yield {"type": "tool_calls", "tool_calls": tool_calls}

                            if data.get("done", False):
                                break
                        except json.JSONDecodeError:
                            continue
        except Exception as e:
            logger.error(f"Ollama流式调用失败: {e}")
            yield {"type": "error", "content": f"流式调用失败: {e}"}

    @property
    def model_name(self) -> str:
        """返回 Ollama 模型标识。"""
        return f"ollama/{self.model}"

    async def is_available(self) -> bool:
        """检查Ollama模型是否可用"""
        try:
            # 使用预热好的 shared HTTP client，避免每次调用都重新构造 httpx.AsyncClient
            client = get_shared_http_client()
            response = await client.get(f"{self.host}/api/tags", timeout=10.0)
            return response.status_code == 200
        except Exception:
            return False

    async def get_embedding(self, text: str) -> Optional[List[float]]:
        """使用Ollama获取文本的向量嵌入"""
        try:
            # A7: 与 stream_chat 对齐补鉴权头（api_key 存在时加 Authorization）
            headers = {"Content-Type": "application/json"}
            if self.api_key:
                headers["Authorization"] = f"Bearer {self.api_key}"

            # 使用预热好的 shared HTTP client，避免每次调用都重新构造 httpx.AsyncClient
            client = get_shared_http_client()
            response = await client.post(
                f"{self.host}/api/embeddings",
                json={"model": self.model, "prompt": text},
                headers=headers,
                timeout=30.0,
            )

            if response.status_code == 200:
                result = response.json()
                return result.get("embedding")
            else:
                logger.warning(f"Ollama获取embedding失败: HTTP {response.status_code}")
                return None

        except Exception as e:
            logger.error(f"Ollama获取embedding失败: {e}")
            return None


# 模型上下文窗口下限：低于该值不视为可正常工作配置，统一抬升到 32768。
# 与 vLLM 的 --max-model-len 对齐；接入更大上下文的模型时由 context_window 配置放宽。
MIN_CONTEXT_WINDOW = 32768


class VLLMClient(LLMClient):
    """VLLM 客户端：通过 vLLM 的 OpenAI 兼容接口实现聊天、流式聊天与嵌入。"""

    def __init__(
        self,
        host: str = "http://localhost:8000",
        model: str = "llama3.2",
        temperature: float = 0.7,
        max_tokens: int = 4096,
        context_window: int = MIN_CONTEXT_WINDOW,
        dimension: int = 768,
        lora_request: Optional[Dict] = None,
        top_p: Optional[float] = None,
        steer_capable: bool = False,
    ):
        """初始化 VLLM 客户端，并按模型上下文窗口钳制 max_tokens。

        Args:
            context_window: 模型上下文窗口（对应 vLLM 的 --max-model-len）。
                低于 MIN_CONTEXT_WINDOW 时抬升到 32768 并告警——32k 是本服务
                允许正常工作的最低上下文；更大窗口则真实跟随配置。
            lora_request: 可选 vLLM /v1/chat/completions 的 lora_request 结构
                （如 {"model": "adapter", "lora_weight": 1.0}）。为 None 或空时
                恒不附加 lora_request 字段 → 向后兼容。
            steer_capable: 是否为 CX-S provider（`/v1/chat/completions` 与 vLLM 同为
                OpenAI 兼容，唯一差异是每轮必须带顶层 `steer`）。默认 False，保持
                既有 vLLM 请求体逐字节不变。
        """
        self.host = host.rstrip("/")
        self.model = model
        self.temperature = temperature
        # 核采样参数：None 表示不启用，请求体中不注入
        self.top_p = top_p
        self.lora_request = lora_request or None
        # CX-S 能力位：只读属性，不得在实例上缓存 steer 载荷（单例共享）
        self.supports_steer = bool(steer_capable)
        self.context_window = self._normalize_context_window(context_window)
        # 防御性 clamp：max_tokens 不得超过模型上下文窗口，否则 vLLM 返回 400
        # （max_tokens > max_model_len），stream_chat 的 400 会让 TTS 发空结束标记。
        # 0 保留"不限制"语义，请求时回退到 context_window（vLLM 拒绝 max_tokens=0）。
        self.max_tokens = min(int(max_tokens), self.context_window)
        self.dimension = dimension

    @staticmethod
    def _normalize_context_window(value: Any) -> int:
        """解析上下文窗口配置；非法或低于下限时抬升到 MIN_CONTEXT_WINDOW。"""
        try:
            window = int(value)
        except (TypeError, ValueError):
            logger.warning(f"context_window 配置非法({value!r})，回退到 {MIN_CONTEXT_WINDOW}")
            return MIN_CONTEXT_WINDOW
        if window < MIN_CONTEXT_WINDOW:
            logger.warning(
                f"context_window={window} 低于正常工作下限 {MIN_CONTEXT_WINDOW}，已抬升到下限"
            )
            return MIN_CONTEXT_WINDOW
        return window

    def _validate_messages(self, messages: List[Dict]) -> None:
        """验证消息格式"""
        if not messages:
            raise ValueError("消息列表不能为空")

        for i, msg in enumerate(messages):
            if not isinstance(msg, dict):
                raise ValueError(f"消息 {i} 必须是字典类型")
            if "role" not in msg:
                raise ValueError(f"消息 {i} 缺少 'role' 字段")
            if "content" not in msg:
                raise ValueError(f"消息 {i} 缺少 'content' 字段")
            if msg["role"] not in ["system", "user", "assistant", "tool"]:
                raise ValueError(f"消息 {i} 的 role 必须是 'system', 'user', 'assistant' 或 'tool'")

    async def chat(
        self, messages: List[Dict], stream: bool = False, *, reasoning: bool = False, **kwargs
    ) -> LLMResponse:
        """发送聊天请求

        Args:
            messages: 消息列表
            stream: 是否流式响应
            reasoning: 显式为 True 时合入 CoT thinking 顶层字段；默认 False 请求体不变
            **kwargs: 额外参数

        Returns:
            LLMResponse: 包含响应内容或错误信息
        """
        try:
            # 验证输入
            self._validate_messages(messages)

            # 使用预热好的 shared HTTP client，避免每次调用都重新构造 httpx.AsyncClient
            # （Windows 上首次构造耗 8s，会让 WS 端到端延迟从 ~10ms 飙到 ~8500ms）
            client = get_shared_http_client()
            # 防御性 clamp max_tokens：调用方可能传入配置中的大值（如 131072），
            # 超过模型上下文窗口会触发 400 Bad Request；
            # 配置约定 0 表示"不限制"，此时回退到窗口上限（vLLM 拒绝 max_tokens=0）
            effective_max_tokens = min(
                int(kwargs.get("max_tokens", self.max_tokens)), self.context_window
            )
            if effective_max_tokens <= 0:
                effective_max_tokens = self.context_window
            # 组装请求体；仅当配置了 lora_request 才附加该字段（向后兼容）
            payload = {
                "model": self.model,
                "messages": messages,
                "stream": stream,
                "temperature": kwargs.get("temperature", self.temperature),
                "max_tokens": effective_max_tokens,
            }
            # 核采样参数：仅当配置或调用方显式提供时注入
            top_p = kwargs.get("top_p", self.top_p)
            if top_p is not None:
                payload["top_p"] = top_p
            if self.lora_request:
                payload["lora_request"] = self.lora_request
            # 额外顶层字段（CX-S provider 恒写 steer，可为 null；其余 provider 剥离）
            self._apply_extra_request_fields(payload, kwargs)
            # 显式 reasoning=True 才注入 CoT thinking 字段（默认不注入，payload 逐字节不变）
            if reasoning:
                payload.update(resolve_reasoning_fields())
            response = await client.post(
                f"{self.host}/v1/chat/completions",
                json=payload,
                timeout=120.0,
            )

            if response.status_code == 200:
                result = response.json()
                choice = result["choices"][0]
                message = choice.get("message") or {}
                return LLMResponse(
                    content=message.get("content") or "",
                    finish_reason=choice.get("finish_reason", "stop"),
                    usage=result.get("usage", {}),
                    # 工具调用必须随响应回传，否则调用方（routers/chat.py）依赖
                    # response.tool_calls 的分支永不命中，工具在 vLLM 下静默失效
                    tool_calls=message.get("tool_calls") or [],
                )
            else:
                # 详细的错误处理
                error_text = response.text[:500] if response.text else "无响应内容"
                logger.error(f"VLLM错误: HTTP {response.status_code}, {error_text}")

                return LLMResponse(
                    content="",
                    finish_reason="error",
                    error=f"HTTP {response.status_code}",
                    error_details={
                        "status_code": response.status_code,
                        "response_text": error_text,
                        "model": self.model,
                        "host": self.host,
                    },
                )

        except httpx.ConnectError as e:
            error_msg = f"无法连接到VLLM服务器: {self.host}"
            logger.error(f"{error_msg}, {e}")
            return LLMResponse(
                content="",
                finish_reason="error",
                error=error_msg,
                error_details={"exception": str(e), "host": self.host},
            )
        except httpx.TimeoutException as e:
            error_msg = "VLLM服务器响应超时"
            logger.error(f"{error_msg}, {e}")
            return LLMResponse(
                content="",
                finish_reason="error",
                error=error_msg,
                error_details={"exception": str(e)},
            )
        except (KeyError, IndexError) as e:
            error_msg = f"响应格式错误: {e}"
            logger.error(error_msg)
            return LLMResponse(
                content="",
                finish_reason="error",
                error=error_msg,
                error_details={"exception": str(e)},
            )
        except ValueError as e:
            error_msg = f"请求参数错误: {e}"
            logger.error(error_msg)
            return LLMResponse(
                content="",
                finish_reason="error",
                error=error_msg,
                error_details={"exception": str(e)},
            )
        except Exception as e:
            error_msg = f"VLLM调用失败: {e}"
            logger.error(error_msg)
            return LLMResponse(
                content="",
                finish_reason="error",
                error=error_msg,
                error_details={"exception": str(e)},
            )

    async def stream_chat(self, messages: List[Dict], *, reasoning: bool = False, **kwargs):
        """流式聊天：逐块产出内容或工具调用，并记录首 token 延迟。

        Args:
            reasoning: 显式为 True 时合入 CoT thinking 顶层字段；默认 False 请求体不变
        """
        try:
            # 防御性 clamp max_tokens：调用方可能传入配置中的大值（如 131072），
            # 超过模型上下文窗口会触发 400 Bad Request，
            # 此前 stream_chat 静默吞掉 400 导致 TTS 发空结束标记、用户听不到回复；
            # 配置约定 0 表示"不限制"，此时回退到窗口上限（vLLM 拒绝 max_tokens=0）
            effective_max_tokens = min(
                int(kwargs.get("max_tokens", self.max_tokens)), self.context_window
            )
            if effective_max_tokens <= 0:
                effective_max_tokens = self.context_window
            request_body = {
                "model": self.model,
                "messages": messages,
                "stream": True,
                "temperature": kwargs.get("temperature", self.temperature),
                "max_tokens": effective_max_tokens,
            }

            # 核采样参数：仅当配置或调用方显式提供时注入
            top_p = kwargs.get("top_p", self.top_p)
            if top_p is not None:
                request_body["top_p"] = top_p

            if "tools" in kwargs and kwargs["tools"]:
                request_body["tools"] = kwargs["tools"]

            # 仅当配置了 lora_request 才附加该字段（向后兼容）
            if self.lora_request:
                request_body["lora_request"] = self.lora_request

            # 额外顶层字段（CX-S provider 恒写 steer，可为 null；其余 provider 剥离）
            self._apply_extra_request_fields(request_body, kwargs)
            # 显式 reasoning=True 才注入 CoT thinking 字段（默认不注入，请求体逐字节不变）
            if reasoning:
                request_body.update(resolve_reasoning_fields())

            # 使用预热好的 shared http client，避免每次调用都重新构造 httpx.AsyncClient
            # （Windows 上首次构造耗 8s，会让 WS 端到端延迟从 ~10ms 飙到 ~8500ms）
            client = get_shared_http_client()
            async with client.stream(
                "POST", f"{self.host}/v1/chat/completions", json=request_body, timeout=120.0
            ) as response:
                # 显式检查状态码：vLLM 在请求体格式错误、模型名不匹配、messages 字段缺失时返回 400
                # 此前缺少此检查导致 400 被静默吞掉（aiter_lines() 不产出，smoother 无输出，TTS 发空结束标记）
                if response.status_code != 200:
                    error_body = await response.aread()
                    error_text = error_body.decode("utf-8", errors="replace")[:1000]
                    logger.error(
                        f"VLLM stream_chat HTTP {response.status_code}: {error_text} | "
                        f"request_body={json.dumps(request_body, ensure_ascii=False)[:500]}"
                    )
                    yield {"type": "error", "content": f"VLLM HTTP {response.status_code}: {error_text}"}
                    return

                # [DIAG-TTFT] 记录第一个 token 产出时间，用于定位 WS 端到端延迟
                _diag_start = time.monotonic()
                _diag_first_token_logged = False
                _diag_token_count = 0
                tool_accumulator = _ToolCallAccumulator()
                stream_finished = False
                async for line in response.aiter_lines():
                    if line and line.startswith("data: "):
                        data = line[6:]
                        if data == "[DONE]":
                            stream_finished = True
                            break
                        if data != "[DONE]":
                            try:
                                chunk = json.loads(data)
                                if not chunk.get("choices"):
                                    continue
                                if chunk["choices"][0].get("finish_reason") == "tool_calls":
                                    stream_finished = True
                                content = chunk["choices"][0]["delta"].get("content", "")

                                if content:
                                    if not _diag_first_token_logged:
                                        _diag_first_token_logged = True
                                        logger.info(
                                            f"[DIAG-TTFT] first token at {(time.monotonic()-_diag_start)*1000:.1f}ms: '{content[:20]}'"
                                        )
                                        # 语音延迟埋点（spec Task 4）：llm_first_token（TTFT）。
                                        # client_id 经 voice_context 的 contextvar 从语音会话
                                        # _run_pipeline 透传（async generator 与迭代方同 task 上下文，
                                        # 可直接读取）；非语音路径读到 "default"，记入 default 键，
                                        # 不影响 per-client 语音轮次统计。
                                        get_voice_latency_tracker().record_current("llm_first_token")
                                    _diag_token_count += 1
                                    yield content

                                delta = chunk["choices"][0].get("delta", {})
                                tool_calls = delta.get("tool_calls")
                                if tool_calls:
                                    tool_accumulator.add(tool_calls)
                            except json.JSONDecodeError:
                                continue
                tool_calls = tool_accumulator.complete(stream_finished)
                if tool_calls:
                    yield {"type": "tool_calls", "tool_calls": tool_calls}
                logger.info(
                    f"[DIAG-TTFT] stream done: {_diag_token_count} tokens, "
                    f"total {(time.monotonic()-_diag_start)*1000:.1f}ms"
                )
        except Exception as e:
            logger.error(f"VLLM流式调用失败: {e}")
            # #1（CX-O问题汇总报告）: 顶层异常曾静默吞掉不产出任何块，调用方
            # 无法区分「空输出」与「调用失败」，TTS 等下游会发空结束标记。
            # 与 OllamaClient 对齐：显式产出 error 块结束流。
            yield {"type": "error", "content": f"VLLM流式调用失败: {e}"}

    @property
    def model_name(self) -> str:
        """返回 VLLM 模型标识。"""
        return f"vllm/{self.model}"

    async def load_lora_adapter(self, adapter_name: str, lora_path: str) -> Dict:
        """调用 vLLM /load_lora_adapter 端点在运行时加载 LoRA adapter。

        Args:
            adapter_name: LoRA adapter 名称（在后续 lora_request.model 中引用）
            lora_path: LoRA 权重目录/文件路径

        Returns:
            结果字典：{"ok": True, "adapter_name": ..., "status_code": 200} 表示成功；
            失败返回 {"ok": False, "adapter_name": ..., "status_code"/"error": ...}，
            超时/连接失败同样以可读 error 返回，不抛异常。
        """
        payload = {"lora_name": adapter_name, "lora_path": lora_path}
        try:
            # 预热好的 shared HTTP client；LoRA 加载通常耗时较长，放宽超时
            client = get_shared_http_client()
            response = await client.post(
                f"{self.host}/load_lora_adapter", json=payload, timeout=300.0
            )
            if response.status_code == 200:
                return {"ok": True, "adapter_name": adapter_name, "status_code": 200}
            error_text = response.text[:500] if response.text else "load_lora_adapter failed"
            logger.error(
                f"VLLM load_lora_adapter HTTP {response.status_code}: {error_text}"
            )
            return {
                "ok": False,
                "adapter_name": adapter_name,
                "status_code": response.status_code,
                "error": f"HTTP {response.status_code}: {error_text}",
            }
        except httpx.TimeoutException as e:
            return {"ok": False, "adapter_name": adapter_name, "error": f"加载超时: {e}"}
        except Exception as e:
            logger.error(f"VLLM load_lora_adapter 调用失败: {e}")
            return {"ok": False, "adapter_name": adapter_name, "error": str(e)}

    async def is_available(self) -> bool:
        """检查VLLM模型是否可用"""
        try:
            # 使用预热好的 shared HTTP client，避免每次调用都重新构造 httpx.AsyncClient
            client = get_shared_http_client()
            # VLLM 使用 /health 端点检查健康状态
            response = await client.get(f"{self.host}/health", timeout=10.0)
            return response.status_code == 200
        except Exception:
            return False

    async def get_embedding(self, text: str) -> Optional[List[float]]:
        """使用VLLM获取文本的向量嵌入

        VLLM 支持通过 /v1/embeddings 端点获取 embedding
        """
        try:
            # 使用预热好的 shared HTTP client，避免每次调用都重新构造 httpx.AsyncClient
            client = get_shared_http_client()
            response = await client.post(
                f"{self.host}/v1/embeddings", json={"model": self.model, "input": text},
                timeout=30.0,
            )

            if response.status_code == 200:
                result = response.json()
                # OpenAI 格式返回 embedding 在 data[0].embedding
                if "data" in result and len(result["data"]) > 0:
                    return result["data"][0].get("embedding")
                return None
            else:
                logger.warning(f"VLLM获取embedding失败: HTTP {response.status_code}")
                return None

        except Exception as e:
            logger.error(f"VLLM获取embedding失败: {e}")
            return None


class TRTLLMClient(LLMClient):
    """TRT-LLM 客户端：通过 TensorRT-LLM 的 OpenAI 兼容接口实现聊天、流式聊天与嵌入。"""

    def __init__(
        self,
        host: str = "http://localhost:8000",
        model: str = "default",
        temperature: float = 0.7,
        max_tokens: int = 4096,
        dimension: int = 768,
        api_key: str = None,
    ):
        """初始化 TRT-LLM 客户端，保存服务地址与模型参数。"""
        self.host = host.rstrip("/")
        self.model = model
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.dimension = dimension
        self.api_key = api_key

    def _validate_messages(self, messages: List[Dict]) -> None:
        """验证消息列表的角色与必填字段格式。"""
        if not messages:
            raise ValueError("消息列表不能为空")
        for i, msg in enumerate(messages):
            if not isinstance(msg, dict):
                raise ValueError(f"消息 {i} 必须是字典类型")
            if "role" not in msg:
                raise ValueError(f"消息 {i} 缺少 'role' 字段")
            if "content" not in msg:
                raise ValueError(f"消息 {i} 缺少 'content' 字段")
            if msg["role"] not in ["system", "user", "assistant", "tool"]:
                raise ValueError(f"消息 {i} 的 role 必须是 'system', 'user', 'assistant' 或 'tool'")

    async def chat(self, messages: List[Dict], stream: bool = False, **kwargs) -> LLMResponse:
        """发送聊天请求。"""
        try:
            self._validate_messages(messages)

            headers = {"Content-Type": "application/json"}
            if self.api_key:
                headers["Authorization"] = f"Bearer {self.api_key}"

            # 使用预热好的 shared HTTP client，避免每次调用都重新构造 httpx.AsyncClient
            client = get_shared_http_client()
            request_body = {
                "model": self.model,
                "messages": messages,
                "stream": stream,
                "temperature": kwargs.get("temperature", self.temperature),
                "max_tokens": kwargs.get("max_tokens", self.max_tokens),
            }
            # 额外顶层字段（非 CX-S provider 一律剥离 steer 并记 steer_unsupported）
            self._apply_extra_request_fields(request_body, kwargs)
            response = await client.post(
                f"{self.host}/v1/chat/completions",
                json=request_body,
                headers=headers,
                timeout=120.0,
            )

            if response.status_code == 200:
                result = response.json()
                choice = result["choices"][0]
                message = choice.get("message") or {}
                return LLMResponse(
                    content=message.get("content") or "",
                    finish_reason=choice.get("finish_reason", "stop"),
                    usage=result.get("usage", {}),
                    # 与 VLLMClient.chat 对齐：回传 tool_calls，否则工具调用静默失效
                    tool_calls=message.get("tool_calls") or [],
                )
            else:
                error_text = response.text[:500] if response.text else "无响应内容"
                logger.error(f"TRT-LLM错误: HTTP {response.status_code}, {error_text}")
                return LLMResponse(
                    content="",
                    finish_reason="error",
                    error=f"HTTP {response.status_code}",
                    error_details={
                        "status_code": response.status_code,
                        "response_text": error_text,
                        "model": self.model,
                        "host": self.host,
                    },
                )

        except httpx.ConnectError as e:
            error_msg = f"无法连接到TRT-LLM服务器: {self.host}"
            logger.error(f"{error_msg}, {e}")
            return LLMResponse(
                content="",
                finish_reason="error",
                error=error_msg,
                error_details={"exception": str(e), "host": self.host},
            )
        except httpx.TimeoutException as e:
            error_msg = "TRT-LLM服务器响应超时"
            logger.error(f"{error_msg}, {e}")
            return LLMResponse(
                content="",
                finish_reason="error",
                error=error_msg,
                error_details={"exception": str(e)},
            )
        except (KeyError, IndexError) as e:
            error_msg = f"响应格式错误: {e}"
            logger.error(error_msg)
            return LLMResponse(
                content="",
                finish_reason="error",
                error=error_msg,
                error_details={"exception": str(e)},
            )
        except ValueError as e:
            error_msg = f"请求参数错误: {e}"
            logger.error(error_msg)
            return LLMResponse(
                content="",
                finish_reason="error",
                error=error_msg,
                error_details={"exception": str(e)},
            )
        except Exception as e:
            error_msg = f"TRT-LLM调用失败: {e}"
            logger.error(error_msg)
            return LLMResponse(
                content="",
                finish_reason="error",
                error=error_msg,
                error_details={"exception": str(e)},
            )

    async def stream_chat(self, messages: List[Dict], **kwargs):
        """流式聊天：逐块产出内容或工具调用。"""
        try:
            request_body = {
                "model": self.model,
                "messages": messages,
                "stream": True,
                "temperature": kwargs.get("temperature", self.temperature),
                "max_tokens": kwargs.get("max_tokens", self.max_tokens),
            }

            if "tools" in kwargs and kwargs["tools"]:
                request_body["tools"] = kwargs["tools"]

            # 额外顶层字段（非 CX-S provider 一律剥离 steer 并记 steer_unsupported）
            self._apply_extra_request_fields(request_body, kwargs)

            headers = {"Content-Type": "application/json"}
            if self.api_key:
                headers["Authorization"] = f"Bearer {self.api_key}"

            # 使用预热好的 shared HTTP client，避免每次调用都重新构造 httpx.AsyncClient
            client = get_shared_http_client()
            async with client.stream(
                "POST", f"{self.host}/v1/chat/completions", json=request_body, headers=headers
            ) as response:
                # 显式检查状态码（与 VLLMClient.stream_chat 对齐）：此前缺少该检查，
                # 非 200 响应体没有 SSE data 行，aiter_lines() 零产出，失败被当作
                # "空回复"继续走播报链路，用户只听到静音结束标记而无错误提示。
                if response.status_code != 200:
                    error_body = await response.aread()
                    error_text = error_body.decode("utf-8", errors="replace")[:1000]
                    logger.error(
                        f"TRT-LLM stream_chat HTTP {response.status_code}: {error_text} | "
                        f"request_body={json.dumps(request_body, ensure_ascii=False)[:500]}"
                    )
                    yield {"type": "error", "content": f"TRT-LLM HTTP {response.status_code}: {error_text}"}
                    return

                tool_accumulator = _ToolCallAccumulator()
                stream_finished = False
                async for line in response.aiter_lines():
                    if line and line.startswith("data: "):
                        data = line[6:]
                        if data == "[DONE]":
                            stream_finished = True
                            break
                        if data != "[DONE]":
                            try:
                                chunk = json.loads(data)
                                if not chunk.get("choices"):
                                    continue
                                if chunk["choices"][0].get("finish_reason") == "tool_calls":
                                    stream_finished = True
                                content = chunk["choices"][0]["delta"].get("content", "")
                                if content:
                                    yield content

                                delta = chunk["choices"][0].get("delta", {})
                                tool_calls = delta.get("tool_calls")
                                if tool_calls:
                                    tool_accumulator.add(tool_calls)
                            except json.JSONDecodeError:
                                continue
                tool_calls = tool_accumulator.complete(stream_finished)
                if tool_calls:
                    yield {"type": "tool_calls", "tool_calls": tool_calls}
        except Exception as e:
            logger.error(f"TRT-LLM流式调用失败: {e}")
            # #29（差异审查登记）: 顶层异常静默吞掉，调用方无法区分「空输出」与
            # 「失败」；与 Ollama/VLLM 对齐，显式产出 error 块结束流。
            yield {"type": "error", "content": f"TRT-LLM流式调用失败: {e}"}

    @property
    def model_name(self) -> str:
        """返回 TRT-LLM 模型标识。"""
        return f"trtllm/{self.model}"

    async def is_available(self) -> bool:
        """检查 TRT-LLM 模型是否可用。"""
        try:
            # 使用预热好的 shared HTTP client，避免每次调用都重新构造 httpx.AsyncClient
            client = get_shared_http_client()
            response = await client.get(f"{self.host}/health", timeout=10.0)
            return response.status_code == 200
        except Exception:
            return False

    async def get_embedding(self, text: str) -> Optional[List[float]]:
        """使用 TRT-LLM 获取文本的向量嵌入。"""
        try:
            headers = {"Content-Type": "application/json"}
            if self.api_key:
                headers["Authorization"] = f"Bearer {self.api_key}"

            # 使用预热好的 shared HTTP client，避免每次调用都重新构造 httpx.AsyncClient
            client = get_shared_http_client()
            response = await client.post(
                f"{self.host}/v1/embeddings",
                json={"model": self.model, "input": text},
                headers=headers,
                timeout=30.0,
            )

            if response.status_code == 200:
                result = response.json()
                if "data" in result and len(result["data"]) > 0:
                    return result["data"][0].get("embedding")
                return None
            else:
                logger.warning(f"TRT-LLM获取embedding失败: HTTP {response.status_code}")
                return None
        except Exception as e:
            logger.error(f"TRT-LLM获取embedding失败: {e}")
            return None


class LLMFactory:
    """LLM 客户端工厂：按 provider 创建并缓存客户端实例。"""

    _clients: Dict[str, LLMClient] = {}
    # A10: 类级锁保护 _clients 读写（参照 EmbeddingFactory._lock 模式），
    # 防止并发 create_client 重复创建实例
    _lock = threading.Lock()

    @classmethod
    def create_client(cls, provider: str = "ollama", **kwargs) -> LLMClient:
        """按 provider 创建 LLM 客户端，命中缓存直接返回。

        Args:
            provider: 提供商（ollama / vllm / trtllm / cxs）
            **kwargs: 客户端初始化参数（含 model 用于缓存键）

        Returns:
            LLMClient: 客户端实例

        Raises:
            ValueError: 不支持的提供商
        """
        # 缓存键并入 host 与 lora_request：此前仅 provider:model，同一模型指向不同
        # host（或同 host 不同 LoRA 适配）时会错误命中第一个实例的缓存。
        # lora_request 为 dict（见 VLLMClient.__init__ 声明），直接 str() 拼接存在两个
        # 缺陷：①同内容不同插入序的 dict 生成不同键 → 缓存碎片化永不命中；②若为
        # 非 dict 自定义对象（如 vLLM SDK LoRARequest），str() 含内存地址 → 永不命中。
        # 故以 sort_keys 的 JSON 序列化生成稳定键段，不可 JSON 化对象以 repr 兜底；
        # None/空容器保持 falsy → ""，与 VLLMClient「空配置恒不附加 lora」语义一致。
        lora = kwargs.get("lora_request")
        if lora:
            try:
                lora_key = json.dumps(lora, sort_keys=True, ensure_ascii=False, default=repr)
            except (TypeError, ValueError):
                lora_key = repr(lora)
        else:
            lora_key = ""
        # A10: 缓存键并入 temperature/max_tokens/api_key——同一模型但不同采样
        # 参数或不同凭据的实例不得互串缓存；api_key 参与键但不写日志（避免凭据泄露）
        temperature = kwargs.get("temperature", 0.7)
        max_tokens = kwargs.get("max_tokens", 4096)
        # 上下文窗口参与键：同一模型配置不同窗口时不得互串缓存
        context_window = kwargs.get("context_window", MIN_CONTEXT_WINDOW)
        api_key = kwargs.get("api_key") or ""
        # CX-S 能力位参与缓存键：同一 host/model 的 vllm 与 cxs 实例不得互串
        # （两者请求体差异就是顶层 steer 字段，互串会让"是否带 steer"随缓存顺序漂移）
        steer_capable = provider == "cxs" or bool(kwargs.get("steer_capable", False))
        key = "{}:{}:{}:{}:{}:{}:{}:{}:{}".format(
            provider,
            kwargs.get("model", "default"),
            kwargs.get("host", "") or "",
            lora_key,
            temperature,
            max_tokens,
            context_window,
            api_key,
            steer_capable,
        )

        with cls._lock:
            if key in cls._clients:
                return cls._clients[key]

            if provider == "ollama":
                client = OllamaClient(**kwargs)
            elif provider == "vllm":
                client = VLLMClient(**kwargs)
            elif provider == "cxs":
                # CX-S 与 vLLM 同为 OpenAI 兼容端点，不新建第 4 个 client 类
                client = VLLMClient(steer_capable=True, **kwargs)
            elif provider == "trtllm":
                client = TRTLLMClient(**kwargs)
            else:
                raise ValueError(f"不支持的LLM提供商: {provider}")

            cls._clients[key] = client
            return client

    @classmethod
    def clear_cache(cls):
        """清空已缓存的客户端实例。"""
        with cls._lock:
            cls._clients.clear()
