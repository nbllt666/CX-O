"""Task 7：配置默认三处一致 + voice_assistant 环境变量映射 / 越界回退 / 白名单登记
+ 只读 API 暴露 + 热加载 单元测试（全离线，不依赖网络）。

覆盖：
- agent_interrupt.jev 三处默认值逐键一致（InterruptJevConfig.from_dict({}) /
  AgentInterruptUser.set_config / api/routers/config._get_default_vad_config）
- voice_assistant 默认值（cot / async_tools / proactive_vision 全关）
- 越界值直接构造 UnifiedConfig 抛 ValidationError；加载路径越界回退默认 + warning
- CXO_VOICE_ASSISTANT_* 环境变量覆盖（False → True）与完整配置加载
- mode="jev" 且 label_tokens 为空时 set_config 写 warning、不抛异常
- GET /vad/config 既有键保留 + 新增 jev；GET /config/voice-assistant 只读暴露
- Settings.reload_config() 后 voice_assistant 反映最新值
- control_plane 白名单登记 voice_assistant（可写 + 越界拒绝），agent_interrupt 不入白名单

运行：python -m pytest tests/test_voice_assistant_config.py -q
"""
import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

import server.config as config_mod
from server.api.routers import config as config_router_mod
from server.config import (
    Settings,
    UnifiedConfig,
    VoiceAssistantSection,
    get_env_config,
    get_settings,
    reload_config,
)
from server.services.agent_interrupt_user import AgentInterruptUser
from server.services.interrupt_jev import InterruptJevConfig

#: spec §3 冻结的 agent_interrupt.jev 默认值（三处默认的唯一对照基准）
SPEC_JEV_DEFAULTS = {
    "enabled": False,
    "endpoint": "http://127.0.0.1:8010",
    "model": "",
    "timeout_ms": 150,
    "min_confidence": 0.6,
    "reply_min_confidence": 0.65,
    "interrupt_margin": 0.15,
    "min_interval_ms": 120,
    "min_speech_duration_ms": 300,
    "guard_first_chunk": True,
    "fallback_mode": "independent_llm",
    "circuit_breaker": {"fail_threshold": 3, "cooldown_ms": 10000},
    "label_tokens": {},
}

#: spec §3 冻结的 voice_assistant 默认值（三特性全部默认关闭）
SPEC_VOICE_ASSISTANT_DEFAULTS = {
    "cot": {
        "enabled": False,
        "tool_name": "voice_think",
        "endpoint": "",
        "model": "",
        "timeout_ms": 4000,
        "max_tokens": 512,
        "max_concurrent": 1,
        "thinking_field": "chat_template_kwargs",
        "thinking_param": "enable_thinking",
    },
    "async_tools": {
        "enabled": False,
        "max_pending": 2,
        "flush_on_gap": True,
    },
    "proactive_vision": {
        "enabled": False,
        "max_bytes": 409600,
        "max_age_ms": 1500,
        "prefill_on_frame": False,
    },
}

_VOICE_ASSISTANT_ENV_KEYS = (
    "CXO_VOICE_ASSISTANT_COT_ENABLED",
    "CXO_VOICE_ASSISTANT_COT_ENDPOINT",
    "CXO_VOICE_ASSISTANT_COT_MODEL",
    "CXO_VOICE_ASSISTANT_ASYNC_TOOLS_ENABLED",
    "CXO_VOICE_ASSISTANT_PROACTIVE_VISION_ENABLED",
)


@pytest.fixture(autouse=True)
def _clean_env_and_settings(monkeypatch):
    """每个测试前清理 voice_assistant 环境变量并重置 Settings 单例，避免跨测试污染。"""
    for key in _VOICE_ASSISTANT_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    Settings.reset()
    config_mod._last_known_config = None
    yield
    Settings.reset()
    config_mod._last_known_config = None


def _jev_config_to_dict(cfg: InterruptJevConfig) -> dict:
    """把 InterruptJevConfig 投影为与 spec §3 jev 子节同构的 dict（不含 enabled）。"""
    return {
        "endpoint": cfg.endpoint,
        "model": cfg.model,
        "timeout_ms": cfg.timeout_ms,
        "min_confidence": cfg.min_confidence,
        "reply_min_confidence": cfg.reply_min_confidence,
        "interrupt_margin": cfg.interrupt_margin,
        "min_interval_ms": cfg.min_interval_ms,
        "min_speech_duration_ms": cfg.min_speech_duration_ms,
        "guard_first_chunk": cfg.guard_first_chunk,
        "fallback_mode": cfg.fallback_mode,
        "circuit_breaker": {
            "fail_threshold": cfg.fail_threshold,
            "cooldown_ms": cfg.cooldown_ms,
        },
        "label_tokens": dict(cfg.label_tokens),
    }


