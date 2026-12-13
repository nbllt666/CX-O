"""MemoryManager mixin: Graph store integration (sync, entity extraction).

Extracted from manager.py as part of H5 mixin split.

启用条件（双重闸门）：
1. 配置 ``graph.enabled`` 为 True（``Settings().config.graph``）
2. 显式调用 ``enable_graph_sync()``（main.py 装配处接线），或用 ``attach_graph_store()``
   注入已装配的图存储

降级策略：图库不可用/任何图操作异常时仅 ``logger.warning(..., exc_info=True)``，
记忆写入/删除主流程不失败；图存储解析失败一次后关闭后续尝试，避免重复阻塞。
"""
import hashlib
from typing import Dict, List, Optional, TYPE_CHECKING

from server.config import Settings

from ._common import logger

if TYPE_CHECKING:
    from server.core.memory.graph_store import Entity, GraphStoreBase


# 单次同步数量上界：正常取自 config.limits.memory.max_entities / max_relationships，
# 配置不可读时回退到这两个默认值（与 config.py 默认值一致）。超出即 warning 并
# 跳过剩余，避免大批量同步时实体/关系创建耗时爆炸。
_DEFAULT_MAX_ENTITIES = 50
_DEFAULT_MAX_RELATIONS = 100


class _GraphIntegrationMixin:
    """Graph integration mixin: graph store sync and entity extraction."""

    def _init_graph_stores(self) -> None:
        """初始化图谱同步状态（默认关闭，不在此阶段构造任何图数据库）。

        初始化阶段不创建图数据库：避免服务/测试启动即拉起 Weaviate 探测与
        data/graph.db 落盘。图存储按 agent 在首次同步时惰性获取
        （``_resolve_graph_store``）或由 ``attach_graph_store`` 显式注入。
        """
        self._graph_stores: Dict[str, "GraphStoreBase"] = {}
        self._graph_sync_configured = False
        self._graph_enabled = False
        logger.info("记忆→图谱同步默认关闭（需 graph.enabled=True 且 enable_graph_sync() 显式启用）")

    def enable_graph_sync(self) -> bool:
        """开启记忆→图谱同步（配置闸门）。

        只有配置 ``graph.enabled`` 为 True 时才真正启用；返回是否启用成功。
        启用后图存储仍按 agent 惰性创建，不在本方法内构造数据库。
        """
        try:
            configured = bool(Settings().config.graph.enabled)
        except Exception:
            logger.warning("读取 graph.enabled 配置失败，记忆→图谱同步保持关闭", exc_info=True)
            return False
        if not configured:
            logger.info("graph.enabled=False，记忆→图谱同步保持关闭")
            return False
        self._graph_sync_configured = True
        self._graph_enabled = True
        logger.info("记忆→图谱同步已启用（图存储按 agent 惰性创建）")
        return True

    def attach_graph_store(self, store: "GraphStoreBase", agent_id: str = "default") -> bool:
        """注入已装配的图存储（配合 enable_graph_sync 使用；测试可注入临时库）。

        未启用图同步时忽略注入并返回 False，配置闸门不可绕过。
        """
        if store is None:
            return False
        if not self._graph_sync_configured:
            logger.warning("记忆→图谱同步未启用（enable_graph_sync 未生效），忽略图存储注入")
            return False
        self._graph_stores[agent_id or "default"] = store
        self._graph_enabled = True
        return True

    def _resolve_graph_store(self, agent_id: str = "default") -> Optional["GraphStoreBase"]:
        """按 agent 获取图存储：已注入直接用，否则经 dependencies 惰性创建。

        图库装配失败（Weaviate/SQLite 初始化异常）时关闭后续尝试并返回 None，
        使记忆主流程快速降级，不会每次写入都重复阻塞。
        """
        key = agent_id or "default"
        store = self._graph_stores.get(key)
        if store is not None:
            return store
        if not self._graph_sync_configured:
            return None
        try:
            from server.dependencies import _get_or_create_graph_store

            store = _get_or_create_graph_store(key)
        except Exception:
            logger.warning(
                f"图存储不可用，关闭记忆→图谱同步: agent_id={key}", exc_info=True
            )
            self._graph_sync_configured = False
            self._graph_enabled = False
            return None
        self._graph_stores[key] = store
        return store

    def _sync_to_graph(
        self,
        memory_id: int,
        content: str,
        tags: Optional[List[str]] = None,
        metadata: Optional[Dict] = None,
        agent_id: str = "default",
    ) -> None:
        """把记忆关联到图谱实体（实体 upsert + memory_ids 追加 + 实体间关系）。

        性能：单条写入只做「实体名 + 类型」等值查重（命中 nodes.type 索引）+
        必要的创建/更新，不引入全表扫描；memory_ids 追加走单条原子 UPDATE；
        关系去重改为「一轮批量查询本批实体已有关系对」，不再逐对查邻居（避免 O(n²)）。
        单次同步的实体数/关系数受 config.limits.memory.max_entities / max_relationships
        约束，超出仅 warning 并跳过剩余（不改变匹配语义）。
        所有图操作均为本地同步 SQLite 调用，任一步异常即 warning 带栈返回，
        不阻塞、不使记忆主流程失败。
        """
        if not self._graph_enabled:
            logger.debug("图同步功能当前未启用，跳过同步")
            return

        store = self._resolve_graph_store(agent_id)
        if store is None:
            return

        try:
            from server.core.memory.graph_store import (
                ENTITY_TYPE_TO_LIBRARY,
                Entity,
                GraphLibrary,
                Relation,
            )

            extracted_entities = self._extract_entities_from_content(content)
            if not extracted_entities:
                return

            try:
                _limits = Settings().config.limits.memory
                max_entities = int(_limits.max_entities)
                max_relations = int(_limits.max_relationships)
            except Exception:
                logger.warning("读取图同步数量上界配置失败，使用默认上界", exc_info=True)
                max_entities, max_relations = _DEFAULT_MAX_ENTITIES, _DEFAULT_MAX_RELATIONS
            if len(extracted_entities) > max_entities:
                logger.warning(
                    f"单次图同步实体数超上界，跳过剩余: extracted={len(extracted_entities)}, "
                    f"limit={max_entities}, memory_id={memory_id}"
                )
                extracted_entities = extracted_entities[:max_entities]

            memory_id_str = str(memory_id)
            # (实体名, 图库) -> 实体 ID，供关系阶段复用已落库的真实 ID
            entity_ids: Dict[tuple, str] = {}

            for entity_info in extracted_entities:
                entity_name = (entity_info.get("name") or "").strip()
                entity_type = entity_info.get("type") or "concept"
                if not entity_name:
                    continue

                library = ENTITY_TYPE_TO_LIBRARY.get(entity_type, GraphLibrary.CONCEPT)
                try:
                    existing = store.find_entity(entity_name, entity_type, library)
                    if existing is not None:
                        # 已存在实体：原子追加 memory_id（单条 UPDATE，避免并发读改写丢更新）
                        appender = getattr(store, "append_memory_id", None)
                        if appender is not None:
                            appender(existing.entity_id, memory_id_str, library)
                        elif memory_id_str not in existing.memory_ids:
                            store.update_entity(
                                existing.entity_id,
                                {"memory_ids": [*existing.memory_ids, memory_id_str]},
                                library,
                            )
                        entity_ids[(entity_name, library)] = existing.entity_id
                        continue

                    # 实体 ID = md5(name:type)[:16]，不含 agent 维度。
                    # 图库已按 agent 物理隔离（graph_store 的 db 路径来自
                    # config.graph 的 per-agent 文件 data/graph_{agent_id}.db，
                    # 见 server/core/graph/config.py::get_graph_config +
                    # server/dependencies.py::_get_or_create_graph_database），
                    # 不同 agent 不共享同一 nodes 表，故此处无需把 agent_id 混入哈希；
                    # 若未来改为共享单库，必须在此把 agent_id 一并纳入哈希输入，
                    # 并同步修改所有按 name/type 反查实体 ID 的读取路径。
                    entity = Entity(
                        entity_id=hashlib.md5(
                            f"{entity_name}:{entity_type}".encode()
                        ).hexdigest()[:16],
                        name=entity_name,
                        entity_type=entity_type,
                        properties={"memory_id": memory_id},
                        memory_ids=[memory_id_str],
                    )
                    created = store.create_entity(entity, library)
                    entity_ids[(entity_name, library)] = created.entity_id
                except Exception:
                    logger.warning(
                        f"图实体同步失败: name={entity_name}, type={entity_type}, "
                        f"memory_id={memory_id}",
                        exc_info=True,
                    )

            keys = list(entity_ids.keys())
            if len(keys) < 2:
                return

            # 一轮批量查询：先取出本批实体在各图库中已存在的关系对，替代逐对
            # find_related_entities（原实现为 O(n²) 次查询）。批量接口不可用或失败时
            # 该图库退化为逐对查询，匹配语义不变。
            pair_lookup = getattr(store, "find_relation_pairs", None)
            existing_pairs: Dict[object, Optional[set]] = {}
            if pair_lookup is not None:
                for library in {lib for _, lib in keys}:
                    library_ids = [eid for (_, lib), eid in entity_ids.items() if lib is library]
                    try:
                        existing_pairs[library] = pair_lookup(
                            library_ids, "related_to", library
                        )
                    except Exception:
                        logger.warning(
                            f"批量查询图关系失败，退化为逐对查询: library={library.value}",
                            exc_info=True,
                        )
                        existing_pairs[library] = None

            created_relations = 0
            relation_limit_hit = False
            for i, (name_a, library_a) in enumerate(keys):
                if relation_limit_hit:
                    break
                for name_b, library_b in keys[i + 1:]:
                    if library_a != library_b:
                        continue

                    entity_id_a = entity_ids[(name_a, library_a)]
                    entity_id_b = entity_ids[(name_b, library_b)]
                    if entity_id_a == entity_id_b:
                        continue

                    if created_relations >= max_relations:
                        logger.warning(
                            f"单次图同步关系数超上界，跳过剩余实体对: "
                            f"limit={max_relations}, memory_id={memory_id}"
                        )
                        relation_limit_hit = True
                        break

                    try:
                        # 去重：同向关系已存在则不再新建（evidence 维持首次写入值）
                        known_pairs = existing_pairs.get(library_a)
                        if known_pairs is None:
                            related = store.find_related_entities(
                                entity_id_a, "related_to", library_a, depth=1
                            )
                            if any(item.entity_id == entity_id_b for item in related):
                                continue
                        elif tuple(sorted((entity_id_a, entity_id_b))) in known_pairs:
                            continue

                        relation = Relation(
                            from_entity=entity_id_a,
                            to_entity=entity_id_b,
                            relation_type="related_to",
                            strength=0.5,
                            evidence_memory_ids=[memory_id_str],
                        )
                        store.create_relation(relation, library_a)
                        created_relations += 1
                    except Exception:
                        logger.warning(
                            f"创建图关系失败: {name_a} -> {name_b}, memory_id={memory_id}",
                            exc_info=True,
                        )

        except ImportError:
            logger.warning("图数据库模块未安装，跳过图同步", exc_info=True)
        except Exception:
            logger.warning(f"图同步失败: memory_id={memory_id}", exc_info=True)

    def _extract_entities_from_content(self, content: str) -> List[Dict]:
        """从内容中提取实体

        优先使用 LLM 进行实体识别，准确率更高
        如果 LLM 不可用，则使用改进的正则表达式方法作为后备

        Args:
            content: 输入文本内容

        Returns:
            实体列表，每项包含 name, type
        """
        if self._llm_client:
            return self._extract_entities_with_llm(content)
        return self._extract_entities_with_regex(content)

    def _extract_entities_with_llm(self, content: str) -> List[Dict]:
        """使用 LLM 进行实体识别"""
        import json

        try:
            prompt = f"""从以下文本中提取实体，并以JSON数组格式返回。
实体类型包括：person(人物), organization(组织), location(地点), thing(物品), concept(概念), event(事件)。

只返回JSON数组，每项包含name和type字段。
格式示例：[{{"name": "张三", "type": "person"}}, {{"name": "北京", "type": "location"}}]

文本：
{content[:Settings().config.limits.memory.entity_extract_max_content]}

JSON响应："""

            response = self._llm_client.chat([{"role": "user", "content": prompt}])
            if response and isinstance(response, str):
                json_start = response.find('[')
                json_end = response.rfind(']') + 1
                if json_start != -1 and json_end > json_start:
                    entities = json.loads(response[json_start:json_end])
                    valid_types = {"person", "organization", "location", "thing", "concept", "event"}
                    return [
                        e for e in entities
                        if isinstance(e, dict) and "name" in e and "type" in e
                        and e.get("type", "").lower() in valid_types
                        and len(e.get("name", "")) > 1
                    ]
        except Exception as e:
            logger.debug(f"LLM实体识别失败，使用正则后备: {e}")

        return self._extract_entities_with_regex(content)

    def _extract_entities_with_regex(self, content: str) -> List[Dict]:
        """使用正则表达式提取实体（改进版）"""
        import re

        entities = []
        content_lower = content.lower()

        person_patterns = [
            r'\b([A-Z][a-z]+(?:\s+[A-Z][a-z]+)+)\b',
        ]
        for pattern in person_patterns:
            matches = re.findall(pattern, content)
            for match in matches:
                if len(match) > 2:
                    entities.append({"name": match.strip(), "type": "person"})

        chinese_names = re.findall(r'[\u4e00-\u9fa5]{2,4}(?:同学|先生|女士|老师|老板|经理|工程师|设计师|医生|律师)', content)
        for name in chinese_names:
            entities.append({"name": name, "type": "person"})

        thing_keywords = {
            "product": ["产品", "商品", "物品", "东西"],
            "document": ["文件", "文档", "报告", "合同", "协议", "书", "文章"],
            "device": ["手机", "电脑", "电脑", "服务器", "路由器", "相机"],
            "location": ["房间", "办公室", "桌子", "椅子", "房子", "建筑", "医院", "学校", "公司"],
            "vehicle": ["车", "汽车", "自行车", "摩托车", "飞机", "火车"],
        }
        for category, keywords in thing_keywords.items():
            for keyword in keywords:
                if keyword in content_lower:
                    pattern = rf'{re.escape(keyword)}[是为]*(.{{0,10}}?)(?:的|[,，.]|$)'
                    matches = re.findall(pattern, content)
                    for match in matches:
                        cleaned = match.strip().rstrip('的，,。')
                        if cleaned and 1 < len(cleaned) < 30:
                            entities.append({"name": cleaned, "type": "thing"})

        concept_keywords = ["概念", "思想", "理论", "观点", "想法", "理念", "原则", "方法", "方案", "策略", "计划"]
        for keyword in concept_keywords:
            if keyword in content_lower:
                pattern = rf'{re.escape(keyword)}[是为]*(.{{0,20}}?)(?:[，,。]|$)'
                matches = re.findall(pattern, content)
                for match in matches:
                    cleaned = match.strip().rstrip('的，,。')
                    if cleaned and 2 < len(cleaned) < 40:
                        entities.append({"name": cleaned, "type": "concept"})

        event_keywords = ["会议", "活动", "事件", "发生", "举办", "参加", "完成", "开始", "结束", "发布", "庆祝", "讨论", "学习", "培训"]
        for keyword in event_keywords:
            if keyword in content_lower:
                pattern = rf'(.{{0,8}}{re.escape(keyword)}.{0,8})(?:[，,。]|$)'
                matches = re.findall(pattern, content)
                for match in matches:
                    cleaned = match.strip().rstrip('，,。')
                    if cleaned and 4 < len(cleaned) < 50:
                        entities.append({"name": cleaned, "type": "event"})

        seen = set()
        unique_entities = []
        for entity in entities:
            key = (entity["name"].lower(), entity["type"])
            if key not in seen and not any(
                e["name"].lower() in entity["name"].lower() and e["type"] == entity["type"]
                for e in unique_entities
            ):
                seen.add(key)
                unique_entities.append(entity)

        return unique_entities[:Settings().config.limits.memory.max_entities]

    def _update_graph_on_delete(self, memory_id: int, agent_id: str = "default") -> None:
        """删除记忆后清理图实体上的 memory_ids 引用。

        按 ``properties.memory_ids`` 反查实体（不再把 memory_id 当 entity_id 用）。
        反查为库内范围扫描（删除低频，可接受）；单个图库失败仅 warning 跳过，
        不影响记忆删除主流程。
        """
        if not self._graph_enabled:
            logger.debug("图同步功能当前未启用，跳过删除同步")
            return

        store = self._resolve_graph_store(agent_id)
        if store is None:
            return

        try:
            from server.core.memory.graph_store import GraphLibrary
        except ImportError:
            logger.warning("图数据库模块未安装，跳过删除同步", exc_info=True)
            return

        memory_id_str = str(memory_id)
        for library in GraphLibrary:
            try:
                entities = store.find_entities_by_memory_id(memory_id_str, library)
            except Exception:
                logger.warning(
                    f"按 memory_id 反查图实体失败: library={library.value}, memory_id={memory_id}",
                    exc_info=True,
                )
                continue

            for entity in entities:
                remaining = [mid for mid in entity.memory_ids if str(mid) != memory_id_str]
                if remaining == entity.memory_ids:
                    continue
                try:
                    store.update_entity(
                        entity.entity_id, {"memory_ids": remaining}, library
                    )
                except Exception:
                    logger.warning(
                        f"清理图实体 memory_ids 失败: entity_id={entity.entity_id}, "
                        f"library={library.value}, memory_id={memory_id}",
                        exc_info=True,
                    )
