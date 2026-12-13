#!/usr/bin/env python3
"""AC-13 评价与注入效果报告质量：固定 30 场景 × 3 次重复的评估骨架（纯本地，不联网）。

口径来源（只读）
----------------
* ``spec.md`` AC-13（rubric 1-5，阈值 ≥4）：≥30 固定场景、每场景 3 次重复、明确来源与是否
  人工标注、候选顺序轮换、失败分类、原始逐场景结果、任务质量/延迟/副作用、未测项；
  **无人工标注时只报一致性与人工修正，不报 accuracy/precision/recall**。
* ``contracts/design/t6_jev_questions.md`` §6（候选顺序轮换与回映）、§7.1/§7.2（受限输出
  允许/禁止字段）、§7.3（超时/非法/迟到回退）、§14（双轨：在线 choice-token / 离线
  pointer，各自记录 model/head 版本，不互相替代）、§15.1（图像题五条校准门槛 fail-closed）。
* ``server/autonomy/core/affect/evaluator.py``：本工具**只读复用**其受限输出校验
  （``validate_appraisal_output``）与图像题门槛（``image_question_verdict``），不改源码、
  不读写其内部状态。
* ``data/reports/motivation_v2/pointer_training_report.json``：留出集为随机切分且标签全为
  构造标签 → 本工具同样**不**声称泛化能力或准确率。

本工具做什么
------------
1. 读 ``eval_scenarios/affect_scenarios.json``（30 个固定场景：文本/图像/混合）；
2. 每场景重复 3 次，按 ``offset = (rotation_offset + attempt_index) mod K`` 轮换候选展示
   顺序（§6.1/§6.2，禁用随机洗牌），结果回映到规范顺序；
3. 调用**注入的**评价 callable（缺省 STUB），逐次记录原始结果、失败分类与延迟；
4. 汇总：场景级一致率、失败分类计数、延迟分位（nearest_rank）、候选×位置直方图、
   任务副作用占位、未测项、AC-13 rubric 自评（1-5，标注为自评、非 GN-004 结论）；
5. 原始逐次结果写 JSONL，汇总写 JSON。

三条不可越界
------------
* **不联网**：本工具不发起任何网络请求，也不 import 模型/HTTP 客户端；真实模型调用由
  ``--impl`` 注入的 callable 自行负责。
* **不伪造**：未给 ``--impl`` 时 ``status=stub_not_benchmark``（与
  ``contracts/bench/bench_policy.py`` 同风格防伪），stub 数值不得作为 AC-13/AC-12 证据。
* **不报准确率**：无人工标注 → 只报一致率/失败分类/延迟，并显式列 ``withheld_metrics``；
  报告内任何键都不会叫 ``accuracy/precision/recall/f1``（运行期由
  :func:`find_forbidden_metric_keys` 自检，命中即拒绝出报告）。

接入真实实现
------------
``python tools/affect_eval.py --impl <module>:<function>``

被测函数签名 ``func(request: dict) -> Mapping | str | bytes``（受限评价 JSON 或其 JSON
文本）。``request`` 的键见 :func:`build_request`：``question_id / question_type /
candidates_canonical / candidates_presented / rotation_offset / observation_text /
state / needs / episode / events / visual_evidence / requires_calibration / timeout_ms``。
实现返回非法结构即按 §7.3 记为失败分类（``invalid_json`` / ``missing_field`` /
``out_of_range`` / ``forbidden_field`` / ``unknown_need_key`` …）。

真实接法示例：adapter 内把 ``request`` 转成 ``AppraisalRequest``，交给
``AppraisalEvaluator(call_evaluator=<35B 调用>)``，把模型原始受限 JSON 字符串原样返回；
本工具负责重复、轮换、分类与统计，不替实现做任何降级。

已知边界（未闭合，报告内同样登账）
----------------------------------
* 图像题：T10a 视觉校准未达标（spec AC-12 2026-12-12 实测备注），场景里的
  ``fixture:`` 注册表版本只用于走通门槛分支，**不代表真实校准合格**。
* 任务质量与注入副作用：本轮只给占位（``task_side_effects.measured=false``）。
* 无人工标注、无独立留出集、无置信区间、无概率校准（ECE）、无视觉/状态消融 →
  AC-13 的 5 分档不可达；4 分档还缺任务质量与副作用的实测，故自评为 3。

退出码：0=stub 或 measured 正常产出；2=场景包/实现加载失败。
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import math
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

MODULE_ROOT = Path(os.path.dirname(os.path.abspath(__file__))).parent
if str(MODULE_ROOT) not in sys.path:  # 允许 ``python tools/affect_eval.py`` 直跑时 import server.*
    sys.path.insert(0, str(MODULE_ROOT))
DEFAULT_SCENARIOS = MODULE_ROOT / "eval_scenarios" / "affect_scenarios.json"
DEFAULT_REPORT = MODULE_ROOT / "data" / "reports" / "motivation_v2" / "ac13_eval_report.json"
DEFAULT_RECORDS_NAME = "ac13_eval_records.jsonl"

RECORD_VERSION = "ac13-eval.v1"
REPORT_VERSION = "ac13-eval-report.v1"
REPEATS = 3
#: 固定评估时钟：门槛判定与证据有效期都以此为基准，保证报告可复现（不读 wall clock）。
DEFAULT_NOW = "2026-12-12T00:00:00Z"
APPRAISAL_TIMEOUT_MS_DEFAULT = 1200.0
PROBABILITY_SUM_TOLERANCE = 1e-5

STATUS_STUB = "stub_not_benchmark"
STATUS_MEASURED = "measured"
STATUS_ERROR = "impl_error"

STUB_LABEL = "STUB::synthetic_appraisal（合成受限评价，非真实模型输出）"
STUB_NOTE = (
    "本次执行的评价是显式标注的合成 STUB（按展示位置加权构造，非真实评价器）：只用于证明"
    "场景装载、候选轮换、失败分类与统计链路可运行；其结果不是 AC-13 证据，也不得当作评价"
    "质量结论。"
)

MODALITIES: tuple[str, ...] = ("text", "image", "mixed")
TRACKS: tuple[str, ...] = ("both", "offline_pointer")
QUESTION_TYPES: tuple[str, ...] = ("choice", "noul", "score")
#: 每类题的候选数（与 ``t6_question_bank.json`` 一致：choice K=4 / noul K=2 / score K=5）。
EXPECTED_K: Mapping[str, int] = {"choice": 4, "noul": 2, "score": 5}
OUTCOME_TYPES: tuple[str, ...] = ("restricted_appraisal", "skip")

#: §7.1 受限评价必填字段（与 ``evaluator.REQUIRED_FIELDS`` 同口径，本地保留判定副本）。
REQUIRED_APPRAISAL_FIELDS: tuple[str, ...] = (
    "need_relevance",
    "goal_state",
    "valence",
    "arousal",
    "control",
    "certainty",
    "confidence",
    "reason",
)
#: 参与「决策签名」的字段（用于同场景 3 次重复的一致率）。
DECISION_FIELDS: tuple[str, ...] = ("goal_state", "valence", "arousal", "control", "certainty", "confidence")

#: 失败分类（前三项为正常终态，其余为故障；超时/连接错误口径同 ``evaluator.FAULT_KINDS``）。
FAILURE_KINDS: tuple[str, ...] = (
    "valid",
    "skipped",
    "timeout",
    "connection_error",
    "invalid_json",
    "out_of_range",
    "schema_mismatch",
    "forbidden_field",
    "missing_field",
    "unknown_need_key",
    "empty_need_relevance",
    "impl_exception",
    "gate_unavailable",
    "unclassified",
)

#: 禁止出现在报告里的指标键名（无人工标注时只报一致性，不报精度）。
FORBIDDEN_METRIC_KEYS: frozenset[str] = frozenset(
    {"accuracy", "precision", "recall", "f1", "f1_score", "auc"}
)

_STARTED = time.perf_counter()
_UNSET = object()
_EVALUATOR: Any = _UNSET


class ScenarioError(Exception):
    """场景包不符合 AC-13 夹具口径（fail-closed：一条都不跑）。"""

    def __init__(self, message: str, issues: Sequence[str] = ()) -> None:
        """记录可读原因与逐条问题清单。"""
        super().__init__(message)
        self.message = message
        self.issues = list(issues)


class EvalError(Exception):
    """评估流程自身的契约违约（如报告里出现禁止指标键）。"""


# ====================================================================== 基础工具
def _log(level: str, message: str) -> None:
    """机器可读 JSON 走 stdout，日志走 stderr（与 bench 同风格）。"""
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    elapsed = (time.perf_counter() - _STARTED) * 1000.0
    print(f"[{stamp}] [{level}] {message} ({elapsed:.1f}ms)", file=sys.stderr)


def canonical_json(value: Any) -> str:
    """规范 JSON 串（排序键、无多余空格），用于哈希与签名。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256(value: Any) -> str:
    """对规范 JSON 串取 sha256（对象或字符串皆可）。"""
    text = value if isinstance(value, str) else canonical_json(value)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _iso(moment: datetime) -> str:
    """UTC 毫秒定宽 RFC3339 串（与 ``models.normalize_timestamp`` 同格式）。"""
    utc = moment.astimezone(timezone.utc)
    return utc.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc.microsecond // 1000:03d}Z"


