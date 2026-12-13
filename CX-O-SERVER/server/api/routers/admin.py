"""管理端点——API 密钥、运行时配置与数据管理接口。"""
import asyncio
import logging
import os
import secrets
import uuid
from datetime import datetime
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

from server.core.logging_config import get_contextual_logger
from server.core.admin.control_plane import resolve_invoke_result
from server.core.admin.cluster_bridge import resolve_cluster_result
from server.core.utils import run_io
from server.api.routers._pagination import clamp_pagination

router = APIRouter()
logger = get_contextual_logger(__name__)

def _admin_api_key() -> str:
    """C7: 惰性读取管理密钥——避免导入期冻结 env，运行期变更（如测试/热更新）可生效。

    gateway/server.py 的 /control 代理仍保持每请求 os.environ 读取行为，不受影响。
    """
    return os.environ.get("ADMIN_API_KEY", "")


# 项目根目录（c:\CX-O\CX-O-SERVER）：本文件位于 server/api/routers/ 下，向上 4 级即项目根。
# 与 audio.py/config.py/avatars.py/agents.py 的 _PROJECT_ROOT 模式对齐（rules-0 §三：禁止相对路径）。
_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent.parent
_DATA_DIR = _PROJECT_ROOT / "data"
_BACKUP_DIR = _DATA_DIR / "backups"


# ---------------------------------------------------------------------------
# B10 修复: PUT /admin/config 添加 Pydantic schema 校验
# 原实现接收 config: Dict，任意嵌套结构都会被写入 settings，缺少 schema 校验。
# ---------------------------------------------------------------------------


class LLMConfigUpdate(BaseModel):
    """LLM 配置更新片段。"""

    provider: Optional[str] = None
    model: Optional[str] = None


class VectorConfigUpdate(BaseModel):
    """向量配置更新片段。"""

    enabled: Optional[bool] = None


class ACPConfigUpdate(BaseModel):
    """ACP 配置更新片段。"""

    enabled: Optional[bool] = None
    agent_name: Optional[str] = None


class SystemConfigUpdate(BaseModel):
    """系统配置更新片段。"""

    debug: Optional[bool] = None


class AdminConfigUpdate(BaseModel):
    """管理员配置更新请求体 schema。"""

    llm: Optional[LLMConfigUpdate] = None
    vector: Optional[VectorConfigUpdate] = None
    acp: Optional[ACPConfigUpdate] = None
    system: Optional[SystemConfigUpdate] = None


def verify_admin_api_key(x_api_key: Optional[str] = Header(None)) -> bool:
    """校验管理端 API 密钥，未配置或校验失败时抛出 403。"""
    admin_key = _admin_api_key()
    if not admin_key:
        raise HTTPException(status_code=403, detail="Admin API key not configured")
    if not x_api_key or not secrets.compare_digest(x_api_key, admin_key):
        raise HTTPException(status_code=403, detail="Invalid API key")
    return True


@router.get("/admin/dashboard")
async def get_dashboard(x_api_key: Optional[str] = Header(None)):
    """获取管理后台仪表盘统计。"""
    # B10 修复: verify_admin_api_key 在认证失败时已 raise 403，
    # 永远不会返回 False，原 401 路径为死代码，已删除。
    verify_admin_api_key(x_api_key)

    from server.dependencies import get_acp_manager, get_context_manager, get_memory_manager

    stats = {"memory": {}, "context": {}, "acp": {}}
    errors: list = []

    try:
        memory_mgr = get_memory_manager()
        # 经 run_io 把 memory 统计的同步 sqlite 聚合查询移入 IO 线程池
        stats["memory"] = await run_io(memory_mgr.get_statistics)
    except Exception as e:
        logger.warning(f"获取内存管理统计失败: {e}")
        errors.append("memory")

    try:
        context_mgr = get_context_manager()
        # 经 run_io 把 context 统计的同步 sqlite 聚合查询移入 IO 线程池
        stats["context"] = await run_io(context_mgr.get_statistics)
    except Exception as e:
        logger.warning(f"获取上下文管理统计失败: {e}")
        errors.append("context")

    try:
        acp_mgr = get_acp_manager()
        stats["acp"] = await acp_mgr.get_statistics()
    except Exception as e:
        logger.warning(f"获取ACP统计失败: {e}")
        errors.append("acp")

    payload = {
        "status": "degraded" if errors else "success",
        "timestamp": datetime.now().isoformat(),
        "dashboard": stats,
    }
    # 仅在降级时追加 errors，成功路径字段结构保持不变（兼容前端既有读取）
    if errors:
        payload["errors"] = errors
    return payload


