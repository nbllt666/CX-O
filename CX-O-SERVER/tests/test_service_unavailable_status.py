"""「服务未装配」错误码一致性测试（表 E 失真簇 I-13 / I-14）+ 配置回显真值（I-05/I-07）。

背景：`get_memory_manager()` / `get_acp_manager()` 在服务未装配时抛 503，但这些路由
把整个函数体包在 `except Exception` 中，导致 503 被**吞成 500**，前端无法区分
「未装配（可重试/未就绪）」与「真故障」。

本文件锁定两组口径：
1. 四个端点的错误码：GET /vector/status、GET /vector/stats、GET /stats、GET /acp/stats
   → 未装配 = **503**（不许 500）；正常装配 = 200。
2. 四个配置端点必须带 `effective` 真值段（GET /danmaku/config、GET /vad/config、
   GET /firewall/config、GET /firewall/v3/config）——表 E 里它们曾是「200 但静态默认」
   的死节，`effective` 是运行期唯一真值的出口。

构造方式：注入空 `ServiceState()`（各 manager 均为 None），即「服务未装配」态；
正常路径用最小假对象覆盖同一 state，验证修复没有把正常路径也变成 503。

运行：python -m pytest tests/test_service_unavailable_status.py -v
"""
import json
import sqlite3
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.dependencies import ServiceState, set_service_state
from server.api.routers import acp as acp_router_mod
from server.api.routers import config as config_router_mod
from server.api.routers import stats as stats_router_mod
from server.api.routers import vector as vector_router_mod


# --------------------------------------------------------------------------- #
# 假对象
# --------------------------------------------------------------------------- #
class FakeVectorStore:
    """最小向量库替身：满足 status / stats 两个端点的调用面。"""

    def is_available(self) -> bool:
        return True

    def get_collection_info(self) -> dict:
        return {"count": 2}


class FakeMemoryManager:
    """最小记忆管理器替身：带向量库 + 内存 sqlite 连接，供正常路径断言 200。"""

    def __init__(self, vector_store=None):
        self._vector_store = vector_store
        self._vector_store_config = {"backend": "chroma"}

    def search_memories(self, limit: int = 100):
        return []

    def _get_connection(self):
        """返回内存库连接（建最小 memories 表，供 /stats 的 COUNT 查询）。"""
        conn = sqlite3.connect(":memory:")
        conn.execute(
            "CREATE TABLE memories (id INTEGER PRIMARY KEY, is_deleted BOOLEAN, archived_at TEXT)"
        )
        return conn


class FakeACPManager:
    """最小 ACP 管理器替身：仅实现 /acp/stats 依赖的 get_statistics。"""

    async def get_statistics(self) -> dict:
        return {"agents": 0, "messages": 0}


# --------------------------------------------------------------------------- #
# 夹具
# --------------------------------------------------------------------------- #
@pytest.fixture
def unavailable_client():
    """四个端点挂在同一 app 上，服务状态为「全部未装配」。"""
    set_service_state(ServiceState())
    app = FastAPI()
    app.include_router(vector_router_mod.router)
    app.include_router(stats_router_mod.router)
    app.include_router(acp_router_mod.router)
    return TestClient(app)


@pytest.fixture
def available_client():
    """四个端点挂在同一 app 上，服务状态为「已装配假对象」。"""
    state = ServiceState()
    state.memory_manager = FakeMemoryManager(FakeVectorStore())
    state.acp_manager = FakeACPManager()
    set_service_state(state)
    app = FastAPI()
    app.include_router(vector_router_mod.router)
    app.include_router(stats_router_mod.router)
    app.include_router(acp_router_mod.router)
    return TestClient(app)


# --------------------------------------------------------------------------- #
# 未装配 → 503（不得 500）
# --------------------------------------------------------------------------- #
class TestUnavailableIs503:
    @pytest.mark.parametrize(
        "path",
        ["/vector/status", "/vector/stats", "/stats", "/acp/stats"],
    )
    def test_unavailable_returns_503(self, unavailable_client, path):
        r = unavailable_client.get(path)
        assert r.status_code == 503, f"{path} 应为 503（未装配），实得 {r.status_code}: {r.text}"


# --------------------------------------------------------------------------- #
# 已装配 → 200（修复不得误伤正常路径）
# --------------------------------------------------------------------------- #
class TestAvailableStays200:
    def test_vector_status_200(self, available_client):
        r = available_client.get("/vector/status")
        assert r.status_code == 200
        assert r.json()["vector_status"]["connected"] is True

    def test_vector_stats_200(self, available_client):
        r = available_client.get("/vector/stats")
        assert r.status_code == 200
        assert r.json()["stats"]["total_vectors"] == 2

    def test_stats_200(self, available_client):
        r = available_client.get("/stats")
        assert r.status_code == 200
        assert r.json()["status"] == "success"

    def test_acp_stats_200(self, available_client):
        r = available_client.get("/acp/stats")
        assert r.status_code == 200
        assert r.json()["statistics"]["agents"] == 0