# ================================================================ 三处默认值一致
class TestJevDefaultsThreeWay:
    """agent_interrupt.jev 默认值三处逐键一致防漂移测试。"""

    def test_from_dict_empty_matches_spec(self):
        projected = _jev_config_to_dict(InterruptJevConfig.from_dict({}))
        expected = {k: v for k, v in SPEC_JEV_DEFAULTS.items() if k != "enabled"}
        assert projected == expected

    def test_agent_set_config_empty_matches_spec_and_enabled_false(self):
        agent = AgentInterruptUser()
        agent.set_config({"agent_interrupt": {}})
        projected = _jev_config_to_dict(agent.jev_config)
        expected = {k: v for k, v in SPEC_JEV_DEFAULTS.items() if k != "enabled"}
        assert projected == expected
        assert agent._jev_enabled is False
        assert agent.is_jev_mode_active() is False

    def test_agent_set_config_missing_config_falls_back_defaults(self):
        agent = AgentInterruptUser()
        agent.set_config({})
        assert agent.jev_config == InterruptJevConfig()
        assert agent._jev_enabled is False
        # 非法 config 类型不抛异常，仍回退默认值
        agent.set_config(None)  # type: ignore[arg-type]
        assert agent.jev_config == InterruptJevConfig()
        assert agent._jev_enabled is False

    def test_default_vad_config_keeps_existing_keys_and_adds_jev(self):
        vad = config_router_mod._get_default_vad_config()
        agent_interrupt = vad["agent_interrupt"]
        # 既有键全部保留
        assert agent_interrupt["enabled"] is True
        assert agent_interrupt["interrupt_threshold_ms"] == 500
        assert agent_interrupt["min_speech_duration_ms"] == 1000
        assert agent_interrupt["interrupt_cooldown_ms"] == 3000
        assert agent_interrupt["speech_end_fallback"] is False
        assert agent_interrupt["question_intent_required"] is True
        assert agent_interrupt["reply_on_final_question"] is True
        # 新增 jev 子节与 spec 逐键一致
        assert agent_interrupt["jev"] == SPEC_JEV_DEFAULTS

    def test_three_sources_agree_key_by_key(self):
        from_from_dict = _jev_config_to_dict(InterruptJevConfig.from_dict({}))
        agent = AgentInterruptUser()
        agent.set_config({"agent_interrupt": {}})
        from_agent = _jev_config_to_dict(agent.jev_config)
        from_router = config_router_mod._get_default_vad_config()["agent_interrupt"]["jev"]
        expected = {k: v for k, v in SPEC_JEV_DEFAULTS.items() if k != "enabled"}
        for key, expected_value in expected.items():
            assert from_from_dict[key] == expected_value, f"InterruptJevConfig 默认值漂移: {key}"
            assert from_agent[key] == expected_value, f"set_config 解析默认值漂移: {key}"
            assert from_router[key] == expected_value, f"_get_default_vad_config 默认值漂移: {key}"
            # 三处互相一致
            assert from_from_dict[key] == from_agent[key] == from_router[key]
        # enabled 仅存在于 set_config / 默认配置两处，均默认 False
        assert from_router["enabled"] is False
        assert agent._jev_enabled is False


# ================================================================ voice_assistant 默认值
class TestVoiceAssistantDefaults:
    def test_unified_config_defaults_match_spec(self):
        va = UnifiedConfig().voice_assistant
        assert va.model_dump() == SPEC_VOICE_ASSISTANT_DEFAULTS

    def test_section_defaults_match_spec(self):
        assert VoiceAssistantSection().model_dump() == SPEC_VOICE_ASSISTANT_DEFAULTS


# ================================================================ 越界校验
class TestVoiceAssistantValidation:
    @pytest.mark.parametrize(
        "section,field,bad_value",
        [
            ("cot", "timeout_ms", 1),
            ("cot", "max_tokens", 1),
            ("cot", "max_concurrent", 0),
            ("async_tools", "max_pending", 0),
            ("proactive_vision", "max_bytes", 10),
            ("proactive_vision", "max_age_ms", 1),
        ],
    )
    def test_out_of_range_raises_validation_error(self, section, field, bad_value):
        with pytest.raises(ValidationError):
            UnifiedConfig(voice_assistant={section: {field: bad_value}})

    def test_out_of_range_upper_bound_raises_validation_error(self):
        with pytest.raises(ValidationError):
            UnifiedConfig(voice_assistant={"cot": {"timeout_ms": 60001}})
        with pytest.raises(ValidationError):
            UnifiedConfig(voice_assistant={"proactive_vision": {"max_bytes": 5242881}})


