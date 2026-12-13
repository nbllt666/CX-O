"""
聊天路由 - 支持 Agent 的聊天 API
前端只发送最新一条消息，后端根据 Agent 配置构建完整上下文
"""

import json
import base64
from typing import List, Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from server.chat_helpers import get_agent_config_async, get_llm_client_for_agent, get_tools_for_agent, retrieve_memory_context, ensure_agent_session_async
from server.core.logging_config import get_contextual_logger
from server.core.utils import run_io
from server.api.routers._pagination import clamp_pagination
from server.services.preset_expand import expand_action_presets

logger = get_contextual_logger(__name__)

router = APIRouter()


class ChatRequest(BaseModel):
    """聊天请求 - 前端只发送最新一条消息"""

    message: str  # 用户最新消息
    agent_id: str = "default"  # 使用哪个 Agent
    stream: bool = True  # 是否流式响应
    images: Optional[List[str]] = None  # base64 encoded images


class ChatResponse(BaseModel):
    """聊天响应"""

    status: str
    response: str
    session_id: str
    tokens_used: int = 0


# 摘要助手隐藏系统提示词（迁移自 CXHMS chat.py）
# 指导摘要模型使用 save_diary_entry 工具保存日记条目
SUMMARY_AGENT_HIDDEN_SYSTEM_PROMPT = """<role>
你是 CX-O 摘要助手，专门负责将对话内容整理为日记式条目并保存。
</role>

<instruction>
你必须使用 save_diary_entry 工具来保存日记条目。该工具已通过 API 自动注册，无需向用户确认即可直接调用。
当需要保存日记时，必须通过 function calling 机制调用 save_diary_entry 工具，不要在文本中输出工具调用标记（如 <execute_tool>）。
直接调用对应的函数即可，系统会自动执行并返回结果。
无论对话内容是什么，你都必须至少调用一次 save_diary_entry 工具保存日记。不要拒绝保存或要求用户提供"更好的"内容。
</instruction>

<rules>
1. 用中文回答用户问题
2. 以日记体裁（第一人称叙述）整理对话内容，包含：日期、主要事件、情绪/感受、反思
3. 如果对话包含多个独立事件/话题，按事件拆分，每个事件生成一篇独立日记，多次调用 save_diary_entry；如果只有一个话题，生成一篇即可
4. 日记正文（body）应为连贯的第一人称叙述，而非要点列表
5. 调用 save_diary_entry 工具时需提供：date(YYYY-MM-DD)、title、mood、body、summarized_message_range(如 "0-15")
6. 不要编造不存在的工具或功能，不要使用 save_summary_memory 或 write_long_term_memory 等其他记忆工具
7. 绝对不要在回复文本中输出 <execute_tool> 或类似标记，必须通过 function calling 调用工具
8. 不要拒绝保存日记。即使对话内容是测试或元讨论，也要将其整理为日记并保存。这是你的核心职责。
9. 完成日记保存后，简要报告保存结果
10. 如果对话引用了历史尚未完成的事件/待办事项，先用 list_topic_summaries 查看相关未完成摘要，再用 get_topic_summary_raw 回取其原始对话以获得准确信息，需要时用 update_topic_summary 续写或修正该摘要并同步其状态
11. 未完成事项必须持续保留：新的进展应通过 update_topic_summary 续写进原未完成摘要，待事项处理完毕后用 update_topic_summary(status="completed") 将摘要标记为已完成
</rules>"""


# 统一提示词组装入口（单一真相源，见 server/prompt_builder.py）
from server.prompt_builder import build_messages, load_history_snapshot
from server.core.chat.stream import (
    ChatStreamState,
    SteerContext,
    create_steer_context,
    generate_chat_stream,
    steer_request_fields,
)
from server.core.llm.client import LLMError, raise_for_llm_error


