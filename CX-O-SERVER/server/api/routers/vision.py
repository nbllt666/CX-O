"""主动视觉视频片段上传路由（POST /api/vision/clip）—— 后端底座。

职责（仅底座，不含任何视频理解消费逻辑）：
    1. 前端事件触发回溯打包的片段经 multipart 上传到此口。
    2. 落**临时区**（``cxo_vision`` 子目录，不落正式目录），唯一命名并携带事件元信息。
    3. 提交到独立异步队列 ``vision_clip_queue``（不复用对话 worker，防争抢）。
    4. **立即返回** accepted（不含等待理解完成），真实理解由下游 consumer 消费。
    5. 临时文件由队列统一兜底清理（consumer 结束后的 finally），隐私红线：原始视频不落盘。

护栏：
    - ``vision_enhanced.enabled`` 为 False 时直接返回「已忽略」（200，不处理，避免无效上传）。
    - ``source`` 非法 / ``ts`` 不可解析 / ``event_type`` 为空 → 422。
    - 上传文件过大 → 413（4xx），写入临时区/队列等异常 → 5xx。

部署边界（**单进程**）：
    本模块的限流/冷却状态（``_RATE_WINDOW`` / ``_COOLDOWN_STAMP``）与入队队列
    （``vision_clip_queue``）均为**进程内内存态**，与整条视觉链路（消费者、临时文件
    清理）及整服务（会话、缓存等）的**单进程架构一致**——服务以单 worker 运行
    （``server.main:main`` / ``api_server.py`` 的 ``uvicorn.run`` 均不传 ``workers``）。
    请勿以 ``uvicorn --workers N`` 多进程启动：多进程下各 worker 持有各自的限流/
    冷却状态与队列，小时限流会被放大 N 倍、同类事件冷却失效，且上传的片段分散到
    各进程队列、互不消费。若未来确需多 worker，须为**整条视觉链路**引入进程外共享
    （如 Redis 共享限流状态 + 外部队列），而不仅是护栏状态。

帧筛选端点（POST /api/vision/frame，spec add-vlm-frame-filter-face-match T4.3）：
    接收单帧画面（dataURL/base64，20MB 上限）+ agent_id/source/ts，流程 =
    参数校验 → （camera 源且 face_match.enabled 时）人脸匹配得 face_labels →
    camera 源覆盖写入最近帧单槽缓存（``frame_cache``，仅内存不落盘，face_tool
    注册"眼前的人"的帧来源挂点）→ 独立小 VLM 三态筛选（forward/summarize/discard，
    判定与 summarize 摘要沉淀见 ``server/core/vision/frame_filter.py``）→ 返回判定。
    ``frame_filter_enabled=false`` 时立即返回 forward（零筛选开销，不调用任何模型）。
    本端点不入队不落盘，与 /clip 的限流/冷却/队列机制完全独立（决策点 #13：不加
    限流）；帧频率由前端 frameThrottle 控制。

路由注册：见 ``server/api/app.py`` ``include_router(vision.router, prefix="/api")``。
"""
from __future__ import annotations

import asyncio
import re
import tempfile
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Union

import time as _time
from collections import deque
from typing import Deque, Dict, Tuple

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, Field

from server.config import get_settings
from server.core.logging_config import get_contextual_logger
from server.core.vision import frame_cache
from server.core.vision.clip_queue import vision_clip_queue
from server.core.vision.frame_filter import get_frame_filter
from server.api.response import APIResponse

router = APIRouter()
logger = get_contextual_logger(__name__)

#: 临时区子目录（置于系统临时目录下，随系统中途清理，不占正式存储）
VISION_TEMP_SUBDIR = "cxo_vision"
#: 单片段大小上限（字节），超标返回 413
_MAX_CLIP_BYTES = 100 * 1024 * 1024  # 100MB
#: 合法 source 枚举
_ALLOWED_SOURCES = {"camera", "screen"}

