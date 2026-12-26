"""弹幕防火墙三层契约自检测试（Task 7A 补齐项）。

校验 `public/` 下本轮新增的 4 份契约（spec `harden-danmaku-firewall-honeybadger` Task 7A）：
- `schema/firewall_decision.schema.json`（@version 1.1.0）：`moderationDecision` +
  `danmaku` / `danmaku_removed` / `danmaku_bite` / `firewall_stats` 四帧；
  合法样例通过、缺必填/枚举越界被拒；
- `schema/firewall_limits.schema.json`（@version 1.0.0）：`limits.firewall` 与
  `meeting.danmaku_source` 两节，默认值与 `server/config.py` 的 Pydantic 模型逐键一致；
- `config_template/firewall_v3.schema.json`（@version 1.0.0）：四段默认值与
  `server/services/firewall_v3.py::normalize_v3_config({})` 逐键一致、键集合零差异；
- `interface_stub/firewall.pyi`（@version 1.0.0）：存在、可被 ast 解析、声明关键
  端点方法与异常契约。

运行：python -m pytest tests/test_contracts_firewall.py -q
"""
import ast
import json
import re
from pathlib import Path

import pytest
from jsonschema import Draft7Validator, ValidationError

from server.config import DanmakuSourceConfig, FirewallLimitsConfig
from server.services.firewall_v3 import normalize_v3_config

# 契约目录（public/ 公共契约区）：c:\CX-O\public\
PUBLIC_DIR = Path(__file__).resolve().parents[2] / "public"

DECISION_SCHEMA = "schema/firewall_decision.schema.json"
LIMITS_SCHEMA = "schema/firewall_limits.schema.json"
V3_CONFIG_SCHEMA = "config_template/firewall_v3.schema.json"
STUB = "interface_stub/firewall.pyi"


def _load(rel: str) -> dict:
    path = PUBLIC_DIR / rel
    assert path.exists(), f"契约文件缺失: {path}"
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


# --------------------------------------------------------------------------- #
# 合法 / 非法样例
# --------------------------------------------------------------------------- #
VALID_DANMAKU_FRAME = {
    "type": "danmaku",
    "data": {
        "type": "danmaku",
        "user": {"uid": "1001", "username": "观众A"},
        "content": "你好呀 [微笑]",
        "timestamp": 1735000000000,
        "markers": [{"type": "emotion", "name": "微笑", "frontend_emotion": {"name": "微笑"}}],
        "msg_id": "0a1b2c3d4e5f6071",
        "risk": 0,
    },
}

VALID_REMOVED_FRAME = {
    "type": "danmaku_removed",
    "data": {"msg_id": "0a1b2c3d4e5f6071", "reason": "prompt_injection"},
}

VALID_BITE_FRAME = {
    "type": "danmaku_bite",
    "data": {"text": "在我这儿刷这个不好使。", "target_user": "观众A", "ts": 1735000000123},
}

VALID_STATS_FRAME = {
    "type": "firewall_stats",
    "data": {
        "stats": {
            "enabled": True,
            "patterns_count": 2,
            "blocked_users_count": 0,
            "recent_messages_tracked": 5,
            "allowed": 10,
            "blocked": 1,
            "blocked_by_reason": {"pattern": 1},
            "blocked_by_source": {"live": 1},
            "suspect": 0,
            "llm_timeout": 0,
            "injection_detected": 1,
            "patterns_rejected": 0,
            "persist_skipped": 0,
            "blocklist_size": 0,
        }
    },
}

VALID_DECISION = {
    "level": "malicious",
    "reason": "prompt_injection",
    "score": 100,
    "injected": True,
    "source": "canary",
}


# --------------------------------------------------------------------------- #
# 通用：三份 schema 均为合法 draft-07
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("rel", [DECISION_SCHEMA, LIMITS_SCHEMA, V3_CONFIG_SCHEMA])
def test_schema_is_valid_draft7(rel):
    Draft7Validator.check_schema(_load(rel))


