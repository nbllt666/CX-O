"""模块11 独立知识库 API 路由测试（`/api/knowledge/*`）。

覆盖：健康标志、上传→后台解析→详情预览/分块数、SHA-256 去重、经验写入→列表→
检索（fallback=true）→删除、文档删除、415 MIME 拦截、413 体积拦截、422 表单校验、
404、未装配注册表时 503，以及 Agent 删除联动清理知识库资源。

隔离与依赖说明：`db_dir` / `files_dir` 指向 `tmp_path`，关闭向量
（`vector_enabled=False`），不依赖 Weaviate / ffmpeg / faster-whisper。
路由级鉴权通过 `dependency_overrides[verify_admin_api_key]` 放行。

运行方式（在 c:/CX-O/CX-O-SERVER 下）：
    python -m pytest tests/test_knowledge_api.py -q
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
from server.core.exceptions import CoreException
from server.core.knowledge import KnowledgeRegistry
from server.core.knowledge.manager import safe_agent_id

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


def _files_root(client, agent_id: str = "default") -> str:
    """返回指定 agent 的知识库文件目录。"""
    manager = client.app.state.services.knowledge_registry.get_manager(agent_id)
    return manager.files_root


def _list_files(client, agent_id: str = "default") -> list:
    """列出 agent 知识库目录下的文件（用于断言失败路径不落盘）。"""
    root = _files_root(client, agent_id)
    return sorted(os.listdir(root)) if os.path.isdir(root) else []


def _wait_parsed(
    client, document_id: str, timeout: float = 5.0, agent_id: str = "default"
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


def _upload(client, filename: str, payload: bytes, mime: str, agent_id: str = "default"):
    """以 multipart 上传文件。"""
    return client.post(
        f"{KNOWLEDGE}/upload",
        files={"file": (filename, payload, mime)},
        data={"agent_id": agent_id, "tags": json.dumps(["api"]), "title": ""},
    )


# --------------------------------------------------------------------------- #
# 用例
# --------------------------------------------------------------------------- #
def test_health_reports_module_flags(client):
    response = client.get(f"{KNOWLEDGE}/health")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["enabled"] is True
    assert body["vector_enabled"] is False  # 模拟模式显式关闭向量，降级 FTS
    assert set(body) >= {
        "enabled",
        "vector_enabled",
        "fts_enabled",
        "asr_provider",
        "ffmpeg_available",
    }


def test_upload_parse_and_preview(client):
    response = _upload(
        client, "note.txt", "独立知识库 API 测试内容。".encode("utf-8"), "text/plain"
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["deduplicated"] is False
    assert body["parse_status"] in ("pending", "parsed")

    document = _wait_parsed(client, body["document_id"])
    assert document["parse_status"] == "parsed"
    assert document["chunk_count"] >= 1
    assert "独立知识库" in (document.get("text_preview") or "")


def test_upload_deduplicates_by_sha256(client):
    payload = "重复内容去重验证。".encode("utf-8")
    first = _upload(client, "dup.txt", payload, "text/plain")
    assert first.status_code == 200, first.text
    second = _upload(client, "dup-copy.txt", payload, "text/plain")
    assert second.status_code == 200, second.text
    body = second.json()
    assert body["deduplicated"] is True
    assert body["document_id"] == first.json()["document_id"]


def test_experience_create_list_search_and_delete(client):
    created = client.post(
        f"{KNOWLEDGE}/entries",
        json={
            "agent_id": "default",
            "title": "可复用经验",
            "content": "独立知识库经验：混合检索应优先向量，不可用时降级 FTS。",
            "tags": ["api", "经验"],
            "importance": 4,
        },
    )
    assert created.status_code == 200, created.text
    item = created.json()
    assert item["item_type"] == "experience"
    assert item["importance"] == 4

    listed = client.get(f"{KNOWLEDGE}/items", params={"item_type": "experience"})
    assert listed.status_code == 200
    assert any(row["item_id"] == item["item_id"] for row in listed.json()["items"])

    searched = client.post(
        f"{KNOWLEDGE}/search",
        json={"agent_id": "default", "query": "混合检索", "top_k": 5},
    )
    assert searched.status_code == 200, searched.text
    payload = searched.json()
    assert payload["fallback"] is True
    assert any(hit["item_id"] == item["item_id"] for hit in payload["hits"])

    deleted = client.delete(f"{KNOWLEDGE}/items/{item['item_id']}")
    assert deleted.status_code == 200
    assert deleted.json()["success"] is True
    assert client.get(f"{KNOWLEDGE}/items/{item['item_id']}").status_code == 404


def test_delete_document_cascades(client):
    upload = _upload(
        client,
        "delete-me.md",
        "# 待删除文档\n\n内容用于删除级联验证。".encode("utf-8"),
        "text/markdown",
    )
    assert upload.status_code == 200, upload.text
    document_id = upload.json()["document_id"]
    _wait_parsed(client, document_id)

    deleted = client.delete(f"{KNOWLEDGE}/documents/{document_id}")
    assert deleted.status_code == 200
    assert deleted.json()["success"] is True
    assert client.get(f"{KNOWLEDGE}/documents/{document_id}").status_code == 404
    assert client.delete(f"{KNOWLEDGE}/documents/{document_id}").status_code == 404


def test_upload_rejects_unsupported_mime(client):
    before = _list_files(client)
    response = _upload(client, "malware.exe", b"MZ\x90\x00", "application/octet-stream")
    assert response.status_code == 415, response.text
    # 失败路径不得落盘
    assert _list_files(client) == before


def test_upload_rejects_oversized_document(client):
    before = _list_files(client)
    response = _upload(client, "big.txt", b"x" * (2 * 1024 * 1024), "text/plain")
    assert response.status_code == 413, response.text
    # 失败路径不得落盘
    assert _list_files(client) == before


def test_upload_requires_file_field(client):
    before = _list_files(client)
    response = client.post(f"{KNOWLEDGE}/upload", data={"agent_id": "default"})
    assert response.status_code == 422, response.text
    assert _list_files(client) == before


def test_missing_item_and_document_return_404(client):
    assert client.get(f"{KNOWLEDGE}/items/not-exists").status_code == 404
    assert client.delete(f"{KNOWLEDGE}/items/not-exists").status_code == 404
    assert client.get(f"{KNOWLEDGE}/documents/not-exists").status_code == 404


def test_unwired_registry_returns_503():
    """未装配 knowledge_registry 时所有知识库端点统一 503。"""
    app = FastAPI()
    app.include_router(knowledge.router, prefix="/api")
    state = deps.ServiceState()
    app.state.services = state
    deps.set_service_state(state)
    app.dependency_overrides[verify_admin_api_key] = lambda: True

    try:
        with TestClient(app) as test_client:
            assert test_client.get(f"{KNOWLEDGE}/health").status_code == 503
            assert test_client.get(f"{KNOWLEDGE}/documents").status_code == 503
            assert (
                test_client.post(
                    f"{KNOWLEDGE}/search", json={"query": "任意"}
                ).status_code
                == 503
            )
    finally:
        deps.set_service_state(deps.ServiceState())


def test_agent_delete_cleanup_removes_knowledge(tmp_path):
    """非 default agent 的知识库 db 文件与目录被清理，default 保留。"""
    from server.api.routers.agents import _cleanup_agent_knowledge

    db_dir = tmp_path / "data"
    files_dir = tmp_path / "files"
    db_dir.mkdir()
    safe = safe_agent_id("agent_x")
    (files_dir / safe).mkdir(parents=True)
    (files_dir / "default").mkdir(parents=True)
    for name in ("knowledge.db", f"knowledge_{safe}.db"):
        (db_dir / name).write_bytes(b"x")

    class FakeRegistry:
        def __init__(self):
            self.config = {
                "db_dir": str(db_dir),
                "files_dir": str(files_dir),
                "db_filename_prefix": "knowledge",
            }
            self.closed = []

        def close_agent(self, agent_id):
            self.closed.append(agent_id)

    registry = FakeRegistry()
    state = deps.ServiceState()
    state.knowledge_registry = registry
    deps.set_service_state(state)
    try:
        _cleanup_agent_knowledge("agent_x")
        assert not (db_dir / f"knowledge_{safe}.db").exists()
        assert (db_dir / "knowledge.db").exists()
        assert not (files_dir / safe).exists()
        assert (files_dir / "default").exists()
        assert registry.closed == ["agent_x"]

        # default 直接 return，不关闭、不删除主库
        _cleanup_agent_knowledge("default")
        assert (db_dir / "knowledge.db").exists()
        assert registry.closed == ["agent_x"]
    finally:
        deps.set_service_state(deps.ServiceState())
