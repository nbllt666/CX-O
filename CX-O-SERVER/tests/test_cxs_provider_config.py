"""CX-O provider 配置落地测试（T11 遗留缺口：cxs provider 与硬编码 ollama）。

覆盖：
* ``ModelRouter._create_client``：``provider="cxs"`` → CX-S 客户端且
  ``supports_steer=True``；未知 provider 保持 warning + ``None``。
* ``LLMFactory`` 缓存键：同 host/model 的 vllm 与 cxs 实例不互串。
* ``chat_helpers.get_llm_client_for_agent``：provider 从配置读取（cxs 复用 steer
  能力位、非 cxs 剥离 steer）；旧配置/旧路由器替身（无 provider 字段）行为不变。
* ``server.config``：provider 枚举归一化、未知值保留、默认值不变。

运行：python -m pytest tests/test_cxs_provider_config.py -v
"""
import logging
from types import SimpleNamespace

import pytest

import server.dependencies as deps
from server.chat_helpers import get_llm_client_for_agent
from server.config import (
    LLM_PROVIDER_ENUM,
    LLMConfig,
    ModelConfig,
    ModelsConfig,
    UnifiedConfig,
)
from server.core.llm.client import (
    LLMFactory,
    OllamaClient,
    VLLMClient,
    assemble_extra_request_fields,
)
from server.core.model_router import ModelRouter

CX_S_HOST = "http://127.0.0.1:8082"
CX_S_MODEL = "qwen3.6-35b"


@pytest.fixture(autouse=True)
def _clear_llm_cache():
    """LLMFactory 是类级缓存，用例前后清空避免跨用例互串。"""
    LLMFactory.clear_cache()
    yield
    LLMFactory.clear_cache()


def _patch_settings(monkeypatch, model_config: ModelConfig):
    """把 model_router.get_settings 替换为只含 models 节的假配置。"""
    settings = SimpleNamespace(
        config=SimpleNamespace(models=ModelsConfig(main=model_config))
    )
    monkeypatch.setattr("server.core.model_router.get_settings", lambda: settings)


# --------------------------------------------------------------------------- #
# 1. ModelRouter._create_client：cxs 分支
# --------------------------------------------------------------------------- #
class TestModelRouterCxsProvider:
    def test_cxs_provider_creates_steer_capable_client(self, monkeypatch):
        _patch_settings(
            monkeypatch,
            ModelConfig(provider="cxs", host=CX_S_HOST, model=CX_S_MODEL),
        )
        client = ModelRouter()._create_client("main")
        assert isinstance(client, VLLMClient)
        assert client.supports_steer is True
        assert client.host == CX_S_HOST
        assert client.model == CX_S_MODEL

    def test_cxs_and_vllm_do_not_share_cache(self, monkeypatch):
        """同 host/model 下 vllm 与 cxs 必须是两个实例，且 cxs 命中自身缓存。"""
        _patch_settings(
            monkeypatch,
            ModelConfig(provider="vllm", host=CX_S_HOST, model=CX_S_MODEL),
        )
        plain = ModelRouter()._create_client("main")
        assert isinstance(plain, VLLMClient)
        assert plain.supports_steer is False

        _patch_settings(
            monkeypatch,
            ModelConfig(provider="cxs", host=CX_S_HOST, model=CX_S_MODEL),
        )
        cx_s = ModelRouter()._create_client("main")
        assert isinstance(cx_s, VLLMClient)
        assert cx_s.supports_steer is True
        assert cx_s is not plain

        # 同 provider/host/model 重复创建命中缓存（不新建实例）
        assert ModelRouter()._create_client("main") is cx_s

    def test_unknown_provider_still_returns_none(self, monkeypatch, caplog):
        _patch_settings(monkeypatch, ModelConfig(provider="openai"))
        with caplog.at_level(logging.WARNING):
            assert ModelRouter()._create_client("main") is None
        assert any("不支持的模型提供商" in rec.message for rec in caplog.records)


# --------------------------------------------------------------------------- #
# 2. chat_helpers：provider 从配置读取（不再硬编码 ollama）
# --------------------------------------------------------------------------- #
class _FakeMainClient:
    def __init__(self, host=CX_S_HOST, model="main"):
        self.host = host
        self.model = model