# --------------------------------------------------------------------------- #
# 配置回显真值：四个 config 端点必须带 effective（表 E「200 但静态默认」死节）
# --------------------------------------------------------------------------- #
class FakeMeetDanmakuSource:
    """`meeting.danmaku_source` 替身（弹幕源唯一真源）。"""

    type = "bilibili"
    host = "live.bilibili.com"
    port = 443
    room_id = "12345"
    websocket_url = "wss://live.bilibili.com/sub"


class FakeUnifiedConfig:
    """最小 `UnifiedConfig` 替身：仅提供四个只读端点读取的节。"""

    def __init__(self):
        self.meeting = SimpleNamespace(danmaku_source=FakeMeetDanmakuSource())


class FakeConfigSettings:
    def __init__(self):
        self.config = FakeUnifiedConfig()


@pytest.fixture
def config_client(monkeypatch, tmp_path):
    """config 路由客户端：隔离 settings.json 读路径（tmp_path）+ 注入配置替身。"""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config_router_mod, "_PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(config_router_mod, "get_settings", lambda: FakeConfigSettings())
    app = FastAPI()
    app.include_router(config_router_mod.router)
    return TestClient(app, raise_server_exceptions=True)


class TestConfigEndpointsExposeEffective:
    @pytest.mark.parametrize(
        "path",
        [
            "/danmaku/config",
            "/vad/config",
            "/firewall/config",
            "/firewall/v3/config",
        ],
    )
    def test_effective_present(self, config_client, path):
        r = config_client.get(path)
        assert r.status_code == 200, f"{path} 应 200，实得 {r.status_code}: {r.text}"
        config = r.json()["config"]
        assert "effective" in config, f"{path} 缺 effective 真值段（假开关）"
        assert isinstance(config["effective"], dict) and config["effective"]

    def test_danmaku_effective_reads_unified_config(self, config_client):
        """`effective` 取自 `meeting.danmaku_source`（非 legacy 回显）。"""
        effective = config_client.get("/danmaku/config").json()["config"]["effective"]
        assert effective["type"] == "bilibili"
        assert effective["room_id"] == "12345"
        assert effective["source"] == "meeting.danmaku_source"

    def test_vad_effective_falls_back_to_builtin(self, config_client):
        """settings.json 缺 `services.vad.parallel` → 内置默认并如实标注来源。"""
        effective = config_client.get("/vad/config").json()["config"]["effective"]
        assert set(effective) == {"parallel", "parallel_source"}
        assert "builtin_default" in effective["parallel_source"]
        assert effective["parallel"]["mode"] == "hybrid"

    def test_vad_effective_reads_settings_parallel(self, config_client, tmp_path):
        """settings.json 存在 `services.vad.parallel` → 真值取自该节（写回位可观测）。"""
        cfg_dir = tmp_path / "config"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        (cfg_dir / "settings.json").write_text(
            json.dumps({"services": {"vad": {"parallel": {"mode": "veto", "energy_threshold": 800}}}}),
            encoding="utf-8",
        )
        effective = config_client.get("/vad/config").json()["config"]["effective"]
        assert effective["parallel_source"] == "config/settings.json#services.vad.parallel"
        assert effective["parallel"]["mode"] == "veto"
        assert effective["parallel"]["energy_threshold"] == 800

    def test_firewall_effective_is_runtime_or_explicitly_unavailable(self, config_client):
        """firewall effective：要么取到单例真值，要么显式 `unavailable`（不得静默缺席）。"""
        effective = config_client.get("/firewall/config").json()["config"]["effective"]
        assert "source" in effective
        if effective["source"] == "unavailable":
            assert effective["enabled"] is None
        else:
            assert set(effective) >= {
                "enabled",
                "max_messages_per_second",
                "max_messages_per_minute",
                "duplicate_threshold",
                "duplicate_window_seconds",
                "max_message_length",
                "blocklist_size",
            }

    def test_firewall_v3_effective_four_sections(self, config_client):
        """firewall/v3 effective：四段（interrupt/bite/canary/suspect）或显式 unavailable。"""
        effective = config_client.get("/firewall/v3/config").json()["config"]["effective"]
        assert "source" in effective
        if effective["source"] != "unavailable":
            assert set(effective) >= {"interrupt", "bite", "canary", "suspect"}