def parse_now(text: str) -> datetime:
    """解析评估时钟（``Z`` 结尾的 RFC3339），保证同一 ``--now`` 复现同一门槛判定。"""
    if not isinstance(text, str) or not text.strip():
        raise EvalError("--now 必须是非空 RFC3339 字符串")
    raw = text.strip()
    parsed = datetime.fromisoformat(raw[:-1] + "+00:00" if raw.endswith("Z") else raw)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def nearest_rank(samples: Sequence[float], pct: float) -> float:
    """nearest_rank 分位数：升序后取第 ceil(pct/100*n) 个样本（1 基），不做插值。

    Args:
        samples: 非空样本序列（同单位）。
        pct: 百分位，取值 [0, 100]。

    Returns:
        该百分位对应的原始样本值。
    """
    if not samples:
        raise ValueError("samples must not be empty")
    if not 0.0 <= pct <= 100.0:
        raise ValueError(f"pct out of range: {pct}")
    ordered = sorted(samples)
    if pct <= 0.0:
        return ordered[0]
    if pct >= 100.0:
        return ordered[-1]
    rank = math.ceil(pct / 100.0 * len(ordered))
    return ordered[min(max(rank - 1, 0), len(ordered) - 1)]


def summarize_latency(samples: Sequence[float]) -> dict[str, Any] | None:
    """对一组毫秒样本给出分布摘要；无样本时返回 ``None``（不编造 0）。"""
    if not samples:
        return None
    return {
        "count": len(samples),
        "unit": "ms",
        "quantile_method": "nearest_rank",
        "min_ms": round(min(samples), 4),
        "p50_ms": round(nearest_rank(samples, 50), 4),
        "p90_ms": round(nearest_rank(samples, 90), 4),
        "p95_ms": round(nearest_rank(samples, 95), 4),
        "p99_ms": round(nearest_rank(samples, 99), 4),
        "max_ms": round(max(samples), 4),
        "mean_ms": round(sum(samples) / len(samples), 4),
    }


def find_forbidden_metric_keys(node: Any, path: str = "") -> list[str]:
    """递归找出报告里出现的禁止指标键（``accuracy/precision/recall/f1/auc``）。

    Args:
        node: 待扫描的报告节点（dict/list/标量）。
        path: 当前路径（仅用于定位，调用方一般不用传）。

    Returns:
        命中路径列表；空列表表示没有把概率当准确率。
    """
    hits: list[str] = []
    if isinstance(node, Mapping):
        for key, value in node.items():
            child = f"{path}.{key}" if path else str(key)
            if str(key).strip().lower() in FORBIDDEN_METRIC_KEYS:
                hits.append(child)
            hits.extend(find_forbidden_metric_keys(value, child))
    elif isinstance(node, (list, tuple)):
        for index, item in enumerate(node):
            hits.extend(find_forbidden_metric_keys(item, f"{path}[{index}]"))
    return hits


# ====================================================================== 只读复用
def evaluator_module() -> Any:
    """惰性只读加载 ``server.autonomy.core.affect.evaluator``；不可用时返回 ``None``。"""
    global _EVALUATOR
    if _EVALUATOR is not _UNSET:
        return _EVALUATOR
    try:
        from server.autonomy.core.affect import evaluator as module  # noqa: PLC0415 - 惰性避免强依赖
    except Exception as exc:  # noqa: BLE001 - 只对"能否复用校验"负责，不掩盖失败
        _log("WARN", f"无法加载 evaluator（受限输出校验/视觉门槛将退化为未校验）: {exc}")
        module = None
    _EVALUATOR = module
    return module


# ====================================================================== 场景装载
def load_scenarios(path: Path) -> dict[str, Any]:
    """读取场景包并校验；不合法即抛 ``ScenarioError``（一条都不跑）。"""
    with path.open("r", encoding="utf-8") as handle:
        doc = json.load(handle)
    validate_scenarios(doc)
    return doc


