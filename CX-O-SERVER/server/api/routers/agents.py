"""Agent 配置端点——Agent 的增删改查与配置管理接口。"""
import os
from datetime import datetime
from typing import List, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from server.core import agent_store
from server.core.cache import agent_config_cache
from server.core.llm.prefix_warmup import warm_agent_prefix_background
from server.core.logging_config import get_contextual_logger
from server.core.prompts_constants import (
    DEFAULT_AGENT_SYSTEM_PROMPT,
    MEMORY_AGENT_SYSTEM_PROMPT,
)
from server.core.utils import run_io

router = APIRouter()
logger = get_contextual_logger(__name__)

# Agent 配置文件路径（E1 收敛：由 CWD 相对路径改为引用 agent_store 的项目
# 绝对路径，与 CWD 无关；保留模块属性形态，测试可 monkeypatch 覆盖指向 tmp_path）
AGENTS_CONFIG_PATH = agent_store.AGENTS_PATH

# --------------------------------------------------------------------------- #
# system_prompt 单源常量（E2 下沉 core 侧：server/core/prompts_constants.py）
# 默认助手 / 记忆管理助手 的 system_prompt 单源在 core 侧定义；此处从该模块
# 导入并在原命名空间保留同名引用，保证既有
# `from server.api.routers.agents import MEMORY_AGENT_SYSTEM_PROMPT` 引用与测试
# 不破，且 secondary_router 无需再反向依赖 api 层。
# --------------------------------------------------------------------------- #


class AgentConfig(BaseModel):
    """Agent 配置模型"""

    id: str
    name: str
    description: str = ""
    system_prompt: str = "你是一个有帮助的AI助手。"
    model: str = "main"  # main/summary/memory 或具体模型名
    temperature: float = 0.7
    max_tokens: int = 0  # 0 表示不限制
    use_memory: bool = True
    use_tools: bool = True
    memory_scene: str = "chat"  # chat/task/first_interaction
    decay_model: str = "exponential"  # exponential/ebbinghaus
    vision_enabled: bool = False
    is_default: bool = False
    created_at: Optional[str] = None
    updated_at: Optional[str] = None
    # per-agent 参考音频绑定（A1.1 请求接受与响应透传；真源在 ref_audio_store，不持久化到 agents.json）
    ref_audio_asset_id: Optional[str] = None
    tts_voice: Optional[str] = None


class AgentCreateRequest(BaseModel):
    """创建 Agent 请求"""

    name: str
    description: str = ""
    system_prompt: str = "你是一个有帮助的AI助手。"
    model: str = "main"
    temperature: float = 0.7
    max_tokens: int = 0  # 0 表示不限制
    use_memory: bool = True
    use_tools: bool = True
    memory_scene: str = "chat"
    decay_model: str = "exponential"
    vision_enabled: bool = False
    # per-agent 参考音频绑定（请求接受；持久化走专用绑定端点，不落盘 agents.json）
    ref_audio_asset_id: Optional[str] = None
    tts_voice: Optional[str] = None


class AgentUpdateRequest(BaseModel):
    """更新 Agent 请求"""

    name: Optional[str] = None
    description: Optional[str] = None
    system_prompt: Optional[str] = None
    model: Optional[str] = None
    temperature: Optional[float] = None
    max_tokens: Optional[int] = None
    use_memory: Optional[bool] = None
    use_tools: Optional[bool] = None
    memory_scene: Optional[str] = None
    decay_model: Optional[str] = None
    vision_enabled: Optional[bool] = None
    # per-agent 参考音频绑定（请求接受；持久化走专用绑定端点，不落盘 agents.json）
    ref_audio_asset_id: Optional[str] = None
    tts_voice: Optional[str] = None


def _ensure_data_dir():
    """确保数据目录存在"""
    os.makedirs(os.path.dirname(AGENTS_CONFIG_PATH), exist_ok=True)


