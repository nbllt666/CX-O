"""CX-O 模块11 独立知识库公开入口。

导出面：
- 管理器与注册表：`KnowledgeManager` / `KnowledgeRegistry` / `DEFAULT_AGENT_ID` /
  `safe_agent_id` / `is_default_agent`（manager 已落地，直接导入）；
- 存储层、数据模型、分块、配置加载、向量索引与异常契约（直接导入）；
- 解析器（`parse` / `ParseResult` / `ParseError`）通过模块级 `__getattr__`
  惰性导入，避免导入本包时拉起解析器链的重依赖。

@see public/schema/knowledge.schema.json
@see public/config_template/knowledge_config.json
@see public/interface_stub/knowledge_service.pyi
"""

from typing import Any

from server.core.knowledge.chunker import chunk_text, normalize_text
from server.core.knowledge.config import (
    CODE_DEFAULTS,
    load_knowledge_config,
    resolve_project_path,
)
from server.core.knowledge.exceptions import (
    KnowledgeASRUnavailableError,
    KnowledgeError,
    KnowledgeFFmpegUnavailableError,
    KnowledgeParseError,
    KnowledgeStoreError,
    KnowledgeUnsupportedMediaError,
    KnowledgeValidationError,
)
from server.core.knowledge.manager import (
    DEFAULT_AGENT_ID,
    KnowledgeManager,
    KnowledgeRegistry,
    is_default_agent,
    safe_agent_id,
)
from server.core.knowledge.models import (
    DOCUMENT_FIELDS,
    ITEM_FIELDS,
    SEARCH_HIT_FIELDS,
    KnowledgeDocument,
    KnowledgeItem,
    SearchHit,
)
from server.core.knowledge.store import (
    KnowledgeStore,
    compute_fingerprint,
    normalize_content,
)
from server.core.knowledge.vector_index import KnowledgeVectorIndex

# 解析器公开名 → (模块路径, 属性名)，惰性导入。
_LAZY_EXPORTS = {
    "parse": ("server.core.knowledge.parsers.router", "parse"),
    "ParseError": ("server.core.knowledge.parsers.base", "ParseError"),
    "ParseResult": ("server.core.knowledge.parsers.base", "ParseResult"),
}

__all__ = [
    "CODE_DEFAULTS",
    "DEFAULT_AGENT_ID",
    "DOCUMENT_FIELDS",
    "ITEM_FIELDS",
    "SEARCH_HIT_FIELDS",
    "KnowledgeASRUnavailableError",
    "KnowledgeDocument",
    "KnowledgeError",
    "KnowledgeFFmpegUnavailableError",
    "KnowledgeItem",
    "KnowledgeManager",
    "KnowledgeParseError",
    "KnowledgeRegistry",
    "KnowledgeStore",
    "KnowledgeStoreError",
    "KnowledgeUnsupportedMediaError",
    "KnowledgeValidationError",
    "KnowledgeVectorIndex",
    "ParseError",
    "ParseResult",
    "SearchHit",
    "chunk_text",
    "compute_fingerprint",
    "is_default_agent",
    "load_knowledge_config",
    "normalize_content",
    "normalize_text",
    "parse",
    "resolve_project_path",
    "safe_agent_id",
]


def __getattr__(name: str) -> Any:
    """惰性导入解析器公开名（模块级 `__getattr__`）。"""
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attribute = target
    from importlib import import_module

    value = getattr(import_module(module_name), attribute)
    globals()[name] = value
    return value
