"""CX-O 独立知识库异常契约实现（模块11）。

全部异常继承 `server.core.exceptions.CoreException`，携带统一错误码，并通过
`status_code` / `http_status` / `error_code` 兼容别名挂接到全局错误码体系
（rules-3 §一 error_codes / AGENTS.md §4.4）。

错误码与 `public/schema/knowledge.schema.json::definitions.error_codes` 一一对应：
    KNOWLEDGE_ERROR                → KnowledgeError                  → 500
    KNOWLEDGE_VALIDATION_ERROR     → KnowledgeValidationError        → 400
    KNOWLEDGE_PARSE_FAILED         → KnowledgeParseError             → 500
    KNOWLEDGE_UNSUPPORTED_MIME     → KnowledgeUnsupportedMediaError  → 415
    KNOWLEDGE_STORE_UNAVAILABLE    → KnowledgeStoreError             → 503
    KNOWLEDGE_ASR_UNAVAILABLE      → KnowledgeASRUnavailableError    → 503
    KNOWLEDGE_FFMPEG_UNAVAILABLE   → KnowledgeFFmpegUnavailableError → 503

`KNOWLEDGE_MEDIA_TOO_LONG` 不抛异常，仅写入文档 `parse_error`（上传阶段返回 413）。
"""

from server.core.exceptions import CoreException


class KnowledgeError(CoreException):
    """知识库通用异常（HTTP 500）。

    `CoreException` 只承载 `code` / `details`，不携带 HTTP 状态；本类在构造时
    补齐 `status_code` / `http_status` / `error_code` 三个属性，使
    `server.api.exceptions.core_exception_handler` 能读取到正确状态码，同时
    兼容以 `error_code` / `http_status` 命名的移植代码与测试。
    """

    ERROR_CODE = "KNOWLEDGE_ERROR"
    HTTP_STATUS = 500

    def __init__(self, message: str, details: dict | None = None):
        super().__init__(message, self.ERROR_CODE, details)
        self.status_code = self.HTTP_STATUS
        self.http_status = self.HTTP_STATUS
        self.error_code = self.code


class KnowledgeValidationError(KnowledgeError):
    """知识库数据/参数不符合数据契约（HTTP 400）。"""

    ERROR_CODE = "KNOWLEDGE_VALIDATION_ERROR"
    HTTP_STATUS = 400

    def __init__(self, message: str, details: dict | None = None):
        super().__init__(message, details)


class KnowledgeParseError(KnowledgeError):
    """文档或媒体解析失败（HTTP 500）。"""

    ERROR_CODE = "KNOWLEDGE_PARSE_FAILED"
    HTTP_STATUS = 500

    def __init__(self, message: str, details: dict | None = None):
        super().__init__(message, details)


class KnowledgeUnsupportedMediaError(KnowledgeError):
    """MIME 不在允许白名单（HTTP 415）。"""

    ERROR_CODE = "KNOWLEDGE_UNSUPPORTED_MIME"
    HTTP_STATUS = 415

    def __init__(self, message: str, details: dict | None = None):
        super().__init__(message, details)


class KnowledgeStoreError(KnowledgeError):
    """知识库存储不可用或未启用（HTTP 503）。"""

    ERROR_CODE = "KNOWLEDGE_STORE_UNAVAILABLE"
    HTTP_STATUS = 503

    def __init__(self, message: str, details: dict | None = None):
        super().__init__(message, details)


class KnowledgeASRUnavailableError(KnowledgeError):
    """ASR 依赖不可用或转写超时（HTTP 503）。"""

    ERROR_CODE = "KNOWLEDGE_ASR_UNAVAILABLE"
    HTTP_STATUS = 503

    def __init__(self, message: str, details: dict | None = None):
        super().__init__(message, details)


class KnowledgeFFmpegUnavailableError(KnowledgeError):
    """ffmpeg 不可用导致音视频抽取失败（HTTP 503）。"""

    ERROR_CODE = "KNOWLEDGE_FFMPEG_UNAVAILABLE"
    HTTP_STATUS = 503

    def __init__(self, message: str, details: dict | None = None):
        super().__init__(message, details)
