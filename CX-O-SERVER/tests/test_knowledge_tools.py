"""server.core.tools.knowledge_tools 单元测试（不依赖真实服务状态）。

覆盖：空参数拒绝、服务未装配降级、经验写入（含去重提示）、检索（含 content
预览裁剪与 fallback 透传）、agent 定位优先级（显式入参 > 上下文 > default）、
以及注册函数把两个工具以 category=knowledge 注册进全局 tool_registry。

运行：python -m pytest tests/test_knowledge_tools.py -q
"""

import pytest

from server.core.tools import knowledge_tools
from server.core.tools.registry import tool_registry


class _FakeManager:
    """最小知识库管理器替身。"""

    def __init__(self) -> None:
        self.last_search_fallback = True
        self.deduplicated = False
        self.raise_on_add = False
        self.calls = []

    async def add_experience(self, title=None, content="", tags=(), importance=3):
        self.calls.append(("add", title, content, list(tags), importance))
        if self.raise_on_add:
            raise RuntimeError("boom")
        return {
            "item_id": "item-1",
            "agent_id": "agent_x",
            "item_type": "experience",
            "deduplicated": self.deduplicated,
        }

    async def search(self, query, top_k=8, tags=None, item_type=None):
        self.calls.append(("search", query, top_k, tags, item_type))
        return [
            {
                "item_id": "item-1",
                "title": "标题",
                "content": "x" * 500,
                "item_type": "experience",
                "document_id": None,
                "tags": ["t"],
                "score": 0.5,
            }
        ]


class _FakeRegistry:
    """最小 per-agent 管理器注册表替身。"""

    def __init__(self, manager) -> None:
        self.manager = manager
        self.requested = []

    def get_manager(self, agent_id="default"):
        self.requested.append(agent_id)
        return self.manager


class _FakeState:
    """最小服务状态替身（仅暴露 knowledge_registry）。"""

    def __init__(self, knowledge_registry) -> None:
        self.knowledge_registry = knowledge_registry


@pytest.fixture()
def fake_registry(monkeypatch):
    manager = _FakeManager()
    registry = _FakeRegistry(manager)
    monkeypatch.setattr(
        "server.dependencies._resolve_state", lambda: _FakeState(registry)
    )
    return registry


@pytest.fixture()
def fake_manager(fake_registry):
    return fake_registry.manager


@pytest.mark.asyncio
async def test_write_experience_success(fake_manager):
    result = await knowledge_tools.write_knowledge_experience(
        content="知识库经验内容", title="标题", tags=["a"], importance=4
    )
    assert result["status"] == "success"
    assert result["item_id"] == "item-1"
    assert result["deduplicated"] is False
    assert result["message"] == "经验已写入知识库"
    assert fake_manager.calls == [("add", "标题", "知识库经验内容", ["a"], 4)]


@pytest.mark.asyncio
async def test_write_experience_deduplicated(fake_manager):
    fake_manager.deduplicated = True
    result = await knowledge_tools.write_knowledge_experience(content="重复经验")
    assert result["deduplicated"] is True
    assert result["message"] == "相同经验已存在"


@pytest.mark.asyncio
async def test_write_experience_rejects_empty_content(fake_registry):
    result = await knowledge_tools.write_knowledge_experience(content="   ")
    assert result == {"error": "内容不能为空"}
    assert fake_registry.requested == []


@pytest.mark.asyncio
async def test_write_experience_reports_failure(fake_manager):
    fake_manager.raise_on_add = True
    result = await knowledge_tools.write_knowledge_experience(content="内容")
    assert "error" in result
    assert "写入知识库经验失败" in result["error"]


@pytest.mark.asyncio
async def test_write_experience_without_registry(monkeypatch):
    monkeypatch.setattr(
        "server.dependencies._resolve_state", lambda: _FakeState(None)
    )
    result = await knowledge_tools.write_knowledge_experience(content="内容")
    assert result == {"error": "知识库服务不可用"}


@pytest.mark.asyncio
async def test_service_unavailable_when_state_uninitialized(monkeypatch):
    def _boom():
        raise RuntimeError("Service state not initialized")

    monkeypatch.setattr("server.dependencies._resolve_state", _boom)
    result = await knowledge_tools.search_knowledge(query="检索")
    assert result == {"error": "知识库服务不可用"}


@pytest.mark.asyncio
async def test_search_knowledge_truncates_preview(fake_manager):
    result = await knowledge_tools.search_knowledge(query="检索", top_k=3, tags=["t"])
    assert result["status"] == "success"
    assert result["query"] == "检索"
    assert result["count"] == 1
    assert result["fallback"] is True
    assert len(result["results"][0]["content"]) == knowledge_tools._CONTENT_PREVIEW_CHARS
    assert fake_manager.calls == [("search", "检索", 3, ["t"], None)]


@pytest.mark.asyncio
async def test_search_knowledge_rejects_empty_query(fake_registry):
    result = await knowledge_tools.search_knowledge(query="  ")
    assert result == {"error": "查询内容不能为空"}
    assert fake_registry.requested == []


@pytest.mark.asyncio
async def test_agent_priority_explicit_over_context_over_default(fake_registry):
    from server.core.tools.graph_tools import set_current_agent_id

    # 无显式入参、无上下文 → default
    set_current_agent_id("default")
    await knowledge_tools.search_knowledge(query="q")
    # 上下文优先于 default
    set_current_agent_id("alice")
    try:
        await knowledge_tools.search_knowledge(query="q")
        # 显式入参优先于上下文
        await knowledge_tools.search_knowledge(query="q", agent_id="bob")
    finally:
        set_current_agent_id("default")

    assert fake_registry.requested == ["default", "alice", "bob"]


def test_register_knowledge_tools_registers_both():
    knowledge_tools.register_knowledge_tools()
    write_tool = tool_registry.get_tool("write_knowledge_experience")
    search_tool = tool_registry.get_tool("search_knowledge")
    assert write_tool is not None
    assert search_tool is not None
    assert write_tool.category == "knowledge"
    assert search_tool.category == "knowledge"
    assert write_tool.function is knowledge_tools.write_knowledge_experience
    assert search_tool.function is knowledge_tools.search_knowledge
