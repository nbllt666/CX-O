
"""FastAPI 应用工厂——组装路由、中间件与全局异常处理器。"""
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError

from server.api.exceptions import (
    ServiceError,
    core_exception_handler,
    service_exception_handler,
    generic_exception_handler,
    http_exception_handler,
    validation_exception_handler,
)
from server.api.middleware.performance import PerformanceMiddleware
from server.api.response import HealthResponse
from server.api.routers import (
    acp,
    admin,
    agents,
    anythingllm,
    avatar_manifest,
    archive,
    audio,
    autonomy,
    avatars,
    backup,
    chat,
    decision,
    dream,
    dreamtalk,
    face,
    firewall,
    physio,
    config,
    context,
    cxfc,
    discovery,
    distillation,
    graph,
    knowledge,
    memory,
    memory_chat,
    multimodal,
    presets,
    ref_audio_assets,
    service,
    stats,
    tools,
    vector,
    websocket,
    tuner,
    cluster,
    vision,
    meeting,
    motivation,
    voiceprint,
)
from server.config import get_settings
from server.dependencies import ServiceState

from server.core.logging_config import get_contextual_logger, setup_logging

settings = get_settings()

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

logger = get_contextual_logger(__name__)


def register_api_routes(app: FastAPI):
    """Register API routes onto an existing FastAPI app"""
    app.add_middleware(PerformanceMiddleware)

    app.include_router(chat.router, prefix="/api")
    app.include_router(config.router, prefix="/api")
    app.include_router(memory.router, prefix="/api")
    app.include_router(memory_chat.router, prefix="/api")
    # 模块11 独立知识库（/api/knowledge/*）：路由级强制管理密钥鉴权
    app.include_router(knowledge.router, prefix="/api")
    app.include_router(context.router, prefix="/api")
    app.include_router(tools.router, prefix="/api")
    app.include_router(acp.router, prefix="/api")
    app.include_router(service.router, prefix="/api")
    app.include_router(stats.router, prefix="/api")
    app.include_router(websocket.router, prefix="/api")
    app.include_router(graph.router, prefix="/api/graph")
    app.include_router(agents.router, prefix="/api")
    app.include_router(archive.router, prefix="/api")
    app.include_router(audio.router, prefix="/api")
    app.include_router(ref_audio_assets.router, prefix="/api")
    app.include_router(presets.router, prefix="/api")
    app.include_router(avatars.router, prefix="/api")
    app.include_router(avatar_manifest.router, prefix="/api")
    app.include_router(admin.router, prefix="/api")
    app.include_router(backup.router, prefix="/api")
    app.include_router(decision.router, prefix="/api")
    app.include_router(cxfc.router, prefix="/api")
    # 兼容直接向根路径发送注册/心跳/事件推送的外部 CXFC 插件（如 Sensordog 局域网广播上报）
    app.include_router(cxfc.router)
    # CX-O-Autonomy 自主系统 REST 端点（前端 Agent 生活控制页依赖），仅挂 /api 前缀
    app.include_router(autonomy.router, prefix="/api")
    # T13a 动机/情绪界面与隐私端点（/api/autonomy/affect/* + /api/autonomy/privacy/*）
    app.include_router(motivation.router, prefix="/api")
    # CX-O-Dream 梦境引擎 REST 端点（前端 DreamPage 管理页依赖），仅挂 /api 前缀
    app.include_router(dream.router, prefix="/api")
    # DreamTalk 会话式梦境 REST 端点（前端 DreamPage 梦境对话依赖），仅挂 /api 前缀
    app.include_router(dreamtalk.router, prefix="/api")
    # CX-O-Dream 生理信号 REST 端点（前端 DreamPage 生理信号区块依赖），仅挂 /api 前缀
    app.include_router(physio.router, prefix="/api")
    app.include_router(discovery.router, prefix="/api")
    app.include_router(vector.router, prefix="/api")
    app.include_router(multimodal.router, prefix="/api")
    # AnythingLLM 兼容 API（迁移自 CXHMS）：路由自带 /v1/* prefix，挂载时不加额外 prefix
    # 端点：/v1/auth, /v1/openai/*, /v1/workspaces, /v1/workspace/*, /v1/document/*
    app.include_router(anythingllm.router)
    # distillation router 自带 /api/v1/distillation prefix，挂载时不加额外 prefix
    app.include_router(distillation.router)
    # CXO-Tuner evolution 集成出口路由（/api/v1/tuner/*）
    app.include_router(tuner.router, prefix="/api")
    # 哨兵集群 REST（/api/cluster/*）
    app.include_router(cluster.router, prefix="/api")
    # 集群节点间接收路由（/cluster/{op}）：sender 端点形状由 _common.build_endpoint 决定，
    # 为 {scheme}://{base}/cluster/{op} 根级路径，必须不加 /api 前缀挂载才能命中。
    # cluster.enabled=false 时仅返回 503 CLUSTER_DISABLED，零摩擦不生效任何新代码路径。
    app.include_router(cluster.peer_router)
    # 主动视觉视频片段上传（/api/vision/clip）—— 独立异步队列底座
    app.include_router(vision.router, prefix="/api")
    # 多 Agent 语音会议协调器 REST（/api/meeting/*）—— enabled=false 时零侵入
    app.include_router(meeting.router, prefix="/api")
    # 声纹识别 REST（/api/voiceprint/*）
    app.include_router(voiceprint.router, prefix="/api")
    # 人脸档案 REST（/api/face/*）—— 对称声纹三层架构
    app.include_router(face.router, prefix="/api")
    # 弹幕防火墙运营端点（/api/firewall/*）：统计 / 封禁 CRUD / 处置留痕分页
    app.include_router(firewall.router, prefix="/api")

    # E3 双异常体系收敛：CoreException 全局 handler——core 侧异常（ACPError/
    # MemoryOperationError/VectorStoreError/MCPError 等）未被路由捕获时不再落
    # generic handler 变 500 INTERNAL_ERROR，保留错误码与详情。Starlette 按
    # 异常类型 MRO 精确匹配 handler，与 ServiceError/Exception 注册顺序无关。
    from server.core.exceptions import CoreException

    app.add_exception_handler(CoreException, core_exception_handler)
    app.add_exception_handler(ServiceError, service_exception_handler)
    app.add_exception_handler(HTTPException, http_exception_handler)
    app.add_exception_handler(RequestValidationError, validation_exception_handler)
    app.add_exception_handler(Exception, generic_exception_handler)

    @app.get("/health", response_model=HealthResponse)
    async def health_check(request: Request):
        services: ServiceState = request.app.state.services
        components = {
            "memory_manager": services.memory_manager is not None,
            "context_manager": services.context_manager is not None,
            "acp_manager": services.acp_manager is not None,
            "llm_client": services.llm_client is not None,
            "model_router": services.model_router is not None,
            "asr_service": services.asr_service is not None,
            "tts_service": services.tts_service is not None,
        }
        vector_ok = bool(
            services.memory_manager
            and getattr(services.memory_manager, "is_vector_search_enabled", lambda: False)()
        )
        return HealthResponse(
            status="healthy" if all(components.values()) else "degraded",
            version="1.0.0",
            components=components,
            database={"status": "healthy" if services.memory_manager is not None else "unhealthy"},
            memory={"status": "healthy" if services.memory_manager is not None else "unhealthy"},
            vector_store={"status": "healthy" if vector_ok else "unhealthy"},
        )

    @app.get("/")
    async def root():
        return {
            "service": "CX-O-SERVER",
            "version": "1.0.0",
            "description": "CX-O Server",
            "docs": "/docs",
            "redoc": "/redoc",
        }
