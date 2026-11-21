"""模块11 独立知识库三层契约测试套件（CX-O 口径）。

对应 rules-3 §五（契约可验证性：数据契约 / 接口契约 / 配置契约 / 预生成 Mock
+ 契约变更日志）。本测试纯契约校验，**不导入 server 业务实现**（仅读取文件、
AST 与按路径加载 Mock）。

运行方式（在 c:/CX-O/CX-O-SERVER 下）：
    python -m pytest tests/test_knowledge_contract.py -q

覆盖断言：
1. knowledge.schema.json：可 json.load、Draft-07 meta-schema 合法、$id 含 cxo.local、
   三类实体 definitions 存在、parse_status / item_type 枚举正确、8 个错误码键齐全；
   三实体最小合法样例均通过校验，非法样例（缺必填 / 非枚举值）被拒绝。
2. knowledge_service.pyi：ast.parse 可解析；KnowledgeManager 恰 11 个类签名（含
   __init__）；模块级 parse 存在；7 个异常类存在且类体只有 `...`。
3. knowledge_config.json：39 个 properties、每个含 default、
   additionalProperties is False、collection_prefix.default == "CXOKnowledge"。
4. mock_knowledge_service.py：MockKnowledgeService 可导入且 10 个公开方法存在。
5. CHANGELOG.md 含 [1.16.0]；STUB_INDEX.md 含 knowledge_service.pyi。

约束：public/ 受保护，本测试只读不写；不要求 Weaviate / ffmpeg / faster-whisper。
"""

import ast
import importlib.util
import inspect
import json

import jsonschema
import pytest

from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_PUBLIC_DIR = _REPO_ROOT / "public"

_SCHEMA_FILE = _PUBLIC_DIR / "schema" / "knowledge.schema.json"
_STUB_FILE = _PUBLIC_DIR / "interface_stub" / "knowledge_service.pyi"
_CONFIG_FILE = _PUBLIC_DIR / "config_template" / "knowledge_config.json"
_MOCK_FILE = _PUBLIC_DIR / "pre_generated_mock" / "mock_knowledge_service.py"
_CHANGELOG_FILE = _PUBLIC_DIR / "schema" / "CHANGELOG.md"
_STUB_INDEX_FILE = _PUBLIC_DIR / "interface_stub" / "STUB_INDEX.md"


# --------------------------------------------------------------------------- #
# 冻结口径
# --------------------------------------------------------------------------- #

EXPECTED_PARSE_STATUS = ["pending", "parsing", "parsed", "failed", "unsupported"]
EXPECTED_ITEM_TYPE = ["doc_chunk", "experience"]

EXPECTED_ENTITIES = {"knowledge_document", "knowledge_item", "knowledge_search_hit"}

EXPECTED_ERROR_CODES = {
    "KNOWLEDGE_ERROR",
    "KNOWLEDGE_VALIDATION_ERROR",
    "KNOWLEDGE_PARSE_FAILED",
    "KNOWLEDGE_UNSUPPORTED_MIME",
    "KNOWLEDGE_STORE_UNAVAILABLE",
    "KNOWLEDGE_ASR_UNAVAILABLE",
    "KNOWLEDGE_FFMPEG_UNAVAILABLE",
    "KNOWLEDGE_MEDIA_TOO_LONG",
}

EXPECTED_MANAGER_METHODS = {
    "__init__",
    "add_document",
    "add_experience",
    "search",
    "list_items",
    "get_item",
    "delete_item",
    "list_documents",
    "get_document",
    "delete_document",
    "health",
}

EXPECTED_EXCEPTION_CLASSES = {
    "KnowledgeError",
    "KnowledgeValidationError",
    "KnowledgeParseError",
    "KnowledgeUnsupportedMediaError",
    "KnowledgeStoreError",
    "KnowledgeASRUnavailableError",
    "KnowledgeFFmpegUnavailableError",
}

EXPECTED_CONFIG_KEY_COUNT = 39