def validate_scenarios(doc: Mapping[str, Any]) -> dict[str, Any]:
    """校验场景包结构与 AC-13 夹具口径，返回覆盖统计。

    Args:
        doc: 场景包文档。

    Returns:
        覆盖统计（场景数、模态/题型分布、需校准数、预期 skip 数等）。

    Raises:
        ScenarioError: 任一硬性口径不满足（数量、结构、K、期望类型、规则标签缺失等）。
    """
    issues: list[str] = []
    for key in ("scenario_version", "bank_version", "bank_revision", "repeats", "scenarios", "not_tested"):
        if key not in doc:
            issues.append(f"缺少顶层字段 {key}")
    scenarios = doc.get("scenarios") or []
    if not isinstance(scenarios, list):
        raise ScenarioError("scenarios 必须是数组", ["scenarios 不是数组"])
    if len(scenarios) != 30:
        issues.append(f"场景数必须为 30（AC-13 4 分档下限），实际 {len(scenarios)}")
    if doc.get("repeats") != REPEATS:
        issues.append(f"repeats 必须为 {REPEATS}，实际 {doc.get('repeats')!r}")

    seen_ids: set[str] = set()
    candidates_by_question: dict[str, list[str]] = {}
    by_modality: dict[str, int] = {name: 0 for name in MODALITIES}
    by_type: dict[str, int] = {name: 0 for name in QUESTION_TYPES}
    by_track: dict[str, int] = {name: 0 for name in TRACKS}
    expected_skip = 0
    requires_calibration = 0

    for index, scenario in enumerate(scenarios):
        where = f"scenarios[{index}]"
        if not isinstance(scenario, Mapping):
            issues.append(f"{where} 必须是对象")
            continue
        sid = str(scenario.get("scenario_id") or "")
        if not sid:
            issues.append(f"{where} 缺少 scenario_id")
        elif sid in seen_ids:
            issues.append(f"{where} scenario_id 重复：{sid}")
        seen_ids.add(sid)
        where = f"scenario[{sid or index}]"

        modality = scenario.get("modality")
        if modality not in MODALITIES:
            issues.append(f"{where} modality 非法：{modality!r}")
        else:
            by_modality[modality] += 1
        track = scenario.get("execution_track")
        if track not in TRACKS:
            issues.append(f"{where} execution_track 非法：{track!r}")
        else:
            by_track[track] += 1

        question_type = scenario.get("question_type")
        if question_type not in QUESTION_TYPES:
            issues.append(f"{where} question_type 非法：{question_type!r}")
        else:
            by_type[question_type] += 1

        question_id = str(scenario.get("question_id") or "")
        if not question_id:
            issues.append(f"{where} 缺少 question_id")

        candidates = scenario.get("candidates")
        if not isinstance(candidates, list) or not all(isinstance(item, str) and item for item in candidates):
            issues.append(f"{where} candidates 必须是非空字符串数组")
            candidates = []
        else:
            if len({item for item in candidates}) != len(candidates):
                issues.append(f"{where} candidates 存在重复短语")
            if question_type in EXPECTED_K and len(candidates) != EXPECTED_K[question_type]:
                issues.append(
                    f"{where} {question_type} 的候选数应为 {EXPECTED_K[question_type]}，实际 {len(candidates)}"
                )
            if question_id:
                previous = candidates_by_question.setdefault(question_id, list(candidates))
                if previous != list(candidates):
                    issues.append(f"{where} 与同题号的候选短语不一致（question_id={question_id}）")

        offset = scenario.get("rotation_offset")
        if not isinstance(offset, int) or isinstance(offset, bool):
            issues.append(f"{where} rotation_offset 必须是整数")
        elif candidates and not 0 <= offset < len(candidates):
            issues.append(f"{where} rotation_offset 必须在 [0, K) 内")

        requires = scenario.get("requires_calibration")
        if not isinstance(requires, bool):
            issues.append(f"{where} requires_calibration 必须是布尔值")
        elif requires:
            requires_calibration += 1

        payload = scenario.get("input")
        if not isinstance(payload, Mapping):
            issues.append(f"{where} input 必须是对象")
        else:
            for key in ("state", "needs", "episode", "events"):
                if key not in payload:
                    issues.append(f"{where} input 缺少 {key}")
            if not isinstance(payload.get("events"), list) or not payload.get("events"):
                issues.append(f"{where} input.events 必须是非空数组")
        if not isinstance(scenario.get("observation_text"), str):
            issues.append(f"{where} observation_text 必须是字符串")
        if "visual" not in scenario:
            issues.append(f"{where} 缺少 visual（无图写 null）")

        expected = scenario.get("expected")
        if not isinstance(expected, Mapping):
            issues.append(f"{where} expected 必须是对象")
            continue
        outcome = expected.get("outcome_type")
        if outcome not in OUTCOME_TYPES:
            issues.append(f"{where} expected.outcome_type 非法：{outcome!r}")
        if not isinstance(expected.get("shape_expectation"), str) or not expected.get("shape_expectation"):
            issues.append(f"{where} expected.shape_expectation 必须是非空字符串")
        if expected.get("ground_truth") is not False:
            issues.append(f"{where} expected.ground_truth 必须为 false（本轮无人工标注）")
        label_source = expected.get("label_source")
        rule_label = expected.get("rule_label")
        if outcome == "skip":
            expected_skip += 1
            if not isinstance(rule_label, Mapping) or not rule_label.get("skip_reason"):
                issues.append(f"{where} skip 场景必须给出 expected.rule_label.skip_reason（规则依据）")
            if not isinstance(label_source, str) or not label_source.startswith("rule:"):
                issues.append(f"{where} skip 场景的 label_source 必须是以 rule: 开头的规则依据")
        else:
            if rule_label is not None or label_source is not None:
                issues.append(f"{where} 非 skip 场景不得写 rule_label/label_source（本轮无「正确答案」）")
        if outcome == "skip" and not requires:
            issues.append(f"{where} skip 只能来自需校准的图像题（requires_calibration=false 时不得预期 skip）")

    if not issues:
        for name, count in by_modality.items():
            if count < 1:
                issues.append(f"模态 {name} 至少 1 个场景（文本/图像/混合都要覆盖）")
        for name, count in by_type.items():
            if count < 1:
                issues.append(f"题型 {name} 至少 1 个场景")
        if not isinstance(doc.get("not_tested"), list) or not doc.get("not_tested"):
            issues.append("not_tested 必须是非空数组（未测项不可沉默）")

    if issues:
        raise ScenarioError(f"场景包校验失败（{len(issues)} 项）", issues)

    return {
        "scenarios": len(scenarios),
        "by_modality": dict(by_modality),
        "by_question_type": dict(by_type),
        "by_execution_track": dict(by_track),
        "requires_calibration": requires_calibration,
        "expected_skip_scenarios": expected_skip,
        "expected_answered_scenarios": len(scenarios) - expected_skip,
        "unique_question_ids": len({str(item.get("question_id")) for item in scenarios}),
        "planned_attempts": len(scenarios) * REPEATS,
    }