# ================================================================ 环境变量映射
class TestVoiceAssistantEnv:
    def test_get_env_config_bool_and_string(self, monkeypatch):
        monkeypatch.setenv("CXO_VOICE_ASSISTANT_COT_ENABLED", "true")
        monkeypatch.setenv("CXO_VOICE_ASSISTANT_COT_ENDPOINT", "http://127.0.0.1:9000")
        monkeypatch.setenv("CXO_VOICE_ASSISTANT_COT_MODEL", "qwen-judge")
        monkeypatch.setenv("CXO_VOICE_ASSISTANT_ASYNC_TOOLS_ENABLED", "1")
        monkeypatch.setenv("CXO_VOICE_ASSISTANT_PROACTIVE_VISION_ENABLED", "yes")
        env = get_env_config()["voice_assistant"]
        assert env["cot"]["enabled"] is True
        assert env["cot"]["endpoint"] == "http://127.0.0.1:9000"
        assert env["cot"]["model"] == "qwen-judge"
        assert env["async_tools"]["enabled"] is True
        assert env["proactive_vision"]["enabled"] is True

    def test_get_env_config_false_value(self, monkeypatch):
        monkeypatch.setenv("CXO_VOICE_ASSISTANT_COT_ENABLED", "0")
        assert get_env_config()["voice_assistant"]["cot"]["enabled"] is False

    def test_settings_load_env_overrides_default_false_to_true(self, tmp_path, monkeypatch):
        cfg_path = tmp_path / "config.json"
        cfg_path.write_text("{}", encoding="utf-8")
        monkeypatch.setenv("CXO_CONFIG", str(cfg_path))
        monkeypatch.setenv("CXO_VOICE_ASSISTANT_COT_ENABLED", "true")
        monkeypatch.setenv("CXO_VOICE_ASSISTANT_ASYNC_TOOLS_ENABLED", "true")
        monkeypatch.setenv("CXO_VOICE_ASSISTANT_PROACTIVE_VISION_ENABLED", "true")
        Settings.reset()
        va = get_settings().config.voice_assistant
        assert va.cot.enabled is True
        assert va.async_tools.enabled is True
        assert va.proactive_vision.enabled is True


# ================================================================ 加载期越界回退
class TestVoiceAssistantLoadOutOfRange:
    def test_out_of_range_clamped_on_load_with_warning(self, tmp_path, monkeypatch, caplog):
        cfg_path = tmp_path / "config.json"
        cfg_path.write_text(
            json.dumps({
                "voice_assistant": {
                    "cot": {"timeout_ms": 1, "max_tokens": 1, "max_concurrent": 0},
                    "async_tools": {"max_pending": 0},
                    "proactive_vision": {"max_bytes": 10, "max_age_ms": 1},
                }
            }),
            encoding="utf-8",
        )
        monkeypatch.setenv("CXO_CONFIG", str(cfg_path))
        Settings.reset()
        with caplog.at_level("WARNING", logger="server.config"):
            cfg = get_settings().config
        va = cfg.voice_assistant
        assert va.cot.timeout_ms == 4000
        assert va.cot.max_tokens == 512
        assert va.cot.max_concurrent == 1
        assert va.async_tools.max_pending == 2
        assert va.proactive_vision.max_bytes == 409600
        assert va.proactive_vision.max_age_ms == 1500
        assert any("voice_assistant" in rec.message for rec in caplog.records)

    def test_in_range_values_preserved_on_load(self, tmp_path, monkeypatch):
        cfg_path = tmp_path / "config.json"
        cfg_path.write_text(
            json.dumps({
                "voice_assistant": {
                    "cot": {"enabled": True, "timeout_ms": 8000, "max_tokens": 1024, "max_concurrent": 2},
                    "async_tools": {"max_pending": 4},
                    "proactive_vision": {"max_bytes": 204800, "max_age_ms": 3000},
                }
            }),
            encoding="utf-8",
        )
        monkeypatch.setenv("CXO_CONFIG", str(cfg_path))
        Settings.reset()
        va = get_settings().config.voice_assistant
        assert va.cot.enabled is True
        assert va.cot.timeout_ms == 8000
        assert va.cot.max_tokens == 1024
        assert va.cot.max_concurrent == 2
        assert va.async_tools.max_pending == 4
        assert va.proactive_vision.max_bytes == 204800
        assert va.proactive_vision.max_age_ms == 3000


