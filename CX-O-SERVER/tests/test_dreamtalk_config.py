"""DreamTalk 配置节测试：与配置契约逐键一致、非法值拒绝、UnifiedConfig 可读写。

覆盖：
1. ``DreamTalkSection`` 17 键默认值与 ``public/config_template/dreamtalk_config.json`` 一致；
2. 未知字段 / 越界数值被拒绝；
3. ``UnifiedConfig.dreamtalk`` 可读写并随 model_dump 往返；
4. ``config_hot_reload.REQUIRES_RESTART`` 与 ``control_plane`` 白名单 / 数值区间已登记。

运行：python -m pytest tests/test_dreamtalk_config.py -q
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from server.config import DreamTalkSection, UnifiedConfig
from server.config_hot_reload import REQUIRES_RESTART
from server.core.admin.control_plane import (
    ADMIN_CONFIG_UPDATE_WHITELIST,
    _CONFIG_NUMERIC_BOUNDS,
)

_CONFIG_FILE = (
    Path(__file__).resolve().parents[2]
    / "public"
    / "config_template"
    / "dreamtalk_config.json"
)

_EXPECTED_BOUNDS = {
    "max_rounds": (1, 50),
    "context_turns": (2, 100),
    "director_temperature": (0, 2),
    "dreamer_temperature": (0, 2),
    "wild_director_temperature": (0, 2),
    "wild_dreamer_temperature": (0, 2),
    "recall_limit": (1, 100),
    "summary_title_max_chars": (1, 200),
    "summary_max_chars": (1, 1000),
}


def _contract_defaults() -> dict:
    """读取配置契约中的全部默认值。"""
    with open(_CONFIG_FILE, "r", encoding="utf-8") as handle:
        contract = json.load(handle)
    return {key: spec["default"] for key, spec in contract["properties"].items()}


def test_defaults_match_config_contract():
    """DreamTalkSection 默认值与配置契约逐键一致（17 键，含 T7b 章节拐点子节）。"""
    defaults = _contract_defaults()
    dumped = DreamTalkSection().model_dump()

    assert len(defaults) == 17
    assert set(dumped.keys()) == set(defaults.keys())
    for key, expected in defaults.items():
        assert dumped[key] == expected, key


def test_unknown_field_rejected():
    """配置契约禁止未知字段。"""
    with pytest.raises(ValidationError):
        DreamTalkSection(unexpected_field=1)


@pytest.mark.parametrize(
    "payload",
    [
        {"max_rounds": 0},
        {"max_rounds": 51},
        {"context_turns": -1},
        {"context_turns": 101},
        {"director_temperature": 2.5},
        {"dreamer_temperature": -0.1},
        {"recall_limit": 0},
        {"recall_limit": 101},
        {"summary_title_max_chars": 0},
        {"summary_max_chars": 0},
        {"model": ""},
        {"db_dir": ""},
        {"db_filename": ""},
    ],
)
def test_out_of_range_values_rejected(payload: dict):
    """越界或空字符串字段在构造时被拒绝。"""
    with pytest.raises(ValidationError):
        DreamTalkSection(**payload)


def test_unified_config_dreamtalk_read_write():
    """UnifiedConfig.dreamtalk 可读写并随 model_dump 往返。"""
    config = UnifiedConfig()
    assert isinstance(config.dreamtalk, DreamTalkSection)
    assert config.dreamtalk.model == "dream"

    config.dreamtalk.max_rounds = 12
    config.dreamtalk.enabled = False
    dumped = config.dreamtalk.model_dump()
    assert dumped["max_rounds"] == 12
    assert dumped["enabled"] is False

    rebuilt = UnifiedConfig(**config.model_dump())
    assert rebuilt.dreamtalk.max_rounds == 12
    assert rebuilt.dreamtalk.enabled is False


def test_hot_reload_and_control_plane_registration():
    """热更新登记需重启；管理面白名单覆盖 17 键且数值区间与任务口径一致。"""
    assert REQUIRES_RESTART["dreamtalk"] is True

    whitelist = ADMIN_CONFIG_UPDATE_WHITELIST["dreamtalk"]
    assert whitelist == set(_contract_defaults().keys())
    assert len(whitelist) == 17

    for field, bounds in _EXPECTED_BOUNDS.items():
        assert _CONFIG_NUMERIC_BOUNDS[("dreamtalk", field)] == bounds, field

    # 布尔 / 字符串 / 嵌套节字段不进入数值区间表
    for field in ("enabled", "mode_weights", "db_dir", "db_filename", "model", "chapters"):
        assert ("dreamtalk", field) not in _CONFIG_NUMERIC_BOUNDS