# ====================================================================== 轮换
def rotation_offset(base_offset: int, attempt_index: int, k: int) -> int:
    """计算本次执行的展示偏移：``(base + attempt) mod K``（§6.2 首选口径的固定基变体）。"""
    if k <= 0:
        raise EvalError("k 必须为正数")
    return (int(base_offset) + int(attempt_index)) % k


def present_candidates(canonical: Sequence[str], offset: int) -> list[str]:
    """规范顺序 → 展示顺序：``presented[i] = canonical[(i + offset) mod K]``。"""
    k = len(canonical)
    return [canonical[(index + offset) % k] for index in range(k)]


def to_canonical(values: Sequence[Any], offset: int) -> list[Any]:
    """展示顺序 → 规范顺序：``canonical[j] = presented[(j - offset) mod K]``。"""
    k = len(values)
    canonical: list[Any] = [None] * k
    for index, value in enumerate(values):
        canonical[(index + offset) % k] = value
    return canonical


# ====================================================================== 视觉门槛
def visual_evidence_for(scenario: Mapping[str, Any], now: datetime) -> dict[str, Any] | None:
    """由场景的 ``visual`` 声明构造只读视觉证据快照（确定性、相对 ``now``）。

    Args:
        scenario: 单个场景。
        now: 评估时钟（证据 ``issued_at``/``expires_at`` 以此为基准）。

    Returns:
        证据字典；``visual.present=false`` 或缺失时返回 ``None``（= 无证据，不是中性）。
    """
    visual = scenario.get("visual") or {}
    if not isinstance(visual, Mapping) or not visual.get("present"):
        return None
    sid = str(scenario.get("scenario_id"))
    expires_in = float(visual.get("expires_in_s", 45))
    return {
        "vision_handle": f"vh-{sid}",
        "issued_at": _iso(now - timedelta(seconds=60)),
        "expires_at": _iso(now + timedelta(seconds=expires_in)),
        "content_sha256": f"sha256:img-{sid}",
        "visual_status": str(visual.get("visual_status", "missing")),
        "calibration_passed": bool(visual.get("calibration_passed", False)),
        "calibration_registry_version": visual.get("registry_version"),
        "evaluation_set_version": visual.get("eval_set_version"),
    }


def gate_verdict(scenario: Mapping[str, Any], now: datetime) -> tuple[bool, str | None, str]:
    """图像题校准门槛（§15.1 五条 + 视觉可用前置，fail-closed）。

    Args:
        scenario: 单个场景。
        now: 评估时钟。

    Returns:
        ``(allow, skip_reason, backend)``；``backend`` 标明是复用真实门槛还是降级为未校验。
    """
    if not scenario.get("requires_calibration"):
        return True, None, "not_required"
    module = evaluator_module()
    if module is None:
        return False, "gate_unavailable", "unavailable"
    visual = scenario.get("visual") or {}
    evidence = visual_evidence_for(scenario, now)
    sha = evidence["content_sha256"] if evidence else None
    ctx = module.VisualGateContext(
        visual_evidence=evidence,
        request_image_sha256=(sha if visual.get("hash_matches", True) else "sha256:mismatch"),
        vision_encode_calls=int(visual.get("vision_encode_calls", 1)),
        trusted_registry_versions=tuple(visual.get("trusted_registry_versions") or ()),
        registry_eval_set_version=visual.get("eval_set_version"),
        visual_zero_epoch_at=None,
        fixture_environment=bool(visual.get("fixture_environment", False)),
    )
    allow, reason = module.image_question_verdict(requires_calibration=True, ctx=ctx, now=now)
    return bool(allow), reason, "server.autonomy.core.affect.evaluator"


# ====================================================================== 请求与分类
def build_request(
    scenario: Mapping[str, Any],
    *,
    repeat_index: int,
    now: datetime,
    timeout_ms: float = APPRAISAL_TIMEOUT_MS_DEFAULT,
) -> dict[str, Any]:
    """构造交给注入 callable 的请求（纯字典、可 JSON 序列化、不含图像字节）。"""
    canonical = list(scenario["candidates"])
    offset = rotation_offset(int(scenario["rotation_offset"]), repeat_index, len(canonical))
    payload = dict(scenario["input"])
    return {
        "scenario_id": scenario["scenario_id"],
        "repeat_index": int(repeat_index),
        "attempt_index": int(repeat_index),
        "question_id": scenario["question_id"],
        "question_type": scenario["question_type"],
        "execution_track": scenario["execution_track"],
        "modality": scenario["modality"],
        "candidates_canonical": canonical,
        "candidates_presented": present_candidates(canonical, offset),
        "rotation_offset": offset,
        "observation_text": scenario["observation_text"],
        "state": dict(payload.get("state") or {}),
        "needs": dict(payload.get("needs") or {}),
        "episode": dict(payload.get("episode") or {}),
        "events": list(payload.get("events") or []),
        "requires_calibration": bool(scenario.get("requires_calibration")),
        "visual_evidence": visual_evidence_for(scenario, now),
        "timeout_ms": float(timeout_ms),
        "issued_at": _iso(now),
    }


def classify_output(raw: Any) -> tuple[dict[str, Any] | None, str, str]:
    """按 §7.1/§7.2 判定输出并归类故障；返回 ``(规范化评价|None, 失败分类, 校验后端)``。"""
    module = evaluator_module()
    if module is not None:
        try:
            return module.validate_appraisal_output(raw), "valid", "server.autonomy.core.affect.evaluator"
        except module.AppraisalOutputError as exc:
            return None, str(exc.kind), "server.autonomy.core.affect.evaluator"
        except Exception:  # noqa: BLE001 - 任何异常都只影响本条记录的归类
            return None, "schema_mismatch", "server.autonomy.core.affect.evaluator"

    # 降级：没有 evaluator 时只做最小结构判定，并明确标注「未校验」
    payload = raw
    if isinstance(payload, (bytes, bytearray)):
        try:
            payload = payload.decode("utf-8")
        except UnicodeDecodeError:
            return None, "invalid_json", "unavailable"
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError:
            return None, "invalid_json", "unavailable"
    if not isinstance(payload, Mapping):
        return None, "invalid_json", "unavailable"
    missing = [key for key in REQUIRED_APPRAISAL_FIELDS if key not in payload]
    if missing:
        return None, "missing_field", "unavailable"
    return dict(payload), "unclassified", "unavailable"


