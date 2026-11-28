"""per-agent 存储落点命名（碰撞安全后缀 + 存量旧落点回退）单元测试。

闭合判据：
1. 同一 agent_id 恒定得到同一后缀（确定性）；
2. 旧规则塌缩点不再撞名：``a-b`` ≠ ``a_b``、``张三`` ≠ ``李四``；
3. 后缀长度受限（可读前缀 ≤ 24 + ``_`` + sha1 前 8 位 = 33）；
4. 存量兼容：新落点不存在而旧落点存在时回退旧名（记忆表 / 知识库 db+目录 /
   Weaviate collection 三处一致）；旧表已登记属于其他 agent 时不得复用。

运行：python -m pytest tests/test_agent_naming.py -q
"""

import hashlib
import os

import pytest

from server.core.knowledge.vector_index import KnowledgeVectorIndex
from server.core.utils import agent_storage_slug, legacy_agent_slug, resolve_agent_slug


# --------------------------------------------------------------------------- #
# 1. 后缀公式
# --------------------------------------------------------------------------- #
class TestSlugFormula:
    def test_same_id_is_deterministic(self):
        assert agent_storage_slug("agent_x") == agent_storage_slug("agent_x")

    def test_dash_and_underscore_do_not_collide(self):
        assert agent_storage_slug("a-b") != agent_storage_slug("a_b")

    def test_chinese_names_do_not_collide(self):
        assert agent_storage_slug("张三") != agent_storage_slug("李四")

    def test_slug_ends_with_sha1_prefix(self):
        digest = hashlib.sha1(b"agent_x").hexdigest()[:8]
        assert agent_storage_slug("agent_x") == f"agent_x_{digest}"

    def test_length_bounded(self):
        slug = agent_storage_slug("x" * 200)
        assert len(slug) <= 24 + 1 + 8
        assert slug.startswith("x" * 24 + "_")

    def test_default_and_empty_have_no_suffix(self):
        assert agent_storage_slug("default") == ""
        assert agent_storage_slug("") == ""

    def test_legacy_rule_preserved_for_fallback(self):
        assert legacy_agent_slug("a-b") == "a_b"
        assert legacy_agent_slug("张三") == "__"
        assert legacy_agent_slug("007") == "agent_007"
        assert legacy_agent_slug("default") == "default"


# --------------------------------------------------------------------------- #
# 2. 旧落点回退判定
# --------------------------------------------------------------------------- #
class TestResolveSlug:
    def test_prefers_new_when_nothing_exists(self):
        slug, using_legacy = resolve_agent_slug("a-b", lambda name: False)
        assert using_legacy is False
        assert slug == agent_storage_slug("a-b")

    def test_falls_back_to_legacy_when_new_missing(self):
        existing = {legacy_agent_slug("a-b")}
        slug, using_legacy = resolve_agent_slug("a-b", lambda name: name in existing)
        assert using_legacy is True
        assert slug == "a_b"

    def test_keeps_new_when_both_exist(self):
        existing = {legacy_agent_slug("a-b"), agent_storage_slug("a-b")}
        slug, using_legacy = resolve_agent_slug("a-b", lambda name: name in existing)
        assert using_legacy is False
        assert slug == agent_storage_slug("a-b")

    def test_probe_failure_falls_back_to_new(self):
        def _boom(name):
            raise RuntimeError("探测不可用")

        slug, using_legacy = resolve_agent_slug("a-b", _boom)
        assert using_legacy is False
        assert slug == agent_storage_slug("a-b")


# --------------------------------------------------------------------------- #
# 3. 记忆表：旧表回退 + 归属保护
# --------------------------------------------------------------------------- #
@pytest.fixture
def memory_mgr(tmp_path, monkeypatch):
    """独立临时库 MemoryManager（禁用后台线程与高级组件）。"""
    from server.core.memory.manager import MemoryManager

    monkeypatch.setattr(MemoryManager, "_start_cleanup_task", lambda self: None)

    def _noop_init(self):
        self.archiver = None
        self.deduplication_engine = None
        self.vectorization_queue = None

    monkeypatch.setattr(MemoryManager, "_init_advanced_components", _noop_init)
    MemoryManager._instance = None
    MemoryManager._instances.clear()
    manager = MemoryManager(db_path=str(tmp_path / "memories.db"))
    try:
        yield manager
    finally:
        manager.shutdown()
        MemoryManager._instance = None
        MemoryManager._instances.clear()


