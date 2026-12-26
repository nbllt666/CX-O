"""响应模型契约测试（对账表 A-2 / A-3 / I-18：「响应模型契约无实现」收尾）。

锁定两件事：
1. `server/api/routers/vision.py` 与 `server/api/routers/tuner.py` 的端点**确实挂了
   `response_model=`**（OpenAPI 里能查到对应模型名，不是只写在 docstring 里）；
2. 真实返回包含契约声明的字段（`public/interface_stub/vision.pyi` /
   `cxo_tuner.pyi` 同名模型），且字段集与现状一致（不新增噪声键）。

运行：python -m pytest tests/test_api_response_models.py -q
"""
import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.api.routers import tuner as tuner_mod
from server.api.routers import vision as vision_mod
from server.api.routers.admin import verify_admin_api_key


# --------------------------------------------------------------------------- #
# vision：POST /vision/clip
# --------------------------------------------------------------------------- #
class _VisionQueue:
    """替身队列：记录入队，可配置 pending/dropped。"""

    def __init__(self, enqueue_result=True, pending=0, dropped=0):
        self.enqueued = []
        self.enqueue_result = enqueue_result
        self._pending = pending
        self.dropped_count = dropped

    def enqueue(self, item):
        self.enqueued.append(item)
        return self.enqueue_result

    def pending_count(self):
        return self._pending

    def is_ready(self):
        return True


def _vision_settings(enabled=True, frame_filter_enabled=False):
    return SimpleNamespace(
        config=SimpleNamespace(
            vision_enhanced=SimpleNamespace(
                enabled=enabled,
                clip_max_sec=10,
                frame_filter_enabled=frame_filter_enabled,
            ),
            face_match=SimpleNamespace(enabled=False),
        )
    )


@pytest.fixture
def vision_client(monkeypatch, tmp_path):
    """视觉路由客户端（假配置 + 假队列 + 临时区隔离）。"""
    queue = _VisionQueue(pending=1, dropped=3)
    monkeypatch.setattr(vision_mod, "get_settings", lambda: _vision_settings())
    monkeypatch.setattr(vision_mod, "vision_clip_queue", queue)
    monkeypatch.setattr(vision_mod, "_vision_tmp_dir", lambda: tmp_path)
    vision_mod.reset_vision_guard()
    app = FastAPI()
    app.include_router(vision_mod.router)
    yield TestClient(app), queue
    vision_mod.reset_vision_guard()


def _post_clip(client):
    return client.post(
        "/vision/clip",
        files={"clip": ("c.mp4", b"data", "video/mp4")},
        data={"event_type": "person", "ts": "100.5", "source": "camera"},
    )


class TestVisionClipResponseModel:
    def test_response_contains_contract_fields(self, vision_client):
        """契约字段 accepted/clip_id/pending/dropped 全部出现在 data 段。"""
        client, queue = vision_client
        r = _post_clip(client)
        assert r.status_code == 200
        data = r.json()["data"]
        assert data["accepted"] is True
        assert isinstance(data["clip_id"], str) and data["clip_id"]
        assert data["pending"] == 1
        assert data["dropped"] == 3
        assert set(data) == {"accepted", "clip_id", "pending", "dropped"}
        assert len(queue.enqueued) == 1

    def test_disabled_only_accepted(self, vision_client, monkeypatch):
        """enabled=false：只返回 accepted=false（其余契约字段补 null，不伪造值）。"""
        client, _ = vision_client
        monkeypatch.setattr(vision_mod, "get_settings", lambda: _vision_settings(enabled=False))
        data = _post_clip(client).json()["data"]
        assert data["accepted"] is False
        assert data["clip_id"] is None
        assert data["pending"] is None
        assert data["dropped"] is None

    def test_openapi_declares_response_model(self, vision_client):
        client, _ = vision_client
        schema = json.dumps(client.app.openapi(), ensure_ascii=False)
        assert "VisionClipResponse" in schema


# --------------------------------------------------------------------------- #
# vision：POST /vision/frame
# --------------------------------------------------------------------------- #
class _FakeFrameFilter:
    def __init__(self):
        self.decision = SimpleNamespace(
            action="forward", summary="s", reason="r", importance="medium", degraded=False
        )

    async def filter_frame(self, image_b64, **kwargs):
        return self.decision


