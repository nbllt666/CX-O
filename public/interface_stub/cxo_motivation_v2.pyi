"""CX-O 自治侧动机 v2 接口草案（落点：CX-O/public/interface_stub）；错误码与 retry 语义见 core/errors.md §1/§2。"""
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

class CxoAffectClient(Protocol):
    async def precheck(self, request: Mapping[str, Any]) -> dict[str, Any]:
        """Raises: MotivationV2Error: request_id_not_issued（409,after_repair）；agent_mapping_missing（422,after_repair）；intent_expired（409,rearbitrate）。"""
    async def submit_binding(self, binding: Mapping[str, Any]) -> dict[str, Any]:
        """Raises: MotivationV2Error: decision_binding_rejected（safe_restart_once）；candidate_hash_mismatch（409,after_repair）；a10_coverage_mismatch（409,after_repair）。"""
    async def delete(self, deletion: Mapping[str, Any]) -> dict[str, Any]:
        """Raises: MotivationV2Error: privacy_authorization_required（403,no）；deletion_in_progress（409,poll）；deletion_failed（503,poll）。"""
