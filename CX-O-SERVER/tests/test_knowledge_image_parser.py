"""独立知识库图片解析器测试。

全部用例通过 monkeypatch 注入假 `MultimodalPipeline`，不依赖真实 PaddleOCR /
vLLM，也不访问网络或真实模型服务。

覆盖：
    1. OCR + vision 成功 → parsed，text_content 含两者；
    2. text_content 为空时用 ocr_blocks 文本 + vision 描述；
    3. vision_degraded=True → parsed 且 metadata 标记；
    4. 合并后文本为空 → parsed 且 metadata 记录 empty_text=True；
    5. 模块导入失败 → failed + KNOWLEDGE_PARSE_FAILED（禁止 Mock 假成功）；
    6. 管线实例化失败 → failed + KNOWLEDGE_PARSE_FAILED；
    7. preprocess 抛异常 → failed + KNOWLEDGE_PARSE_FAILED；
    8. 文件不存在 → failed + KNOWLEDGE_PARSE_FAILED；
    9. 真实懒加载路径（sys.modules 注入假模块）可被调用；
   10. 共享管线单例：连续两次解析复用同一实例且不新增线程；
   11. 共享管线单例：config 变化时重建并先释放旧实例。

运行方式：
    python -m pytest tests/test_knowledge_image_parser.py -q
"""

import sys
import threading
from types import ModuleType, SimpleNamespace

import pytest

from server.core.knowledge.parsers import image_parser
from server.core.knowledge.parsers.base import KNOWLEDGE_PARSE_FAILED


# --------------------------------------------------------------------------- #
# 测试替身与工具
# --------------------------------------------------------------------------- #


def _artifact(
    text_content: str = "",
    ocr_blocks: list | None = None,
    vision_description: str = "",
    confidence: float = 0.9,
    vision_degraded: bool = False,
) -> SimpleNamespace:
    """构造假 MultimodalArtifact（字段对齐 server.core.multimodal）。"""
    return SimpleNamespace(
        text_content=text_content,
        extra_metadata={
            "ocr_blocks": list(ocr_blocks or []),
            "vision_description": vision_description,
        },
        confidence=confidence,
        vision_degraded=vision_degraded,
    )


def _install_fake_pipeline(
    monkeypatch: pytest.MonkeyPatch,
    artifact: SimpleNamespace | None = None,
    init_error: Exception | None = None,
    preprocess_error: Exception | None = None,
):
    """注入假 MultimodalPipeline（patch image_parser 内部懒加载函数）。

    Returns:
        (calls, constructed)：
            calls: preprocess 调用记录 [(source_type, source_ref), ...]
            constructed: 构造时收到的 config 参数记录
    """
    calls: list = []
    constructed: list = []

    class FakePipeline:
        def __init__(self, config=None):
            constructed.append(config)
            if init_error is not None:
                raise init_error

        def preprocess(self, source_type, source_ref):
            calls.append((source_type, source_ref))
            if preprocess_error is not None:
                raise preprocess_error
            return artifact

    monkeypatch.setattr(image_parser, "_load_pipeline_class", lambda: FakePipeline)
    return calls, constructed


def _write_image(tmp_path, name: str = "sample.png"):
    """写入一个占位图片文件（内容无关，仅需存在且可 stat）。"""
    path = tmp_path / name
    path.write_bytes(b"\x89PNG\r\n\x1a\nfake-image-bytes")
    return path


# --------------------------------------------------------------------------- #
# 正向用例
# --------------------------------------------------------------------------- #


def test_parse_image_merges_ocr_and_vision(tmp_path, monkeypatch):
    """OCR + vision 成功 → parsed，text_content 同时含两者，并透传 config。"""
    path = _write_image(tmp_path)
    calls, constructed = _install_fake_pipeline(
        monkeypatch,
        artifact=_artifact(
            text_content="OCR文本: 街边招牌",
            ocr_blocks=[{"text": "第一行"}, {"text": "第二行"}],
            vision_description="一只猫坐在窗台上",
        ),
    )

    result = image_parser.parse_image(
        str(path), "sample.png", "image/png", {"ocr_language": "ch"}
    )

    assert result.parse_status == "parsed"
    assert result.parse_error is None
    assert "OCR文本: 街边招牌" in result.text_content
    assert "一只猫坐在窗台上" in result.text_content
    assert calls == [("image", str(path))]
    assert constructed == [{"ocr_language": "ch"}]
    assert result.source_refs == [str(path)]

    metadata = result.metadata
    assert metadata["vision_degraded"] is False
    assert metadata["confidence"] == pytest.approx(0.9)
    assert metadata["ocr_blocks_count"] == 2
    assert metadata["vision_chars"] == len("一只猫坐在窗台上")
    assert metadata["chars"] == len(result.text_content)
    assert metadata["mime"] == "image/png"


