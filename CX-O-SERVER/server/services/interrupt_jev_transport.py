"""全双工打断判定：类 JEV 传输适配器（共享 AsyncClient + ``POST /v1/judge``）。

职责边界：

* 只负责 HTTP 调用与响应外层校验，概率的键集合 / 范围 / 归一化交给
  ``InterruptJevClient`` 统一校验；
* 复用 ``server.core.utils.get_shared_http_client`` 的共享 httpx.AsyncClient；
* 所有异常统一收敛为 ``JevTransportError``（携带 ``reason``），绝不外抛其他异常类型。

响应约定：``200`` + JSON 对象 ``{"probabilities": {label: prob, ...}}``。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Mapping, Sequence

import httpx

from server.core.utils import get_shared_http_client

logger = logging.getLogger(__name__)

#: 判定服务默认地址
DEFAULT_JEV_ENDPOINT = "http://127.0.0.1:8010"

#: 默认标签 → token 映射（四态冻结顺序）
DEFAULT_JEV_LABEL_TOKENS = {
    "CONTINUE": "A",
    "INTERRUPT": "B",
    "REPLY": "C",
    "SILENT": "D",
}


class JevTransportError(Exception):
    """传输层异常：``reason`` 取 ``timeout`` / ``schema_mismatch`` / ``invalid_json``。"""

    def __init__(self, reason: str, message: str = "") -> None:
        """初始化传输异常并记录降级原因。"""
        super().__init__(message or reason)
        self.reason = reason


def prewarm_jev_transport() -> bool:
    """预热共享 HTTP 客户端，把首次构造开销移出判定超时窗口。

    Windows 上首次构造 ``httpx.AsyncClient`` 可能耗时数秒；若该开销发生在
    首次判定调用内，会直接吞掉 ``timeout_ms``（默认 150ms）导致伪超时降级。
    服务启动（``init_interrupt_module``）与运维自检在计时前调用本函数一次性支付。
    """
    try:
        get_shared_http_client()
        return True
    except Exception as exc:  # noqa: BLE001 - 预热失败不影响服务可用性（首判走降级/重试）
        logger.warning("[InterruptJevTransport] 共享 HTTP 客户端预热失败：%s", exc)
        return False


async def call_voice_judge_tokens(
    messages: Sequence[Mapping[str, Any]],
    label_tokens: Mapping[str, str],
    *,
    endpoint: str = DEFAULT_JEV_ENDPOINT,
    model: str = "",
    timeout_ms: float = 150.0,
) -> dict[str, float]:
    """请求 ``POST {endpoint}/v1/judge`` 并返回 ``probabilities`` 概率映射。

    参数：
      - ``messages``：发给判定模型的对话消息列表；
      - ``label_tokens``：四态标签 → 字母 token 映射，为空时不发请求直接抛
        ``JevTransportError("schema_mismatch")``；
      - ``endpoint`` / ``model`` / ``timeout_ms``：判定服务地址、模型名与超时（毫秒）。

    返回：原始 ``probabilities`` dict（由 ``InterruptJevClient`` 做键集/范围/归一化校验）。
    """
    if not label_tokens:
        raise JevTransportError("schema_mismatch", "label_tokens 为空，无法发起判定请求")

    url = f"{endpoint.rstrip('/')}/v1/judge"
    try:
        client = get_shared_http_client()
        response = await client.post(
            url,
            json={
                "model": model,
                "messages": list(messages),
                "label_tokens": dict(label_tokens),
                "temperature": 1.0,
            },
            timeout=timeout_ms / 1000.0,
        )
    except (asyncio.TimeoutError, httpx.TimeoutException) as exc:
        logger.warning("[InterruptJevTransport] 判定服务超时：%s", exc)
        raise JevTransportError("timeout", f"判定服务超时：{exc}") from exc
    except (httpx.HTTPError, OSError) as exc:
        logger.warning("[InterruptJevTransport] 判定服务连接错误：%s", exc)
        raise JevTransportError("timeout", f"判定服务连接错误：{exc}") from exc
    except Exception as exc:  # noqa: BLE001 - 传输分支任何异常都只允许抛出 JevTransportError
        logger.error("[InterruptJevTransport] 判定服务调用异常：%s", exc)
        raise JevTransportError("schema_mismatch", f"判定服务调用异常：{exc}") from exc

    status_code = getattr(response, "status_code", None)
    if status_code != 200:
        logger.warning("[InterruptJevTransport] 判定服务返回非 200：%s", status_code)
        raise JevTransportError("schema_mismatch", f"判定服务返回非 200：{status_code}")

    try:
        body = response.json()
    except ValueError as exc:
        logger.warning("[InterruptJevTransport] 判定响应不是合法 JSON：%s", exc)
        raise JevTransportError("invalid_json", f"判定响应不是合法 JSON：{exc}") from exc
    except Exception as exc:  # noqa: BLE001 - 响应解析任何异常都只允许抛出 JevTransportError
        logger.warning("[InterruptJevTransport] 判定响应解析异常：%s", exc)
        raise JevTransportError("schema_mismatch", f"判定响应解析异常：{exc}") from exc

    if not isinstance(body, Mapping):
        raise JevTransportError("schema_mismatch", "判定响应不是 JSON 对象")
    probabilities = body.get("probabilities")
    if not isinstance(probabilities, Mapping):
        raise JevTransportError("schema_mismatch", "判定响应缺少 probabilities 对象")
    return dict(probabilities)


__all__ = [
    "DEFAULT_JEV_ENDPOINT",
    "DEFAULT_JEV_LABEL_TOKENS",
    "JevTransportError",
    "call_voice_judge_tokens",
    "prewarm_jev_transport",
]
