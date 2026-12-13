"""
CX-O-SERVER 统一入口
整合 Gateway + Backend + ASR + TTS 为单体服务
"""
from __future__ import annotations

import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

# ============================================================================
# httpx Windows 代理性能补丁（必须在任何 httpx 导入前执行）
# ============================================================================
# 问题：httpx 0.28.1 在 Windows 上默认读取系统代理（IE 注册表），
#   对 127.0.0.1 请求会走代理返回 502 且耗时 23s；
#   单独 trust_env=False 仍耗时 7.8s（httpx 内部代理检测残留）；
#   必须 trust_env=False + proxy=None 同时设置才能降到 14ms（与 requests 一致）。
# 修复：monkey-patch httpx.AsyncClient.__init__，强制注入两个参数。
# 影响：所有 httpx.AsyncClient 调用（model_router/llm/client/tts_service 等）
#   自动获得正确配置，无需逐处修改 13+ 处调用点。
# 验证：requests 35ms / httpx patched 14ms / httpx 默认 23553ms(502)
import httpx as _httpx_patch_target

_orig_async_client_init = _httpx_patch_target.AsyncClient.__init__


def _patched_async_client_init(self, *args, **kwargs):
    # 强制禁用 Windows 系统代理检测，仅对本地回环和内网服务有意义
    kwargs.setdefault("trust_env", False)
    # httpx 0.28+ 用 proxy（单数），旧版用 proxies（复数）
    if "proxy" not in kwargs and "proxies" not in kwargs:
        kwargs["proxy"] = None
    return _orig_async_client_init(self, *args, **kwargs)


_httpx_patch_target.AsyncClient.__init__ = _patched_async_client_init
# 同步客户端也补丁（httpx.Client）
_orig_client_init = _httpx_patch_target.Client.__init__


def _patched_client_init(self, *args, **kwargs):
    kwargs.setdefault("trust_env", False)
    if "proxy" not in kwargs and "proxies" not in kwargs:
        kwargs["proxy"] = None
    return _orig_client_init(self, *args, **kwargs)


_httpx_patch_target.Client.__init__ = _patched_client_init
# ============================================================================

import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from server.config import get_settings
from server.dependencies import ServiceState, set_service_state
from server.core.lifecycle import init_service, shutdown_service

logger = logging.getLogger(__name__)

# lifespan 后台任务强引用集：防止 asyncio.create_task 的任务被 GC 中途回收
# （Python 文档要求持引用），任务完成时自动移除。
_lifespan_background_tasks: set[asyncio.Task] = set()


async def _shutdown_dream_autonomy(services: Any, logger_: Any) -> None:
    """dream/autonomy 生命周期补全关闭清单（Task 6.4，供 lifespan shutdown 复用）。

    顺序：autonomy engine stop → flush_physio_store()（引擎全停后强制落盘生理存储
    节流窗口内的脏数据）。旧 DreamEngine 已随 sync-cxd-dreamtalk 下线，不再有
    梦境引擎关闭钩子。每个清理项独立经 shutdown_service try-except 隔离，单项失败
    不影响其余清理。引擎引用取自 services 装配返回值（未装配/未启用时为 None，跳过）。
    模块级函数便于单测注入 fake 断言调用。
    """
    autonomy_engine = getattr(services, "autonomy_engine", None)
    if autonomy_engine is not None:
        await shutdown_service("自主系统引擎", autonomy_engine.stop, logger_=logger_)

    async def _flush_physio():
        from server.autonomy.main import flush_physio_store

        flush_physio_store()

    await shutdown_service("生理信号存储flush", _flush_physio, logger_=logger_)


def _parse_mode_weights(raw: str) -> Any:
    """解析 DreamTalk 自动模式权重字符串（memory=0.5,wild=0.3,dreamless=0.2）。

    非法片段/缺失键/非数值一律回退默认 ``ModeWeights()``；解析成功时经
    ``sanitized()`` 负值归零，避免脏配置阻断启动。
    """
    from server.autonomy.dreamtalk.core.modes import ModeWeights

    try:
        parsed: dict[str, float] = {}
        for item in str(raw or "").split(","):
            if "=" not in item:
                continue
            key, value = item.split("=", 1)
            key = key.strip()
            if key in ("memory", "wild", "dreamless"):
                parsed[key] = float(value)
        if len(parsed) == 3:
            return ModeWeights(**parsed).sanitized()
    except (TypeError, ValueError):
        pass
    return ModeWeights()


def _chapter_rule_mapping(chapters: Any) -> dict[str, Any]:
    """把 ``dreamtalk.chapters`` 配置节归一为 ``ChapterRule.from_mapping`` 认得的映射。

    ``emotion_threshold``（配置键）与 ``emotion_turn_threshold``（章节规则字段）名称不同，
    在此就地收敛，避免装配点两处各写一套键名。``None`` / 非映射返回空映射。
    """
    if chapters is None:
        return {}
    raw = chapters.model_dump() if hasattr(chapters, "model_dump") else dict(chapters or {})
    if not raw:
        return {}
    return {
        "enabled": bool(raw.get("enabled", False)),
        "turns_per_chapter": raw.get("turns_per_chapter", 4),
        "plot_markers": list(raw.get("plot_markers") or ()),
        "emotion_turn_threshold": raw.get("emotion_threshold", 0.45),
    }


def _build_affect_client() -> Any:
    """装配 CX-S 受保护判定客户端（基址取 ``autonomy.motivation_v2.cx_s_base_url``）。

    装配失败（配置缺失/损坏）返回 ``None``：章节判定退化为"来源不可用"，不阻断启动。
    客户端本身不发起网络，构造无副作用；判定失败由调用点按降级路径处理。
    """
    try:
        from server.autonomy.core.affect.client import AffectClient

        autonomy = getattr(get_settings().config, "autonomy", None)
        section = getattr(autonomy, "motivation_v2", None)
        base_url = str(getattr(section, "cx_s_base_url", "") or "") or "http://127.0.0.1:8082"
        return AffectClient(base_url=base_url)
    except Exception as exc:  # noqa: BLE001 - 客户端装配失败不得阻断启动
        logger.warning(f"章节判定 CX-S 客户端装配失败，判定按不可用处理: {exc}")
        return None


def _normalize_chapter_decision(decision: Any) -> dict[str, Any] | None:
    """把 CX-S ``Decision`` 归一为章节判定四件套；缺方向即视为无判定（不伪造）。

    ``direction`` 取 ``dir_id``（与 ``direction_ref`` 同源），无 ``dir_id`` 时回落情绪词；
    ``knob`` 取 CX-S 已解析的 ``knob.emotion_intensity``（0~1），缺失时用 ``intensity``。
    """
    if not isinstance(decision, dict):
        return None
    direction = decision.get("dir_id") or decision.get("emotion_word")
    if not isinstance(direction, str) or not direction.strip():
        return None
    intent = decision.get("intent")
    intent_id = None
    if isinstance(intent, dict):
        raw_intent_id = intent.get("intent_id")
        intent_id = str(raw_intent_id) if raw_intent_id else None
    knob_info = decision.get("knob")
    raw_knob = knob_info.get("emotion_intensity") if isinstance(knob_info, dict) else None
    try:
        knob = float(raw_knob if raw_knob is not None else decision.get("intensity") or 0.0)
    except (TypeError, ValueError):
        knob = 0.0
    try:
        intensity = float(decision.get("intensity") or 0.0)
    except (TypeError, ValueError):
        intensity = 0.0
    return {
        "direction": direction.strip(),
        "intensity": max(0.0, min(1.0, intensity)),
        "knob": max(0.0, min(1.0, knob)),
        "intent_id": intent_id,
    }


def _build_chapter_decider(affect_client: Any = None) -> Any:
    """构造章节判定 callable（``payload -> Mapping``）：判定与推理一律归 CX-S。

    判定顺序：

    1. CX-S 受保护判定端点（``AffectClient.decide`` → ``/v1/affect/decision``，与
       ``server.autonomy.core.affect.knob.DECISION_ENDPOINT`` 同一路径）——成功即返回
       CX-S 的 ``方向/强度/knob/intent_id``，标 ``source="cxs"``、``degraded=False``；
    2. CX-S 不可用（503/超时/拒绝）→ 回退 policy 的情绪标签口径（``(valence, arousal)``
       两轴均值定强度/旋钮），标 ``source="fallback_local"``、``degraded=True``；
    3. 未装配客户端 → 同上本地标签，标 ``source="unavailable"``；
    4. 无 episode 证据或任何异常 → 返回 ``None``，由 ``ChapterBinder`` 回退上一章 /
       空绑定，**绝不阻断**梦境生成。

    本地标签只作降级证据，**永不自称** ``source="cxs"``（严守"判定归 CX-S"）。
    """

    def _decide(payload: dict[str, Any]) -> Any:
        try:
            # 标签口径归 policy 所有（单一真相源），装配层不复刻阈值
            from server.autonomy.core.affect.policy import _emotion_label
            from server.services.emotion_instruction_service import get_affect_channel

            episode = get_affect_channel().current_episode()
        except Exception as exc:  # noqa: BLE001 - 判定通道不可用不得阻断梦境
            logger.debug(f"DreamTalk 章节判定通道不可用，按无判定处理: {exc}")
            return None
        if not isinstance(episode, dict) or not episode:
            return None
        try:
            valence = float(episode.get("valence") or 0.0)
            arousal = float(episode.get("arousal") or 0.0)
        except (TypeError, ValueError):
            return None
        intensity = max(0.0, min(1.0, (abs(valence) + abs(arousal)) / 2.0))
        local = {
            "direction": _emotion_label(valence, arousal),
            "intensity": intensity,
            "knob": intensity,
            "intent_id": None,
        }
        if affect_client is None:
            return {**local, "source": "unavailable", "degraded": True}
        chapter = payload.get("chapter") if isinstance(payload, dict) else None
        chapter_id = chapter.get("chapter_id") if isinstance(chapter, dict) else None
        try:
            decision = affect_client.decide(
                None,
                episode,
                knob=intensity,
                trace_id=f"dreamtalk-chapter:{chapter_id}" if chapter_id else "dreamtalk-chapter",
            )
        except Exception as exc:  # noqa: BLE001 - CX-S 不可用 → 本地降级，不阻断梦境
            logger.debug(f"章节判定 CX-S 不可用，回退本地标签: {exc}")
            return {**local, "source": "fallback_local", "degraded": True}
        remote = _normalize_chapter_decision(decision)
        if remote is None:
            return {**local, "source": "fallback_local", "degraded": True}
        return {**remote, "source": "cxs", "degraded": False}

    return _decide