def test_parse_image_uses_ocr_blocks_when_text_empty(tmp_path, monkeypatch):
    """text_content 为空 → 使用 ocr_blocks 文本，并追加 vision 描述。"""
    path = _write_image(tmp_path)
    _install_fake_pipeline(
        monkeypatch,
        artifact=_artifact(
            text_content="",
            ocr_blocks=[{"text": "发票金额 128.00"}, {"text": "日期 2026-11-01"}],
            vision_description="一张购物小票照片",
        ),
    )

    result = image_parser.parse_image(str(path), "receipt.png", "image/png")

    assert result.parse_status == "parsed"
    assert "发票金额 128.00" in result.text_content
    assert "日期 2026-11-01" in result.text_content
    assert "一张购物小票照片" in result.text_content
    assert result.metadata["ocr_blocks_count"] == 2
    assert "empty_text" not in result.metadata


def test_parse_image_vision_degraded_still_parsed(tmp_path, monkeypatch):
    """vision_degraded=True → 仍 parsed，metadata 显式标记且 vision_chars=0。"""
    path = _write_image(tmp_path)
    _install_fake_pipeline(
        monkeypatch,
        artifact=_artifact(
            text_content="仅 OCR 文本",
            ocr_blocks=[{"text": "第一行"}],
            vision_description="",
            confidence=0.7,
            vision_degraded=True,
        ),
    )

    result = image_parser.parse_image(str(path), "degraded.png", "image/png")

    assert result.parse_status == "parsed"
    assert result.parse_error is None
    assert "仅 OCR 文本" in result.text_content
    assert result.metadata["vision_degraded"] is True
    assert result.metadata["vision_chars"] == 0


def test_parse_image_empty_text_marked(tmp_path, monkeypatch):
    """合并后文本为空 → parsed，metadata 记录 empty_text=True（不报错）。"""
    path = _write_image(tmp_path)
    _install_fake_pipeline(
        monkeypatch,
        artifact=_artifact(
            text_content="",
            ocr_blocks=[],
            vision_description="",
            confidence=0.7,
            vision_degraded=True,
        ),
    )

    result = image_parser.parse_image(str(path), "empty.png", "image/png")

    assert result.parse_status == "parsed"
    assert result.parse_error is None
    assert result.text_content == ""
    assert result.metadata["empty_text"] is True
    assert result.metadata["chars"] == 0
    assert result.metadata["ocr_blocks_count"] == 0


# --------------------------------------------------------------------------- #
# 失败用例
# --------------------------------------------------------------------------- #


def test_parse_image_module_import_failure_returns_failed(tmp_path, monkeypatch):
    """多模态管线模块导入失败 → failed + KNOWLEDGE_PARSE_FAILED（禁止假 parsed）。"""
    path = _write_image(tmp_path)

    def _boom():
        raise ImportError("No module named 'server.core.multimodal'")

    monkeypatch.setattr(image_parser, "_load_pipeline_class", _boom)

    result = image_parser.parse_image(str(path), "sample.png", "image/png")

    assert result.parse_status == "failed"
    assert result.parse_error == KNOWLEDGE_PARSE_FAILED
    assert result.text_content == ""
    assert "多模态管线不可用" in result.metadata["error"]


def test_parse_image_instantiation_failure_returns_failed(tmp_path, monkeypatch):
    """管线实例化失败 → failed + KNOWLEDGE_PARSE_FAILED。"""
    path = _write_image(tmp_path)

    class BoomPipeline:
        def __init__(self, config=None):
            raise RuntimeError("pipeline init failed")

    monkeypatch.setattr(image_parser, "_load_pipeline_class", lambda: BoomPipeline)

    result = image_parser.parse_image(str(path), "sample.png", "image/png")

    assert result.parse_status == "failed"
    assert result.parse_error == KNOWLEDGE_PARSE_FAILED
    assert result.text_content == ""


def test_parse_image_preprocess_error_returns_failed(tmp_path, monkeypatch):
    """preprocess 抛异常（如 OCR 引擎崩溃）→ failed + KNOWLEDGE_PARSE_FAILED。"""
    path = _write_image(tmp_path)
    _install_fake_pipeline(
        monkeypatch, preprocess_error=RuntimeError("OCR engine crashed")
    )

    result = image_parser.parse_image(str(path), "sample.png", "image/png")

    assert result.parse_status == "failed"
    assert result.parse_error == KNOWLEDGE_PARSE_FAILED
    assert result.text_content == ""
    assert "图片预处理失败" in result.metadata["error"]


def test_parse_image_missing_file_returns_failed(tmp_path, monkeypatch):
    """文件不存在 → failed + KNOWLEDGE_PARSE_FAILED，且不调用管线。"""
    calls, _ = _install_fake_pipeline(monkeypatch, artifact=_artifact("不应出现的文本"))
    missing = tmp_path / "missing.png"

    result = image_parser.parse_image(str(missing), "missing.png", "image/png")

    assert result.parse_status == "failed"
    assert result.parse_error == KNOWLEDGE_PARSE_FAILED
    assert result.text_content == ""
    assert calls == []