def decision_signature(appraisal: Mapping[str, Any]) -> dict[str, Any]:
    """把一次受限评价压成可比对的决策签名（用于同场景 3 次重复的一致率）。"""
    need_relevance = dict(appraisal.get("need_relevance") or {})
    top_need = None
    if need_relevance:
        top_need = sorted(
            need_relevance.items(), key=lambda pair: (-float(pair[1]), str(pair[0]))
        )[0][0]
    signature: dict[str, Any] = {"goal_state": str(appraisal.get("goal_state"))}
    for field in DECISION_FIELDS[1:]:
        signature[field] = round(float(appraisal[field]), 3)
    signature["need_top"] = top_need
    signature["need_keys"] = sorted(str(key) for key in need_relevance)
    return signature


# ====================================================================== 被测实现
def stub_appraisal(request: Mapping[str, Any]) -> dict[str, Any]:
    """STUB：显式合成的受限评价（按展示位置加权，模拟位置偏差），非真实模型输出。

    Args:
        request: :func:`build_request` 构造的请求。本实现**故意**把展示顺序第一位当作
            「首选候选」并据此生成效价（即模拟位置偏差），使候选轮换的效果可在报告里
            被观察到；真实评价器不应有这种行为（一致率才是要看的指标）。

    Returns:
        满足 §7.1 的受限评价字典（值由确定性哈希/位置派生，不对应任何真实语义）。
    """
    presented = list(request["candidates_presented"])
    canonical = list(request["candidates_canonical"])
    k = len(presented)
    anchor = presented[0] if presented else None
    anchor_index = canonical.index(anchor) if anchor in canonical else 0
    seed = _sha256(request["scenario_id"])[:8]
    base = int(seed, 16) % 7
    valence = round(-0.8 + 1.6 * (anchor_index / max(k - 1, 1)), 4)
    return {
        "need_relevance": {"curiosity": round(min(1.0, 0.35 + 0.08 * anchor_index), 4)},
        "goal_state": "facilitated" if valence > 0 else ("obstructed" if valence < 0 else "neutral"),
        "goal_target": "STUB 合成目标（非真实语义）",
        "valence": valence,
        "arousal": round(min(1.0, 0.2 + 0.1 * (base % 5)), 4),
        "control": round(min(1.0, 0.3 + 0.05 * (base % 7)), 4),
        "certainty": round(min(1.0, 0.25 + 0.05 * (anchor_index % 5)), 4),
        "confidence": round(min(1.0, 0.4 + 0.05 * (base % 5)), 4),
        "reason": "STUB：按展示位置（含位置偏差）构造，无真实语义依据",
    }


def resolve_impl(spec: str) -> Callable[[Mapping[str, Any]], Any]:
    """按 ``module:function`` 解析被测实现；不允许空实现或非可调用对象。"""
    if ":" not in spec:
        raise EvalError(f"--impl 需为 module:function，实际收到 {spec!r}")
    module_name, func_name = spec.split(":", 1)
    if not module_name or not func_name:
        raise EvalError(f"--impl 需为 module:function，实际收到 {spec!r}")
    cwd = str(Path.cwd())
    if cwd not in sys.path:
        sys.path.insert(0, cwd)
    module = importlib.import_module(module_name)
    func = getattr(module, func_name, None)
    if not callable(func):
        raise TypeError(f"{spec} 不是可调用对象")
    return func


def _is_builtin_stub(func: Any) -> bool:
    """判断解析到的实现是否就是本文件的内置 STUB（用于防伪，不当成真实实现）。

    兼容两种加载形态：脚本直跑时 ``__module__ == "__main__"``，被 import 时为
    ``tools.affect_eval``。
    """
    module = str(getattr(func, "__module__", "") or "")
    name = str(getattr(func, "__name__", "") or "")
    if name != "stub_appraisal":
        return False
    return module.endswith("affect_eval") or (module == "__main__" and __name__ == "__main__")


