"""图数据库接口契约存根（`/api/graph` 前缀下全部 REST 端点）。

本存根补齐对账清单遗留项 I-15（`contract_gap_audit.md`）：`server/api/routers/graph.py`
的图端点此前**无任何 `.pyi` 载体**，形状可被随意改动。实现必须严格匹配此存根定义的
签名与形状，否则契约测试不通过。

端点归属：`server/api/routers/graph.py`（`router = APIRouter(tags=["graph"])`，
在 `server/api/app.py` 以 `prefix="/api/graph"` 挂载）；共 29 条端点，路径全部相对该前缀。

隔离与安全口径（与实现一致，调用方须知）：
  - 所有端点支持 `agent_id` 查询参数（默认 `"default"`），按 per-agent 注册表隔离存储；
    请求体 DTO 上的 `agent_id` 字段仅 `traverse/*` 与 `semantic/*` 生效（由实现读取请求体）。
  - `GET /export/graphml` 与 `GET /export/dot` 需管理员密钥（`x-api-key`，缺失/错误 403），
    且 `file_path` 的用户可控部分被收敛到 `<项目根>/data/graph_exports/`（仅取文件名，
    目录穿越无效，越界 400）。
  - `GET /config` 的 `weaviate.api_key` 恒为 `"***"` 或 `None`（脱敏），不返回明文。

@version 1.0.0
@changelog v1.0.0 首次落盘（MINOR，新增文件）：声明 29 条图端点 + 请求/响应 DTO。
    来源：spec `harden-danmaku-firewall-honeybadger` 验证报告 H1 遗留项修复
    （人类已在本轮修复任务中显式授权写 public/）。
@see public/schema/graph.schema.json（若后续生成）
"""

from typing import Any, Dict, List, Optional

from pydantic import BaseModel

__all__ = [
    "GraphNodeDTO",
    "GraphEdgeDTO",
    "NodeCreateRequest",
    "NodeUpdateRequest",
    "EdgeCreateRequest",
    "EdgeUpdateRequest",
    "SemanticSearchRequest",
    "HybridSearchRequest",
    "TraversalBFSRequest",
    "TraversalDFSRequest",
    "SemanticQueryHopsRequest",
    "PathConstrainedSearchRequest",
    "GraphStatus",
    "GraphConfig",
    "GraphAPI",
]

# ---------------------------------------------------------------------------
# 通用 DTO（镜像 server/core/graph/models.py::GraphNode / GraphEdge 的对外形状）
# ---------------------------------------------------------------------------


class GraphNodeDTO(BaseModel):
    """图节点（`GraphNode.to_dict()` 的输出形状；`properties` 为自由字典）。"""

    node_id: str
    type: str
    properties: Dict[str, Any] = {}
    text_content: Optional[str] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


class GraphEdgeDTO(BaseModel):
    """图边（`GraphEdge.to_dict()` 的输出形状）。"""

    edge_id: str
    source_id: str
    target_id: str
    relation_type: str
    properties: Dict[str, Any] = {}
    text_content: Optional[str] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


# ---------------------------------------------------------------------------
# 请求模型（逐字段镜像 graph.py 内的 pydantic 请求体）
# ---------------------------------------------------------------------------


class NodeCreateRequest(BaseModel):
    """`POST /nodes` 与 `POST /nodes/batch` 的元素请求体。"""

    type: str
    properties: Dict[str, Any] = {}
    text_content: Optional[str] = None
    agent_id: str = "default"


class NodeUpdateRequest(BaseModel):
    """`PUT /nodes/{node_id}` 请求体（三字段全可选，缺省表示不改）。"""

    type: Optional[str] = None
    properties: Optional[Dict[str, Any]] = None
    text_content: Optional[str] = None


class EdgeCreateRequest(BaseModel):
    """`POST /edges` 请求体。"""

    source_id: str
    target_id: str
    relation_type: str
    properties: Dict[str, Any] = {}
    text_content: Optional[str] = None
    agent_id: str = "default"


class EdgeUpdateRequest(BaseModel):
    """`PUT /edges/{edge_id}` 请求体（三字段全可选）。"""

    relation_type: Optional[str] = None
    properties: Optional[Dict[str, Any]] = None
    text_content: Optional[str] = None


class SemanticSearchRequest(BaseModel):
    """`POST /semantic/search` 请求体（向量语义检索）。"""

    query: str
    node_type: Optional[str] = None
    limit: int = 10
    agent_id: str = "default"


class HybridSearchRequest(BaseModel):
    """`POST /semantic/hybrid` 请求体（向量 + 属性过滤）。"""

    query: str
    node_type: Optional[str] = None
    properties_filter: Optional[Dict[str, Any]] = None
    limit: int = 10
    agent_id: str = "default"


