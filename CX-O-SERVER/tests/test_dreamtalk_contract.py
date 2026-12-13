"""DreamTalk 三层契约测试套件（CX-O 口径）。

对应 rules-3 §五（契约可验证性：数据契约 / 接口契约 / 配置契约 / 预生成 Mock
+ 契约变更日志）。本测试纯契约校验，**不导入 server 业务实现**（仅读取文件、
AST 并按路径加载 Mock）。

运行方式（在 c:/CX-O/CX-O-SERVER 下）：
    python -m pytest tests/test_dreamtalk_contract.py -q
    python tests/test_dreamtalk_contract.py --full   # 实现就位后校验签名与异常映射

覆盖断言：
1. dreamtalk.schema.json：可 json.load、Draft-07 meta-schema 合法、$id 精确匹配、
   三实体 definitions 与 required 完整、mode / status / speaker 三枚举、
   emotion_residue 二字段必填、8 个 DREAMTALK_* 错误码齐全。
2. dreamtalk_service.pyi：ast.parse 可解析；CONTRACT_VERSION == "1.0"；
   DreamTalkService 9 个公开方法（仅 get_status 同步）；6 个端口协议；6 个异常类
   且 status_code 与契约映射一致。
3. dreamtalk_config.json：17 个 properties、每个含 type 与 default、
   additionalProperties is False、model / db_filename 默认值正确。
4. mock_dreamtalk_service.py：MockDreamTalkService 9 个公开方法且与 .pyi 同名；
   三种模式样例均通过数据契约校验；dreamless 的 turns 为空且 status == "ended"。
5. CHANGELOG.md 含 [1.17.0]；STUB_INDEX.md 登记 dreamtalk_service.pyi 并注明旧
   dream.pyi 已停止被 API 消费。
6. 4 个新增契约文件无 CX-D / 上游包名 / 相对路径残留。

约束：public/ 受保护，本测试只读不写；不要求任何真实 LLM / SQLite / 网络。
"""

import argparse
import ast
import asyncio
import importlib.util
import inspect
import json
import re
import sys

import jsonschema
import pytest

from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SERVER_ROOT = _REPO_ROOT / "CX-O-SERVER"
_PUBLIC_DIR = _REPO_ROOT / "public"

_SCHEMA_FILE = _PUBLIC_DIR / "schema" / "dreamtalk.schema.json"
_STUB_FILE = _PUBLIC_DIR / "interface_stub" / "dreamtalk_service.pyi"
_CONFIG_FILE = _PUBLIC_DIR / "config_template" / "dreamtalk_config.json"
_MOCK_FILE = _PUBLIC_DIR / "pre_generated_mock" / "mock_dreamtalk_service.py"
_CHANGELOG_FILE = _PUBLIC_DIR / "schema" / "CHANGELOG.md"
_STUB_INDEX_FILE = _PUBLIC_DIR / "interface_stub" / "STUB_INDEX.md"

_IMPLEMENTATION_DIR = _SERVER_ROOT / "server" / "autonomy" / "dreamtalk"


# --------------------------------------------------------------------------- #
# 冻结口径
# --------------------------------------------------------------------------- #

EXPECTED_SCHEMA_ID = "https://cxo.local/schema/dreamtalk.schema.json"

EXPECTED_MODES = ["memory", "wild", "dreamless"]
EXPECTED_STATUSES = ["active", "ended"]
EXPECTED_SPEAKERS = ["director", "dreamer", "awakened"]

EXPECTED_ENTITIES = {"dreamtalk_session", "dreamtalk_turn", "dreamtalk_recall"}

EXPECTED_ENTITY_REQUIRED = {
    "dreamtalk_session": {
        "id",
        "agent_id",
        "created_at",
        "mode",
        "mode_reason",
        "status",
    },
    "dreamtalk_turn": {"id", "session_id", "seq", "speaker", "content", "created_at"},
    "dreamtalk_recall": {
        "session_id",
        "created_at",
        "mode",
        "title",
        "summary",
        "emotion_residue",
    },
}

EXPECTED_ERROR_CODES = {
    "DREAMTALK_SESSION_NOT_FOUND",
    "DREAMTALK_SESSION_ENDED",
    "DREAMTALK_NO_MEMORY_MATERIAL",
    "DREAMTALK_INVALID_MODE",
    "DREAMTALK_STORE_ERROR",
    "DREAMTALK_VALIDATION_ERROR",
    "DREAMTALK_SERVICE_UNAVAILABLE",
    "DREAMTALK_LLM_UNAVAILABLE",
}