@router.get("/admin/stats")
async def get_stats(x_api_key: Optional[str] = Header(None)):
    # B10 修复: verify_admin_api_key 在认证失败时已 raise 403，
    # 永远不会返回 False，原 401 路径为死代码，已删除。
    verify_admin_api_key(x_api_key)

    from server.dependencies import get_context_manager, get_memory_manager
    from server.core.tools.registry import tool_registry

    stats = {"memory": {}, "context": {}, "tools": {}}
    errors: list = []

    try:
        memory_mgr = get_memory_manager()
        # 经 run_io 把 memory 统计的同步 sqlite 聚合查询移入 IO 线程池
        stats["memory"] = await run_io(memory_mgr.get_statistics)
    except Exception as e:
        logger.warning(f"获取内存管理统计失败: {e}")
        errors.append("memory")

    try:
        context_mgr = get_context_manager()
        # 经 run_io 把 context 统计的同步 sqlite 聚合查询移入 IO 线程池
        stats["context"] = await run_io(context_mgr.get_statistics)
    except Exception as e:
        logger.warning(f"获取上下文管理统计失败: {e}")
        errors.append("context")

    try:
        stats["tools"] = tool_registry.get_tool_stats()
    except Exception as e:
        logger.warning(f"获取工具统计失败: {e}")
        errors.append("tools")

    payload = {
        "status": "degraded" if errors else "success",
        "statistics": stats,
    }
    # 仅在降级时追加 errors，成功路径字段结构保持不变（兼容前端既有读取）
    if errors:
        payload["errors"] = errors
    return payload


@router.get("/admin/health")
async def health_check():
    """健康检查端点 - 不需要认证"""
    from server.dependencies import get_acp_manager, get_context_manager, get_memory_manager

    health = {"memory": "unknown", "context": "unknown", "acp": "unknown"}

    try:
        get_memory_manager()
        health["memory"] = "healthy"
    except Exception:
        health["memory"] = "unhealthy"

    try:
        get_context_manager()
        health["context"] = "healthy"
    except Exception:
        health["context"] = "unhealthy"

    try:
        acp_mgr = get_acp_manager()
        await acp_mgr.get_statistics()
        # BUG-B-M9 修复: 原判断 acp_stats.get("total_agents", 0) >= 0 恒为 True
        # (数量不可能为负),无意义。能成功获取统计信息即说明 ACP 健康。
        health["acp"] = "healthy"
    except Exception:
        health["acp"] = "unhealthy"

    overall = "healthy" if all(h == "healthy" for h in health.values()) else "degraded"

    return {"status": overall, "components": health}


@router.get("/admin/config")
async def get_config(x_api_key: Optional[str] = Header(None)):
    # B10 修复: verify_admin_api_key 在认证失败时已 raise 403，
    # 永远不会返回 False，原 401 路径为死代码，已删除。
    verify_admin_api_key(x_api_key)

    from server.config import get_settings
    settings = get_settings()

    return {
        "status": "success",
        "config": {
            "llm": {"provider": settings.config.llm.provider, "model": settings.config.llm.model},
            "vector": {"enabled": settings.config.vector.enabled},
            "acp": {
                "enabled": settings.config.acp.enabled,
                "agent_name": settings.config.acp.agent_name,
            },
            "system": {"debug": settings.config.system.debug},
        },
    }