def _seed_agents() -> List[dict]:
    """生成并持久化默认 Agent 种子（缺文件 / 置空 / 解析失败时兜底）。

    #15（CX-O问题汇总报告）: 旧实现仅在文件缺失时注入种子，文件存在但内容
    为空/非列表时静默返回空列表 → 系统无任何默认 Agent 可用。
    """
    now = datetime.now().isoformat()

    default_agent = {
        "id": "default",
        "name": "默认助手",
        "description": "通用AI助手，支持数学计算、记忆管理、提醒设置等多种工具（128k上下文）",
        "system_prompt": DEFAULT_AGENT_SYSTEM_PROMPT,
        "model": "main",
        "temperature": 0.7,
        "max_tokens": 131072,
        "use_memory": True,
        "use_tools": True,
        "memory_scene": "chat",
        "decay_model": "exponential",
        "vision_enabled": False,
        "is_default": True,
        "created_at": now,
        "updated_at": now,
    }

    memory_agent = {
        "id": "memory-agent",
        "name": "记忆管理助手",
        "description": "专业的记忆管理助手，可以通过自然语言管理记忆库（128k上下文）",
        "system_prompt": MEMORY_AGENT_SYSTEM_PROMPT,
        "model": "memory",
        "temperature": 0.3,
        "max_tokens": 131072,
        "use_memory": False,
        "use_tools": True,
        "memory_scene": "task",
        "decay_model": "exponential",
        "vision_enabled": False,
        "is_default": False,
        "created_at": now,
        "updated_at": now,
    }

    _save_agents([default_agent, memory_agent])
    agent_config_cache.set("all_agents", [default_agent, memory_agent])
    return [default_agent, memory_agent]


def _load_agents() -> List[dict]:
    """加载所有 Agent 配置（带缓存；读写委托 agent_store 统一入口）"""
    cached = agent_config_cache.get("all_agents")
    if cached is not None:
        return cached

    _ensure_data_dir()
    if not os.path.exists(AGENTS_CONFIG_PATH):
        return _seed_agents()

    # E1 收敛：委托 agent_store 兼容读（宽松模式：损坏/结构异常 → []），
    # 空/损坏结果由下方种子兜底（#15：文件存在但内容为空/非列表不再静默返回空）
    agents = agent_store.load_agents(AGENTS_CONFIG_PATH)
    if agents:
        agent_config_cache.set("all_agents", agents)
        return agents
    logger.warning("Agent 配置为空或格式异常，注入种子兜底")
    return _seed_agents()


def _save_agents(agents: List[dict]):
    """保存所有 Agent 配置（委托 agent_store：锁内 tmp+os.replace 原子写）"""
    agent_store.save_agents(agents, path=AGENTS_CONFIG_PATH)
    agent_config_cache.delete("all_agents")


def _update_agents_locked(mutator) -> List[dict]:
    """锁内读-改-写（委托 agent_store.update_agents），写后失效读缓存。

    mutator 抛出的任何异常（含 HTTPException）会中止保存（文件保持原样不落盘）
    并向调用方传播；写路径成功后删除 all_agents 缓存，与 _save_agents 语义一致。
    """
    agents = agent_store.update_agents(mutator, path=AGENTS_CONFIG_PATH)
    agent_config_cache.delete("all_agents")
    return agents


def _generate_agent_id() -> str:
    """生成 Agent ID"""
    import uuid

    return f"agent-{uuid.uuid4().hex[:8]}"


def _merge_ref_audio_binding(agent: dict) -> dict:
    """读透传：把 ref_audio_store 中该 Agent 的参考音频绑定合并进 agent 对象展示。

    从不写入 data/agents.json（持久化走专用绑定端点）。返回浅拷贝，不污染原始配置。
    """
    from server import ref_audio_store

    out = dict(agent)
    binding = {}
    agent_id = agent.get("id")
    if agent_id:
        b = ref_audio_store.get_for_agent(agent_id) or {}
        binding = {
            "ref_audio_asset_id": b.get("asset_id"),
            "tts_voice": b.get("tts_voice"),
        }
    out.update(binding)
    return out


class SetAgentRefAudioRequest(BaseModel):
    """设置 Agent 参考音频绑定请求（A2）。"""

    asset_id: str = Field(..., min_length=1)
    tts_voice: Optional[str] = None


