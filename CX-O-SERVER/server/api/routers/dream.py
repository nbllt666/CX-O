"""CX-O 梦境旧配置入口（前端 DreamPage 旧口径兼容）。

旧候选生成链路的 6 个端点（`trigger` / `list` / `confirm` / `reject` /
`session purge` / `purge`）已随 `sync-cxd-dreamtalk` 下线，梦境交互统一走
`/api/dreamtalk/*`。本模块仅保留：

- GET /dream/status   状态（`DreamEngine` 不再装配，恒返回 {"status": "disabled"}）
- GET /dream/config   读取 UnifiedConfig.dream（旧 `dream` 配置节）
- PUT /dream/config   深度合并更新并落盘（非法字段 422）

依赖注入对齐 autonomy.py / cxfc.py 模式：模块级 `_engine` 全局 + `set_dream_engine`
注入函数。保留 `_engine` / `_engine_ready()` 是为了让 `GET /dream/status` 在
历史装配路径下仍能返回 disabled 口径（不抛 500）。

配置读写走 UnifiedConfig settings 单例（GET/PUT /dream/config 直读直写
settings.config.dream 并落盘 config.json），不依赖引擎实例，始终可用。
"""
import asyncio
import logging
from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException
from pydantic import ValidationError

from server.api.routers.admin import verify_admin_api_key
from server.autonomy.dream.config import (
    CONFIG_WRITE_LOCK,
    DreamConfig,
)

logger = logging.getLogger(__name__)

router = APIRouter()

_engine = None


def get_dream_engine():
    """返回模块级 DreamEngine 单例（未设置时为 None）。"""
    return _engine


def set_dream_engine(engine):
    """设置 DreamEngine 实例。"""
    global _engine
    _engine = engine


def _engine_ready() -> bool:
    """返回引擎是否已装配且启用（config.enabled）。"""
    engine = _engine
    return engine is not None and bool(
        getattr(engine, "config", None) and engine.config.enabled
    )


@router.get("/dream/status")
def get_status():
    """返回梦境引擎状态快照。

    引擎未装配或未启用（config.enabled=False）时返回 {"status": "disabled"}，
    HTTP 200，不抛错。
    """
    engine = _engine
    if not _engine_ready():
        return {"status": "disabled"}
    return engine.get_status()


@router.get("/dream/config")
def get_config():
    """返回当前梦境配置（UnifiedConfig.dream 节 dump，Task 6.2 配置迁入 settings）。

    配置唯一真相源为 UnifiedConfig（settings 单例），不依赖引擎实例，未启用也可读。
    响应 JSON 形状与旧版（dream_config.json 直读）字段完全一致，前端 dreamApi 无感。
    """
    from server.config import get_settings

    return get_settings().config.dream.model_dump()


def _deep_merge(base: Dict[str, Any], patch: Dict[str, Any]) -> Dict[str, Any]:
    """递归合并：patch 中的 dict 与 base 中同名 dict 深度合并，其余键整体覆盖。

    用于局部更新配置时保留嵌套子对象（schedule 等）未被提交的字段，
    配合 model_validate 自动补齐缺失字段。
    """
    result = dict(base)
    for key, value in (patch or {}).items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def _sync_engine_runtime(engine, updated: DreamConfig) -> None:
    """将更新后的配置应用到运行中引擎（enabled 开关尽力而为）。

    - enabled=true  且引擎未运行 → engine.start()（已运行则内部 no-op）
    - enabled=false → engine.stop()
    引擎实例已装配时才执行；任何异常被捕获隔离，不影响配置保存与返回。
    """
    if engine is None:
        return
    engine.config = updated
    try:
        if updated.enabled:
            engine.start()
        else:
            engine.stop()
    except Exception as e:
        logger.warning("梦境引擎运行期 enabled 变更应用失败（尽力而为）: %s", e)


@router.put("/dream/config")
async def update_config(partial: Dict[str, Any], _: bool = Depends(verify_admin_api_key)):
    """局部更新梦境配置并持久化到 UnifiedConfig（Task 6.2；自动补齐缺失字段）。

    以 settings.config.dream 为基础做深度合并后经 DreamSection 校验；非法字段
    （extra="forbid"）、非法枚举/非法时间格式返回 422。持久化走 settings.save_config()
    （config.json 原子落盘）。运行期 enabled 变更尽力应用到已装配引擎（start/stop，
    引擎侧 config 映射回 DreamConfig 保持类型一致）。读改写全程持 CONFIG_WRITE_LOCK
    并经 to_thread 执行（R3 补漏：事件循环内不做阻塞文件 IO，多入口写串行化）。
    """

    def _rmw() -> "DreamSection":
        from server.config import DreamSection, get_settings

        with CONFIG_WRITE_LOCK:
            settings = get_settings()
            current = settings.config.dream.model_dump()
            merged = _deep_merge(current, partial)
            updated = DreamSection.model_validate(merged)
            settings.config.dream = updated
            settings.save_config()
        return updated

    try:
        updated = await asyncio.to_thread(_rmw)
    except (ValidationError, ValueError) as e:
        raise HTTPException(status_code=422, detail=f"配置字段非法: {e}") from e

    # 引擎侧 config 映射回 DreamConfig（引擎内部类型契约），再应用 start/stop。
    # 过滤到引擎已知字段：UnifiedConfig DreamSection 可能领先引擎侧字段（外部
    # 增量如 trigger 子节），而 DreamConfig extra="forbid"，透传全量 dump 会
    # ValidationError 致 PUT 整体 500。字段漂移由镜像测试告警。
    engine_fields = DreamConfig.model_fields.keys()
    known = {k: v for k, v in updated.model_dump().items() if k in engine_fields}
    _sync_engine_runtime(_engine, DreamConfig.model_validate(known))
    return updated.model_dump()