def _register_legacy_table(manager, agent_id: str, table_name: str) -> None:
    """创建旧规则表并在 agent_memory_tables 登记归属。"""
    conn = manager._get_connection()
    conn.execute(f"CREATE TABLE IF NOT EXISTS {table_name} (id INTEGER PRIMARY KEY)")
    conn.execute(
        "INSERT OR REPLACE INTO agent_memory_tables (agent_id, table_name) VALUES (?, ?)",
        (agent_id, table_name),
    )
    conn.commit()


def test_memory_table_falls_back_to_legacy(memory_mgr):
    agent_id = "a-b"
    legacy_table = f"memories_{legacy_agent_slug(agent_id)}"
    _register_legacy_table(memory_mgr, agent_id, legacy_table)

    assert memory_mgr._get_table_name(agent_id) == legacy_table


def test_memory_table_not_stolen_by_colliding_agent(memory_mgr):
    """旧表已登记属于 a-b 时，a_b 不得复用（否则修复后仍串库）。"""
    _register_legacy_table(memory_mgr, "a-b", "memories_a_b")

    assert memory_mgr._get_table_name("a_b") == f"memories_{agent_storage_slug('a_b')}"


def test_memory_table_new_slug_when_no_legacy(memory_mgr):
    assert memory_mgr._get_table_name("张三") == f"memories_{agent_storage_slug('张三')}"


# --------------------------------------------------------------------------- #
# 4. 知识库：db + 目录 + collection 一致回退
# --------------------------------------------------------------------------- #
def _knowledge_config(tmp_path):
    from server.core.knowledge import load_knowledge_config

    return load_knowledge_config(
        {
            "db_dir": str(tmp_path / "data"),
            "files_dir": str(tmp_path / "files"),
            "vector_enabled": False,
            "fts_enabled": True,
        }
    )


def test_knowledge_manager_falls_back_to_legacy_land(tmp_path):
    from server.core.knowledge.manager import KnowledgeManager

    legacy = legacy_agent_slug("张三")
    files_root = tmp_path / "files"
    (files_root / legacy).mkdir(parents=True)

    manager = KnowledgeManager("张三", _knowledge_config(tmp_path))
    try:
        assert manager._storage_slug == legacy
        assert os.path.basename(manager.db_path) == f"knowledge_{legacy}.db"
        assert os.path.basename(manager.files_root) == legacy
    finally:
        manager.close()


def test_knowledge_manager_uses_new_slug_without_legacy(tmp_path):
    from server.core.knowledge.manager import KnowledgeManager, safe_agent_id

    manager = KnowledgeManager("张三", _knowledge_config(tmp_path))
    try:
        assert manager._storage_slug == safe_agent_id("张三")
        assert os.path.basename(manager.db_path) == f"knowledge_{safe_agent_id('张三')}.db"
    finally:
        manager.close()


class _FakeCollections:
    """仅实现 exists/create 的最小 collection 注册表。"""

    def __init__(self, names=()):
        self.names = set(names)
        self.created = []

    def exists(self, name):
        return name in self.names

    def create(self, name, **kwargs):
        self.names.add(name)
        self.created.append(name)


class _FakeClient:
    def __init__(self, names=()):
        self.collections = _FakeCollections(names)

    def is_ready(self):
        return True


def test_knowledge_collection_falls_back_to_legacy():
    index = KnowledgeVectorIndex({})
    legacy_collection = f"CXOKnowledge_{legacy_agent_slug('a-b')}"
    index._client = _FakeClient({legacy_collection})

    assert index._collection_name("a-b") == legacy_collection


def test_knowledge_collection_uses_new_slug_without_legacy():
    index = KnowledgeVectorIndex({})
    index._client = _FakeClient()

    assert index._collection_name("a-b") == f"CXOKnowledge_{agent_storage_slug('a-b')}"


def test_weaviate_collection_falls_back_to_legacy():
    from server.core.memory.weaviate_store import WeaviateVectorStore

    store = WeaviateVectorStore.__new__(WeaviateVectorStore)
    store.schema_class = "CXOMemory"
    store._collection_name_cache = {}
    store._client = _FakeClient({f"CXOMemory_{legacy_agent_slug('a-b')}"})

    assert store._collection_name_for_agent("a-b") == "CXOMemory_a_b"


def test_weaviate_collection_uses_new_slug_without_legacy():
    from server.core.memory.weaviate_store import WeaviateVectorStore

    store = WeaviateVectorStore.__new__(WeaviateVectorStore)
    store.schema_class = "CXOMemory"
    store._collection_name_cache = {}
    store._client = _FakeClient()

    assert store._collection_name_for_agent("a-b") == f"CXOMemory_{agent_storage_slug('a-b')}"