EXPECTED_SERVICE_METHODS = {
    "start_session",
    "interject",
    "advance",
    "wake",
    "get_session",
    "list_sessions",
    "get_recall",
    "list_recalls",
    "get_status",
}

EXPECTED_SYNC_SERVICE_METHODS = {"get_status"}

EXPECTED_PROTOCOLS = {
    "LLMClient",
    "MemorySource",
    "SessionStore",
    "RandomSource",
    "Clock",
    "EventSink",
}

EXPECTED_EXCEPTION_STATUS = {
    "DreamTalkError": 400,
    "SessionNotFound": 404,
    "SessionEnded": 409,
    "NoMemoryMaterial": 422,
    "InvalidMode": 422,
    "StoreError": 500,
}

EXPECTED_CONFIG_DEFAULTS = {
    "enabled": True,
    "model": "dream",
    "dreamer_model": "",
    "director_model": "",
    "max_rounds": 8,
    "context_turns": 16,
    "mode_weights": "memory=0.5,wild=0.3,dreamless=0.2",
    "director_temperature": 0.85,
    "dreamer_temperature": 0.9,
    "wild_director_temperature": 1.0,
    "wild_dreamer_temperature": 1.1,
    "db_dir": "data",
    "db_filename": "dreamtalk.db",
    "recall_limit": 20,
    "summary_title_max_chars": 12,
    "summary_max_chars": 120,
    # T7b 章节拐点子节（嵌套对象，默认关闭）
    "chapters": {
        "enabled": False,
        "turns_per_chapter": 4,
        "plot_markers": ["忽然", "突然", "猛然", "转身", "坠落", "醒来", "推开门"],
        "emotion_threshold": 0.45,
    },
}

EXPECTED_MOCK_METHODS = EXPECTED_SERVICE_METHODS

EXPECTED_MOCK_ASYNC_METHODS = EXPECTED_SERVICE_METHODS - EXPECTED_SYNC_SERVICE_METHODS

