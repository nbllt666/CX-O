"""
去重检测模块
检测相似记忆并记录重复关系
"""

import difflib
import hashlib
import inspect
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Set

from server.core.logging_config import get_contextual_logger

logger = get_contextual_logger(__name__)


@dataclass
class DuplicateGroup:
    """去重组"""

    group_id: str
    memory_ids: List[int] = field(default_factory=list)
    canonical_id: Optional[int] = None  # 代表记忆ID
    similarity_matrix: Dict[str, float] = field(default_factory=dict)
    created_at: str = field(default_factory=lambda: datetime.now().isoformat())
    merged: bool = False
    merged_at: Optional[str] = None
    merged_into: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        """将去重组转换为可序列化的字典。"""
        return {
            "group_id": self.group_id,
            "memory_ids": self.memory_ids,
            "canonical_id": self.canonical_id,
            "similarity_matrix": self.similarity_matrix,
            "created_at": self.created_at,
            "merged": self.merged,
            "merged_at": self.merged_at,
            "merged_into": self.merged_into,
        }


@dataclass
class SimilarityRecord:
    """相似性记录"""

    memory_id_1: int
    memory_id_2: int
    similarity_score: float
    checked_at: str = field(default_factory=lambda: datetime.now().isoformat())
    is_duplicate: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "memory_id_1": self.memory_id_1,
            "memory_id_2": self.memory_id_2,
            "similarity_score": self.similarity_score,
            "checked_at": self.checked_at,
            "is_duplicate": self.is_duplicate,
        }