# --------------------------------------------------------------------------- #
# 后端二次护栏（Task 12.2）：小时滑窗限流 + 同类事件冷却
#   与前端 VisionEventDetector 并存（checklist）；「限流=拒绝」，「超时=理解阶段丢弃」
#   两者语义独立，本处限流/冷却发生在入队之前（未落盘即拒绝），不混淆。
#   线程/事件循环安全边界：FastAPI 路由在单事件循环内串行执行，本类内存状态在该
#   事件循环线程内访问天然串行安全；若部署多进程/多事件循环 worker，各自持有内存
#   态（不清零的已知边界），不跨进程共享——本实现定位为单进程内二次护栏。
# --------------------------------------------------------------------------- #
#: 已接受 clip 的单调时间戳队列（小时滑窗限流用）
_RATE_WINDOW: Deque[float] = deque()
#: (source, event_type) -> 最近一次接受时间戳（同类事件冷却用）
_COOLDOWN_STAMP: Dict[Tuple[str, str], float] = {}
_HOUR_SEC = 3600.0


def reset_vision_guard() -> None:
    """清空护栏内存态（供测试复位 / 运维手动清零）。"""
    _RATE_WINDOW.clear()
    _COOLDOWN_STAMP.clear()


def _prune_cooldown(now: float) -> None:
    """C8: 清理冷却表中已过期键（now - stamp 超过当前冷却窗口即删除）。

    在写入新键处顺带调用，防止长驻进程下 _COOLDOWN_STAMP 无限增长；
    冷却未启用（cooldown_sec<=0）时历史戳记全部视为过期清空。
    """
    try:
        cooldown_sec = int(
            getattr(get_settings().config.vision_enhanced, "event_cooldown_sec", 0) or 0
        )
    except Exception:
        cooldown_sec = 0
    if cooldown_sec <= 0:
        _COOLDOWN_STAMP.clear()
        return
    expired = [k for k, ts in _COOLDOWN_STAMP.items() if (now - ts) > cooldown_sec]
    for k in expired:
        _COOLDOWN_STAMP.pop(k, None)


def _guard_check(
    source: str, event_type: str, max_per_hour: int, cooldown_sec: int,
    now: Optional[float] = None,
) -> Tuple[bool, str]:
    """对一次待接受 clip 做频率护栏判定（副作用：通过即入窗口/写冷却）。

    Args:
        source: 片段来源（'camera' | 'screen'）。
        event_type: 触发事件类型。
        max_per_hour: 小时上限；<=0 表示不启用小时限流。
        cooldown_sec: 同类事件冷却秒数；<=0 表示不启用冷却。
        now: 可选单调时钟时间戳（调用方捕获后传入，供失败路径精确回滚本条
            记账）；缺省取当前 monotonic()。

    Returns:
        (True, "") 通过；否则 (False, "rate_limited" | "cooldown")。
    """
    now = now if now is not None else _time.monotonic()

    # 1) 同类事件冷却：按 (source, event_type) 在 cooldown_sec 内禁止重复触发
    key = (source, str(event_type).strip())
    last_ts = _COOLDOWN_STAMP.get(key)
    if cooldown_sec > 0 and last_ts is not None and (now - last_ts) < cooldown_sec:
        return False, "cooldown"

    # 2) 小时滑窗限流：滑动删除超过 1 小时的旧时间戳，再检查是否已达上限
    while _RATE_WINDOW and (now - _RATE_WINDOW[0]) >= _HOUR_SEC:
        _RATE_WINDOW.popleft()
    if max_per_hour > 0 and len(_RATE_WINDOW) >= max_per_hour:
        return False, "rate_limited"

    _RATE_WINDOW.append(now)
    _COOLDOWN_STAMP[key] = now
    # C8: 写入新键时顺带清理过期键
    _prune_cooldown(now)
    return True, ""


def _rollback_guard_record(key: Tuple[str, str], now: float, prev_cooldown: Optional[float]) -> None:
    """回滚一次已记账的护栏记录（入队失败/队列满路径专用）。

    背景：``_guard_check`` 在入队**之前**写滑窗时间戳与冷却戳，若随后
    ``vision_clip_queue.enqueue`` 失败（队列满 503 / 异常），本条请求并未被
    消费却已耗掉一条小时配额并刷新同类事件冷却——回滚本条记账恢复原状。

    - 滑窗：从右侧移除一个等于 ``now`` 的时间戳（即本条 append 的值；
      monotonic 精度下与并发请求撞值的概率可忽略）；
    - 冷却戳：仅当当前值仍是本条写入的 ``now`` 时恢复旧值（prev 为 None
      则删除该键），避免覆盖并发请求其后写入的新戳。
    """
    try:
        for i in range(len(_RATE_WINDOW) - 1, -1, -1):
            if _RATE_WINDOW[i] == now:
                del _RATE_WINDOW[i]
                break
    except Exception:  # noqa: BLE001 - 回滚失败不影响主流程
        pass
    try:
        if _COOLDOWN_STAMP.get(key) == now:
            if prev_cooldown is None:
                _COOLDOWN_STAMP.pop(key, None)
            else:
                _COOLDOWN_STAMP[key] = prev_cooldown
    except Exception:  # noqa: BLE001 - 回滚失败不影响主流程
        pass