@router.get(
    "/agents",
    summary="获取所有 Agent",
    description="获取系统中所有 Agent 的配置列表，包括默认 Agent 和自定义 Agent。",
    response_description="返回 Agent 列表和总数",
)
async def get_agents():
    """获取所有 Agent
    
    Returns:
        dict: 包含 status, agents 列表和 total 总数
    """
    try:
        agents = _load_agents()
        agents = [_merge_ref_audio_binding(a) for a in agents]
        return {"status": "success", "agents": agents, "total": len(agents)}
    except Exception as e:
        logger.error(f"获取Agent列表失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="内部服务器错误")


@router.post(
    "/agents",
    summary="创建新 Agent",
    description="创建一个新的自定义 Agent，可以配置模型、系统提示、记忆和工具使用等参数。",
    response_description="返回创建的 Agent 配置",
)
async def create_agent(request: AgentCreateRequest):
    """创建新 Agent
    
    Args:
        request: Agent 创建请求，包含名称、描述、系统提示等配置
        
    Returns:
        dict: 包含 status 和新创建的 agent 配置
    """
    try:
        now = datetime.now().isoformat()

        # 处理空模型字符串 - 空字符串表示使用默认模型
        model = request.model if request.model and request.model.strip() else "main"

        new_agent = {
            "id": _generate_agent_id(),
            "name": request.name,
            "description": request.description,
            "system_prompt": request.system_prompt,
            "model": model,
            "temperature": request.temperature,
            "max_tokens": request.max_tokens,
            "use_memory": request.use_memory,
            "use_tools": request.use_tools,
            "memory_scene": request.memory_scene,
            "decay_model": request.decay_model,
            "vision_enabled": request.vision_enabled,
            "is_default": False,
            "created_at": now,
            "updated_at": now,
        }

        # 锁内读-改-写：名称重复校验与落盘同锁，消除并发创建的丢失覆盖竞态
        def _mutator(agents):
            # 检查名称是否重复
            if any(a["name"] == request.name for a in agents):
                raise HTTPException(status_code=400, detail=f"Agent 名称 '{request.name}' 已存在")
            agents.append(new_agent)

        _update_agents_locked(_mutator)

        # 语音前缀预热（第 1 项）：新建 agent 的 system_prompt 前缀不在 vLLM cache，
        # 实时语音首轮需全量 prefill（TTFT 多付 ~320ms）。落盘后非阻塞预热，
        # 不改变本端点的同步语义与响应内容。
        warm_agent_prefix_background(new_agent)

        return {"status": "success", "agent": new_agent, "message": "Agent 创建成功"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"创建Agent失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="内部服务器错误")


@router.get(
    "/agents/default",
    summary="获取默认 Agent",
    description="获取系统中标记为 is_default 的 Agent 配置。",
)
async def get_default_agent():
    """获取默认 Agent 配置。

    迁移自 CXHMS: backend/api/routers/agents.py:L280-L311

    对齐 public/interface_stub/agent_service.pyi 的 get_default_agent() 契约。
    优先返回 is_default=True 的 Agent；若无则回退到 id="default"；
    均无则抛 404。

    Returns:
        dict: 包含 status 和 default agent 配置
    """
    try:
        agents = _load_agents()
        # 优先 is_default=True
        default_agent = next((a for a in agents if a.get("is_default", False)), None)
        # 回退到 id="default"
        if default_agent is None:
            default_agent = next((a for a in agents if a.get("id") == "default"), None)

        if not default_agent:
            raise HTTPException(status_code=404, detail="未配置默认 Agent")

        return {"status": "success", "agent": default_agent}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取默认Agent失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="内部服务器错误")


@router.get("/agents/{agent_id}")
async def get_agent(agent_id: str):
    """获取单个 Agent"""
    try:
        agents = _load_agents()
        agent = next((a for a in agents if a["id"] == agent_id), None)

        if not agent:
            raise HTTPException(status_code=404, detail=f"Agent '{agent_id}' 不存在")

        return {"status": "success", "agent": _merge_ref_audio_binding(agent)}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取Agent失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="内部服务器错误")