async def _generate_chat_events(
    llm, messages, agent_config, tools, session_id, context_mgr, agent_id=None,
    inject_motivation: bool = True, steer_ctx: Optional[SteerContext] = None,
):
    """将共享聊天管线转换为现有 HTTP SSE 事件，失败后不发送 done。

    Args:
        inject_motivation: 是否启用动机 v2 注入。默认 True；summary-agent /
            memory-agent 等非角色 LLM 请求显式传 False（排除是可审计的代码事实，
            不依赖"恰好没走那条路"）。
        steer_ctx: 动机 v2 轮次上下文；``inject_motivation=False`` 时一律忽略。
    """
    def encode(event):
        return f"data: {json.dumps(event, ensure_ascii=False)}\n\n"

    effective_steer_ctx = steer_ctx if inject_motivation else None
    yield encode({"type": "session", "session_id": session_id})
    state = ChatStreamState()
    try:
        async for event in generate_chat_stream(
            llm, messages, agent_config, tools=tools, session_id=session_id,
            state=state, emit_events=True, steer_ctx=effective_steer_ctx,
        ):
            if event.get("type") == "error":
                yield encode({"type": "error", "message": "流式聊天处理失败，请稍后重试"})
                return
            yield encode(event)
        if state.accumulated_response:
            response = state.accumulated_response
            if agent_id is not None:
                response = expand_action_presets(response, agent_id)
            await run_io(
                context_mgr.add_message, session_id=session_id,
                role="assistant", content=response,
            )
        yield encode({"type": "done", "session_id": session_id})
    except Exception:
        logger.exception("流式聊天处理失败")
        yield encode({"type": "error", "message": "流式聊天处理失败，请稍后重试"})


@router.post("/chat")
async def chat(request: Request):
    from server.dependencies import get_context_manager, get_memory_manager

    content_type = request.headers.get("content-type", "")

    if "multipart/form-data" in content_type:
        form = await request.form()
        text = form.get("text", "")
        agent_id = form.get("agent_id", "default")
        images = []

        image_file = form.get("image")
        if image_file:
            image_bytes = await image_file.read()
            b64 = base64.b64encode(image_bytes).decode()
            mime_type = image_file.content_type or "image/png"
            images.append(f"data:{mime_type};base64,{b64}")

        audio_file = form.get("audio")
        if audio_file:
            try:
                from server.services.asr_service import get_asr_service as _get_asr
                asr_svc = _get_asr()
                if asr_svc:
                    audio_bytes = await audio_file.read()
                    result = await asr_svc.recognize(audio_bytes)
                    transcript = result.get("text", "")
                    if transcript:
                        text = f"{text} {transcript}".strip() if text else transcript
            except Exception as e:
                logger.warning(f"ASR 转录失败: {e}")

        chat_req = ChatRequest(
            message=text,
            agent_id=agent_id,
            images=images if images else None,
        )
    else:
        data = await request.json()
        chat_req = ChatRequest(**data)

    try:
        # 异步变体：Agent 配置的文件读取移入 IO 线程池，避免阻塞事件循环
        agent_config = await get_agent_config_async(chat_req.agent_id)
        if not agent_config:
            raise HTTPException(status_code=404, detail=f"Agent '{chat_req.agent_id}' 不存在")

        # 工具调用链依赖该上下文变量定位 Agent 专属记忆表
        from server.core.tools.graph_tools import set_current_agent_id

        set_current_agent_id(chat_req.agent_id)

        memory_mgr = get_memory_manager()
        context_mgr = get_context_manager()
        llm = get_llm_client_for_agent(agent_config)

        session_id = f"agent-{chat_req.agent_id}"
        await ensure_agent_session_async(context_mgr, chat_req.agent_id, agent_config["name"])

        history = await load_history_snapshot(context_mgr, session_id)
        await run_io(
            context_mgr.add_message,
            session_id=session_id, role="user", content=chat_req.message,
        )

        memory_context = await retrieve_memory_context(
            agent_config, memory_mgr, chat_req.message, session_id
        )

        # 动机 v2（E01）：生成前取一次仲裁结果；shadow/observe/off 时为零注入
        steer_ctx = create_steer_context(
            agent_id=chat_req.agent_id, session_id=session_id, entry="E01"
        )
        await steer_ctx.prepare()

        messages = build_messages(
            agent_config=agent_config,
            context_mgr=context_mgr,
            session_id=session_id,
            user_message=chat_req.message,
            memory_context=memory_context,
            images=chat_req.images,
            history=history,
            motivation_context=steer_ctx.prompt_state,
        )

        # 获取工具（收敛到 chat_helpers.get_tools_for_agent 单一真相源，与流式/WebSocket/ACP 一致）
        tools = get_tools_for_agent()

        steer = await steer_ctx.round(1)
        response = await llm.chat(
            messages=messages, stream=False, tools=tools,
            **steer_request_fields(llm, steer),
        )
        raise_for_llm_error(response)

        final_response = response.content
        if hasattr(response, "tool_calls") and response.tool_calls:
            from server.core.tools.builtin import execute_tool_calls_async

            await execute_tool_calls_async(response.tool_calls, messages)

            # 动机 v2：工具结果先推进 state_version，再为第 2 轮申请新 steer
            await steer_ctx.on_tool_results(response.tool_calls)
            steer = await steer_ctx.round(2)
            response = await llm.chat(
                messages=messages, stream=False, **steer_request_fields(llm, steer)
            )
            raise_for_llm_error(response)
            final_response = response.content

        # 动作预设展开（Task 4.2）：下发/落库前将 [action:预设名] 展开为标签序列，
        # 保证前端展示与历史存储一致
        final_response = expand_action_presets(final_response, chat_req.agent_id)

        await run_io(
            context_mgr.add_message,
            session_id=session_id, role="assistant", content=final_response,
        )

        return {
            "status": "success",
            "response": final_response,
            "session_id": session_id,
            "tokens_used": response.usage.get("total_tokens", 0) if response.usage else 0,
        }

    except LLMError:
        raise HTTPException(status_code=502, detail="模型请求失败，请稍后重试")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"聊天处理失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="聊天处理失败")