class TestVisionFrameResponseModel:
    def test_disabled_keeps_three_keys(self, vision_client):
        """filter off：仍只返回 action/filter_active/degraded（exclude_unset 保持现状）。"""
        client, _ = vision_client
        r = client.post(
            "/vision/frame",
            json={"image": "data:image/jpeg;base64,QUJD", "agent_id": "a1", "source": "screen"},
        )
        assert r.status_code == 200
        assert r.json() == {"action": "forward", "filter_active": False, "degraded": False}

    def test_enabled_returns_all_contract_fields(self, vision_client, monkeypatch):
        """filter on：契约七字段齐备（含 None 值字段）。"""
        client, _ = vision_client
        monkeypatch.setattr(vision_mod, "get_settings", lambda: _vision_settings(frame_filter_enabled=True))
        monkeypatch.setattr(vision_mod, "get_frame_filter", lambda: _FakeFrameFilter())
        r = client.post(
            "/vision/frame",
            json={"image": "data:image/jpeg;base64,QUJD", "agent_id": "a1", "source": "screen"},
        )
        assert r.status_code == 200
        body = r.json()
        assert set(body) == {
            "action", "summary", "reason", "importance", "degraded", "face_labels", "filter_active",
        }
        assert body["filter_active"] is True
        assert body["face_labels"] is None

    def test_openapi_declares_response_model(self, vision_client):
        client, _ = vision_client
        assert "FilterFrameResponse" in json.dumps(client.app.openapi(), ensure_ascii=False)


# --------------------------------------------------------------------------- #
# tuner：9 个代理响应模型
# --------------------------------------------------------------------------- #
class _FakeEvolution:
    enabled = True
    host = "http://mock-tuner:8310"
    timeout = 10
    lora_enabled = True

    def model_dump(self):
        return {"enabled": True, "host": self.host, "timeout": 10, "lora_enabled": True}


class _FakeConfig:
    evolution = _FakeEvolution()
    llm = SimpleNamespace(host="http://localhost:11434", port=8000)


def _upstream_handler(request: httpx.Request):
    """上游 CXO-Tuner 响应替身（形状对齐 tuner/api/routes.py 的 response_model）。"""
    path = request.url.path
    if path.endswith("/api/v1/dataset/stats"):
        return httpx.Response(200, json={
            "total": 5,
            "source_breakdown": {"judge": 3},
            "positive_ratio": 0.6,
            "negative_ratio": 0.4,
            "anchor_count": 1,
        })
    if path.endswith("/api/v1/feedback"):
        return httpx.Response(200, json={"feedback_id": "f1", "accepted": True, "reason": "ok"})
    if path.endswith("/api/v1/train/trigger") or path.endswith("/api/v1/train/status"):
        return httpx.Response(200, json={
            "job_id": "j1", "status": "running", "progress": 0.0,
            "loss_curve": [], "memory_usage_mb": 0, "error": None,
        })
    if path.endswith("/api/v1/adapters"):
        return httpx.Response(200, json=[{
            "id": "a1", "name": "n", "created_at": "2026-12-26T00:00:00Z",
            "base_model": "m", "epochs": 1, "size_bytes": 10,
        }])
    if path.endswith("/api/v1/judge/build"):
        return httpx.Response(200, json={"built": 2, "skipped": 1, "total_samples": 3, "audit": []})
    return httpx.Response(200, json={"deleted": True})


def _down_handler(request: httpx.Request):
    raise httpx.ConnectError("down", request=request)


def _tuner_client(handler) -> TestClient:
    """构造挂 mock transport 的 TunerClient（跳过构造函数，避免默认 httpx 建连开销）。"""
    client = tuner_mod.TunerClient.__new__(tuner_mod.TunerClient)
    client.base_url = "http://mock-tuner:8310"
    client.timeout = 10
    client._max_retries = 1
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=10)
    client._owns_client = True
    return client


