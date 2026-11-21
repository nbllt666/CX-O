"""CX-O 模块11 独立知识库异常契约测试。

对应 spec「冻结异常契约」表与
`public/schema/knowledge.schema.json::definitions.error_codes`。断言 7 个异常：
1. 全部继承 `server.core.exceptions.CoreException`；
2. `error_code` / `status_code` / `http_status` 与契约表逐项一致；
3. 构造后 message / details 可正常透传（details 缺省为 {}）。

运行方式（在 c:/CX-O/CX-O-SERVER 下）：
    python -m pytest tests/test_knowledge_exceptions.py -q
"""

import pytest

from server.core.exceptions import CoreException
from server.core.knowledge.exceptions import (
    KnowledgeASRUnavailableError,
    KnowledgeError,
    KnowledgeFFmpegUnavailableError,
    KnowledgeParseError,
    KnowledgeStoreError,
    KnowledgeUnsupportedMediaError,
    KnowledgeValidationError,
)

EXPECTED = [
    (KnowledgeError, "KNOWLEDGE_ERROR", 500),
    (KnowledgeValidationError, "KNOWLEDGE_VALIDATION_ERROR", 400),
    (KnowledgeParseError, "KNOWLEDGE_PARSE_FAILED", 500),
    (KnowledgeUnsupportedMediaError, "KNOWLEDGE_UNSUPPORTED_MIME", 415),
    (KnowledgeStoreError, "KNOWLEDGE_STORE_UNAVAILABLE", 503),
    (KnowledgeASRUnavailableError, "KNOWLEDGE_ASR_UNAVAILABLE", 503),
    (KnowledgeFFmpegUnavailableError, "KNOWLEDGE_FFMPEG_UNAVAILABLE", 503),
]


@pytest.mark.parametrize(("exception_class", "error_code", "http_status"), EXPECTED)
def test_exception_inherits_core_exception(exception_class, error_code, http_status):
    """7 个异常均继承 CoreException，且错误码/状态码与契约一致。"""
    assert issubclass(exception_class, CoreException)
    instance = exception_class("测试错误")
    assert instance.error_code == error_code
    assert instance.code == error_code
    assert instance.http_status == http_status
    assert instance.status_code == http_status
    assert instance.message == "测试错误"
    assert "测试错误" in str(instance)
    assert instance.details == {}
    assert instance.to_dict()["code"] == error_code


@pytest.mark.parametrize(("exception_class", "error_code", "http_status"), EXPECTED)
def test_exception_details_passthrough(exception_class, error_code, http_status):
    """details 参数可透传，且不改变错误码与 HTTP 状态码。"""
    payload = {"agent_id": "default", "reason": "mock"}
    instance = exception_class("测试错误", payload)
    assert instance.error_code == error_code
    assert instance.http_status == http_status
    assert instance.status_code == http_status
    assert instance.details == payload


def test_error_codes_match_contract_schema():
    """异常类的 error_code 与数据契约 8 个错误码（去掉媒体超长）一致。"""
    contract_codes = {
        "KNOWLEDGE_ERROR",
        "KNOWLEDGE_VALIDATION_ERROR",
        "KNOWLEDGE_PARSE_FAILED",
        "KNOWLEDGE_UNSUPPORTED_MIME",
        "KNOWLEDGE_STORE_UNAVAILABLE",
        "KNOWLEDGE_ASR_UNAVAILABLE",
        "KNOWLEDGE_FFMPEG_UNAVAILABLE",
    }
    actual_codes = {exception_class("x").error_code for exception_class, _, _ in EXPECTED}
    assert actual_codes == contract_codes


def test_handler_reads_status_code_attribute():
    """`core_exception_handler` 依赖的 status_code 属性可直接读取（不落入默认 500）。"""
    instance = KnowledgeUnsupportedMediaError("不支持的媒体类型")
    assert getattr(instance, "status_code", None) == 415
    assert getattr(instance, "status", None) is None  # 由 status_code 优先兜底