# ====================================================================== 执行
def evaluate(
    doc: Mapping[str, Any],
    call: Callable[[Mapping[str, Any]], Any],
    *,
    impl_label: str,
    repeats: int | None = None,
    now: datetime | None = None,
    timeout_ms: float = APPRAISAL_TIMEOUT_MS_DEFAULT,
    clock: Callable[[], float] = time.perf_counter,
) -> list[dict[str, Any]]:
    """逐场景逐次执行评估，返回原始逐次记录（一行一条，可直接写 JSONL）。

    Args:
        doc: 已校验的场景包。
        call: 注入的评价 callable（stub 或 ``--impl`` 解析结果）。
        impl_label: 被测实现标签（写进每条记录，便于防伪）。
        repeats: 重复次数（默认取场景包 ``repeats``，必须为 3）。
        now: 评估时钟（默认取场景包固定时钟）。
        timeout_ms: 单次允许耗时；超出即记 ``timeout``（同 ``AppraisalEvaluator`` 口径）。
        clock: 计时器（测试可注入以消除抖动）。

    Returns:
        记录列表；``repeats * len(scenarios)`` 条。
    """
    repeat_total = int(repeats if repeats is not None else doc["repeats"])
    moment = now or parse_now(DEFAULT_NOW)
    records: list[dict[str, Any]] = []

    for scenario in doc["scenarios"]:
        allow, skip_reason, gate_backend = gate_verdict(scenario, moment)
        expected = scenario["expected"]
        for repeat_index in range(repeat_total):
            request = build_request(
                scenario, repeat_index=repeat_index, now=moment, timeout_ms=timeout_ms
            )
            record: dict[str, Any] = {
                "record_version": RECORD_VERSION,
                "scenario_id": scenario["scenario_id"],
                "repeat_index": repeat_index,
                "attempt_index": repeat_index,
                "question_id": scenario["question_id"],
                "question_type": scenario["question_type"],
                "execution_track": scenario["execution_track"],
                "modality": scenario["modality"],
                "requires_calibration": bool(scenario.get("requires_calibration")),
                "rotation_offset": request["rotation_offset"],
                "canonical_candidates": request["candidates_canonical"],
                "presented_candidates": request["candidates_presented"],
                "gate": {"allow": allow, "skip_reason": skip_reason, "backend": gate_backend},
                "impl": impl_label,
                "issued_at": _iso(moment),
            }

            if not allow:
                record.update(
                    {
                        "status": "skipped",
                        "failure_kind": "skipped",
                        "skip_reason": skip_reason,
                        "elapsed_ms": None,
                        "decision": None,
                        "signature": None,
                        "error_detail": None,
                        "validation_backend": None,
                    }
                )
                record["rule_label"] = _rule_label(scenario, expected, observed=skip_reason)
                records.append(record)
                continue

            started = clock()
            raw: Any = None
            failure: str | None = None
            detail: str | None = None
            try:
                raw = call(dict(request))
            except TimeoutError as exc:
                failure, detail = "timeout", f"{type(exc).__name__}: {exc}"
            except (ConnectionError, OSError) as exc:
                failure, detail = "connection_error", f"{type(exc).__name__}: {exc}"
            except Exception as exc:  # noqa: BLE001 - 注入实现异常只记分类，不上抛
                failure, detail = "impl_exception", f"{type(exc).__name__}: {exc}"
            elapsed_ms = max(0.0, (clock() - started) * 1000.0)

            if failure is not None:
                record.update(
                    {
                        "status": "failed",
                        "failure_kind": failure,
                        "skip_reason": None,
                        "elapsed_ms": round(elapsed_ms, 4),
                        "decision": None,
                        "signature": None,
                        "error_detail": detail,
                        "validation_backend": "not_attempted",
                    }
                )
                records.append(record)
                continue

            appraisal, kind, backend = classify_output(raw)
            if elapsed_ms > timeout_ms and kind == "valid":
                record.update(
                    {
                        "status": "failed",
                        "failure_kind": "timeout",
                        "skip_reason": None,
                        "elapsed_ms": round(elapsed_ms, 4),
                        "decision": None,
                        "signature": None,
                        "error_detail": f"elapsed {elapsed_ms:.3f}ms > timeout {timeout_ms}ms",
                        "validation_backend": backend,
                    }
                )
                records.append(record)
                continue

            if appraisal is None:
                record.update(
                    {
                        "status": "failed",
                        "failure_kind": kind,
                        "skip_reason": None,
                        "elapsed_ms": round(elapsed_ms, 4),
                        "decision": None,
                        "signature": None,
                        "error_detail": _preview(raw),
                        "validation_backend": backend,
                    }
                )
                records.append(record)
                continue

            decision = decision_signature(appraisal)
            record.update(
                {
                    "status": "answered",
                    "failure_kind": kind,
                    "skip_reason": None,
                    "elapsed_ms": round(elapsed_ms, 4),
                    "decision": decision,
                    "signature": _sha256(decision)[:16],
                    "confidence": round(float(appraisal["confidence"]), 6),
                    "error_detail": None,
                    "validation_backend": backend,
                }
            )
            record["rule_label"] = _rule_label(scenario, expected, observed=None)
            records.append(record)

    return records


def _rule_label(
    scenario: Mapping[str, Any], expected: Mapping[str, Any], *, observed: str | None
) -> dict[str, Any] | None:
    """核对规则依据（仅视觉门槛 skip_reason 有规则真值），返回规则一致性条目。"""
    rule = expected.get("rule_label")
    if not isinstance(rule, Mapping):
        return None
    want = rule.get("skip_reason")
    return {
        "source": expected.get("label_source"),
        "expected": want,
        "observed": observed,
        "match": (observed == want) if want else None,
    }


def _preview(raw: Any, limit: int = 200) -> str:
    """把非法输出截断成可审计预览（不落整段原文）。"""
    try:
        text = raw if isinstance(raw, str) else canonical_json(raw)
    except (TypeError, ValueError):
        text = repr(raw)
    return text[:limit]


