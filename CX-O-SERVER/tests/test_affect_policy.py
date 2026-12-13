"""T8 仲裁/策略与 CX-S affect 客户端测试。

覆盖口径（``contracts/design/t8_arbitration.md``）：

* §2.4 的 **28 例真值表**（``enabled × auto_start × mode × 4 开关``），逐行断言
  ``effective_mode`` / ``delivery`` / messages / TTS / steer / ``switch_refusals``；
* §2.6 shadow 零出站（``out is baseline``、三类对象同一性、零 CX-S 请求、零 precheck）；
* §3.3 的 **13 条优先序** P01→P13（首个命中即返回，``audit.decision_path`` 可复现）；
* §3.3.1 非 ``enabled`` 下开关被拒并落 ``switch_requires_enabled``；
* §2.5 的 **11 条排除清单**（N-1~N-11）不被注入；
* §4 的熔断、``same_request_limited`` 有限重试、``stream_started`` 后不重试、
  能力缓存（正/负/TTL/失效）、affect 503 → ``null``、聊天端点故障不伪报；
* 纯函数性质与 NFR-2 的本地 P95 基准（3 轮 × 1000 次，预热 100 次）。

运行：``& 'c:\\CX-O\\py311\\Scripts\\python.exe' -m pytest -q tests/test_affect_policy.py``
"""

from __future__ import annotations

import copy
import json
import math
import socket
from pathlib import Path
from typing import Any, Mapping, Sequence

import pytest

from server.autonomy.core.affect import client as C
from server.autonomy.core.affect import policy as P
from server.autonomy.core.affect.models import MotivationV2Error

#: 唯一时间源（全部用例显式注入，arbitrate 内部不读时钟）。
NOW = "2026-12-12T10:00:30Z"
AGENT = "bench-agent"
SERVER_ROOT = Path(__file__).resolve().parents[1]
SPEC_CORE = Path("c:/CX-S/.trae/specs/implement-motivation-affect-engine/contracts/core")


# ====================================================================== 夹具
def make_episode(**over: Any) -> dict[str, Any]:
    """``episode`` schema 形状的合格快照（可逐字段覆盖）。"""
    episode: dict[str, Any] = {
        "episode_id": "ep-1",
        "cxo_agent_id": AGENT,
        "state_version": 3,
        "started_at": "2026-12-12T10:00:00Z",
        "updated_at": "2026-12-12T10:00:20Z",
        "ended_at": None,
        "valence": 0.12,
        "arousal": 0.44,
        "control": 0.58,
        "certainty": 0.62,
        "confidence": 0.71,
        "evidence_refs": [{"kind": "event", "ref": "evt-1", "sha256": None}],
        "status": "active",
    }
    episode.update(over)
    return episode


def make_intent(**over: Any) -> dict[str, Any]:
    """``ext#/definitions/intent`` 形状的合格快照（可逐字段覆盖）。"""
    intent: dict[str, Any] = {
        "intent_id": "intent-1",
        "intent_version": 1,
        "state_version": 3,
        "cxo_agent_id": AGENT,
        "episode_id": "ep-1",
        "direction_selection": {
            "mode": "affect",
            "directions": [
                {"dir_id": "valence_pos", "dir_slot": 0, "polarity": "positive", "weight": 0.30},
                {"dir_id": "calm_low_arousal", "dir_slot": 3, "polarity": "none", "weight": 0.15},
            ],
        },
        "confidence": 0.70,
        "expires_at": "2026-12-12T10:01:00Z",
        "status": "active",
    }
    intent.update(over)
    return intent


def make_grants(p: bool = False, t: bool = False, s: bool = False, v: bool = False) -> dict[str, bool]:
    """四开关授权位。"""
    return {"prompt_context": p, "tts": t, "steer": s, "visual_influence": v}


def make_baseline() -> dict[str, Any]:
    """v1 老路径的出站容器（三类对象，``steer`` 键必须存在且为 ``None``）。"""
    return {
        "messages": [{"role": "user", "content": "帮我按季度拆一下"}],
        "tts": {"voice": "v1", "speed": 1.0},
        "steer": None,
    }


