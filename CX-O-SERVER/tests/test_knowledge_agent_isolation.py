"""CX-O 模块11 独立知识库 Agent 隔离与存储边界测试（Task 10）。

覆盖上游 CXHMS `tests/e2e/test_knowledge_agent_isolation.py` 的 3 个场景：
1. `agent_a` / `agent_b` 上传后文档列表互相隔离、`default` 为空、交叉查询 404、
   检索不跨 agent 泄漏；
2. `_cleanup_agent_knowledge("agent_cleanup")` 删除 db（含 -wal/-shm）与文件目录，
   重复调用幂等；
3. `_cleanup_agent_knowledge("default")` 不删除 default 文档。

隔离与依赖说明：本文件自建 fixture（不依赖上游全局 `client`），`db_dir` /
`files_dir` 指向 `tmp_path`，关闭向量（`vector_enabled=False`），保留 FTS，
不依赖 Weaviate / ffmpeg / faster-whisper。清理函数读取全局 `_resolve_state()`，
因此 fixture 内 `set_service_state(state)` 且 `registry.config` 的 db/files 路径
均落在 `tmp_path`。路由级鉴权通过 `dependency_overrides[verify_admin_api_key]` 放行。

运行方式（在 c:/CX-O/CX-O-SERVER 下）：
    python -m pytest tests/test_knowledge_agent_isolation.py -q
"""

import json
import os
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import server.dependencies as deps
from server.api.exceptions import core_exception_handler
from server.api.routers import knowledge
from server.api.routers.admin import verify_admin_api_key
from server.api.routers.agents import _cleanup_agent_knowledge
from server.core.exceptions import CoreException
from server.core.knowledge import KnowledgeRegistry
from server.core.knowledge.config import resolve_project_path
from server.core.knowledge.manager import safe_agent_id
from server.core.knowledge.vector_index import KnowledgeVectorIndex

KNOWLEDGE = "/api/knowledge"


# --------------------------------------------------------------------------- #
# fixtures 与辅助
# --------------------------------------------------------------------------- #
@pytest.fixture
def registry(tmp_path):
    """构造指向临时目录的知识库注册表（关闭向量，保留 FTS）。"""
    registry = KnowledgeRegistry(
        {
            "db_dir": str(tmp_path / "data"),
            "files_dir": str(tmp_path / "files"),
            "vector_enabled": False,
            "fts_enabled": True,
            "max_document_size_mb": 1,
            "collection_prefix": "CXOKnowledge",
        },
        embedding_model=None,
    )
    yield registry
    registry.close_all()


@pytest.fixture
def client(registry):
    """裸 FastAPI 应用 + knowledge 路由，注入注册表与鉴权放行。"""
    app = FastAPI()
    app.add_exception_handler(CoreException, core_exception_handler)
    app.include_router(knowledge.router, prefix="/api")

    state = deps.ServiceState()
    state.knowledge_registry = registry
    app.state.services = state
    deps.set_service_state(state)
    app.dependency_overrides[verify_admin_api_key] = lambda: True

    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        deps.set_service_state(deps.ServiceState())


def _upload(client, agent_id: str, filename: str, text: str):
    """以 multipart 上传纯文本文档到指定 agent。"""
    return client.post(
        f"{KNOWLEDGE}/upload",
        files={"file": (filename, text.encode("utf-8"), "text/plain")},
        data={"agent_id": agent_id, "tags": json.dumps(["isolation"])},
    )


def _wait_parsed(
    client, agent_id: str, document_id: str, timeout: float = 5.0
) -> dict:
    """轮询文档直到进入终态（parsed/failed/unsupported）。"""
    deadline = time.time() + timeout
    latest: dict = {}
    while time.time() < deadline:
        response = client.get(
            f"{KNOWLEDGE}/documents/{document_id}", params={"agent_id": agent_id}
        )
        assert response.status_code == 200, response.text
        latest = response.json()
        if latest.get("parse_status") in ("parsed", "failed", "unsupported"):
            return latest
        time.sleep(0.05)
    pytest.fail(f"文档 {document_id} 未在 {timeout}s 内完成解析: {latest}")