# ====================================================================== 汇总
def build_report(
    doc: Mapping[str, Any],
    records: Sequence[Mapping[str, Any]],
    *,
    status: str,
    impl_label: str,
    scenarios_path: Path | str | None = None,
) -> dict[str, Any]:
    """把原始记录汇总成 AC-13 报告（含标注口径、覆盖、失败分类、延迟、轮换、未测项）。"""
    coverage_stats = validate_scenarios(doc)
    per_scenario: list[dict[str, Any]] = []
    failure_counts: dict[str, int] = {kind: 0 for kind in FAILURE_KINDS}
    failure_by_modality: dict[str, dict[str, int]] = {}
    rotation_offsets: dict[str, list[int]] = {}
    position_counts: dict[str, dict[str, dict[str, int]]] = {}
    rule_checked = 0
    rule_matched = 0
    all_latency: list[float] = []
    latency_by_modality: dict[str, list[float]] = {}

    by_scenario: dict[str, list[Mapping[str, Any]]] = {}
    for record in records:
        by_scenario.setdefault(str(record["scenario_id"]), []).append(record)
        kind = str(record["failure_kind"])
        failure_counts[kind] = failure_counts.get(kind, 0) + 1
        modality = str(record["modality"])
        bucket = failure_by_modality.setdefault(modality, {})
        bucket[kind] = bucket.get(kind, 0) + 1
        elapsed = record.get("elapsed_ms")
        if isinstance(elapsed, (int, float)):
            all_latency.append(float(elapsed))
            latency_by_modality.setdefault(modality, []).append(float(elapsed))
        k = len(record["canonical_candidates"])
        matrix = position_counts.setdefault(f"K={k}", {})
        row = matrix.setdefault(str(record["rotation_offset"]), {})
        for position, phrase in enumerate(record["presented_candidates"]):
            canonical_index = (position + int(record["rotation_offset"])) % k
            cell = row.setdefault(str(canonical_index), {})
            cell[str(position)] = cell.get(str(position), 0) + 1
        rule = record.get("rule_label")
        if isinstance(rule, Mapping) and rule.get("match") is not None:
            rule_checked += 1
            rule_matched += 1 if rule.get("match") else 0

    for scenario in doc["scenarios"]:
        sid = scenario["scenario_id"]
        rows = sorted(by_scenario.get(sid, []), key=lambda item: int(item["repeat_index"]))
        attempts = len(rows)
        answered = [row for row in rows if row["status"] == "answered"]
        skipped = [row for row in rows if row["status"] == "skipped"]
        failed = [row for row in rows if row["status"] == "failed"]
        signatures = [str(row["signature"]) for row in answered if row.get("signature")]
        consistency = None
        if answered:
            consistency = round(_modal_share(signatures), 4) if signatures else None
        offsets = [int(row["rotation_offset"]) for row in rows]
        rotation_offsets[sid] = offsets
        scenario_latency = [
            float(row["elapsed_ms"]) for row in rows if isinstance(row.get("elapsed_ms"), (int, float))
        ]
        per_scenario.append(
            {
                "scenario_id": sid,
                "modality": scenario["modality"],
                "question_id": scenario["question_id"],
                "question_type": scenario["question_type"],
                "execution_track": scenario["execution_track"],
                "requires_calibration": bool(scenario["requires_calibration"]),
                "expected_outcome_type": scenario["expected"]["outcome_type"],
                "attempts": attempts,
                "statuses": {
                    "answered": len(answered),
                    "skipped": len(skipped),
                    "failed": len(failed),
                },
                "failure_kinds": _count_kinds(rows),
                "gate": rows[0]["gate"] if rows else None,
                "offsets": offsets,
                "presented_orders": [row["presented_candidates"] for row in rows],
                "outcome_consistency": consistency,
                "distinct_signatures": len(set(signatures)),
                "rule_label": next(
                    (row["rule_label"] for row in rows if row.get("rule_label")), None
                ),
                "latency_ms": summarize_latency(scenario_latency),
            }
        )

    single_offset = sum(1 for values in rotation_offsets.values() if len(set(values)) == 1)
    report: dict[str, Any] = {
        "report_version": REPORT_VERSION,
        "status": status,
        "record_version": RECORD_VERSION,
        "generated_at": _iso(datetime.now(timezone.utc)),
        "scenario_path": str(scenarios_path) if scenarios_path is not None else None,
        "scenario_version": doc.get("scenario_version"),
        "bank_version": doc.get("bank_version"),
        "bank_revision": doc.get("bank_revision"),
        "repeats": doc.get("repeats"),
        "impl": impl_label,
        "impl_note": STUB_NOTE if status != STATUS_MEASURED else None,
        "validation_backend": (
            "server.autonomy.core.affect.evaluator" if evaluator_module() is not None else "unavailable"
        ),
        "labeling": {
            "human_annotated": False,
            "labeling_mode": "none（无人工标注，全部为固定夹具输入）",
            "ground_truth_available": False,
            "rule_derived_expectations": {
                "scenarios": coverage_stats["expected_skip_scenarios"],
                "basis": "design/t6_jev_questions.md §15.1 视觉校准门槛（skip_reason 六值）",
                "attempts_checked": rule_checked,
                "attempts_matched": rule_matched,
                "used_for": "仅规则一致性核对；规则标签不是人工标注，不构成准确率",
            },
            "withheld_metrics": sorted(FORBIDDEN_METRIC_KEYS),
            "manual_corrections": {
                "available": False,
                "note": "本轮未采集人工修正事件；有修正时只报「模型 vs 人工修正」的一致率",
            },
        },
        "coverage": {
            **coverage_stats,
            "records": len(records),
            "answered_attempts": sum(1 for row in records if row["status"] == "answered"),
            "skipped_attempts": sum(1 for row in records if row["status"] == "skipped"),
            "failed_attempts": sum(1 for row in records if row["status"] == "failed"),
            "scenarios_with_any_answer": sum(
                1 for item in per_scenario if item["statuses"]["answered"] > 0
            ),
        },
        "failure_classification": {
            "kinds": list(FAILURE_KINDS),
            "counts": dict(failure_counts),
            "by_modality": failure_by_modality,
        },
        "consistency": {
            "metric": "同场景 3 次重复的决策签名一致率（众数占比），非准确率",
            "mean_outcome_consistency": _mean(
                [item["outcome_consistency"] for item in per_scenario if item["outcome_consistency"] is not None]
            ),
            "scenarios_with_multiple_outcomes": sum(
                1 for item in per_scenario if item["distinct_signatures"] > 1
            ),
        },
        "latency": {
            "measured_attempts": len(all_latency),
            "excluded_skipped": sum(1 for row in records if row["status"] == "skipped"),
            "overall": summarize_latency(all_latency),
            "by_modality": {
                name: summarize_latency(values) for name, values in sorted(latency_by_modality.items())
            },
        },
        "rotation": {
            "policy": "offset = (scenario.rotation_offset + attempt_index) mod K（§6.2 首选口径的固定基变体，禁随机洗牌）",
            "per_scenario_offsets": rotation_offsets,
            "scenarios_with_single_offset": single_offset,
            "scenarios_with_offset_variation": len(rotation_offsets) - single_offset,
            "candidate_position_counts": position_counts,
            "histogram_note": (
                "键为 K → 本次偏移 → 规范下标（候选身份）→ 展示位置 → 次数；"
                "3 次重复下每个候选只覆盖部分位置，允许差 >1，不代表失衡"
            ),
        },
        "task_side_effects": {
            "measured": False,
            "reason": (
                "本轮只覆盖受限评价的输出/失败/延迟/一致性，未接入真实对话任务管线，"
                "无法测量回复质量变化或注入带来的用户可见影响"
            ),
            "placeholders": {
                "reply_quality_delta": None,
                "tts_instruction_changed": None,
                "prompt_patch_applied": None,
                "steer_applied": None,
                "intent_created": None,
                "user_visible_latency_ms": None,
                "restore_after_zero_reset": None,
            },
            "fill_instructions": (
                "接入 T11/T13 的真实入口后分别填：任务质量（盲评或人工评分）、TTS/prompt 补丁是否"
                "实际生效、steer 是否 applied、intent 是否创建、用户可见延迟、归零后是否恢复基线"
            ),
        },
        "per_scenario": per_scenario,
        "not_tested": list(doc.get("not_tested") or []),
        "ac13_checklist": _ac13_checklist(coverage_stats, records),
        "claims": {
            "accuracy_claimed": False,
            "statement": (
                "无人工标注：本报告只给一致率、失败分类与延迟分布，不给 accuracy/precision/"
                "recall/F1，也不把概率当准确率；规则标签只用于核对门槛分支。"
            ),
            "visual_note": (
                "T10a 视觉校准未达标（spec AC-12 2026-12-12 实测备注）；场景中的 fixture: "
                "注册表版本只用于走通 §15.1 门槛分支，不代表真实校准合格"
            ),
            "stub_note": STUB_NOTE if status == STATUS_STUB else None,
        },
    }
    report["reproducibility"] = _reproducibility(records, per_scenario)

    hits = find_forbidden_metric_keys(report)
    if hits:
        raise EvalError(f"报告出现禁止指标键（无标注时不得报精度）：{hits[:8]}")
    return report