@router.put("/agents/{agent_id}")
async def update_agent(agent_id: str, request: AgentUpdateRequest):
    """更新 Agent"""
    try:
        updated: dict = {}
        prompt_changed = False

        # 锁内读-改-写：404 校验与字段更新同锁，消除并发更新的丢失覆盖竞态
        def _mutator(agents):
            nonlocal prompt_changed
            agent_index = next((i for i, a in enumerate(agents) if a["id"] == agent_id), None)

            if agent_index is None:
                raise HTTPException(status_code=404, detail=f"Agent '{agent_id}' 不存在")

            agent = agents[agent_index]

            # 更新字段
            update_data = request.model_dump(exclude_unset=True)
            prompt_changed = "system_prompt" in update_data
            for key, value in update_data.items():
                # per-agent 参考音频绑定不落盘 agents.json（走专用绑定端点）
                if key in ("ref_audio_asset_id", "tts_voice"):
                    continue
                if value is not None:
                    # 处理空模型字符串 - 空字符串表示使用默认模型
                    if key == "model" and value and isinstance(value, str) and not value.strip():
                        value = "main"
                    agent[key] = value

            agent["updated_at"] = datetime.now().isoformat()
            updated["agent"] = agent

        _update_agents_locked(_mutator)

        # 语音前缀预热（第 1 项）：仅 system_prompt 变更时该 agent 的前缀 cache 失效，
        # 需重建（其余字段更新不影响前缀，跳过以免无谓的全量 prefill）。
        if prompt_changed:
            warm_agent_prefix_background(updated["agent"])

        return {"status": "success", "agent": updated["agent"], "message": "Agent 更新成功"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"更新Agent失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="内部服务器错误")


def _cleanup_agent_graph_db(agent_id: str) -> None:
    """清理指定助手的图数据库实例及 db 文件。

    迁移自 CXHMS: backend/api/routers/agents.py:L365-L382
    """
    # 从注册表移除并关闭实例（内部会调用 server.core.graph.database.remove_database）
    try:
        from server.dependencies import remove_graph_database
        remove_graph_database(agent_id)
    except Exception as e:
        logger.warning(f"清理图数据库实例失败 (agent_id={agent_id}): {e}")

    # 删除 per-agent db 文件
    try:
        from server.core.graph.config import get_graph_config
        db_path = get_graph_config(agent_id=agent_id).database_path
        if db_path and os.path.exists(db_path):
            os.remove(db_path)
            logger.info(f"已删除图数据库文件: {db_path}")
    except Exception as e:
        logger.warning(f"删除图数据库文件失败 (agent_id={agent_id}): {e}")


def _cleanup_agent_weaviate_collection(agent_id: str) -> None:
    """清理指定助手的 Weaviate per-agent collection。

    迁移自 CXHMS: backend/api/routers/agents.py:L385-L416

    通过 memory_manager._vector_store 获取 WeaviateVectorStore 实例，
    调用 delete_agent_collection(agent_id) 删除 per-agent collection。
    若向量存储未启用或不是 WeaviateVectorStore，则跳过（幂等）。
    """
    try:
        from server.dependencies import _resolve_state

        state = _resolve_state()
        memory_manager = state.memory_manager
        if memory_manager is None:
            logger.debug(f"memory_manager 未就绪，跳过 Weaviate collection 清理 (agent_id={agent_id})")
            return

        vector_store = getattr(memory_manager, "_vector_store", None)
        if vector_store is None:
            logger.debug(f"向量存储未启用，跳过 Weaviate collection 清理 (agent_id={agent_id})")
            return

        # 仅 WeaviateVectorStore 支持 per-agent collection
        delete_fn = getattr(vector_store, "delete_agent_collection", None)
        if delete_fn is None:
            logger.debug(
                f"向量存储 {type(vector_store).__name__} 不支持 per-agent collection，跳过清理 (agent_id={agent_id})"
            )
            return

        delete_fn(agent_id)
    except Exception as e:
        logger.warning(f"清理 Weaviate per-agent collection 失败 (agent_id={agent_id}): {e}")


def _cleanup_agent_memory_tables(agent_id: str) -> None:
    """清理指定助手的 per-agent 记忆表及映射记录。

    迁移自 CXHMS: backend/api/routers/agents.py:L419-L485

    - DROP TABLE memories_{safe_agent_id}（如果存在）
    - DELETE FROM agent_memory_tables WHERE agent_id = ?
    - DELETE FROM rejected_content WHERE session_id LIKE 'agent-{agent_id}%'
      （会话 id 约定为 f"agent-{agent_id}"，见 chat.py / chat_helpers.py）
    """
    try:
        from server.dependencies import _resolve_state

        state = _resolve_state()
        memory_manager = state.memory_manager
        if memory_manager is None:
            logger.debug(f"memory_manager 未就绪，跳过记忆表清理 (agent_id={agent_id})")
            return

        # 复用 MemoryManager 的表名生成逻辑，确保命名一致
        table_name = memory_manager._get_table_name(agent_id)
        if table_name == "memories":
            # default agent 不清理主表
            logger.debug(f"默认 agent 不清理主表 (agent_id={agent_id})")
            return

        conn = memory_manager._get_connection()
        try:
            cursor = conn.cursor()

            # 1. 检查表是否存在，存在则 DROP
            cursor.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                (table_name,),
            )
            if cursor.fetchone():
                cursor.execute(f"DROP TABLE IF EXISTS {table_name}")
                logger.info(f"已删除 agent 记忆表: {table_name} (agent_id={agent_id})")
            else:
                logger.debug(f"agent 记忆表不存在，跳过 DROP (agent_id={agent_id}, table={table_name})")

            # 2. 删除 agent_memory_tables 中的映射记录
            cursor.execute(
                "DELETE FROM agent_memory_tables WHERE agent_id = ?",
                (agent_id,),
            )
            deleted_rows = cursor.rowcount
            if deleted_rows > 0:
                logger.info(
                    f"已删除 agent_memory_tables 映射记录: {deleted_rows} 条 (agent_id={agent_id})"
                )

            # 3. 删除 rejected_content 中该 agent 的记录（通过 session_id 前缀匹配）
            cursor.execute(
                "DELETE FROM rejected_content WHERE session_id LIKE ?",
                (f"agent-{agent_id}%",),
            )
            rejected_deleted = cursor.rowcount
            if rejected_deleted > 0:
                logger.info(
                    f"已删除 rejected_content 记录: {rejected_deleted} 条 (agent_id={agent_id})"
                )

            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        logger.warning(f"清理 agent 记忆表失败 (agent_id={agent_id}): {e}")