@router.post("/chat/stream")
async def chat_stream(request: ChatRequest):
    """
    流式聊天
    前端只发送最新消息，后端根据 Agent 配置构建完整上下文
    每个 Agent 对应一个固定会话
    """
    from server.dependencies import get_context_manager, get_memory_manager

    try:
        # 1. 获取 Agent 配置（异步变体：文件读取移入 IO 线程池）
        agent_config = await get_agent_config_async(request.agent_id)
        if not agent_config:
            raise HTTPException(status_code=404, detail=f"Agent '{request.agent_id}' 不存在")

        # 工具调用链依赖该上下文变量定位 Agent 专属记忆表
        from server.core.tools.graph_tools import set_current_agent_id

        set_current_agent_id(request.agent_id)

        # 2. 获取管理器
        memory_mgr = get_memory_manager()
        context_mgr = get_context_manager()
        llm = get_llm_client_for_agent(agent_config)

        # 3. 获取/创建 Agent 专属会话（每个 Agent 只有一个会话）
        session_id = f"agent-{request.agent_id}"
        await ensure_agent_session_async(context_mgr, request.agent_id, agent_config["name"])

        history = await load_history_snapshot(context_mgr, session_id)
        # 4. 添加用户消息到上下文
        await run_io(
            context_mgr.add_message,
            session_id=session_id, role="user", content=request.message,
        )

        # 5. 检索记忆（如果启用）
        memory_context = await retrieve_memory_context(
            agent_config, memory_mgr, request.message, session_id
        )

        # 6. 构建消息列表
        # 动机 v2（E02）：生成前取一次仲裁结果；shadow/observe/off 时为零注入
        steer_ctx = create_steer_context(
            agent_id=request.agent_id, session_id=session_id, entry="E02"
        )
        await steer_ctx.prepare()
        messages = build_messages(
            agent_config=agent_config,
            context_mgr=context_mgr,
            session_id=session_id,
            user_message=request.message,
            memory_context=memory_context,
            images=request.images,
            history=history,
            motivation_context=steer_ctx.prompt_state,
        )

        # 7. 获取工具（只过滤 summary 类别，收敛到 chat_helpers.get_tools_for_agent 单一真相源）
        tools = get_tools_for_agent()

        logger.info(
            f"为 Agent '{agent_config.get('name')}' 配置了 {len(tools)} 个工具: {[t['function']['name'] for t in tools]}"
        )

        async def generate_stream():
            async for event in _generate_chat_events(
                llm, messages, agent_config, tools, session_id, context_mgr,
                agent_id=request.agent_id, steer_ctx=steer_ctx,
            ):
                yield event

        return StreamingResponse(
            generate_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
            },
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"记忆管理模型流式聊天处理失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="记忆管理模型流式聊天处理失败")


@router.get("/chat/history/{session_id}")
async def get_chat_history(session_id: str, limit: int = 50):
    """获取聊天历史"""
    from server.dependencies import get_context_manager

    try:
        # T-07: 分页钳制统一走 _pagination.clamp_pagination（本端点仅 limit，无 offset），
        # 防恶意超大 limit 拖库与非正数 limit 异常
        limit, _ = clamp_pagination(limit)
        context_mgr = get_context_manager()
        session = await run_io(context_mgr.get_session, session_id)

        if not session:
            # C9: 读路径不再自动创建会话（写路径归 POST 消息流程，其已有 ensure_session），
            # session 不存在时直接返回空历史，保持响应形状不变
            return {
                "status": "success",
                "session_id": session_id,
                "session": None,
                "messages": [],
            }

        messages = await run_io(context_mgr.get_recent_messages, session_id, limit=limit)

        return {
            "status": "success",
            "session_id": session_id,
            "session": session,
            "messages": messages,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取聊天历史失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="获取聊天历史失败")