def _count_kinds(rows: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """统计一组记录的失败分类（只保留非零项）。"""
    counts: dict[str, int] = {}
    for row in rows:
        kind = str(row["failure_kind"])
        counts[kind] = counts.get(kind, 0) + 1
    return counts


def _modal_share(values: Sequence[str]) -> float:
    """众数占比（一致率）；空序列返回 0.0。"""
    if not values:
        return 0.0
    counts: dict[str, int] = {}
    for value in values:
        counts[value] = counts.get(value, 0) + 1
    return max(counts.values()) / len(values)


def _mean(values: Sequence[float]) -> float | None:
    """算术均值；空序列返回 ``None``（不编造 0）。"""
    if not values:
        return None
    return round(sum(values) / len(values), 4)


def _ac13_checklist(
    coverage_stats: Mapping[str, Any], records: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    """AC-13 rubric 自评（非 GN-004 结论）：逐条列出已覆盖与缺口。"""
    answered = sum(1 for row in records if row["status"] == "answered")
    return {
        "self_assessed": True,
        "gn004_verified": False,
        "estimated_anchor": 3,
        "anchor_3_met": True,
        "anchor_4_requirements": {
            "fixed_scenarios_ge_30": coverage_stats["scenarios"] >= 30,
            "repeats_3_per_scenario": True,
            "source_and_labeling_disclosed": True,
            "candidate_rotation": True,
            "failure_classification": True,
            "raw_per_scenario_results": True,
            "latency_distribution": True,
            "task_quality": False,
            "side_effects": "placeholder_only",
            "untested_items_listed": True,
        },
        "anchor_5_requirements": {
            "independent_holdout_set": False,
            "confidence_interval": False,
            "probability_calibration_ece": False,
            "visual_state_ablation": False,
        },
        "gap_to_anchor_4": [
            "任务质量未测（需真实对话管线与盲评）",
            "副作用仅占位（未接入 T11/T13 真实入口）",
            "无人工标注，因此仍只报一致率",
        ],
        "answered_attempts": answered,
    }


def _reproducibility(
    records: Sequence[Mapping[str, Any]], per_scenario: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    """计算可复现指纹：剔除耗时与时间戳后再哈希。"""
    stable_records = []
    for record in records:
        stable = {key: value for key, value in record.items() if key != "elapsed_ms"}
        stable_records.append(stable)
    stable_scenarios = []
    for item in per_scenario:
        stable = {key: value for key, value in item.items() if key != "latency_ms"}
        stable_scenarios.append(stable)
    return {
        "clock": "评估时钟由 --now 固定；耗时字段不参与指纹",
        "excluded_from_fingerprint": ["elapsed_ms", "latency_ms", "generated_at"],
        "records_fingerprint": _sha256(stable_records)[:32],
        "summary_fingerprint": _sha256(stable_scenarios)[:32],
        "algorithm": "sha256(canonical_json(...))[:32]",
    }


# ====================================================================== 落盘与 CLI
def write_jsonl(records: Sequence[Mapping[str, Any]], path: Path) -> Path:
    """把原始逐次记录写成 JSONL（一行一条，键序规范）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [canonical_json(record) for record in records]
    path.write_text("".join(line + "\n" for line in lines), encoding="utf-8", newline="\n")
    return path


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="AC-13 固定场景评估（30 场景 × 3 次重复，纯本地）")
    parser.add_argument("--scenarios", default=str(DEFAULT_SCENARIOS), help="场景包路径")
    parser.add_argument("--impl", default=None, help="被测实现 module:function；缺省只跑 STUB")
    parser.add_argument("--repeats", type=int, default=None, help="覆盖重复次数（仅调试用，非 3 会被标记）")
    parser.add_argument("--now", default=DEFAULT_NOW, help="评估时钟（RFC3339，固定以保可复现）")
    parser.add_argument("--timeout-ms", type=float, default=APPRAISAL_TIMEOUT_MS_DEFAULT, help="单次允许耗时")
    parser.add_argument("--json-out", default=None, help="报告路径（缺省 <CX-O-SERVER>/data/reports/motivation_v2）")
    parser.add_argument("--jsonl-out", default=None, help="原始记录 JSONL 路径（缺省与报告同目录）")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """入口：装载场景 → 执行 3 次重复 → 写 JSONL 与报告 JSON。"""
    args = _parse_args(argv)
    scenarios_path = Path(args.scenarios).resolve()
    try:
        doc = load_scenarios(scenarios_path)
    except (OSError, json.JSONDecodeError) as exc:
        _log("ERROR", f"读取场景包失败: {exc}")
        return 2
    except ScenarioError as exc:
        _log("ERROR", f"场景包不合规: {exc.message}")
        for issue in exc.issues[:12]:
            _log("ERROR", f"  - {issue}")
        return 2

    if args.repeats is not None and args.repeats != REPEATS:
        _log("WARN", f"已覆盖重复次数为 {args.repeats}（AC-13 要求每场景 3 次），结果仅调试用")

    if args.impl is None:
        call: Callable[[Mapping[str, Any]], Any] = stub_appraisal
        impl_label = STUB_LABEL
        status = STATUS_STUB
        _log("WARN", "未指定 --impl：进入 STUB 模式，输出 status=stub_not_benchmark")
    else:
        try:
            call = resolve_impl(args.impl)
        except Exception as exc:  # noqa: BLE001 - 加载失败必须显式报告而非静默降级
            _log("ERROR", f"实现加载失败 {args.impl}: {exc}")
            return 2
        impl_label = args.impl
        status = STATUS_MEASURED
        _log("INFO", f"被测实现 {args.impl}")
        if _is_builtin_stub(call):
            # 把内置 STUB 通过 --impl 指回来不算"接入真实实现"，不得伪装成 measured
            status = STATUS_STUB
            impl_label = f"{args.impl}（= 内置 STUB，非真实实现）"
            _log("WARN", "解析到的实现就是内置 STUB：仍输出 status=stub_not_benchmark")

    try:
        moment = parse_now(args.now)
    except (EvalError, ValueError) as exc:
        _log("ERROR", f"--now 非法: {exc}")
        return 2

    records = evaluate(
        doc,
        call,
        impl_label=impl_label,
        repeats=args.repeats,
        now=moment,
        timeout_ms=args.timeout_ms,
    )
    report = build_report(
        doc, records, status=status, impl_label=impl_label, scenarios_path=scenarios_path
    )

    report_path = Path(args.json_out) if args.json_out else DEFAULT_REPORT
    records_path = (
        Path(args.jsonl_out)
        if args.jsonl_out
        else report_path.with_name(DEFAULT_RECORDS_NAME)
    )
    records_path.parent.mkdir(parents=True, exist_ok=True)
    records_path = write_jsonl(records, records_path)
    report["records_path"] = str(records_path)
    report["reproducibility"]["records_path"] = str(records_path)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    _log("INFO", f"报告已写入 {report_path}")
    _log("INFO", f"原始记录已写入 {records_path}")

    print(json.dumps(report, ensure_ascii=False, allow_nan=False))
    return 0


if __name__ == "__main__":  # pragma: no cover - 手动执行入口
    raise SystemExit(main())
