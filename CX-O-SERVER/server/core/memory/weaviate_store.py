"""
Weaviate 向量存储实现
支持 Embedded Weaviate 和普通 Weaviate 两种模式
"""

import asyncio
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Dict, List, Optional

from server.config import Settings
from server.core.logging_config import get_contextual_logger
from server.core.utils import agent_storage_slug, resolve_agent_slug

if TYPE_CHECKING:
    from .vector_store import SyncResult

logger = get_contextual_logger(__name__)


def _to_rfc3339(ts: str) -> str:
    """将时间戳归一化为 Weaviate DATE 属性要求的 RFC3339（带时区）格式。

    SQLite 库内时间为本地 naive isoformat；无时区时按本地时区补齐再转 UTC，
    避免 naive 时间戳被 Weaviate 拒绝。解析失败时回退当前 UTC 时间。
    """
    try:
        text = str(ts).strip().replace("Z", "+00:00")
        if " " in text:
            text = text.replace(" ", "T", 1)
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.astimezone()
        return dt.astimezone(timezone.utc).isoformat()
    except (ValueError, TypeError):
        return datetime.now(timezone.utc).isoformat()


@dataclass
class WeaviateConfig:
    """Weaviate 配置"""

    host: str = "localhost"
    port: int = 8080
    grpc_port: int = 50051
    embedded: bool = False
    vector_size: int = 768
    schema_class: str = "CXOMemory"
    api_key: Optional[str] = None