EXPECTED_MOCK_METHODS = {
    "add_document",
    "add_experience",
    "search",
    "list_items",
    "get_item",
    "delete_item",
    "list_documents",
    "get_document",
    "delete_document",
    "health",
}

EXPECTED_MOCK_ASYNC_METHODS = {
    "add_document",
    "add_experience",
    "search",
    "delete_item",
    "delete_document",
}


# --------------------------------------------------------------------------- #
# 公共加载辅助
# --------------------------------------------------------------------------- #


def _load_json(path: Path) -> dict:
    """加载 JSON 文件。"""
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _load_text(path: Path) -> str:
    """加载文本文件。"""
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def _parse_stub() -> ast.Module:
    """用 AST 解析 .pyi 存根（不执行、不导入）。"""
    return ast.parse(_load_text(_STUB_FILE))


def _class_by_name(module: ast.Module, name: str) -> ast.ClassDef:
    """按名字取顶层类节点。"""
    for node in module.body:
        if isinstance(node, ast.ClassDef) and node.name == name:
            return node
    raise AssertionError("顶层未找到类: {0}".format(name))


def _method_params(node: ast.AST) -> tuple:
    """提取函数参数名（不含 self）。"""
    names = []
    for arg in list(node.args.posonlyargs) + list(node.args.args) + list(node.args.kwonlyargs):
        if arg.arg != "self":
            names.append(arg.arg)
    return tuple(names)