@pytest.mark.parametrize("rel", [DECISION_SCHEMA, LIMITS_SCHEMA, V3_CONFIG_SCHEMA])
def test_schema_declares_version(rel):
    """版本号必须是完整语义版本，且 description 内自带同值 `@version` 标注。

    不钉死具体版本号：契约可随 MINOR/PATCH 演进（如 firewall_decision 1.0.0 → 1.1.0
    新增 `llm_degraded`），但「version 字段」与「description 内 @version」必须始终一致。
    """
    doc = _load(rel)
    version = doc.get("version")
    assert isinstance(version, str) and re.fullmatch(r"\d+\.\d+\.\d+", version), version
    assert f"@version {version}" in doc.get("description", "")


# --------------------------------------------------------------------------- #
# firewall_decision.schema.json
# --------------------------------------------------------------------------- #
class TestDecisionSchema:
    @pytest.fixture(scope="class")
    def schema(self):
        return _load(DECISION_SCHEMA)

    @pytest.mark.parametrize(
        "frame",
        [VALID_DANMAKU_FRAME, VALID_REMOVED_FRAME, VALID_BITE_FRAME, VALID_STATS_FRAME],
    )
    def test_valid_frames(self, schema, frame):
        Draft7Validator(schema).validate(frame)

    def test_valid_decision(self, schema):
        Draft7Validator(schema["definitions"]["moderationDecision"]).validate(VALID_DECISION)

    def test_unknown_level_has_own_branch(self, schema):
        # unknown 是合法层级（当前不可判定），不得被当成非法值
        decision = dict(VALID_DECISION, level="unknown", reason="inconclusive",
                        score=0, injected=False, source="llm")
        Draft7Validator(schema["definitions"]["moderationDecision"]).validate(decision)

    def test_danmaku_frame_requires_msg_id_and_risk(self, schema):
        frame = json.loads(json.dumps(VALID_DANMAKU_FRAME))
        del frame["data"]["msg_id"]
        with pytest.raises(ValidationError):
            Draft7Validator(schema).validate(frame)

        frame = json.loads(json.dumps(VALID_DANMAKU_FRAME))
        del frame["data"]["risk"]
        with pytest.raises(ValidationError):
            Draft7Validator(schema).validate(frame)

    def test_risk_out_of_range_rejected(self, schema):
        frame = json.loads(json.dumps(VALID_DANMAKU_FRAME))
        frame["data"]["risk"] = 101
        with pytest.raises(ValidationError):
            Draft7Validator(schema).validate(frame)

    def test_level_enum_rejects_arbitrary_value(self, schema):
        with pytest.raises(ValidationError):
            Draft7Validator(schema["definitions"]["moderationDecision"]).validate(
                dict(VALID_DECISION, level="block")
            )

    def test_bite_text_length_capped(self, schema):
        frame = json.loads(json.dumps(VALID_BITE_FRAME))
        frame["data"]["text"] = "字" * 31
        with pytest.raises(ValidationError):
            Draft7Validator(schema).validate(frame)

    def test_stats_frame_missing_key_rejected(self, schema):
        frame = json.loads(json.dumps(VALID_STATS_FRAME))
        del frame["data"]["stats"]["injection_detected"]
        with pytest.raises(ValidationError):
            Draft7Validator(schema).validate(frame)


# --------------------------------------------------------------------------- #
# firewall_limits.schema.json
# --------------------------------------------------------------------------- #
class TestLimitsSchema:
    @pytest.fixture(scope="class")
    def schema(self):
        return _load(LIMITS_SCHEMA)

    def test_limits_defaults_match_pydantic(self, schema):
        actual = FirewallLimitsConfig().model_dump()
        props = schema["definitions"]["limitsFirewall"]["properties"]
        assert set(actual) == set(props), "键集合与 FirewallLimitsConfig 不一致"
        for key, value in actual.items():
            assert props[key]["default"] == value, f"{key} 默认值不一致"

    def test_danmaku_source_defaults_match_pydantic(self, schema):
        actual = DanmakuSourceConfig().model_dump()
        props = schema["definitions"]["meetingDanmakuSource"]["properties"]
        assert set(actual) == set(props), "键集合与 DanmakuSourceConfig 不一致"
        for key, value in actual.items():
            assert props[key]["default"] == value, f"{key} 默认值不一致"

    def test_valid_document(self, schema):
        Draft7Validator(schema).validate(
            {
                "limits": {
                    "firewall": {
                        "max_message_length": 500,
                        "max_messages_per_second": 2,
                        "max_messages_per_minute": 60,
                        "duplicate_threshold": 2,
                        "duplicate_window_seconds": 15,
                    }
                },
                "meeting": {
                    "danmaku_source": {
                        "type": "bilibili",
                        "host": "broadcastlv.chat.bilibili.com",
                        "port": 443,
                        "room_id": "12345",
                        "websocket_url": "",
                    }
                },
            }
        )

    def test_danmaku_type_enum_enforced(self, schema):
        with pytest.raises(ValidationError):
            Draft7Validator(schema).validate(
                {"meeting": {"danmaku_source": {"type": "douyu"}}}
            )

    def test_firewall_limits_missing_key_rejected(self, schema):
        with pytest.raises(ValidationError):
            Draft7Validator(schema).validate({"limits": {"firewall": {"max_message_length": 10}}})


