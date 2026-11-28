"""记忆 → 知识图谱同步的集成测试（临时 SQLite，不触碰 data/ 真实库）。

覆盖：
1. 写入记忆后在图库中生成对应实体，且 memory_id 记入实体 properties.memory_ids
2. 同一实体被多条记忆引用时追加 memory_ids，不重复建同名实体
3. 删除记忆后按 properties.memory_ids 反查并清理引用（不再把 memory_id 当 entity_id）
4. 图库异常时记忆主流程不失败（降级仅 warning）
5. 未显式启用时图同步保持关闭（默认零副作用）

运行：python -m pytest tests/test_memory_graph_sync.py -v
"""
from dataclasses import dataclass

import pytest

from server.core.graph.config import GraphConfig
from server.core.graph.database import Database
from server.core.graph.edges import EdgeManager
from server.core.graph.nodes import NodeManager
from server.core.graph.traversal import TraversalManager
from server.core.memory.graph_store import GraphLibrary, SQLiteGraphStore
from server.core.memory.manager import MemoryManager


@dataclass
class _GraphContainer:
    """SQLiteGraphStore 所需接口的最小真实容器（只启图逻辑，不启 semantic）。"""

    agent_id: str
    db: Database
    nodes: NodeManager
    edges: EdgeManager
    traversal: TraversalManager


@pytest.fixture
def graph_store(tmp_path):
    """临时目录内的独立图数据库（:memory: 无法跨连接共享，故用临时文件）。"""
    config = GraphConfig(database_path=str(tmp_path / "graph.db"))
    db = Database(config)
    db.initialize()
    store = SQLiteGraphStore(
        _GraphContainer(
            agent_id="default",
            db=db,
            nodes=NodeManager(db, config),
            edges=EdgeManager(db, config),
            traversal=TraversalManager(db, config),
        )
    )
    yield store
    db.close()


@pytest.fixture
def mgr(tmp_path, monkeypatch):
    """临时记忆库的 MemoryManager（禁用后台线程与高级组件）。"""
    monkeypatch.setattr(MemoryManager, "_start_cleanup_task", lambda self: None)

    def _noop_init(self):
        self.archiver = None
        self.deduplication_engine = None
        self.vectorization_queue = None

    monkeypatch.setattr(MemoryManager, "_init_advanced_components", _noop_init)
    MemoryManager._instance = None
    MemoryManager._instances.clear()
    m = MemoryManager(db_path=str(tmp_path / "memories.db"))
    yield m
    m.shutdown()
    MemoryManager._instance = None
    MemoryManager._instances.clear()


@pytest.fixture
def synced(mgr, graph_store):
    """已启用图同步并注入临时图存储的 MemoryManager。"""
    assert mgr.enable_graph_sync() is True
    assert mgr.attach_graph_store(graph_store, agent_id="default") is True
    return mgr


class TestGraphSyncDisabledByDefault:
    def test_not_enabled_without_explicit_switch(self, mgr):
        """未调用 enable_graph_sync 时，图同步保持关闭，不产生任何图写入。"""
        assert mgr._graph_enabled is False
        assert mgr._graph_sync_configured is False
        mid = mgr.write_memory(content="John Smith 记录了季度预算", agent_id="default")
        assert isinstance(mid, int) and mid > 0

    def test_attach_without_enable_is_ignored(self, mgr, graph_store):
        """配置闸门不可绕过：未启用时注入图存储返回 False。"""
        assert mgr.attach_graph_store(graph_store) is False
        assert mgr._graph_enabled is False


class TestWriteSync:
    def test_write_creates_entity_with_memory_id(self, synced, graph_store):
        memory_id = synced.write_memory(
            content="John Smith 负责季度预算方案的评审", agent_id="default"
        )

        entity = graph_store.find_entity("John Smith", "person", GraphLibrary.USER)
        assert entity is not None
        assert entity.memory_ids == [str(memory_id)]

        # 按 memory_ids 反查同样能命中
        found = graph_store.find_entities_by_memory_id(str(memory_id), GraphLibrary.USER)
        assert [e.name for e in found] == ["John Smith"]

    def test_second_write_appends_without_duplicate_entity(self, synced, graph_store):
        first = synced.write_memory(content="John Smith 参加了需求评审会", agent_id="default")
        second = synced.write_memory(content="John Smith 提交了架构调整方案", agent_id="default")
        assert first != second

        entities = graph_store.find_entities_by_memory_id(str(first), GraphLibrary.USER)
        assert len(entities) == 1
        assert entities[0].memory_ids == [str(first), str(second)]

        # 同名同类型实体只应存在一个（不重复建节点）
        stats = graph_store.get_stats(GraphLibrary.USER)
        assert stats["entity_count"] == 1

    def test_same_library_entities_get_relation(self, synced, graph_store):
        synced.write_memory(
            content="John Smith 和 Alice Brown 讨论了季度方案", agent_id="default"
        )
        alice = graph_store.find_entity("Alice Brown", "person", GraphLibrary.USER)
        john = graph_store.find_entity("John Smith", "person", GraphLibrary.USER)
        assert alice is not None and john is not None

        related = graph_store.find_related_entities(
            john.entity_id, "related_to", GraphLibrary.USER, depth=1
        )
        assert alice.entity_id in {e.entity_id for e in related}


class TestDeleteSync:
    def test_delete_clears_memory_id_from_entity(self, synced, graph_store):
        memory_id = synced.write_memory(
            content="John Smith 确认了验收标准", agent_id="default"
        )
        entity = graph_store.find_entity("John Smith", "person", GraphLibrary.USER)
        assert entity.memory_ids == [str(memory_id)]

        assert synced.delete_memory(memory_id, agent_id="default") is True

        after = graph_store.find_entity("John Smith", "person", GraphLibrary.USER)
        assert after is not None  # 实体本身保留，仅清理引用
        assert after.memory_ids == []
        assert graph_store.find_entities_by_memory_id(str(memory_id), GraphLibrary.USER) == []

    def test_delete_only_removes_target_memory_id(self, synced, graph_store):
        first = synced.write_memory(content="John Smith 参加了启动会", agent_id="default")
        second = synced.write_memory(content="John Smith 参加了复盘会", agent_id="default")

        assert synced.delete_memory(first, agent_id="default") is True

        after = graph_store.find_entity("John Smith", "person", GraphLibrary.USER)
        assert after.memory_ids == [str(second)]


class _BrokenStore(SQLiteGraphStore):
    """所有图操作都抛异常的存储，用于验证记忆主流程降级。"""

    def find_entity(self, *args, **kwargs):
        raise RuntimeError("graph down")

    def create_entity(self, *args, **kwargs):
        raise RuntimeError("graph down")

    def find_entities_by_memory_id(self, *args, **kwargs):
        raise RuntimeError("graph down")


class TestDegrade:
    def test_write_survives_broken_graph(self, mgr, graph_store):
        assert mgr.enable_graph_sync() is True
        assert mgr.attach_graph_store(_BrokenStore(graph_store._db)) is True

        memory_id = mgr.write_memory(content="John Smith 描述了故障场景", agent_id="default")
        assert isinstance(memory_id, int) and memory_id > 0
        assert mgr.get_memory(memory_id, agent_id="default") is not None

    def test_delete_survives_broken_graph(self, mgr, graph_store):
        assert mgr.enable_graph_sync() is True
        store = _BrokenStore(graph_store._db)
        assert mgr.attach_graph_store(store) is True

        memory_id = mgr.write_memory(content="Alice Brown 记录了异常处置", agent_id="default")
        assert mgr.delete_memory(memory_id, agent_id="default") is True