def _vision_tmp_dir() -> Path:
    """返回临时片段存放目录（临时区），必要时创建。"""
    d = Path(tempfile.gettempdir()) / VISION_TEMP_SUBDIR
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError:
        # 创建失败则退回到系统临时根目录，保证有可写位置
        d = Path(tempfile.gettempdir())
    return d


def _unique_clip_name(source: str, event_type: str, ts_ms: int, filename: Optional[str]) -> str:
    """生成唯一片段文件名：携带 source / 事件 / 时间戳元信息 + uuid 后缀。"""
    safe_event = re.sub(r"[^A-Za-z0-9_-]", "_", event_type)[:30] or "clip"
    base = f"{source}_{safe_event}_{ts_ms}_{uuid.uuid4().hex[:8]}"
    ext = ""
    if filename:
        ext = Path(filename).suffix.lower() or ""
        if len(ext) > 10:
            ext = ""
    return f"{base}{ext}"


def _parse_ts(ts: Any) -> Optional[float]:
    """解析时间戳为数值秒；不可解析返回 None。"""
    try:
        return float(ts)
    except (TypeError, ValueError):
        return None


def _parse_bool(value: Optional[str]) -> Optional[bool]:
    """将 Form 字符串 "true"/"1" 等解析为 bool；None/空返回 None。"""
    if value is None or not str(value).strip():
        return None
    return str(value).strip().lower() in ("true", "1", "yes", "on")


def _map_clip_exception(exc: Exception) -> None:
    """将片段落盘/异常映射为 HTTP 异常：超时→504，其余→500。"""
    if isinstance(exc, TimeoutError):
        raise HTTPException(status_code=504, detail=str(exc))
    raise HTTPException(status_code=500, detail=f"内部错误: {exc or exc.__class__.__name__}")


# --------------------------------------------------------------------------- #
# 响应/事件模型（契约宿主：public/interface_stub/vision.pyi）
# --------------------------------------------------------------------------- #
class VisionEventMeta(BaseModel):
    """视觉事件元信息（对齐 vision.pyi::VisionEventMeta）。

    契约宿主：当前路由以 multipart Form 接收 `event_type`/`ts`/`source`，事件类型
    是自由字符串（前端 VisionEventDetector 可扩展），故不以本模型做入参校验；
    该模型供异步 consumer（``vision_clip_queue``）消费队列条目时对齐口径。
    """

    event_type: str = Field(description="触发事件类型（前端事件探测器产出）")
    ts: Union[int, float] = Field(description="事件时间戳")
    source: Literal["camera", "screen"] = Field(description="事件来源")


class VideoClip(BaseModel):
    """视频片段元信息（对齐 vision.pyi::VideoClip）。"""

    source: Literal["camera", "screen"] = Field(description="片段来源")
    start_ts: float = Field(description="片段起始时间戳")
    end_ts: float = Field(description="片段结束时间戳")
    pre_roll_sec: float = Field(description="事件前预滚动缓冲秒数")
    post_roll_sec: float = Field(description="事件后滚动缓冲秒数")
    keyframe_paths: Optional[List[str]] = Field(
        default=None, description="关键帧/OCR 提取的帧文件路径列表"
    )


class VisionClipResponse(BaseModel):
    """POST /vision/clip 响应 data 段（经 APIResponse 信封包裹）。

    字段取自真实返回（``upload_vision_clip``）：
    - ``vision_enhanced.enabled=false`` 只返回 ``accepted=False``；
    - 已入队返回 ``accepted/clip_id/pending/dropped``。

    ``narrative`` / ``ok`` 为 vision.pyi 中的异步消费口径字段，基座端点在
    ``response_model`` 中不声明（不产出、不伪造）。
    """

    accepted: bool = Field(description="是否接受该片段（enabled=false 时为 False）")
    clip_id: Optional[str] = Field(default=None, description="生成的片段 ID")
    pending: Optional[int] = Field(default=None, description="队列中待处理条目数")
    dropped: Optional[int] = Field(default=None, description="队列累计丢弃条目数")


