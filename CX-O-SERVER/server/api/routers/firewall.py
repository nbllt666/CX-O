"""弹幕防火墙运营端点。

对外暴露的防火墙运营接口，挂在 /api 前缀下（`register_api_routes` 挂载）：

  - GET    /api/firewall/stats                 统计快照（放行/拦截/分桶/黑名单）
  - GET    /api/firewall/blocklist             封禁列表
  - POST   /api/firewall/blocklist             新增封禁（body: user_id/reason/duration_sec）
  - DELETE /api/firewall/blocklist/{user_id}   解除封禁
  - GET    /api/firewall/rejected              处置留痕分页（拦截/可疑）

业务逻辑全部委托给 `server.services.firewall` 的单例，本模块只做入参校验与
异常 → HTTP 状态码映射。
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from server.core.logging_config import get_contextual_logger
from server.services.firewall import get_firewall_service

router = APIRouter(prefix="/firewall", tags=["firewall"])
logger = get_contextual_logger(__name__)


class AddBlockRequest(BaseModel):
    """新增封禁请求：user_id 必填且非空，duration_sec 为 None 表示永久封禁。"""

    user_id: str = Field(..., min_length=1)
    reason: str = ""
    duration_sec: Optional[int] = None


def _llm_stats() -> dict:
    """读取 firewall_v3（模型审核）统计；不可用时返回 `{"available": False, "error": ...}`。

    延迟导入避免 router 加载即拉起 v3 单例（其初始化会读配置）；
    异常不外抛——v3 统计属附加信息，不得让统计端点整体 500。
    """
    try:
        from server.services.firewall_v3 import get_firewall_v3_service

        stats = dict(get_firewall_v3_service().stats())
        stats["available"] = True
        return stats
    except Exception as e:  # noqa: BLE001 - 统计端点不得因 v3 不可用而失败
        return {"available": False, "error": str(e)}


@router.get("/stats")
def get_stats():
    """返回防火墙统计快照（旧字段保留 + 放行/拦截/原因/来源/降级/黑名单计数）。

    新增 `stats.llm`：firewall_v3（模型审核 / 金丝雀 / 可疑分级）的计数快照，
    不可用时为 `{"available": false, "error": ...}`（含 `risk_scores` 用户风险分）。

    新增顶层 `degraded`：与 `stats.llm_degraded` 同值（近 60s 内是否有模型复核
    超时），供前端两种读法（`stats.degraded` / `stats.llm_degraded`）兼容。
    """
    stats = get_firewall_service().get_stats()
    stats["llm"] = _llm_stats()
    return {
        "status": "success",
        "stats": stats,
        "degraded": bool(stats.get("llm_degraded")),
    }


@router.get("/blocklist")
def get_blocklist():
    """返回当前有效封禁条目（已过期项由服务侧惰性清理）。"""
    items = get_firewall_service().list_blocks()
    return {"status": "success", "items": items, "total": len(items)}


@router.post("/blocklist")
def add_block(payload: AddBlockRequest):
    """新增/覆盖封禁并返回最新条目。user_id 为空由 Pydantic 校验拦为 422。"""
    service = get_firewall_service()
    entry = service.add_block(
        payload.user_id, reason=payload.reason, duration_sec=payload.duration_sec
    )
    logger.info(f"新增弹幕封禁: user_id={payload.user_id} reason={payload.reason!r}")
    return {"status": "success", "item": entry}


@router.delete("/blocklist/{user_id}")
def remove_block(user_id: str):
    """解除封禁；不存在 → 404。"""
    if not get_firewall_service().remove_block(user_id):
        raise HTTPException(status_code=404, detail="not_found")
    logger.info(f"解除弹幕封禁: user_id={user_id}")
    return {"status": "success", "removed": True}


@router.get("/rejected")
def list_rejected(
    limit: int = 50,
    offset: int = 0,
    source: Optional[str] = None,
):
    """按时间倒序分页返回处置留痕。

    边界口径：空库返回空列表不报错；`limit <= 0` 返回空列表；
    `offset` 超界返回空列表。
    """
    service = get_firewall_service()
    items = service.get_dispositions(limit=limit, offset=offset, source=source)
    total = service.count_dispositions(source=source)
    return {"status": "success", "items": items, "total": total}