class _FakeRouter:
    """带 get_config 的路由器替身（对齐真实 ModelRouter 的 provider 读取面）。"""

    def __init__(self, clients, provider=None):
        self._clients = clients
        self._provider = provider

    def get_client(self, name):
        return self._clients.get(name)

    def get_config(self, name):
        if self._provider is None:
            return None
        return SimpleNamespace(provider=self._provider)


class _LegacyRouter:
    """只有 get_client 的旧替身：模拟无 get_config 的调用方/旧实现。"""

    def __init__(self, clients):
        self._clients = clients

    def get_client(self, name):
        return self._clients.get(name)


class TestChatHelpersProvider:
    def test_cxs_provider_keeps_steer_capable_client(self, monkeypatch):
        main = _FakeMainClient()
        monkeypatch.setattr(
            deps, "get_model_router", lambda: _FakeRouter({"main": main}, provider=" CXS ")
        )
        client = get_llm_client_for_agent(
            {"model": CX_S_MODEL, "temperature": 0.4, "max_tokens": 512}
        )
        assert isinstance(client, VLLMClient)
        assert client.supports_steer is True
        assert client.host == CX_S_HOST
        assert client.model == CX_S_MODEL
        assert client.temperature == 0.4

    def test_vllm_provider_strips_steer(self, monkeypatch):
        main = _FakeMainClient(host="http://127.0.0.1:8002")
        monkeypatch.setattr(
            deps, "get_model_router", lambda: _FakeRouter({"main": main}, provider="vllm")
        )
        client = get_llm_client_for_agent({"model": "gemma4-e4b"})
        assert isinstance(client, VLLMClient)
        assert client.supports_steer is False
        # 非 CX-S：steer 一律剥离，不进入请求体
        assembly = assemble_extra_request_fields(
            {"steer": {"enabled": True}}, supports_steer=client.supports_steer
        )
        assert assembly.fields == {}
        assert assembly.steer_unsupported is True

    def test_legacy_router_falls_back_to_ollama(self, monkeypatch):
        """旧配置/旧路由器（无 provider 读取面）行为不变：仍创建 Ollama 客户端。"""
        main = _FakeMainClient(host="http://localhost:11434")
        monkeypatch.setattr(deps, "get_model_router", lambda: _LegacyRouter({"main": main}))
        client = get_llm_client_for_agent({"model": "qwen3:latest"})
        assert isinstance(client, OllamaClient)
        assert client.supports_steer is False
        assert client.host == "http://localhost:11434"

    def test_missing_main_provider_falls_back_to_ollama(self, monkeypatch):
        """主模型配置无 provider 取值时回退 ollama（默认值不变）。"""
        main = _FakeMainClient(host="http://localhost:11434")
        monkeypatch.setattr(
            deps, "get_model_router", lambda: _FakeRouter({"main": main}, provider=None)
        )
        client = get_llm_client_for_agent({"model": "qwen3:latest"})
        assert isinstance(client, OllamaClient)


# --------------------------------------------------------------------------- #
# 3. 配置层：provider 枚举 / 归一化 / 向后兼容
# --------------------------------------------------------------------------- #
class TestProviderConfig:
    def test_provider_enum_covers_four_providers(self):
        assert tuple(LLM_PROVIDER_ENUM) == ("ollama", "vllm", "trtllm", "cxs")

    def test_defaults_unchanged(self):
        assert ModelConfig().provider == "ollama"
        assert LLMConfig().provider == "ollama"
        assert UnifiedConfig().models.main.provider == "ollama"
        assert UnifiedConfig().llm.provider == "ollama"

    def test_provider_value_normalized(self):
        assert ModelConfig(provider=" CXS ").provider == "cxs"
        assert LLMConfig(provider="vLLM").provider == "vllm"

    def test_unknown_provider_kept_for_backward_compat(self):
        """未知 provider 不得让配置加载失败（历史配置可能写着 openai 等值）。"""
        assert ModelConfig(provider="openai").provider == "openai"
        assert LLMConfig(provider="openai").provider == "openai"

    def test_old_config_without_provider_field(self):
        """旧配置（无 provider 字段）走默认值 ollama，行为不变。"""
        config = UnifiedConfig(
            **{
                "models": {"main": {"host": "http://127.0.0.1:8002", "model": "gemma4-e4b"}},
                "llm": {"host": "http://127.0.0.1:8002", "model": "gemma4-e4b"},
            }
        )
        assert config.models.main.provider == "ollama"
        assert config.llm.provider == "ollama"