def _legacy_knowledge_land_owned_by(db_path: str, agent_id: str) -> tuple[bool, str]:
    """校验知识库旧落点是否全部归属指定 agent（旧落点无独立归属元数据）。

    知识库侧没有类似记忆表 `agent_memory_tables` 的归属登记，只能以「旧落点
    SQLite 库内记录的 `agent_id` 列」作为归属证据；因此仅在以下条件同时成立时
    才允许清理旧落点：

    - 旧落点数据库文件存在；
    - 库内 `knowledge_documents` / `knowledge_items` 的 `DISTINCT agent_id`
      要么为空（无记录），要么全部等于当前 `agent_id`。

    库损坏 / 无法读取 / 存在他人记录 → 返回 ``False``（调用方保留旧落点并 warning），
    避免旧规则后缀塌缩（`a-b` 与 `a_b` 同名）时误删其他 agent 的数据。

    Args:
        db_path: 旧落点 SQLite 数据库绝对路径
        agent_id: 当前待删除的原始 agent 标识

    Returns:
        ``(可清理?, 说明)``
    """
    import sqlite3

    if not os.path.isfile(db_path):
        return False, "旧落点数据库不存在，无法确认归属"
    uri = "file:{}?mode=ro".format(str(db_path).replace("\\", "/"))
    try:
        conn = sqlite3.connect(uri, uri=True)
        try:
            for table in ("knowledge_documents", "knowledge_items"):
                try:
                    rows = conn.execute(
                        f"SELECT DISTINCT agent_id FROM {table}"
                    ).fetchall()
                except sqlite3.Error:
                    continue  # 旧库可能缺表，按「该表无记录」处理
                owners = {str(row[0]) for row in rows if row and row[0] is not None}
                foreign = sorted(owners - {str(agent_id)})
                if foreign:
                    return False, f"旧落点记录归属其他 agent: {foreign}"
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - 旧库损坏只保留不删除
        return False, f"旧落点归属校验失败: {exc}"
    return True, "旧落点记录全部归属当前 agent"