# ================================================================ set_config warning
class TestAgentSetConfigWarning:
    def test_mode_jev_empty_label_tokens_warns_without_raising(self, caplog):
        agent = AgentInterruptUser()
        with caplog.at_level("WARNING", logger="server.services.agent_interrupt_user"):
            agent.set_config({"agent_interrupt": {"mode": "jev", "jev": {}}})
        assert agent.mode == "jev"
        # 默认 enabled=False → 判活为 False（运行时不会进入 jev 分支）
        assert agent._jev_enabled is False
        assert agent.is_jev_mode_active() is False
        assert any("label_tokens" in rec.message for rec in caplog.records)

    def test_each_set_config_writes_warning(self, caplog):
        agent = AgentInterruptUser()
        with caplog.at_level("WARNING", logger="server.services.agent_interrupt_user"):
            agent.set_config({"agent_interrupt": {"mode": "jev"}})
            agent.set_config({"agent_interrupt": {"mode": "jev"}})
        warnings = [r for r in caplog.records if "label_tokens" in r.message]
        assert len(warnings) >= 2

    def test_mode_jev_enabled_true_activates(self):
        agent = AgentInterruptUser()
        agent.set_config({
            "agent_interrupt": {
                "mode": "jev",
                "jev": {"enabled": True, "label_tokens": {"CONTINUE": "A"}},
            }
        })
        assert agent._jev_enabled is True
        assert agent.is_jev_mode_active() is True
        # 切回 enabled=False → 判活立即为 False
        agent.set_config({"agent_interrupt": {"mode": "jev", "jev": {"enabled": False}}})
        assert agent.is_jev_mode_active() is False

    def test_default_instance_jev_disabled(self):
        agent = AgentInterruptUser()
        assert agent._jev_enabled is False
        assert agent.jev_config == InterruptJevConfig()
        assert agent.is_jev_mode_active() is False


# ================================================================ 只读 API 暴露
class _FakeRouterSettings:
    """路由测试替身：仅提供 /vad/config 与 /config/voice-assistant 所需属性。"""

    def __init__(self, voice_assistant=None):
        self.config = SimpleNamespace(
            voice_assistant=voice_assistant or VoiceAssistantSection()
        )


@pytest.fixture
def api_client(monkeypatch):
    """构造仅挂载 config 路由的离线 TestClient（不触碰任何磁盘/外部服务）。"""
    settings = _FakeRouterSettings()
    monkeypatch.setattr(config_router_mod, "get_settings", lambda: settings)
    monkeypatch.setattr(config_router_mod, "_load_yaml_config", lambda filename: {})
    app = FastAPI()
    app.include_router(config_router_mod.router)
    return TestClient(app), settings


class TestReadonlyApiExposure:
    def test_vad_config_endpoint_keeps_existing_and_adds_jev(self, api_client):
        client, _ = api_client
        r = client.get("/vad/config")
        assert r.status_code == 200
        cfg = r.json()["config"]
        # 既有键不回归
        assert cfg["vad"]["mode"] == "webrtc"
        assert cfg["vad"]["parallel"]["enabled"] is True
        assert cfg["audio_stream"]["asr_interval_ms"] == 500
        agent_interrupt = cfg["agent_interrupt"]
        assert agent_interrupt["enabled"] is True
        assert agent_interrupt["min_speech_duration_ms"] == 1000
        # 新增 jev 默认子节
        assert agent_interrupt["jev"] == SPEC_JEV_DEFAULTS

    def test_voice_assistant_readonly_endpoint_defaults(self, api_client):
        client, _ = api_client
        r = client.get("/config/voice-assistant")
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "success"
        assert body["config"] == SPEC_VOICE_ASSISTANT_DEFAULTS

    def test_voice_assistant_endpoint_reflects_current_section(self, monkeypatch):
        va = VoiceAssistantSection(
            cot={"enabled": True, "timeout_ms": 5000},
            async_tools={"enabled": True, "max_pending": 4},
            proactive_vision={"enabled": True, "max_bytes": 204800},
        )
        settings = _FakeRouterSettings(voice_assistant=va)
        monkeypatch.setattr(config_router_mod, "get_settings", lambda: settings)
        app = FastAPI()
        app.include_router(config_router_mod.router)
        client = TestClient(app)
        r = client.get("/config/voice-assistant")
        assert r.status_code == 200
        cfg = r.json()["config"]
        assert cfg["cot"]["enabled"] is True
        assert cfg["cot"]["timeout_ms"] == 5000
        assert cfg["async_tools"]["max_pending"] == 4
        assert cfg["proactive_vision"]["max_bytes"] == 204800

    def test_voice_assistant_endpoint_is_read_only(self, api_client):
        client, _ = api_client
        # 仅暴露 GET；POST/PUT 不允许（不提供写入口，避免绕过白名单与 UnifiedConfig 校验）
        assert client.post("/config/voice-assistant").status_code == 405
        assert client.put("/config/voice-assistant").status_code == 405