class FilterFrameResponse(BaseModel):
    """POST /vision/frame 响应体（对齐 vision.pyi::FilterFrameResponse）。

    ``frame_filter_enabled=false`` 时仅返回 ``action="forward"`` +
    ``filter_active=false`` + ``degraded=false``（路由按 ``exclude_unset`` 序列化，
    其余字段不出现）。
    """

    action: Literal["forward", "summarize", "discard"] = Field(description="三态判定")
    summary: Optional[str] = Field(default=None, description="帧内容摘要")
    reason: Optional[str] = Field(default=None, description="判定理由")
    importance: Optional[Literal["low", "medium", "high"]] = Field(
        default=None, description="帧重要程度"
    )
    degraded: Optional[bool] = Field(default=None, description="是否降级产出")
    face_labels: Optional[List[str]] = Field(
        default=None, description="camera 源命中的人脸档案名列表"
    )
    filter_active: bool = Field(description="帧过滤器是否实际生效")


@router.post("/vision/clip", response_model=APIResponse[VisionClipResponse])
async def upload_vision_clip(
    clip: UploadFile = File(...),
    event_type: str = Form(...),
    ts: str = Form(...),
    source: str = Form(...),
    narrative_memory_enabled: Optional[str] = Form(None),
):
    """接收前端回溯打包的视频片段并提交独立异步队列。

    Args:
        clip: 上传的视频片段文件。
        event_type: 触发事件类型（非空）。
        ts: 事件时间戳（可解析为数值秒）。
        source: 来源，'camera' | 'screen'。
        narrative_memory_enabled: 可选，是否本片段启用叙事记忆。

    Returns:
        APIResponse: ``data={'accepted': True, 'clip_id': ...}``（立即返回）。
        当 ``vision_enhanced.enabled`` 为 False 时返回「已忽略」。

    Raises:
        HTTPException 422: source 非法 / ts 不可解析 / event_type 为空 / 文件为空
        HTTPException 413: 文件过大
        HTTPException 429: 频率护栏拒绝（``event_cooldown_sec`` 内重复同类事件 → detail='cooldown'；
            1 小时内超 ``max_clips_per_hour`` → detail='rate_limited'）
        HTTPException 500: 临时区落盘失败 / 入队异常
        HTTPException 503: 片段队列繁忙（入队被丢弃）
        HTTPException 504: 落盘超时
    """
    settings = get_settings()
    ve = settings.config.vision_enhanced
    if not ve.enabled:
        logger.info("VisionClip: vision_enhanced 未启用，忽略片段上传")
        return APIResponse.ok(
            data={"accepted": False},
            message="已忽略",
        )

    # ---- 基础校验（司 4xx）----
    if source not in _ALLOWED_SOURCES:
        raise HTTPException(status_code=422, detail=f"source 非法，仅支持 {sorted(_ALLOWED_SOURCES)}")
    parsed_ts = _parse_ts(ts)
    if parsed_ts is None:
        raise HTTPException(status_code=422, detail="ts 无法解析为数值时间戳")
    if not event_type or not str(event_type).strip():
        raise HTTPException(status_code=422, detail="event_type 不能为空")

    # ---- C4: 分块读上传（1MB 块），边读边校验总量，避免超大请求整读进内存放大 ----
    size = 0
    chunks = []
    while chunk := await clip.read(1024 * 1024):
        size += len(chunk)
        if size > _MAX_CLIP_BYTES:
            raise HTTPException(
                status_code=413, detail=f"片段过大，超过 {_MAX_CLIP_BYTES // (1024 * 1024)}MB"
            )
        chunks.append(chunk)
    content = b"".join(chunks)
    if not content:
        raise HTTPException(status_code=422, detail="上传片段为空")

    # ---- 后端二次护栏（Task 12.2）：小时限流 + 同类事件冷却（入队/落盘前拒绝）----
    # C8: 状态记账移到 size/空校验之后——被 413/422 拒绝的请求不占用限流窗口
    max_per_hour = int(getattr(ve, "max_clips_per_hour", 0) or 0)
    cooldown_sec = int(getattr(ve, "event_cooldown_sec", 0) or 0)
    # 记账回滚准备：捕获本条 monotonic 时间戳与冷却戳旧值——入队失败（队列满
    # 503/异常）时回滚本条记账，避免"未消费却已耗配额/刷新冷却"
    guard_key = (source, str(event_type).strip())
    prev_cooldown = _COOLDOWN_STAMP.get(guard_key)
    guard_now = _time.monotonic()
    guard_ok, guard_reason = _guard_check(
        source, event_type.strip(), max_per_hour, cooldown_sec, now=guard_now
    )
    if not guard_ok:
        logger.info("VisionClip: 频率护栏拒绝 clip source=%s event_type=%s reason=%s",
                    source, event_type, guard_reason)
        raise HTTPException(status_code=429, detail=guard_reason)

    # ---- 落临时区（唯一命名，携带事件信息）----
    ts_ms = int(round(parsed_ts * 1000))
    clip_id = uuid.uuid4().hex
    filename = _unique_clip_name(source, event_type, ts_ms, clip.filename)
    clip_path = _vision_tmp_dir() / f"{clip_id}_{filename}"

    try:
        # C4: 阻塞写盘经线程包裹，避免卡事件循环
        await asyncio.to_thread(clip_path.write_bytes, content)
    except Exception as exc:  # noqa: BLE001
        logger.error("VisionClip: 落临时区失败: %s", exc, exc_info=True)
        _map_clip_exception(exc)

    accepted_at = datetime.now().astimezone().isoformat()
    item: Dict[str, Any] = {
        "clip_path": str(clip_path),
        "event_meta": {
            "event_type": event_type.strip(),
            "narrative_memory_enabled": _parse_bool(narrative_memory_enabled),
            "clip_max_sec": getattr(ve, "clip_max_sec", None),
        },
        "source": source,
        "ts": parsed_ts,
        "accepted_at": accepted_at,
    }

    try:
        ok = vision_clip_queue.enqueue(item)
    except Exception as exc:  # noqa: BLE001
        logger.error("VisionClip: 入队失败: %s", exc, exc_info=True)
        # 入队失败：回滚本条护栏记账（未消费不耗配额），再兜底清理已落盘临时文件
        _rollback_guard_record(guard_key, guard_now, prev_cooldown)
        try:
            clip_path.unlink(missing_ok=True)
        except OSError:
            pass
        _map_clip_exception(exc)

    if not ok:
        # 队列满（503）：片段被丢弃且未被消费，回滚本条护栏记账
        _rollback_guard_record(guard_key, guard_now, prev_cooldown)
        try:
            clip_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise HTTPException(status_code=503, detail="片段队列繁忙，本次片段被丢弃，请稍后重试")

    logger.info("VisionClip: 已入队 clip_id=%s path=%s source=%s", clip_id, clip_path, source)
    # E8 修复: status 类响应透出模块级 dropped 计数（snake_case 追加字段，
    # 不改变既有契约字段的形状）
    return APIResponse.ok(
        data={
            "accepted": True,
            "clip_id": clip_id,
            "pending": vision_clip_queue.pending_count(),
            # 注入的队列替身可能未实现计数器，缺失时按 0 透出
            "dropped": getattr(vision_clip_queue, "dropped_count", 0),
        },
        message="已接受，排队处理中",
    )