def _cleanup_agent_knowledge(agent_id: str) -> None:
    """清理指定 agent 的独立知识库资源（default 受保护，不清理）。

    不依赖 registry / manager 是否存活（重启后删除从未访问过的 agent 亦可清理）：
    - registry 存在时关闭其已缓存 manager（只关闭，不删 collection，避免绕过归属判定）；
    - 无论 registry 是否存在、manager 是否被缓存，都独立执行一次 collection 删除
      （新落点名 + 旧落点名，旧落点名仅在归属校验通过时删除）；
    - 新落点无条件删除 SQLite 数据库（含 -wal/-shm）与文件目录；
    - 旧落点（改造前落点）经归属校验通过后同样删除，校验不通过则保留并 warning，
      否则存量数据会永久残留。

    幂等：重复调用时不存在的落点直接跳过，不抛 ``FileNotFoundError``。
    """
    import shutil

    try:
        from server.core.knowledge.config import (
            load_knowledge_config,
            resolve_project_path,
        )
        from server.core.knowledge.manager import (
            DEFAULT_AGENT_ID,
            legacy_safe_agent_id,
            safe_agent_id,
        )
        from server.dependencies import _resolve_state

        safe = safe_agent_id(agent_id)
        if safe == DEFAULT_AGENT_ID:
            logger.debug(f"默认 agent 不清理知识库 (agent_id={agent_id})")
            return

        state = _resolve_state()
        registry = getattr(state, "knowledge_registry", None)

        # 配置来源：优先注册表配置，缺失时按 server.config 的 knowledge 段加载
        config = getattr(registry, "config", None)
        if not config:
            try:
                config = load_knowledge_config()
            except Exception as exc:  # noqa: BLE001 - 配置加载失败只降级不抛
                logger.warning(
                    f"加载知识库配置失败，跳过配置相关删除 (agent_id={agent_id}): {exc}"
                )
                config = None

        # 1. 关闭已缓存管理器——走 remove_manager（关闭但不删 collection），
        #    让下游「按归属判定后显式删除 collection」成为唯一删除入口；
        #    旧 registry 无 remove_manager 时回退 close_agent。
        if registry is not None:
            try:
                close_cached = getattr(registry, "remove_manager", None) or getattr(
                    registry, "close_agent"
                )
                close_cached(agent_id)
            except Exception as exc:  # noqa: BLE001 - 关闭失败不阻塞后续清理
                logger.warning(f"关闭 agent 知识库管理器失败 (agent_id={agent_id}): {exc}")

        if not config:
            logger.warning(f"知识库配置不可用，跳过 collection/db/文件清理 (agent_id={agent_id})")
            return

        # 2. 解析待清理落点：新落点无条件 + 旧落点（归属校验通过才清理）
        db_dir = resolve_project_path(str(config.get("db_dir", "data")))
        prefix = str(config.get("db_filename_prefix", "knowledge"))
        files_base = resolve_project_path(
            str(config.get("files_dir", "data/knowledge_files"))
        )
        lands: list[str] = [safe]
        legacy_owned = False
        legacy = legacy_safe_agent_id(agent_id)
        if legacy not in (DEFAULT_AGENT_ID, safe):
            legacy_db = os.path.join(db_dir, f"{prefix}_{legacy}.db")
            legacy_owned, reason = _legacy_knowledge_land_owned_by(legacy_db, agent_id)
            if legacy_owned:
                lands.append(legacy)
                logger.info(f"清理 agent 知识库旧落点 '{legacy}'（{reason}）")
            else:
                logger.warning(
                    f"保留 agent 知识库旧落点 '{legacy}'（{reason}）"
                    f"(agent_id={agent_id})"
                )

        # 3. 删除 collection——不依赖 manager 是否被缓存；旧落点名跟随归属判定
        try:
            from server.core.knowledge.vector_index import KnowledgeVectorIndex

            index = KnowledgeVectorIndex(config=config)
            try:
                index.delete_agent_collection(agent_id, include_legacy=legacy_owned)
            finally:
                index.close()
        except Exception as exc:  # noqa: BLE001 - 向量不可用只降级
            logger.warning(
                f"删除 agent 知识库 collection 失败 (agent_id={agent_id}): {exc}"
            )

        # 4. 删除 db 文件（含 WAL/SHM）与文件目录
        for slug in lands:
            # 4.1 删除 per-agent SQLite 数据库文件（含 WAL/SHM），不依赖 registry 是否存在
            db_path = os.path.join(db_dir, f"{prefix}_{slug}.db")
            for suffix in ("", "-wal", "-shm"):
                candidate = f"{db_path}{suffix}"
                if os.path.exists(candidate):
                    try:
                        os.remove(candidate)
                        logger.info(f"已删除 agent 知识库数据库文件: {candidate}")
                    except OSError as exc:
                        logger.warning(
                            f"删除 agent 知识库数据库文件失败 ({candidate}): {exc}"
                        )

            # 4.2 删除 per-agent 文件目录
            files_root = os.path.join(files_base, slug)
            if os.path.isdir(files_root):
                shutil.rmtree(files_root, ignore_errors=True)
                logger.info(f"已删除 agent 知识库文件目录: {files_root}")
    except Exception as e:
        logger.warning(f"清理 agent 知识库失败 (agent_id={agent_id}): {e}")


def _cleanup_agent_resources(agent_id: str) -> None:
    """清理指定助手的全部 per-agent 资源（图数据库 + Weaviate collection + 记忆表 + 知识库）。

    迁移自 CXHMS: backend/api/routers/agents.py:L488-L492
    """
    _cleanup_agent_graph_db(agent_id)
    _cleanup_agent_weaviate_collection(agent_id)
    _cleanup_agent_memory_tables(agent_id)
    _cleanup_agent_knowledge(agent_id)


