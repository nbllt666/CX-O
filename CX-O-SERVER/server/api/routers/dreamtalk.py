"""DreamTalk 会话式梦境 REST 端点（`/api/dreamtalk/*`）。

端点（10 个方法 / 7 条路径）：

- GET    /dreamtalk/health                 服务状态（免鉴权）
- POST   /dreamtalk/sessions               入睡并开始共演（写端点，需 x-api-key）
- GET    /dreamtalk/sessions               最近会话列表（免鉴权，不含回合）
- GET    /dreamtalk/sessions/{id}          梦境档案（免鉴权，含回合）
- POST   /dreamtalk/sessions/{id}/message  醒者插话 / 继续做梦（写端点）
- POST   /dreamtalk/sessions/{id}/wake     醒来并生成摘要（写端点）
- GET    /dreamtalk/sessions/{id}/recall   单场清醒摘要（免鉴权，不含回合）
- GET    /dreamtalk/recall                 最近清醒摘要列表（免鉴权，不含回合）
- GET    /dreamtalk/config                 读取 DreamTalkSection（免鉴权）
- PUT    /dreamtalk/config                 深度合并更新配置并落盘（写端点，非法 422）

依赖注入对齐 dream.py / autonomy.py 模式：模块级 `_service` 全局 + `set_dreamtalk_service`
注入函数，由 server/main.py 装配成功后注入；service 为 None 时除 health 外的端点统一
返回 503，而不是 500。

错误映射：`DreamTalkError` 子类按自身 `status_code`（404 / 409 / 422 / 500）转换为
`HTTPException`；请求体字段非法（含未知字段，`extra="forbid"`）由 FastAPI 返回 422。
"""

from __future__ import annotations

import asyncio
import threading
from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, ValidationError

from server.api.routers._pagination import clamp_pagination
from server.api.routers.admin import verify_admin_api_key
from server.autonomy.dreamtalk.core.errors import DreamTalkError

router = APIRouter(prefix="/dreamtalk", tags=["dreamtalk"])

_service = None

# 配置读改写串行化：与 server/config.py 的落盘锁叠加，避免并发 PUT 互相覆盖。
_CONFIG_WRITE_LOCK = threading.RLock()

# 服务未装配时的统一 503 提示。
_SERVICE_UNAVAILABLE = "梦境服务不可用"

# 服务未装配时 /health 的契约口径（与 DreamTalkService.get_status() 字段一致）。
_DISABLED_STATUS = {
    "status": "disabled",
    "enabled": False,
    "contract_version": "1.0",
    "sessions": 0,
}


def get_dreamtalk_service():
    """返回模块级 DreamTalkService 单例（未装配时为 None）。"""
    return _service


def set_dreamtalk_service(service) -> None:
    """设置 DreamTalkService 实例（由服务装配入口注入）。"""
    global _service
    _service = service


class StartSessionRequest(BaseModel):
    """入睡请求体：只接受 `mode`，禁止携带素材字段（`extra="forbid"`）。

    记忆素材必须由 CX-O 记忆系统在 `start_session` 内只读采集，API 不提供
    `day_memories` / `entities` / `emotion` 等手工输入入口。
    """

    model_config = ConfigDict(extra="forbid")

    mode: str = "auto"


class MessageRequest(BaseModel):
    """醒者插话请求体：空 `content` 等价于「继续做梦」。"""

    model_config = ConfigDict(extra="forbid")

    content: str = ""


def _require_service():
    """取已装配的服务；未装配时以 503 语义阻断。"""
    if _service is None:
        raise HTTPException(status_code=503, detail=_SERVICE_UNAVAILABLE)
    return _service


def _http_error(exc: DreamTalkError) -> HTTPException:
    """把领域异常转换为对应的 HTTP 异常（404 / 409 / 422 / 500）。"""
    detail = str(exc) or exc.__class__.__name__
    return HTTPException(status_code=int(exc.status_code), detail=detail)


async def _dispatch(awaitable):
    """执行服务协程，并把领域异常映射为 HTTP 状态码。"""
    try:
        return await awaitable
    except DreamTalkError as exc:
        raise _http_error(exc) from exc


def _deep_merge(base: Dict[str, Any], patch: Dict[str, Any]) -> Dict[str, Any]:
    """递归合并配置：同名 dict 深度合并，其余键整体覆盖。"""
    result = dict(base)
    for key, value in (patch or {}).items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


