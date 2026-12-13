"""
聊天处理器
"""
import contextvars
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Optional

from server.core.utils import run_io
from server.chat_helpers import get_agent_config, get_llm_client_for_agent, get_tools_for_agent, retrieve_memory_context, ensure_agent_session_async
from server.prompt_builder import build_messages, load_history_snapshot
from server.core.chat.stream import (
    ChatStreamState,
    SteerContext,
    create_steer_context,
    generate_chat_stream,
    steer_request_fields,
)
from server.core.llm.client import LLMError, raise_for_llm_error
from server.protocol.message import create_response, create_error, create_stream
from server.protocol.actions import ChatActions
from server.services.preset_expand import expand_action_presets

if TYPE_CHECKING:
    from server.core.websocket.manager import WebSocketManager

logger = logging.getLogger(__name__)

#: 当前请求的动机 v2 轮次上下文（每个 WS action 一个独立 task/context，天然隔离）。
#: 用 ContextVar 而非函数参数：`_process_tool_calls` 保持既有三参签名，
#: 既有调用方与测试替身无需改动。
_STEER_CTX: contextvars.ContextVar = contextvars.ContextVar("chat_steer_ctx", default=None)

# S4 显式睡眠语关键词（对齐 spec：聊天消息命中即短时触发入睡确认，窗口外短路梦境）
SLEEP_SPEECH_KEYWORDS = ("睡了", "困了", "去睡了", "好困", "晚安", "睡觉", "要睡了")

# 显式唤醒意图关键词（命中即视为用户要求从休眠中回到清醒）
WAKE_KEYWORDS = ("在吗", "醒醒", "起来", "早上好", "早安", "在不在", "起床", "快醒", "你还在吗")

# 可被用户文本终止的休眠态（snapshot.state 命中任一即触发唤醒）
WAKEABLE_SLEEP_STATES = (
    "PENDING_CONFIRMATION",
    "ENTERING_SLEEP",
    "ASLEEP",
    "AWAY",
    "DROWSY",
)


def _hit_wake_keyword(text: str) -> bool:
    """用户文本是否命中显式唤醒意图关键词。"""
    return any(kw in text for kw in WAKE_KEYWORDS)


async def _maybe_wake_from_sleep(user_message: str, manager=None) -> None:
    """用户唤醒意图检测：命中唤醒关键词 或 存在普通用户文本时的第一时间终止休眠。

    若当前 sleep_sensor snapshot 状态为 PENDING_CONFIRMATION/ENTERING_SLEEP/
    ASLEEP/AWAY/DROWSY 任一，则调用 sleep_sensor.wake_up() 强制回到 AWAKE，并
    经 ws_manager.broadcast 推送 type=system.wake 事件（异常隔离，绝不阻断聊天
    主流程，与 _signal_sleep_speech 并列）。
    """
    if not user_message or not user_message.strip():
        return
    try:
        from server.dependencies import _service_state

        runtime = getattr(_service_state, "physio_runtime", None)
        if runtime is None:
            return
        sensor = getattr(runtime, "sleep_sensor", None)
        if sensor is None or not hasattr(sensor, "snapshot") or not hasattr(sensor, "wake_up"):
            return

        # 状态在休眠/半休眠集内，且 命中唤醒关键词 或 存在有效用户文本 → 终止休眠
        state = (sensor.snapshot() or {}).get("state", "AWAKE")
        if state not in WAKEABLE_SLEEP_STATES:
            return
        if not (_hit_wake_keyword(user_message) or bool(user_message.strip())):
            return

        sensor.wake_up()
        if manager is not None:
            await manager.broadcast(
                {"type": "system.wake", "data": {"source": "chat_wake", "previous_state": state}}
            )
        logger.info("用户文本触发睡眠终止，sleep_sensor 已强制回到 AWAKE（原状态=%s）", state)
    except Exception as e:
        logger.warning("睡眠唤醒检测降级（不影响聊天主流程）: %s", e)