def _load_mock_module():
    """按文件路径加载预生成 Mock（不修改 sys.path，不导入 server 包）。"""
    spec = importlib.util.spec_from_file_location("mock_knowledge_service", _MOCK_FILE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --------------------------------------------------------------------------- #
# 1. 数据契约
# --------------------------------------------------------------------------- #


def test_schema_is_valid_draft7():
    """knowledge.schema.json 可解析且通过 Draft-07 meta-schema 校验。"""
    assert _SCHEMA_FILE.is_file()
    schema = _load_json(_SCHEMA_FILE)
    assert schema["$schema"] == "http://json-schema.org/draft-07/schema#"
    assert schema["version"] == "1.0.0"
    assert schema["type"] == "object"
    assert "cxo.local" in schema["$id"]
    jsonschema.Draft7Validator.check_schema(schema)


def test_schema_has_entity_definitions():
    """schema 含三类实体 definitions（另含 parse_status / item_type / error_codes）。"""
    schema = _load_json(_SCHEMA_FILE)
    definitions = set(schema["definitions"].keys())
    assert EXPECTED_ENTITIES.issubset(definitions)
    assert {"parse_status", "item_type", "error_codes"}.issubset(definitions)


def test_schema_enum_values():
    """parse_status / item_type 枚举值与冻结口径一致。"""
    schema = _load_json(_SCHEMA_FILE)
    assert schema["definitions"]["parse_status"]["enum"] == EXPECTED_PARSE_STATUS
    assert schema["definitions"]["item_type"]["enum"] == EXPECTED_ITEM_TYPE


def test_schema_error_codes_eight_codes():
    """definitions.error_codes 恰含 8 个错误码，且每个码有非空描述。"""
    schema = _load_json(_SCHEMA_FILE)
    error_codes = schema["definitions"]["error_codes"]["properties"]
    assert set(error_codes.keys()) == EXPECTED_ERROR_CODES
    for code, spec in error_codes.items():
        assert spec["type"] == "string", code
        assert spec.get("description"), code


def test_schema_entities_validate():
    """三类实体最小合法样例可各自通过顶层 oneOf 校验。"""
    schema = _load_json(_SCHEMA_FILE)
    validator = jsonschema.Draft7Validator(schema)

    document = {
        "document_id": "doc-001",
        "agent_id": "default",
        "filename": "spec.pdf",
        "mime": "application/pdf",
        "size_bytes": 1024,
        "sha256": "a" * 64,
        "parse_status": "parsed",
        "created_at": "2026-11-21T00:00:00+00:00",
    }
    item = {
        "item_id": "item-001",
        "agent_id": "default",
        "item_type": "experience",
        "content": "可复用结论：先冻结契约再并行开发。",
        "fingerprint": "b" * 32,
        "created_at": "2026-11-21T00:00:00+00:00",
    }
    hit = dict(item)
    hit["item_id"] = "item-002"
    hit["score"] = 0.87

    for sample in (document, item, hit):
        errors = sorted(validator.iter_errors(sample), key=lambda e: e.path)
        assert errors == [], sample

    # 各实体单独通过 definitions 校验（包一层带 definitions 的根，保证 $ref 可解析）
    for entity, sample in (
        ("knowledge_document", document),
        ("knowledge_item", item),
        ("knowledge_search_hit", hit),
    ):
        wrapped = {"definitions": schema["definitions"], "$ref": "#/definitions/{0}".format(entity)}
        assert list(jsonschema.Draft7Validator(wrapped).iter_errors(sample)) == [], entity


def test_schema_rejects_invalid_samples():
    """非法样例被拒绝：缺必填字段 / parse_status 非法枚举 / 多出未知字段。"""
    schema = _load_json(_SCHEMA_FILE)
    validator = jsonschema.Draft7Validator(schema)

    missing_required = {
        "document_id": "doc-bad",
        "agent_id": "default",
    }
    assert list(validator.iter_errors(missing_required)) != []

    bad_enum = {
        "document_id": "doc-bad",
        "agent_id": "default",
        "filename": "bad.txt",
        "mime": "text/plain",
        "size_bytes": 1,
        "sha256": "c" * 64,
        "parse_status": "unknown",
        "created_at": "2026-11-21T00:00:00+00:00",
    }
    assert list(validator.iter_errors(bad_enum)) != []

    extra_field = {
        "item_id": "item-bad",
        "agent_id": "default",
        "item_type": "experience",
        "content": "x",
        "fingerprint": "d" * 32,
        "created_at": "2026-11-21T00:00:00+00:00",
        "unexpected_field": 1,
    }
    assert list(validator.iter_errors(extra_field)) != []


# --------------------------------------------------------------------------- #
# 2. 接口契约（.pyi）
# --------------------------------------------------------------------------- #


def test_stub_parsable_and_manager_has_eleven_signatures():
    """存根可 ast.parse；KnowledgeManager 恰 11 个类签名（含 __init__）。"""
    assert _STUB_FILE.is_file()
    module = _parse_stub()
    manager = _class_by_name(module, "KnowledgeManager")
    functions = [n for n in manager.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    assert len(functions) == 11
    assert {n.name for n in functions} == EXPECTED_MANAGER_METHODS


def test_stub_manager_async_marks():
    """异步方法集合与冻结口径一致。"""
    module = _parse_stub()
    manager = _class_by_name(module, "KnowledgeManager")
    async_methods = {
        n.name
        for n in manager.body
        if isinstance(n, ast.AsyncFunctionDef)
    }
    assert async_methods == {"add_document", "add_experience", "search", "delete_item", "delete_document"}
    assert not any(isinstance(n, ast.AsyncFunctionDef) and n.name in {"list_items", "health"} for n in manager.body)


def test_stub_module_level_parse_function():
    """模块级 parse 存在，参数与返回前向引用 "ParseResult" 符合冻结口径。"""
    module = _parse_stub()
    parse_nodes = [
        n for n in module.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == "parse"
    ]
    assert len(parse_nodes) == 1
    parse_node = parse_nodes[0]
    assert isinstance(parse_node, ast.FunctionDef)
    assert _method_params(parse_node) == ("source_path", "filename", "mime", "config")
    assert isinstance(parse_node.returns, ast.Constant)
    assert parse_node.returns.value == "ParseResult"


def test_stub_exception_classes_have_no_methods():
    """7 个异常类存在，且类体只有 `...`（无方法）。"""
    module = _parse_stub()
    class_names = {n.name for n in module.body if isinstance(n, ast.ClassDef)}
    assert EXPECTED_EXCEPTION_CLASSES.issubset(class_names)
    for name in EXPECTED_EXCEPTION_CLASSES:
        node = _class_by_name(module, name)
        assert not any(
            isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) for stmt in node.body
        ), name
        assert len(node.body) == 1, name
        assert isinstance(node.body[0], ast.Expr), name
        assert isinstance(node.body[0].value, ast.Constant), name
        assert node.body[0].value.value is Ellipsis, name


# --------------------------------------------------------------------------- #
# 3. 配置契约
# --------------------------------------------------------------------------- #


def test_config_properties_count_and_defaults():
    """配置契约 39 个 properties，每个含 default。"""
    assert _CONFIG_FILE.is_file()
    config = _load_json(_CONFIG_FILE)
    properties = config["properties"]
    assert len(properties) == EXPECTED_CONFIG_KEY_COUNT
    for key, spec in properties.items():
        assert "default" in spec, "缺少 default: {0}".format(key)


def test_config_additional_properties_false_and_prefix():
    """配置契约禁止未知键；collection_prefix 默认 CXOKnowledge。"""
    config = _load_json(_CONFIG_FILE)
    assert config["additionalProperties"] is False
    assert config["properties"]["collection_prefix"]["default"] == "CXOKnowledge"
    assert config["properties"]["db_dir"]["default"] == "data"
    assert config["properties"]["files_dir"]["default"] == "data/knowledge_files"
    jsonschema.Draft7Validator.check_schema(config)


# --------------------------------------------------------------------------- #
# 4. 预生成 Mock
# --------------------------------------------------------------------------- #


def test_mock_class_and_public_methods():
    """MockKnowledgeService 可导入，10 个公开方法存在且 async 标记正确。"""
    assert _MOCK_FILE.is_file()
    module = _load_mock_module()
    mock_class = getattr(module, "MockKnowledgeService")

    public_methods = {
        name
        for name, _ in inspect.getmembers(mock_class, predicate=inspect.isfunction)
        if not name.startswith("_")
    }
    assert public_methods == EXPECTED_MOCK_METHODS

    for name in EXPECTED_MOCK_METHODS:
        attr = getattr(mock_class, name)
        assert inspect.iscoroutinefunction(attr) is (name in EXPECTED_MOCK_ASYNC_METHODS), name


def test_mock_does_not_import_server_or_jsonschema():
    """Mock 不导入 server 实现、不依赖 jsonschema（保持替身自包含）。"""
    module = ast.parse(_load_text(_MOCK_FILE))
    imported = set()
    for node in ast.walk(module):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported.add(node.module.split(".")[0])
    assert "server" not in imported
    assert "jsonschema" not in imported


# --------------------------------------------------------------------------- #
# 5. 契约变更日志与存根索引
# --------------------------------------------------------------------------- #


def test_changelog_has_1_16_0_entry():
    """CHANGELOG 含 [1.16.0] 条目且引用 knowledge.schema.json。"""
    text = _load_text(_CHANGELOG_FILE)
    assert "## [1.16.0] - 2026-11-21" in text
    assert "knowledge.schema.json" in text


def test_stub_index_lists_knowledge_service():
    """STUB_INDEX 已登记 knowledge_service.pyi 且状态为契约冻结。"""
    text = _load_text(_STUB_INDEX_FILE)
    assert "knowledge_service.pyi" in text
    assert "sync-cxhms-knowledge-base" in text


# --------------------------------------------------------------------------- #
# 6. 命名口径回归（禁止 CXHMS / backend 残留）
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "path",
    [_SCHEMA_FILE, _STUB_FILE, _CONFIG_FILE, _MOCK_FILE],
)
def test_no_source_project_residue(path: Path):
    """4 个新增契约文件不得残留源项目口径（CXHMS / backend. / cxhms.local）。"""
    text = _load_text(path)
    assert "CXHMS" not in text, path.name
    assert "backend." not in text, path.name
    assert "cxhms.local" not in text, path.name
    assert '"knowledge.json"' not in text, path.name