# 上游包名残留（绝对导入形态）；不含文件名 dreamtalk.db / dreamtalk.schema.json。
FORBIDDEN_PACKAGE_PATHS = (
    "dreamtalk.core",
    "dreamtalk.service",
    "dreamtalk.adapters",
    "dreamtalk.ports",
    "dreamtalk.api",
)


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
    spec = importlib.util.spec_from_file_location("mock_dreamtalk_service", _MOCK_FILE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _validate_entity(schema: dict, entity: str, sample: dict) -> None:
    """按 definitions 校验单个实体样例（包一层带 definitions 的根，保证 $ref 可解析）。"""
    wrapped = {
        "definitions": schema["definitions"],
        "$ref": "#/definitions/{0}".format(entity),
    }
    errors = list(jsonschema.Draft7Validator(wrapped).iter_errors(sample))
    assert errors == [], "{0}: {1}".format(entity, errors)


# --------------------------------------------------------------------------- #
# 1. 数据契约
# --------------------------------------------------------------------------- #


def test_schema_is_valid_draft7():
    """dreamtalk.schema.json 可解析、Draft-07 meta-schema 合法、$id 精确匹配。"""
    assert _SCHEMA_FILE.is_file()
    schema = _load_json(_SCHEMA_FILE)
    assert schema["$schema"] == "http://json-schema.org/draft-07/schema#"
    assert schema["$id"] == EXPECTED_SCHEMA_ID
    assert schema["version"] == "1.0.0"
    assert schema["type"] == "object"
    jsonschema.Draft7Validator.check_schema(schema)


def test_schema_entity_definitions_and_enums():
    """三实体 definitions 齐全，mode / status / speaker 枚举与冻结口径一致。"""
    schema = _load_json(_SCHEMA_FILE)
    definitions = schema["definitions"]
    assert EXPECTED_ENTITIES.issubset(set(definitions.keys()))
    assert definitions["mode"]["enum"] == EXPECTED_MODES
    assert definitions["status"]["enum"] == EXPECTED_STATUSES
    assert definitions["speaker"]["enum"] == EXPECTED_SPEAKERS


def test_schema_entity_required_fields():
    """三实体 required 覆盖关键字段，且字段均带 description。"""
    schema = _load_json(_SCHEMA_FILE)
    for entity, expected in EXPECTED_ENTITY_REQUIRED.items():
        node = schema["definitions"][entity]
        assert node["additionalProperties"] is False, entity
        assert expected.issubset(set(node["required"])), entity
        for field in expected:
            assert node["properties"][field].get("description"), "{0}.{1}".format(entity, field)


def test_schema_emotion_residue():
    """emotion_residue 二字段必填、区间正确、禁止未知字段。"""
    schema = _load_json(_SCHEMA_FILE)
    residue = schema["definitions"]["emotion_residue"]
    assert residue["additionalProperties"] is False
    assert set(residue["required"]) == {"valence", "arousal"}
    assert residue["properties"]["valence"]["minimum"] == -1
    assert residue["properties"]["valence"]["maximum"] == 1
    assert residue["properties"]["arousal"]["minimum"] == 0
    assert residue["properties"]["arousal"]["maximum"] == 1


def test_schema_error_codes_eight_codes():
    """definitions.error_codes 恰含 8 个 DREAMTALK_* 错误码且均有描述。"""
    schema = _load_json(_SCHEMA_FILE)
    error_codes = schema["definitions"]["error_codes"]["properties"]
    assert set(error_codes.keys()) == EXPECTED_ERROR_CODES
    for code, spec in error_codes.items():
        assert spec["type"] == "string", code
        assert spec.get("description"), code


def test_schema_rejects_invalid_samples():
    """非法样例被拒绝：缺必填 / 非法枚举 / 未知字段。"""
    schema = _load_json(_SCHEMA_FILE)
    validator = jsonschema.Draft7Validator(schema)

    assert list(validator.iter_errors({"id": "s-1", "agent_id": "default"})) != []

    bad_mode = {
        "id": "s-2",
        "agent_id": "default",
        "created_at": "2026-11-22T00:00:00+00:00",
        "mode": "lucid",
        "mode_reason": "x",
        "status": "active",
    }
    assert list(validator.iter_errors(bad_mode)) != []

    extra_field = {
        "session_id": "s-3",
        "created_at": "2026-11-22T00:00:00+00:00",
        "mode": "wild",
        "title": "无名之梦",
        "summary": "梦醒了。",
        "emotion_residue": {"valence": 0.0, "arousal": 0.0},
        "unexpected_field": 1,
    }
    assert list(validator.iter_errors(extra_field)) != []


# --------------------------------------------------------------------------- #
# 2. 接口契约（.pyi）
# --------------------------------------------------------------------------- #


def test_stub_parsable_and_contract_version():
    """存根可 ast.parse；CONTRACT_VERSION == "1.0"。"""
    assert _STUB_FILE.is_file()
    module = _parse_stub()
    versions = [
        node
        for node in module.body
        if isinstance(node, ast.AnnAssign)
        and isinstance(node.target, ast.Name)
        and node.target.id == "CONTRACT_VERSION"
    ]
    assert len(versions) == 1
    assert versions[0].annotation.id == "str"
    assert versions[0].value.value == "1.0"


def test_stub_service_methods():
    """DreamTalkService 恰 9 个方法，仅 get_status 为同步。"""
    module = _parse_stub()
    service = _class_by_name(module, "DreamTalkService")
    methods = [n for n in service.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    assert {n.name for n in methods} == EXPECTED_SERVICE_METHODS
    async_methods = {n.name for n in methods if isinstance(n, ast.AsyncFunctionDef)}
    assert async_methods == EXPECTED_MOCK_ASYNC_METHODS
    assert isinstance(_class_by_name(module, "DreamTalkService"), ast.ClassDef)


def test_stub_service_param_names():
    """关键方法参数名与冻结口径一致（agent_id / mode / session_id / content / limit）。"""
    module = _parse_stub()
    service = _class_by_name(module, "DreamTalkService")
    by_name = {
        n.name: n
        for n in service.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    assert _method_params(by_name["start_session"]) == ("agent_id", "mode")
    assert _method_params(by_name["interject"]) == ("session_id", "content")
    assert _method_params(by_name["advance"]) == ("session_id",)
    assert _method_params(by_name["wake"]) == ("session_id",)
    assert _method_params(by_name["get_session"]) == ("session_id",)
    assert _method_params(by_name["list_sessions"]) == ("agent_id", "limit")
    assert _method_params(by_name["get_recall"]) == ("session_id",)
    assert _method_params(by_name["list_recalls"]) == ("agent_id", "limit")
    assert _method_params(by_name["get_status"]) == ()


def test_stub_protocols():
    """6 个端口协议存在，且关键方法签名正确。"""
    module = _parse_stub()
    class_names = {n.name for n in module.body if isinstance(n, ast.ClassDef)}
    assert EXPECTED_PROTOCOLS.issubset(class_names)

    llm = _class_by_name(module, "LLMClient")
    chat = [n for n in llm.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "chat"]
    assert len(chat) == 1
    assert _method_params(chat[0]) == ("messages", "temperature")

    memory = _class_by_name(module, "MemorySource")
    collect = [n for n in memory.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "collect"]
    assert len(collect) == 1
    assert _method_params(collect[0]) == ("agent_id",)

    store = _class_by_name(module, "SessionStore")
    store_methods = {
        n.name
        for n in store.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    assert store_methods == {
        "create_session",
        "get_session",
        "list_sessions",
        "append_turn",
        "get_turns",
        "end_session",
        "update_summary",
        "last_mode",
    }

    events = _class_by_name(module, "EventSink")
    emit = [n for n in events.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "emit"]
    assert len(emit) == 1
    assert _method_params(emit[0]) == ("event_type", "data")


def test_stub_exception_status_codes():
    """6 个异常类存在，status_code 与契约映射一致，且继承链正确。"""
    module = _parse_stub()
    class_names = {n.name for n in module.body if isinstance(n, ast.ClassDef)}
    assert set(EXPECTED_EXCEPTION_STATUS).issubset(class_names)

    for name, status_code in EXPECTED_EXCEPTION_STATUS.items():
        node = _class_by_name(module, name)
        assigned = {}
        for stmt in node.body:
            if (
                isinstance(stmt, ast.AnnAssign)
                and isinstance(stmt.target, ast.Name)
                and stmt.target.id == "status_code"
            ):
                assigned[stmt.target.id] = stmt.value.value
        assert assigned.get("status_code") == status_code, name

    assert _class_by_name(module, "DreamTalkError").bases[0].id == "Exception"
    for name in ("SessionNotFound", "SessionEnded", "NoMemoryMaterial", "InvalidMode", "StoreError"):
        assert _class_by_name(module, name).bases[0].id == "DreamTalkError", name


def test_stub_does_not_import_implementation():
    """存根只导入类型工具，不导入 server / 上游实现包。"""
    module = _parse_stub()
    imported = set()
    for node in ast.walk(module):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported.add(node.module.split(".")[0])
    assert imported <= {"datetime", "typing"}, imported


# --------------------------------------------------------------------------- #
# 3. 配置契约
# --------------------------------------------------------------------------- #


def test_config_keys_and_defaults():
    """配置契约 17 个键，每键含 type 与 default，默认值与冻结口径一致。"""
    assert _CONFIG_FILE.is_file()
    config = _load_json(_CONFIG_FILE)
    properties = config["properties"]
    assert len(properties) == len(EXPECTED_CONFIG_DEFAULTS)
    assert set(properties.keys()) == set(EXPECTED_CONFIG_DEFAULTS.keys())
    for key, spec in properties.items():
        assert "type" in spec, "缺少 type: {0}".format(key)
        assert "default" in spec, "缺少 default: {0}".format(key)
        assert spec["default"] == EXPECTED_CONFIG_DEFAULTS[key], key


def test_config_additional_properties_false_and_validation():
    """配置契约禁止未知键、自校验通过、全默认值样例可校验。"""
    config = _load_json(_CONFIG_FILE)
    assert config["additionalProperties"] is False
    assert config["properties"]["model"]["default"] == "dream"
    assert config["properties"]["db_filename"]["default"] == "dreamtalk.db"
    jsonschema.Draft7Validator.check_schema(config)

    defaults = {key: spec["default"] for key, spec in config["properties"].items()}
    assert list(jsonschema.Draft7Validator(config).iter_errors(defaults)) == []


# --------------------------------------------------------------------------- #
# 4. 预生成 Mock
# --------------------------------------------------------------------------- #


def test_mock_class_and_public_methods():
    """MockDreamTalkService 可导入，9 个公开方法与 .pyi 同名且 async 标记正确。"""
    assert _MOCK_FILE.is_file()
    module = _load_mock_module()
    mock_class = getattr(module, "MockDreamTalkService")

    public_methods = {
        name
        for name, _ in inspect.getmembers(mock_class, predicate=inspect.isfunction)
        if not name.startswith("_")
    }
    assert public_methods == EXPECTED_MOCK_METHODS

    for name in EXPECTED_MOCK_METHODS:
        attr = getattr(mock_class, name)
        assert inspect.iscoroutinefunction(attr) is (name in EXPECTED_MOCK_ASYNC_METHODS), name

    stub_methods = _collect_stub_service_methods()
    for name in EXPECTED_MOCK_METHODS:
        mock_params = tuple(
            p.name
            for p in inspect.signature(getattr(mock_class, name)).parameters.values()
            if p.name != "self"
        )
        stub_params, _ = stub_methods[name]
        assert mock_params[: len(stub_params)] == stub_params, name


def test_mock_does_not_import_server_or_upstream():
    """Mock 不导入 server / 上游实现包，保持替身自包含。"""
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
    assert "dreamtalk" not in imported


def test_mock_samples_conform_to_schema():
    """三种模式样例均通过数据契约校验，且 dreamless 无回合、已结束。"""
    schema = _load_json(_SCHEMA_FILE)
    mock_class = getattr(_load_mock_module(), "MockDreamTalkService")

    for mode in ("memory", "wild", "dreamless"):
        service = mock_class()
        view = asyncio.run(service.start_session("default", mode))
        assert set(view.keys()) == {"session", "turns"} or "recall" in view
        _validate_entity(schema, "dreamtalk_session", view["session"])
        assert view["session"]["mode"] == mode
        assert view["session"]["agent_id"] == "default"
        for turn in view["turns"]:
            _validate_entity(schema, "dreamtalk_turn", turn)

        if mode == "dreamless":
            assert view["turns"] == []
            assert view["session"]["status"] == "ended"
            assert view["session"]["summary"]
            assert view["session"]["ended_at"]
            _validate_entity(schema, "dreamtalk_recall", view["recall"])
        else:
            assert view["session"]["status"] == "active"
            assert [t["speaker"] for t in view["turns"]] == ["director", "dreamer"]
            assert [t["seq"] for t in view["turns"]] == [1, 2]


def test_mock_interject_and_wake_flow():
    """插话顺序 awakened → director → dreamer；醒来摘要长度与形状合规。"""
    schema = _load_json(_SCHEMA_FILE)
    mock_class = getattr(_load_mock_module(), "MockDreamTalkService")
    service = mock_class()

    view = asyncio.run(service.start_session("default", "memory"))
    session_id = view["session"]["id"]

    view = asyncio.run(service.interject(session_id, "我伸手推开那扇门"))
    speakers = [t["speaker"] for t in view["turns"]]
    assert speakers[-3:] == ["awakened", "director", "dreamer"]
    assert [t["seq"] for t in view["turns"]] == list(range(1, len(view["turns"]) + 1))

    view = asyncio.run(service.wake(session_id))
    assert view["session"]["status"] == "ended"
    recall = view["recall"]
    _validate_entity(schema, "dreamtalk_recall", recall)
    assert len(recall["title"]) <= 12
    assert len(recall["summary"]) <= 120

    status = service.get_status()
    assert status["contract_version"] == "1.0"
    assert status["mock"] is True


# --------------------------------------------------------------------------- #
# 5. 契约变更日志与存根索引
# --------------------------------------------------------------------------- #


def test_changelog_has_1_17_0_entry():
    """CHANGELOG 含 [1.17.0] 条目且引用 dreamtalk.schema.json。"""
    text = _load_text(_CHANGELOG_FILE)
    assert "## [1.17.0] - 2026-11-22" in text
    assert "dreamtalk.schema.json" in text
    assert "dreamtalk_service.pyi" in text


def test_stub_index_lists_dreamtalk_service():
    """STUB_INDEX 已登记 dreamtalk_service.pyi 并注明旧 dream.pyi 停止被 API 消费。"""
    text = _load_text(_STUB_INDEX_FILE)
    assert "dreamtalk_service.pyi" in text
    assert "sync-cxd-dreamtalk" in text
    assert "dream.pyi" in text
    assert "停止被 API 消费" in text


# --------------------------------------------------------------------------- #
# 6. 命名口径回归
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "path",
    [_SCHEMA_FILE, _STUB_FILE, _CONFIG_FILE, _MOCK_FILE],
)
def test_no_source_project_residue(path: Path):
    """4 个新增契约文件不得残留 CX-D / 上游包名 / Windows 相对路径。"""
    text = _load_text(path)
    assert "CX-D" not in text, path.name
    for package_path in FORBIDDEN_PACKAGE_PATHS:
        assert package_path not in text, "{0}: {1}".format(path.name, package_path)
    assert "from dreamtalk" not in text, path.name
    assert "import dreamtalk" not in text, path.name
    assert not re.search(r"\.\.[/\\]", text), path.name


# --------------------------------------------------------------------------- #
# 7. --full：实现签名与异常映射校验（实现未就位时明确 SKIP）
# --------------------------------------------------------------------------- #


def _collect_stub_service_methods() -> dict:
    """从 .pyi 提取 DreamTalkService 方法名 → (参数名元组, 是否 async)。"""
    service = _class_by_name(_parse_stub(), "DreamTalkService")
    result = {}
    for node in service.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            result[node.name] = (
                _method_params(node),
                isinstance(node, ast.AsyncFunctionDef),
            )
    return result


def run_full_check() -> int:
    """校验真实实现签名与异常映射；实现目录不存在时打印 SKIP 并返回 2。"""
    if not _IMPLEMENTATION_DIR.is_dir():
        print("FULL: SKIP (implementation not ready)")
        return 2

    print("FULL: implementation found at {0}".format(_IMPLEMENTATION_DIR))
    if str(_SERVER_ROOT) not in sys.path:
        sys.path.insert(0, str(_SERVER_ROOT))

    try:
        import importlib

        service_module = importlib.import_module("server.autonomy.dreamtalk.service")
        errors_module = importlib.import_module("server.autonomy.dreamtalk.core.errors")
        models_module = importlib.import_module("server.autonomy.dreamtalk.core.models")
    except Exception as exc:  # noqa: BLE001 - 导入失败是真实失败，不是 SKIP
        print("FULL: FAIL (implementation import error: {0})".format(exc))
        return 1

    failures = []

    version = getattr(models_module, "CONTRACT_VERSION", None)
    if version != "1.0":
        failures.append("models.CONTRACT_VERSION != '1.0' (got {0!r})".format(version))
    else:
        print("FULL: CONTRACT_VERSION OK (1.0)")

    impl_class = getattr(service_module, "DreamTalkService", None)
    if impl_class is None:
        failures.append("service.DreamTalkService 不存在")
    else:
        stub_methods = _collect_stub_service_methods()
        for name, (stub_params, stub_async) in sorted(stub_methods.items()):
            func = getattr(impl_class, name, None)
            if func is None:
                failures.append("缺少方法: {0}".format(name))
                continue
            impl_params = tuple(
                p.name
                for p in inspect.signature(func).parameters.values()
                if p.name != "self"
            )
            if impl_params[: len(stub_params)] != stub_params:
                failures.append(
                    "{0} 参数不匹配: stub={1} impl={2}".format(name, stub_params, impl_params)
                )
            if inspect.iscoroutinefunction(func) is not stub_async:
                failures.append(
                    "{0} async 标记不匹配: stub={1}".format(name, stub_async)
                )
        if not failures:
            print("FULL: DreamTalkService signature OK ({0} methods)".format(len(stub_methods)))

    for name, expected_status in EXPECTED_EXCEPTION_STATUS.items():
        exc_class = getattr(errors_module, name, None)
        if exc_class is None:
            failures.append("缺少异常类: {0}".format(name))
            continue
        actual_status = getattr(exc_class, "status_code", None)
        if actual_status != expected_status:
            failures.append(
                "{0}.status_code 不匹配: expected={1} actual={2}".format(
                    name, expected_status, actual_status
                )
            )
    if not any("异常" in item or "status_code" in item for item in failures):
        print("FULL: errors mapping OK ({0} classes)".format(len(EXPECTED_EXCEPTION_STATUS)))

    if failures:
        for item in failures:
            print("FULL: FAIL - {0}".format(item))
        return 1

    print("FULL: PASS")
    return 0


def main(argv=None) -> int:
    """脚本入口：--full 走实现校验，否则跑 pytest 静态面。"""
    parser = argparse.ArgumentParser(description="DreamTalk 契约测试")
    parser.add_argument("--full", action="store_true", help="额外交验真实实现签名与异常映射")
    args = parser.parse_args(argv)
    if args.full:
        return run_full_check()
    return int(pytest.main([__file__, "-q"]))


if __name__ == "__main__":
    sys.exit(main())