def _signal_sleep_speech(text: str) -> None:
    """S4 显式睡眠语接线：用户聊天文本命中关键词时注入 sleep_sensor。

    命中且 physio runtime 已装配且 enabled → sleep_sensor.set_sleep_speech(True)
    （短时保持 s4_hold_min 分钟）。任何异常被捕获隔离并记日志，绝不阻断聊天
    主流程（隐私红线 R6：不携带任何 HR 数据，仅布尔信号）。
    """
    if not text:
        return
    try:
        from server.dependencies import _service_state

        runtime = getattr(_service_state, "physio_runtime", None)
        if runtime is None:
            return
        is_enabled = getattr(runtime, "is_enabled", None)
        if callable(is_enabled) and not is_enabled():
            return
        if not any(kw in text for kw in SLEEP_SPEECH_KEYWORDS):
            return
        sensor = getattr(runtime, "sleep_sensor", None)
        if sensor is None or not hasattr(sensor, "set_sleep_speech"):
            return
        sensor.set_sleep_speech(True)
        logger.debug("S4 显式睡眠语命中（聊天关键词），已注入 sleep_sensor")
    except Exception as e:
        logger.warning("S4 睡眠语信号注入降级（不影响聊天主流程）: %s", e)


@dataclass
class ChatContext:
    """一次聊天请求的上下文：agent 配置、上下文管理器、LLM 客户端与会话信息。"""
    agent_config: dict
    context_mgr: object
    llm: object
    session_id: str
    memory_context: Optional[str] = None
    history: Optional[list] = None
    #: 动机 v2 轮次上下文（配置缺省全关时等价零注入）
    steer_ctx: Optional[SteerContext] = None


async def _build_chat_context(
    agent_id: str,
    user_message: str,
    manager: "WebSocketManager",
    client_id: str,
    request_id: str,
    action: str,
    entry: Optional[str] = None,
) -> Optional[ChatContext]:
    # S4 显式睡眠语接线：所有聊天消息（MESSAGE/STREAM/MULTIMODAL）的共同入口，
    # 在用户文本进入后端的第一时间检测睡眠关键词（异常隔离，绝不阻断主流程）
    _signal_sleep_speech(user_message)
    # 用户唤醒意图检测：与 _signal_sleep_speech 并列，第一时间终止休眠态并广播 system.wake
    await _maybe_wake_from_sleep(user_message, manager)
    from server.dependencies import get_context_manager, get_memory_manager

    # P4: Agent 配置读取含同步文件 IO（agents.json，TTL 过期后首个调用触发读盘），
    # 卸载到共享有界 IO 池执行，避免卡事件循环。保留 get_agent_config 模块级
    # 名称绑定（tests/test_gateway_handlers_chat.py 以 monkeypatch 该名注入用例），
    # 故不直接改调 get_agent_config_async——两者 IO 路径等价（run_io(_load_agents)）。
    agent_config = await run_io(get_agent_config, agent_id)
    if not agent_config:
        await manager.send_message(client_id, create_error(
            request_id=request_id,
            action=action,
            code="AGENT_NOT_FOUND",
            message=f"Agent '{agent_id}' 不存在"
        ))
        return None

    memory_mgr = get_memory_manager()
    context_mgr = get_context_manager()
    llm = get_llm_client_for_agent(agent_config)

    # 工具调用链依赖该上下文变量定位 Agent 专属记忆表
    from server.core.tools.graph_tools import set_current_agent_id

    set_current_agent_id(agent_id)

    # 伴生C3 修复：ensure_session / add_message 均为同步 sqlite 直调，
    # 改走异步变体（run_io 有界 IO 池），不再阻塞事件循环
    session_id = await ensure_agent_session_async(context_mgr, agent_id, agent_config["name"])

    history = await load_history_snapshot(context_mgr, session_id)
    await context_mgr.add_message_async(session_id=session_id, role="user", content=user_message)

    memory_context = await retrieve_memory_context(
        agent_config, memory_mgr, user_message, session_id
    )

    return ChatContext(
        agent_config=agent_config,
        context_mgr=context_mgr,
        llm=llm,
        session_id=session_id,
        memory_context=memory_context,
        history=history,
        # 动机 v2：生成前构造轮次上下文并取一次仲裁结果（失败/未启用均为零注入）
        steer_ctx=create_steer_context(agent_id=agent_id, session_id=session_id, entry=entry),
    )