@router.get("/health")
def health():
    """返回 DreamTalk 服务状态（免鉴权；未装配时返回 disabled 契约口径）。"""
    service = _service
    if service is None:
        return dict(_DISABLED_STATUS)
    try:
        return service.get_status()
    except DreamTalkError as exc:
        raise _http_error(exc) from exc


@router.post("/sessions")
async def start_session(
    body: StartSessionRequest = StartSessionRequest(),
    agent_id: str = "default",
    _: bool = Depends(verify_admin_api_key),
):
    """创建一场梦境会话并返回会话详情（含本场回合与可选的醒来摘要）。"""
    service = _require_service()
    view = await _dispatch(service.start_session(agent_id, body.mode))
    return view.to_dict()


@router.get("/sessions")
async def list_sessions(
    agent_id: str = "default",
    limit: int = 20,
):
    """按 agent 过滤，按创建时间倒序列出最近会话（不含回合）。"""
    service = _require_service()
    limit, _offset = clamp_pagination(limit)
    sessions = await _dispatch(service.list_sessions(agent_id, limit))
    return {"items": [session.to_dict() for session in sessions]}


@router.get("/sessions/{session_id}")
async def get_session(session_id: str):
    """读取梦境档案：会话 + 全部回合（免鉴权）。"""
    service = _require_service()
    view = await _dispatch(service.get_session(session_id))
    return view.to_dict()


@router.post("/sessions/{session_id}/message")
async def post_message(
    session_id: str,
    body: MessageRequest = MessageRequest(),
    agent_id: str = "default",
    _: bool = Depends(verify_admin_api_key),
):
    """醒者插话并推进一轮；空内容等价于「继续做梦」。"""
    service = _require_service()
    view = await _dispatch(service.interject(session_id, body.content))
    return view.to_dict()


@router.post("/sessions/{session_id}/wake")
async def wake_session(
    session_id: str,
    _: bool = Depends(verify_admin_api_key),
):
    """主动醒来：结束会话并生成 `DreamRecall`（重复醒来 409）。"""
    service = _require_service()
    view = await _dispatch(service.wake(session_id))
    return view.to_dict()


@router.get("/sessions/{session_id}/recall")
async def get_recall(session_id: str):
    """读取单场清醒摘要（不含回合；会话未结束时 409）。"""
    service = _require_service()
    recall = await _dispatch(service.get_recall(session_id))
    return recall.to_dict()


@router.get("/recall")
async def list_recalls(
    agent_id: str = "default",
    limit: int = 20,
):
    """列出最近已结束会话的清醒摘要（不含回合）。"""
    service = _require_service()
    limit, _offset = clamp_pagination(limit)
    recalls = await _dispatch(service.list_recalls(agent_id, limit))
    return {"items": [recall.to_dict() for recall in recalls]}


@router.get("/config")
def get_config():
    """返回当前 DreamTalk 配置（UnifiedConfig.dreamtalk 节 dump，免鉴权）。"""
    from server.config import get_settings

    return get_settings().config.dreamtalk.model_dump()


@router.put("/config")
async def update_config(
    partial: Dict[str, Any],
    _: bool = Depends(verify_admin_api_key),
):
    """深度合并更新 DreamTalk 配置并持久化到 UnifiedConfig（非法字段 422）。

    以 `settings.config.dreamtalk` 为基础做深度合并后经 `DreamTalkSection` 校验；
    `extra="forbid"` 的未知字段与越界数值返回 422。读改写全程持模块级
    `_CONFIG_WRITE_LOCK` 并经 `asyncio.to_thread` 执行，避免事件循环内阻塞文件 IO。
    """

    def _rmw():
        from server.config import DreamTalkSection, get_settings

        with _CONFIG_WRITE_LOCK:
            settings = get_settings()
            merged = _deep_merge(settings.config.dreamtalk.model_dump(), partial)
            updated = DreamTalkSection.model_validate(merged)
            settings.config.dreamtalk = updated
            settings.save_config()
        return updated

    try:
        updated = await asyncio.to_thread(_rmw)
    except (ValidationError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=f"配置字段非法: {exc}") from exc
    return updated.model_dump()