def run_case(
    enabled: bool,
    auto_start: bool,
    mode: str,
    flags: Sequence[bool],
    base: dict[str, Any] | None = None,
    **over: Any,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """按给定闸门/档位/开关跑一轮仲裁，返回 ``(decision, baseline)``。"""
    baseline = base if base is not None else make_baseline()
    p, t, s, v = flags
    kwargs: dict[str, Any] = {
        "agent_id": AGENT,
        "session_id": "s-1",
        "turn_id": "t-1",
        "generation_round": 1,
        "state_version": 3,
        "episode": make_episode(),
        "grants": make_grants(p, t, s, v),
        "intent": make_intent(),
        "cx_agent_mapping": {AGENT: 1},
        "baseline": baseline,
        "now": NOW,
    }
    kwargs.update(over)
    return (
        P.arbitrate(enabled=enabled, auto_start=auto_start, configured_mode=mode, **kwargs),
        baseline,
    )


# ====================================================================== §2.2 闸门
def test_resolve_effective_mode_four_states() -> None:
    """四种求交结果与 ``cause`` / ``forced_off`` 逐行一致（M07/M08/M10）。"""
    assert P.resolve_effective_mode(False, True, "enabled") == ("off", "enabled_false", True)
    assert P.resolve_effective_mode(False, False, "shadow") == ("off", "enabled_false", True)
    assert P.resolve_effective_mode(True, False, "enabled") == ("off", "auto_start_false", True)
    assert P.resolve_effective_mode(True, True, "off") == ("off", "mode_off", False)
    for mode in ("observe", "shadow", "enabled"):
        assert P.resolve_effective_mode(True, True, mode) == (mode, "ok", False)


def test_resolve_effective_mode_rejects_unknown_mode() -> None:
    """非法档位按 ``motivation_event_invalid`` 拒绝（不静默取默认值）。"""
    with pytest.raises(MotivationV2Error) as excinfo:
        P.resolve_effective_mode(True, True, "on")
    assert excinfo.value.error_code == "motivation_event_invalid"


def test_effective_mode_record_matches_ext_schema() -> None:
    """四行出参投影为 ``effectiveMode`` 后均过 ext schema（M10）。"""
    rows = [
        P.effective_mode_record("off", "enabled", "enabled_false", True),
        P.effective_mode_record("off", "enabled", "auto_start_false", True),
        P.effective_mode_record("off", "off", "mode_off", False),
        P.effective_mode_record("shadow", "shadow", "ok", False),
    ]
    schema_path = SPEC_CORE / "motivation_v2_ext.schema.json"
    if not schema_path.is_file():
        pytest.skip("CX-S 契约副本不在本机：跳过 jsonschema 校验")
    from jsonschema import Draft7Validator

    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    validator = Draft7Validator(schema["definitions"]["effectiveMode"])
    for row in rows:
        validator.validate(row)
    assert [row["effective_mode"] for row in rows] == ["off", "off", "off", "shadow"]


# ====================================================================== §2.4 真值表
ROWS: list[dict[str, Any]] = [
    # id, enabled, auto_start, mode, (p,t,s,v), effective, delivery, cause, refusals, decision, reason
    dict(id=1, e=False, a=False, m="shadow", f=(0, 0, 0, 0), eff="off", dl="withheld_mode_off",
         cause="enabled_false", ref=0, dec="reject", reason="policy_mode_off"),
    dict(id=2, e=False, a=True, m="enabled", f=(1, 1, 1, 1), eff="off", dl="withheld_mode_off",
         cause="enabled_false", ref=0, dec="reject", reason="policy_mode_off"),
    dict(id=3, e=True, a=False, m="enabled", f=(1, 1, 1, 1), eff="off", dl="withheld_mode_off",
         cause="auto_start_false", ref=0, dec="reject", reason="policy_mode_off"),
    dict(id=4, e=True, a=True, m="off", f=(1, 1, 1, 1), eff="off", dl="withheld_mode_off",
         cause="mode_off", ref=0, dec="reject", reason="policy_mode_off"),
    dict(id=5, e=True, a=True, m="observe", f=(0, 0, 0, 0), eff="observe", dl="withheld_observe",
         cause="ok", ref=0, dec="accept"),
    dict(id=6, e=True, a=True, m="observe", f=(1, 0, 0, 0), eff="observe", dl="withheld_observe",
         cause="ok", ref=1, dec="accept", reason="switch_requires_enabled"),
    dict(id=7, e=True, a=True, m="observe", f=(0, 1, 0, 0), eff="observe", dl="withheld_observe",
         cause="ok", ref=1, dec="accept", reason="switch_requires_enabled"),
    dict(id=8, e=True, a=True, m="observe", f=(0, 0, 1, 0), eff="observe", dl="withheld_observe",
         cause="ok", ref=1, dec="accept", reason="switch_requires_enabled"),
    dict(id=9, e=True, a=True, m="observe", f=(0, 0, 0, 1), eff="observe", dl="withheld_observe",
         cause="ok", ref=1, dec="accept", reason="switch_requires_enabled"),
    dict(id=10, e=True, a=True, m="observe", f=(1, 1, 1, 1), eff="observe", dl="withheld_observe",
         cause="ok", ref=4, dec="accept", reason="switch_requires_enabled"),
    dict(id=11, e=True, a=True, m="shadow", f=(1, 0, 0, 0), eff="shadow", dl="withheld_shadow",
         cause="ok", ref=1, dec="accept", reason="switch_requires_enabled"),
    dict(id=12, e=True, a=True, m="shadow", f=(0, 1, 0, 0), eff="shadow", dl="withheld_shadow",
         cause="ok", ref=1, dec="accept", reason="switch_requires_enabled"),
    dict(id=13, e=True, a=True, m="shadow", f=(0, 0, 1, 0), eff="shadow", dl="withheld_shadow",
         cause="ok", ref=1, dec="accept", reason="switch_requires_enabled"),
    dict(id=14, e=True, a=True, m="shadow", f=(0, 0, 0, 1), eff="shadow", dl="withheld_shadow",
         cause="ok", ref=1, dec="accept", reason="switch_requires_enabled", out_identity=True),
    dict(id=15, e=True, a=True, m="shadow", f=(1, 1, 1, 1), eff="shadow", dl="withheld_shadow",
         cause="ok", ref=4, dec="accept", reason="switch_requires_enabled", out_identity=True),
    dict(id=16, e=True, a=True, m="enabled", f=(0, 0, 0, 0), eff="enabled", dl="withheld_policy",
         cause="ok", ref=0, dec="accept", reason="policy_switch_disabled", out_identity=True),
    dict(id=17, e=True, a=True, m="enabled", f=(1, 0, 0, 0), eff="enabled", dl="sent",
         cause="ok", ref=0, dec="accept", reason="ok"),
    dict(id=18, e=True, a=True, m="enabled", f=(0, 1, 0, 0), eff="enabled", dl="sent",
         cause="ok", ref=0, dec="accept", reason="ok"),
    dict(id=19, e=True, a=True, m="enabled", f=(0, 0, 1, 0), eff="enabled", dl="sent",
         cause="ok", ref=0, dec="accept", reason="ok"),
    dict(id=20, e=True, a=True, m="enabled", f=(0, 0, 0, 1), eff="enabled", dl="sent",
         cause="ok", ref=0, dec="accept", reason="ok", out_identity=True, visual=True),
    dict(id=21, e=True, a=True, m="enabled", f=(1, 1, 1, 1), eff="enabled", dl="sent",
         cause="ok", ref=0, dec="accept", reason="ok", visual=True),
    dict(id=22, e=True, a=True, m="enabled", f=(1, 0, 1, 0), eff="enabled", dl="sent",
         cause="ok", ref=0, dec="accept", reason="ok"),
    dict(id=23, e=True, a=True, m="enabled", f=(1, 1, 0, 0), eff="enabled", dl="sent",
         cause="ok", ref=0, dec="accept", reason="ok"),
    dict(id=24, e=True, a=True, m="enabled", f=(0, 1, 1, 0), eff="enabled", dl="sent",
         cause="ok", ref=0, dec="accept", reason="ok"),
    dict(id=25, e=True, a=True, m="enabled", f=(0, 0, 1, 0), eff="enabled", dl="withheld_policy",
         cause="ok", ref=0, dec="reject", reason="cx_s_unavailable",
         over={"breaker": {"state": "open"}}, out_identity=True),
    dict(id=26, e=True, a=True, m="enabled", f=(1, 0, 0, 0), eff="enabled", dl="withheld_policy",
         cause="ok", ref=0, dec="reject", reason="agent_mapping_missing",
         over={"cx_agent_mapping": {}}, out_identity=True),
    dict(id=27, e=False, a=True, m="observe", f=(1, 1, 1, 1), eff="off", dl="withheld_mode_off",
         cause="enabled_false", ref=0, dec="reject", reason="policy_mode_off"),
    dict(id=28, e=True, a=True, m="enabled", f=(1, 1, 1, 1), eff="enabled", dl="sent",
         cause="ok", ref=0, dec="accept", reason="ok", visual=False),
]


@pytest.mark.parametrize("row", ROWS, ids=[f"#{row['id']}" for row in ROWS])
def test_truth_table_28(row: Mapping[str, Any]) -> None:
    """§2.4 的 28 例关键组合：出站三类对象、``delivery``、档案字段同时符合。"""
    base = make_baseline()
    over: dict[str, Any] = dict(row.get("over") or {})
    if "visual" in row:
        over["visual_evidence"] = {
            "visual_status": "calibrated" if row["visual"] else "uncalibrated",
            "calibration_passed": bool(row["visual"]),
            "weight": 0.12,
        }
    decision, baseline = run_case(row["e"], row["a"], row["m"], row["f"], base=base, **over)
    audit = decision["audit"]
    out = decision["outbound"]

    assert audit["effective_mode"] == row["eff"]
    assert decision["delivery"] == row["dl"]
    assert audit["mode_cause"] == row["cause"]
    assert decision["decision"] == row["dec"]
    if "reason" in row:
        assert decision["reason_code"] == row["reason"]
    assert len(audit["switch_refusals"]) == row["ref"]
    assert all(item["reason"] == "switch_requires_enabled" for item in audit["switch_refusals"])

    if decision["delivery"] != "sent" or row.get("out_identity"):
        assert out is baseline
        assert out["messages"] is baseline["messages"]
        assert out["tts"] is baseline["tts"]
        assert out["steer"] is None
    else:
        assert out is not baseline
        prompts, tts, steer, _visual = row["f"]
        if prompts:
            assert out["messages"] is not baseline["messages"]
            assert out["messages"][-1]["source"] == "motivation_v2"
        else:
            assert out["messages"] is baseline["messages"]
        if tts:
            assert out["tts"] is not baseline["tts"]
            assert out["tts"]["voice"] == "v1"
            assert "emotion" in out["tts"]
        else:
            assert out["tts"] is baseline["tts"]
        if steer:
            assert out["steer"] is not None
            assert out["steer"]["units"] >= 1
        else:
            assert out["steer"] is None

    if "visual" in row:
        assert audit["visual_applied"] is bool(row["visual"])


def test_gate_forces_candidate_free_and_network_free() -> None:
    """M07：``enabled=false`` 下即使 ``mode=enabled`` + 四开也零候选、零 precheck、零网络。"""
    original = socket.socket

    def _blocked(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("仲裁与闸门压平路径不得发起任何网络")

    socket.socket = _blocked  # type: ignore[assignment]
    try:
        decision, baseline = run_case(False, True, "enabled", (1, 1, 1, 1))
    finally:
        socket.socket = original  # type: ignore[assignment]
    assert decision["shadow_report"] is None
    assert decision["prompt_patch"] is None
    assert decision["tts_instruction"] is None
    assert decision["precheck_request"] is None
    assert decision["outbound"] is baseline
    assert decision["audit"]["mode_forced_off"] == {
        "configured_mode": "enabled",
        "cause": "enabled_false",
    }


def test_contract_default_shadow_does_not_start_collection() -> None:
    """M07：契约默认 ``mode=shadow`` 但 ``enabled=false`` → 不得开始采集。"""
    decision, baseline = run_case(False, False, "shadow", (0, 0, 0, 0))
    assert decision["audit"]["effective_mode"] == "off"
    assert decision["delivery"] == "withheld_mode_off"
    assert decision["outbound"] is baseline


def test_explicit_mode_off_has_no_forced_audit() -> None:
    """M10：用户显式 ``mode=off`` 的 cause 是 ``mode_off``，不写 ``mode_forced_off``。"""
    decision, _ = run_case(True, True, "off", (1, 1, 1, 1))
    assert decision["audit"]["mode_cause"] == "mode_off"
    assert decision["audit"]["forced_off"] is False
    assert decision["audit"]["mode_forced_off"] is None


# ====================================================================== shadow / observe
def test_shadow_returns_baseline_identity_and_zero_precheck() -> None:
    """M02：shadow 三类出站逐字段不变、``steer`` 为 ``null``、零 precheck、零 CX-S 请求。"""
    base = make_baseline()
    decision, baseline = run_case(
        True, True, "shadow", (1, 1, 1, 1),
        base=base,
        capabilities={"model": {"tag": "qwen3.6-35b-a3b"}},
    )
    assert decision["decision"] == "accept"
    assert decision["delivery"] == "withheld_shadow"
    assert decision["outbound"] is baseline
    assert decision["steer"] is None
    assert decision["prompt_patch"] is None
    assert decision["tts_instruction"] is None
    assert decision["precheck_request"] is None
    assert "steer_request_id" not in json.dumps(decision, ensure_ascii=False, default=str)
    assert json.dumps(decision["outbound"], ensure_ascii=False) == json.dumps(base, ensure_ascii=False)
    assert "units" not in json.dumps(decision["outbound"], ensure_ascii=False)


def test_shadow_records_four_candidate_keys() -> None:
    """M03：shadow 必须记录候选（缺任一键即失败，防"不发送也不记录"）。"""
    decision, _ = run_case(
        True, True, "shadow", (1, 1, 1, 1),
        capabilities={"model": {"tag": "qwen3.6-35b-a3b"}, "tap": {"supported": True}},
        visual_evidence={"visual_status": "calibrated", "calibration_passed": True, "weight": 0.1},
    )
    report = decision["shadow_report"]
    assert set(report) >= {"prompt_candidate", "tts_candidate", "intent_candidate", "diff"}
    assert report["prompt_candidate"]["source"] == "motivation_v2"
    assert report["tts_candidate"]["source"] == "motivation_v2"
    assert report["intent_candidate"]["status"] == "candidate"
    assert report["diff"] == {
        "applied": False,
        "prompt_context": True,
        "tts": True,
        "steer": True,
        "visual": True,
    }
    assert report["visual"]["applied_delta"] == 0.0
    assert report["visual"]["reported_weight"] == pytest.approx(0.1)


def test_shadow_intent_candidate_unmapped_without_capabilities() -> None:
    """§2.6 第 6 条：能力缓存未命中时 ``intent_candidate.status="unmapped"``。"""
    decision, _ = run_case(True, True, "shadow", (0, 0, 1, 0))
    assert decision["shadow_report"]["intent_candidate"] == {
        "status": "unmapped",
        "directions": [],
        "units": 0,
    }


def test_observe_has_no_candidates_and_baseline_outbound() -> None:
    """M04：observe 出站零差异且**不产生候选**（零影响模式）。"""
    decision, baseline = run_case(True, True, "observe", (0, 0, 0, 0))
    assert decision["delivery"] == "withheld_observe"
    assert decision["outbound"] is baseline
    assert decision["shadow_report"] is None
    assert decision["precheck_request"] is None


# ====================================================================== §3.3.1 开关拒绝
@pytest.mark.parametrize(
    "mode", ["observe", "shadow"]
)
@pytest.mark.parametrize(
    "switch", list(P.SWITCHES)
)
def test_switch_refused_in_non_enabled(mode: str, switch: str) -> None:
    """M09：非 ``enabled`` 下开关置 true 必须被拒并留证，且不改变 ``delivery``、不升级模式。"""
    flags = {name: name == switch for name in P.SWITCHES}
    decision, baseline = run_case(
        True, True, mode, (flags["prompt_context"], flags["tts"], flags["steer"], flags["visual_influence"])
    )
    audit = decision["audit"]
    assert audit["switch_refusals"] == [
        {"switch": switch, "reason": "switch_requires_enabled", "mode": mode}
    ]
    assert decision["reason_code"] == "switch_requires_enabled"
    assert decision["delivery"] == ("withheld_observe" if mode == "observe" else "withheld_shadow")
    assert decision["outbound"] is baseline
    assert decision["precheck_request"] is None
    assert audit["effective_mode"] == mode
    assert decision["steer"] is None


def test_enabled_all_switches_off_is_withheld_policy() -> None:
    """§3.3.1 第 5 条：enabled 但四开关全 false → ``withheld_policy`` / ``policy_switch_disabled``。"""
    decision, baseline = run_case(True, True, "enabled", (0, 0, 0, 0))
    assert decision["audit"]["switch_refusals"] == []
    assert decision["delivery"] == "withheld_policy"
    assert decision["reason_code"] == "policy_switch_disabled"
    assert decision["outbound"] is baseline


# ====================================================================== 开关正交
def test_switch_orthogonality() -> None:
    """M06：单开任一开关不改变其余三通道（证明 §2.4 的等价类划分成立）。"""
    prompt_only, base_p = run_case(True, True, "enabled", (1, 0, 0, 0))
    assert prompt_only["outbound"]["messages"] is not base_p["messages"]
    assert prompt_only["outbound"]["tts"] is base_p["tts"]
    assert prompt_only["outbound"]["steer"] is None

    tts_only, base_t = run_case(True, True, "enabled", (0, 1, 0, 0))
    assert tts_only["outbound"]["messages"] is base_t["messages"]
    assert tts_only["outbound"]["tts"] is not base_t["tts"]
    assert tts_only["outbound"]["steer"] is None

    steer_only, base_s = run_case(True, True, "enabled", (0, 0, 1, 0))
    assert steer_only["outbound"]["messages"] is base_s["messages"]
    assert steer_only["outbound"]["tts"] is base_s["tts"]
    assert steer_only["outbound"]["steer"] is not None
    assert steer_only["precheck_request"] is not None


def test_enabled_steer_accept_emits_precheck_request() -> None:
    """M05 前半：``enabled`` + steer 合法 → 产生 precheck 请求体且不含 ``steer_request_id``。"""
    decision, _ = run_case(True, True, "enabled", (0, 0, 1, 0))
    request = decision["precheck_request"]
    assert request is not None
    assert "steer_request_id" not in json.dumps(request, ensure_ascii=False)
    assert request["context"]["generation_round"] == 1
    assert request["intent"]["intent_id"] == "intent-1"
    assert decision["steer"] is not None and decision["steer"]["units"] == 2


# ====================================================================== §3.3 优先序
PRIORITY_CASES: list[dict[str, Any]] = [
    dict(id="P02", code="P02", dec="expire", reason="intent_expired", retry="rearbitrate",
         over={"intent": None}),
    dict(id="P02-status", code="P02", dec="expire", reason="intent_expired", retry="rearbitrate",
         over={"intent": make_intent(status="superseded", reason="newer")}),
    dict(id="P03", code="P03", dec="reject", reason="privacy_authorization_required", retry="no",
         over={"authorization_revoked": True}),
    dict(id="P04", code="P04", dec="reject", reason="agent_mapping_missing", retry="after_repair",
         over={"cx_agent_mapping": {}}),
    dict(id="P05-force", code="P05", dec="reject", reason="policy_zeroed", retry="rearbitrate",
         over={"control": {"steer_force_null": True, "zero_epoch": 1}}),
    dict(id="P05-epoch", code="P05", dec="reject", reason="policy_zeroed", retry="rearbitrate",
         over={"control": {"zero_epoch": 2}, "intent_issue_ledger": {"intent-1": 1}}),
    dict(id="P06", code="P06", dec="expire", reason="intent_expired", retry="rearbitrate",
         over={"now": "2026-12-12T10:01:00Z"}),
    dict(id="P07", code="P07", dec="expire", reason="intent_state_version_stale", retry="rearbitrate",
         over={"state_version": 4}),
    dict(id="P08-model", code="P08", dec="reject", reason="unsupported_model_for_affect", retry="no",
         over={"capabilities": {"unsupported_model_for_affect": "unsupported_model_for_affect"}}),
    dict(id="P08-tap", code="P08", dec="reject", reason="visual_tap_unsupported", retry="no",
         over={"has_image": True, "capabilities": {"tap": {"supported": False}}}),
    dict(id="P09-unavailable", code="P09", dec="reject", reason="a10_unavailable", retry="after_repair",
         over={"capabilities": {"a10": {"status": "unavailable"}}}),
    dict(id="P09-coverage", code="P09", dec="reject", reason="a10_coverage_mismatch",
         retry="after_repair", over={"capabilities": {"a10_status": "coverage_mismatch"}}),
    dict(id="P10", code="P10", dec="reject", reason="cx_s_unavailable", retry="same_request_limited",
         over={"breaker": {"state": "open"}}),
    dict(id="P11-no-episode", code="P11", dec="downgrade", reason="policy_insufficient_evidence",
         retry="rearbitrate", over={"episode": None}),
    dict(id="P11-ended", code="P11", dec="downgrade", reason="policy_insufficient_evidence",
         retry="rearbitrate", over={"episode": make_episode(status="ended")}),
    dict(id="P11-low-confidence", code="P11", dec="downgrade", reason="policy_insufficient_evidence",
         retry="rearbitrate", over={"episode": make_episode(confidence=0.10)}),
    dict(id="P11-no-direction", code="P11", dec="downgrade", reason="policy_insufficient_evidence",
         retry="rearbitrate",
         over={"intent": make_intent(direction_selection={"mode": "none", "directions": []})}),
    dict(id="P12-weight", code="P12", dec="downgrade", reason="policy_downscaled", retry="no",
         over={"intent": make_intent(direction_selection={
             "mode": "affect",
             "directions": [{"dir_id": "valence_pos", "dir_slot": 0, "polarity": "positive", "weight": 0.9}],
         })}),
    dict(id="P13", code="P13", dec="accept", reason="ok", retry="no", over={}),
]


@pytest.mark.parametrize("case", PRIORITY_CASES, ids=[item["id"] for item in PRIORITY_CASES])
def test_priority_order_rules(case: Mapping[str, Any]) -> None:
    """P01→P13 固定顺序：首个命中即返回，``audit.decision_path`` 末位即命中编号。"""
    decision, baseline = run_case(True, True, "enabled", (1, 1, 1, 0), **dict(case["over"]))
    audit = decision["audit"]
    assert audit["decision_path"][-1] == case["code"]
    assert audit["decision_path"] == list(P.DECISION_PATH[: int(case["code"][1:])])
    assert decision["decision"] == case["dec"]
    assert decision["reason_code"] == case["reason"]
    assert decision["retry"] == case["retry"]
    if case["dec"] in ("reject", "expire"):
        assert decision["steer"] is None
        assert decision["outbound"] is baseline
        assert decision["delivery"] == "withheld_policy"


def test_p12_clamps_and_keeps_evidence() -> None:
    """P12：可裁到界内 → 降级为合法 spec，``audit.downgrade`` 必填 from/to/why。"""
    intent = make_intent(direction_selection={
        "mode": "affect",
        "directions": [
            {"dir_id": "valence_pos", "dir_slot": 0, "polarity": "positive", "weight": 0.9},
            {"dir_id": "calm_low_arousal", "dir_slot": 3, "polarity": "none", "weight": 0.1},
        ],
    })
    decision, _ = run_case(True, True, "enabled", (0, 0, 1, 0), intent=intent)
    assert decision["decision"] == "downgrade"
    assert decision["delivery"] == "sent"
    assert decision["audit"]["downgrade"] == {"from": 0.9, "to": 0.5, "why": "delta_per_min_exceeded"}
    weights = [item["weight"] for item in decision["steer"]["directions"]]
    assert weights == [0.5, 0.1]


def test_p12_trims_directions_and_polarity_conflict() -> None:
    """P12：方向数超上限与正反极冲突都可裁并留证（不静默截断）。"""
    many = [
        {"dir_id": f"dir-{index}", "dir_slot": index % 16, "polarity": "none"}
        for index in range(18)
    ]
    trimmed, _ = run_case(
        True, True, "enabled", (0, 0, 1, 0),
        intent=make_intent(direction_selection={"mode": "affect", "directions": many}),
    )
    assert trimmed["audit"]["downgrade"]["why"] == "directions_exceeded"
    assert trimmed["steer"]["units"] == P.MAX_DIRECTIONS

    bipolar, _ = run_case(
        True, True, "enabled", (0, 0, 1, 0),
        intent=make_intent(direction_selection={
            "mode": "affect",
            "directions": [
                {"dir_id": "pos", "dir_slot": 0, "polarity": "positive", "weight": 0.3},
                {"dir_id": "neg", "dir_slot": 1, "polarity": "negative", "weight": 0.1},
            ],
        }),
    )
    assert bipolar["audit"]["downgrade"]["why"] == "polarity_conflict"
    assert [item["dir_id"] for item in bipolar["steer"]["directions"]] == ["pos"]


def test_zero_epoch_uses_ledger_and_degrades_without_it() -> None:
    """P05：账本纪元与 ``zero_epoch`` 相等不算归零；账本丢失时退化为 P07 的 version 前进。"""
    not_zeroed, _ = run_case(
        True, True, "enabled", (0, 0, 1, 0),
        control={"zero_epoch": 5}, intent_issue_ledger={"intent-1": 5},
    )
    assert not_zeroed["decision"] == "accept"
    assert not_zeroed["reason_code"] == "ok"

    degraded, _ = run_case(
        True, True, "enabled", (0, 0, 1, 0), control={"zero_epoch": 5}, state_version=9,
    )
    assert degraded["reason_code"] == "intent_state_version_stale"


# ====================================================================== §2.5 排除清单
EXCLUDED_SOURCES: dict[str, tuple[str, ...]] = {
    "N-1": ("server/api/routers/chat.py",),
    "N-2": ("server/api/routers/chat.py",),
    "N-3": ("server/api/routers/memory_chat.py", "server/core/memory/conversation.py"),
    "N-4": ("server/core/memory/secondary_router.py",),
    "N-5": ("server/api/routers/context.py",),
    "N-6": ("server/autonomy/dream/generator.py",),
    "N-7": ("server/services/interrupt_llm.py",),
    "N-8": ("server/services/live_client.py", "server/services/firewall.py"),
    "N-9": ("server/autonomy/reflection/diary/generator.py",),
    "N-10": ("server/core/plugins/context.py",),
    "N-11": ("server/autonomy/core/planner/action_planner.py",),
}


@pytest.mark.parametrize("entry", sorted(P.EXCLUDED_ENTRIES))
def test_excluded_entry_not_injected(entry: str) -> None:
    """M10：11 条排除清单在 ``enabled`` + 四开时仍零注入、零 precheck、零动机段。"""
    assert P.entry_affect_allowed(entry) is False
    decision, baseline = run_case(True, True, "enabled", (1, 1, 1, 1), entry=entry)
    assert decision["injected"] is False
    assert decision["delivery"] == "withheld_policy"
    assert decision["steer"] is None
    assert decision["prompt_patch"] is None
    assert decision["tts_instruction"] is None
    assert decision["precheck_request"] is None
    assert decision["outbound"] is baseline
    assert decision["audit"]["switch_refusals"] == []
    assert decision["audit"]["entry_allowed"] is False


@pytest.mark.parametrize("entry", sorted(EXCLUDED_SOURCES))
def test_excluded_entry_sources_have_no_injection(entry: str) -> None:
    """M10 结构性证据：排除入口的源文件里没有任何注入调用点。"""
    markers = ("arbitrate(", "affect_policy", "AffectPolicy", "affect.policy", "motivation_v2")
    for relative in EXCLUDED_SOURCES[entry]:
        path = SERVER_ROOT / relative
        assert path.is_file(), f"{entry} 的调用点文件缺失: {relative}"
        text = path.read_text(encoding="utf-8", errors="replace")
        for marker in markers:
            assert marker not in text, f"{entry}（{relative}）出现了注入标记 {marker!r}"


def test_role_entry_is_allowed_by_default() -> None:
    """红线：清单外默认纳入（fail-closed），不得以"不在 census 里"为由静默排除。"""
    assert P.entry_affect_allowed(None) is True
    assert P.entry_affect_allowed("E01") is True
    assert P.entry_affect_allowed("role-chat-main") is True


# ====================================================================== 纯函数性质
def test_arbitrate_is_pure_and_deterministic() -> None:
    """INV-T8-6：同输入逐位相同、不修改入参、不读时钟、不发起网络。"""
    episode = make_episode()
    intent = make_intent()
    snapshot_episode = copy.deepcopy(episode)
    snapshot_intent = copy.deepcopy(intent)
    assertions = {"agent_id": AGENT, "session_id": "s-1", "turn_id": "t-1",
                  "generation_round": 1, "state_version": 3}

    original = socket.socket
    socket.socket = lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("不得联网"))  # type: ignore[assignment]
    try:
        first = P.arbitrate(
            enabled=True, auto_start=True, configured_mode="enabled",
            episode=episode, intent=intent, grants=make_grants(True, True, True, True),
            cx_agent_mapping={AGENT: 1}, baseline=make_baseline(), now=NOW, **assertions,
        )
        second = P.arbitrate(
            enabled=True, auto_start=True, configured_mode="enabled",
            episode=episode, intent=intent, grants=make_grants(True, True, True, True),
            cx_agent_mapping={AGENT: 1}, baseline=make_baseline(), now=NOW, **assertions,
        )
    finally:
        socket.socket = original  # type: ignore[assignment]

    assert json.dumps(first, sort_keys=True, default=str) == json.dumps(
        second, sort_keys=True, default=str
    )
    assert episode == snapshot_episode
    assert intent == snapshot_intent


def test_build_outbound_returns_same_object_without_patch() -> None:
    """§2.6 单一构造点：无补丁 → 同一对象；有补丁 → 新对象且不改基线。"""
    baseline = make_baseline()
    assert P.build_outbound(baseline, None) is baseline
    patched = P.build_outbound(baseline, {"steer": {"units": 1}})
    assert patched is not baseline
    assert baseline["steer"] is None
    assert patched["steer"] == {"units": 1}


# ====================================================================== 客户端：传输
class ScriptedTransport:
    """脚本化传输替身：逐次返回预置响应或抛异常，并记录调用。"""

    def __init__(self, script: Sequence[Any]) -> None:
        self.script = list(script)
        self.calls: list[tuple[str, str, Any, float]] = []

    def __call__(
        self, method: str, url: str, payload: Any, *, timeout_s: float
    ) -> C.HttpResponse:
        self.calls.append((method, url, payload, timeout_s))
        item = self.script.pop(0) if self.script else C.HttpResponse(200, {})
        if isinstance(item, BaseException):
            raise item
        return item

    @property
    def count(self) -> int:
        """已发生的传输次数。"""
        return len(self.calls)


def _clock(start: float = 0.0) -> Any:
    """可推进的单调时钟。"""
    state = {"now": start}

    def read() -> float:
        return state["now"]

    read.advance = lambda seconds: state.__setitem__("now", state["now"] + seconds)  # type: ignore[attr-defined]
    return read


def _ok_precheck() -> C.HttpResponse:
    """合法 ``precheckResponse``。"""
    return C.HttpResponse(
        200,
        {
            "precheck": {
                "steer_request_id": 1_000_000_001,
                "candidates": [],
                "expires_at": "2026-12-12T10:00:40Z",
            },
            "bindings": [],
        },
    )


def test_transport_retry_is_limited_to_one_extra_attempt() -> None:
    """F06：同一 ``request_key`` 至多 2 次传输；第二次仍失败后没有第三次。"""
    transport = ScriptedTransport([C.HttpResponse(503, {"error_code": "cx_s_unavailable"})] * 5)
    client = C.AffectClient(transport=transport, failure_threshold=99)
    with pytest.raises(C.AffectUnavailable) as excinfo:
        client.precheck({"intent": {}}, request_key="round-1")
    assert transport.count == 2
    assert excinfo.value.error_code == "cx_s_unavailable"
    assert excinfo.value.retry == "same_request_limited"

    with pytest.raises(C.AffectUnavailable):
        client.precheck({"intent": {}}, request_key="round-1")
    assert transport.count == 2  # 用尽的 request_key 不再发起网络


def test_transport_timeout_counts_as_affect_unavailable() -> None:
    """超时归口 ``cx_s_unavailable``（不是聊天端点错误）。"""
    transport = ScriptedTransport([TimeoutError("t0 超时")] * 2)
    client = C.AffectClient(transport=transport)
    with pytest.raises(C.AffectUnavailable):
        client.precheck({"intent": {}}, request_key="t")
    assert transport.count == 2


def test_breaker_opens_then_half_open_probe_closes() -> None:
    """F02：连续失败 ≥3 → open（不再发起网络）；冷却到期单探针成功 → closed。"""
    clock = _clock()
    transport = ScriptedTransport([C.HttpResponse(503, {}) for _ in range(8)])
    client = C.AffectClient(transport=transport, clock=clock)
    for index in range(3):
        with pytest.raises(C.AffectUnavailable):
            client.precheck({"intent": {}}, request_key=f"r{index}")
    assert client.breaker_state(C.ENDPOINT_PRECHECK) == "open"
    frozen = transport.count

    with pytest.raises(C.AffectUnavailable):
        client.precheck({"intent": {}}, request_key="r-closed")
    assert transport.count == frozen  # 熔断期零网络

    clock.advance(31.0)  # 冷却到期 → half_open 单探针
    transport.script = [_ok_precheck()]
    assert client.precheck({"intent": {}}, request_key="r-probe")["precheck"]["steer_request_id"]
    assert transport.count == frozen + 1
    assert client.breaker_state(C.ENDPOINT_PRECHECK) == "closed"


def test_breaker_half_open_failure_doubles_cooldown() -> None:
    """§4.2：``half_open`` 探针失败 → 回 ``open`` 且冷却翻倍（上限 300s）。"""
    breaker = C.Breaker(failure_threshold=1, cooldown_s=30.0, max_cooldown_s=300.0)
    assert breaker.allow(0.0) is True
    breaker.record_failure(0.0)
    assert breaker.state == "open"
    assert breaker.allow(29.0) is False
    assert breaker.allow(31.0) is True and breaker.state == "half_open"
    breaker.record_failure(31.0)
    assert breaker.state == "open"
    assert breaker.cooldown == 60.0
    assert breaker.allow(92.0) is True
    breaker.record_failure(92.0)
    assert breaker.cooldown == 120.0


def test_stream_started_forbids_retry() -> None:
    """F05：``stream_started`` 后发生可重试失败 → ``decision_stream_started`` / ``retry=no``，无重试。"""
    transport = ScriptedTransport([C.HttpResponse(503, {}) for _ in range(4)])
    client = C.AffectClient(transport=transport)
    client.set_stream_started(True)
    with pytest.raises(C.DecisionStreamStarted) as excinfo:
        client.bind({"binding_id": "b-1"}, request_key="bind-1")
    assert excinfo.value.retry == "no"
    assert excinfo.value.error_code == "decision_stream_started"
    assert transport.count == 1


def test_safe_precheck_returns_null_on_503() -> None:
    """TR-8.1：affect 503 → ``steer:null`` 继续聊天（``None``，不抛给聊天链路）。"""
    transport = ScriptedTransport([C.HttpResponse(503, {"error_code": "cx_s_unavailable"})] * 2)
    client = C.AffectClient(transport=transport)
    assert client.safe_precheck({"intent": {}}, request_key="r1") is None
    assert client.audit[-1]["event"] == "steer_null_continue"


def test_safe_precheck_does_not_swallow_semantic_errors() -> None:
    """语义错误（4xx）不被"null 继续"吞掉：按服务端 ``retry`` 原样抛出。"""
    transport = ScriptedTransport(
        [C.HttpResponse(422, {"error_code": "agent_mapping_missing", "retry": "after_repair"})]
    )
    client = C.AffectClient(transport=transport)
    with pytest.raises(MotivationV2Error) as excinfo:
        client.safe_precheck({"intent": {}}, request_key="r1")
    assert excinfo.value.error_code == "agent_mapping_missing"
    assert excinfo.value.retry == "after_repair"
    assert transport.count == 1


def test_chat_endpoint_failure_is_not_falsified_as_null() -> None:
    """F03：聊天端点整体不可用不得被翻译成 ``steer:null`` 成功。"""
    chat_error = C.ChatEndpointUnavailable("主生成 provider 连接失败", status=502)
    with pytest.raises(C.ChatEndpointUnavailable):
        C.null_continue(chat_error)
    assert C.null_continue(C.AffectUnavailable("affect 503")) is None
    client = C.AffectClient(transport=ScriptedTransport([]))
    assert not hasattr(client, "chat")  # 本客户端没有任何聊天调用面


def test_ack_and_delete_do_not_retry_or_trip_breaker() -> None:
    """E3/E5：只读 ack 与删除作业不重试、不参与熔断（删除失败只 ``poll``）。"""
    transport = ScriptedTransport([C.HttpResponse(503, {}), C.HttpResponse(503, {})])
    client = C.AffectClient(transport=transport)
    with pytest.raises(C.AffectUnavailable):
        client.ack(1_000_000_001, binding_id="b-1")
    assert transport.count == 1
    assert client.breaker_state(C.ENDPOINT_BINDING) == "closed"

    with pytest.raises(C.AffectUnavailable):
        client.delete({"deletion_id": "d-1"}, deletion_id="d-1")
    assert transport.count == 2
    assert client.breaker_state(C.ENDPOINT_CAPABILITY) == "closed"


# ====================================================================== 客户端：能力缓存
def test_capability_cache_hit_expiry_and_invalidation() -> None:
    """F07：TTL 内命中 → 1 次查询；过期 +1；``model_incompatible`` 立即清缓存。"""
    clock = _clock()
    transport = ScriptedTransport(
        [
            C.HttpResponse(200, {"model": {"tag": "qwen3.6-35b-a3b"}}),
            C.HttpResponse(200, {"model": {"tag": "qwen3.6-35b-a3b"}}),
            C.HttpResponse(409, {"error_code": "model_incompatible", "retry": "no"}),
            C.HttpResponse(200, {"model": {"tag": "qwen3.6-35b-a3b"}}),
        ]
    )
    client = C.AffectClient(transport=transport, clock=clock, capability_ttl_s=300.0)
    client.capabilities(model_tag="qwen3.6-35b-a3b")
    client.capabilities(model_tag="qwen3.6-35b-a3b")
    assert transport.count == 1

    clock.advance(301.0)
    client.capabilities(model_tag="qwen3.6-35b-a3b")
    assert transport.count == 2

    with pytest.raises(MotivationV2Error):
        client.precheck({"intent": {}}, request_key="r-invalid")
    client.capabilities(model_tag="qwen3.6-35b-a3b")
    assert transport.count == 4  # 缓存已被 model_incompatible 清除 → 重新查询


def test_capability_negative_cache_blocks_new_queries() -> None:
    """§4.6 负缓存：失败后在负缓存期内不发起新查询。"""
    clock = _clock()
    transport = ScriptedTransport([C.HttpResponse(503, {}) for _ in range(4)])
    client = C.AffectClient(transport=transport, clock=clock, negative_ttl_s=5.0)
    with pytest.raises(C.AffectUnavailable):
        client.capabilities(model_tag="m")
    frozen = transport.count
    with pytest.raises(C.AffectUnavailable):
        client.capabilities(model_tag="m")
    assert transport.count == frozen

    clock.advance(6.0)
    with pytest.raises(C.AffectUnavailable):
        client.capabilities(model_tag="m")
    assert transport.count > frozen


# ====================================================================== NFR-2 基准
def bench_once(case: dict[str, Any]) -> dict[str, Any]:
    """``bench_policy.py --impl`` 的被测函数：取固定负载，构造入参并仲裁一次。

    仅做内存字段映射 + 一次 :func:`P.arbitrate`；不做 ``json.loads``/文件读取，
    不修改 ``case``（就地修改会被判定 ``input_integrity=mutated``）。
    """
    workload = case["workload"]
    agent = workload["agent"]
    policy_cfg = case["policy"]
    episode = workload["episode"]
    directions = [
        {
            "dir_id": item["dir_id"],
            "dir_slot": item["dir_slot"],
            "polarity": item["polarity"],
            "weight": item["weight"],
        }
        for item in workload["candidates"]
    ]
    intent = {
        "intent_id": "bench-intent",
        "intent_version": 1,
        "state_version": agent["state_version"],
        "cxo_agent_id": agent["cxo_agent_id"],
        "episode_id": episode["episode_id"],
        "direction_selection": {"mode": "affect", "directions": directions},
        "confidence": episode["confidence"],
        "expires_at": "2026-12-12T10:00:40Z",
        "status": "active",
    }
    return P.arbitrate(
        agent_id=agent["cxo_agent_id"],
        session_id=agent["session_id"],
        turn_id=agent["turn_id"],
        generation_round=agent["generation_round"],
        state_version=agent["state_version"],
        episode=episode,
        enabled=True,
        auto_start=True,
        configured_mode=policy_cfg["mode"],
        grants={
            "prompt_context": policy_cfg["prompt_context_enabled"],
            "tts": policy_cfg["tts_enabled"],
            "steer": policy_cfg["steer_enabled"],
            "visual_influence": policy_cfg["visual_influence_enabled"],
        },
        intent=intent,
        needs=workload["needs"],
        cx_agent_mapping=policy_cfg["cx_agent_mapping"],
        baseline={"messages": [], "tts": None, "steer": None},
        now="2026-12-12T10:00:22Z",
        config=policy_cfg,
    )


def _nearest_rank(samples: Sequence[float], pct: float) -> float:
    """nearest_rank 分位（与 bench_policy.py 同口径，无插值）。"""
    ordered = sorted(samples)
    rank = max(1, math.ceil(pct / 100.0 * len(ordered)))
    return ordered[min(rank - 1, len(ordered) - 1)]


def test_local_policy_benchmark_p95() -> None:
    """T08-P01 等价基准：预热 100 + 3 轮 × 1000 次，每轮 P95 ≤ 20ms。

    注：本用例是 ``bench_policy.py --impl`` 的等价实现（同一 payload 与同一分位口径），
    **不是**正式 bench 脚本产出；正式证据以 bench 脚本的 JSON 报告为准。
    """
    import time

    case = {
        "bench_version": "draft-v1",
        "workload": {
            "agent": {
                "cxo_agent_id": "bench-agent",
                "session_id": "bench-session",
                "turn_id": "bench-turn",
                "generation_round": 1,
                "state_version": 3,
                "episode_id": "bench-episode",
            },
            "episode": make_episode(),
            "needs": [
                {"need_id": name, "value": 0.2, "confidence": 0.8, "source": "appraisal",
                 "updated_at": "2026-12-12T10:00:20Z"}
                for name in (
                    "autonomy", "belonging", "competence", "creative_drive",
                    "curiosity", "fatigue", "safety", "social_need",
                )
            ],
            "candidates": [
                {"dir_id": "valence_pos", "dir_slot": 0, "polarity": "positive", "weight": 0.35},
                {"dir_id": "valence_neg", "dir_slot": 1, "polarity": "positive", "weight": 0.25},
                {"dir_id": "curiosity_high", "dir_slot": 2, "polarity": "positive", "weight": 0.25},
                {"dir_id": "calm_low_arousal", "dir_slot": 3, "polarity": "none", "weight": 0.15},
            ],
        },
        "policy": {
            "mode": "enabled",
            "prompt_context_enabled": True,
            "tts_enabled": True,
            "steer_enabled": True,
            "visual_influence_enabled": False,
            "intent_max_delta_per_min": 0.5,
            "cx_agent_mapping": {"bench-agent": 1},
        },
    }
    snapshot = json.dumps(case, sort_keys=True, ensure_ascii=False)
    for _ in range(100):
        bench_once(case)

    per_round: list[float] = []
    for _round in range(3):
        samples: list[float] = []
        for _ in range(1000):
            begin = time.perf_counter_ns()
            bench_once(case)
            samples.append((time.perf_counter_ns() - begin) / 1_000_000.0)
        per_round.append(_nearest_rank(samples, 95))
    assert json.dumps(case, sort_keys=True, ensure_ascii=False) == snapshot
    assert all(value <= 20.0 for value in per_round), per_round
