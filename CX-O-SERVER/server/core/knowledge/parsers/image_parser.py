"""图片解析器（独立知识库多模态解析器链）。

复用 `server.core.multimodal` 的 `MultimodalPipeline.preprocess("image")`
（PaddleOCR + vLLM vision 双通道），把 OCR 文本块与视觉描述合并为
知识库统一的 `ParseResult.text_content`。

关键约束（spec「模块导入边界说明」）：
    - `MultimodalPipeline` 必须**函数内懒加载**（`_load_pipeline_class`），
      避免并行开发期顶层导入失败；
    - 管线实例为**模块级共享单例**（`get_shared_pipeline`，按 config 复用）：
      每帧新建整条管线会让 PaddleOCR 引擎与 worker 线程随调用次数永久累积，
      故惰性创建一次并复用；仅当 config 指纹变化时重建，重建前先释放旧执行器；
    - 导入或实例化失败 → `parse_status="failed"` + `KNOWLEDGE_PARSE_FAILED`，
      **禁止回退 Mock、禁止把模拟文本记为 parsed（假闭合）**；
    - vision 不可用（`vision_degraded=True`）仍为 `parsed`，并在 metadata 标记；
    - 合并后文本为空也仍为 `parsed`，仅额外记 `empty_text=True`，不报错；
    - 其余任意异常一律转 `failed` + `KNOWLEDGE_PARSE_FAILED`，本函数不抛出。
"""

from __future__ import annotations

import json
import logging
import os
import threading
from typing import Any, Dict, List, Optional, Tuple

from server.core.knowledge.parsers.base import (
    KNOWLEDGE_PARSE_FAILED,
    ParseResult,
    infer_mime,
    sanitize_filename,
)

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# 多模态管线懒加载（测试可 monkeypatch 本函数注入假实现）
# --------------------------------------------------------------------------- #


def _load_pipeline_class() -> Any:
    """懒加载 `MultimodalPipeline` 类（knowledge → multimodal 的单向依赖）。

    导入发生在函数内部，因此并行开发期缺少该模块时，
    本模块仍可被 router 通过 try-except 转成 `failed`，而不影响其它解析器导入。

    Returns:
        `server.core.multimodal.MultimodalPipeline` 类。

    Raises:
        ImportError: 多模态管线模块不可用。

    Note:
        测试可通过 `monkeypatch.setattr(image_parser, "_load_pipeline_class", ...)`
        注入假管线类，无需真实 PaddleOCR / vLLM。
    """
    from server.core.multimodal import MultimodalPipeline

    return MultimodalPipeline


def _instantiate_pipeline(
    pipeline_class: Any, config: Optional[Dict[str, Any]]
) -> Any:
    """实例化多模态管线（config 优先，兼容不接受该关键字的假实现）。

    Args:
        pipeline_class: `MultimodalPipeline` 类或测试注入的假类。
        config: 知识库配置字典；为空则不传。

    Returns:
        可调用 `preprocess(...)` 的管线实例。

    Raises:
        Exception: 构造失败（由调用方统一转 failed）。
    """
    if config:
        try:
            return pipeline_class(config=config)
        except TypeError:
            # 假实现 / 旧签名不接受 config 关键字 → 回退无参构造
            return pipeline_class()
    return pipeline_class()


# --------------------------------------------------------------------------- #
# 共享管线单例（按 config 惰性创建一次并复用）
# --------------------------------------------------------------------------- #

#: 进程内共享管线实例（模块级单例，正常情况下仅此一个）
_SHARED_PIPELINE: Optional[Any] = None
#: 共享管线的缓存键 (管线类, config 指纹)；键不一致说明需要重建
_SHARED_PIPELINE_KEY: Optional[Any] = None
#: 单例创建/替换锁（并发首次调用时只构造一次）
_SHARED_PIPELINE_LOCK = threading.Lock()


