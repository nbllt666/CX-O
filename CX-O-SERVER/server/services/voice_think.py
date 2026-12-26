"""语间 CoT（voice_think 工具）服务：在对话间隙对问题进行内部推理。

设计要点：
- 隔离：传入/读取的历史一律拷贝构造 messages，工具执行不写回上下文（H4 隔离范式）。
- 原生优先：首轮向 LLM 显式传 ``reasoning=True``（由 VLLMClient 注入 thinking 顶层字段
  开启原生 CoT）；若后端不接受或返回错误，则回退到提示词版 CoT 仅重试一次。
- 零外抛：参数非法 / 超时 / 上游异常全部收敛为 ``{"ok": False, "error": ...}`` 字典。
- 并发预算：按事件循环 + max_concurrent 懒建 asyncio.Semaphore，配置变更自动重建。
"""
from __future__ import annotations

import asyncio
import copy
import json
import re
import time
from typing import Any, Dict, List, Optional

from server.core.logging_config import get_contextual_logger

logger = get_contextual_logger(__name__)

# 结论字符上限（按字符截断）
MAX_ANSWER_CHARS = 120
# 历史注入上限：最近 2 轮（user/assistant 各 2 条）
MAX_HISTORY_MESSAGES = 4

# 默认配置值（与 VoiceCotConfig 默认值对齐，配置不可读时兜底）
_DEFAULTS: Dict[str, Any] = {
    "enabled": False,
    "tool_name": "voice_think",
    "endpoint": "",
    "model": "",
    "timeout_ms": 4000,
    "max_tokens": 512,
    "max_concurrent": 1,
    "thinking_field": "chat_template_kwargs",
    "thinking_param": "enable_thinking",
}

# (事件循环, max_concurrent) -> Semaphore；并发上限变化时自然重建
_SEMAPHORES: Dict[Any, asyncio.Semaphore] = {}

# 基础 system 提示词：内部逐步推理，仅输出简短中文结论
_SYSTEM_PROMPT = (
    "你是语音助手的内部思考通道。"
    "请先在内部逐步推理（不输出推理过程），最终只输出一句不超过 120 字的中文结论。"
    "style=brief 时更简短，style=deep 时可给出更多要点。"
)
# 提示词版 CoT 回退时追加到 system 的指令（原生 CoT 不可用时仅重试一次）
_FALLBACK_COT_HINT = "请先在内部逐步推理，只输出最终简要结论。"


def _elapsed_ms(start: float) -> int:
    """返回自 start 起经过的毫秒数（整数）。"""
    return int((time.monotonic() - start) * 1000)


def _cfg(cfg: Any, name: str) -> Any:
    """从配置对象（pydantic 模型 / dict / None）读取字段，缺失回退默认值。"""
    default = _DEFAULTS.get(name)
    if cfg is None:
        return default
    if isinstance(cfg, dict):
        value = cfg.get(name, default)
    else:
        value = getattr(cfg, name, default)
    return default if value is None else value


def _load_cot_config() -> Any:
    """惰性读取 voice_assistant.cot 配置；读取失败返回 None（由 _cfg 回落默认值）。"""
    try:
        from server.config import get_settings

        return get_settings().config.voice_assistant.cot
    except Exception as exc:  # noqa: BLE001 - 配置不可读时按默认值降级
        logger.debug(f"[voice_think] 读取 voice_assistant.cot 配置失败，使用默认值: {exc}")
        return None


def _normalize_style(style: Any) -> str:
    """style 归一化：仅接受 brief / deep，其它一律回落 brief。"""
    value = str(style or "").strip().lower()
    return value if value in ("brief", "deep") else "brief"


def _copy_recent_history(history: Any) -> List[Dict[str, str]]:
    """只读拷贝最近 user/assistant 历史（最多 4 条），绝不修改传入对象。"""
    copied: List[Dict[str, str]] = []
    if not history:
        return copied
    for msg in list(history):
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role not in ("user", "assistant"):
            continue
        # 新建 dict 而非引用原对象：隔离副本，后续任何改动都不回写历史
        copied.append({"role": role, "content": msg.get("content", "")})
    return copied[-MAX_HISTORY_MESSAGES:]


def _build_system_prompt(style: str) -> str:
    """按结论风格构造 system 提示词。"""
    if style == "deep":
        return _SYSTEM_PROMPT + "当前 style=deep：可给出更多要点。"
    return _SYSTEM_PROMPT + "当前 style=brief：结论更简短。"


# base64 载荷形状校验（data url 内或裸 base64 均按此判定非法格式）
_BASE64_RE = re.compile(r"^[A-Za-z0-9+/\-_]+={0,2}$")