@router.delete("/agents/{agent_id}")
async def delete_agent(agent_id: str):
    """删除 Agent"""
    try:
        # 锁内读-改-写：404/400 校验与删除同锁，消除并发删除的重复清理竞态
        def _mutator(agents):
            agent = next((a for a in agents if a["id"] == agent_id), None)

            if not agent:
                raise HTTPException(status_code=404, detail=f"Agent '{agent_id}' 不存在")

            if agent.get("is_default", False) or agent_id == "default":
                # #17（CX-O问题汇总报告）: is_default 标记可自由转移，仅凭标记
                # 保护会被绕过——先转移标记再删旧默认。id="default" 是共享资源
                # 锚点（记忆/图/会话兜底），无条件禁删。
                raise HTTPException(status_code=400, detail="不能删除默认 Agent 或系统锚点 Agent")

            agents[:] = [a for a in agents if a["id"] != agent_id]

        _update_agents_locked(_mutator)

        # 清理该助手的全部 per-agent 资源（图数据库 + Weaviate collection + 记忆表）
        await run_io(_cleanup_agent_resources, agent_id)

        return {"status": "success", "message": f"Agent '{agent_id}' 已删除"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"删除Agent失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="内部服务器错误")


@router.post("/agents/{agent_id}/default")
async def set_default_agent(agent_id: str):
    """将指定 Agent 设为默认 Agent（全局唯一：同事务清除其他 Agent 的 is_default）。

    目标 Agent 不存在返回 404；不删除任何数据，仅转移 is_default 标记。
    保留 id="default" Agent 作为共享资源锚点（记忆/图/会话兜底），其 is_default
    标记可被转移，但该 Agent 实体仍存在。
    """
    try:
        target: dict = {}

        # 锁内读-改-写：404 校验与全局唯一 is_default 转移同锁，消除并发转移竞态
        def _mutator(agents):
            found = next((a for a in agents if a["id"] == agent_id), None)
            if not found:
                raise HTTPException(status_code=404, detail=f"Agent '{agent_id}' 不存在")

            for agent in agents:
                agent["is_default"] = agent["id"] == agent_id
                agent["updated_at"] = datetime.now().isoformat()
            target["agent"] = found

        _update_agents_locked(_mutator)

        found = target["agent"]
        return {"status": "success", "agent": found, "message": f"已设为默认 Agent：{found.get('name', agent_id)}"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"设置默认Agent失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="内部服务器错误")


@router.post("/agents/{agent_id}/clone")
async def clone_agent(agent_id: str):
    """克隆 Agent"""
    try:
        cloned: dict = {}

        # 锁内读-改-写：404 校验与克隆落盘同锁，消除并发克隆的丢失覆盖竞态
        def _mutator(agents):
            source_agent = next((a for a in agents if a["id"] == agent_id), None)

            if not source_agent:
                raise HTTPException(status_code=404, detail=f"Agent '{agent_id}' 不存在")

            now = datetime.now().isoformat()
            new_agent = {
                **source_agent,
                "id": _generate_agent_id(),
                "name": f"{source_agent['name']} (副本)",
                "is_default": False,
                "created_at": now,
                "updated_at": now,
            }

            agents.append(new_agent)
            cloned["agent"] = new_agent

        _update_agents_locked(_mutator)

        return {"status": "success", "agent": cloned["agent"], "message": "Agent 克隆成功"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"克隆Agent失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="内部服务器错误")


@router.get("/agents/{agent_id}/stats")
async def get_agent_stats(agent_id: str):
    """获取 Agent 统计信息"""
    from server.dependencies import get_context_manager

    try:
        agents = _load_agents()
        agent = next((a for a in agents if a["id"] == agent_id), None)

        if not agent:
            raise HTTPException(status_code=404, detail=f"Agent '{agent_id}' 不存在")

        context_mgr = get_context_manager()
        # 获取使用该 Agent 的会话数量
        # 修复：ContextManager 无 list_sessions 方法（正确入口为 get_sessions）；
        # sessions 表无顶层 agent_id 列，agent 归属记录在每项嵌套 metadata dict 中
        # 修复：async 端点内同步直调 sqlite 查询会阻塞事件循环，经 run_io 卸载到 IO 线程池
        sessions = await run_io(context_mgr.get_sessions)
        agent_sessions = [
            s for s in sessions
            if (s.get("metadata") or {}).get("agent_id") == agent_id
        ]

        return {
            "status": "success",
            "agent_id": agent_id,
            "session_count": len(agent_sessions),
            "total_messages": sum(s.get("message_count", 0) for s in agent_sessions),
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取Agent统计失败: {e}", exc_info=True)
        # 修复：异常分支不再谎报 status="success"，显式降级为 error 语义；
        # 计数字段保持返回 0 以兼容既有消费方
        return {
            "status": "error",
            "success": False,
            "agent_id": agent_id,
            "session_count": 0,
            "total_messages": 0,
            "error": str(e),
        }


@router.get("/agents/{agent_id}/context")
async def get_agent_context(agent_id: str, limit: int = 20):
    """获取Agent上下文

    Args:
        agent_id: Agent唯一标识
        limit: 返回的最大消息数量
    """
    from server.core.context.agent_context_manager import get_agent_context_manager

    try:
        agents = _load_agents()
        agent = next((a for a in agents if a["id"] == agent_id), None)

        if not agent:
            raise HTTPException(status_code=404, detail=f"Agent '{agent_id}' 不存在")

        context_mgr = get_agent_context_manager()
        # G1/A6: 上下文摘要/历史读取为同步文件 IO，经 run_io 卸载到 IO 线程池
        summary = await run_io(context_mgr.get_context_summary, agent_id)
        messages = await run_io(context_mgr.get_message_history, agent_id, limit=limit)

        return {
            "status": "success",
            "agent_id": agent_id,
            "has_context": summary.get("has_context", False),
            "session_id": summary.get("session_id"),
            "last_active": summary.get("last_active"),
            "created_at": summary.get("created_at"),
            "updated_at": summary.get("updated_at"),
            "total_messages": summary.get("total_messages", 0),
            "role_counts": summary.get("role_counts", {}),
            "recent_messages": messages,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取Agent上下文失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"获取Agent上下文失败: {str(e)}")


@router.delete("/agents/{agent_id}/context")
async def clear_agent_context(agent_id: str):
    """清空Agent上下文

    Args:
        agent_id: Agent唯一标识
    """
    from server.core.context.agent_context_manager import get_agent_context_manager

    try:
        agents = _load_agents()
        agent = next((a for a in agents if a["id"] == agent_id), None)

        if not agent:
            raise HTTPException(status_code=404, detail=f"Agent '{agent_id}' 不存在")

        context_mgr = get_agent_context_manager()
        # G1/A6: clear_context 含上下文文件 unlink（同步 IO），经 run_io 卸载
        await run_io(context_mgr.clear_context, agent_id)

        return {"status": "success", "message": f"Agent '{agent_id}' 的上下文已清空"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"清空Agent上下文失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"清空Agent上下文失败: {str(e)}")


# --------------------------------------------------------------------------- #
# A2. per-agent 参考音频绑定端点（运行真源在 ref_audio_store，不落盘 agents.json）
# --------------------------------------------------------------------------- #

def _get_agent_or_404(agent_id: str) -> dict:
    """按 agent_id 取 Agent 配置，不存在抛 404。"""
    agents = _load_agents()
    agent = next((a for a in agents if a["id"] == agent_id), None)
    if not agent:
        raise HTTPException(status_code=404, detail=f"Agent '{agent_id}' 不存在")
    return agent


def _ref_binding_body(agent_id: str) -> dict:
    """组装绑定返回体 {status, agent_id, asset_id, tts_voice}。"""
    from server import ref_audio_store

    b = ref_audio_store.get_for_agent(agent_id) or {}
    return {
        "status": "success",
        "agent_id": agent_id,
        "asset_id": b.get("asset_id"),
        "tts_voice": b.get("tts_voice"),
    }


@router.get("/agents/{agent_id}/ref-audio", summary="查询 Agent 参考音频绑定")
async def get_agent_ref_audio(agent_id: str):
    """返回 Agent 绑定的参考音频 {asset_id, tts_voice}。"""
    try:
        _get_agent_or_404(agent_id)
        return _ref_binding_body(agent_id)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"查询Agent参考音频绑定失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="内部服务器错误")


@router.put("/agents/{agent_id}/ref-audio", summary="设置 Agent 参考音频绑定")
async def set_agent_ref_audio(agent_id: str, request: SetAgentRefAudioRequest):
    """为 Agent 绑定参考音频资产。

    - asset 必须存在（不存在/已删除返回 404 + 错误提示）。
    - 成功返回更新后的绑定。
    """
    from server import ref_audio_store
    from server.qwen3_tts_provider import RefAudioNotFoundError

    try:
        _get_agent_or_404(agent_id)
        b = ref_audio_store.set_for_agent(
            agent_id, request.asset_id, tts_voice=request.tts_voice
        )
        return {
            "status": "success",
            "agent_id": agent_id,
            "asset_id": b.get("asset_id"),
            "tts_voice": b.get("tts_voice"),
        }
    except RefAudioNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"设置Agent参考音频绑定失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="内部服务器错误")


@router.delete("/agents/{agent_id}/ref-audio", summary="清除 Agent 参考音频绑定")
async def clear_agent_ref_audio(agent_id: str):
    """清除 Agent 的参考音频绑定（不删除资产本身）。"""
    from server import ref_audio_store

    try:
        _get_agent_or_404(agent_id)
        ref_audio_store.clear_for_agent(agent_id)
        return {
            "status": "success",
            "agent_id": agent_id,
            "asset_id": None,
            "tts_voice": None,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"清除Agent参考音频绑定失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="内部服务器错误")