# --------------------------------------------------------------------------- #
# 1. agent_a / agent_b 文档与检索隔离
# --------------------------------------------------------------------------- #
def test_agent_a_and_b_are_isolated(client):
    upload_a = _upload(client, "agent_a", "a.txt", "ALPHA_ONLY agent A 的专属知识")
    upload_b = _upload(client, "agent_b", "b.txt", "ZZZQQQ agent B 的专属知识")
    assert upload_a.status_code == 200, upload_a.text
    assert upload_b.status_code == 200, upload_b.text
    document_a = upload_a.json()["document_id"]
    document_b = upload_b.json()["document_id"]
    _wait_parsed(client, "agent_a", document_a)
    _wait_parsed(client, "agent_b", document_b)

    docs_a = client.get(f"{KNOWLEDGE}/documents", params={"agent_id": "agent_a"}).json()
    docs_b = client.get(f"{KNOWLEDGE}/documents", params={"agent_id": "agent_b"}).json()
    docs_default = client.get(f"{KNOWLEDGE}/documents").json()

    assert {row["document_id"] for row in docs_a["documents"]} == {document_a}
    assert {row["document_id"] for row in docs_b["documents"]} == {document_b}
    assert docs_default["documents"] == []

    # 交叉查询返回 404（不同 SQLite 库）
    assert (
        client.get(
            f"{KNOWLEDGE}/documents/{document_b}", params={"agent_id": "agent_a"}
        ).status_code
        == 404
    )
    assert (
        client.get(
            f"{KNOWLEDGE}/documents/{document_a}", params={"agent_id": "agent_b"}
        ).status_code
        == 404
    )

    # 检索不跨 agent 泄漏（查询串与 agent A 文档无共享 trigram）
    hits_a_cross = client.post(
        f"{KNOWLEDGE}/search",
        json={"agent_id": "agent_a", "query": "ZZZQQQ", "top_k": 5},
    ).json()["hits"]
    assert hits_a_cross == []
    # 各自查自己的专属词仍可召回（FTS/LIKE 降级路径均可）
    hits_b_own = client.post(
        f"{KNOWLEDGE}/search",
        json={"agent_id": "agent_b", "query": "ZZZQQQ", "top_k": 5},
    ).json()["hits"]
    assert any(hit["item_id"] for hit in hits_b_own)


# --------------------------------------------------------------------------- #
# 2. 非 default agent 清理：删除存储 + 幂等
# --------------------------------------------------------------------------- #
def test_cleanup_removes_agent_storage_and_is_idempotent(client):
    uploaded = _upload(client, "agent_cleanup", "cleanup.txt", "待清理的 agent 知识")
    assert uploaded.status_code == 200, uploaded.text
    _wait_parsed(client, "agent_cleanup", uploaded.json()["document_id"])

    registry = client.app.state.services.knowledge_registry
    safe = safe_agent_id("agent_cleanup")
    db_path = os.path.join(
        resolve_project_path(str(registry.config["db_dir"])),
        f"{registry.config['db_filename_prefix']}_{safe}.db",
    )
    files_root = os.path.join(
        resolve_project_path(str(registry.config["files_dir"])), safe
    )
    assert os.path.exists(db_path)
    assert os.path.isdir(files_root)

    _cleanup_agent_knowledge("agent_cleanup")
    assert not os.path.exists(db_path)
    assert not os.path.exists(f"{db_path}-wal")
    assert not os.path.exists(f"{db_path}-shm")
    assert not os.path.exists(files_root)

    # 幂等：重复清理不抛异常
    _cleanup_agent_knowledge("agent_cleanup")
    assert not os.path.exists(db_path)
    assert not os.path.exists(files_root)


# --------------------------------------------------------------------------- #
# 3. default agent 受保护：清理不出手
# --------------------------------------------------------------------------- #
def test_cleanup_protects_default_agent(client):
    uploaded = _upload(client, "default", "keep.txt", "default agent 必须被保留的知识")
    assert uploaded.status_code == 200, uploaded.text
    document_id = uploaded.json()["document_id"]
    _wait_parsed(client, "default", document_id)

    registry = client.app.state.services.knowledge_registry
    db_path = os.path.join(
        resolve_project_path(str(registry.config["db_dir"])),
        f"{registry.config['db_filename_prefix']}.db",
    )
    files_root = os.path.join(
        resolve_project_path(str(registry.config["files_dir"])), "default"
    )
    assert os.path.exists(db_path)
    assert os.path.isdir(files_root)

    _cleanup_agent_knowledge("default")

    assert os.path.exists(db_path)
    assert os.path.isdir(files_root)
    documents = client.get(f"{KNOWLEDGE}/documents").json()["documents"]
    assert any(row["document_id"] == document_id for row in documents)