def _normalize_image_data_url(image: Any) -> Optional[str]:
    """把图像归一化为 data url；空 / 非法格式返回 None（保持纯文本基线）。

    归一化口径对齐 ``prompt_builder._append_multimodal_user_image_first``：
    带 ``data:image/...;base64,`` 前缀按原 mime 保留；裸 base64 按 jpeg 构造。
    """
    if not isinstance(image, str):
        return None
    raw = image.strip()
    if not raw:
        return None
    if raw.startswith("data:"):
        if not raw.startswith("data:image/") or "," not in raw:
            return None
        head, img_data = raw.split(",", 1)
        if ";base64" not in head or not img_data or not _BASE64_RE.match(img_data):
            return None
        mime_type = head.split(";")[0].split(":", 1)[1] or "image/jpeg"
        return f"data:{mime_type};base64,{img_data}"
    if not _BASE64_RE.match(raw):
        return None
    return f"data:image/jpeg;base64,{raw}"


def _build_messages(
    question: str,
    style: str,
    history: Any,
    current_user_text: str,
    image: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """构造隔离 messages：system + 最近 2 轮历史 + user（当前用户文本 + 待思考问题）。

    带图（``image`` 归一化成功）时最终 user 消息内容为 image-first 内容数组
    ``[image_url, text]``（图像固定在 content[0]，与主请求同帧同位置，便于 prefix
    cache 复用）；无图 / 非法格式保持纯文本字符串消息（与基线逐字节一致）。
    """
    messages: List[Dict[str, Any]] = [
        {"role": "system", "content": _build_system_prompt(style)}
    ]
    messages.extend(_copy_recent_history(history))
    user_parts: List[str] = []
    current = str(current_user_text or "").strip()
    if current:
        user_parts.append(f"当前用户说：{current}")
    user_parts.append(f"需要思考的问题：{question}")
    user_parts.append("请先在内部推理，只输出简要结论。")
    user_text = "\n".join(user_parts)
    data_url = _normalize_image_data_url(image)
    if data_url:
        content: Any = [
            {"type": "image_url", "image_url": {"url": data_url}},
            {"type": "text", "text": user_text},
        ]
    else:
        content = user_text
    messages.append({"role": "user", "content": content})
    return messages


def _read_session_history(session_id: Optional[str]) -> List[Dict]:
    """只读拷贝会话上下文历史（services.context_manager 内存实现）；失败降级空列表。"""
    if not session_id:
        return []
    try:
        from server.services.context_manager import get_context_manager

        raw = get_context_manager().get_context(session_id)
        return list(raw) if raw else []
    except Exception as exc:  # noqa: BLE001 - 上下文不可用仅降级
        logger.debug(f"[voice_think] 读取会话历史失败，降级为空: {exc}")
        return []


def _get_semaphore(max_concurrent: int) -> asyncio.Semaphore:
    """按当前事件循环与并发上限懒建信号量；上限变更时重建（不跨循环复用）。"""
    try:
        limit = max(1, int(max_concurrent))
    except (TypeError, ValueError):
        limit = int(_DEFAULTS["max_concurrent"])
    key = (asyncio.get_running_loop(), limit)
    semaphore = _SEMAPHORES.get(key)
    if semaphore is None:
        semaphore = asyncio.Semaphore(limit)
        _SEMAPHORES[key] = semaphore
    return semaphore


def _apply_model_override(llm: Any, cfg: Any) -> Any:
    """配置了 cot.model 时以浅拷贝覆盖模型名，避免污染工厂缓存的共享实例。"""
    model = str(_cfg(cfg, "model") or "").strip()
    if not model or getattr(llm, "model", None) == model:
        return llm
    try:
        cloned = copy.copy(llm)
        cloned.model = model
        return cloned
    except Exception as exc:  # noqa: BLE001 - 覆盖失败沿用原客户端
        logger.debug(f"[voice_think] model 覆盖失败，沿用原客户端: {exc}")
        return llm


def _resolve_llm(cfg: Any, agent_id: Optional[str]) -> Any:
    """按配置解析 LLM：endpoint 非空走独立端点客户端，否则取 agent 主模型客户端。"""
    endpoint = str(_cfg(cfg, "endpoint") or "").strip()
    model = str(_cfg(cfg, "model") or "").strip()
    if endpoint:
        from server.core.llm.client import LLMFactory

        return LLMFactory.create_client(
            "vllm",
            host=endpoint,
            model=model or "default",
            max_tokens=int(_cfg(cfg, "max_tokens")),
        )
    from server.chat_helpers import get_agent_config, get_llm_client_for_agent

    agent_config = get_agent_config(agent_id or "default") or {}
    llm = get_llm_client_for_agent(agent_config)
    if llm is None:
        raise RuntimeError("LLM 客户端不可用")
    return llm


def _extract_text(resp: Any) -> str:
    """提取响应文本：兼容 LLMResponse / str / dict；带 error 视为失败（空串）。"""
    if resp is None:
        return ""
    if isinstance(resp, str):
        return resp.strip()
    if isinstance(resp, dict):
        if resp.get("error"):
            return ""
        return str(resp.get("content") or "").strip()
    if getattr(resp, "error", None):
        return ""
    return str(getattr(resp, "content", None) or "").strip()


def _with_fallback_prompt(messages: List[Dict[str, str]]) -> List[Dict[str, str]]:
    """在隔离副本的 system 消息追加提示词版 CoT 指令（不改原 messages）。"""
    fallback = [dict(m) for m in messages]
    for msg in fallback:
        if msg.get("role") == "system":
            msg["content"] = f"{msg.get('content', '')}\n{_FALLBACK_COT_HINT}".strip()
            return fallback
    fallback.insert(0, {"role": "system", "content": _FALLBACK_COT_HINT})
    return fallback


async def _chat_with_fallback(
    llm: Any, messages: List[Dict[str, str]], max_tokens: int
) -> str:
    """首轮原生 reasoning=True；抛异常/返回 error/空内容时回退提示词版 CoT 仅重试一次。"""
    first = None
    try:
        first = await llm.chat(
            messages=[dict(m) for m in messages],
            stream=False,
            max_tokens=max_tokens,
            reasoning=True,
        )
    except TypeError as exc:
        # 精简 fake/客户端不接受 reasoning 或 max_tokens 形参：走提示词版 CoT 回退
        logger.debug(f"[voice_think] 客户端不接受 reasoning/max_tokens 形参，回退提示词版 CoT: {exc}")
    except Exception as exc:  # noqa: BLE001 - 原生路径失败即回退提示词版 CoT
        logger.debug(f"[voice_think] 原生 CoT 调用异常，回退提示词版 CoT: {exc}")

    # 原始响应全文仅 debug 记录（不写历史、不写上下文）
    if first is not None:
        logger.debug(
            "[voice_think] raw content=%s thinking=%s",
            getattr(first, "content", first),
            getattr(first, "thinking", None),
        )

    answer = _extract_text(first)
    if answer:
        return answer

    # 回退：提示词版 CoT，不带 reasoning，仅重试一次
    fallback_messages = _with_fallback_prompt(messages)
    try:
        second = await llm.chat(
            messages=fallback_messages, stream=False, max_tokens=max_tokens
        )
    except TypeError:
        # 极端精简的客户端不接受 max_tokens 形参时再去掉该参数重试
        second = await llm.chat(messages=fallback_messages, stream=False)
    return _extract_text(second)


async def execute_voice_think(
    question: str,
    style: str = "brief",
    *,
    history: Optional[list] = None,
    current_user_text: str = "",
    agent_id: Optional[str] = None,
    session_id: Optional[str] = None,
    llm: Any = None,
    config: Any = None,
    timeout_ms: Optional[float] = None,
    image: Optional[str] = None,
) -> dict:
    """语间 CoT 执行入口：返回 ``{ok, answer/error, elapsed_ms}``，任何异常不外抛。

    Args:
        question: 待思考的问题（去空后为空返回 invalid_question）。
        style: 结论风格，仅 brief / deep，其它回落 brief。
        history: 调用方显式提供的历史（只读拷贝）；为空时按 session_id 读会话上下文。
        current_user_text: 当前用户文本（可为空，仅拼入 user 消息）。
        agent_id: 解析主模型客户端时使用的 Agent ID（缺省 "default"）。
        session_id: 会话上下文 ID（读取最近历史）。
        llm: 显式注入的 LLM 客户端（测试/复用）；为空时按配置解析。
        config: 显式注入的 cot 配置；为空时读 get_settings().config.voice_assistant.cot。
        timeout_ms: 显式超时覆盖（毫秒）；为空时读配置 timeout_ms。
        image: 显式图像 data url；为 None 时从 voice_context 的当前轮次帧 contextvar 读取
            （语音链路 _run_pipeline 设置的同一轮 _round_frame），用于 image-first 组装。

    Returns:
        ``{"ok": True, "answer": str, "elapsed_ms": int}`` 或
        ``{"ok": False, "error": "invalid_question|timeout|empty|unavailable", "elapsed_ms": int}``。
    """
    start = time.monotonic()
    question_text = str(question or "").strip()
    if not question_text:
        return {"ok": False, "error": "invalid_question", "elapsed_ms": 0}

    style_name = _normalize_style(style)
    cfg = config if config is not None else _load_cot_config()

    # P0-1：未显式传 image 时复用当前轮次 _round_frame（同帧同位置；无上下文为 None）
    if image is None:
        try:
            from server.services.voice_context import get_active_round_frame

            image = get_active_round_frame()
        except Exception:  # noqa: BLE001 - 上下文缺失按无图处理
            image = None

    # 历史只读拷贝：优先用调用方传入，其次读会话上下文（失败降级空列表）
    raw_history = history
    if raw_history is None:
        raw_history = _read_session_history(session_id)
    messages = _build_messages(
        question_text, style_name, raw_history, current_user_text, image=image
    )

    try:
        max_tokens = int(_cfg(cfg, "max_tokens"))
        max_concurrent = int(_cfg(cfg, "max_concurrent"))
    except (TypeError, ValueError):
        max_tokens = int(_DEFAULTS["max_tokens"])
        max_concurrent = int(_DEFAULTS["max_concurrent"])

    timeout_value = timeout_ms if timeout_ms is not None else _cfg(cfg, "timeout_ms")
    try:
        effective_timeout = max(0.001, float(timeout_value) / 1000.0)
    except (TypeError, ValueError):
        effective_timeout = _DEFAULTS["timeout_ms"] / 1000.0

    try:
        if llm is None:
            llm = _resolve_llm(cfg, agent_id)
        llm = _apply_model_override(llm, cfg)
        semaphore = _get_semaphore(max_concurrent)

        async def _guarded() -> str:
            # 信号量内执行；wait_for 覆盖排队 + 调用全过程，保证超时不挂死
            async with semaphore:
                return await _chat_with_fallback(llm, messages, max_tokens)

        answer = await asyncio.wait_for(_guarded(), timeout=effective_timeout)
    except asyncio.TimeoutError:
        logger.debug(f"[voice_think] 思考超时（{effective_timeout * 1000:.0f}ms）")
        return {"ok": False, "error": "timeout", "elapsed_ms": _elapsed_ms(start)}
    except Exception as exc:  # noqa: BLE001 - 任何上游异常收敛为 unavailable
        logger.debug(f"[voice_think] 思考不可用: {exc}")
        return {"ok": False, "error": "unavailable", "elapsed_ms": _elapsed_ms(start)}

    answer = str(answer or "").strip()[:MAX_ANSWER_CHARS].strip()
    if not answer:
        return {"ok": False, "error": "empty", "elapsed_ms": _elapsed_ms(start)}
    return {"ok": True, "answer": answer, "elapsed_ms": _elapsed_ms(start)}


async def voice_think_tool_handler(question: Any = "", style: Any = "brief", **kwargs) -> str:
    """voice_think 工具执行适配：取会话历史/当前用户文本后调用 execute_voice_think。

    注册表按 ``tool.function(**arguments)`` 调度，故以关键字参数接收 question/style；
    同时兼容 ``handler({"question": ..., "style": ...})`` 的 dict 形态。返回 JSON 字符串
    （匹配 builtin 工具 handler 的 str 返回约定）。
    """
    if isinstance(question, dict):
        args = question
        question = args.get("question", "")
        style = args.get("style", style)

    client_id: Optional[str] = None
    try:
        from server.services.voice_context import get_active_client_id

        client_id = get_active_client_id() or None
    except Exception:  # noqa: BLE001 - 缺失上下文按 None 处理
        client_id = None

    history: List[Dict] = []
    if client_id:
        try:
            from server.services.context_manager import get_context_manager

            raw = get_context_manager().get_context(client_id)
            history = list(raw) if raw else []
        except Exception as exc:  # noqa: BLE001 - 历史读取失败降级空列表
            logger.debug(f"[voice_think] 工具上下文历史读取失败，降级为空: {exc}")
            history = []

    current_user_text = ""
    try:
        from server.services.agent_interrupt_user import get_agent_interrupt_module

        module = get_agent_interrupt_module(client_id)
        current_user_text = getattr(module, "user_current_text", "") or ""
    except Exception as exc:  # noqa: BLE001 - 当前用户文本取不到留空
        logger.debug(f"[voice_think] 当前用户文本读取失败，留空: {exc}")
        current_user_text = ""

    result = await execute_voice_think(
        question,
        style,
        history=history,
        current_user_text=current_user_text,
        session_id=client_id,
    )
    return json.dumps(result, ensure_ascii=False)