class WeaviateVectorStore:
    """Weaviate 向量存储实现"""

    def __init__(
        self,
        host: str = "localhost",
        port: int = 8080,
        grpc_port: int = 50051,
        embedded: bool = False,
        vector_size: int = 768,
        schema_class: str = "CXOMemory",
        embedding_model=None,
        api_key: Optional[str] = None,
    ):
        self.host = host
        self.port = port
        self.grpc_port = grpc_port
        self.embedded = embedded
        self.vector_size = vector_size
        self.schema_class = schema_class
        self.embedding_model = embedding_model
        self.api_key = api_key

        self._client = None
        self._lock = threading.Lock()
        # per-agent collection 名解析缓存（同一 agent 恒定落到同一 collection）
        self._collection_name_cache: Dict[str, str] = {}
        self._initialize_client()

    def _initialize_client(self):
        """初始化 Weaviate 客户端"""
        try:
            import weaviate
            from weaviate.classes.init import AdditionalConfig, Timeout

            if self.embedded:
                # 使用 Embedded Weaviate
                self._client = weaviate.connect_to_embedded(
                    version="1.26.1", persistence_data_path="./data/weaviate_embedded"
                )
                logger.info("Embedded Weaviate 已启动")
            else:
                # 连接到普通 Weaviate
                headers = {}
                if self.api_key:
                    headers["X-OpenAI-Api-Key"] = self.api_key

                self._client = weaviate.connect_to_local(
                    host=self.host,
                    port=self.port,
                    grpc_port=self.grpc_port,
                    headers=headers,
                    # 显式启用初始化检查：gRPC 不可用时直接抛错，
                    # 禁止静默降级为纯 HTTP 数据面（本项目要求数据面走 gRPC）
                    skip_init_checks=False,
                    additional_config=AdditionalConfig(
                        timeout=Timeout(init=2, query=45, insert=120)
                    ),
                )
                logger.info(
                    f"Weaviate 客户端已连接: http={self.host}:{self.port} grpc={self.host}:{self.grpc_port}"
                )

            # per-agent collection 懒创建：初始化时不预建 collection，
            # 首次写入时由 _ensure_collection_for_agent(agent_id) 按需创建。
            # 仅预建 default collection 以保持向后兼容。
            self._ensure_collection_for_agent("default")

        except ImportError:
            logger.error("weaviate-client 未安装，请运行: pip install weaviate-client>=4.0.0")
            self._client = None
        except Exception as e:
            logger.error(f"Weaviate 初始化失败: {e}")
            self._client = None

    def _collection_name_for_agent(self, agent_id: str = "default") -> str:
        """根据 agent_id 生成 per-agent collection 名。

        - agent_id 为 "default" / 空值时返回 ``self.schema_class``（默认
          ``CXOMemory``），保持向后兼容
        - 其他返回 ``{schema_class}_{可读前缀}_{sha1(agent_id)[:8]}``
          （如 ``CXOMemory_abc123_1a2b3c4d``）。旧规则把 ``a-b`` 与 ``a_b``、
          中文名等统一替换为 ``_`` 后同名，导致不同 agent 共用同一 collection。
        - 存量兼容：首次解析时若新 collection 不存在而旧规则 collection 存在，
          沿用旧名（只读复用，不迁移、不删除），并记录一条 INFO。

        迁移自 CXHMS: backend/core/memory/weaviate_store.py:L100-L112
        """
        if not agent_id or agent_id == "default":
            return self.schema_class

        key = str(agent_id)
        cached = self._collection_name_cache.get(key)
        if cached:
            return cached

        slug = agent_storage_slug(key)
        if self._client is None:
            # 未连接时不做存在性探测（也无法探测），保持新规则命名且不落缓存
            return f"{self.schema_class}_{slug}"

        slug, _using_legacy = resolve_agent_slug(key, self._collection_exists)
        collection_name = f"{self.schema_class}_{slug}"
        self._collection_name_cache[key] = collection_name
        return collection_name

    def _collection_exists(self, slug: str) -> bool:
        """探测按后缀拼出的 collection 是否存在（探测失败按不存在处理）。"""
        if self._client is None:
            return False
        try:
            return bool(self._client.collections.exists(f"{self.schema_class}_{slug}"))
        except Exception as e:  # noqa: BLE001 - 探测失败只降级，不阻断业务
            logger.debug(f"探测 Weaviate collection 是否存在失败 ({slug}): {e}")
            return False

    def _ensure_collection_for_agent(self, agent_id: str = "default") -> None:
        """按需为指定 agent 创建 collection（懒创建）。

        - agent_id="default" 时创建/检查 default collection（``self.schema_class``）
        - 其他 agent_id 时创建/检查 per-agent collection
        - 移除了 agent_id property（per-agent collection 已隔离，不再需要字段过滤）

        迁移自 CXHMS: backend/core/memory/weaviate_store.py:L114-L150
        """
        if not self._client:
            return

        collection_name = self._collection_name_for_agent(agent_id)

        try:
            if not self._client.collections.exists(collection_name):
                from weaviate.classes.config import Configure, DataType, Property

                self._client.collections.create(
                    name=collection_name,
                    vectorizer_config=Configure.Vectorizer.none(),
                    properties=[
                        Property(name="content", data_type=DataType.TEXT),
                        Property(name="memory_id", data_type=DataType.INT),
                        Property(name="memory_type", data_type=DataType.TEXT),
                        Property(name="importance", data_type=DataType.NUMBER),
                        Property(name="tags", data_type=DataType.TEXT_ARRAY),
                        Property(name="created_at", data_type=DataType.DATE),
                        Property(name="workspace_id", data_type=DataType.TEXT),
                        Property(name="is_archived", data_type=DataType.BOOL),
                        Property(name="emotion_score", data_type=DataType.NUMBER),
                    ],
                )
                logger.info(f"Weaviate per-agent 集合已创建: {collection_name} (agent_id={agent_id})")
            else:
                logger.debug(f"Weaviate per-agent 集合已存在: {collection_name}")

        except Exception as e:
            logger.error(f"创建/检查 Weaviate 集合失败 (agent_id={agent_id}): {e}")

    async def has_agent_collection(self, agent_id: str = "default") -> bool:
        """探测指定 agent 的 per-agent 集合是否存在（供检索侧短路空集合）。

        不存在的集合上执行 ``near_vector`` 会在 Weaviate 侧走 class-not-found
        失败路径（实测恒定 ~155ms），且必然查不到任何向量——检索前先探存在性
        （实测 ~2ms）可省下这段纯空转。集合不存在 ⇒ 该 agent 向量记忆数为 0，
        跳过向量通道与"查询得到空结果"等价。

        不做进程内缓存：集合由写入路径 ``_ensure_collection_for_agent`` 创建，
        每轮实时探测（~2ms）避免"集合后来创建但被缓存判死"的陈旧风险。
        探测异常返回 True（保守：不短路，走原查询路径，最坏等于现状）。
        """
        if not self._client:
            return False
        collection_name = self._collection_name_for_agent(agent_id)
        try:
            return await asyncio.to_thread(
                self._client.collections.exists, collection_name
            )
        except Exception as e:  # noqa: BLE001 - 探测失败不短路
            logger.warning(f"Weaviate 集合存在性探测失败 {collection_name}: {e}")
            return True

    def is_available(self) -> bool:
        """检查向量存储是否可用"""
        if not self._client:
            return False
        try:
            return self._client.is_ready()
        except Exception:
            return False

    async def add_memory_vector(
        self, memory_id: int, content: str, embedding: List[float], metadata: Dict = None,
        agent_id: str = "default", created_at: Optional[str] = None,
    ) -> bool:
        """添加记忆向量到 per-agent collection

        迁移自 CXHMS: backend/core/memory/weaviate_store.py:L161-L203

        created_at：记忆的真实创建时间（RFC3339 归一化后入库）。缺省取当前时刻。
        必须传真实值——时间衰减（calculate_time_score）以向量 payload 的 created_at
        为准；若恒为写入时刻，时间旅行/长期记忆的时间通道将失效（该忘的忘不掉）。
        """
        if not self._client:
            return False

        try:
            # 从 metadata 中获取 agent_id（优先使用参数）
            effective_agent_id = agent_id
            if effective_agent_id == "default" and metadata and metadata.get("agent_id"):
                effective_agent_id = metadata["agent_id"]

            # 懒创建 per-agent collection
            self._ensure_collection_for_agent(effective_agent_id)

            collection_name = self._collection_name_for_agent(effective_agent_id)
            collection = self._client.collections.get(collection_name)

            # 准备数据对象（per-agent collection 已隔离，不再需要 agent_id property）
            data_object = {
                "content": content,
                "memory_id": memory_id,
                "memory_type": metadata.get("type", "long_term") if metadata else "long_term",
                "importance": metadata.get("importance_score", 0.6) if metadata else 0.6,
                "tags": metadata.get("tags", []) if metadata else [],
                "created_at": _to_rfc3339(created_at) if created_at else datetime.now(timezone.utc).isoformat(),
                "workspace_id": metadata.get("workspace_id", "default") if metadata else "default",
                "is_archived": metadata.get("is_archived", False) if metadata else False,
                "emotion_score": metadata.get("emotion_score", 0.0) if metadata else 0.0,
            }

            # 插入数据
            collection.data.insert(properties=data_object, vector=embedding)

            logger.debug(
                f"Weaviate 向量已添加: memory_id={memory_id}, collection={collection_name}"
            )
            return True

        except Exception as e:
            logger.error(f"Weaviate 添加向量失败: {e}")
            return False

    async def search_similar(
        self,
        query_embedding: List[float],
        limit: int = 10,
        memory_type: str = None,
        min_score: float = None,
        filters: Dict = None,
        agent_id: str = "default",
    ) -> List[Dict]:
        """在 per-agent collection 中搜索相似向量

        迁移自 CXHMS: backend/core/memory/weaviate_store.py:L205-L294
        """
        if min_score is None:
            min_score = Settings().config.limits.memory.vector_min_score
        if not self._client:
            return []

        try:
            collection_name = self._collection_name_for_agent(agent_id)
            collection = self._client.collections.get(collection_name)

            # 构建查询
            query = collection.query.near_vector(
                near_vector=query_embedding, limit=limit, return_metadata=["distance"]
            )

            # 添加过滤器（per-agent collection 已隔离，不再需要 agent_id 过滤）
            if memory_type or filters:
                from weaviate.classes.query import Filter

                filter_conditions = []
                if memory_type:
                    filter_conditions.append(Filter.by_property("memory_type").equal(memory_type))
                if filters:
                    if filters.get("is_archived") is not None:
                        filter_conditions.append(
                            Filter.by_property("is_archived").equal(filters["is_archived"])
                        )
                    if filters.get("workspace_id"):
                        filter_conditions.append(
                            Filter.by_property("workspace_id").equal(filters["workspace_id"])
                        )

                if filter_conditions:
                    query = query.with_filters(Filter.all_of(filter_conditions))

            # 执行查询
            results = query.objects

            # 处理结果
            filtered_results = []
            for obj in results:
                # Weaviate 返回的是余弦距离，范围 [0, 2]
                # 归一化到 [0, 1]: (2 - distance) / 2 （与 CXHMS 1 - distance/2 等价）
                distance = obj.metadata.distance if obj.metadata else 0
                similarity_score = (2 - distance) / 2

                if similarity_score >= min_score:
                    filtered_results.append(
                        {
                            "memory_id": obj.properties.get("memory_id"),
                            "score": similarity_score,
                            "content": obj.properties.get("content"),
                            "metadata": {
                                "type": obj.properties.get("memory_type"),
                                "importance_score": obj.properties.get("importance"),
                                "tags": obj.properties.get("tags"),
                                "created_at": obj.properties.get("created_at"),
                                "workspace_id": obj.properties.get("workspace_id"),
                                "is_archived": obj.properties.get("is_archived"),
                                "agent_id": agent_id,
                            },
                        }
                    )

            return filtered_results

        except Exception as e:
            logger.error(f"Weaviate 向量搜索失败: {e}")
            return []

    async def delete_by_memory_id(self, memory_id: int, agent_id: str = "default") -> bool:
        """根据记忆ID删除向量（在 per-agent collection 中）

        迁移自 CXHMS: backend/core/memory/weaviate_store.py:L296-L324
        """
        if not self._client:
            return False

        try:
            collection_name = self._collection_name_for_agent(agent_id)
            collection = self._client.collections.get(collection_name)

            # 查找并删除
            from weaviate.classes.query import Filter

            # 同一 memory_id 可能被多次写入（重复 upsert / 历史残留），单次 limit=1 只删一条
            # 会留下仍可被检索命中的孤儿向量——循环删到该 id 无命中为止，上限 100 次防死循环。
            deleted = False
            for _ in range(100):
                result = collection.query.fetch_objects(
                    filters=Filter.by_property("memory_id").equal(memory_id), limit=1
                )
                if not result.objects:
                    break
                collection.data.delete_by_id(result.objects[0].uuid)
                deleted = True
            else:
                logger.warning(
                    f"Weaviate 向量删除未收敛（可能仍有残留）: memory_id={memory_id}, "
                    f"collection={collection_name}"
                )

            if deleted:
                logger.debug(
                    f"Weaviate 向量已删除: memory_id={memory_id}, collection={collection_name}"
                )
                return True

            return False

        except Exception as e:
            logger.error(f"Weaviate 删除向量失败: {e}")
            return False

    async def shift_created_at(self, shifts: Dict[str, str], agent_id: str = "default") -> int:
        """按记忆 ID 批量回拨 per-agent collection 内 payload 的 created_at。

        评测时间旅行的向量侧同步：SQLite 的 created_at/updated_at 回拨后，
        向量 payload 若仍保持写入时刻，hybrid 向量检索（主通道）读到的时间
        恒为"刚创建"，时间衰减通道失效——该忘的记忆永远忘不掉。

        Args:
            shifts: {str(memory_id): 回拨后的 created_at（任意可解析时间戳，
                内部经 _to_rfc3339 归一化）}
            agent_id: 目标 agent（决定 per-agent collection）

        Returns:
            实际回拨的对象数（不存在的 memory_id 跳过）
        """
        if not self._client or not shifts:
            return 0

        shifted = 0
        try:
            collection_name = self._collection_name_for_agent(agent_id)
            collection = self._client.collections.get(collection_name)

            from weaviate.classes.query import Filter

            for memory_id_str, new_created_at in shifts.items():
                try:
                    result = collection.query.fetch_objects(
                        filters=Filter.by_property("memory_id").equal(int(memory_id_str)),
                        limit=1,
                    )
                    if not result.objects:
                        continue
                    collection.data.update(
                        uuid=result.objects[0].uuid,
                        properties={"created_at": _to_rfc3339(new_created_at)},
                    )
                    shifted += 1
                except Exception as e:
                    logger.warning(
                        f"Weaviate created_at 回拨失败: memory_id={memory_id_str}, "
                        f"collection={collection_name}, error={e}"
                    )

            logger.info(
                f"Weaviate created_at 回拨完成: agent={agent_id}, "
                f"requested={len(shifts)}, shifted={shifted}"
            )
            return shifted
        except Exception as e:
            logger.error(f"Weaviate created_at 批量回拨失败: {e}", exc_info=True)
            return shifted

    async def update_memory_vector(
        self, memory_id: int, content: str, embedding: List[float], metadata: Dict = None,
        agent_id: str = "default", created_at: Optional[str] = None,
    ) -> bool:
        """更新记忆向量（在 per-agent collection 中）

        迁移自 CXHMS: backend/core/memory/weaviate_store.py:L326-L349
        """
        if not self._client:
            return False

        try:
            # 从 metadata 提取 agent_id（优先使用参数）
            effective_agent_id = agent_id
            if effective_agent_id == "default" and metadata and metadata.get("agent_id"):
                effective_agent_id = metadata["agent_id"]

            # 先删除旧向量
            await self.delete_by_memory_id(memory_id, agent_id=effective_agent_id)
            # 添加新向量
            return await self.add_memory_vector(
                memory_id, content, embedding, metadata, agent_id=effective_agent_id,
                created_at=created_at,
            )

        except Exception as e:
            logger.error(f"Weaviate 更新向量失败: {e}")
            return False

    async def get_vector_by_id(self, memory_id: int, agent_id: str = "default") -> Optional[Dict]:
        """根据ID获取向量（在 per-agent collection 中）

        迁移自 CXHMS: backend/core/memory/weaviate_store.py:L351-L389
        """
        if not self._client:
            return None

        try:
            collection_name = self._collection_name_for_agent(agent_id)
            collection = self._client.collections.get(collection_name)

            from weaviate.classes.query import Filter

            result = collection.query.fetch_objects(
                filters=Filter.by_property("memory_id").equal(memory_id),
                limit=1,
                include_vector=True,
            )

            if result.objects:
                obj = result.objects[0]
                # weaviate-client v4 的 obj.vector 为 named-vector 字典
                # （{"default": [...]}），需解包为扁平 List[float]
                vector_data = obj.vector
                if isinstance(vector_data, dict):
                    vector_data = vector_data.get("default") or next(
                        iter(vector_data.values()), []
                    )
                return {
                    "memory_id": obj.properties.get("memory_id"),
                    "content": obj.properties.get("content"),
                    "vector": vector_data or [],
                    "metadata": {
                        "type": obj.properties.get("memory_type"),
                        "importance_score": obj.properties.get("importance"),
                        "tags": obj.properties.get("tags"),
                        "created_at": obj.properties.get("created_at"),
                        "workspace_id": obj.properties.get("workspace_id"),
                        "is_archived": obj.properties.get("is_archived"),
                        "agent_id": agent_id,
                    },
                }

            return None

        except Exception as e:
            logger.error(f"Weaviate 获取向量失败: {e}")
            return None

    async def check_exists(self, memory_id: int, agent_id: str = "default") -> bool:
        """检查向量是否存在（在 per-agent collection 中）"""
        result = await self.get_vector_by_id(memory_id, agent_id=agent_id)
        return result is not None

    async def list_vectors(
        self,
        limit: int = 50,
        offset: int = 0,
        memory_type: Optional[str] = None,
        agent_id: str = "default",
    ) -> List[Dict]:
        """分页列出向量（供向量数据管理 API 使用）

        直接从 per-agent collection 的 properties 读取元数据（content/memory_type/
        importance/created_at），无需回查 SQLite，避免 N+1 查询。
        数据面经 weaviate-client v4 走 gRPC。
        """
        if not self._client:
            return []

        try:
            collection_name = self._collection_name_for_agent(agent_id)
            if not self._client.collections.exists(collection_name):
                return []
            collection = self._client.collections.get(collection_name)

            query_kwargs: Dict = {"limit": limit, "offset": offset}
            if memory_type:
                from weaviate.classes.query import Filter

                query_kwargs["filters"] = Filter.by_property("memory_type").equal(memory_type)

            result = collection.query.fetch_objects(**query_kwargs)

            vectors = []
            for obj in result.objects:
                content = obj.properties.get("content") or ""
                created_at = obj.properties.get("created_at")
                vectors.append({
                    "memory_id": obj.properties.get("memory_id"),
                    "content": content[:100] + "..." if len(content) > 100 else content,
                    "memory_type": obj.properties.get("memory_type", "unknown"),
                    "importance": obj.properties.get("importance", 0),
                    "created_at": created_at.isoformat() if hasattr(created_at, "isoformat") else (created_at or ""),
                    "has_vector": True,
                })
            return vectors

        except Exception as e:
            logger.error(f"Weaviate 列出向量失败: {e}")
            return []

    def ensure_agent_collection(self, agent_id: str) -> bool:
        """预创建 per-agent collection（供 agent 创建 API 调用）。

        迁移自 CXHMS: backend/core/memory/weaviate_store.py:L396-L409

        Returns:
            True 如果创建成功或已存在；False 如果 Weaviate 不可用
        """
        if not self._client:
            return False
        try:
            self._ensure_collection_for_agent(agent_id)
            return True
        except Exception as e:
            logger.error(f"预创建 per-agent collection 失败 (agent_id={agent_id}): {e}")
            return False

    def delete_agent_collection(self, agent_id: str) -> bool:
        """删除 per-agent collection（供 agent 删除 API 调用，清理 collection）。

        迁移自 CXHMS: backend/core/memory/weaviate_store.py:L411-L437

        - agent_id="default" 时跳过删除（保护 default collection）
        - collection 不存在时返回 True（幂等）

        Returns:
            True 如果删除成功或不存在；False 如果 Weaviate 不可用或删除失败
        """
        if not self._client:
            return False

        if not agent_id or agent_id == "default":
            logger.warning("跳过删除 default collection（保护默认 collection）")
            return False

        collection_name = self._collection_name_for_agent(agent_id)
        try:
            if self._client.collections.exists(collection_name):
                self._client.collections.delete(collection_name)
                logger.info(f"已删除 per-agent collection: {collection_name} (agent_id={agent_id})")
            else:
                logger.debug(f"per-agent collection 不存在，跳过删除: {collection_name}")
            return True
        except Exception as e:
            logger.error(f"删除 per-agent collection 失败 (agent_id={agent_id}): {e}")
            return False

    async def sync_with_sqlite(self, sqlite_manager, last_sync_time: str = None) -> "SyncResult":
        """与 SQLite 同步数据（按 memory 的 agent_id 分发到对应 per-agent collection）

        迁移自 CXHMS: backend/core/memory/weaviate_store.py:L439-L538
        """
        from .vector_store import SyncResult

        if not self._client:
            return SyncResult(errors=1, details=["Weaviate 不可用"])

        result = SyncResult(details=[])

        try:
            if last_sync_time:
                logger.info(f"开始增量同步 (since {last_sync_time})...")
            else:
                logger.info("开始 SQLite 与 Weaviate 全量数据同步...")

            memories = sqlite_manager.search_memories(
                memory_type=None, limit=10000, include_deleted=False
            )

            if last_sync_time:
                memories = [
                    m
                    for m in memories
                    if m.get("updated_at") and m.get("updated_at") > last_sync_time
                ]
                logger.info(f"增量同步: 筛选出 {len(memories)} 条需要同步的记忆")

            result.total_checked = len(memories)

            for memory in memories:
                memory_id = memory["id"]
                content = memory["content"]
                # 从 memory 提取 agent_id，分发到对应 per-agent collection
                mem_agent_id = memory.get("agent_id", "default") if memory else "default"

                try:
                    existing = await self.get_vector_by_id(memory_id, agent_id=mem_agent_id)

                    # importance_score 列可能是历史派生存量值；以不可变 importance
                    # 为基线重建，梦境记忆沿用固化分数。
                    from server.core.memory.decay import memory_importance_baseline

                    sync_meta = dict(memory)
                    sync_meta["importance_score"] = memory_importance_baseline(memory)

                    if existing is None:
                        logger.info(f"Weaviate 向量不存在，创建: memory_id={memory_id}, agent_id={mem_agent_id}")
                        if self.embedding_model:
                            embedding = await self.embedding_model.get_embedding(content)
                            await self.add_memory_vector(
                                memory_id=memory_id,
                                content=content,
                                embedding=embedding,
                                metadata=sync_meta,
                                agent_id=mem_agent_id,
                                created_at=memory.get("created_at"),
                            )
                            result.synced += 1
                            result.details.append(f"创建: {memory_id} (agent={mem_agent_id})")
                    elif existing.get("content") != content:
                        logger.info(f"Weaviate 内容不一致，更新: memory_id={memory_id}, agent_id={mem_agent_id}")
                        if self.embedding_model:
                            embedding = await self.embedding_model.get_embedding(content)
                            await self.update_memory_vector(
                                memory_id=memory_id,
                                content=content,
                                embedding=embedding,
                                metadata=sync_meta,
                                agent_id=mem_agent_id,
                                created_at=memory.get("created_at"),
                            )
                            result.synced += 1
                            result.details.append(f"更新: {memory_id} (agent={mem_agent_id})")

                except Exception as e:
                    result.errors += 1
                    logger.error(f"同步记忆失败: {memory_id}, {e}")

            logger.info(
                f"Weaviate 同步完成: checked={result.total_checked}, synced={result.synced}, errors={result.errors}"
            )

        except Exception as e:
            result.errors += 1
            result.details.append(f"同步过程错误: {e}")
            logger.error(f"Weaviate 同步过程失败: {e}")

        return result

    def get_collection_info(self, agent_id: str = "default") -> Dict:
        """获取 per-agent 集合信息

        迁移自 CXHMS: backend/core/memory/weaviate_store.py:L540-L560
        """
        if not self._client:
            return {"error": "Weaviate 不可用"}

        collection_name = self._collection_name_for_agent(agent_id)
        try:
            collection = self._client.collections.get(collection_name)
            count = collection.aggregate.over_all(total_count=True).total_count

            return {
                "collection_name": collection_name,
                "agent_id": agent_id,
                # 契约对齐：向量管理路由消费 count 键（与 chroma/milvus store 一致）；
                # 保留 vectors_count 键兼容 memory.py 状态接口的消费
                "count": count,
                "vectors_count": count,
                "vector_size": self.vector_size,
                "embedded": self.embedded,
                "host": self.host if not self.embedded else "embedded",
                "port": self.port if not self.embedded else None,
            }
        except Exception as e:
            return {"error": str(e)}

    def clear_collection(self, agent_id: str = "default") -> bool:
        """清空 per-agent 集合

        迁移自 CXHMS: backend/core/memory/weaviate_store.py:L562-L583
        """
        if not self._client:
            return False

        collection_name = self._collection_name_for_agent(agent_id)
        try:
            collection = self._client.collections.get(collection_name)

            # 删除所有对象
            result = collection.query.fetch_objects(limit=1000)
            for obj in result.objects:
                collection.data.delete_by_id(obj.uuid)

            logger.info(f"Weaviate per-agent 集合已清空: {collection_name} (agent_id={agent_id})")
            return True

        except Exception as e:
            logger.error(f"Weaviate 清空集合失败 (agent_id={agent_id}): {e}")
            return False

    def close(self):
        """关闭连接"""
        if self._client:
            try:
                self._client.close()
                logger.info("Weaviate 连接已关闭")
            except Exception as e:
                logger.warning(f"关闭 Weaviate 客户端失败: {e}")
            finally:
                self._client = None