@router.put("/admin/config")
async def update_config(config: AdminConfigUpdate, x_api_key: Optional[str] = Header(None)):
    # B10 修复: verify_admin_api_key 在认证失败时已 raise 403，
    # 永远不会返回 False，原 401 路径为死代码，已删除。
    # B10 修复: 参数类型从 Dict 改为 AdminConfigUpdate，添加 schema 校验。
    verify_admin_api_key(x_api_key)

    from server.config import get_settings
    settings = get_settings()

    try:
        if config.llm:
            if config.llm.provider is not None:
                provider = config.llm.provider
                if provider not in ["ollama", "vllm"]:
                    raise HTTPException(status_code=400, detail=f"不支持的LLM提供商: {provider}")
                settings.config.llm.provider = provider
            if config.llm.model is not None:
                settings.config.llm.model = config.llm.model

        if config.vector:
            if config.vector.enabled is not None:
                settings.config.vector.enabled = config.vector.enabled

        if config.acp:
            if config.acp.enabled is not None:
                settings.config.acp.enabled = config.acp.enabled
            if config.acp.agent_name is not None:
                settings.config.acp.agent_name = config.acp.agent_name

        if config.system:
            if config.system.debug is not None:
                settings.config.system.debug = config.system.debug

        # G1/A6: save_config 为同步原子写盘（内部持 _CONFIG_SAVE_LOCK），
        # 整体经 run_io 卸载到 IO 线程池——锁获取随方法一起进入线程，写锁语义不变
        await run_io(settings.save_config)

        logger.info("管理员更新了系统配置")

        return {"status": "success", "message": "配置已更新"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"更新配置失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="更新配置失败")


def _read_log_tail(path: str, max_lines: int) -> list:
    """E7 修复：反向块读日志文件尾部，仅解析末尾 max_lines 行。

    seek 到文件尾按 64KB 块向前读，凑够所需换行数即停；替代原先 readlines()
    的整文件载入行为。块边界切断的行通过保留残段与下一块拼接解决；
    未读到文件头时丢弃第一段（必不完整）。
    """
    chunk_size = 65536
    data = b""
    pos = None
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        pos = f.tell()
        # 多读一行余量：split 后需保证完整行数量 >= max_lines
        while pos > 0 and data.count(b"\n") <= max_lines:
            step = min(chunk_size, pos)
            pos -= step
            f.seek(pos)
            data = f.read(step) + data

    segments = data.split(b"\n")
    if pos != 0 and len(segments) > 0:
        segments = segments[1:]  # 首段为跨块的半截行，丢弃
    lines = [
        seg.decode("utf-8", errors="replace").rstrip("\r")
        for seg in segments
    ]
    # split 在结尾换行处产生的空串对应旧实现 rstrip 后消失的行为，剔除
    if lines and lines[-1] == "":
        lines.pop()
    return lines[-max_lines:]


@router.get("/admin/logs")
async def get_logs(level: str = "INFO", lines: int = 50, x_api_key: Optional[str] = Header(None)):
    # B10 修复: verify_admin_api_key 在认证失败时已 raise 403，
    # 永远不会返回 False，原 401 路径为死代码，已删除。
    # 2026-08-23 修复: 取消占位实现，改为真实读取服务端日志（与 /service/logs 一致）。
    verify_admin_api_key(x_api_key)

    if lines > 1000:
        lines = 1000
    if lines < 1:
        lines = 50

    valid_levels = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
    if level.upper() not in valid_levels:
        level = "INFO"

    try:
        from server.api.routers.service import _backend_log_path

        log_file = _backend_log_path
        if not log_file:
            from server.api.routers.service import get_project_root

            log_file = os.path.join(get_project_root(), "logs", "cxo.log")
        if os.path.exists(log_file):
            # E7 修复: 改为反向块读，只取末尾 lines 行，不再整文件进内存
            # G1/A4: 块读为同步阻塞 IO，async 路由内经线程包裹避免卡事件循环
            tail_lines = await asyncio.to_thread(_read_log_tail, log_file, lines)
            # 保持 logs 为数组类型（原接口契约），避免前端对返回类型变化解析失败
            return {"status": "success", "logs": tail_lines, "total": len(tail_lines), "level": level, "lines": lines}
        return {"status": "success", "logs": ["No log file available"], "total": 0, "level": level, "lines": lines}
    except Exception as e:
        logger.error(f"Failed to read logs: {e}", exc_info=True)
        return {"status": "error", "logs": [f"读取日志失败: {e}"], "total": 0, "level": level, "lines": lines}


@router.post("/admin/backup")
async def create_backup(x_api_key: Optional[str] = Header(None)):
    """创建数据目录的压缩备份。"""
    # B10 修复: verify_admin_api_key 在认证失败时已 raise 403，
    # 永远不会返回 False，原 401 路径为死代码，已删除。
    verify_admin_api_key(x_api_key)

    import os
    import zipfile

    try:
        # 使用基于文件位置的项目绝对路径（_DATA_DIR/_BACKUP_DIR），消除 CWD 依赖。
        data_dir = str(_DATA_DIR)
        backup_dir = str(_BACKUP_DIR)

        if not os.path.exists(data_dir):
            raise HTTPException(status_code=400, detail="数据目录不存在")

        if not os.path.exists(backup_dir):
            os.makedirs(backup_dir)

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_name = f"backup_{timestamp}"
        backup_path = f"{backup_dir}/{backup_name}.zip"

        def _pack_zip() -> None:
            """同步打包数据目录（移入线程池执行，避免 os.walk+zipfile 压缩阻塞事件循环）。"""
            # BUG-B-M8 修复: 排除 data/backups 目录,避免备份嵌套导致体积指数增长。
            # 原实现使用 shutil.make_archive 打包整个 data 目录,其中包含 data/backups,
            # 导致每次备份都包含历史备份,体积指数增长。
            with zipfile.ZipFile(backup_path, "w", zipfile.ZIP_DEFLATED) as zipf:
                for root, dirs, files in os.walk(data_dir):
                    # 排除 backups 子目录,避免递归打包历史备份
                    if "backups" in dirs:
                        dirs.remove("backups")
                    for file in files:
                        file_path = os.path.join(root, file)
                        arcname = os.path.relpath(file_path, data_dir)
                        zipf.write(file_path, arcname)

        await run_in_threadpool(_pack_zip)

        logger.info(f"创建备份: {backup_path}")

        return {
            "status": "success",
            "path": backup_path,
            "message": f"备份已创建: {backup_name}.zip",
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"创建备份失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="创建备份失败")


# ===========================================================================
# CX-A 管理面（spec admin-plane-sentinel-cluster Part A）——新增端点
# 依赖 admin.enabled=true 时由 main.py 注入模块级运行时；未注入时端点按 503 disabled。
# 认证走 AdminAuth（Bearer token + request_id 防重放 + 限流）。
# ===========================================================================
_admin_auth = None
_control_plane = None
_manifest = None
_instance_registry = None
_cluster_bridge = None
_services = None


def inject_admin_runtime(auth, control_plane, manifest, instance_registry, cluster_bridge, services):
    """注入 CX-A 管理面运行时（main.py lifespan 调用；admin.enabled=true 时）。"""
    global _admin_auth, _control_plane, _manifest, _instance_registry, _cluster_bridge, _services
    from server.core.admin.cluster_bridge import audit_now as _audit_impl
    global audit_now
    audit_now = _audit_impl
    _admin_auth = auth
    _control_plane = control_plane
    _manifest = manifest
    _instance_registry = instance_registry
    _cluster_bridge = cluster_bridge
    _services = services


def _admin_unavailable():
    raise HTTPException(status_code=503, detail="CX-A 管理面未启用（admin.enabled=false）")


def _admin_guard(request: Request, required: str, request_id: str = None):
    """校验 Bearer token 足够权限 + 可选防重放 + 限流。未注入/未启用抛 503。"""
    if _admin_auth is None:
        _admin_unavailable()
    auth_header = (request.headers.get("Authorization") or "").strip()
    token = auth_header[7:] if auth_header.startswith("Bearer ") else auth_header
    try:
        level = _admin_auth.authenticate(token)
        _admin_auth.check_required_level(level, required)
        # M-E 修复: check_rate_limit 提前到 check_replay 之前——防重放会登记
        # request_id，若限流在后被拒，该 request_id 已被白耗无法复用。
        _admin_auth.check_rate_limit()
        if request_id:
            _admin_auth.check_replay(request_id)
    except HTTPException:
        raise
    except Exception as e:
        # G3: 认证/限流/重放/禁用错误按语义映射状态码，不再统一 403
        from server.core.admin.auth import (
            AdminAuthError,
            AdminForbiddenError,
            AdminRateLimitedError,
            AdminReplayError,
        )

        if isinstance(e, AdminAuthError):
            raise HTTPException(status_code=401, detail=str(e))
        if isinstance(e, AdminRateLimitedError):
            raise HTTPException(status_code=429, detail=str(e))
        if isinstance(e, (AdminForbiddenError, AdminReplayError)):
            raise HTTPException(status_code=403, detail=str(e))
        raise HTTPException(status_code=403, detail=str(e))
    return level


@router.get("/admin/manifest")
async def admin_manifest(request: Request):
    _admin_guard(request, "readonly")
    if _manifest is None:
        _admin_unavailable()
    cluster_state = None
    if _cluster_bridge is not None:
        # M-E: read_state 可能返回内嵌协程包装，先解包取真实数据再判断
        raw = await resolve_cluster_result(_cluster_bridge.read_state())
        if isinstance(raw, dict) and raw.get("status") not in ("cluster_disabled", "error"):
            cluster_state = raw
        else:
            cluster_state = {"enabled": False}
    return _manifest.build(cluster_state)


@router.get("/admin/status")
async def admin_status(request: Request):
    _admin_guard(request, "readonly")
    cluster_snapshot = (
        await resolve_cluster_result(_cluster_bridge.read_state())
        if _cluster_bridge is not None
        else {"enabled": False}
    )
    snapshot = {
        "models": (_manifest.detect_models() if _manifest else {}),
        "capabilities": (_manifest.detect_capabilities() if _manifest else {}),
        "cluster": cluster_snapshot,
    }
    return {"status": "success", "snapshot": snapshot}


class _ControlRequest(BaseModel):
    action: str
    target: str
    agent_id: Optional[str] = "default"
    request_id: str
    params: dict = {}


class _BatchRequest(BaseModel):
    request_id: str
    mode: str = "sequential"
    stop_on_error: bool = True
    steps: list = []


class _StepItem(BaseModel):
    target: str
    action: str
    agent_id: Optional[str] = "default"
    params: dict = {}


class _BatchRespStep(BaseModel):
    step: int
    ok: bool
    result: dict = {}
    duration_ms: float = 0


@router.post("/admin/control")
async def admin_control(request: Request, req: _ControlRequest):
    _admin_guard(request, "operator", request_id=req.request_id)
    if _control_plane is None:
        _admin_unavailable()
    try:
        import time
        t0 = time.monotonic()
        result = _control_plane.dispatch(req.action, req.target, req.request_id, req.agent_id or "default", req.params or {})
        # H1: dispatch 顶层恒为 dict，旧 iscoroutine 判断恒 False；result 可能
        # 内嵌裸协程（async 服务方法），统一 await 后替换保证可序列化。
        # M-E: cluster 分支结果可能内嵌 PendingClusterResult 协程包装，先解包
        # 再走既有 resolve_invoke_result（两条路 admin_control/batch 均如此）。
        result = await resolve_invoke_result(await resolve_cluster_result(result))
        # C3: 审计写为阻塞 IO，经线程包裹避免卡事件循环（审计必须可靠，接受微秒级延迟）
        await asyncio.to_thread(
            audit_now, "CX-A", "info", "control", f"{req.target}/{req.action}", "管理面控制动作完成",
            request_id=req.request_id,
            detail={"elapsed_ms": round((time.monotonic() - t0) * 1000, 1)},
        )
        return {"status": "success", "result": result}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/admin/batch")
async def admin_batch(request: Request, req: _BatchRequest):
    _admin_guard(request, "operator", request_id=req.request_id)
    if _control_plane is None:
        _admin_unavailable()
    if not req.steps:
        raise HTTPException(status_code=400, detail="steps 不能为空")
    steps: list = []
    for i, st in enumerate(req.steps):
        if not isinstance(st, dict):
            raise HTTPException(status_code=400, detail=f"step[{i}] 必须是对象")
        steps.append(_StepItem(**st))

    class _ClusterResolvingDispatch:
        """AdminBatchExecutor 适配层（M-E）：原路由实现先经 resolve_cluster_result
        解包 cluster 分支的 PendingClusterResult 包装，再走 resolve_invoke_result；
        executor 内部仅做后者，故在此包装 dispatch 补齐解包链，保持响应契约不变。
        """

        def __init__(self, control_plane):
            self._control_plane = control_plane

        def dispatch(self, *args, **kwargs):
            return resolve_cluster_result(self._control_plane.dispatch(*args, **kwargs))

    # 委托 AdminBatchExecutor（server/core/admin/batch.py）执行编排；
    # agent_id 显式 None 归一化为 "default"、非 parallel 一律 sequential，
    # 均与原内联实现语义一致。
    from server.core.admin.batch import AdminBatchExecutor

    executor = AdminBatchExecutor(_ClusterResolvingDispatch(_control_plane))
    steps_payload = [
        {
            "target": st.target,
            "action": st.action,
            "agent_id": st.agent_id or "default",
            "params": st.params or {},
        }
        for st in steps
    ]
    batch_mode = "parallel" if req.mode == "parallel" else "sequential"
    batch_result = await executor.execute(
        req.request_id, batch_mode, steps_payload, stop_on_error=req.stop_on_error
    )
    out = batch_result["steps"]
    # C3: 审计写为阻塞 IO，经线程包裹避免卡事件循环（审计必须可靠，接受微秒级延迟）
    await asyncio.to_thread(
        audit_now, "CX-A", "info", "batch", f"mode={req.mode}", "批量编排执行",
        request_id=req.request_id, detail={"steps": len(steps), "completed": len(out)},
    )
    return {"status": "success", "mode": req.mode, "steps": out}


@router.get("/admin/audit")
async def admin_audit(request: Request, limit: int = 50, offset: int = 0):
    _admin_guard(request, "readonly")
    # T-07: 分页钳制统一走 _pagination.clamp_pagination
    limit, offset = clamp_pagination(limit, offset)
    from server.core.admin.cluster_bridge import _audit_read
    # C3: 审计文件读为阻塞 IO（已改反向块读），再包线程池避免卡事件循环
    items = await run_in_threadpool(_audit_read, limit, offset)
    return {"status": "success", "items": items}


# ===========================================================================
# 管理接口增强（spec enhance-cxfc-admin-and-integrate-dream 三）：
#   - POST /admin/prompt/preview  提示词装配预览（readonly，零副作用）
#   - GET  /admin/model-context   模型上下文参数回显（readonly）
#   - PUT  /admin/model-context   模型上下文参数修改（operator；global 走
#         control_plane config.update 白名单，agent 级走 agents 持久化）
# ===========================================================================


class _PromptPreviewRequest(BaseModel):
    """POST /admin/prompt/preview 请求体（readonly 级，零副作用预览）。"""

    agent_id: str
    user_message: str
    history: Optional[list] = None
    is_realtime_voice: bool = False
    acp_context: Optional[dict] = None
    include_hidden_prompts: bool = True


class _ModelContextUpdateRequest(BaseModel):
    """PUT /admin/model-context 请求体。

    - global：{path: value} 白名单映射（委托 control_plane config.update）
    - agent_id + system_prompt/model/max_tokens/temperature：agent 级更新
      （复用 agents 路由的 _update_agents_locked 持久化，勿重复造轮子）
    """

    # 字段名 global 为 Python 关键字，经 alias 接收 JSON 的 "global" 键
    global_config: Optional[dict] = Field(default=None, alias="global")
    agent_id: Optional[str] = None
    system_prompt: Optional[str] = None
    model: Optional[str] = None
    max_tokens: Optional[int] = None
    temperature: Optional[float] = None
    request_id: Optional[str] = None


@router.post("/admin/prompt/preview")
async def admin_prompt_preview(request: Request, req: _PromptPreviewRequest):
    """提示词装配预览（readonly）：零副作用回显 build_messages 装配结果。"""
    _admin_guard(request, "readonly")
    from server.core.admin.control_plane import AdminControlError
    from server.core.admin.prompt_preview import build_preview_messages

    # 装配含 YAML 读取等文件 IO，保守经线程池避免卡事件循环
    try:
        preview = await run_in_threadpool(
            build_preview_messages,
            req.agent_id,
            req.user_message,
            req.history,
            req.is_realtime_voice,
            req.acp_context,
            req.include_hidden_prompts,
        )
    except AdminControlError as e:
        # 参数非法 / Agent 不存在 / 装配失败 → 400 + ADMIN_* 错误码
        raise HTTPException(status_code=400, detail=str(e))
    # C3: 审计写为阻塞 IO，经线程包裹避免卡事件循环（与 admin_control 同模式）
    await asyncio.to_thread(
        audit_now, "CX-A", "info", "prompt_preview", req.agent_id, "提示词装配预览",
        detail={"branch": preview.get("branch"), "messages": len(preview.get("messages", []))},
    )
    return {"status": "success", "preview": preview}


@router.get("/admin/model-context")
async def admin_get_model_context(request: Request, agent_id: Optional[str] = None):
    """模型上下文参数回显（readonly）：全局 models.* + 指定 agent 的生效参数。"""
    _admin_guard(request, "readonly")
    from server.config import get_settings

    settings = get_settings()
    models = settings.config.models
    # _explicit 为 ModelsConfig 私有属性（配置文件中显式存在的槽位集合）；
    # 测试替身可能未携带该属性，用 getattr 兜底
    explicit = getattr(models, "_explicit", None) or set()
    defaults = dict(getattr(models, "defaults", None) or {})
    slots: dict = {}
    # 动态枚举 ModelConfig 槽位（外部增量如 models.dream 自动纳入），defaults
    # 为 str 映射非槽位配置，跳过
    from server.config import ModelConfig

    for slot in models.__class__.model_fields:
        if slot == "defaults":
            continue
        slot_cfg = getattr(models, slot, None)
        if not isinstance(slot_cfg, ModelConfig):
            continue
        slots[slot] = {
            "model": getattr(slot_cfg, "model", None),
            "max_tokens": getattr(slot_cfg, "max_tokens", None),
            "temperature": getattr(slot_cfg, "temperature", None),
            "host": getattr(slot_cfg, "host", None),
            "port": getattr(slot_cfg, "port", None),
            "explicit": slot in explicit,
            "following": defaults.get(slot) if slot not in explicit else None,
        }
    result = {"global": {"models": slots, "defaults": defaults}}
    if agent_id:
        from server import chat_helpers

        agent = chat_helpers.get_agent_config(agent_id)
        if agent is None:
            raise HTTPException(status_code=404, detail=f"Agent '{agent_id}' 不存在")
        result["agent"] = {
            "agent_id": agent_id,
            "system_prompt": agent.get("system_prompt", ""),
            "model": agent.get("model", "main"),
            "max_tokens": agent.get("max_tokens"),
            "temperature": agent.get("temperature"),
        }
    return {"status": "success", "model_context": result}


@router.put("/admin/model-context")
async def admin_update_model_context(request: Request, req: _ModelContextUpdateRequest):
    """模型上下文参数修改（operator）。

    - global：{path: value} 白名单映射，委托 control_plane config.update
      （白名单校验 + save_config 落盘 + 缓存失效 + 热更新判定）
    - agent_id：agent 级 system_prompt/model/max_tokens/temperature 更新，
      复用 agents 路由的 _update_agents_locked（锁内读改写 + 写后失效读缓存）
    """
    _admin_guard(request, "operator")
    updated: dict = {"global": None, "agent": None}

    if req.global_config:
        if _control_plane is None:
            _admin_unavailable()
        try:
            result = await resolve_invoke_result(
                _control_plane.dispatch(
                    "update", "config", req.request_id or uuid.uuid4().hex,
                    "default", dict(req.global_config),
                )
            )
            updated["global"] = result.get("result")
        except Exception as e:
            # 白名单外 / 类型错误 / 落盘失败 → 400 + 控制面 ADMIN_* 错误码
            raise HTTPException(status_code=400, detail=str(e))

    if req.agent_id:
        fields = {
            k: v for k, v in {
                "system_prompt": req.system_prompt,
                "model": req.model,
                "max_tokens": req.max_tokens,
                "temperature": req.temperature,
            }.items() if v is not None
        }
        if not fields:
            raise HTTPException(
                status_code=400,
                detail="agent 级更新需提供至少一个字段（system_prompt/model/max_tokens/temperature）",
            )
        from server.api.routers.agents import _update_agents_locked

        def _mutator(agents):
            # 与 agents.update_agent 同模式：锁内 404 校验 + 字段更新
            idx = next((i for i, a in enumerate(agents) if a.get("id") == req.agent_id), None)
            if idx is None:
                raise HTTPException(status_code=404, detail=f"Agent '{req.agent_id}' 不存在")
            agents[idx].update(fields)
            agents[idx]["updated_at"] = datetime.now().isoformat()

        try:
            agents_after = await run_in_threadpool(_update_agents_locked, _mutator)
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"agent 级更新失败: {e}")
        agent = next((a for a in agents_after if a.get("id") == req.agent_id), None)
        if agent is not None:
            updated["agent"] = {
                k: agent.get(k)
                for k in ("id", "system_prompt", "model", "max_tokens", "temperature")
            }
        # 防御性双重失效：_update_agents_locked 已删 all_agents 缓存，此处幂等再删一次，
        # 保证 global 与 agent 更新混批时缓存状态确定（LRUCache.delete 幂等无害）
        try:
            from server.core.cache import agent_config_cache

            agent_config_cache.delete("all_agents")
        except Exception as e:
            logger.warning(f"MODEL_CONTEXT: agent_config_cache 失效失败: {e}")

    if updated["global"] is None and updated["agent"] is None:
        raise HTTPException(
            status_code=400,
            detail="请求体需提供 global（白名单映射）或 agent_id（agent 级字段）",
        )

    await asyncio.to_thread(
        audit_now, "CX-A", "info", "model_context",
        (req.agent_id or "global"), "模型上下文参数更新",
        request_id=req.request_id,
        detail={
            "global": updated["global"].get("updated") if isinstance(updated["global"], dict) else None,
            "agent_fields": sorted(
                k for k in ("system_prompt", "model", "max_tokens", "temperature")
                if getattr(req, k) is not None
            ),
        },
    )
    return {"status": "success", "updated": updated}


@router.post("/admin/register")
async def admin_register(_: bool = Depends(verify_admin_api_key)):
    """内部：CX-O 向 CX-A 注册（本机作为被注册方，仅记录；主动注册由 registry 承接）。"""
    return {"status": "success", "message": "registered", "registered": True}


# ===========================================================================
# 管理面遥测增强（spec enhance-admin-telemetry 一/四）：
#   - GET  /admin/telemetry        四组遥测聚合查看（readonly，?groups= 过滤）
#   - GET  /admin/config-whitelist 配置白名单边界回显（readonly）
#   - PUT  /admin/logging/level    日志级别热调（operator）
# ===========================================================================

# 日志级别合法枚举（spec 四：PUT /admin/logging/level body 校验口径）
_ALLOWED_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")

# 结构性危险节拒绝说明（spec 三「保持拒绝」边界透明化口径）
_REJECTED_SECTIONS = [
    {"section": "admin.*", "reason": "管理面 token/绑定地址属结构性安全面，禁止远程修改"},
    {"section": "cluster.*", "reason": "集群对等/密钥配置影响节点身份，禁止运行期修改"},
    {"section": "database.*", "reason": "存储路径变更涉及数据迁移，禁止运行期修改"},
    {"section": "cors.*", "reason": "跨域策略属安全边界，禁止远程修改"},
    {"section": "mcp_servers", "reason": "MCP 服务器注册表变更需重启生效，不开放热改"},
    {"section": "gateway.*", "reason": "网关监听/代理配置属结构性配置，禁止远程修改"},
    {"section": "services.*", "reason": "服务装配配置需重启生效，不开放热改"},
]

# 白名单边界附注（executor 上界 / autonomy·dream 引擎同步 / logging 热调语义）
_WHITELIST_NOTES = {
    "executor": "executor 仅开放 io_pool_size/danmaku_concurrency/interrupt_concurrency 三个标量字段"
                "（上界：io_pool_size≤64、并发信号量≤256），修改后需重启生效（restart_required: true）",
    "autonomy_dream": "autonomy.*/dream.* 仅开放标量节字段；引擎启停与编排同步走"
                      " PUT /autonomy/config、/dream/config 专用端点",
    "logging": "logging.level 经 PUT /admin/logging/level 热调即时生效（hot_applied）；"
               "logging 其余字段属需重启域，不在白名单",
}


@router.get("/admin/telemetry")
async def admin_telemetry(request: Request, groups: str = ""):
    """四组遥测聚合查看（readonly）：runtime/connections/engines/security。

    groups 为逗号分隔过滤（空=全部，非法组忽略）；单组采集异常在
    telemetry.collect_all 内部降级 {"available": false}，不拖垮整体快照。
    """
    _admin_guard(request, "readonly")
    from server.core.admin import telemetry as telemetry_mod

    # 逗号分隔 → 列表；空串按全量口径（collect_all 对 None/空返回全部）
    selected = [g.strip() for g in (groups or "").split(",") if g.strip()]
    try:
        data = await telemetry_mod.collect_all(_services, selected or None)
    except Exception as e:  # 防御性兜底：collect_all 内部已逐组降级，此处不应触达
        logger.error(f"TELEMETRY: 聚合采集异常: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"遥测聚合失败: {e}")
    return {"status": "success", "telemetry": data}


@router.get("/admin/config-whitelist")
async def admin_config_whitelist(request: Request):
    """配置白名单边界回显（readonly）：可改节/字段 + 拒绝清单说明。

    经模块级 getattr 探测 control_plane.ADMIN_CONFIG_UPDATE_WHITELIST
    （GN-004 OBS-5：常量在模块上而非 _control_plane 实例上，严禁 getattr 实例）；
    T2 未合入/常量缺失时返回 {"available": false} 占位而非 500。
    """
    _admin_guard(request, "readonly")
    from server.core.admin import control_plane as _cp_mod

    whitelist = getattr(_cp_mod, "ADMIN_CONFIG_UPDATE_WHITELIST", None)
    if not whitelist:
        return {"status": "success", "available": False, "note": "白名单常量未就绪"}
    # Dict[str, Set[str]] → {节: 排序字段列表}（集合/列表形态均兼容）
    normalized: dict = {}
    for section, fields in whitelist.items():
        try:
            normalized[str(section)] = sorted(str(f) for f in fields)
        except Exception as e:
            logger.warning(f"CONFIG_WHITELIST: 节 {section} 字段归一化失败: {e}")
            normalized[str(section)] = []
    return {
        "status": "success",
        "available": True,
        "whitelist": normalized,
        "rejected_sections": _REJECTED_SECTIONS,
        "notes": _WHITELIST_NOTES,
    }


class _LoggingLevelRequest(BaseModel):
    """PUT /admin/logging/level 请求体：日志级别 + 可选防重放 request_id。"""

    level: str
    request_id: Optional[str] = None


@router.put("/admin/logging/level")
async def admin_set_logging_level(request: Request, req: _LoggingLevelRequest):
    """日志级别热调（operator）：config.update 通道落盘 + root logger 即时生效。"""
    _admin_guard(request, "operator", request_id=req.request_id)
    if _control_plane is None:
        _admin_unavailable()
    level = (req.level or "").strip().upper()
    if level not in _ALLOWED_LOG_LEVELS:
        raise HTTPException(
            status_code=400,
            detail=f"非法日志级别: {req.level}（允许枚举: {'/'.join(_ALLOWED_LOG_LEVELS)}）",
        )
    request_id = req.request_id or uuid.uuid4().hex
    previous_level = logging.getLevelName(logging.getLogger().getEffectiveLevel())
    try:
        # 生效路径统一走 config.update 通道（T2 白名单登记 logging.level）：
        # 保证落盘 + 缓存失效 + requires_restart 语义一致；{path: value} 扁平映射
        await resolve_invoke_result(
            _control_plane.dispatch(
                "update", "config", request_id, "default", {"logging.level": level}
            )
        )
    except HTTPException:
        raise
    except Exception as e:
        # 白名单未登记（T2 未合入）/ 类型非法 / 落盘失败 → 400 + 控制面错误码
        raise HTTPException(status_code=400, detail=f"配置更新失败: {e}")
    # 即时生效钩子：root logger 级别切换（config.update 已落盘，重启后语义一致）
    logging.getLogger().setLevel(level)
    await asyncio.to_thread(
        audit_now, "CX-A", "info", "logging_level", level, "日志级别热调整",
        request_id=request_id,
        detail={"previous_level": previous_level, "hot_applied": True},
    )
    return {
        "status": "success",
        "hot_applied": True,
        "level": level,
        "previous_level": previous_level,
    }