def _config_cache_key(config: Optional[Dict[str, Any]]) -> str:
    """把 config 转为稳定可哈希的指纹（用于判定共享管线是否需要重建）。

    Args:
        config: 知识库配置字典（可为空）。

    Returns:
        排序后的 JSON 字符串；序列化失败时退化为 repr 指纹；空配置返回空串。
    """
    if not config:
        return ""
    try:
        return json.dumps(config, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return repr(sorted((str(key), repr(value)) for key, value in config.items()))


def _shutdown_pipeline(instance: Any) -> None:
    """尽力释放旧管线实例（关闭 worker 池，避免线程与 OCR 引擎残留）。

    兼容测试注入的假实现：没有任何释放方法时直接跳过；释放失败仅告警不抛出。

    Args:
        instance: 待释放的上一个共享管线实例（可为 None）。
    """
    if instance is None:
        return
    for attr in ("_shutdown_executor", "close"):
        release = getattr(instance, attr, None)
        if callable(release):
            try:
                release()
            except Exception as exc:  # noqa: BLE001 - 释放失败不阻断重建
                logger.warning("旧多模态管线释放失败（%s）: %s", attr, exc)
            return


def get_shared_pipeline(config: Optional[Dict[str, Any]] = None) -> Any:
    """获取模块级共享 `MultimodalPipeline` 单例（同一 config 下始终为同一对象）。

    每帧图片/视频帧解析若各自新建整条管线，会导致 PaddleOCR 引擎与
    worker 线程随帧数累积泄漏；因此进程内只保留一个实例并复用。
    仅当管线类或 config 指纹变化时才重建，重建前先释放旧实例的 executor。

    并发安全：创建/替换在 `_SHARED_PIPELINE_LOCK` 内完成，`preprocess` 本身
    在共享管线的线程池中调度，可并发调用。

    Args:
        config: 知识库配置字典（可选，构造时透传给 `MultimodalPipeline`）。

    Returns:
        可调用 `preprocess(...)` 的管线实例。

    Raises:
        Exception: 管线类导入失败或实例化失败（由 `parse_image` 统一转 failed）。
    """
    global _SHARED_PIPELINE, _SHARED_PIPELINE_KEY

    pipeline_class = _load_pipeline_class()
    key = (pipeline_class, _config_cache_key(config))

    cached = _SHARED_PIPELINE
    if cached is not None and _SHARED_PIPELINE_KEY == key:
        return cached

    with _SHARED_PIPELINE_LOCK:
        if _SHARED_PIPELINE is not None and _SHARED_PIPELINE_KEY == key:
            return _SHARED_PIPELINE
        instance = _instantiate_pipeline(pipeline_class, config)
        previous = _SHARED_PIPELINE
        _SHARED_PIPELINE = instance
        _SHARED_PIPELINE_KEY = key

    # 锁外释放旧实例（config 变化时才走到，避免 shutdown 阻塞创建路径）
    if previous is not None:
        logger.info("知识库多模态管线共享实例重建（config 变化），已释放旧实例")
        _shutdown_pipeline(previous)
    return instance


# --------------------------------------------------------------------------- #
# 文本合并与元数据
# --------------------------------------------------------------------------- #


def _normalize_text(value: Any) -> str:
    """把任意值安全转为去首尾空白的字符串（非字符串一律视为空）。"""
    return value.strip() if isinstance(value, str) else ""


def _extract_ocr_blocks(extra: Any) -> List[Any]:
    """从 `extra_metadata` 提取 OCR 文本块列表（结构异常时返回空列表）。"""
    if not isinstance(extra, dict):
        return []
    blocks = extra.get("ocr_blocks")
    if not isinstance(blocks, (list, tuple)):
        return []
    return list(blocks)


def _block_text(block: Any) -> str:
    """读取单个 OCR 文本块的 text 字段（兼容 dict 与对象两种形态）。"""
    if isinstance(block, dict):
        value = block.get("text")
    else:
        value = getattr(block, "text", None)
    return _normalize_text(value)


def _merge_text(artifact: Any) -> Tuple[str, str, int]:
    """合并 `text_content` / `vision_description` / `ocr_blocks` 为最终文本。

    合并顺序：
        1. `artifact.text_content`（非空则直接使用）；
        2. `extra_metadata.vision_description`（非空且尚未包含在文本中时追加）；
        3. `extra_metadata.ocr_blocks` 的 text 列表（仅当 `text_content` 为空时使用）。

    各片段以换行分隔并整体 strip。

    Args:
        artifact: `MultimodalArtifact`（真实或测试假实现）。

    Returns:
        (merged_text, vision_text, ocr_blocks_count)。
    """
    extra = getattr(artifact, "extra_metadata", None)
    blocks = _extract_ocr_blocks(extra)
    ocr_texts = [text for text in (_block_text(item) for item in blocks) if text]

    vision = ""
    if isinstance(extra, dict):
        vision = _normalize_text(extra.get("vision_description"))

    base = _normalize_text(getattr(artifact, "text_content", ""))

    parts: List[str] = []
    if base:
        parts.append(base)
    elif ocr_texts:
        parts.append("\n".join(ocr_texts))

    if vision and vision not in "\n".join(parts):
        parts.append(vision)

    return "\n".join(parts).strip(), vision, len(blocks)


def _safe_confidence(artifact: Any) -> float:
    """安全读取 artifact.confidence（缺失或类型异常时返回 0.0）。"""
    try:
        return float(getattr(artifact, "confidence", 0.0))
    except (TypeError, ValueError):
        return 0.0


def _failure(path: str, safe_mime: str, error: str) -> ParseResult:
    """构造失败结果（`failed` + `KNOWLEDGE_PARSE_FAILED`，文本为空）。

    Args:
        path: 源文件路径（写入 source_refs）。
        safe_mime: 已推断的 MIME。
        error: 错误摘要（写入 metadata["error"]，不改变 parse_error 错误码）。

    Returns:
        失败 ParseResult。
    """
    return ParseResult(
        text_content="",
        parse_status="failed",
        parse_error=KNOWLEDGE_PARSE_FAILED,
        metadata={"mime": safe_mime, "error": error},
        source_refs=[path] if path else [],
    )


# --------------------------------------------------------------------------- #
# 公开入口
# --------------------------------------------------------------------------- #


def parse_image(
    path: str,
    filename: str,
    mime: str,
    config: Optional[Dict[str, Any]] = None,
) -> ParseResult:
    """解析图片为 `ParseResult`（OCR + vision 双通道合并）。

    Args:
        path: 已落盘的图片文件路径。
        filename: 原始文件名（用于 MIME 兜底与清洗）。
        mime: 客户端上报的 MIME。
        config: 知识库配置（可选）；非空时作为共享管线的 config 缓存键，
            首次调用/配置变化时透传给 `MultimodalPipeline` 构造。

    Returns:
        ParseResult：正常（含 vision 降级、空文本）为 `parsed`；
        文件缺失 / 管线不可用 / 任意异常为 `failed` + `KNOWLEDGE_PARSE_FAILED`。
        本函数不抛出异常。
    """
    safe_name = sanitize_filename(filename)
    safe_mime = infer_mime(safe_name, mime)

    if not path or not os.path.isfile(path):
        logger.warning("图片文件不存在: %s", path)
        return _failure(path, safe_mime, f"图片文件不存在: {path}")

    # 1. 获取共享管线单例（懒加载/复用；失败禁止 Mock 回退）
    try:
        pipeline = get_shared_pipeline(config)
    except Exception as exc:  # noqa: BLE001 - 导入/实例化失败必须落 failed
        logger.warning("多模态管线不可用（禁止 Mock 回退）: %s", exc)
        return _failure(path, safe_mime, f"多模态管线不可用: {exc}")

    # 2. 调用图片预处理
    try:
        artifact = pipeline.preprocess(source_type="image", source_ref=path)
    except Exception as exc:  # noqa: BLE001 - 统一转 failed，不抛出
        logger.warning("图片预处理失败: %s - %s", safe_name, exc)
        return _failure(path, safe_mime, f"图片预处理失败: {exc}")

    # 3. 合并 OCR / vision 并产出元数据
    try:
        text_content, vision, ocr_blocks_count = _merge_text(artifact)
        metadata: Dict[str, Any] = {
            "vision_degraded": bool(getattr(artifact, "vision_degraded", False)),
            "confidence": _safe_confidence(artifact),
            "ocr_blocks_count": ocr_blocks_count,
            "vision_chars": len(vision),
            "chars": len(text_content),
            "mime": safe_mime,
        }
        if not text_content:
            # 空文本不报错，仅显式标记，便于上游观测
            metadata["empty_text"] = True
    except Exception as exc:  # noqa: BLE001 - 合并失败同样转 failed
        logger.warning("图片解析结果合并失败: %s - %s", safe_name, exc)
        return _failure(path, safe_mime, f"图片解析结果合并失败: {exc}")

    return ParseResult(
        text_content=text_content,
        parse_status="parsed",
        parse_error=None,
        metadata=metadata,
        source_refs=[path],
    )