# --------------------------------------------------------------------------- #
# config_template/firewall_v3.schema.json
# --------------------------------------------------------------------------- #
class TestFirewallV3ConfigSchema:
    @pytest.fixture(scope="class")
    def schema(self):
        return _load(V3_CONFIG_SCHEMA)

    def test_defaults_and_keys_match_normalize(self, schema):
        """四段默认值与键集合必须与运行期归一化输出逐键一致。"""
        actual = normalize_v3_config({})

        def walk(node: dict, value: dict, path: str = "") -> None:
            props = node.get("properties", {})
            assert set(props) >= set(value), f"{path} 关键集合缺失: {set(value) - set(props)}"
            assert set(value) >= set(props) - {
                "timeout_ms", "concurrency", "batch_window_ms",
            }, f"{path} 出现契约未声明的键: {set(value) - set(props)}"
            for key, item in value.items():
                if key not in props:
                    continue
                if "default" in props[key]:
                    assert props[key]["default"] == item, f"{path}{key} 默认值不一致"
                if isinstance(item, dict):
                    walk(props[key], item, f"{path}{key}.")

        walk(schema, actual)

    def test_minimal_valid_document(self, schema):
        Draft7Validator(schema).validate(normalize_v3_config({}))

    def test_mode_enum_enforced(self, schema):
        doc = normalize_v3_config({})
        doc["interrupt"]["mode"] = "third_party"
        with pytest.raises(ValidationError):
            Draft7Validator(schema).validate(doc)

    def test_timeout_out_of_range_rejected(self, schema):
        doc = normalize_v3_config({})
        doc["interrupt"]["independent_llm"]["timeout_ms"] = 999999
        with pytest.raises(ValidationError):
            Draft7Validator(schema).validate(doc)

    def test_extra_section_rejected(self, schema):
        doc = normalize_v3_config({})
        doc["honeypot"] = {"enabled": True}
        with pytest.raises(ValidationError):
            Draft7Validator(schema).validate(doc)


# --------------------------------------------------------------------------- #
# interface_stub/firewall.pyi
# --------------------------------------------------------------------------- #
class TestFirewallStub:
    @pytest.fixture(scope="class")
    def tree(self):
        path = PUBLIC_DIR / STUB
        assert path.exists(), f"接口存根缺失: {path}"
        return ast.parse(path.read_text(encoding="utf-8"))

    def test_declares_all(self, tree):
        names = {
            node.name
            for node in tree.body
            if isinstance(node, (ast.ClassDef, ast.FunctionDef))
        }
        for expected in ("FirewallAPI", "FirewallStats", "BlocklistItem",
                         "AddBlockRequest", "DispositionItem", "FirewallConfig",
                         "FirewallV3Config"):
            assert expected in names, f"存根缺少声明: {expected}"

    def test_declares_endpoints_and_exceptions(self, tree):
        text = (PUBLIC_DIR / STUB).read_text(encoding="utf-8")
        for endpoint in (
            "GET /api/firewall/config",
            "GET /api/firewall/v3/config",
            "GET /api/firewall/stats",
            "GET /api/firewall/blocklist",
            "POST /api/firewall/blocklist",
            "DELETE /api/firewall/blocklist/{user_id}",
            "GET /api/firewall/rejected",
        ):
            assert endpoint in text, f"存根缺少端点声明: {endpoint}"
        for exc in ("ValueError_422", "LookupError_404", "RuntimeError_500"):
            assert exc in text, f"存根缺少异常契约: {exc}"