# --------------------------------------------------------------------------- #
# 懒加载路径（真实 import 分支）
# --------------------------------------------------------------------------- #


def test_parse_image_lazy_import_from_multimodal_package(tmp_path, monkeypatch):
    """通过 sys.modules 注入假模块，验证 `_load_pipeline_class` 的真实懒加载路径。"""
    path = _write_image(tmp_path)
    artifact = _artifact(
        text_content="OCR 文本",
        ocr_blocks=[{"text": "第一行"}],
        vision_description="照片描述",
    )

    class FakePipeline:
        def __init__(self, config=None):
            self.config = config

        def preprocess(self, source_type, source_ref):
            assert source_type == "image"
            assert source_ref == str(path)
            return artifact

    fake_module = ModuleType("server.core.multimodal")
    fake_module.MultimodalPipeline = FakePipeline
    monkeypatch.setitem(sys.modules, "server.core.multimodal", fake_module)

    result = image_parser.parse_image(str(path), "sample.png", "image/png")

    assert result.parse_status == "parsed"
    assert "OCR 文本" in result.text_content
    assert "照片描述" in result.text_content


# --------------------------------------------------------------------------- #
# 共享管线单例（防 PaddleOCR / 线程随帧数泄漏）
# --------------------------------------------------------------------------- #


def _reset_shared_pipeline(monkeypatch: pytest.MonkeyPatch) -> None:
    """清空模块级共享管线缓存（保证用例间互不影响）。"""
    monkeypatch.setattr(image_parser, "_SHARED_PIPELINE", None)
    monkeypatch.setattr(image_parser, "_SHARED_PIPELINE_KEY", None)


def test_parse_image_reuses_same_pipeline_and_threads(tmp_path, monkeypatch):
    """连续两次解析入口 → 同一管线实例（is 相同）、仅构造一次、线程数不增长。"""
    _reset_shared_pipeline(monkeypatch)
    first = _write_image(tmp_path, "first.png")
    second = _write_image(tmp_path, "second.png")
    instances: list = []

    class ThreadedPipeline:
        """模拟真实管线：构造即建线程池，preprocess 在线程池中执行。"""

        def __init__(self, config=None):
            from concurrent.futures import ThreadPoolExecutor

            self._executor = ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="test-multimodal-worker"
            )
            self.shutdown_calls = 0
            instances.append(self)

        def preprocess(self, source_type, source_ref):
            return self._executor.submit(
                lambda: _artifact(text_content="OCR 文本", vision_description="描述")
            ).result(timeout=10)

        def _shutdown_executor(self):
            self.shutdown_calls += 1
            self._executor.shutdown(wait=False, cancel_futures=True)

    monkeypatch.setattr(image_parser, "_load_pipeline_class", lambda: ThreadedPipeline)

    try:
        first_result = image_parser.parse_image(str(first), "first.png", "image/png")
        threads_after_first = threading.active_count()
        second_result = image_parser.parse_image(str(second), "second.png", "image/png")

        assert first_result.parse_status == "parsed"
        assert second_result.parse_status == "parsed"
        # 只构造一次（两次解析共用）
        assert len(instances) == 1
        # 两次调用拿到同一实例
        assert image_parser.get_shared_pipeline() is instances[0]
        assert image_parser.get_shared_pipeline() is image_parser.get_shared_pipeline()
        # 第二次解析不新增线程
        assert threading.active_count() == threads_after_first
        assert instances[0].shutdown_calls == 0
    finally:
        image_parser._shutdown_pipeline(instances[0] if instances else None)


def test_parse_image_rebuilds_pipeline_on_config_change(tmp_path, monkeypatch):
    """config 变化 → 重建共享管线，且重建前先释放旧实例。"""
    _reset_shared_pipeline(monkeypatch)
    path = _write_image(tmp_path)
    instances: list = []

    class ConfigAwarePipeline:
        def __init__(self, config=None):
            self.config = config
            self.shutdown_calls = 0
            instances.append(self)

        def preprocess(self, source_type, source_ref):
            return _artifact(text_content="OCR 文本")

        def _shutdown_executor(self):
            self.shutdown_calls += 1

    monkeypatch.setattr(
        image_parser, "_load_pipeline_class", lambda: ConfigAwarePipeline
    )

    image_parser.parse_image(str(path), "a.png", "image/png", {"ocr_language": "ch"})
    image_parser.parse_image(str(path), "a.png", "image/png", {"ocr_language": "ch"})
    assert len(instances) == 1
    assert instances[0].shutdown_calls == 0

    image_parser.parse_image(str(path), "a.png", "image/png", {"ocr_language": "en"})
    assert len(instances) == 2
    assert instances[0].shutdown_calls == 1
    assert instances[1].config == {"ocr_language": "en"}