class DeduplicationEngine:
    """去重检测引擎"""

    def __init__(self, memory_manager, threshold: float = 0.85):
        """初始化去重引擎（threshold 为判定重复的相似度阈值）。"""
        self.memory_manager = memory_manager
        self.threshold = threshold
        self._similarity_cache: Dict[str, float] = {}
        self._duplicate_groups: Dict[str, DuplicateGroup] = {}

    def _generate_group_id(self, memory_ids: List[int]) -> str:
        """生成去重组ID"""
        sorted_ids = sorted(memory_ids)
        id_str = ",".join(map(str, sorted_ids))
        return hashlib.md5(id_str.encode()).hexdigest()[:16]

    async def _load_all_memories(self, agent_id: str = "default") -> List[Dict]:
        """兼容同步/异步 memory_manager 的全量记忆加载。

        D4: 旧代码直接调用 search_memories(...) 且不 await——若管理器为
        AsyncMemoryManager 会拿到裸协程（迭代 TypeError 被吞、静默返回空）。
        统一 await-safe 包装，同步管理器原样直通。

        Args:
            agent_id: Agent 唯一标识；非 default 时按 Agent 表加载，避免只查
                default 表导致 per-agent 去重恒失效。default 保持原调用形式。
        """
        if agent_id and agent_id != "default":
            res = self.memory_manager.search_memories(
                memory_type=None, limit=10000, include_deleted=False, agent_id=agent_id
            )
        else:
            res = self.memory_manager.search_memories(
                memory_type=None, limit=10000, include_deleted=False
            )
        if inspect.isawaitable(res):
            res = await res
        return res or []

    def _get_memory(self, memory_id: int, agent_id: str = "default") -> Optional[Dict]:
        """按 agent 上下文取单条记忆（default 时保持原调用形式，向后兼容）。

        部分管理器（如 AsyncMemoryManager）的 get_memory 尚不接受 agent_id，
        故先探测签名，仅在支持时透传，避免退化为异常吞掉后的相似度恒 0。
        """
        accepts_agent = self.__dict__.get("_get_memory_accepts_agent")
        if accepts_agent is None:
            try:
                accepts_agent = "agent_id" in inspect.signature(
                    self.memory_manager.get_memory
                ).parameters
            except (TypeError, ValueError):
                accepts_agent = False
            self.__dict__["_get_memory_accepts_agent"] = accepts_agent

        if agent_id and agent_id != "default" and accepts_agent:
            return self.memory_manager.get_memory(memory_id, agent_id=agent_id)
        return self.memory_manager.get_memory(memory_id)

    async def check_similarity(
        self, memory_id_1: int, memory_id_2: int, agent_id: str = "default"
    ) -> float:
        """检查两个记忆的相似度

        使用文本内容的相似度计算（基于向量存储或文本相似度）

        Args:
            memory_id_1: 记忆 ID 1
            memory_id_2: 记忆 ID 2
            agent_id: Agent 唯一标识，非 default 时从对应 Agent 表取记忆内容
        """
        agent_key = "" if not agent_id or agent_id == "default" else f"{agent_id}:"
        cache_key = f"{agent_key}{min(memory_id_1, memory_id_2)}:{max(memory_id_1, memory_id_2)}"

        if cache_key in self._similarity_cache:
            return self._similarity_cache[cache_key]

        try:
            # 获取记忆内容
            memory_1 = self._get_memory(memory_id_1, agent_id)
            memory_2 = self._get_memory(memory_id_2, agent_id)

            if not memory_1 or not memory_2:
                return 0.0

            content_1 = memory_1.get("content", "")
            content_2 = memory_2.get("content", "")

            # 计算文本相似度（使用简单的Jaccard相似度）
            similarity = self._calculate_text_similarity(content_1, content_2)

            # 缓存结果
            self._similarity_cache[cache_key] = similarity

            return similarity

        except Exception as e:
            logger.error(f"计算相似度失败: {e}", exc_info=True)
            return 0.0

    def _calculate_text_similarity(self, text1: str, text2: str) -> float:
        """计算两个文本的相似度（0.0 - 1.0）。

        英文等以空格分词的语言使用词集合 Jaccard；中日韩文本没有空格，
        整句会退化为单个 token，故改用字符二元组 Jaccard 与序列相似度
        的较大值，避免中文重复记忆永远得到 0 分。
        """
        if not text1 or not text2:
            return 0.0

        norm1 = self._normalize_text(text1)
        norm2 = self._normalize_text(text2)
        if not norm1 or not norm2:
            return 0.0
        if norm1 == norm2:
            return 1.0

        if self._contains_cjk(norm1) or self._contains_cjk(norm2):
            bigram_jaccard = self._char_ngram_jaccard(norm1, norm2, n=2)
            sequence_ratio = difflib.SequenceMatcher(None, norm1, norm2).ratio()
            return max(bigram_jaccard, sequence_ratio)

        # 以空格分词的语言保持原有词集合 Jaccard 语义
        set1 = set(norm1.split())
        set2 = set(norm2.split())
        if not set1 or not set2:
            return 0.0

        intersection = len(set1 & set2)
        union = len(set1 | set2)
        if union == 0:
            return 0.0
        return intersection / union

    @staticmethod
    def _normalize_text(text: str) -> str:
        """统一大小写与空白，作为相似度比较的输入。"""
        return re.sub(r"\s+", " ", text.strip().lower())

    @staticmethod
    def _contains_cjk(text: str) -> bool:
        """判断文本是否包含中日韩表意字符。"""
        return bool(re.search(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]", text))

    @staticmethod
    def _char_ngram_jaccard(text1: str, text2: str, n: int = 2) -> float:
        """按字符 n-gram 计算 Jaccard 相似度（忽略空白）。"""
        compact1 = re.sub(r"\s+", "", text1)
        compact2 = re.sub(r"\s+", "", text2)

        def _ngrams(text: str) -> Set[str]:
            if len(text) < n:
                return {text} if text else set()
            return {text[i : i + n] for i in range(len(text) - n + 1)}

        grams1 = _ngrams(compact1)
        grams2 = _ngrams(compact2)
        if not grams1 or not grams2:
            return 0.0
        return len(grams1 & grams2) / len(grams1 | grams2)

    async def find_similar_memories(
        self,
        memory_id: int,
        threshold: float = None,
        limit: int = 10,
        agent_id: str = "default",
    ) -> List[SimilarityRecord]:
        """查找与指定记忆相似的其他记忆"""
        if threshold is None:
            threshold = self.threshold

        similar_memories = []

        try:
            # 获取所有记忆
            all_memories = await self._load_all_memories(agent_id)

            for other_memory in all_memories:
                other_id = other_memory["id"]
                if other_id == memory_id:
                    continue

                similarity = await self.check_similarity(memory_id, other_id, agent_id)

                if similarity >= threshold:
                    record = SimilarityRecord(
                        memory_id_1=memory_id,
                        memory_id_2=other_id,
                        similarity_score=similarity,
                        is_duplicate=similarity >= self.threshold,
                    )
                    similar_memories.append(record)

            # 按相似度排序
            similar_memories.sort(key=lambda x: x.similarity_score, reverse=True)

            return similar_memories[:limit]

        except Exception as e:
            logger.error(f"查找相似记忆失败: {e}")
            return []

    async def detect_duplicates_batch(
        self, memory_ids: List[int] = None, threshold: float = None, agent_id: str = "default"
    ) -> List[DuplicateGroup]:
        """批量检测重复记忆"""
        if threshold is None:
            threshold = self.threshold

        if memory_ids is None:
            # 获取所有记忆
            all_memories = await self._load_all_memories(agent_id)
            memory_ids = [m["id"] for m in all_memories]

        # 构建相似性图
        similarity_graph: Dict[int, Set[int]] = {mid: set() for mid in memory_ids}

        logger.info(f"开始批量去重检测，记忆数量: {len(memory_ids)}")

        # 计算所有记忆对的相似度
        for i, id_1 in enumerate(memory_ids):
            for id_2 in memory_ids[i + 1 :]:
                similarity = await self.check_similarity(id_1, id_2, agent_id)

                if similarity >= threshold:
                    similarity_graph[id_1].add(id_2)
                    similarity_graph[id_2].add(id_1)

        # 使用并查集找到连通分量（重复组）
        groups = self._find_connected_components(similarity_graph)

        # 创建 DuplicateGroup 对象
        duplicate_groups = []
        for group_memories in groups:
            if len(group_memories) > 1:  # 只保留有重复的记忆组
                group_id = self._generate_group_id(list(group_memories))

                # 计算相似度矩阵
                similarity_matrix = {}
                for id_1 in group_memories:
                    for id_2 in group_memories:
                        if id_1 < id_2:
                            sim = await self.check_similarity(id_1, id_2, agent_id)
                            similarity_matrix[f"{id_1}:{id_2}"] = sim

                # 选择代表性记忆（创建时间最早的）
                def get_created_time(memory_id):
                    memory = self._get_memory(memory_id, agent_id)
                    if memory is None:
                        return ""
                    return memory.get("created_at", "")

                canonical_id = min(group_memories, key=get_created_time)

                group = DuplicateGroup(
                    group_id=group_id,
                    memory_ids=list(group_memories),
                    canonical_id=canonical_id,
                    similarity_matrix=similarity_matrix,
                )

                duplicate_groups.append(group)
                self._duplicate_groups[group_id] = group

        logger.info(f"检测到 {len(duplicate_groups)} 个重复组")

        return duplicate_groups

    def _find_connected_components(self, graph: Dict[int, Set[int]]) -> List[Set[int]]:
        """查找连通分量"""
        visited = set()
        components = []

        def dfs(node, component):
            visited.add(node)
            component.add(node)
            for neighbor in graph.get(node, set()):
                if neighbor not in visited:
                    dfs(neighbor, component)

        for node in graph:
            if node not in visited:
                component = set()
                dfs(node, component)
                components.append(component)

        return components

    async def record_search_similarity(
        self, query_memory_id: int, result_memory_id: int, similarity_score: float
    ):
        """记录搜索时发现的相似性"""
        if similarity_score >= self.threshold:
            logger.info(
                "搜索发现重复记忆",
                extra={
                    "query_memory_id": query_memory_id,
                    "result_memory_id": result_memory_id,
                    "similarity_score": similarity_score,
                },
            )

            # 注意：这里可以扩展为将相似性记录保存到数据库
            # 目前仅记录到日志中

    def get_duplicate_groups(self) -> List[DuplicateGroup]:
        """获取所有去重组"""
        return list(self._duplicate_groups.values())

    def get_duplicate_group_by_memory(self, memory_id: int) -> Optional[DuplicateGroup]:
        """根据记忆ID获取所属的去重组"""
        for group in self._duplicate_groups.values():
            if memory_id in group.memory_ids:
                return group
        return None

    def clear_cache(self):
        """清除相似度缓存"""
        self._similarity_cache.clear()
        logger.info("相似度缓存已清除")