def _build_chapter_injector() -> Any:
    """构造章节绑定发布 callable（接收章节记录字典），经既有 WS 通道广播。

    事件形状与 DreamTalk 既有事件一致：``{"type": "dream.chapter_bound", "data": <章节记录>}``
    （对齐 ``WSEventSink`` 的 ``事件名 + data`` 口径）。发布失败只降级，不影响梦境推进。
    """

    def _publish(record: dict[str, Any]) -> None:
        try:
            import asyncio

            from server.core.websocket.manager import get_websocket_manager

            coro = get_websocket_manager().broadcast(
                {"type": "dream.chapter_bound", "data": dict(record)}
            )
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                # 无事件循环（同步装配/测试）：就地执行，保证事件确实发出
                asyncio.run(coro)
                return
            loop.create_task(coro)
        except Exception as exc:  # noqa: BLE001 - 发布通道绝不阻断梦境链路
            logger.debug(f"DreamTalk 章节事件发布降级: {exc}")

    return _publish


def _dreamtalk_chapter_wiring(chapters: Any) -> dict[str, Any]:
    """组装 ``DreamTalkService`` 的章节注入参数（规则 + 判定 + 发布）。

    ``enabled=false``（默认）或规则构造失败时三项全 ``None``：装配结果与未接章节
    拐点时逐字等价（不注入判定、不发布事件）。开启时一次性构造，规则非法一律按
    ``ChapterRule`` 自身归一（不阻断启动）。
    """
    closed: dict[str, Any] = {
        "chapter_rule": None,
        "chapter_decider": None,
        "chapter_injector": None,
    }
    mapping = _chapter_rule_mapping(chapters)
    if not mapping.get("enabled"):
        return closed
    try:
        from server.autonomy.core.affect.dream_chapters import ChapterRule

        rule = ChapterRule.from_mapping(mapping)
    except Exception as exc:  # noqa: BLE001 - 章节规则不可用不得阻断启动
        logger.warning(f"DreamTalk 章节规则装配失败，按关闭处理: {exc}")
        return closed
    return {
        "chapter_rule": rule,
        "chapter_decider": _build_chapter_decider(_build_affect_client()),
        "chapter_injector": _build_chapter_injector(),
    }


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    logger.info("正在启动CX-O服务...")

    services = ServiceState()
    app.state.services = services
    set_service_state(services)

    from server.core.logging_config import get_contextual_logger, setup_logging

    log_file_config = getattr(settings.config, "logging", {})
    log_file = (
        log_file_config.get("file", "logs/app.log")
        if isinstance(log_file_config, dict)
        else "logs/app.log"
    )

    setup_logging(
        level=settings.config.system.log_level,
        log_file=log_file,
        max_bytes=(
            log_file_config.get("max_bytes", 10 * 1024 * 1024)
            if isinstance(log_file_config, dict)
            else 10 * 1024 * 1024
        ),
        backup_count=log_file_config.get("backup_count", 5) if isinstance(log_file_config, dict) else 5,
        structured=False,
        console_colors=True,
    )

    lifespan_logger = get_contextual_logger(__name__)

    # ---- 跨进程单 leader 判定（多 worker 后台服务去重，默认 workers=1 零侵入）----
    # 核心 HTTP 承载服务（model_router/memory/context/ASR/TTS/API）每个 worker 都要有，
    # 此处仅用于对「定时/后台/告警/预热」等全局副作用服务做单 leader 去重。
    # 基于 data/ 下文件锁，workers=1 时唯一进程必然拿到 leader；workers>1 时恰一个。
    from server.core.singleton import SingleLeaderGuard

    _workers = int(getattr(settings.system, "workers", 1) or 1)
    _multi_worker = _workers > 1
    _leader_path = getattr(settings.system, "leader_lock_path", "") or None
    leader_guard = SingleLeaderGuard(lock_path=_leader_path)
    _is_leader = leader_guard.acquire()
    if _multi_worker:
        lifespan_logger.info(
            "多 worker 模式已启用 (workers=%s)：后台全局副作用服务由单 leader worker 承担 (is_leader=%s)",
            _workers, _is_leader,
        )
    else:
        lifespan_logger.debug("后台服务 leader 判定: is_leader=%s (workers=1 恒为 leader)", _is_leader)

    from server.core.acp.manager import ACPManager
    from server.core.context.manager import ContextManager
    from server.core.llm.client import LLMFactory
    from server.core.memory.decay_batch import DecayBatchProcessor
    from server.core.memory.manager import MemoryManager
    from server.core.memory.async_manager import AsyncMemoryManager
    from server.core.memory.secondary_router import SecondaryModelRouter
    from server.core.model_router import model_router as mr
    from server.core.tools.mcp import MCPManager, start_configured_servers
    from server.core.tools.registry import tool_registry

    db_config = settings.config.database

    async def _init_model_router():
        services.model_router = mr
        await services.model_router.initialize()
        return services.model_router

    services.model_router = await init_service("模型路由器", _init_model_router, logger_=lifespan_logger)

    services.memory_manager = await init_service(
        "记忆管理器", lambda: MemoryManager(db_path=db_config.memories_db), logger_=lifespan_logger
    )

    async def _init_async_memory_manager():
        mgr = AsyncMemoryManager(db_path=db_config.memories_db)
        await mgr.initialize()
        return mgr

    services.async_memory_manager = await init_service("异步记忆管理器", _init_async_memory_manager, logger_=lifespan_logger)

    # 记忆→图谱同步接线：配置 graph.enabled=True 且显式启用后才生效。
    # 图数据库/图存储仍按 agent 惰性创建（首次同步时经 dependencies 获取），
    # 启动阶段不预建 data/graph.db，失败不影响记忆主流程。
    if services.memory_manager is not None:
        try:
            if services.memory_manager.enable_graph_sync():
                lifespan_logger.info("记忆→图谱同步已接线")
            else:
                lifespan_logger.info("记忆→图谱同步未启用（graph.enabled=False）")
        except Exception:
            lifespan_logger.warning("记忆→图谱同步接线失败", exc_info=True)

    services.context_manager = await init_service(
        "上下文管理器", lambda: ContextManager(db_path=db_config.sessions_db), logger_=lifespan_logger
    )

    async def _init_acp_manager():
        mgr = ACPManager(data_dir=db_config.acp_db)
        mgr.initialize(
            agent_id=settings.config.acp.agent_id, agent_name=settings.config.acp.agent_name
        )
        await mgr.start()
        return mgr

    services.acp_manager = await init_service("ACP管理器", _init_acp_manager, logger_=lifespan_logger)

    def _init_llm_client():
        if services.model_router:
            client = services.model_router.get_client("main")
            if client:
                return client
        provider = settings.config.llm.provider
        create_kwargs = dict(
            provider=provider,
            host=settings.config.llm.host,
            model=settings.config.llm.model,
            temperature=settings.config.llm.temperature,
            max_tokens=settings.config.llm.max_tokens,
        )
        # 仅 vLLM 客户端感知上下文窗口；Ollama/TRT-LLM 构造函数不接受该参数
        if provider.lower() == "vllm":
            create_kwargs["context_window"] = settings.config.llm.context_window
        return LLMFactory.create_client(**create_kwargs)

    services.llm_client = await init_service("LLM客户端", _init_llm_client, logger_=lifespan_logger)

    # DistillationService 初始化（B3 产物，RADIX-Lite 模块9 蒸馏服务）
    # 路由从 app.state.distillation_service 获取实例（见 api/routes.py::_get_service）
    def _init_distillation_service():
        from server.core.distillation.distillation_service import DistillationService
        return DistillationService()

    distillation_service = await init_service(
        "蒸馏服务", _init_distillation_service, logger_=lifespan_logger
    )
    if distillation_service is not None:
        app.state.distillation_service = distillation_service
        # P3-T2：同步到 services 容器，供 setup_autonomy 注入经历整合器真实蒸馏 provider
        services.distillation_service = distillation_service

    if services.memory_manager:
        services.secondary_router = await init_service(
            "副模型路由器",
            lambda: SecondaryModelRouter(
                services.memory_manager,
                services.llm_client,
                model_router=services.model_router,
                context_manager=services.context_manager,
            ),
            logger_=lifespan_logger,
        )

    async def _init_mcp_manager():
        mgr = MCPManager()
        mgr.set_tool_registry(tool_registry)
        # P2-T1: 配置驱动的 MCP 工具源自注册/自启（仅新增入口，不改既有手动增删路径）。
        # 读取 settings.mcp_servers，逐个 add_server + start_server + sync 工具；
        # 单个失败异常隔离记录日志，不影响其余；disabled 的 server 跳过。
        await start_configured_servers(
            mgr, getattr(settings.config, "mcp_servers", []) or [], log=lifespan_logger
        )
        return mgr

    services.mcp_manager = await init_service("MCP管理器", _init_mcp_manager, logger_=lifespan_logger)

    # 图数据库改为按需创建（lazy init）：
    # - 启动时不预创建 default 数据库文件
    # - graph_tools 内部 _check_graph_store 按需创建 default GraphDatabase + SQLiteGraphStore
    # - API 路由经 dependencies._get_or_create_graph_database 按需创建
    # 详见 .trae/documents/20260720_模块0_图数据库按需创建.md
    def _register_graph_tools():
        # graph_tools 启动时注册工具签名，内部 _check_graph_store 按需初始化 graph_store。
        # 不调用 set_graph_dependencies(None)，让 _check_graph_store 在首次调用时创建实例。
        from server.core.tools.graph_tools import register_graph_tools
        register_graph_tools()

    await init_service("图工具", _register_graph_tools, logger_=lifespan_logger)

    def _register_builtin():
        from server.core.tools import register_builtin_tools
        register_builtin_tools()

    await init_service("内置工具", _register_builtin, logger_=lifespan_logger)

    def _register_voiceprint_tool():
        from server.core.tools import register_voiceprint_tool
        register_voiceprint_tool()

    await init_service("声纹注册工具", _register_voiceprint_tool, logger_=lifespan_logger)

    def _register_face_tool():
        from server.core.tools import register_face_tool
        register_face_tool()

    await init_service("人脸注册工具", _register_face_tool, logger_=lifespan_logger)

    def _register_master():
        from server.core.tools import register_master_tools, set_master_dependencies
        set_master_dependencies(
            memory_manager=services.memory_manager,
            secondary_router=services.secondary_router,
            context_manager=services.context_manager,
            acp_manager=services.acp_manager,
        )
        register_master_tools()
        return True

    master_tools_registered = await init_service("主模型工具", _register_master, logger_=lifespan_logger) is not None

    def _register_preset_tools():
        # per-agent 预设工具（快捷指令：情感TTS预设/动作预设），主模型可用
        from server.core.tools import register_preset_tools
        register_preset_tools()
        return True

    await init_service("预设工具", _register_preset_tools, logger_=lifespan_logger)

    def _register_summary():
        from server.core.memory.emotion import set_emotion_llm_client
        from server.core.tools import register_summary_tools, set_summary_dependencies
        set_summary_dependencies(
            memory_manager=services.memory_manager,
            model_router=services.model_router,
            context_manager=services.context_manager,
        )
        # 情感分析统一使用摘要模型
        if services.model_router:
            set_emotion_llm_client(services.model_router.get_client("summary"))
        register_summary_tools()
        return True

    summary_tools_registered = await init_service("摘要模型工具", _register_summary, logger_=lifespan_logger) is not None

    def _register_assistant():
        from server.core.tools import register_assistant_tools, set_assistant_dependencies
        set_assistant_dependencies(
            memory_manager=services.memory_manager,
            secondary_router=services.secondary_router,
            context_manager=services.context_manager,
        )
        register_assistant_tools()
        return True

    assistant_tools_registered = await init_service("记忆管理模型工具", _register_assistant, logger_=lifespan_logger) is not None

    def _register_task_tools():
        from server.core.tools import register_task_tools
        register_task_tools()

    await init_service("任务辅助工具", _register_task_tools, logger_=lifespan_logger)

    tools_stats = tool_registry.get_tool_stats()
    lifespan_logger.info(
        f"工具注册统计: 总计{tools_stats['total_tools']}个, "
        f"启用{tools_stats['enabled_tools']}个, "
        f"禁用{tools_stats['disabled_tools']}个"
    )

    if not (master_tools_registered and summary_tools_registered and assistant_tools_registered):
        lifespan_logger.warning("部分工具注册失败，系统可能无法正常工作")

    if services.memory_manager and services.llm_client and settings.config.memory.vector_enabled:
        async def _init_vector_search():
            from server.core.memory import EmbeddingFactory

            embedding_provider = getattr(settings.config.memory, "embedding_provider", "ollama")
            if embedding_provider == "vllm":
                embedding_model = EmbeddingFactory.create(
                    provider="vllm",
                    model=settings.config.memory.embedding_model,
                    api_base=settings.config.memory.embedding_api_base,
                    api_key=settings.config.memory.embedding_api_key or "",
                    dimension=settings.config.memory.weaviate.vector_size,
                )
                lifespan_logger.info(f"使用 vLLM 嵌入模型: {settings.config.memory.embedding_model}")
            else:
                embedding_model = services.llm_client

            # 共享嵌入模型供知识库装配复用（两条分支均覆盖；向量搜索未启用时为 None）
            services.embedding_model = embedding_model

            vector_backend = settings.config.memory.vector_backend
            if vector_backend == "weaviate":
                services.memory_manager.enable_vector_search(
                    embedding_model=embedding_model,
                    vector_backend="weaviate",
                    weaviate_host=settings.config.memory.weaviate.host,
                    weaviate_port=settings.config.memory.weaviate.port,
                    weaviate_grpc_port=settings.config.memory.weaviate.grpc_port,
                    vector_size=settings.config.memory.weaviate.vector_size,
                )
            elif vector_backend == "weaviate_embedded":
                services.memory_manager.enable_vector_search(
                    embedding_model=embedding_model,
                    vector_backend="weaviate_embedded",
                    vector_size=settings.config.memory.weaviate.vector_size,
                )
            else:
                raise ValueError(f"不支持的向量存储后端: {vector_backend}，仅支持 weaviate 和 weaviate_embedded")
            lifespan_logger.info(f"向量搜索已启用: {vector_backend}")

            if services.memory_manager.is_vector_search_enabled():
                sync_result = await services.memory_manager._vector_store.sync_with_sqlite(
                    services.memory_manager, last_sync_time=services.memory_manager._last_sync_time
                )
                services.memory_manager._last_sync_time = datetime.now().isoformat()
                lifespan_logger.info(
                    f"启动时向量同步完成: checked={sync_result.total_checked}, synced={sync_result.synced}, errors={sync_result.errors}"
                )

        await init_service("向量搜索", _init_vector_search, logger_=lifespan_logger)

    def _init_knowledge_registry():
        from server.core.knowledge import KnowledgeRegistry
        from server.core.knowledge.config import load_knowledge_config

        registry = KnowledgeRegistry(
            config=load_knowledge_config(),
            embedding_model=getattr(services, "embedding_model", None),
        )
        services.knowledge_registry = registry
        return registry

    # 装配失败由 init_service 记录并继续启动；未装配时 /api/knowledge/* 由依赖层返回 503
    await init_service("知识库", _init_knowledge_registry, logger_=lifespan_logger)

    async def _init_alarm_and_ws():
        from server.core.alarm import get_alarm_manager
        from server.core.websocket.handlers import push_alarm_to_agent
        from server.core.websocket.manager import get_websocket_manager

        if _is_leader:
            alarm_manager = get_alarm_manager()
            main_loop = asyncio.get_running_loop()

            def on_alarm_trigger(agent_id: str, message: str):
                try:
                    future = asyncio.run_coroutine_threadsafe(
                        push_alarm_to_agent(agent_id, message), main_loop
                    )
                    future.result(timeout=5)
                except Exception as e:
                    logging.getLogger(__name__).error(f"推送提醒失败: {e}")

            alarm_manager.set_trigger_callback(on_alarm_trigger)
            # BUG-B06 修复: 在事件循环中通过 async 版本调用,避免同步 sqlite 阻塞
            await alarm_manager.arestore_pending_alarms()
            lifespan_logger.info("提醒管理器已启动")
        else:
            # 非 leader worker 跳过 AlarmManager 后台 Timer，杜绝多 worker 重复触发告警
            lifespan_logger.info("非 leader worker：跳过 AlarmManager 后台 Timer，由 leader worker 承担")

        async def on_offline(agent_id: str):
            from server.core.utils import run_io

            try:
                session_id = f"agent-{agent_id}"
                cm = services.context_manager

                if not cm:
                    return

                # 同步 sqlite 读取移入 IO 线程池，避免阻塞事件循环
                all_messages = await run_io(cm.get_messages, session_id, limit=1000)

                if not all_messages or len(all_messages) <= 10:
                    return

                messages_to_archive = all_messages[:-10]
                context_text = "\n".join(
                    [
                        f"{msg.get('role', 'unknown')}: {msg.get('content', '')}"
                        for msg in messages_to_archive
                    ]
                )

                summary_content = f"[离线自动保存] Agent {agent_id} 的对话上下文摘要:\n\n"
                if len(context_text) > 1000:
                    summary_content += context_text[:1000] + "..."
                else:
                    summary_content += context_text

                mm = services.memory_manager
                if mm:
                    await mm.write_memory_async(
                        content=summary_content,
                        memory_type="long_term",
                        importance=2,
                        tags=["offline_save", "context", agent_id],
                    )

                # 逐条 sqlite 删除同样移入 IO 线程池（单次批量执行，避免 for 循环阻塞）
                def _batch_delete(msgs):
                    for msg in msgs:
                        cm.delete_message(msg.get("id"))

                await run_io(_batch_delete, messages_to_archive)

                lifespan_logger.info(
                    f"离线保存上下文成功: agent={agent_id}, 归档 {len(messages_to_archive)} 条消息"
                )
            except Exception as e:
                lifespan_logger.error(f"离线保存上下文失败: {e}")

        ws_manager = get_websocket_manager()
        ws_manager.set_offline_callback(on_offline)
        await ws_manager.start_cleanup_task(interval_seconds=30)
        lifespan_logger.info("WebSocket 离线保存已启用")

    await init_service("提醒管理器", _init_alarm_and_ws, logger_=lifespan_logger)

    if services.memory_manager:
        async def _init_decay_batch():
            if not _is_leader:
                # 非 leader worker 跳过 24h 全量衰减，杜绝多 worker 重复计算/写库
                lifespan_logger.info("非 leader worker：跳过 DecayBatchProcessor(24h)，由 leader worker 承担")
                return None
            processor = DecayBatchProcessor(services.memory_manager, interval_hours=24)
            await processor.start()
            return processor

        services.decay_batch_processor = await init_service("批量衰减处理器", _init_decay_batch, logger_=lifespan_logger)

    async def _init_task_services():
        if not _is_leader:
            # 非 leader worker 跳过 60s 轮询调度，杜绝到期任务被多 worker 重复触发
            lifespan_logger.info("非 leader worker：跳过 TaskScheduler(60s)，由 leader worker 承担")
            return None
        from server.core.tasks import get_task_manager, TaskScheduler

        task_manager = get_task_manager()
        scheduler = TaskScheduler(task_manager, interval_seconds=60)
        await scheduler.start()
        services.task_scheduler = scheduler
        lifespan_logger.info("任务调度服务已启动 (间隔 60s)")
        return scheduler

    services.task_scheduler = await init_service("任务调度服务", _init_task_services, logger_=lifespan_logger)

    # 会话清理接线：start_session_cleanup 此前全仓无调用点，tuner_sessions.db 的
    # 过期会话永不清理。属定时后台全局副作用，纳入 leader guard——非 leader worker
    # 跳过，杜绝多 worker 重复清理；shutdown 段按 session_cleanup_started 对称停止。
    async def _init_session_cleanup():
        if not _is_leader:
            lifespan_logger.info("非 leader worker：跳过 SessionCleanupTask，由 leader worker 承担")
            return None
        from server.core.session.cleanup import (
            start_context_session_cleanup,
            start_session_cleanup,
        )
        from server.core.session.store import get_session_store

        await start_session_cleanup(get_session_store())
        # 主会话库（data/sessions.db）此前完全没有清理入口——上面的任务只覆盖
        # tuner_sessions.db。这里复用同一游标分批删除策略接入 ContextManager
        # 拥有的主库：按最后活动时间保留最近 30 天，每日巡检一次，失败只 warning。
        if services.context_manager is not None:
            await start_context_session_cleanup(services.context_manager)
        return True

    services.session_cleanup_started = await init_service(
        "会话清理任务", _init_session_cleanup, logger_=lifespan_logger
    )

    # audit_logs 保留期接线：memory 库 audit_logs 全仓只有 INSERT、无 DELETE，
    # 长期运行无限增长。每日一次按保留天数（默认 90）分批清除旧记录。
    # 只新增 server/core/retention.py + 此处接线，不改 db_mixin.py 建表侧。
    async def _init_retention():
        if not _is_leader:
            lifespan_logger.info("非 leader worker：跳过 RetentionSweeper，由 leader worker 承担")
            return None
        memory_manager = services.memory_manager
        db_path = getattr(memory_manager, "db_path", None) if memory_manager is not None else None
        if not db_path:
            lifespan_logger.info("记忆库未装配，跳过 audit_logs 保留期巡检")
            return None

        from server.core.retention import (
            DEFAULT_AUDIT_LOG_RETENTION_DAYS,
            RetentionSweeper,
        )

        # config 暂无 audit_logs 保留配置节（新增需同步 public/config_template 契约），
        # 故有该字段则读取、无则用模块常量兜底。
        memory_config = getattr(settings.config, "memory", None)
        retention_days = int(
            getattr(memory_config, "audit_log_retention_days", DEFAULT_AUDIT_LOG_RETENTION_DAYS)
        )
        sweeper = RetentionSweeper(db_path=db_path, audit_retention_days=retention_days)
        await sweeper.start()
        lifespan_logger.info(
            f"audit_logs 保留期巡检已启动 (保留 {retention_days} 天, 周期 {sweeper.interval})"
        )
        return sweeper

    services.retention_sweeper = await init_service(
        "保留期巡检任务", _init_retention, logger_=lifespan_logger
    )

    async def _init_cxfc():
        from server.core.cxfc.manager import CXFCManager
        from server.core.cxfc.discovery import CXFCDiscovery

        cxfc_config = getattr(settings, 'cxfc', None)
        if not cxfc_config or not getattr(cxfc_config, 'enabled', True):
            return None

        cxfc_manager = CXFCManager(
            storage_path=getattr(cxfc_config, 'storage_path', 'data/cxfc_plugins.db'),
            heartbeat_timeout=getattr(cxfc_config, 'heartbeat_timeout', 30),
            heartbeat_check_interval=getattr(cxfc_config, 'heartbeat_check_interval', 10),
        )

        if hasattr(services, 'tool_registry') and services.tool_registry:
            cxfc_manager.set_tool_registry(services.tool_registry)

        await cxfc_manager.start()

        from server.core.websocket.manager import get_websocket_manager
        ws_mgr = get_websocket_manager()
        cxfc_manager.set_ws_manager(ws_mgr)

        # P2-T2：为 relay 插件注入真实 WS dispatcher——把 {plugin_id,tool,arguments,request_id,token}
        # 经 ws_mgr 广播 {type:"cxfc_relay_call"} 推送给前端执行并回报结果。
        # 无活跃连接/广播异常时 dispatcher 返回 False，call_tool 侧保持 RELAY_UNREACHABLE 语义。
        cxfc_manager.enable_relay_ws_dispatch()

        async def on_cxfc_event(skill, event):
            try:
                if ws_mgr:
                    await ws_mgr.broadcast({
                        "type": "skill_triggered",
                        "data": {
                            "skill_name": skill.name,
                            "skill_description": skill.description,
                            "event_type": event.event_type,
                            "source_plugin": skill.source_plugin_id,
                            "prompt_template": skill.prompt_template,
                        },
                    })
            except Exception as e:
                lifespan_logger.warning(f"广播 Skill 触发事件失败: {e}")

        cxfc_manager.set_on_event_callback(on_cxfc_event)

        if getattr(cxfc_config, 'discovery_enabled', True):
            cxfc_discovery = CXFCDiscovery(
                broadcast_port=getattr(cxfc_config, 'broadcast_port', 9997),
                discovery_port=getattr(cxfc_config, 'discovery_port', 9996),
            )
            await cxfc_discovery.start_discovery(
                local_name="CX-O",
                local_port=getattr(settings, 'system', None) and getattr(settings.system, 'port', 8000) or 8000,
                capabilities=["chat", "memory", "tools", "asr", "tts"],
            )
            services.cxfc_discovery = cxfc_discovery

        # 注入到路由模块全局变量（修复 cxfc_manager 未注入 bug，20260719_模块0_CXFC路由注入修复）
        from server.api.routers import cxfc as cxfc_router
        cxfc_router.set_cxfc_manager(cxfc_manager)
        if hasattr(services, 'cxfc_discovery') and services.cxfc_discovery:
            cxfc_router.set_cxfc_discovery(services.cxfc_discovery)

        return cxfc_manager

    services.cxfc_manager = await init_service("CXFC管理器", _init_cxfc, logger_=lifespan_logger)

    # dream/autonomy 配置迁移（Task 6.2）：旧 server/autonomy/data/*.json → UnifiedConfig
    # （幂等，一次性；导入成功后旧文件改名 .migrated 留档）。失败仅告警，不阻断启动。
    try:
        from server.config import migrate_legacy_autonomy_configs

        _cfg_migration = migrate_legacy_autonomy_configs()
        if any(_cfg_migration.values()):
            lifespan_logger.info("旧 autonomy/dream 配置已迁入 UnifiedConfig: %s", _cfg_migration)
    except Exception as _cfg_mig_e:
        lifespan_logger.warning(f"autonomy/dream 配置迁移失败（不影响启动）: {_cfg_mig_e}")

    # CX-O-Autonomy 自主系统（builtin 直注工具，Task 6.1 去插件包装）——在 cxfc_manager
    # 就绪后装配。enabled=False 时 setup_autonomy 返回 None，不占用服务槽位；任何异常被内部隔离。
    async def _init_autonomy():
        from server.autonomy.main import setup_autonomy
        return await setup_autonomy(services)

    services.autonomy_manager = await init_service("自主系统", _init_autonomy, logger_=lifespan_logger)

    # 注入到路由模块全局变量（对齐 cxfc_router.set_cxfc_manager 模式）：autonomy REST
    # 端点依赖模块级 _manager / _audit_store 单例。未装配时为 None，路由侧自动降级。
    from server.api.routers import autonomy as autonomy_router
    from server.autonomy.main import get_audit_store as _get_autonomy_audit_store
    autonomy_router.set_autonomy_manager(services.autonomy_manager)
    autonomy_router.set_audit_store(_get_autonomy_audit_store())

    # ---- CX-O-DreamTalk 双 LLM 梦境装配（dreamtalk.enabled=false 零侵入）----
    # 旧 DreamEngine 候选链路已下线；本装配只创建 DreamTalkService 门面（端口注入），
    # enabled=False 返回 None（/api/dreamtalk/* 除 health 外 503）。整体异常隔离，
    # 仅告警，不阻断主服务启动。
    async def _init_dreamtalk():
        cfg = get_settings().config.dreamtalk
        if not cfg.enabled:
            lifespan_logger.info("DreamTalk 未启用（dreamtalk.enabled=False），跳过装配")
            return None
        try:
            from pathlib import Path

            from server.autonomy.dream.collector import DreamMaterialCollector
            from server.autonomy.dream.config import DreamConfig
            from server.autonomy.dreamtalk.adapters import (
                CXOMemorySource,
                CXOModelRouterAdapter,
                SQLiteSessionStore,
                WSEventSink,
            )
            from server.autonomy.dreamtalk.core.dialogue import DialogueConfig
            from server.autonomy.dreamtalk.service import DreamTalkService
            from server.core.websocket.manager import get_websocket_manager

            # 旧 DreamConfig 仅用于素材采集窗口等参数：过滤到其已知字段后校验，
            # 避免 UnifiedConfig.dream 领先字段触发 extra="forbid"。
            legacy_fields = DreamConfig.model_fields.keys()
            legacy = DreamConfig.model_validate(
                {
                    key: value
                    for key, value in get_settings().config.dream.model_dump().items()
                    if key in legacy_fields
                }
            )
            base_dir = Path(__file__).resolve().parent.parent  # CX-O-SERVER
            db_path = base_dir / cfg.db_dir / cfg.db_filename
            # T7b：章节拐点装配（dreamtalk.chapters.enabled=false 时三项全 None，零侵入）
            chapter_wiring = _dreamtalk_chapter_wiring(getattr(cfg, "chapters", None))

            service = DreamTalkService(
                dreamer=CXOModelRouterAdapter(
                    services.model_router, cfg.dreamer_model or cfg.model
                ),
                director=CXOModelRouterAdapter(
                    services.model_router, cfg.director_model or cfg.model
                ),
                store=SQLiteSessionStore(db_path),
                memory_source=CXOMemorySource(
                    DreamMaterialCollector(
                        memory_manager=services.memory_manager,
                        graph_repo=getattr(services, "graph_repo", None),
                        config=legacy,
                    )
                ),
                events=WSEventSink(get_websocket_manager()),
                dialogue_config=DialogueConfig(
                    max_rounds=cfg.max_rounds,
                    context_turns=cfg.context_turns,
                    director_temperature=cfg.director_temperature,
                    dreamer_temperature=cfg.dreamer_temperature,
                    wild_director_temperature=cfg.wild_director_temperature,
                    wild_dreamer_temperature=cfg.wild_dreamer_temperature,
                    summary_title_max_chars=cfg.summary_title_max_chars,
                    summary_max_chars=cfg.summary_max_chars,
                ),
                mode_weights=_parse_mode_weights(cfg.mode_weights),
                enabled=cfg.enabled,
                **chapter_wiring,
            )
            services.dreamtalk_service = service
            from server.api.routers import dreamtalk as dreamtalk_router

            dreamtalk_router.set_dreamtalk_service(service)
            lifespan_logger.info(
                "DreamTalk 梦境服务已装配（db=%s, model=%s, chapters=%s）",
                db_path,
                cfg.model,
                "on" if chapter_wiring["chapter_rule"] is not None else "off",
            )
            return service
        except Exception as _e:
            # 装配失败不阻塞启动；/api/dreamtalk/* 按 503 语义降级
            lifespan_logger.warning(f"DreamTalk 装配失败，已隔离（API 返回 503）: {_e}")
            return None

    services.dreamtalk_service = await init_service(
        "梦境对话", _init_dreamtalk, logger_=lifespan_logger
    )

    # CX-O-Dream 生理信号 REST 端点依赖模块级 _runtime 单例；未装配（physio_runtime
    # 未由装配流程注入）时为 None，路由侧按 disabled 口径自动降级（Task 4 装配 runtime）。
    from server.api.routers import physio as physio_router
    physio_router.set_physio_runtime(getattr(services, "physio_runtime", None))

    # ---- 多 Agent 互动协调器装配（meeting，默认 enabled=false，零侵入）----
    # 对齐 cxfc/autonomy 装配模式：enabled=false 时整体跳过（_coordinator 保持 None，
    # 路由 start 返回 400「未启用」、房间型端点 404「未装配」，与现状一致）。
    # require restart 登记见 config_hot_reload.REQUIRES_RESTART["meeting"]。
    async def _init_meeting():
        meeting_cfg = getattr(get_settings().config, "meeting", None)
        if not meeting_cfg or not getattr(meeting_cfg, "enabled", False):
            return None
        try:
            from server.core.meeting.coordinator import MeetingCoordinator
            from server.core.websocket.manager import get_websocket_manager

            ws_mgr = get_websocket_manager()

            # 状态广播接通 WebSocketManager：载荷形状 {type:"meeting_state", room_id, data}
            # 参照 cxfc skill_triggered / cluster_event 的 ws_mgr.broadcast 用法。
            async def _on_meeting_state(room):
                try:
                    if ws_mgr:
                        await ws_mgr.broadcast(
                            {"type": "meeting_state", "room_id": room.room_id, "data": room.to_dict()}
                        )
                except Exception as _e:  # noqa: BLE001 - 广播失败仅告警不影响主流程
                    lifespan_logger.warning("广播会议状态失败: %s", _e)

            # responder 缺省为 None，由协调器内部按 model_router/client 降级生成（T2 接真实插话引擎）
            coord = MeetingCoordinator(
                max_agents=meeting_cfg.max_agents,
                default_mode=meeting_cfg.default_mode,
                token_hold_timeout_sec=meeting_cfg.token_hold_timeout_sec,
                relay_pause_sec=meeting_cfg.relay_pause_sec,
                backchannel_enabled=meeting_cfg.backchannel_enabled,
                backchannel_volume=meeting_cfg.backchannel_volume,
                transcript_max_turns=meeting_cfg.transcript_max_turns,
                transcript_summary=meeting_cfg.transcript_summary,
                agent_interrupt_enabled=meeting_cfg.agent_interrupt_enabled,
                speech_rate=meeting_cfg.speech_rate,
                agent_speech_prompt=meeting_cfg.agent_speech_prompt,
                model_router=services.model_router,
                context_manager=services.context_manager,
                danmaku_source=meeting_cfg.danmaku_source.model_dump(),  # 观众弹幕源配置（T3）
            )
            coord.register_broadcast(_on_meeting_state)

            # 弹幕回复广播接通 WebSocketManager：广播到 live 频道（观众彼此可见 agent 对弹幕的回复）
            async def _on_danmaku_reply(payload):
                try:
                    if ws_mgr:
                        await ws_mgr.broadcast_to_channel("live", payload)
                except Exception as _e:  # noqa: BLE001 - 广播失败仅告警
                    lifespan_logger.warning("弹幕回复广播失败: %s", _e)

            coord.register_danmaku_reply(_on_danmaku_reply)
            # 注入到路由模块全局变量（对齐 cxfc_router.set_cxfc_manager 模式）
            from server.api.routers import meeting as meeting_router
            meeting_router.set_meeting_coordinator(coord)
            lifespan_logger.info(
                "多 Agent 互动协调器已装配（max_agents=%s）", meeting_cfg.max_agents
            )
            return coord
        except Exception as _e:
            # 异常隔离，绝不影响主服务启动
            lifespan_logger.error("互动协调器装配失败，已隔离（不影响主服务启动）: %s", _e, exc_info=True)
            return None

    if getattr(get_settings().config, "meeting", None) and getattr(get_settings().config.meeting, "enabled", False):
        if _multi_worker:
            # 多 worker 下未提供跨进程 sticky：会议协调器仅在 leader worker 装配，
            # 非 leader 的会议 API/弹幕投递可能路由到空协调器。仅告警，不报错不重复触发。
            lifespan_logger.warning(
                "多 worker (workers=%s) 下 meeting 未提供跨进程 sticky：互动协调器仅在 leader worker 装配，"
                "建议仍用单 worker 承载会议/长连接语音，或依赖前置反向代理按房间 sticky。",
                _workers,
            )
        if _is_leader:
            services.meeting_coordinator = await init_service("互动协调器", _init_meeting, logger_=lifespan_logger)

    from server.services.asr_service import get_asr_service
    from server.services.tts_service import get_tts_service
    from server.gateway.health import health_checker

    app.state.asr_status = "uninitialized"
    app.state.tts_status = "uninitialized"
    app.state.asr_error = None
    app.state.tts_error = None

    asr_mode = getattr(settings, 'asr', None) and getattr(settings.asr, 'mode', 'remote')
    tts_mode = getattr(settings, 'tts', None) and getattr(settings.tts, 'mode', 'remote')

    if asr_mode == "embedded":
        try:
            asr_service = get_asr_service()
            await asr_service.initialize()
            services.asr_service = asr_service
            app.state.asr_status = "healthy"
            health_checker.update_status("asr", "healthy")
            lifespan_logger.info("Embedded ASR (SenseVoice) initialized successfully")
        except Exception as e:
            error_msg = f"Failed to initialize embedded ASR: {e}"
            lifespan_logger.error(error_msg)
            app.state.asr_status = "error"
            app.state.asr_error = str(e)
            health_checker.update_status("asr", "unhealthy", error=str(e))

            try:
                lifespan_logger.info("Attempting to fallback to remote ASR mode...")
                asr_service = get_asr_service()
                asr_service._mode = "remote"
                asr_service._initialized = True
                services.asr_service = asr_service
                app.state.asr_status = "degraded"
                health_checker.update_status("asr", "degraded", error="Fallback to remote mode")
                lifespan_logger.warning("ASR service degraded: using remote mode as fallback")
            except Exception as fallback_error:
                lifespan_logger.error(f"ASR fallback to remote mode failed: {fallback_error}")
                app.state.asr_status = "unavailable"
                health_checker.update_status("asr", "unavailable", error=str(fallback_error))
    else:
        try:
            asr_service = get_asr_service()
            # 远程模式无需加载本地模型，直接标记 _initialized=True
            # 否则 send_audio_chunk 会因 _initialized=False 直接 return False，
            # 导致 vad_processor.AudioStreamProcessor 拿不到 ASR 结果，
            # 双流式 voice.dual_stream 流水线无法启动（WS 端到端测试超时）
            # 与上方 embedded fallback 分支（line 503-506）保持一致的初始化方式
            asr_service._mode = "remote"
            asr_service._initialized = True
            services.asr_service = asr_service
        except Exception:
            logger.warning("初始化ASR远程模式服务失败，回退到空实例", exc_info=True)
        app.state.asr_status = "remote"
        health_checker.update_status("asr", "remote")

    if tts_mode == "embedded":
        try:
            tts_service = get_tts_service()
            await tts_service.initialize()
            services.tts_service = tts_service
            app.state.tts_status = "healthy"
            health_checker.update_status("tts", "healthy")
            lifespan_logger.info("Embedded TTS initialized successfully")
        except Exception as e:
            error_msg = f"Failed to initialize embedded TTS: {e}"
            lifespan_logger.error(error_msg)
            app.state.tts_status = "error"
            app.state.tts_error = str(e)
            health_checker.update_status("tts", "unhealthy", error=str(e))

            try:
                lifespan_logger.info("Attempting to fallback to remote TTS mode...")
                tts_service = get_tts_service()
                tts_service._mode = "remote"
                tts_service._initialized = True
                services.tts_service = tts_service
                app.state.tts_status = "degraded"
                health_checker.update_status("tts", "degraded", error="Fallback to remote mode")
                lifespan_logger.warning("TTS service degraded: using remote mode as fallback")
            except Exception as fallback_error:
                lifespan_logger.error(f"TTS fallback to remote mode failed: {fallback_error}")
                app.state.tts_status = "unavailable"
                health_checker.update_status("tts", "unavailable", error=str(fallback_error))
    else:
        try:
            tts_service = get_tts_service()
            services.tts_service = tts_service
        except Exception:
            logger.warning("初始化TTS远程模式服务失败，回退到空实例", exc_info=True)
        app.state.tts_status = "remote"
        health_checker.update_status("tts", "remote")

    # 预热 shared HTTP client：httpx.AsyncClient 在 Windows 上首次构造可能耗时 ~8s
    # （系统代理检测残留，即使 trust_env=False+proxy=None 仍可能慢）。
    # 在启动时预热，避免首次 WS voice.dual_stream 请求承受 8s 延迟（端到端测试超时）。
    import time as _warmup_t
    _warmup_t0 = _warmup_t.monotonic()
    from server.core.utils import get_shared_http_client as _warmup_get_client
    _warmup_client = _warmup_get_client()
    _warmup_dt = (_warmup_t.monotonic() - _warmup_t0) * 1000
    lifespan_logger.info(f"Shared HTTP client 预热完成 ({_warmup_dt:.1f}ms)")

    # LLM / Embedding 推理预热（后台任务，不阻塞启动完成）：
    # vLLM 冷启动后首个推理请求需完成 CUDA graph 捕获与张量分配，
    # 实测 LLM 冷 TTFT 7.6s、Embedding 冷请求 1.6s；启动时后台预热消除首请求惩罚。
    # 预热使用与生产一致的请求路径与模型名；失败仅告警不影响运行。
    async def _warmup_inference_backends() -> None:
        _bk_settings = get_settings()
        _llm_url = _bk_settings.config.llm.host.rstrip("/")
        _llm_model = _bk_settings.config.llm.model
        _emb_url = _bk_settings.config.memory.embedding_api_base.rstrip("/")
        _emb_model = _bk_settings.config.memory.embedding_model

        async def _warm_llm() -> bool:
            # 单轮快速探测（vLLM 未就绪时约 1 分钟内失败返回），由外层自愈循环重试
            for _attempt in range(6):
                try:
                    _resp = await _warmup_client.post(
                        f"{_llm_url}/v1/chat/completions",
                        json={
                            "model": _llm_model,
                            "messages": [{"role": "user", "content": "你好"}],
                            "max_tokens": 1,
                            "stream": False,
                        },
                        timeout=30.0,
                    )
                    if _resp.status_code == 200:
                        lifespan_logger.info(f"LLM 推理预热完成 (第 {_attempt + 1} 次尝试)")
                        return True
                except Exception:
                    pass
                await asyncio.sleep(5)
            return False

        async def _warm_voice_prefix() -> bool:
            """语音链路前缀预热：遍历全部 agent，用各自完整 system_prompt（与
            voice.dual_stream 实时语音 build_messages 结构一致）发送流式请求，
            建立 system_prompt 前缀 KV cache。实测：无此预热时语音链路 LLM TTFT
            ~444ms；预热后 TTFT 降至 ~30ms
            （证据 .trae/documents/20260817_模块0_服务端语音前缀预热.md）。
            注意：仅预热缓存，绝不修改/精简生产 system_prompt 内容。
            2026-08-23 起实时语音额外注入记忆（独立 system 消息，位于 system(padded)
            之后）。记忆是每次请求变化段，不参与前缀缓存；此处仍以
            system_prompt + padding + user 建立稳定前缀，vLLM 对 system 前缀 KV 保持
            partial 命中，仅记忆/历史变化段每次 prefill，缓存优化仍然有效。
            2026-09-19：由"仅 default agent"扩展为"全部 agent"——原实现下 EvalKit
            一次性 eval agent 与用户新建 agent 的前缀不在 cache，首轮需全量 prefill
            （~2747 tokens），TTFT 多付 ~320ms（全新前缀 395ms vs 重放 78ms）。"""
            from server.core.llm.prefix_warmup import warm_agents_prefixes

            try:
                return await warm_agents_prefixes()
            except Exception as _warm_prefix_e:
                lifespan_logger.warning(f"语音前缀预热异常（将由自愈循环重试）: {_warm_prefix_e}")
                return False

        async def _warm_embedding() -> bool:
            # 单轮快速探测（同 _warm_llm），由外层自愈循环重试
            for _attempt in range(6):
                try:
                    _resp = await _warmup_client.post(
                        f"{_emb_url}/v1/embeddings",
                        json={"model": _emb_model, "input": "预热"},
                        timeout=30.0,
                    )
                    if _resp.status_code == 200:
                        lifespan_logger.info(f"Embedding 推理预热完成 (第 {_attempt + 1} 次尝试)")
                        return True
                except Exception:
                    pass
                await asyncio.sleep(5)
            return False

        async def _warm_tts() -> bool:
            """TTS 首帧合成预热：CosyVoice 引擎首个推理请求含 CUDA graph 捕获与
            说话人特征首次构建，实测首轮合成 TTFT→首包 2153ms vs 稳态 359ms
            （全双工 turn 0 冷惩罚主因，服务端埋点证据）。预热一次短句合成消除该惩罚。
            与 LLM 预热同构：失败由外层自愈循环重试，不影响主流程。

            就绪判定不做属性预检（_initialized 在生产 remote 模式下不置位，
            真实守卫是 _ensure_qwen3_ready 的 provider 检查）——直接尝试合成，
            异常即视为未就绪。"""
            try:
                from server.services.tts_service import get_tts_service

                _tts = get_tts_service()
                if _tts is None:
                    return False
                _audio = await _tts.synthesize("你好呀，很高兴见到你。")
                if _audio:
                    lifespan_logger.info(f"TTS 首帧合成预热完成（{len(_audio)} bytes）")
                    return True
                lifespan_logger.warning("TTS 预热返回空音频（将由自愈循环重试）")
                return False
            except Exception as _tts_warm_e:
                lifespan_logger.warning(f"TTS 预热失败（将由自愈循环重试）: {_tts_warm_e}")
                return False

        # 自愈循环：依赖容器（vLLM/Embedding/TTS）可能晚于主服务就绪——单轮探测失败后
        # 每 60s 重试，直到 LLM/Embedding/语音前缀/TTS 全部预热成功。原实现为一次性
        # 5 分钟窗口，主服务先于依赖容器启动时预热整体错过，首条真实语音请求
        # 承担 CUDA graph 捕获 + 前缀 cache 未建 + TTS 首帧合成的全部冷启动惩罚（实测教训）。
        _warm_round = 0
        while True:
            _warm_round += 1
            _llm_ok = await _warm_llm()
            if _llm_ok:
                _prefix_ok = await _warm_voice_prefix()
            else:
                _prefix_ok = False
            _emb_ok = await _warm_embedding()
            _tts_ok = await _warm_tts()
            if _llm_ok and _prefix_ok and _emb_ok and _tts_ok:
                lifespan_logger.info(f"推理后端预热全部完成（共 {_warm_round} 轮）")
                break
            lifespan_logger.warning(
                f"推理预热第 {_warm_round} 轮未完成（llm={_llm_ok} prefix={_prefix_ok} "
                f"embedding={_emb_ok} tts={_tts_ok}），60s 后自愈重试"
            )
            await asyncio.sleep(60)

    if _is_leader:
        try:
            _warmup_task = asyncio.create_task(_warmup_inference_backends())
            # A1 修复：持强引用防 GC 中途回收；任务完成后自动从集合移除
            _lifespan_background_tasks.add(_warmup_task)
            _warmup_task.add_done_callback(_lifespan_background_tasks.discard)
            lifespan_logger.info("LLM/Embedding 推理预热任务已启动（后台执行）")
        except Exception as _bk_warmup_e:
            lifespan_logger.warning(f"LLM/Embedding 预热任务启动失败（不阻塞启动）: {_bk_warmup_e}")
    else:
        # 非 leader worker 跳过 LLM/Embedding 预热与 vision_clip_queue/text_smoother 后台循环，
        # 避免多 worker 各自预热/各跑一遍全局后台 while 循环浪费资源
        lifespan_logger.info("非 leader worker：跳过 LLM/Embedding 推理预热，由 leader worker 承担")

    lifespan_logger.info(f"CX-O-SERVER started successfully (ASR: {app.state.asr_status}, TTS: {app.state.tts_status})")

    # DocumentMemoryManager 初始化（迁移自 CXHMS Phase 2：AnythingLLM Document API 兼容端点）
    # 依赖 memory_manager，因此放在所有服务初始化完成之后
    if services.memory_manager:
        try:
            from server.core.document.memory import DocumentMemoryManager
            services.document_memory_manager = DocumentMemoryManager(
                memory_manager=services.memory_manager
            )
            lifespan_logger.info("DocumentMemoryManager 已初始化（AnythingLLM Document API 兼容）")
        except Exception as e:
            lifespan_logger.error(f"DocumentMemoryManager 初始化失败: {e}", exc_info=True)
            services.document_memory_manager = None
    else:
        lifespan_logger.warning("memory_manager 不可用，跳过 DocumentMemoryManager 初始化")

    # ------------------------------------------------------------------------
    # CX-A 管理面 + 哨兵集群装配骨架（spec admin-plane-sentinel-cluster）
    # 装配顺序：_init_cluster() 先（ClusterAdminBridge 依赖 SentinelCluster），
    #           _init_admin() 后。任一异常被捕获隔离，绝不影响主服务启动。
    # ------------------------------------------------------------------------
    async def _init_cluster():
        settings_cfg = get_settings().config
        cluster_cfg = getattr(settings_cfg, "cluster", None)
        # cluster_secret 为空 = 集群不启用（零侵入）
        if not cluster_cfg or not getattr(cluster_cfg, "enabled", False) or not getattr(cluster_cfg, "cluster_secret", ""):
            return None
        try:
            from server.core.cluster.manager import SentinelCluster

            cluster_manager = SentinelCluster(config=cluster_cfg)
            await cluster_manager.start()
            services.cluster_manager = cluster_manager
            # 集群事件 → /ws events 域广播（spec Part C：CX-A 实时感知集群动态）
            try:
                from server.core.websocket.manager import get_websocket_manager

                ws_mgr = get_websocket_manager()

                async def _broadcast_cluster_event(event: dict):
                    try:
                        if ws_mgr:
                            await ws_mgr.broadcast({"type": "cluster_event", "data": event})
                    except Exception as _wx:  # noqa: BLE001
                        lifespan_logger.warning("广播集群事件失败: %s", _wx)

                cluster_manager.set_event_callback(_broadcast_cluster_event)
            except Exception as _wx:
                lifespan_logger.warning("集群事件 WS 广播接线失败（不影响集群启动）: %s", _wx)
            lifespan_logger.info("哨兵集群已装配（node_name=%s, peers=%d）", cluster_cfg.node_name, len(cluster_cfg.peers or []))
            return cluster_manager
        except Exception as _e:
            lifespan_logger.error("哨兵集群装配失败，已隔离（不影响主服务启动）: %s", _e, exc_info=True)
            return None

    async def _init_admin():
        settings_cfg = get_settings().config
        admin_cfg = getattr(settings_cfg, "admin", None)
        if not admin_cfg or not getattr(admin_cfg, "enabled", False):
            return None
        try:
            from server.core.admin.auth import AdminAuth
            from server.core.admin.control_plane import AdminControlPlane
            from server.core.admin.manifest import AdminManifest
            from server.core.admin.registry import InstanceRegistry
            from server.core.admin.cluster_bridge import ClusterAdminBridge

            admin_auth = AdminAuth(config=admin_cfg)
            instance_registry = InstanceRegistry(register_interval_sec=admin_cfg.register_heartbeat_sec, admin_cfg=admin_cfg)
            if getattr(admin_cfg, "cx_a_endpoint", ""):
                instance_registry.start()
            cluster_bridge = ClusterAdminBridge(
                cluster_manager=getattr(services, "cluster_manager", None),
                auth=admin_auth,
            )
            control_plane = AdminControlPlane(
                services=services,
                auth=admin_auth,
                cluster_bridge=cluster_bridge,
            )
            manifest = AdminManifest(services=services, admin_cfg=admin_cfg)
            services.admin_auth = admin_auth
            services.instance_registry = instance_registry
            services.admin_manager = control_plane
            services.cluster_bridge = cluster_bridge
            # 注入到路由模块（对齐 cxfc_router.set_cxfc_manager 模式）
            from server.api.routers import admin as admin_router
            from server.api.routers import cluster as cluster_router
            admin_router.inject_admin_runtime(admin_auth, control_plane, manifest, instance_registry, cluster_bridge, services)
            cluster_router.inject_cluster_runtime(getattr(services, "cluster_manager", None))
            lifespan_logger.info("CX-A 管理面已装配（bind=%s, tls=%s）", admin_cfg.bind, admin_cfg.tls_enabled)
            return control_plane
        except Exception as _e:
            lifespan_logger.error("CX-A 管理面装配失败，已隔离（不影响主服务启动）: %s", _e, exc_info=True)
            return None

    if getattr(get_settings().config, "cluster", None) and getattr(get_settings().config.cluster, "enabled", False):
        if _multi_worker:
            # 多 worker 下未做跨进程归并：哨兵集群仅在 leader worker 装配为集群节点，
            # 避免单机多 worker 被当作多个集群节点心跳/复制/failover 相互接管。仅告警。
            lifespan_logger.warning(
                "多 worker (workers=%s) 下哨兵集群未做跨进程归并：仅 leader worker 装配集群节点，"
                "建议仍用单 worker 承载集群，或依赖前置反向代理。",
                _workers,
            )
        if _is_leader:
            await init_service("哨兵集群", _init_cluster, logger_=lifespan_logger)
    if getattr(get_settings().config, "admin", None) and getattr(get_settings().config.admin, "enabled", False):
        await init_service("CX-A管理面", _init_admin, logger_=lifespan_logger)

    # 主动视觉 —— 生产链接线（GN-004 阻断项 12.1）：enabled=true 时把 VideoUnderstanding
    # 注册为 vision_clip_queue 的 consumer，产出 NarrativeSummary 后经
    # NarrativeVisionMemory.sediment_from_consumer 落 source='vision' 记忆。
    # 装配函数幂等、异常隔离（失败仅告警，不影响主服务启动）。
    def _register_vision_pipeline():
        from server.core.vision.pipeline import register_vision_pipeline

        return register_vision_pipeline()

    await init_service("主动视觉管线", _register_vision_pipeline, logger_=lifespan_logger)

    yield

    lifespan_logger.info("正在关闭CX-O服务...")

    # L7: 显式取消 lifespan 后台任务（如 LLM/Embedding 预热），防止 shutdown
    # 之后任务继续运行或异常逸出无人消费。仿照 cluster/manager.shutdown 的
    # 快照 → 逐个 cancel → gather(return_exceptions=True) → clear 模式。
    if _lifespan_background_tasks:
        for _bg_task in list(_lifespan_background_tasks):
            _bg_task.cancel()
        try:
            await asyncio.gather(*list(_lifespan_background_tasks), return_exceptions=True)
        except Exception as _bg_gather_e:  # pragma: no cover —— return_exceptions 下不应抛出
            lifespan_logger.warning(f"lifespan 后台任务取消等待异常（不影响关闭）: {_bg_gather_e}")
        _lifespan_background_tasks.clear()

    # 哨兵集群优雅关闭（逆序：flush 未同步变更 → 广播主动下线 → 停客户端）
    cluster_manager = getattr(services, "cluster_manager", None)
    if cluster_manager is not None:
        await shutdown_service("哨兵集群", cluster_manager.shutdown, logger_=lifespan_logger)
    instance_registry = getattr(services, "instance_registry", None)
    if instance_registry is not None:
        await shutdown_service("实例注册表", instance_registry.shutdown, logger_=lifespan_logger)

    # DocumentMemoryManager 关闭（迁移自 CXHMS）
    if services.document_memory_manager:
        try:
            services.document_memory_manager.close()
            lifespan_logger.info("DocumentMemoryManager 已关闭")
        except Exception as e:
            lifespan_logger.warning(f"DocumentMemoryManager 关闭失败: {e}")

    if hasattr(services, 'cxfc_manager') and services.cxfc_manager:
        await shutdown_service("CXFC管理器", services.cxfc_manager.shutdown, logger_=lifespan_logger)
    if hasattr(services, 'cxfc_discovery') and services.cxfc_discovery:
        await shutdown_service("CXFC发现服务", services.cxfc_discovery.stop_discovery, logger_=lifespan_logger)

    # dream/autonomy 生命周期补全（Task 6.4）：停双引擎 + flush 生理存储
    await _shutdown_dream_autonomy(services, lifespan_logger)

    # M5（第五轮）: 旧实现 `if services.graph_database:` 恒为 None（懒创建实例
    # 从不注册到 services），关闭分支是死代码。改为统一关闭依赖层注册表
    # 中全部 per-agent 图数据库。
    async def _shutdown_graph():
        from server.dependencies import close_all_graph_databases

        close_all_graph_databases()

    await shutdown_service("图数据库", _shutdown_graph, logger_=lifespan_logger)

    async def _shutdown_knowledge():
        registry = getattr(services, "knowledge_registry", None)
        if registry is not None:
            registry.close_all()

    # 知识库关闭失败只告警，不阻断后续关闭步骤
    await shutdown_service("知识库", _shutdown_knowledge, logger_=lifespan_logger)

    async def _shutdown_alarm():
        from server.core.alarm import get_alarm_manager
        get_alarm_manager().shutdown()

    await shutdown_service("AlarmManager", _shutdown_alarm, logger_=lifespan_logger)

    async def _shutdown_ws_cleanup():
        from server.core.websocket.manager import get_websocket_manager
        await get_websocket_manager().stop_cleanup_task()

    await shutdown_service("WebSocket管理器cleanup任务", _shutdown_ws_cleanup, logger_=lifespan_logger)

    # 会话清理后台任务对称停止（仅本 worker 启动过才停）
    if getattr(services, "session_cleanup_started", None):
        async def _shutdown_session_cleanup():
            from server.core.session.cleanup import (
                stop_context_session_cleanup,
                stop_session_cleanup,
            )

            await stop_session_cleanup()
            await stop_context_session_cleanup()

        await shutdown_service("会话清理任务", _shutdown_session_cleanup, logger_=lifespan_logger)

    # audit_logs 保留期巡检对称停止
    if getattr(services, "retention_sweeper", None):
        await shutdown_service(
            "保留期巡检任务", services.retention_sweeper.stop, logger_=lifespan_logger
        )

    if services.decay_batch_processor:
        await shutdown_service("批量衰减处理器", services.decay_batch_processor.stop, logger_=lifespan_logger)

    if hasattr(services, 'task_scheduler') and services.task_scheduler:
        await shutdown_service("任务调度服务", services.task_scheduler.stop, logger_=lifespan_logger)

    if services.acp_manager:
        await shutdown_service("ACP管理器", services.acp_manager.stop, logger_=lifespan_logger)

    if services.memory_manager:
        await shutdown_service("记忆管理器", services.memory_manager.shutdown, logger_=lifespan_logger)

    if services.async_memory_manager:
        await shutdown_service("异步记忆管理器", services.async_memory_manager.close, logger_=lifespan_logger)

    async def _shutdown_plugins():
        from server.core.plugins.manager import get_plugin_manager
        await get_plugin_manager().shutdown()

    await shutdown_service("PluginManager", _shutdown_plugins, logger_=lifespan_logger)

    if services.model_router:
        await shutdown_service("模型路由器", services.model_router.close, logger_=lifespan_logger)

    asr_service = get_asr_service()
    await shutdown_service("ASR服务", asr_service.shutdown, logger_=lifespan_logger)

    tts_service = get_tts_service()
    await shutdown_service("TTS服务", tts_service.shutdown, logger_=lifespan_logger)

    async def _close_http_client():
        from server.core.utils import close_shared_http_client
        await close_shared_http_client()

    # 关闭共享 HTTP 客户端 + T2 遗留的有界 IO 执行器 + 释放单 leader 锁。
    # try…finally 保证 leader 锁在关闭段必定释放（幂等；进程退出时 OS 亦会释放锁）。
    try:
        await shutdown_service("共享HTTP客户端", _close_http_client, logger_=lifespan_logger)

        # T2 遗留：关闭进程级有界 IO 线程池（幂等，异常仅记录不阻断关闭）
        try:
            from server.core.utils import shutdown_io_executor

            shutdown_io_executor()
            lifespan_logger.info("有界 IO 执行器已关闭")
        except Exception as _io_ex:
            lifespan_logger.warning(f"关闭 IO 执行器失败（不阻断关闭）: {_io_ex}")

        lifespan_logger.info("CX-O服务已关闭")
    finally:
        leader_guard.release()


