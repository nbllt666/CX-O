"""CX-O 模块11 独立知识库管理器与注册表单元测试（Task 5）。

覆盖闭合判据：
1. `KnowledgeRegistry.get_manager("default"/"a"/"b")` 返回互不干扰实例，
   db 路径分别为 `knowledge.db` / `knowledge_a_{hash}.db` / `knowledge_b_{hash}.db`；
2. `add_experience` 写入后 `list_items` 可见，同内容重复写入 `deduplicated=True`；
3. `search` 关键词命中（FTS），且无向量时 `last_search_fallback=True`；
4. `delete_item` 软删除后 `list_items` / `search` 均不可见；
5. `close_all()` 幂等；`close_agent("default")` 后主库文件仍存在；
6. `add_document` 走真实文本解析后 `parse_status` 为 `parsed`。

隔离与依赖说明：通过 `tmp_path` 注入 `db_dir` / `files_dir` 覆盖值，并关闭向量
（`vector_enabled=False`）与真实 collection 交互；测试不依赖 Weaviate / ffmpeg /
faster-whisper。

运行方式（在 c:/CX-O/CX-O-SERVER 下）：
    python -m pytest tests/test_knowledge_manager.py -q
"""

import os

import pytest

from server.core.knowledge import (
    DEFAULT_AGENT_ID,
    KnowledgeRegistry,
    is_default_agent,
    load_knowledge_config,
    safe_agent_id,
)


# --------------------------------------------------------------------------- #
# fixtures
# --------------------------------------------------------------------------- #


@pytest.fixture
def config(tmp_path):
    """构造指向临时目录的知识库配置（其余字段取 load_knowledge_config 默认值）。"""
    return load_knowledge_config(
        {
            "db_dir": str(tmp_path / "data"),
            "files_dir": str(tmp_path / "files"),
            "vector_enabled": False,
            "fts_enabled": True,
            "collection_prefix": "CXOKnowledge",
        }
    )


@pytest.fixture
def registry(config):
    """构造注册表，测试结束后关闭全部管理器与线程池。"""
    instance = KnowledgeRegistry(config)
    try:
        yield instance
    finally:
        instance.close_all()


# --------------------------------------------------------------------------- #
# 1. per-agent 隔离与命名
# --------------------------------------------------------------------------- #


def test_registry_isolates_managers_per_agent(registry):
    """不同 agent 返回不同实例，db 文件名与 collection 名按隔离规则生成。"""
    default_manager = registry.get_manager(DEFAULT_AGENT_ID)
    agent_a = registry.get_manager("a")
    agent_b = registry.get_manager("b")

    assert default_manager is not agent_a
    assert agent_a is not agent_b
    assert registry.get_manager("a") is agent_a  # 懒创建后复用同一实例

    assert os.path.basename(default_manager.db_path) == "knowledge.db"
    # 新规则：可读前缀 + sha1(agent_id)[:8]，不同 agent 不会再塌缩成同名文件
    assert os.path.basename(agent_a.db_path) == f"knowledge_{safe_agent_id('a')}.db"
    assert os.path.basename(agent_b.db_path) == f"knowledge_{safe_agent_id('b')}.db"
    assert os.path.basename(agent_a.db_path).startswith("knowledge_a_")
    assert os.path.basename(agent_a.db_path) != os.path.basename(agent_b.db_path)

    assert default_manager.is_default is True
    assert agent_a.is_default is False
    assert is_default_agent("default") is True
    assert is_default_agent("a") is False

    # collection 命名：default 用本名，其他 agent 追加碰撞安全后缀
    assert default_manager.vector_index._collection_name("default") == "CXOKnowledge"
    assert agent_a.vector_index._collection_name("a") == f"CXOKnowledge_{safe_agent_id('a')}"

    # agent_id 后缀：可读前缀保留，非法字符替换，末尾追加 sha1 短哈希
    assert safe_agent_id("../a b").startswith("___a_b_")
    assert safe_agent_id("007").startswith("agent_007_")
    assert safe_agent_id("007") == safe_agent_id("007")  # 确定性
    assert safe_agent_id("a-b") != safe_agent_id("a_b")  # 不再串库