# ================================================================ 热加载
class TestVoiceAssistantHotReload:
    def test_reload_config_reflects_new_voice_assistant_values(self, tmp_path, monkeypatch):
        cfg_path = tmp_path / "config.json"
        cfg_path.write_text(
            json.dumps({"voice_assistant": {"cot": {"enabled": False}}}),
            encoding="utf-8",
        )
        monkeypatch.setenv("CXO_CONFIG", str(cfg_path))
        Settings.reset()
        assert get_settings().config.voice_assistant.cot.enabled is False

        cfg_path.write_text(
            json.dumps({
                "voice_assistant": {
                    "cot": {"enabled": True, "timeout_ms": 8000},
                    "async_tools": {"enabled": True},
                    "proactive_vision": {"enabled": True, "max_bytes": 204800},
                }
            }),
            encoding="utf-8",
        )
        cfg = reload_config()
        assert cfg.voice_assistant.cot.enabled is True
        assert cfg.voice_assistant.cot.timeout_ms == 8000
        assert cfg.voice_assistant.async_tools.enabled is True
        assert cfg.voice_assistant.proactive_vision.enabled is True
        assert cfg.voice_assistant.proactive_vision.max_bytes == 204800
        # 单例同步更新
        assert get_settings().config.voice_assistant.cot.enabled is True


# ================================================================ control_plane 白名单
class TestControlPlaneWhitelist:
    def test_voice_assistant_registered_in_whitelist(self):
        from server.core.admin.control_plane import (
            ADMIN_CONFIG_UPDATE_WHITELIST,
            _CONFIG_UPDATE_WHITELIST,
        )

        va = ADMIN_CONFIG_UPDATE_WHITELIST["voice_assistant"]
        assert {
            "cot.enabled", "cot.timeout_ms", "cot.max_tokens", "cot.max_concurrent",
            "async_tools.enabled", "async_tools.max_pending",
            "proactive_vision.enabled", "proactive_vision.max_bytes",
            "proactive_vision.max_age_ms",
        } <= va
        assert "voice_assistant.cot.enabled" in _CONFIG_UPDATE_WHITELIST
        # agent_interrupt 仍走 config.json 原始读取路径，不登记于 UnifiedConfig 白名单
        assert "agent_interrupt" not in ADMIN_CONFIG_UPDATE_WHITELIST

    def test_config_update_voice_assistant_and_bounds(self, monkeypatch):
        from server.core import cache as cache_mod
        from server.core.admin.control_plane import AdminControlError, AdminControlPlane

        fake = SimpleNamespace(
            config=SimpleNamespace(voice_assistant=VoiceAssistantSection()),
            saved=0,
        )

        def _save():
            fake.saved += 1

        fake.save_config = _save
        monkeypatch.setattr("server.config.get_settings", lambda: fake)

        class _CacheSpy:
            def delete(self, key):
                return True

        monkeypatch.setattr(cache_mod, "agent_config_cache", _CacheSpy())
        plane = AdminControlPlane(services=None, auth=None, cluster_bridge=None)

        out = plane.dispatch(
            "update", "config", "r", "default",
            {"voice_assistant.cot.enabled": True, "voice_assistant.cot.timeout_ms": 5000},
        )
        assert out["result"]["updated"] == [
            "voice_assistant.cot.enabled", "voice_assistant.cot.timeout_ms",
        ]
        assert fake.config.voice_assistant.cot.enabled is True
        assert fake.config.voice_assistant.cot.timeout_ms == 5000
        assert fake.saved == 1

        # 越界拒绝（不落盘、值不变）
        with pytest.raises(AdminControlError) as ei:
            plane.dispatch(
                "update", "config", "r", "default",
                {"voice_assistant.cot.timeout_ms": 99999},
            )
        assert "ADMIN_CONFIG_VALUE_TYPE" in str(ei.value)
        assert fake.config.voice_assistant.cot.timeout_ms == 5000
        assert fake.saved == 1