@pytest.fixture
def tuner_env(monkeypatch):
    """返回 (构造器, monkeypatch)：构造器接收上游 handler 返回 TestClient。"""
    async def _fake_apply_section(*args, **kwargs):
        return {"applied": True}

    monkeypatch.setattr(tuner_mod, "get_config", lambda: _FakeConfig)
    monkeypatch.setattr("server.config.get_settings", lambda: SimpleNamespace(config=_FakeConfig))
    monkeypatch.setattr("server.config_hot_reload.apply_section", _fake_apply_section)

    def _build(handler=_upstream_handler):
        app = FastAPI()
        app.include_router(tuner_mod.router, prefix="/api")
        app.dependency_overrides[verify_admin_api_key] = lambda: True
        app.state.tuner_client = _tuner_client(handler)
        return TestClient(app)

    return _build


class TestTunerResponseModels:
    def test_stats_contains_contract_fields(self, tuner_env):
        body = tuner_env().get("/api/v1/tuner/stats").json()
        assert body["status"] == "success"
        assert set(body) == {"status", "stats"}
        assert set(body["stats"]) >= {
            "total", "source_breakdown", "positive_ratio", "negative_ratio", "anchor_count",
        }
        assert body["stats"]["total"] == 5

    def test_stats_degraded_default_shape(self, tuner_env):
        body = tuner_env(_down_handler).get("/api/v1/tuner/stats").json()
        assert body["status"] == "degraded"
        assert body["stats"] == {
            "total": 0, "source_breakdown": {}, "positive_ratio": 0.0,
            "negative_ratio": 0.0, "anchor_count": 0,
        }

    def test_conversations_shape(self, tuner_env):
        body = tuner_env().get("/api/v1/tuner/conversations?limit=5").json()
        assert body["status"] == "success"
        assert isinstance(body["conversations"], list)

    def test_feedback_forward_shape(self, tuner_env):
        body = tuner_env().post("/api/v1/tuner/feedback", json={
            "prompt": "p", "response_chosen": "c", "response_rejected": "r",
            "source": "judge", "timestamp": "2026-12-26T00:00:00Z",
        }).json()
        assert body["status"] == "success"
        assert body["forwarded"] is True
        assert body["feedback"]["feedback_id"] == "f1"

    def test_train_trigger_and_status_shape(self, tuner_env):
        c = tuner_env()
        trigger = c.post("/api/v1/tuner/train/trigger", json={"epochs": 1}).json()
        assert trigger["status"] == "success"
        assert trigger["train"]["job_id"] == "j1"
        status = c.get("/api/v1/tuner/train/status?job_id=j1").json()
        assert status["train"]["status"] == "running"

    def test_adapters_list_and_delete_shape(self, tuner_env):
        c = tuner_env()
        listed = c.get("/api/v1/tuner/adapters").json()
        assert listed["status"] == "success"
        assert listed["adapters"][0]["id"] == "a1"
        deleted = c.delete("/api/v1/tuner/adapters/a1").json()
        assert set(deleted) == {"status", "deleted", "adapter_id"}
        assert deleted["adapter_id"] == "a1"

    def test_apply_adapter_shape(self, tuner_env):
        body = tuner_env().post("/api/v1/tuner/adapters/a1/apply").json()
        assert set(body) == {"adapter_id", "applied", "detail", "lora_enabled", "rollback"}
        assert body["adapter_id"] == "a1"
        assert body["lora_enabled"] is True

    def test_judge_build_shape(self, tuner_env):
        body = tuner_env().post("/api/v1/tuner/judge/build", json={
            "samples": [{"prompt": "p", "responses": ["a", "b"]}],
        }).json()
        assert set(body) == {"status", "judge"}
        assert body["judge"]["built"] == 2

    def test_openapi_declares_proxy_models(self, tuner_env):
        schema = json.dumps(tuner_env().app.openapi(), ensure_ascii=False)
        for name in (
            "DatasetStatsResponse", "ConversationsResponse", "FeedbackForwardResponse",
            "TrainStatusResponse", "AdapterListResponse", "AdapterDeleteResponse",
            "ApplyAdapterResponse", "JudgeBuildProxyResponse",
        ):
            assert name in schema, f"OpenAPI 未声明 {name}（response_model 未挂上）"