class TraversalBFSRequest(BaseModel):
    """`POST /traverse/bfs` 请求体。"""

    start_id: str
    max_depth: int = 10
    node_type_filter: Optional[str] = None
    agent_id: str = "default"


class TraversalDFSRequest(BaseModel):
    """`POST /traverse/dfs` 请求体。"""

    start_id: str
    max_depth: int = 10
    node_type_filter: Optional[str] = None
    agent_id: str = "default"


class SemanticQueryHopsRequest(BaseModel):
    """`POST /semantic/query-hops` 请求体（CX-O 独有，多跳语义查询）。

    `direction` 枚举 `outgoing` / `incoming` / `both`。
    """

    start_node_id: str
    query: str
    hops: int = 2
    limit: int = 10
    direction: str = "both"
    agent_id: str = "default"


class PathConstrainedSearchRequest(BaseModel):
    """`POST /semantic/path-constrained` 请求体（CX-O 独有，路径约束语义搜索）。"""

    start_node_id: str
    end_node_id: str
    query: str
    max_path_length: int = 5
    limit: int = 10
    agent_id: str = "default"


# ---------------------------------------------------------------------------
# 响应模型
# ---------------------------------------------------------------------------


class GraphStatus(BaseModel):
    """`GET /status` 复合状态（前端 GraphCard / GraphDataPage 期望的格式）。

    `libraries` 固定四键 `user` / `thing` / `concept` / `event`；`relation_count`
    当前仅在 `user` 下回填总边数（实现口径，其余键保持 0）。
    """

    connected: bool
    graph_enabled: bool
    message: str
    libraries: Dict[str, Dict[str, int]]
    database_path: str


class GraphConfig(BaseModel):
    """`GET /config` 的 `config` 段（`weaviate.api_key` 已脱敏为 `"***"` / None）。"""

    graph_enabled: bool
    database_path: str
    auto_create_schema: bool
    pool_size: int
    timeout: float
    weaviate: Dict[str, Any]
    embedding: Dict[str, Any]


# ---------------------------------------------------------------------------
# 图 API 接口（29 条端点，路径相对 `/api/graph`）
# ---------------------------------------------------------------------------