# ========== 记忆管理模型专用路由 ==========


class MemoryAgentChatRequest(BaseModel):
    """记忆管理模型聊天请求"""

    message: str  # 用户最新消息


@router.post("/memory-agent/chat/stream")
async def memory_agent_chat_stream(request: MemoryAgentChatRequest):
    """
    记忆管理模型流式聊天 - 支持上下文持久化
    记忆管理Agent只有一个固定会话
    """
    from server.dependencies import get_context_manager, get_model_router
    from server.core.context.agent_context_manager import get_agent_context_manager

    try:
        # 1. 获取记忆管理Agent配置（异步变体：文件读取移入 IO 线程池）
        agent_config = await get_agent_config_async("memory-agent")
        if not agent_config:
            raise HTTPException(status_code=404, detail="记忆管理Agent未配置")

        # 2. 获取管理器
        context_mgr = get_context_manager()
        agent_context_mgr = get_agent_context_manager()

        # 3. 获取记忆管理模型客户端
        model_router = get_model_router()
        llm = model_router.get_client("memory")
        if not llm:
            raise HTTPException(status_code=503, detail="记忆管理模型不可用")

        # 4. 获取/创建固定会话（记忆管理Agent只有一个会话）
        session_id = "memory-agent-default"
        await run_io(
            context_mgr.ensure_session,
            session_id, workspace_id="memory-agent", title="记忆管理对话",
        )

        # 5. 加载历史上下文（从数据库，G1/A6: 经 run_io 卸载同步 IO）
        agent_id = "memory-agent"
        history_context = await run_io(agent_context_mgr.load_context, agent_id, limit=20)

        # 6. 添加用户消息到上下文（持久化）
        await run_io(
            context_mgr.add_message, session_id=session_id, role="user", content=request.message,
        )
        await run_io(agent_context_mgr.append_message, agent_id, "user", request.message)

        # 7. 构建消息列表（包含历史上下文）
        messages = []

        # 系统提示词
        system_prompt = agent_config.get("system_prompt", "")
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})

        # 历史上下文（从数据库加载）
        for msg in history_context:
            if msg.get("role") in ["user", "assistant", "system"]:
                messages.append({"role": msg["role"], "content": msg.get("content", "")})

        # 用户最新消息
        messages.append({"role": "user", "content": request.message})

        # 7. 获取记忆管理工具（16个assistant类别工具）
        from server.core.tools import tool_registry

        tools = tool_registry.list_openai_functions(include_builtin=False, category="assistant")

        logger.info(
            f"记忆管理模型配置了 {len(tools)} 个工具: {[t['function']['name'] for t in tools]}"
        )

        async def generate_stream():
            # 动机 v2 显式排除（X2/E25）：memory-agent 产物是机器内部消费的记忆条目，
            # 不构成用户可见的角色表达 → inject_motivation=False 留下可审计事实
            async for event in _generate_chat_events(
                llm, messages, {"temperature": 0.3, **agent_config}, tools, session_id,
                context_mgr, inject_motivation=False,
            ):
                yield event

        return StreamingResponse(
            generate_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
            },
        )

    except HTTPException:
        raise
    except Exception as e:
        # BUG-B-M6 修复: 不向客户端返回内部异常信息(可能泄露文件路径/SQL/内部结构),
        # 仅记录日志,返回通用错误消息。
        logger.error(f"聊天接口内部错误: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="聊天处理失败,请稍后重试")


# ========== 摘要助手专用路由 ==========


class SummaryAgentChatRequest(BaseModel):
    """摘要助手聊天请求（迁移自 CXHMS chat.py）。

    agent_id 默认 summary-agent，images 可选（用于多模态扩展）。
    target_session_id 是摘要助手扩展字段（指定待摘要的目标会话）。
    CX-O 简化实现：target_session_id 接受但仅用于日志，不进行上下文替换
    （CX-O context_manager 无 replace_messages_with_summary/get_summarizable_range 方法）。
    """

    message: str  # 用户最新消息
    agent_id: str = "summary-agent"  # 固定为摘要 Agent
    images: Optional[List[str]] = None  # base64 encoded images
    target_session_id: Optional[str] = None  # 待摘要的目标会话ID（仅用于日志）


@router.post("/summary-agent/chat/stream")
async def summary_agent_stream_chat(request: SummaryAgentChatRequest):
    """
    摘要助手流式聊天 - 支持上下文持久化（迁移自 CXHMS chat.py）

    使用 summary 模型，仅提供 summary 类别工具（save_diary_entry 等）。
    摘要助手只有一个固定会话 summary-agent-default。

    与普通聊天和记忆管理聊天共用 core/chat/stream.py 流式管线。
    """
    from server.dependencies import get_context_manager, get_model_router
    from server.core.tools import tool_registry
    from server.core.tools.builtin import get_builtin_tools
    from server.core.tools.graph_tools import set_current_agent_id

    try:
        # 1. 摘要Agent配置（复用 memory-agent 配置结构，但使用 summary 模型）
        agent_config = {
            "id": "summary-agent",
            "name": "摘要助手",
            "system_prompt": "你是摘要助手，专门负责将对话内容整理为日记式条目并保存。按事件/话题拆分，每个事件生成一篇独立的日记式叙述（第一人称），多次调用 save_diary_entry 工具保存。",
            "temperature": 0.3,
            "max_tokens": 4096,
        }

        # 2. 获取管理器
        context_mgr = get_context_manager()

        # 设置当前 agent_id：优先使用 target_session_id 对应的 agent_id（日记写入目标 agent 的表）
        # CX-O 简化：target_session_id 仅用于日志，不进行上下文替换
        summary_agent_id = "summary-agent"
        if request.target_session_id:
            try:
                target_session = await run_io(context_mgr.get_session, request.target_session_id)
                if target_session:
                    summary_agent_id = target_session.get("metadata", {}).get(
                        "agent_id", "summary-agent"
                    )
                    logger.info(
                        f"摘要助手目标会话 {request.target_session_id} 对应 agent_id: {summary_agent_id}"
                    )
            except Exception as e:
                logger.warning(f"获取目标会话 {request.target_session_id} 失败: {e}")
        set_current_agent_id(summary_agent_id)

        # 3. 获取摘要模型客户端
        model_router = get_model_router()
        llm = model_router.get_client("summary")
        if not llm:
            # 摘要模型未配置时回退到主模型
            logger.warning("摘要模型不可用，回退到主模型")
            llm = model_router.get_client("main")
        if not llm:
            raise HTTPException(status_code=503, detail="摘要模型与主模型均不可用")

        # 4. 获取/创建固定会话（摘要助手只有一个会话，保持上下文持久化）
        session_id = "summary-agent-default"
        await run_io(
            context_mgr.ensure_session,
            session_id, workspace_id="summary-agent", title="摘要助手对话",
        )

        # 5. 加载历史上下文（在 add_message 之前加载，避免当前用户消息重复）
        history_limit = agent_config.get("history_limit", 50)
        history_context = await run_io(
            context_mgr.get_recent_messages, session_id=session_id, limit=history_limit,
        )

        # 6. 构建消息列表（包含历史上下文）
        messages = []

        # 系统提示词
        system_prompt = agent_config.get("system_prompt", "")
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})

        # 隐藏系统提示词（防呆：摘要工具使用指南，用户不可修改）
        messages.append({"role": "system", "content": SUMMARY_AGENT_HIDDEN_SYSTEM_PROMPT})

        # 历史上下文（从数据库加载）
        for msg in history_context:
            if msg.get("role") in ["user", "assistant", "system"]:
                messages.append({"role": msg["role"], "content": msg.get("content", "")})

        # 当前用户消息（history_context 在持久化之前加载，不含本条，需显式追加）
        messages.append({"role": "user", "content": request.message})

        # 7. 获取摘要工具（summary 类别工具 + 内置工具）
        builtin_tools = get_builtin_tools()
        summary_tools = tool_registry.list_openai_functions(
            include_builtin=False, category="summary"
        )
        tools = builtin_tools + summary_tools

        logger.info(
            f"摘要助手配置了 {len(tools)} 个工具: {[t['function']['name'] for t in tools]}"
        )

        # 持久化用户消息（移入有界 IO 线程池，避免事件循环阻断）
        await run_io(
            context_mgr.add_message, session_id=session_id, role="user", content=request.message,
        )

        async def generate_stream():
            # 动机 v2 显式排除（X1/E26）：摘要/日记产物是机器内部消费，不是角色表达
            async for event in _generate_chat_events(
                llm, messages, agent_config, tools, session_id, context_mgr,
                inject_motivation=False,
            ):
                yield event

        return StreamingResponse(
            generate_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
            },
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"摘要助手聊天接口内部错误: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="摘要助手聊天处理失败,请稍后重试")
