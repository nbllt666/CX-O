"""知识库解析器包（独立知识库多模态解析器链）。

仅导出基座符号 `ParseResult` / `ParseError` 与统一入口 `parse`。
图片/音频/视频解析器由 `router.parse` 在函数内懒加载，本包顶层不导入它们，
以保证并行开发期导入安全（下游解析器尚未就绪时本包仍可导入）。
"""

from server.core.knowledge.parsers.base import ParseError, ParseResult
from server.core.knowledge.parsers.router import parse

__all__ = ["ParseResult", "ParseError", "parse"]
