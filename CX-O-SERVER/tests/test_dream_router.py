"""CX-O-Dream REST 路由回归测试（候选链路下线后的保留面）。

覆盖：
① GET /dream/status  未装配 / 未启用返回 {"status":"disabled"}（200 不抛错）；
   历史装配下启用则返回引擎状态快照
② GET /dream/config  返回 UnifiedConfig.dream 默认值（不依赖引擎）
③ PUT /dream/config  非法字段 / 非法时间 422；合法更新持久化 settings + GET 往返
④ 旧候选 6 端点（trigger / list / confirm / reject / session purge / purge）
   已下线，统一 404（不再产生任何候选）

运行：python -m pytest tests/test_dream_router.py -q
"""
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.api.routers import dream as dream_router
from server.api.routers.admin import verify_admin_api_key
from server.autonomy.dream.config import DreamConfig


# ================================================================ 假引擎
class FakeEngine:
    """最小引擎替身：仅提供 status 端点所需字段。"""

    def __init__(self, enabled=True):
        self.config = DreamConfig(enabled=enabled)

    def get_status(self):
        return {"status": "idle", "enabled": True}


# ================================================================ fixtures
@pytest.fixture(autouse=True)
def _reset_router_globals():
    """每个测试前后重置路由模块全局注入，避免跨测试污染。"""
    dream_router.set_dream_engine(None)
    yield
    dream_router.set_dream_engine(None)


@pytest.fixture
def client():
    """构造仅挂载 dream 路由的 FastAPI 测试客户端（/api 前缀）。

    config PUT 为写路径（已挂 verify_admin_api_key），既有用例经
    dependency_overrides 放行；读路径 status / config GET 保持开放。
    """
    app = FastAPI()
    app.include_router(dream_router.router, prefix="/api")
    app.dependency_overrides[verify_admin_api_key] = lambda: True
    return TestClient(app)


@pytest.fixture
def engine():
    return FakeEngine()


@pytest.fixture
def isolated_settings(monkeypatch, tmp_path):
    """把 UnifiedConfig 单例指向临时 config.json，避免污染真实配置。"""
    from server import config as config_module

    monkeypatch.setenv("CXO_CONFIG", str(tmp_path / "config.json"))
    config_module.Settings.reset()
    yield config_module.get_settings(), tmp_path / "config.json"
    config_module.Settings.reset()


# ================================================================ ① 状态
class TestStatus:
    def test_status_disabled_when_no_engine(self, client):
        r = client.get("/api/dream/status")
        assert r.status_code == 200
        assert r.json() == {"status": "disabled"}

    def test_status_disabled_when_engine_disabled(self, client, engine):
        engine.config.enabled = False
        dream_router.set_dream_engine(engine)
        r = client.get("/api/dream/status")
        assert r.status_code == 200
        assert r.json() == {"status": "disabled"}

    def test_status_returns_engine_status(self, client, engine):
        dream_router.set_dream_engine(engine)
        r = client.get("/api/dream/status")
        assert r.status_code == 200
        assert r.json() == {"status": "idle", "enabled": True}


# ================================================================ ②③ 配置
class TestConfig:
    def test_get_config_returns_defaults(self, client, isolated_settings):
        r = client.get("/api/dream/config")
        assert r.status_code == 200
        body = r.json()
        assert body["enabled"] is False
        assert body["model"] == "summary"
        assert body["dream_temperature"] == 0.9
        assert body["schedule"]["sleep_time"] == "02:00"

    def test_put_config_invalid_field_422(self, client, isolated_settings):
        r = client.put("/api/dream/config", json={"unknown_field": 1})
        assert r.status_code == 422

    def test_put_config_invalid_time_422(self, client, isolated_settings):
        r = client.put("/api/dream/config", json={"schedule": {"wake_time": "25:99"}})
        assert r.status_code == 422

    def test_put_config_valid_update_persists_and_roundtrip(self, client, isolated_settings):
        settings, cfg_path = isolated_settings
        r = client.put(
            "/api/dream/config",
            json={"dream_temperature": 0.7, "candidates_per_session": 5, "enabled": True},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["dream_temperature"] == 0.7
        assert body["candidates_per_session"] == 5
        assert body["enabled"] is True
        # 未提交字段保留默认（深度合并 + 自动补齐）
        assert body["model"] == "summary"
        assert body["schedule"]["wake_time"] == "08:00"
        # 已持久化到 UnifiedConfig（settings 内存态 + config.json 磁盘态）
        assert settings.config.dream.dream_temperature == 0.7
        assert cfg_path.exists()
        persisted = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert persisted["dream"]["dream_temperature"] == 0.7
        # GET 往返
        r2 = client.get("/api/dream/config")
        assert r2.status_code == 200
        assert r2.json()["dream_temperature"] == 0.7


# ================================================================ ④ 旧端点下线
class TestLegacyCandidateEndpointsRemoved:
    """`sync-cxd-dreamtalk` Task 5：旧候选链路 6 端点不可达（404/405）。"""

    def test_legacy_endpoints_return_404_or_405(self, client):
        cases = [
            ("post", "/api/dream/trigger", None),
            ("get", "/api/dream/list", None),
            ("post", "/api/dream/1/confirm", None),
            ("post", "/api/dream/1/reject", None),
            ("delete", "/api/dream/session/sess-1", None),
            ("post", "/api/dream/purge", None),
        ]
        for method, path, body in cases:
            r = getattr(client, method)(path) if body is None else getattr(client, method)(path, json=body)
            assert r.status_code in (404, 405), f"{method} {path} -> {r.status_code}"

    def test_read_paths_stay_open(self):
        app = FastAPI()
        app.include_router(dream_router.router, prefix="/api")
        raw = TestClient(app)
        assert raw.get("/api/dream/status").status_code == 200
        assert raw.get("/api/dream/config").status_code == 200