def create_app() -> FastAPI:
    """创建并配置 FastAPI 应用，注册 API 路由与网关路由，返回应用实例。"""
    settings = get_settings()

    app = FastAPI(
        title="CX-O-SERVER",
        description="CX-O 统一服务端 - Gateway + Backend + ASR + TTS",
        version="1.0.0",
        lifespan=lifespan,
    )

    cors_config = getattr(settings, 'cors', None)
    cors_enabled = getattr(cors_config, 'enabled', True) if cors_config else True
    if cors_enabled:
        cors_origins = getattr(cors_config, 'origins', None) or []
        cors_credentials = getattr(cors_config, 'allow_credentials', False) if cors_config else False
        # 安全约束：origins 含通配符时禁止凭据（Starlette 会反射任意 Origin 并附带
        # Allow-Credentials，等价于允许任何网页带凭据跨域读写本服务）
        if "*" in cors_origins:
            cors_credentials = False
        app.add_middleware(
            CORSMiddleware,
            allow_origins=cors_origins or ["*"],
            allow_credentials=cors_credentials,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    from server.api.app import register_api_routes
    register_api_routes(app)

    from server.gateway.server import register_gateway_routes
    register_gateway_routes(app)

    return app


app = create_app()


def main():
    """读取配置并以 uvicorn 启动 CX-O-SERVER 服务（命令行入口）。"""
    settings = get_settings()
    host = getattr(settings.system, 'host', '0.0.0.0')
    port = getattr(settings.system, 'port', 8000)
    log_level = getattr(settings.system, 'log_level', 'info').lower()

    uvicorn.run(
        "server.main:app",
        host=host,
        port=port,
        log_level=log_level,
        reload=False,
        # workers 透传（默认 1，与现状完全一致）；仅作为显式 opt-in 扩容入口。
        # workers>1 时 uvicorn 以多进程加载 server.main:app，每个 worker 各跑一遍
        # lifespan；后台定时/告警/预热等全局副作用服务的去重由 lifespan 内的
        # 单 leader guard 承担（见 lifespan）。
        workers=getattr(settings.system, "workers", 1) or 1,
    )


if __name__ == "__main__":
    main()
