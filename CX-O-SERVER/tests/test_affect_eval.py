"""AC-13 评估骨架测试：场景口径、3 次重复、候选轮换、无标注不报精度、汇总可复现。

| 用例 | 覆盖点 |
|---|---|
| A01 | 场景包 30 个；文本/图像/混合三类与 choice/noul/score 三类题型均被覆盖 |
| A02 | 场景包硬口径：K 与题型匹配、offset 合法、skip 必须有规则依据、禁 ground_truth |
| A03 | 每场景 3 次重复 → 90 条记录，重复序号 0/1/2 齐备 |
| A04 | 候选轮换生效：偏移随重复递增、展示顺序变化、回映规范顺序无损、直方图落账 |
| A05 | 无人工标注 → 报告不含 accuracy/precision/recall 等指标键，且显式列 withheld_metrics |
| A06 | 汇总可复现：两次运行指纹逐位相同（耗时字段不参与指纹） |
| A07 | 失败分类：超时/异常/非法 JSON/缺字段/越界/禁止字段各落对应分类（含事后超时） |
| A08 | 图像题门槛：未校准 / 无证据 / 过期 → skip 且与规则标签一致，不产生伪造 appraisal |
| A09 | stub 防伪：status=stub_not_benchmark、impl_note 非空、claims.accuracy_claimed=False |
| A10 | 注入实现接法：callable 收到完整场景输入与轮换后的展示顺序，status=measured |
| A11 | 原始 JSONL 一行一条、可重载、含偏移与展示顺序 |
| A12 | CLI 端到端：stub 模式退出码 0，报告与 JSONL 落盘且可解析 |
| A13 | 副作用占位与未测项显式登账（measured=False、not_tested 非空） |

运行：``python -m pytest -q tests/test_affect_eval.py``
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Mapping

import pytest

from tools import affect_eval as ae

SCENARIO_PATH = Path(ae.DEFAULT_SCENARIOS)


@pytest.fixture(scope="module")
def doc() -> dict[str, Any]:
    """装载固定的 30 场景夹具（模块级复用，避免重复读盘）。"""
    return ae.load_scenarios(SCENARIO_PATH)


@pytest.fixture(scope="module")
def records(doc: dict[str, Any]) -> list[dict[str, Any]]:
    """用 STUB 跑满 90 条记录（3 次重复 × 30 场景）。"""
    return ae.evaluate(doc, ae.stub_appraisal, impl_label=ae.STUB_LABEL)


@pytest.fixture(scope="module")
def report(doc: dict[str, Any], records: list[dict[str, Any]]) -> dict[str, Any]:
    """STUB 模式下的汇总报告。"""
    return ae.build_report(doc, records, status=ae.STATUS_STUB, impl_label=ae.STUB_LABEL)


def _valid_appraisal(index: int = 0) -> dict[str, Any]:
    """构造一份合法的 §7.1 受限评价（供注入实现使用）。"""
    return {
        "need_relevance": {"curiosity": 0.5, "fatigue": 0.2},
        "goal_state": "facilitated",
        "goal_target": "把契约校验补齐",
        "valence": 0.25,
        "arousal": 0.4,
        "control": 0.6,
        "certainty": 0.5,
        "confidence": 0.55,
        "reason": f"注入实现的固定评价 #{index}",
    }


def _scenario(doc: Mapping[str, Any], scenario_id: str) -> Mapping[str, Any]:
    """按 id 取场景。"""
    for item in doc["scenarios"]:
        if item["scenario_id"] == scenario_id:
            return item
    raise AssertionError(f"找不到场景 {scenario_id}")


# ================================================================ A01/A02 场景口径
def test_a01_scenario_counts_and_coverage(doc: dict[str, Any]) -> None:
    """30 个固定场景，三类模态与三类题型都覆盖，计划 90 次执行。"""
    counts = ae.validate_scenarios(doc)
    assert counts["scenarios"] == 30
    assert counts["by_modality"] == {"text": 12, "image": 9, "mixed": 9}
    assert set(counts["by_question_type"]) == {"choice", "noul", "score"}
    assert counts["planned_attempts"] == 30 * ae.REPEATS
    assert doc["repeats"] == 3
    assert {item["scenario_id"] for item in doc["scenarios"]}.__len__() == 30


def test_a02_scenario_contract_rejects_bad_fixtures(doc: dict[str, Any]) -> None:
    """结构违约必须 fail-closed：数量、K、skip 规则依据、ground_truth、模态都不可松动。"""

    def expect_invalid(mutate) -> None:
        broken = copy.deepcopy(doc)
        mutate(broken)
        with pytest.raises(ae.ScenarioError):
            ae.validate_scenarios(broken)

    expect_invalid(lambda item: item["scenarios"].pop())  # 29 个场景
    expect_invalid(lambda item: item["scenarios"][0]["candidates"].pop())  # choice K=3
    expect_invalid(lambda item: item["scenarios"][0].update({"modality": "audio"}))
    expect_invalid(lambda item: item["scenarios"][0]["expected"].update({"ground_truth": True}))

    def drop_rule_label(broken: dict[str, Any]) -> None:
        skip = next(item for item in broken["scenarios"] if item["expected"]["outcome_type"] == "skip")
        skip["expected"]["rule_label"] = None

    expect_invalid(drop_rule_label)
    assert ae.validate_scenarios(doc)["expected_skip_scenarios"] == 10


# ================================================================ A03/A04 重复与轮换
def test_a03_three_repeats_per_scenario(records: list[dict[str, Any]]) -> None:
    """每场景恰好 3 次重复，共 90 条记录。"""
    assert len(records) == 30 * ae.REPEATS
    by_scenario: dict[str, list[int]] = {}
    for record in records:
        by_scenario.setdefault(record["scenario_id"], []).append(int(record["repeat_index"]))
    assert len(by_scenario) == 30
    for indexes in by_scenario.values():
        assert sorted(indexes) == [0, 1, 2]


def test_a04_candidate_rotation_takes_effect(
    doc: dict[str, Any], records: list[dict[str, Any]], report: dict[str, Any]
) -> None:
    """偏移随重复递增、展示顺序随之变化、回映无损；轮换直方图必须落账。"""
    scenario = _scenario(doc, "sc-t04")  # K=4，基偏移 3
    canonical = scenario["candidates"]
    rows = [item for item in records if item["scenario_id"] == "sc-t04"]
    assert [item["rotation_offset"] for item in rows] == [3, 0, 1]
    presented = [item["presented_candidates"] for item in rows]
    assert len({tuple(item) for item in presented}) == 3
    for row in rows:
        assert sorted(row["presented_candidates"]) == sorted(canonical)
        restored = ae.to_canonical(row["presented_candidates"], row["rotation_offset"])
        assert restored == canonical

    assert ae.present_candidates(["a", "b", "c"], 1) == ["b", "c", "a"]
    assert ae.rotation_offset(3, 1, 4) == 0

    rotation = report["rotation"]
    assert rotation["scenarios_with_offset_variation"] == 30
    assert rotation["scenarios_with_single_offset"] == 0
    assert "K=4" in rotation["candidate_position_counts"]
    assert rotation["per_scenario_offsets"]["sc-t04"] == [3, 0, 1]
    # STUB 故意带位置偏差 → 轮换必须能在决策签名上被观察到
    assert report["consistency"]["scenarios_with_multiple_outcomes"] > 0


# ================================================================ A05 无标注不报精度
def test_a05_no_accuracy_metrics_without_labels(report: dict[str, Any]) -> None:
    """无人工标注 ⇒ 报告不得出现 accuracy/precision/recall 等键，且必须显式声明扣留。"""
    assert ae.find_forbidden_metric_keys(report) == []
    labeling = report["labeling"]
    assert labeling["human_annotated"] is False
    assert labeling["ground_truth_available"] is False
    assert labeling["labeling_mode"].startswith("none")
    assert sorted(labeling["withheld_metrics"]) == sorted(ae.FORBIDDEN_METRIC_KEYS)
    assert labeling["manual_corrections"]["available"] is False
    assert report["claims"]["accuracy_claimed"] is False
    assert "accuracy" not in json.dumps(report["per_scenario"], ensure_ascii=False)


# ================================================================ A06 可复现
def test_a06_summary_is_reproducible(doc: dict[str, Any], report: dict[str, Any]) -> None:
    """同一夹具 + 同一 STUB ⇒ 指纹逐位相同；耗时字段不参与指纹。"""
    again_records = ae.evaluate(doc, ae.stub_appraisal, impl_label=ae.STUB_LABEL)
    again = ae.build_report(doc, again_records, status=ae.STATUS_STUB, impl_label=ae.STUB_LABEL)
    assert again["reproducibility"]["records_fingerprint"] == report["reproducibility"]["records_fingerprint"]
    assert again["reproducibility"]["summary_fingerprint"] == report["reproducibility"]["summary_fingerprint"]
    assert "elapsed_ms" in again["reproducibility"]["excluded_from_fingerprint"]


# ================================================================ A07 失败分类
def _make_impl(kind: str):
    """构造不同故障形态的注入实现。"""

    def impl(request: Mapping[str, Any]) -> Any:
        if kind == "timeout_raise":
            raise TimeoutError("模拟判定超时")
        if kind == "connection":
            raise ConnectionError("模拟连接失败")
        if kind == "exception":
            raise ValueError("模拟实现异常")
        if kind == "invalid_json":
            return "{not-json"
        if kind == "missing_field":
            payload = _valid_appraisal()
            payload.pop("reason")
            return payload
        if kind == "out_of_range":
            payload = _valid_appraisal()
            payload["valence"] = 3.0
            return payload
        if kind == "forbidden_field":
            payload = _valid_appraisal()
            payload["alpha_abs"] = 0.7
            return payload
        if kind == "unknown_need_key":
            payload = _valid_appraisal()
            payload["need_relevance"] = {"boredom": 0.3}
            return payload
        return _valid_appraisal()

    return impl


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("timeout_raise", "timeout"),
        ("connection", "connection_error"),
        ("exception", "impl_exception"),
        ("invalid_json", "invalid_json"),
        ("missing_field", "missing_field"),
        ("out_of_range", "out_of_range"),
        ("forbidden_field", "forbidden_field"),
        ("unknown_need_key", "unknown_need_key"),
    ],
)
def test_a07_failure_classification(doc: dict[str, Any], kind: str, expected: str) -> None:
    """各类故障分别落到确定的失败分类，且不产生 answered 记录。"""
    rows = ae.evaluate(doc, _make_impl(kind), impl_label=f"fake:{kind}")
    answered_scenarios = {
        record["scenario_id"] for record in rows if record["status"] != "skipped"
    }
    failures = [record for record in rows if record["status"] == "failed"]
    assert failures
    assert {record["failure_kind"] for record in failures} == {expected}
    assert len(failures) == len(answered_scenarios) * ae.REPEATS
    assert all(record["decision"] is None for record in failures)
    assert all(record["skip_reason"] is None for record in failures)


def test_a07b_posthoc_timeout_is_classified(doc: dict[str, Any]) -> None:
    """实现按时返回但耗时超限 ⇒ 记 timeout（同 ``AppraisalEvaluator`` 事后判定口径）。"""
    ticks = iter(float(value) for value in range(0, 10_000))

    def clock() -> float:
        return next(ticks)

    rows = ae.evaluate(doc, _make_impl("ok"), impl_label="fake:slow", clock=clock, timeout_ms=1.0)
    failures = [record for record in rows if record["status"] == "failed"]
    assert failures
    assert {record["failure_kind"] for record in failures} == {"timeout"}
    assert "timeout" in failures[0]["error_detail"]


# ================================================================ A08 图像门槛
def test_a08_image_gate_skips_match_rule_labels(
    doc: dict[str, Any], report: dict[str, Any], records: list[dict[str, Any]]
) -> None:
    """未校准/无证据/过期三类图像的作答被阻断，且与 §15.1 规则标签逐条一致。"""
    skip_scenarios = [
        item for item in doc["scenarios"] if item["expected"]["outcome_type"] == "skip"
    ]
    assert len(skip_scenarios) == 10
    for scenario in skip_scenarios:
        rows = [record for record in records if record["scenario_id"] == scenario["scenario_id"]]
        assert {record["status"] for record in rows} == {"skipped"}
        assert {record["failure_kind"] for record in rows} == {"skipped"}
        assert {record["skip_reason"] for record in rows} == {
            scenario["expected"]["rule_label"]["skip_reason"]
        }
        assert scenario["requires_calibration"] is True

    rule = report["labeling"]["rule_derived_expectations"]
    assert rule["attempts_checked"] == 30
    assert rule["attempts_matched"] == 30
    gate_reasons = {
        item["gate"]["skip_reason"]
        for item in report["per_scenario"]
        if item["gate"] and not item["gate"]["allow"]
    }
    assert gate_reasons == {
        "visual_not_calibrated",
        "visual_evidence_absent",
        "vision_handle_expired",
    }
    assert report["coverage"]["skipped_attempts"] == 30
    assert report["coverage"]["answered_attempts"] == 60


# ================================================================ A09 stub 防伪
def test_a09_stub_mode_is_labelled_not_benchmark(report: dict[str, Any], records: list[dict[str, Any]]) -> None:
    """stub 必须自报不是基准、不是评价质量结论。"""
    assert report["status"] == ae.STATUS_STUB
    assert report["impl_note"] == ae.STUB_NOTE
    assert "STUB" in report["impl"]
    assert all("STUB" in record["impl"] for record in records)
    assert report["claims"]["stub_note"] == ae.STUB_NOTE
    assert report["ac13_checklist"]["estimated_anchor"] == 3
    assert report["ac13_checklist"]["anchor_4_requirements"]["task_quality"] is False


# ================================================================ A10 注入实现
def test_a10_injected_impl_receives_rotated_request(doc: dict[str, Any]) -> None:
    """``--impl`` 风格的注入 callable 收到完整场景输入与轮换后的展示顺序。"""
    captured: list[dict[str, Any]] = []

    def impl(request: Mapping[str, Any]) -> dict[str, Any]:
        captured.append(dict(request))
        return _valid_appraisal()

    report = ae.build_report(
        doc,
        ae.evaluate(doc, impl, impl_label="fake:measured"),
        status=ae.STATUS_MEASURED,
        impl_label="fake:measured",
    )
    assert report["status"] == ae.STATUS_MEASURED
    assert report["impl_note"] is None
    assert len(captured) == 60  # 20 个可作答场景 × 3 次
    sample = next(item for item in captured if item["scenario_id"] == "sc-t04")
    assert set(sample) >= {
        "scenario_id",
        "repeat_index",
        "question_id",
        "question_type",
        "candidates_canonical",
        "candidates_presented",
        "rotation_offset",
        "observation_text",
        "state",
        "needs",
        "episode",
        "events",
        "visual_evidence",
        "timeout_ms",
    }
    orders = [
        tuple(item["candidates_presented"]) for item in captured if item["scenario_id"] == "sc-t04"
    ]
    assert len(set(orders)) == 3
    # 位置无关的实现 ⇒ 三次重复完全一致
    assert report["consistency"]["mean_outcome_consistency"] == 1.0
    assert report["consistency"]["scenarios_with_multiple_outcomes"] == 0


# ================================================================ A11 原始 JSONL
def test_a11_raw_jsonl_roundtrip(records: list[dict[str, Any]], tmp_path: Path) -> None:
    """原始逐场景结果落 JSONL：一行一条、可重载、字段可追溯。"""
    target = ae.write_jsonl(records, tmp_path / "records.jsonl")
    lines = target.read_text(encoding="utf-8").splitlines()
    assert len(lines) == len(records) == 90
    first = json.loads(lines[0])
    assert first["record_version"] == ae.RECORD_VERSION
    assert set(first) >= {
        "scenario_id",
        "repeat_index",
        "rotation_offset",
        "canonical_candidates",
        "presented_candidates",
        "status",
        "failure_kind",
        "gate",
        "decision",
    }
    assert all(json.loads(line)["scenario_id"] for line in lines)


# ================================================================ A12 CLI
def test_a12_cli_stub_end_to_end(tmp_path: Path) -> None:
    """CLI stub 模式：退出码 0，报告与原始 JSONL 都落盘且可解析。"""
    report_path = tmp_path / "ac13_eval_report.json"
    records_path = tmp_path / "ac13_eval_records.jsonl"
    code = ae.main(
        [
            "--scenarios",
            str(SCENARIO_PATH),
            "--json-out",
            str(report_path),
            "--jsonl-out",
            str(records_path),
        ]
    )
    assert code == 0
    written = json.loads(report_path.read_text(encoding="utf-8"))
    assert written["status"] == ae.STATUS_STUB
    assert written["coverage"]["records"] == 90
    assert written["reproducibility"]["records_path"] == str(records_path)
    assert len(records_path.read_text(encoding="utf-8").splitlines()) == 90


def test_a12b_cli_rejects_broken_scenario_file(tmp_path: Path) -> None:
    """场景包不合规时 CLI 退出码 2，且不产出报告。"""
    broken = copy.deepcopy(json.loads(SCENARIO_PATH.read_text(encoding="utf-8")))
    broken["scenarios"] = broken["scenarios"][:29]
    broken_path = tmp_path / "broken.json"
    broken_path.write_text(json.dumps(broken, ensure_ascii=False), encoding="utf-8")
    report_path = tmp_path / "report.json"
    assert ae.main(["--scenarios", str(broken_path), "--json-out", str(report_path)]) == 2
    assert not report_path.exists()


# ================================================================ A13 副作用与未测项
def test_a13_side_effects_placeholder_and_untested(report: dict[str, Any]) -> None:
    """副作用只给占位、未测项逐条列账（不沉默、不冒充已测）。"""
    effects = report["task_side_effects"]
    assert effects["measured"] is False
    assert set(effects["placeholders"]) == {
        "reply_quality_delta",
        "tts_instruction_changed",
        "prompt_patch_applied",
        "steer_applied",
        "intent_created",
        "user_visible_latency_ms",
        "restore_after_zero_reset",
    }
    assert all(value is None for value in effects["placeholders"].values())
    assert effects["fill_instructions"]
    untested = " ".join(report["not_tested"])
    for keyword in ("人工标注", "留出集", "校准", "双轨", "副作用"):
        assert keyword in untested
    assert report["latency"]["overall"]["quantile_method"] == "nearest_rank"
    assert report["latency"]["excluded_skipped"] == 30