# --------------------------------------------------------------------------- #
# 4. registry 缺失（重启后未访问过的 agent）仍清理 db/文件与 collection
# --------------------------------------------------------------------------- #
def test_cleanup_without_registry_still_removes_files_and_collection(
    tmp_path, monkeypatch
):
    db_dir = tmp_path / "data"
    files_dir = tmp_path / "files"
    db_dir.mkdir()
    (files_dir / "agent_orphan").mkdir(parents=True)

    config = {
        "db_dir": str(db_dir),
        "db_filename_prefix": "knowledge",
        "files_dir": str(files_dir),
        "collection_prefix": "CXOKnowledge",
        "vector_enabled": False,
        "fts_enabled": True,
        "max_document_size_mb": 1,
    }
    monkeypatch.setattr(
        "server.core.knowledge.config.load_knowledge_config",
        lambda *args, **kwargs: dict(config),
    )

    calls: list[str] = []

    def fake_delete_agent_collection(self, agent_id):
        calls.append(agent_id)
        return True

    monkeypatch.setattr(
        KnowledgeVectorIndex, "delete_agent_collection", fake_delete_agent_collection
    )

    # 模拟重启后注册表尚未懒创建的场景
    state = deps.ServiceState()
    state.knowledge_registry = None
    deps.set_service_state(state)
    try:
        db_path = os.path.join(str(db_dir), "knowledge_agent_orphan.db")
        for suffix in ("", "-wal", "-shm"):
            with open(f"{db_path}{suffix}", "w", encoding="utf-8") as handle:
                handle.write("orphan")
        keep_file = files_dir / "agent_orphan" / "keep.txt"
        keep_file.write_text("orphan", encoding="utf-8")

        _cleanup_agent_knowledge("agent_orphan")
    finally:
        deps.set_service_state(deps.ServiceState())

    for suffix in ("", "-wal", "-shm"):
        assert not os.path.exists(f"{db_path}{suffix}")
    assert not os.path.exists(str(files_dir / "agent_orphan"))
    assert calls == ["agent_orphan"]


# --------------------------------------------------------------------------- #
# 5. manager 未缓存时 collection 删除不依赖 close_agent
# --------------------------------------------------------------------------- #
def test_cleanup_deletes_collection_when_manager_not_cached(tmp_path, monkeypatch):
    registry = KnowledgeRegistry(
        {
            "db_dir": str(tmp_path / "data"),
            "files_dir": str(tmp_path / "files"),
            "vector_enabled": False,
            "fts_enabled": True,
            "max_document_size_mb": 1,
            "collection_prefix": "CXOKnowledge",
        },
        embedding_model=None,
    )

    calls: list[str] = []

    def fake_delete_agent_collection(self, agent_id):
        calls.append(agent_id)
        return True

    monkeypatch.setattr(
        KnowledgeVectorIndex, "delete_agent_collection", fake_delete_agent_collection
    )

    state = deps.ServiceState()
    state.knowledge_registry = registry
    deps.set_service_state(state)
    try:
        # 关键前置：manager 从未被懒创建（缓存为空）
        assert registry._managers == {}
        safe = safe_agent_id("agent_uncached")
        db_dir = resolve_project_path(str(registry.config["db_dir"]))
        os.makedirs(db_dir, exist_ok=True)
        files_root = os.path.join(
            resolve_project_path(str(registry.config["files_dir"])), safe
        )
        os.makedirs(files_root, exist_ok=True)
        db_path = os.path.join(
            db_dir, f"{registry.config['db_filename_prefix']}_{safe}.db"
        )
        for suffix in ("", "-wal", "-shm"):
            with open(f"{db_path}{suffix}", "w", encoding="utf-8") as handle:
                handle.write("uncached")
        with open(os.path.join(files_root, "keep.txt"), "w", encoding="utf-8") as handle:
            handle.write("uncached")

        _cleanup_agent_knowledge("agent_uncached")

        assert registry._managers == {}
        for suffix in ("", "-wal", "-shm"):
            assert not os.path.exists(f"{db_path}{suffix}")
        assert not os.path.exists(files_root)
        assert calls == ["agent_uncached"]
    finally:
        deps.set_service_state(deps.ServiceState())
        registry.close_all()
