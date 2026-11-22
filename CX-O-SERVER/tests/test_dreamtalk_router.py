"""DreamTalk REST 路由测试：`/api/dreamtalk/*` 全链路与鉴权。

覆盖：
① GET  /health                未装配返回 disabled 契约口径；装配后返回 idle
② POST /sessions              入睡返回会话详情；请求体只接受 mode（额外字段 422）；
                              非法 mode 422；显式 memory 无素材 422
③ GET  /sessions              最近会话列表（不含回合）
④ GET  /sessions/{id}         梦境档案（含回合）
⑤ POST /sessions/{id}/message 插话顺序 awakened → director → dreamer；空内容只推进
⑥ POST /sessions/{id}/wake    生成摘要；重复 wake 409
⑦ GET  /sessions/{id}/recall  单场摘要（不含回合；未结束 409）
⑧ GET  /recall                摘要列表（不含回合）
⑨ GET/PUT /config             读写 DreamTalkSection；非法字段 / 越界 422
⑩ 鉴权：写端点缺 x-api-key 403，读端点开放
⑪ 404：不存在的会话
⑫ 503：服务未装配（health 除外）

运行：python -m pytest tests/test_dreamtalk_router.py -q
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.api.routers import dreamtalk as dreamtalk_router
from server.api.routers.admin import verify_admin_api_key
from server.autonomy.dreamtalk import DreamTalkService
from server.autonomy.dreamtalk.adapters import (
    ManualMemorySource,
    MemorySessionStore,
    MockLLMClient,
    NullEventSink,
)
from server.autonomy.dreamtalk.core.dialogue import DialogueConfig
from server.autonomy.dreamtalk.core.models import MemoryMaterial

_RECALL_KEYS = {
    "session_id",
    "created_at",
    "mode",
    "title",
    "summary",
    "emotion_residue",
}


class _FixedRng:
    """固定随机源：0.0 在有权重时优先落到记忆梦。"""

    def random(self) -> float:
        """返回固定随机值。"""
        return 0.0


class _FixedClock:
    """每次调用递增一秒的固定时钟，保证时间戳可预期。"""

    def __init__(self, start: str = "2026-11-22T22:00:00"):
        self._now = datetime.fromisoformat(start)

    def now(self) -> datetime:
        """返回当前固定时间并前进一秒。"""
        current = self._now
        self._now = self._now + timedelta(seconds=1)
        return current


def _make_service(*, with_material: bool = True) -> DreamTalkService:
    """构造只依赖测试替身的真实 DreamTalkService。"""
    material = (
        MemoryMaterial(
            day_memories=["午后便利店的旧歌"],
            entities=["旧钥匙", "走廊"],
            source="manual",
        )
        if with_material
        else MemoryMaterial(source="manual")
    )
    return DreamTalkService(
        dreamer=MockLLMClient(seed=1),
        director=MockLLMClient(seed=4),
        store=MemorySessionStore(),
        memory_source=ManualMemorySource(material),
        events=NullEventSink(),
        rng=_FixedRng(),
        clock=_FixedClock(),
        dialogue_config=DialogueConfig(max_rounds=4),
    )


# ================================================================ fixtures
@pytest.fixture(autouse=True)
def _reset_router_globals():
    """每个测试前后重置路由模块全局注入，避免跨测试污染。"""
    dreamtalk_router.set_dreamtalk_service(None)
    yield
    dreamtalk_router.set_dreamtalk_service(None)


@pytest.fixture
def service():
    return _make_service()


@pytest.fixture
def client(service):
    """挂载 dreamtalk 路由并放行写端点鉴权的测试客户端。"""
    dreamtalk_router.set_dreamtalk_service(service)
    app = FastAPI()
    app.include_router(dreamtalk_router.router, prefix="/api")
    app.dependency_overrides[verify_admin_api_key] = lambda: True
    return TestClient(app)


@pytest.fixture
def raw_client(service):
    """不覆盖鉴权依赖的测试客户端（真实走 verify_admin_api_key）。"""
    dreamtalk_router.set_dreamtalk_service(service)
    app = FastAPI()
    app.include_router(dreamtalk_router.router, prefix="/api")
    return TestClient(app)


@pytest.fixture
def isolated_settings(monkeypatch, tmp_path):
    """把 UnifiedConfig 单例指向临时 config.json，避免污染真实配置。"""
    from server import config as config_module

    monkeypatch.setenv("CXO_CONFIG", str(tmp_path / "config.json"))
    config_module.Settings.reset()
    yield config_module.get_settings(), tmp_path / "config.json"
    config_module.Settings.reset()


def _create(client: TestClient, mode: str = "memory", agent_id: str = "default") -> dict:
    """创建一场会话并返回响应体。"""
    r = client.post(
        "/api/dreamtalk/sessions",
        params={"agent_id": agent_id},
        json={"mode": mode},
    )
    assert r.status_code == 200, r.text
    return r.json()


# ================================================================ ① health
class TestHealth:
    def test_health_disabled_when_no_service(self):
        app = FastAPI()
        app.include_router(dreamtalk_router.router, prefix="/api")
        r = TestClient(app).get("/api/dreamtalk/health")
        assert r.status_code == 200
        assert r.json() == {
            "status": "disabled",
            "enabled": False,
            "contract_version": "1.0",
            "sessions": 0,
        }

    def test_health_returns_service_status(self, client):
        r = client.get("/api/dreamtalk/health")
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "idle"
        assert body["enabled"] is True
        assert body["contract_version"] == "1.0"


# ================================================================ ② 入睡
class TestStartSession:
    def test_start_session_returns_view(self, client):
        body = _create(client, "memory")
        assert set(body) == {"session", "turns", "recall"}
        assert body["session"]["mode"] == "memory"
        assert body["session"]["agent_id"] == "default"
        assert [t["speaker"] for t in body["turns"]] == ["director", "dreamer"]

    def test_start_session_rejects_material_fields(self, client):
        r = client.post(
            "/api/dreamtalk/sessions",
            json={"mode": "memory", "day_memories": ["手写素材"]},
        )
        assert r.status_code == 422

    def test_start_session_invalid_mode_422(self, client):
        r = client.post("/api/dreamtalk/sessions", json={"mode": "lucid"})
        assert r.status_code == 422

    def test_start_session_memory_without_material_422(self):
        dreamtalk_router.set_dreamtalk_service(_make_service(with_material=False))
        app = FastAPI()
        app.include_router(dreamtalk_router.router, prefix="/api")
        app.dependency_overrides[verify_admin_api_key] = lambda: True
        r = TestClient(app).post("/api/dreamtalk/sessions", json={"mode": "memory"})
        assert r.status_code == 422


# ================================================================ ③④ 列表 / 详情
class TestSessionsRead:
    def test_list_sessions_without_turns(self, client):
        _create(client, "wild")
        r = client.get("/api/dreamtalk/sessions")
        assert r.status_code == 200
        items = r.json()["items"]
        assert len(items) == 1
        assert "turns" not in items[0]
        assert items[0]["mode"] == "wild"

    def test_get_session_returns_turns(self, client):
        session_id = _create(client, "memory")["session"]["id"]
        r = client.get(f"/api/dreamtalk/sessions/{session_id}")
        assert r.status_code == 200
        body = r.json()
        assert body["session"]["id"] == session_id
        assert [t["speaker"] for t in body["turns"]] == ["director", "dreamer"]


# ================================================================ ⑤⑥⑦⑧ 推进与摘要
class TestSessionFlow:
    def test_message_appends_awakened_then_round(self, client):
        session_id = _create(client, "memory")["session"]["id"]
        r = client.post(
            f"/api/dreamtalk/sessions/{session_id}/message",
            json={"content": "我伸手推开那扇门"},
        )
        assert r.status_code == 200
        speakers = [t["speaker"] for t in r.json()["turns"]]
        assert speakers[-3:] == ["awakened", "director", "dreamer"]

    def test_empty_message_only_advances(self, client):
        session_id = _create(client, "memory")["session"]["id"]
        r = client.post(f"/api/dreamtalk/sessions/{session_id}/message", json={})
        assert r.status_code == 200
        speakers = [t["speaker"] for t in r.json()["turns"]]
        assert "awakened" not in speakers
        assert speakers[-2:] == ["director", "dreamer"]

    def test_wake_returns_recall_and_duplicate_409(self, client):
        session_id = _create(client, "wild")["session"]["id"]
        r = client.post(f"/api/dreamtalk/sessions/{session_id}/wake")
        assert r.status_code == 200
        body = r.json()
        assert body["session"]["status"] == "ended"
        assert body["recall"] is not None
        assert len(body["recall"]["title"]) <= 12
        assert len(body["recall"]["summary"]) <= 120

        again = client.post(f"/api/dreamtalk/sessions/{session_id}/wake")
        assert again.status_code == 409

    def test_recall_excludes_turns(self, client):
        session_id = _create(client, "wild")["session"]["id"]
        client.post(f"/api/dreamtalk/sessions/{session_id}/wake")
        r = client.get(f"/api/dreamtalk/sessions/{session_id}/recall")
        assert r.status_code == 200
        body = r.json()
        assert set(body) == _RECALL_KEYS
        assert "turns" not in body

    def test_recall_before_wake_409(self, client):
        session_id = _create(client, "wild")["session"]["id"]
        r = client.get(f"/api/dreamtalk/sessions/{session_id}/recall")
        assert r.status_code == 409

    def test_list_recalls_excludes_turns(self, client):
        session_id = _create(client, "wild")["session"]["id"]
        client.post(f"/api/dreamtalk/sessions/{session_id}/wake")
        r = client.get("/api/dreamtalk/recall")
        assert r.status_code == 200
        items = r.json()["items"]
        assert [item["session_id"] for item in items] == [session_id]
        assert set(items[0]) == _RECALL_KEYS


# ================================================================ ⑨ 配置
class TestConfig:
    def test_get_config_returns_defaults(self, client, isolated_settings):
        r = client.get("/api/dreamtalk/config")
        assert r.status_code == 200
        body = r.json()
        assert body["enabled"] is True
        assert body["model"] == "dream"
        assert body["max_rounds"] == 8
        assert body["db_filename"] == "dreamtalk.db"

    def test_put_config_valid_persists_and_roundtrip(self, client, isolated_settings):
        settings, cfg_path = isolated_settings
        import json

        r = client.put("/api/dreamtalk/config", json={"max_rounds": 5})
        assert r.status_code == 200
        assert r.json()["max_rounds"] == 5
        # 未提交字段保留默认（深度合并 + 自动补齐）
        assert r.json()["model"] == "dream"
        assert settings.config.dreamtalk.max_rounds == 5
        persisted = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert persisted["dreamtalk"]["max_rounds"] == 5
        assert client.get("/api/dreamtalk/config").json()["max_rounds"] == 5

    def test_put_config_unknown_field_422(self, client, isolated_settings):
        r = client.put("/api/dreamtalk/config", json={"unknown_field": 1})
        assert r.status_code == 422

    def test_put_config_out_of_range_422(self, client, isolated_settings):
        r = client.put("/api/dreamtalk/config", json={"max_rounds": 0})
        assert r.status_code == 422


# ================================================================ ⑩ 鉴权
class TestAuth:
    def test_write_endpoints_require_api_key(self, raw_client):
        assert raw_client.post("/api/dreamtalk/sessions", json={"mode": "wild"}).status_code == 403
        assert raw_client.post("/api/dreamtalk/sessions/s1/message", json={}).status_code == 403
        assert raw_client.post("/api/dreamtalk/sessions/s1/wake").status_code == 403
        assert raw_client.put("/api/dreamtalk/config", json={}).status_code == 403

    def test_read_endpoints_stay_open(self, raw_client):
        assert raw_client.get("/api/dreamtalk/health").status_code == 200
        assert raw_client.get("/api/dreamtalk/sessions").status_code == 200
        assert raw_client.get("/api/dreamtalk/recall").status_code == 200


# ================================================================ ⑪⑫ 404 / 503
class TestErrorSemantics:
    def test_missing_session_404(self, client):
        assert client.get("/api/dreamtalk/sessions/missing").status_code == 404
        assert client.post("/api/dreamtalk/sessions/missing/message", json={}).status_code == 404
        assert client.post("/api/dreamtalk/sessions/missing/wake").status_code == 404
        assert client.get("/api/dreamtalk/sessions/missing/recall").status_code == 404

    def test_service_unavailable_503(self):
        app = FastAPI()
        app.include_router(dreamtalk_router.router, prefix="/api")
        app.dependency_overrides[verify_admin_api_key] = lambda: True
        c = TestClient(app)
        assert c.get("/api/dreamtalk/sessions").status_code == 503
        r = c.post("/api/dreamtalk/sessions", json={"mode": "wild"})
        assert r.status_code == 503
        assert r.json()["detail"] == "梦境服务不可用"