# --------------------------------------------------------------------------- #
# 2. 经验写入与去重
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_add_experience_visible_and_deduplicated(registry):
    """经验写入后列表可见；同内容再次写入命中去重。"""
    manager = registry.get_manager("a")

    created = await manager.add_experience(
        title="检索经验", content="知识库检索要结合关键词与向量", tags=["检索"], importance=4
    )
    assert created["item_type"] == "experience"
    assert created["agent_id"] == "a"
    assert created["deduplicated"] is False

    listed = manager.list_items(item_type="experience")
    assert listed["total"] == 1
    assert listed["items"][0]["item_id"] == created["item_id"]

    duplicated = await manager.add_experience(
        content="知识库检索要结合关键词与向量", tags=["检索"]
    )
    assert duplicated["deduplicated"] is True
    assert duplicated["item_id"] == created["item_id"]
    assert manager.list_items(item_type="experience")["total"] == 1


# --------------------------------------------------------------------------- #
# 3. 关键词检索与降级标记
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_search_hits_keyword_and_marks_fallback(registry):
    """无向量时检索走 FTS/LIKE 命中，且 last_search_fallback 为 True。"""
    manager = registry.get_manager("a")
    await manager.add_experience(
        content="知识库经验沉淀：检索结果需要按相关度排序", tags=["知识库"]
    )

    hits = await manager.search("知识库", top_k=5)

    assert hits, "FTS 应能命中已写入的经验"
    assert hits[0]["item_type"] == "experience"
    assert "知识库" in hits[0]["content"]
    assert hits[0]["score"] > 0
    assert manager.last_search_fallback is True


# --------------------------------------------------------------------------- #
# 4. 软删除后不可见
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_delete_item_hides_from_list_and_search(registry):
    """软删除后 list_items 与 search 均不再返回该条目。"""
    manager = registry.get_manager("a")
    created = await manager.add_experience(content="待删除的知识库经验条目")

    assert await manager.delete_item(created["item_id"]) is True

    assert manager.list_items(item_type="experience")["total"] == 0
    assert await manager.search("知识库经验") == []
    assert await manager.delete_item(created["item_id"]) is False


# --------------------------------------------------------------------------- #
# 5. 生命周期：close_all 幂等 + default 主库保护
# --------------------------------------------------------------------------- #


def test_close_all_idempotent_and_default_db_kept(registry, config):
    """close_all 可重复调用；close_agent("default") 不删除主库文件。"""
    default_manager = registry.get_manager(DEFAULT_AGENT_ID)
    registry.get_manager("a")

    main_db_path = default_manager.db_path
    assert os.path.isfile(main_db_path)

    registry.close_agent(DEFAULT_AGENT_ID)
    assert os.path.isfile(main_db_path), "default 主库文件不得被 close_agent 删除"

    registry.close_all()
    registry.close_all()  # 幂等：第二次不抛异常


# --------------------------------------------------------------------------- #
# 6. 文档上传与真实解析
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_add_document_parses_text_file(registry, tmp_path):
    """上传 text/plain 文件后真实解析，状态为 parsed 且产生分块。"""
    manager = registry.get_manager("a")
    source = tmp_path / "note.txt"
    source.write_text("知识库文档解析示例：这是一段用于解析的纯文本内容。", encoding="utf-8")

    document = await manager.add_document(
        "note.txt", "text/plain", source_path=str(source)
    )

    assert document["parse_status"] == "parsed", document.get("parse_error")
    assert document["agent_id"] == "a"

    detail = manager.get_document(document["document_id"])
    assert detail is not None
    assert detail["metadata"]["chunk_count"] >= 1
    assert "知识库" in detail["metadata"]["preview"]

    listed = manager.list_documents()
    assert listed["total"] == 1
