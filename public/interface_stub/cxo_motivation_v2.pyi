"""CX-O 自治侧动机 v2 接口草案（落点：CX-O/public/interface_stub）；错误码与 retry 语义见 core/errors.md §1/§2。

@version 1.1.0
@changelog v1.1.0（MINOR，Task 7A 以代码为真修订）：悬空类 `CxoAffectClient`（全仓 0 命中，
    对账表 A-5）改为实现真实宿主 `server/autonomy/core/affect/client.py::AffectClient`：
    类名对齐；`submit_binding` → `bind`（实现方法名）；三个方法按实现改同步签名并补
    `request_key` / `deletion_id` 关键字参数。`CxoAffectClient` 保留为 deprecated 别名。
    `AffectPolicy` 维持原声明（与 `server/autonomy/core/affect/policy.py::AffectPolicy` 同名）。
"""
from __future__ import annotations

from typing import Any, Mapping, Protocol

class MotivationV2Error(Exception):
    """全部对外异常的唯一定义；retry 只取 errors.md §2 六值；details 禁含内部堆栈/原图原文/API key。"""
    error_code: str
    message: str
    retry: str
    details: dict[str, Any] | None
    def __init__(self, error_code: str, message: str, retry: str = "no", details: dict[str, Any] | None = None) -> None: ...

class AutonomyMotivationV2Config(Protocol):
    """autonomy.motivation_v2 视图：mode / prompt_context_enabled / tts_enabled / steer_enabled / visual_influence_enabled / cx_agent_mapping / cx_s_base_url / event_retention_days / deletion_slo_target_s。"""
    def validate(self, raw: Mapping[str, Any]) -> dict[str, Any]:
        """补全缺失键后按 cx_o_autonomy_motivation_v2.schema.json 校验并返回新 dict；Raises: MotivationV2Error: motivation_event_invalid（422,no）。"""

class EventStore(Protocol):
    def append(self, event: Mapping[str, Any]) -> dict[str, Any]:
        """Raises: MotivationV2Error: motivation_event_invalid（422,no）；event_sequence_conflict（409,no）；event_gap_closed（409,after_repair）。"""
    def create_deletion(self, deletion_id: str, selector: Mapping[str, Any]) -> dict[str, Any]:
        """Raises: MotivationV2Error: privacy_authorization_required（403,no）；deletion_in_progress（409,poll）。"""
    def replay(self, agent_id: str, session_id: str, *, up_to_seq: int | None = None) -> dict[str, Any]:
        """Raises: MotivationV2Error: motivation_state_corrupt（409,no）；event_gap_closed（409,after_repair）；motivation_persist_error（503,same_request_limited）。"""

class AffectPolicy(Protocol):
    def arbitrate(self, *, agent_id: str, session_id: str, turn_id: str, generation_round: int, state_version: int,
                  episode: Mapping[str, Any] | None, effective_mode: str, mode_cause: str, grants: Mapping[str, bool]) -> dict[str, Any]:
        """入参 effective_mode/mode_cause 取 CX-O 求交结果（与主 pyi 同名同序），不得传配置原文 mode。Raises: MotivationV2Error: agent_mapping_missing（422,after_repair）；intent_state_version_stale（409,rearbitrate）；intent_expired（409,rearbitrate）。"""

class AffectClient:
    """CX-S affect 端点客户端（实现真实宿主：`server/autonomy/core/affect/client.py::AffectClient`）。

    方法名 / 同步性 / 关键字参数按实现声明（4 个真实方法中 ack/capabilities 见实现，
    本契约只覆盖 precheck / bind / delete 三条被 CX-O 侧消费的路径）。

    统一异常（实现抛出）：AffectUnavailable（5xx/超时/熔断，可显式 null 继续）、
    MotivationV2Error（服务端语义错误，按六值 retry 处理）、DecisionStreamStarted
    （流已开始且发生可重试失败，禁止重试）。
    """
    def precheck(self, request: Mapping[str, Any], *, request_key: str | None = None) -> dict[str, Any]:
        """E1 预检，返回 precheckResponse 信封 {precheck, bindings[]}。Raises: AffectUnavailable（可继续）；MotivationV2Error: agent_mapping_missing（422,after_repair）；intent_expired（409,rearbitrate）；DecisionStreamStarted（禁止重试）。"""
    def bind(self, binding: Mapping[str, Any], *, request_key: str | None = None) -> dict[str, Any]:
        """E2 提交 binding（selected → committed），返回 issuedBinding。Raises: MotivationV2Error: decision_binding_rejected（safe_restart_once）；candidate_hash_mismatch（409,after_repair）；a10_coverage_mismatch（409,after_repair）。"""
    def delete(self, deletion: Mapping[str, Any], *, deletion_id: str | None = None) -> dict[str, Any]:
        """E5 提交删除作业，返回 deletionReceipt（失败只 poll，不重发）。Raises: MotivationV2Error: privacy_authorization_required（403,no）；deletion_in_progress（409,poll）；deletion_failed（503,poll）。"""

# deprecated 别名（对账表 A-5）：全仓无 `CxoAffectClient` 类，保留引用兼容；
# 旧方法名 `submit_binding` 对应实现 `bind`。
CxoAffectClient = AffectClient