# --------------------------------------------------------------------------- #
# 帧筛选端点（spec add-vlm-frame-filter-face-match T4.3）：POST /vision/frame
#   判定逻辑委托 FrameFilter（server/core/vision/frame_filter.py），本路由只做
#   入参校验、人脸匹配编排、最近帧缓存挂点与响应整形。响应形状对齐
#   public/interface_stub/vision.pyi::FilterFrameResponse。
# --------------------------------------------------------------------------- #
#: 单帧图像（解码后）大小上限 20MB（与 face.py / voiceprint 同口径）
_MAX_FRAME_BYTES = 20 * 1024 * 1024
#: 筛选未启用时的立即直通响应（零筛选开销，不调用任何模型）
_FRAME_FILTER_OFF_RESPONSE: Dict[str, Any] = {
    "action": "forward",
    "filter_active": False,
    "degraded": False,
}


class FilterFrameRequest(BaseModel):
    """POST /vision/frame 请求体（字段对齐 vision.pyi::FilterFrameRequest 契约）。"""

    image: str = Field(min_length=1, description="帧图像，dataURL 或 base64 编码（20MB 上限）")
    agent_id: str = Field(min_length=1, description="会话归属 Agent ID")
    source: Literal["camera", "screen"] = Field(..., description="帧来源：camera=摄像头，screen=屏幕")
    ts: Optional[Union[int, float]] = Field(None, description="帧时间戳（秒），缺省由服务端补齐")