async def _process_tool_calls(tool_calls_buffer, messages, llm, steer_ctx=None):
    from server.core.tools.builtin import execute_tool_calls_async

    await execute_tool_calls_async(tool_calls_buffer, messages)

    # 动机 v2 R2：工具结果先作为新观测发布并推进 state_version，再为下一轮预检
    steer_ctx = steer_ctx if steer_ctx is not None else _STEER_CTX.get()
    steer = None
    if steer_ctx is not None:
        await steer_ctx.on_tool_results(tool_calls_buffer)
        steer = await steer_ctx.round(int(getattr(steer_ctx, "generation_round", 1)) + 1)

    response = await llm.chat(
        messages=messages, stream=False, **steer_request_fields(llm, steer)
    )
    raise_for_llm_error(response)
    return response


def _record_live_feedback(text: str, prompt: str, session_id: str) -> None:
    """在 AI 回复产生处记录「上一轮回复」到隐式反馈追踪器（增量接入，静默降级）。"""
    try:
        from server.services.live_feedback import get_live_feedback_tracker

        get_live_feedback_tracker().record_ai_response(text, prompt=prompt)
    except Exception as e:  # 记录失败不影响聊天主路径
        logger.warning(f"live_feedback 回复记录降级: {e}")


def register_chat_handlers(manager: "WebSocketManager"):
    """将聊天（普通/流式/多模态）处理器注册到 WebSocket 管理器。"""
    _manager = manager

    async def handle_chat_message(websocket, message, client_id):
        request_id = message.get("request_id", "")
        data = message.get("data", {})

        try:
            agent_id = data.get("agent_id", "default")
            text = data.get("text", "")
            images = data.get("images")

            ctx = await _build_chat_context(agent_id, text, _manager, client_id, request_id, ChatActions.MESSAGE, entry="E08")
            if not ctx:
                return

            # 动机 v2：注入前取一次仲裁结果（shadow/observe/off 时 prompt_state=None）
            if ctx.steer_ctx is not None:
                _STEER_CTX.set(ctx.steer_ctx)
                await ctx.steer_ctx.prepare()
            messages = build_messages(
                ctx.agent_config, ctx.context_mgr, ctx.session_id, text, ctx.memory_context,
                images, history=ctx.history,
                motivation_context=ctx.steer_ctx.prompt_state if ctx.steer_ctx else None,
            )
            tools = get_tools_for_agent()

            # 动机 v2 R1：首轮 generation_round=1 申请当轮 steer
            steer = await ctx.steer_ctx.round(1) if ctx.steer_ctx is not None else None
            response = await ctx.llm.chat(
                messages=messages, stream=False, tools=tools,
                **steer_request_fields(ctx.llm, steer),
            )
            raise_for_llm_error(response)

            final_response = response.content
            if hasattr(response, "tool_calls") and response.tool_calls:
                response = await _process_tool_calls(response.tool_calls, messages, ctx.llm)
                final_response = response.content

            # 动作预设展开（Task 4.2）：下发/落库前将 [action:预设名] 展开为标签序列，
            # 保证前端展示与历史存储一致
            final_response = expand_action_presets(final_response, agent_id)

            _record_live_feedback(final_response, text, ctx.session_id)

            await ctx.context_mgr.add_message_async(session_id=ctx.session_id, role="assistant", content=final_response)

            await _manager.send_message(client_id, create_response(
                request_id=request_id,
                action=ChatActions.MESSAGE,
                data={
                    "content": final_response,
                    "session_id": ctx.session_id,
                    "tokens_used": (response.usage or {}).get("total_tokens", 0),
                }
            ))
        except Exception as e:
            logger.error(f"Chat message error: {e}")
            await _manager.send_message(client_id, create_error(
                request_id=request_id,
                action=ChatActions.MESSAGE,
                code="CHAT_ERROR",
                message=str(e)
            ))

    async def handle_chat_stream(websocket, message, client_id):
        request_id = message.get("request_id", "")
        data = message.get("data", {})

        try:
            agent_id = data.get("agent_id", "default")
            text = data.get("text", "")

            ctx = await _build_chat_context(agent_id, text, _manager, client_id, request_id, ChatActions.STREAM, entry="E09")
            if not ctx:
                return

            if ctx.steer_ctx is not None:
                _STEER_CTX.set(ctx.steer_ctx)
                await ctx.steer_ctx.prepare()
            messages = build_messages(
                ctx.agent_config, ctx.context_mgr, ctx.session_id, text, ctx.memory_context,
                history=ctx.history,
                motivation_context=ctx.steer_ctx.prompt_state if ctx.steer_ctx else None,
            )
            tools = get_tools_for_agent()

            state = ChatStreamState()
            chunk_index = 0
            async for chunk in generate_chat_stream(
                ctx.llm, messages, ctx.agent_config, tools=tools, state=state,
                steer_ctx=ctx.steer_ctx,
            ):
                if chunk.get("type") == "error":
                    raise LLMError("模型请求失败，请稍后重试")
                if chunk.get("type") == "content":
                    await _manager.send_message(client_id, create_stream(
                        request_id=request_id, action=ChatActions.STREAM,
                        chunk_index=chunk_index, data={"content": chunk["content"]},
                        is_final=False,
                    ))
                    chunk_index += 1
            full_response = state.accumulated_response

            if full_response:
                # 动作预设展开（Task 4.2）：落库前展开 [action:预设名]，保证历史恢复
                # 展示与前端标签驱动一致（流式增量已按原样下发，展开作用于最终完整文本）
                full_response = expand_action_presets(full_response, agent_id)
                _record_live_feedback(full_response, text, ctx.session_id)
                await ctx.context_mgr.add_message_async(session_id=ctx.session_id, role="assistant", content=full_response)

            await _manager.send_message(client_id, create_stream(
                request_id=request_id,
                action=ChatActions.STREAM,
                chunk_index=chunk_index,
                data={},
                is_final=True
            ))
            _manager.increment_llm_count()

        except Exception as e:
            logger.error(f"Chat stream error: {e}", exc_info=True)
            await _manager.send_message(client_id, create_error(
                request_id=request_id,
                action=ChatActions.STREAM,
                code="CHAT_STREAM_ERROR",
                message=str(e)
            ))

    async def handle_chat_multimodal(websocket, message, client_id):
        request_id = message.get("request_id", "")
        data = message.get("data", {})

        try:
            agent_id = data.get("agent_id", "default")
            text = data.get("text", "")
            images = data.get("images")

            ctx = await _build_chat_context(agent_id, text, _manager, client_id, request_id, ChatActions.MULTIMODAL, entry="E10")
            if not ctx:
                return

            if ctx.steer_ctx is not None:
                _STEER_CTX.set(ctx.steer_ctx)
                await ctx.steer_ctx.prepare()
            messages = build_messages(
                ctx.agent_config, ctx.context_mgr, ctx.session_id, text, ctx.memory_context,
                images, history=ctx.history,
                motivation_context=ctx.steer_ctx.prompt_state if ctx.steer_ctx else None,
            )
            tools = get_tools_for_agent()

            steer = await ctx.steer_ctx.round(1) if ctx.steer_ctx is not None else None
            response = await ctx.llm.chat(
                messages=messages, stream=False, tools=tools,
                **steer_request_fields(ctx.llm, steer),
            )
            raise_for_llm_error(response)

            final_response = response.content
            if hasattr(response, "tool_calls") and response.tool_calls:
                response = await _process_tool_calls(response.tool_calls, messages, ctx.llm)
                final_response = response.content

            # 动作预设展开（Task 4.2）：下发/落库前将 [action:预设名] 展开为标签序列，
            # 保证前端展示与历史存储一致
            final_response = expand_action_presets(final_response, agent_id)

            _record_live_feedback(final_response, text, ctx.session_id)

            await ctx.context_mgr.add_message_async(session_id=ctx.session_id, role="assistant", content=final_response)

            await _manager.send_message(client_id, create_response(
                request_id=request_id,
                action=ChatActions.MULTIMODAL,
                data={
                    "content": final_response,
                    "session_id": ctx.session_id,
                    "tokens_used": (response.usage or {}).get("total_tokens", 0),
                }
            ))
        except Exception as e:
            logger.error(f"Chat multimodal error: {e}")
            await _manager.send_message(client_id, create_error(
                request_id=request_id,
                action=ChatActions.MULTIMODAL,
                code="CHAT_MULTIMODAL_ERROR",
                message=str(e)
            ))

    manager.register_action_handler(ChatActions.MESSAGE, handle_chat_message)
    manager.register_action_handler(ChatActions.STREAM, handle_chat_stream)
    manager.register_action_handler(ChatActions.MULTIMODAL, handle_chat_multimodal)