class GraphAPI:
    """图数据库接口契约（节点 7 / 边 5 / 遍历与路径 3 / 语义 3 / 观测 4 / 算法 4 /
    导出 3，共 29 条）。

    统一异常契约（所有方法可能抛出）：
      - PermissionDenied_403: 需管理员密钥的导出端点鉴权失败
      - ValueError_400: 导出路径越界；创建边时端点校验失败（source/target 非法）
      - ValueError_422: 查询参数越界（FastAPI Query 的 ge/le/pattern 校验）
      - LookupError_404: 节点 / 边 / 路径不存在
      - RuntimeError_500: 图数据库初始化或内部错误
    """

    # ---------------------------------------------------------------- 节点
    def create_node(self, req: NodeCreateRequest, agent_id: str = "default") -> GraphNodeDTO:
        """`POST /nodes` — 创建节点。

        Raises:
            RuntimeError_500: 图数据库初始化失败
        """
        ...

    def search_nodes(
        self,
        node_type: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
        agent_id: str = "default",
    ) -> Dict[str, Any]:
        """`GET /nodes/search` — 按类型分页搜索节点（`limit <= 1000`、`offset >= 0`）。

        注意：本端点必须在 `/nodes/{node_id}` 之前匹配（实现顺序保证）。

        Raises:
            ValueError_422: limit / offset 越界
        """
        ...

    def batch_create_nodes(
        self, requests: List[NodeCreateRequest], agent_id: str = "default"
    ) -> Dict[str, Any]:
        """`POST /nodes/batch` — 批量创建节点。

        Returns:
            Dict[str, Any]: `{"created": int, "nodes": [GraphNodeDTO...]}`；
            归属统一取查询参数 `agent_id`（请求体元素的 `agent_id` 被忽略）
        """
        ...

    def get_node(self, node_id: str, agent_id: str = "default") -> GraphNodeDTO:
        """`GET /nodes/{node_id}` — 取单个节点。

        Raises:
            LookupError_404: 节点不存在（detail="节点不存在"）
        """
        ...

    def update_node(
        self, node_id: str, req: NodeUpdateRequest, agent_id: str = "default"
    ) -> GraphNodeDTO:
        """`PUT /nodes/{node_id}` — 更新节点。

        Raises:
            LookupError_404: 节点不存在
        """
        ...

    def delete_node(
        self, node_id: str, cascade: bool = True, agent_id: str = "default"
    ) -> Dict[str, Any]:
        """`DELETE /nodes/{node_id}` — 删除节点（`cascade=True` 连带删除相关边）。

        Returns:
            Dict[str, Any]: `{"status": "ok", "message": str}`（节点本不存在时同样 ok）
        """
        ...

    def get_neighbors(
        self,
        node_id: str,
        max_depth: int = 1,
        direction: str = "both",
        agent_id: str = "default",
    ) -> Dict[str, Any]:
        """`GET /nodes/{node_id}/neighbors` — 邻居节点（`max_depth ∈ [1,10]`）。

        `direction` 枚举 `outgoing` / `incoming` / `both`（正则校验，非法 422）。

        Returns:
            Dict[str, Any]: `{"node_id": str, "neighbors": [{"node": GraphNodeDTO,
                "edges": [GraphEdgeDTO...]}...]}`
        """
        ...

    # ---------------------------------------------------------------- 边
    def create_edge(self, req: EdgeCreateRequest, agent_id: str = "default") -> GraphEdgeDTO:
        """`POST /edges` — 创建边。

        Raises:
            ValueError_400: 端点非法（源/目标节点缺失等，异常消息原样返回）
            RuntimeError_500: 图数据库初始化失败
        """
        ...

    def search_edges(
        self,
        relation_type: Optional[str] = None,
        source_id: Optional[str] = None,
        target_id: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
        agent_id: str = "default",
    ) -> Dict[str, Any]:
        """`GET /edges/search` — 按关系类型/端点分页搜索边（`limit <= 1000`）。

        注意：本端点必须在 `/edges/{edge_id}` 之前匹配（实现顺序保证）。
        """
        ...

    def get_edge(self, edge_id: str, agent_id: str = "default") -> GraphEdgeDTO:
        """`GET /edges/{edge_id}` — 取单条边。

        Raises:
            LookupError_404: 边不存在（detail="边不存在"）
        """
        ...

    def update_edge(
        self, edge_id: str, req: EdgeUpdateRequest, agent_id: str = "default"
    ) -> GraphEdgeDTO:
        """`PUT /edges/{edge_id}` — 更新边。

        Raises:
            LookupError_404: 边不存在
        """
        ...

    def delete_edge(self, edge_id: str, agent_id: str = "default") -> Dict[str, Any]:
        """`DELETE /edges/{edge_id}` — 删除边（边不存在时同样 ok）。"""
        ...

    # ---------------------------------------------------------------- 遍历 / 路径
    def traverse_bfs(self, req: TraversalBFSRequest) -> Dict[str, Any]:
        """`POST /traverse/bfs` — 广度优先遍历（`agent_id` 取请求体）。

        Returns:
            Dict[str, Any]: `{"start_id": str, "nodes": [GraphNodeDTO...]}`
        """
        ...

    def traverse_dfs(self, req: TraversalDFSRequest) -> Dict[str, Any]:
        """`POST /traverse/dfs` — 深度优先遍历（`agent_id` 取请求体）。"""
        ...

    def shortest_path(
        self,
        start_id: str,
        end_id: str,
        max_length: int = 10,
        agent_id: str = "default",
    ) -> Dict[str, Any]:
        """`GET /paths/shortest` — 最短路径（`max_length ∈ [1,50]`）。

        Returns:
            Dict[str, Any]: `{"start_id", "end_id", "path": List[str], "length": int,
                "edges": [GraphEdgeDTO...]}`

        Raises:
            LookupError_404: 路径不存在（detail="路径不存在"）
        """
        ...

    # ---------------------------------------------------------------- 语义检索
    def semantic_search(self, req: SemanticSearchRequest) -> Dict[str, Any]:
        """`POST /semantic/search` — 向量语义检索（含嵌入推理，实现中已移出事件循环）。

        Returns:
            Dict[str, Any]: `{"query": str, "results": [{"node_id", "node_type",
                "text_content", "score"}...]}`
        """
        ...

    def hybrid_search(self, req: HybridSearchRequest) -> Dict[str, Any]:
        """`POST /semantic/hybrid` — 向量 + 属性过滤的混合检索（返回形状同上）。"""
        ...

    def semantic_neighbors(
        self,
        node_id: str,
        limit: int = 10,
        depth: int = 1,
        agent_id: str = "default",
    ) -> Dict[str, Any]:
        """`GET /semantic/neighbors/{node_id}` — 语义邻居（`limit ∈ [1,50]`、`depth ∈ [1,5]`）。

        Returns:
            Dict[str, Any]: `{"node_id": str, "results": [{"node_id", "score"}...]}`
        """
        ...

    # ---------------------------------------------------------------- 观测
    def health_check(self, agent_id: str = "default") -> Dict[str, Any]:
        """`GET /health` — 图健康检查（直接返回 `graph.health_check()` 字典，含 `overall`）。"""
        ...

    def get_status(self, agent_id: str = "default") -> GraphStatus:
        """`GET /status` — 连接 + 健康 + 统计的复合状态（CX-O 独有）。"""
        ...

    def get_metrics(self, agent_id: str = "default") -> Dict[str, Any]:
        """`GET /metrics` — 性能指标（`GraphMonitor.get_metrics()` 原样透出）。"""
        ...

    def get_stats(self, agent_id: str = "default") -> Dict[str, Any]:
        """`GET /stats` — 图统计（`GraphMonitor.get_graph_stats(agent_id)` 原样透出）。"""
        ...

    # ---------------------------------------------------------------- 算法
    def get_pagerank(
        self,
        damping: float = 0.85,
        max_iterations: int = 100,
        agent_id: str = "default",
    ) -> Dict[str, Any]:
        """`GET /algorithm/pagerank` — PageRank（`damping ∈ [0,1]`、`max_iterations ∈ [1,1000]`）。

        Returns:
            Dict[str, Any]: `{"damping": float, "scores": Dict[str, float]}`
        """
        ...

    def get_important_nodes(
        self, limit: int = 10, agent_id: str = "default"
    ) -> Dict[str, Any]:
        """`GET /algorithm/important-nodes` — 重要节点（`limit ∈ [1,100]`）。

        Returns:
            Dict[str, Any]: `{"limit": int, "nodes": [{"node": GraphNodeDTO,
                "pagerank": float}...]}`
        """
        ...

    def get_communities(
        self, method: str = "lpa", agent_id: str = "default"
    ) -> Dict[str, Any]:
        """`GET /algorithm/communities` — 社区发现（`method` 枚举 `lpa` / `louvain`）。

        Returns:
            Dict[str, Any]: `{"method": str, "communities": List[Any]}`
        """
        ...

    def get_community_stats(
        self, method: str = "lpa", agent_id: str = "default"
    ) -> Dict[str, Any]:
        """`GET /algorithm/community-stats` — 社区统计（`method` 枚举 `lpa` / `louvain`）。"""
        ...

    # ---------------------------------------------------------------- CX-O 独有语义查询
    def semantic_query_hops(self, req: SemanticQueryHopsRequest) -> Dict[str, Any]:
        """`POST /semantic/query-hops` — 多跳语义查询（CX-O 独有）。

        Returns:
            Dict[str, Any]: `{"start_node_id", "query", "hops", "results":
                [{"node": GraphNodeDTO, "similarity": float, "path": List[str]}...]}`
        """
        ...

    def path_constrained_search(
        self, req: PathConstrainedSearchRequest
    ) -> Dict[str, Any]:
        """`POST /semantic/path-constrained` — 路径约束语义搜索（CX-O 独有）。

        Returns:
            Dict[str, Any]: `{"start_node_id", "end_node_id", "query", "results": [...]}`
        """
        ...

    # ---------------------------------------------------------------- 导出
    def export_json(self, agent_id: str = "default") -> Dict[str, Any]:
        """`GET /export/json` — 导出为 JSON（CX-O 独有）。

        Returns:
            Dict[str, Any]: `{"format": "json", "data": Dict[str, Any]}`
        """
        ...

    def export_graphml(
        self, file_path: str = "graph_export.graphml", agent_id: str = "default"
    ) -> Dict[str, Any]:
        """`GET /export/graphml` — 导出为 GraphML 文件（CX-O 独有，需管理员密钥）。

        `file_path` 仅文件名部分生效，落盘到 `<项目根>/data/graph_exports/`。

        Returns:
            Dict[str, Any]: `{"format": "graphml", "file_path": str,
                "status": "exported"}`

        Raises:
            PermissionDenied_403: 缺 `x-api-key` 或密钥错误
            ValueError_400: 收敛后的路径越出导出目录
        """
        ...

    def export_dot(
        self, file_path: str = "graph_export.dot", agent_id: str = "default"
    ) -> Dict[str, Any]:
        """`GET /export/dot` — 导出为 DOT 文件（CX-O 独有，需管理员密钥，路径口径同上）。

        Raises:
            PermissionDenied_403: 缺 `x-api-key` 或密钥错误
            ValueError_400: 收敛后的路径越出导出目录
        """
        ...

    # ---------------------------------------------------------------- 配置
    def get_config(self, agent_id: str = "default") -> GraphConfig:
        """`GET /config` — 图数据库配置（CX-O 独有；`weaviate.api_key` 已脱敏）。"""
        ...
