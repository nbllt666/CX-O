"""T6 的 24 问 JEV 问题库：加载、候选轮换与在线子集选择。

设计依据（只读引用，不复制契约进本仓）：

* ``c:\\CX-S\\.trae\\specs\\implement-motivation-affect-engine\\contracts\\design\\t6_jev_questions.md``
  §3（24 问总览）、§4（短语级候选与 label 投影）、§6（轮换）、§14.6（在线子集）、§15（图像题门槛）。
* ``t6_question_bank.json``（本模块随包数据 ``data/t6_question_bank.json``，逐字节副本）。
* ``public/schema/motivation_v2.schema.json#/definitions/jevQuestion``（严格形状）。

职责边界（INV-T6-7）：本模块只做「问题定义 + 展示顺序」的确定性计算，
不写 needs / episode / intent / STEER，也不做概率判定（那是 ``jev_client``）。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

BANK_FILENAME = "t6_question_bank.json"
#: 随包数据文件的绝对路径（rules-3 file_pathing：禁止相对路径）。
DEFAULT_BANK_PATH = Path(__file__).resolve().parent / "data" / BANK_FILENAME

EXPECTED_QUESTION_COUNT = 24
EXPECTED_TYPE_COUNTS = {"choice": 8, "noul": 8, "score": 8}
EXPECTED_IMAGE_COUNT = 9
EXECUTION_TRACKS = ("online_choice", "offline_pointer", "both")
ONLINE_SUBSET_MAX = 2
#: 在线子集默认 join 预算与每问耗时（D1/D3 未冻结，T9 实测后由配置覆盖）。
JOIN_BUDGET_MS_DEFAULT = 100.0
PER_QUESTION_MS_DEFAULT: float | None = None
LABELS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"

QUESTION_TYPES = ("choice", "noul", "score")


class QuestionBankError(ValueError):
    """问题库不可用/不自洽。fail-closed：宁可不作答，也不拿半真半假的问题集跑判定。"""


# ---------------------------------------------------------------- 数据结构
@dataclass(frozen=True)
class Candidate:
    """规范顺序的候选短语（``value`` 是概率键的唯一真相）。"""

    index: int
    value: str
    description: str

    def to_dict(self) -> dict[str, Any]:
        """导出为 ``jevQuestion.candidates[]`` 形状。"""
        return {"value": self.value, "description": self.description}


@dataclass(frozen=True)
class QuestionMeta:
    """``question_meta``：只存在于 design 层，不进入 ``jevResult``（INV-T6-14）。"""

    question_id: str
    group: str
    k: int
    candidate_form: str
    execution_track: str
    requires_calibration: bool
    need_ids: tuple[str, ...]
    affect_dims: tuple[str, ...]
    image_dependency: str
    scoring: str
    fallback: Mapping[str, Any]
    levels: tuple[int, ...] | None = None

    @property
    def is_image(self) -> bool:
        """是否图像题（``image_dependency=required``）。"""
        return self.image_dependency == "required"

    def to_dict(self) -> dict[str, Any]:
        """导出为 design 层字典（只用于审计/导出，不进 ``jevResult``）。"""
        return {
            "question_id": self.question_id,
            "group": self.group,
            "k": self.k,
            "candidate_form": self.candidate_form,
            "execution_track": self.execution_track,
            "requires_calibration": self.requires_calibration,
            "need_ids": list(self.need_ids),
            "affect_dims": list(self.affect_dims),
            "image_dependency": self.image_dependency,
            "scoring": self.scoring,
            "fallback": dict(self.fallback),
            "levels": None if self.levels is None else list(self.levels),
        }


@dataclass(frozen=True)
class PresentedCandidate:
    """展示位次与规范位次的映射（``presented[i] = canonical[(i + offset) mod K]``）。"""

    position: int
    label: str
    value: str
    description: str
    canonical_index: int

    def to_dict(self) -> dict[str, Any]:
        """导出为可审计字典。"""
        return {
            "position": self.position,
            "label": self.label,
            "value": self.value,
            "description": self.description,
            "canonical_index": self.canonical_index,
        }


@dataclass(frozen=True)
class Question:
    """一道判定题（问题 ID 是导出/回放/人工标注的稳定外键，INV-T6-12）。"""

    question_id: str
    type: str
    instructions: str
    candidates: tuple[Candidate, ...]
    meta: QuestionMeta

    @property
    def k(self) -> int:
        """候选数 K。"""
        return len(self.candidates)

    @property
    def canonical_values(self) -> tuple[str, ...]:
        """规范顺序的候选短语（概率键集合的真相）。"""
        return tuple(item.value for item in self.candidates)

    @property
    def requires_calibration(self) -> bool:
        """图像题是否要求视觉校准合格后才允许作答。"""
        return bool(self.meta.requires_calibration)

    def presented(self, offset: int) -> tuple[PresentedCandidate, ...]:
        """按 ``offset`` 轮换后的展示序列（轮换只作用于展示，不改变语义）。"""
        if not 0 <= offset < self.k:
            raise QuestionBankError(f"offset 必须落在 [0,{self.k})：{offset}")
        presented: list[PresentedCandidate] = []
        for position in range(self.k):
            canonical_index = (position + offset) % self.k
            candidate = self.candidates[canonical_index]
            presented.append(
                PresentedCandidate(
                    position=position,
                    label=LABELS[position],
                    value=candidate.value,
                    description=candidate.description,
                    canonical_index=canonical_index,
                )
            )
        return tuple(presented)

    def candidate_block(self, offset: int = 0) -> str:
        """渲染 ``"{letter}. {phrase}"`` 候选块（供 ``{candidate_block}`` 占位符展开）。"""
        return "\n".join(f"{item.label}. {item.value}" for item in self.presented(offset))

    def remap_to_canonical(
        self,
        presented_probabilities: Sequence[float],
        offset: int,
    ) -> tuple[float, ...]:
        """把展示顺序的概率回映到规范顺序：``p_canonical[(i+offset) % K] = p_presented[i]``。"""
        if len(presented_probabilities) != self.k:
            raise QuestionBankError(
                f"{self.question_id} 概率个数 {len(presented_probabilities)} != K={self.k}"
            )
        if not 0 <= offset < self.k:
            raise QuestionBankError(f"offset 必须落在 [0,{self.k})：{offset}")
        canonical = [0.0] * self.k
        for position, probability in enumerate(presented_probabilities):
            canonical[(position + offset) % self.k] = float(probability)
        return tuple(canonical)

    def to_jev_question(self) -> dict[str, Any]:
        """导出为 ``jevQuestion`` 形状（严格对象，不含 meta 键）。"""
        return {
            "question_id": self.question_id,
            "type": self.type,
            "instructions": self.instructions,
            "candidates": [candidate.to_dict() for candidate in self.candidates],
        }


@dataclass(frozen=True)
class QuestionBank:
    """24 问问题库（含 3 条文本替代句）与受限评价 schema。"""

    questions: tuple[Question, ...]
    text_surrogates: tuple[Question, ...]
    question_meta: Mapping[str, QuestionMeta]
    prompt_contracts: Mapping[str, str]
    rotation: Mapping[str, Any]
    scoring_rules: Mapping[str, Any]
    appraisal_schema: Mapping[str, Any]
    meta: Mapping[str, Any]
    source_path: str
    schema_validated: bool

    # ---- 查询
    @property
    def bank_version(self) -> str:
        """``meta.bank_version``（写入审计/导出）。"""
        return str(self.meta.get("bank_version", ""))

    @property
    def bank_revision(self) -> str:
        """``meta.bank_revision``（r2 双轨/校准标注版本）。"""
        return str(self.meta.get("bank_revision", ""))

    @property
    def prompt_version(self) -> str:
        """``meta.prompt_version``（写入 ``jevResult.prompt_version``）。"""
        return str(self.meta.get("prompt_version", ""))

    def question(self, question_id: str) -> Question:
        """按 ID 取题；未知 ID 直接失败（不得静默跳过）。"""
        for question in self.questions + self.text_surrogates:
            if question.question_id == question_id:
                return question
        raise QuestionBankError(f"未知 question_id：{question_id!r}")

    def try_question(self, question_id: str) -> Question | None:
        """按 ID 取题；未知返回 None（调用方自行决定是否报错）。"""
        for question in self.questions + self.text_surrogates:
            if question.question_id == question_id:
                return question
        return None

    @property
    def image_question_ids(self) -> tuple[str, ...]:
        """9 个图像题的 ID（规范顺序）。"""
        return tuple(q.question_id for q in self.questions if q.meta.is_image)

    @property
    def offline_questions(self) -> tuple[Question, ...]:
        """离线轨全量 24 问（不受在线 join 预算收口，逐问秒级可接受）。"""
        return self.questions

    @property
    def type_counts(self) -> dict[str, int]:
        """Choice/Noul/Score 分布。"""
        counts = {name: 0 for name in QUESTION_TYPES}
        for question in self.questions:
            counts[question.type] += 1
        return counts

    def question_registry(self) -> dict[str, tuple[str, ...]]:
        """``question_id -> need_ids``（T5 ``ReducerContext.question_registry`` 的唯一来源）。"""
        return {q.question_id: q.meta.need_ids for q in self.questions}

    def online_pool(self, *, calibration_passed: bool) -> tuple[Question, ...]:
        """在线轨候选池：``execution_track=both`` 且图像题已过校准。"""
        pool: list[Question] = []
        for question in self.questions:
            if question.meta.execution_track not in ("both", "online_choice"):
                continue
            if question.requires_calibration and not calibration_passed:
                continue
            pool.append(question)
        return tuple(pool)

    # ---- 加载
    @classmethod
    def load(
        cls,
        path: str | Path | None = None,
        *,
        core_schema_path: str | Path | None = None,
        validate: bool = True,
    ) -> "QuestionBank":
        """从 JSON 加载问题库并做 fail-closed 自检。

        Args:
            path: 问题库路径，默认随包 ``data/t6_question_bank.json``。
            core_schema_path: ``motivation_v2.schema.json`` 路径；None 时按仓库布局推断。
            validate: 是否做结构与（可定位到的）schema 校验。

        Raises:
            QuestionBankError: 文件缺失、JSON 非法、结构/覆盖不自洽、schema 不通过。
        """
        bank_path = Path(path) if path is not None else DEFAULT_BANK_PATH
        try:
            raw = json.loads(bank_path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise QuestionBankError(f"问题库文件不存在：{bank_path}") from exc
        except json.JSONDecodeError as exc:
            raise QuestionBankError(f"问题库不是合法 JSON：{exc}") from exc
        if not isinstance(raw, Mapping):
            raise QuestionBankError("问题库顶层必须是对象")

        meta = raw.get("meta") or {}
        question_meta_raw = raw.get("question_meta") or {}
        questions = tuple(
            _build_question(item, question_meta_raw, is_surrogate=False)
            for item in raw.get("questions") or ()
        )
        surrogates = tuple(
            _build_question(item, raw.get("text_surrogate_meta") or {}, is_surrogate=True)
            for item in raw.get("text_surrogates") or ()
        )

        bank = cls(
            questions=questions,
            text_surrogates=surrogates,
            question_meta={question.question_id: question.meta for question in questions},
            prompt_contracts=dict(raw.get("prompt_contracts") or {}),
            rotation=dict(raw.get("rotation") or {}),
            scoring_rules=dict(raw.get("scoring_rules") or {}),
            appraisal_schema=dict(raw.get("appraisal_restricted_schema") or {}),
            meta=dict(meta),
            source_path=str(bank_path),
            schema_validated=False,
        )
        if validate:
            bank._validate_structure()
            schema_path = Path(core_schema_path) if core_schema_path else _default_core_schema_path()
            if schema_path is not None and schema_path.exists():
                _validate_against_jev_question_schema(bank, schema_path)
                bank = cls(
                    questions=bank.questions,
                    text_surrogates=bank.text_surrogates,
                    question_meta=bank.question_meta,
                    prompt_contracts=bank.prompt_contracts,
                    rotation=bank.rotation,
                    scoring_rules=bank.scoring_rules,
                    appraisal_schema=bank.appraisal_schema,
                    meta=bank.meta,
                    source_path=bank.source_path,
                    schema_validated=True,
                )
        return bank

    # ---- 自检
    def _validate_structure(self) -> None:
        """校验 24/24、分布、meta 双向覆盖、K 一致、候选唯一与图像题集合。"""
        if len(self.questions) != EXPECTED_QUESTION_COUNT:
            raise QuestionBankError(
                f"题目数必须是 {EXPECTED_QUESTION_COUNT}，收到 {len(self.questions)}"
            )
        ids = [q.question_id for q in self.questions]
        if len(set(ids)) != len(ids):
            raise QuestionBankError("question_id 存在重复")
        if self.type_counts != EXPECTED_TYPE_COUNTS:
            raise QuestionBankError(f"type 分布不符：{self.type_counts}")

        missing_meta = [q.question_id for q in self.questions if q.question_id not in self.question_meta]
        if missing_meta:
            raise QuestionBankError(f"缺少 question_meta：{missing_meta}")
        orphan = [qid for qid in self.question_meta if qid not in set(ids)]
        if orphan:
            raise QuestionBankError(f"question_meta 指向不存在的题：{orphan}")

        for question in self.questions:
            meta = question.meta
            if meta.k != question.k:
                raise QuestionBankError(
                    f"{question.question_id} 的 meta.k={meta.k} 与候选数 {question.k} 不一致"
                )
            if meta.execution_track not in EXECUTION_TRACKS:
                raise QuestionBankError(
                    f"{question.question_id} 的 execution_track 非法：{meta.execution_track!r}"
                )
            values = question.canonical_values
            if len(set(values)) != len(values):
                raise QuestionBankError(f"{question.question_id} 候选短语重复")
            if question.type == "noul" and set(values) != {"yes", "no"}:
                raise QuestionBankError(f"{question.question_id} 的 noul 候选必须是 yes/no")
            if question.type == "score":
                levels = meta.levels
                if levels is not None and list(levels) != list(range(question.k)):
                    raise QuestionBankError(f"{question.question_id} 的 score 等级必须是 0..K-1")
            if not question.instructions:
                raise QuestionBankError(f"{question.question_id} 缺少 instructions")

        image_ids = set(self.image_question_ids)
        if len(image_ids) != EXPECTED_IMAGE_COUNT:
            raise QuestionBankError(f"图像题数应为 {EXPECTED_IMAGE_COUNT}，收到 {len(image_ids)}")
        calibration_ids = {q.question_id for q in self.questions if q.meta.requires_calibration}
        if calibration_ids != image_ids:
            raise QuestionBankError(
                "requires_calibration=true 的集合必须与图像题集合逐题相等："
                f"{sorted(calibration_ids)} != {sorted(image_ids)}"
            )
        if not self.prompt_contracts:
            raise QuestionBankError("缺少 prompt_contracts")
        if not self.appraisal_schema:
            raise QuestionBankError("缺少 appraisal_restricted_schema")
        for surrogate in self.text_surrogates:
            if surrogate.meta.execution_track not in EXECUTION_TRACKS:
                raise QuestionBankError(f"替代句 {surrogate.question_id} 的 execution_track 非法")


# ---------------------------------------------------------------- 轮换
def rotation_offset(
    question_id: str,
    k: int,
    *,
    attempt_index: int | None = None,
    rotation_seed: str = "",
) -> int:
    """计算展示轮换偏移（design §6.2）。

    首选 ``attempt_index mod K``（N 次执行后每个候选在每个位置出现次数差 ≤1）；
    拿不到 ``attempt_index`` 时回退到 ``sha256(question_id|rotation_seed)`` 前 8 hex，
    此时**必须**给 ``rotation_seed``，否则不可复现，直接拒绝。
    """
    if k <= 0:
        raise QuestionBankError(f"K 必须为正：{k}")
    if attempt_index is not None:
        if attempt_index < 0:
            raise QuestionBankError(f"attempt_index 必须 >=0：{attempt_index}")
        return attempt_index % k
    if not rotation_seed:
        raise QuestionBankError("无 attempt_index 时必须提供 rotation_seed，否则轮换不可复现")
    digest = hashlib.sha256(f"{question_id}|{rotation_seed}".encode("utf-8")).hexdigest()[:8]
    return int(digest, 16) % k


class AttemptCounter:
    """按 ``question_id`` 维护 ``attempt_index``（均衡轮换的持久化入口，D5 未冻结）。"""

    def __init__(self, initial: Mapping[str, int] | None = None) -> None:
        """可选传入初始计数（跨进程恢复用）。"""
        self._counts: dict[str, int] = {key: int(value) for key, value in (initial or {}).items()}

    def current(self, question_id: str) -> int:
        """读取当前 ``attempt_index``（从 0 计）。"""
        return self._counts.get(question_id, 0)

    def offset_for(self, question: Question, *, rotation_seed: str = "") -> int:
        """取出本次应使用的轮换偏移（不推进计数）。"""
        return rotation_offset(
            question.question_id,
            question.k,
            attempt_index=self.current(question.question_id),
            rotation_seed=rotation_seed,
        )

    def advance(self, question_id: str) -> int:
        """执行完成后推进计数并返回新的 ``attempt_index``。"""
        index = self._counts.get(question_id, 0) + 1
        self._counts[question_id] = index
        return index

    def snapshot(self) -> dict[str, int]:
        """导出计数快照（写入 note/审计，重启后续接）。"""
        return dict(self._counts)


# ---------------------------------------------------------------- 在线子集
def select_online_subset(
    bank: QuestionBank,
    *,
    calibration_passed: bool,
    need_values: Mapping[str, float] | None = None,
    join_budget_ms: float = JOIN_BUDGET_MS_DEFAULT,
    per_question_ms: float | None = PER_QUESTION_MS_DEFAULT,
    max_questions: int = ONLINE_SUBSET_MAX,
) -> tuple[Question, ...]:
    """选出本轮在线轨要跑的 ≤2 道题（design §14.6 / D1）。

    规则（确定性、可复现）：

    1. 候选池 = ``execution_track ∈ {both, online_choice}`` 且图像题已过校准；
    2. 按「need 缺口」降序（缺口 = ``1 - mean(need_values[need_id])``，缺值按 0 缺口），
       同缺口按规范题号顺序（``questions[]`` 顺序）稳定排序；
    3. 若给了 ``per_question_ms``，用 ``floor(join_budget_ms / per_question_ms)`` 再收一次上限；
       预算不足以跑完一问时返回空集（意味着本轮 0 题，既不是超时也不是失败）；
    4. 硬上限 ``max_questions``（默认 ≤2）。

    Returns:
        被选中的题（规范顺序之外，按优先级排序）。
    """
    if max_questions < 0:
        raise QuestionBankError(f"max_questions 必须 >=0：{max_questions}")
    limit = max_questions
    if per_question_ms is not None:
        if per_question_ms <= 0:
            raise QuestionBankError(f"per_question_ms 必须 >0：{per_question_ms}")
        limit = min(limit, max(0, int(join_budget_ms // per_question_ms)))
    if limit == 0:
        return ()

    pool = bank.online_pool(calibration_passed=calibration_passed)
    order = {question.question_id: index for index, question in enumerate(bank.questions)}

    def gap(question: Question) -> float:
        values = need_values or {}
        samples = [float(values.get(need_id, 0.0)) for need_id in question.meta.need_ids]
        if not samples:
            return 0.0
        mean_value = sum(samples) / len(samples)
        return max(0.0, 1.0 - mean_value)

    ranked = sorted(pool, key=lambda q: (-gap(q), order[q.question_id]))
    return tuple(ranked[:limit])


# ---------------------------------------------------------------- 内部工具
def _build_question(
    raw: Mapping[str, Any],
    meta_map: Mapping[str, Mapping[str, Any]],
    *,
    is_surrogate: bool,
) -> Question:
    """把 JSON 题目构造成 ``Question``；形状缺失直接失败。"""
    if not isinstance(raw, Mapping):
        raise QuestionBankError("题目必须是对象")
    question_id = raw.get("question_id")
    if not isinstance(question_id, str) or not question_id:
        raise QuestionBankError("题目缺少 question_id")
    question_type = raw.get("type")
    if question_type not in QUESTION_TYPES:
        raise QuestionBankError(f"{question_id} 的 type 非法：{question_type!r}")
    instructions = raw.get("instructions")
    if not isinstance(instructions, str) or not instructions:
        raise QuestionBankError(f"{question_id} 缺少 instructions")
    raw_candidates = raw.get("candidates")
    if not isinstance(raw_candidates, list) or len(raw_candidates) < 2:
        raise QuestionBankError(f"{question_id} 的 candidates 至少 2 项")
    candidates = tuple(
        Candidate(
            index=index,
            value=str(item["value"]),
            description=str(item.get("description", "")),
        )
        for index, item in enumerate(raw_candidates)
    )
    meta_raw = meta_map.get(question_id)
    if not isinstance(meta_raw, Mapping):
        raise QuestionBankError(f"{question_id} 缺少 {'text_surrogate_meta' if is_surrogate else 'question_meta'}")
    meta = QuestionMeta(
        question_id=question_id,
        group=str(meta_raw.get("group", question_type)),
        k=int(meta_raw.get("k", len(candidates))),
        candidate_form=str(meta_raw.get("candidate_form", "")),
        execution_track=str(meta_raw.get("execution_track", "both")),
        requires_calibration=bool(meta_raw.get("requires_calibration", False)),
        need_ids=tuple(meta_raw.get("need_ids") or ()),
        affect_dims=tuple(meta_raw.get("affect_dims") or ()),
        image_dependency=str(meta_raw.get("image_dependency", "none")),
        scoring=str(meta_raw.get("scoring", "")),
        fallback=dict(meta_raw.get("fallback") or {}),
        levels=tuple(int(level) for level in meta_raw["levels"]) if "levels" in meta_raw else None,
    )
    return Question(
        question_id=question_id,
        type=question_type,
        instructions=instructions,
        candidates=candidates,
        meta=meta,
    )


def _repo_root() -> Path:
    """仓库根：``<repo>/CX-O-SERVER/server/autonomy/core/affect/questions.py`` → ``<repo>``。"""
    return Path(__file__).resolve().parents[4].parent


def _default_core_schema_path() -> Path | None:
    """推断 ``public/schema/motivation_v2.schema.json``；不存在时返回 None（只做结构自检）。"""
    candidate = _repo_root() / "public" / "schema" / "motivation_v2.schema.json"
    return candidate if candidate.exists() else None


def _validate_against_jev_question_schema(bank: QuestionBank, schema_path: Path) -> None:
    """用 ``public`` 契约的 ``jevQuestion`` 定义校验 24 题与 3 条替代句。"""
    try:
        from jsonschema import Draft7Validator
    except ImportError as exc:  # pragma: no cover - jsonschema 是项目既有依赖
        raise QuestionBankError("缺少 jsonschema，无法按契约校验问题库") from exc

    core = json.loads(Path(schema_path).read_text(encoding="utf-8"))
    composite = {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "definitions": core["definitions"],
        "$ref": "#/definitions/jevQuestion",
    }
    validator = Draft7Validator(composite)
    for question in bank.questions + bank.text_surrogates:
        errors = sorted(validator.iter_errors(question.to_jev_question()), key=lambda e: e.path)
        if errors:
            first = errors[0]
            raise QuestionBankError(
                f"{question.question_id} 不满足 jevQuestion 契约：{first.message}"
            )
    meta_count = len(bank.questions)
    if meta_count != EXPECTED_QUESTION_COUNT:
        raise QuestionBankError(f"题目数必须是 {EXPECTED_QUESTION_COUNT}，收到 {meta_count}")