def _check_frame_image_size(image: str) -> None:
    """帧图像大小防呆：dataURL/base64 原串长度预检（4/3 膨胀 + padding 余量），超限抛 413。

    口径与 face.py::_check_image_size 一致（图像解码本身交服务层/筛选层处理）。
    """
    if len(image) > _MAX_FRAME_BYTES * 4 // 3 + 4:
        raise HTTPException(status_code=413, detail="帧图像过大")


async def _match_face_labels(image_b64: str) -> list:
    """camera 源人脸匹配 → face_labels 列表（如 ["小A", "未知人脸×1"]）。

    命中项收集 name，unknown 项计数；FaceServiceUnavailable 及任何失败均跳过
    （返回空列表），不阻断筛选（spec：face_match 不可用时该步跳过）。
    """
    try:
        from server.services.face_profile_service import get_face_profile_service

        matches = await get_face_profile_service().match(image_b64)
    except Exception as exc:  # noqa: BLE001  不可用/失败一律跳过，不阻断筛选
        logger.warning("VisionFrame: 人脸匹配不可用/失败，跳过 face_labels: %s", exc)
        return []
    labels: list = []
    unknown_count = 0
    for item in matches or []:
        item = item or {}
        name = item.get("name")
        if name:
            labels.append(str(name))
        elif item.get("unknown"):
            unknown_count += 1
    if unknown_count:
        labels.append(f"未知人脸×{unknown_count}")
    return labels


@router.post(
    "/vision/frame",
    response_model=FilterFrameResponse,
    response_model_exclude_unset=True,
)
async def filter_vision_frame(payload: FilterFrameRequest):
    """接收单帧画面并返回三态筛选判定（forward/summarize/discard）。

    流程：422/413 参数校验 → frame_filter_enabled=false 立即直通 →
    （camera 且 face_match.enabled）人脸匹配得 face_labels → camera 源写最近帧
    缓存（face_tool 挂点，无论判定结果都写）→ FrameFilter 三态判定
    （summarize 时由 FrameFilter 内部沉淀摘要记忆）→ 返回判定。

    Returns:
        dict: ``{action, summary?, reason?, importance?, degraded, face_labels?,
        filter_active}``（对齐 vision.pyi::FilterFrameResponse；筛选未启用时仅
        ``{action: "forward", filter_active: false, degraded: false}``）。

    Raises:
        HTTPException 422: image/agent_id 为空、source 非法（Pydantic 校验）
        HTTPException 413: 帧图像超 20MB
    """
    image = (payload.image or "").strip()
    if not image:
        raise HTTPException(status_code=422, detail="image 不能为空")
    agent_id = (payload.agent_id or "").strip()
    if not agent_id:
        raise HTTPException(status_code=422, detail="agent_id 不能为空")
    _check_frame_image_size(payload.image)

    settings = get_settings()
    ve = settings.config.vision_enhanced
    # 筛选未启用：立即直通返回（零筛选开销，不调用任何模型、不写缓存）
    if not getattr(ve, "frame_filter_enabled", False):
        logger.info("VisionFrame: frame_filter_enabled=False，帧直通返回")
        return dict(_FRAME_FILTER_OFF_RESPONSE)

    # ts 缺省由服务端补齐（沿用 _parse_ts 惯例，不可解析按缺省处理）
    ts = _parse_ts(payload.ts)
    if ts is None:
        ts = _time.time()

    face_labels: Optional[list] = None
    if payload.source == "camera":
        fm = getattr(settings.config, "face_match", None)
        if fm is not None and getattr(fm, "enabled", False):
            face_labels = await _match_face_labels(payload.image)

    # camera 源覆盖写入最近帧单槽缓存（face_tool 注册"眼前的人"的帧来源挂点；
    # 仅内存不落盘，无论判定结果都写）
    if payload.source == "camera":
        frame_cache.set_recent_frame(payload.image)

    decision = await get_frame_filter().filter_frame(
        payload.image,
        agent_id=agent_id,
        session_id=f"agent-{agent_id}",  # 对齐 chat 流程的 agent 会话命名
        source=payload.source,
        ts=ts,
        face_labels=face_labels,
    )

    return {
        "action": decision.action,
        "summary": decision.summary or None,
        "reason": decision.reason or None,
        "importance": decision.importance,
        "degraded": decision.degraded,
        "face_labels": face_labels,
        "filter_active": True,
    }