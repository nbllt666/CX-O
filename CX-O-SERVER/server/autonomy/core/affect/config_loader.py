"""T6b 动机动力学四类配置的加载、校验、热加载与版本管理。

对应 spec ``expand-emotion-directions-171`` 的两条硬要求：

* **可自定义动机动力学模型**：needs 目录、耦合矩阵 W、事件冲量矩阵 I、
  增长/耦合/冲量曲线、情绪映射规则、episode 参数全部来自配置，改配置不重启即生效，
  并记录 ``config_version``；
* **非线性动力学**：``coupling_mode`` / ``impulse_mode`` / ``growth_curve`` 与全部非线性
  参数（``coupling_scale`` / ``impulse_scale`` / ``impulse_gain`` / ``logistic_k`` /
  ``capacity``）可配置，并支持 ``linear`` / ``nonlinear`` 两套预设一键切换。

与 T6a ``dynamics.py`` 的分工：本模块只负责「配置从哪来、是否合法、版本是什么」，
不做演化计算；``DynamicsConfig`` 的构造口径与校验完全复用 ``dynamics.validate_config``。

四份配置文档（默认目录 ``affect/data/``，全部可选，缺一份就回落到预设对应部分）：

``needs_catalog.json``
    need 目录：``{"catalog_version": str, "config_version": str, "needs": [need, ...]}``。
    字段与 ``dynamics.NeedSpec`` 一一对应（``need_id`` / ``initial_value`` / ``setpoint`` /
    ``lo`` / ``hi`` / ``growth`` / ``decay`` / ``curve``），同时接受 ``motivation_v2_ext
    .schema.json#/definitions/needDescriptor`` 的契约别名：``min_value``→``lo``、
    ``max_value``→``hi``、``time_evolution_per_hour``→``growth``、
    ``homeostasis_target``→``setpoint``。八维 need 默认必须齐全（可用
    ``require_contract_needs=False`` 放宽），**允许追加新 need**（可扩展）。
``dynamics.json``
    耦合矩阵 ``coupling``、冲量矩阵 ``impulse``、非线性开关（``coupling_mode`` /
    ``impulse_mode`` / ``growth_curve``）与非线性参数；可冗余声明 ``preset`` /
    ``dynamics_owner``，声明值与加载器参数不一致时按「单一真相源」拒绝。
``emotion_mapping.json``
    情绪映射：词坐标 ``word_coordinates``（valence ∈ [-1,1]、arousal ∈ [0,1]、
    可选 ``category``）、类别先验 ``category_priors``、规则 ``rules``（最近邻 / softmax /
    幂律选择的规则条目，T6c 消费）。
``episode.json``
    episode 参数：触发 ``trigger``（``confidence_min`` / ``sustain_s``）、峰值 ``peak``、
    半衰期 ``half_life_s``、``quiet_s`` / ``end_s``、合并 ``merge``（``mode`` =
    ``merge`` / ``overwrite``）。字段名与 ``reducer.ReducerConfig`` 的
    ``episode_start_confidence_min`` / ``episode_quiet_s`` / ``episode_end_s`` /
    ``episode_decay_half_life_s`` 对齐，可经 ``EpisodeRules.reducer_overrides()`` 直取。

关键口径：

* **非法即拒**：结构/取值非法统一抛 ``ConfigError``（``DynamicsConfigError`` 子类），
  ``reload`` 抛出前**保留上一份可用配置**并记录原因，绝不静默 clamp。
* **热加载**：``reload(path)`` 逐文件单次读取字节后解析（同一份字节既算哈希又解析，
  避免 mtime/内容撕裂），先完整构建并校验，成功后**一次引用替换**生效；失败路径不触碰
  当前配置。签名不变则不重建。
* **config_version 递增**：文档内声明版本优先（人维护），内容变了但版本没变时按语义版本
  递增 patch（无 ``X.Y.Z`` 时追加 ``-r<revision>``），保证版本严格递增且可回放。
* **来源与时间**：快照记录 ``source``（配置目录绝对路径）、``files``（逐文件 sha256）、
  ``loaded_at``（UTC ISO，可注入 clock 便于测试）与 ``revision``。
* **dynamics_owner**：``cx_o``（默认，本进程算动力学）/ ``cx_s``（判定与动力学迁到 CX-S），
  切换走 ``set_owner``，同时记录在快照与命令审计用 ``to_audit()`` 中。
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from .dynamics import (
    GROWTH_CURVES,
    NONLINEAR_MODES,
    DynamicsConfig,
    DynamicsConfigError,
    NeedSpec,
    PRESETS,
    resolve_preset,
    validate_config,
)

logger = logging.getLogger(__name__)

#: 默认配置目录（``__file__`` 绝对路径，禁止相对路径与 ``..``）。
DEFAULT_CONFIG_DIR = Path(__file__).resolve().parent / "data"

#: 四份配置文档文件名（顺序即签名顺序）。
NEEDS_CATALOG_FILE = "needs_catalog.json"
DYNAMICS_FILE = "dynamics.json"
EMOTION_MAPPING_FILE = "emotion_mapping.json"
EPISODE_FILE = "episode.json"
CONFIG_FILES: tuple[str, ...] = (
    NEEDS_CATALOG_FILE,
    DYNAMICS_FILE,
    EMOTION_MAPPING_FILE,
    EPISODE_FILE,
)

#: ``dynamics_owner`` 合法取值（spec：默认 cx_o，可切 cx_s）。
DYNAMICS_OWNERS: tuple[str, ...] = ("cx_o", "cx_s")
DEFAULT_OWNER = "cx_o"

#: 默认预设（spec：默认 nonlinear，可一键回退 linear）。
DEFAULT_PRESET = "nonlinear"

#: 契约 ``needsCatalog`` 固定的八维 need（顺序即契约声明顺序，只是检查清单）。
MOTIVATION_NEED_IDS: tuple[str, ...] = (
    "curiosity",
    "social_need",
    "creative_drive",
    "fatigue",
    "belonging",
    "competence",
    "autonomy",
    "safety",
)

#: episode 合并模式（spec：合并/覆盖规则可配）。
MERGE_MODES: tuple[str, ...] = ("merge", "overwrite")

#: needs 目录文档合法键。
_NEEDS_DOC_KEYS = {
    "catalog_version",
    "config_version",
    "schema_version",
    "description",
    "comment",
    "notes",
    "metadata",
    "needs",
}
#: 单个 need 合法键（``id`` / ``initial`` 与契约别名为读入别名）。
_NEED_KEYS = {
    "need_id",
    "id",
    "initial_value",
    "initial",
    "setpoint",
    "homeostasis_target",
    "lo",
    "min_value",
    "hi",
    "max_value",
    "growth",
    "time_evolution_per_hour",
    "decay",
    "curve",
    "description",
    "comment",
    "notes",
}
#: dynamics 文档合法键。
_DYNAMICS_DOC_KEYS = {
    "config_version",
    "schema_version",
    "description",
    "comment",
    "notes",
    "metadata",
    "coupling",
    "impulse",
    "coupling_mode",
    "impulse_mode",
    "growth_curve",
    "coupling_scale",
    "impulse_scale",
    "impulse_gain",
    "logistic_k",
    "capacity",
    "max_abs_delta_per_step",
    "preset",
    "dynamics_owner",
}
#: emotion_mapping 文档合法键。
_EMOTION_DOC_KEYS = {
    "config_version",
    "schema_version",
    "description",
    "comment",
    "notes",
    "metadata",
    "word_coordinates",
    "category_priors",
    "rules",
}
#: 单个词条合法键。
_WORD_KEYS = {"valence", "arousal", "category", "description"}
#: 单条映射规则合法键。
_RULE_KEYS = {"rule_id", "id", "when", "then", "description", "priority"}
#: episode 文档合法键。
_EPISODE_DOC_KEYS = {
    "config_version",
    "schema_version",
    "description",
    "comment",
    "notes",
    "metadata",
    "trigger",
    "peak",
    "quiet_s",
    "end_s",
    "half_life_s",
    "merge",
}
_TRIGGER_KEYS = {"confidence_min", "sustain_s"}
_PEAK_KEYS = {"valence_abs_min", "arousal_min", "hold_s"}
_MERGE_KEYS = {"mode", "window_s", "max_confidence"}

#: 语义版本匹配（只用于「内容变但声明版本没变」时的 patch 递增；允许 ``v`` 前缀）。
_SEMVER_PATTERN = re.compile(r"(?<![\w.])(?:v)?(\d+)\.(\d+)\.(\d+)(?![\w.])")


class ConfigError(DynamicsConfigError):
    """配置非法（本模块唯一抛出类型；``DynamicsConfigError`` 子类，便于统一捕获）。

    Attributes:
        source: 出错文件或目录（绝对路径字符串，未知时为空串）。
        field_name: 出错字段路径（如 ``needs_catalog.json.needs[2].lo``）。
    """

    def __init__(self, message: str, *, source: str = "", field_name: str = "") -> None:
        """记录消息与定位信息（消息本身已含字段路径，定位信息供审计检索）。"""
        super().__init__(message)
        self.source = source
        self.field_name = field_name


# ====================================================================== 类型化配置
@dataclass(frozen=True)
class WordCoordinate:
    """单个情绪词的 (valence, arousal) 坐标（106 词方向表的最小单元）。"""

    word: str
    valence: float
    arousal: float
    category: str = ""


@dataclass(frozen=True)
class EmotionMapping:
    """情绪映射配置：词坐标 + 类别先验 + 选择规则（T6c 消费，本模块只负责校验）。"""

    word_coordinates: Mapping[str, WordCoordinate] = field(default_factory=dict)
    category_priors: Mapping[str, float] = field(default_factory=dict)
    rules: tuple[Mapping[str, Any], ...] = ()

    def coordinate(self, word: str) -> WordCoordinate:
        """按词取坐标；未登记的词抛 ``KeyError``（不静默造坐标）。"""
        return self.word_coordinates[word]

    def prior(self, category: str, default: float = 1.0) -> float:
        """按类别取先验权重；未登记返回 ``default``。"""
        return float(self.category_priors.get(category, default))

    @property
    def words(self) -> tuple[str, ...]:
        """全部已登记情绪词（文档顺序）。"""
        return tuple(self.word_coordinates)


@dataclass(frozen=True)
class EpisodeRules:
    """episode 参数：触发阈值 / 峰值 / 半衰期 / 合并规则。

    字段名与 ``reducer.ReducerConfig`` 的 ``episode_*`` 一一对应，
    可直接用 ``reducer_overrides()`` 覆盖 ReducerConfig 默认值。
    """

    confidence_min: float = 0.30
    trigger_sustain_s: float = 0.0
    peak_valence_abs_min: float = 0.0
    peak_arousal_min: float = 0.0
    peak_hold_s: float = 0.0
    quiet_s: float = 60.0
    end_s: float = 180.0
    half_life_s: float = 30.0
    merge_mode: str = "merge"
    merge_window_s: float = 0.0
    merge_max_confidence: float = 1.0

    def reducer_overrides(self) -> dict[str, float]:
        """映射为 ``ReducerConfig`` 的 ``episode_*`` 关键字参数（不含峰值/合并语义）。"""
        return {
            "episode_start_confidence_min": self.confidence_min,
            "episode_quiet_s": self.quiet_s,
            "episode_end_s": self.end_s,
            "episode_decay_half_life_s": self.half_life_s,
        }

    def to_dict(self) -> dict[str, Any]:
        """导出审计用字典（字段顺序固定）。"""
        return {
            "confidence_min": self.confidence_min,
            "trigger_sustain_s": self.trigger_sustain_s,
            "peak_valence_abs_min": self.peak_valence_abs_min,
            "peak_arousal_min": self.peak_arousal_min,
            "peak_hold_s": self.peak_hold_s,
            "quiet_s": self.quiet_s,
            "end_s": self.end_s,
            "half_life_s": self.half_life_s,
            "merge_mode": self.merge_mode,
            "merge_window_s": self.merge_window_s,
            "merge_max_confidence": self.merge_max_confidence,
        }


@dataclass(frozen=True)
class AffectConfigSnapshot:
    """一次成功加载的完整配置快照（不可变，可安全持有与回放比对）。"""

    config: DynamicsConfig
    needs_catalog: Mapping[str, Any]
    dynamics: Mapping[str, Any]
    emotion_mapping: EmotionMapping
    episode: EpisodeRules
    dynamics_owner: str
    preset: str
    declared_version: str
    version_source: str
    source: str
    loaded_at: str
    revision: int
    signature: str
    files: Mapping[str, str] = field(default_factory=dict)

    @property
    def config_version(self) -> str:
        """生效配置版本（写入状态与审计；非空）。"""
        return self.config.config_version

    @property
    def needs(self) -> tuple[NeedSpec, ...]:
        """need 目录（与 ``config.needs`` 同一对象）。"""
        return self.config.needs

    @property
    def runs_dynamics_locally(self) -> bool:
        """动力学是否在本进程执行（``dynamics_owner == "cx_o"``）。"""
        return self.dynamics_owner == "cx_o"

    def to_audit(self) -> dict[str, Any]:
        """导出审计字典（版本 / 归属 / 来源 / 时间 / 内容指纹 / 规模）。"""
        return {
            "config_version": self.config_version,
            "declared_version": self.declared_version,
            "version_source": self.version_source,
            "dynamics_owner": self.dynamics_owner,
            "preset": self.preset,
            "source": self.source,
            "loaded_at": self.loaded_at,
            "revision": self.revision,
            "signature": self.signature,
            "files": dict(self.files),
            "need_ids": [spec.need_id for spec in self.config.needs],
            "emotion_words": len(self.emotion_mapping.words),
            "episode": self.episode.to_dict(),
        }


@dataclass(frozen=True)
class ReloadOutcome:
    """一次加载/热加载的结果（拒绝时 ``snapshot`` 为**上一份**配置）。"""

    snapshot: AffectConfigSnapshot
    changed: bool
    rejected: bool = False
    reason: str = "unchanged"
    error: str = ""


# ====================================================================== 路径与签名
def resolve_config_dir(config_dir: str | Path | None = None) -> Path:
    """解析配置目录为绝对路径；相对路径或含 ``..`` 一律拒绝。"""
    raw = DEFAULT_CONFIG_DIR if config_dir in (None, "") else Path(config_dir)
    if not raw.is_absolute():
        raise ConfigError(f"配置目录必须是绝对路径，收到 {raw}", source=str(raw))
    if ".." in raw.parts:
        raise ConfigError(f"配置目录禁止包含 '..'，收到 {raw}", source=str(raw))
    return raw.resolve()


def read_documents(
    config_dir: str | Path,
) -> tuple[dict[str, Any], dict[str, str], str]:
    """单次读取四份文档，返回 ``(文档字典, 逐文件指纹, 整体签名)``。

    每份文档只读一次字节：同一份字节既算哈希又解析，避免「哈希与内容不是同一版本」。
    缺失记 ``None`` / ``absent``（缺一份即回落预设对应部分）。

    Raises:
        ConfigError: 目录不可读、文件不可解码或不是合法 JSON。
    """
    directory = resolve_config_dir(config_dir)
    documents: dict[str, Any] = {}
    digests: dict[str, str] = {}
    for name in CONFIG_FILES:
        path = directory / name
        try:
            payload = path.read_bytes()
        except FileNotFoundError:
            documents[name] = None
            digests[name] = "absent"
            continue
        except OSError as exc:
            raise ConfigError(f"无法读取 {name}: {exc}", source=str(path)) from exc
        digests[name] = hashlib.sha256(payload).hexdigest()[:16]
        try:
            documents[name] = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ConfigError(f"{name} 不是合法 JSON: {exc}", source=str(path)) from exc
    joined = "|".join(f"{name}={digests[name]}" for name in CONFIG_FILES)
    signature = hashlib.sha256(joined.encode("utf-8")).hexdigest()
    return documents, digests, signature


def bump_version(version: str, *, revision: int) -> str:
    """把版本号推进一格：有 ``X.Y.Z`` 则 patch+1，否则追加 ``-r<revision>``。"""
    match = _SEMVER_PATTERN.search(version)
    if match:
        patch = int(match.group(3)) + 1
        return f"{version[: match.start(3)]}{patch}{version[match.end(3) :]}"
    return f"{version}-r{revision}"


# ====================================================================== 加载器
class AffectConfigLoader:
    """四类配置加载器：首次加载 + ``reload(path)`` 热加载 + 非法拒绝保旧。

    实例级状态（``_current`` / ``_errors``），无模块级可变全局；同一实例可被主循环反复
    ``reload()``，签名不变时无文件重读、无对象重建；换目录直接 ``reload(new_dir)``。
    """

    def __init__(
        self,
        config_dir: str | Path | None = None,
        *,
        owner: str = DEFAULT_OWNER,
        preset: str = DEFAULT_PRESET,
        require_contract_needs: bool = True,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """绑定配置目录、动力学归属、预设与时钟（时钟可注入以便测试）。

        Raises:
            ConfigError: 目录非法、``owner`` 不在 ``DYNAMICS_OWNERS``、
                ``preset`` 不是 ``PRESETS`` 之一。
        """
        self._owner = _validate_owner(owner)
        self._preset_name, self._preset = _validate_preset(preset)
        self._dir = resolve_config_dir(config_dir)
        self._require_contract = bool(require_contract_needs)
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._current: AffectConfigSnapshot | None = None
        self._last_error = ""
        self._errors: list[str] = []
        self._lock = threading.RLock()

    # ------------------------------------------------------------ 只读视图
    @property
    def config_dir(self) -> str:
        """当前配置目录（绝对路径字符串）。"""
        return str(self._dir)

    @property
    def owner(self) -> str:
        """当前 ``dynamics_owner``。"""
        return self._owner

    @property
    def preset_name(self) -> str:
        """当前预设名（``linear`` / ``nonlinear``）。"""
        return self._preset_name

    @property
    def preset(self) -> DynamicsConfig:
        """当前预设配置对象（缺文档时的回落来源）。"""
        return self._preset

    @property
    def require_contract_needs(self) -> bool:
        """是否要求八维 need 齐全（``False`` 时允许只配置子集）。"""
        return self._require_contract

    @property
    def current(self) -> AffectConfigSnapshot | None:
        """当前生效快照；尚未加载时为 ``None``。"""
        return self._current

    @property
    def config(self) -> DynamicsConfig:
        """当前生效的 ``DynamicsConfig``（未加载则先加载）。"""
        return self.load().config

    @property
    def config_version(self) -> str:
        """当前生效配置版本（未加载则先加载）。"""
        return self.load().config_version

    @property
    def emotion_mapping(self) -> EmotionMapping:
        """当前生效情绪映射（未加载则先加载）。"""
        return self.load().emotion_mapping

    @property
    def episode(self) -> EpisodeRules:
        """当前生效 episode 参数（未加载则先加载）。"""
        return self.load().episode

    @property
    def last_error(self) -> str:
        """最近一次拒绝原因；无拒绝时为空串。"""
        return self._last_error

    @property
    def errors(self) -> tuple[str, ...]:
        """历次拒绝原因（只追加，供审计与测试断言）。"""
        return tuple(self._errors)

    def signature(self) -> str:
        """当前磁盘签名（不加载配置）。"""
        return read_documents(self._dir)[2]

    # ------------------------------------------------------------ 加载 / 热加载
    def load(self) -> AffectConfigSnapshot:
        """首次加载；已加载则直接返回当前快照（幂等）。

        Raises:
            ConfigError: 配置非法（此时无旧配置可保留）。
        """
        with self._lock:
            if self._current is not None:
                return self._current
            outcome = self._load_from(self._dir, force=False, revision=1)
            return outcome.snapshot

    def reload(
        self,
        path: str | Path | None = None,
        *,
        force: bool = False,
    ) -> ReloadOutcome:
        """检查并热加载配置（``path`` 可指定新目录，实现换目录热切换）。

        Args:
            path: 新的配置目录；``None`` 表示沿用当前目录。
            force: ``True`` 时即使签名不变也重建（显式重放配置）。

        Returns:
            ``ReloadOutcome``；签名不变且未强制时 ``changed=False``。

        Raises:
            ConfigError: 配置非法（**旧配置已保留**，仅本次拒绝）。
        """
        with self._lock:
            previous = self._current
            target = self._dir if path is None else resolve_config_dir(path)
            revision = previous.revision + 1 if previous is not None else 1
            return self._load_from(target, force=force, revision=revision)

    def try_reload(
        self,
        path: str | Path | None = None,
        *,
        force: bool = False,
    ) -> ReloadOutcome:
        """``reload`` 的不抛异常版本（主循环用：拒绝时返回旧快照并记录原因）。"""
        try:
            return self.reload(path, force=force)
        except ConfigError as exc:
            current = self._current
            if current is None:  # 首载即非法：无旧配置可回落，向上抛出
                raise
            return ReloadOutcome(
                current,
                False,
                rejected=True,
                reason="rejected_invalid",
                error=f"{type(exc).__name__}: {exc}",
            )

    def set_owner(self, owner: str) -> ReloadOutcome:
        """切换 ``dynamics_owner`` 并按新归属重载（``cx_o`` ↔ ``cx_s``）。"""
        with self._lock:
            self._owner = _validate_owner(owner)
            return self.reload(force=True)

    def set_preset(self, preset: str) -> ReloadOutcome:
        """切换 ``linear`` / ``nonlinear`` 预设并重载（缺文档部分随之变化）。"""
        with self._lock:
            self._preset_name, self._preset = _validate_preset(preset)
            return self.reload(force=True)

    # ------------------------------------------------------------ 内部实现
    def _load_from(self, target: Path, *, force: bool, revision: int) -> ReloadOutcome:
        """从 ``target`` 读取并构建快照；成功才替换引用（原子生效）。"""
        previous = self._current
        try:
            documents, files, signature = read_documents(target)
        except ConfigError as exc:
            self._record_rejection(exc, previous)
            raise
        same_place = previous is not None and str(target) == previous.source
        if previous is not None and not force and same_place and signature == previous.signature:
            return ReloadOutcome(previous, False, reason="unchanged")

        try:
            snapshot = self._build(
                documents,
                files,
                signature,
                source=str(target),
                revision=revision,
                previous=previous,
            )
        except ConfigError as exc:
            self._record_rejection(exc, previous)
            raise

        self._last_error = ""
        self._dir = target
        self._current = snapshot  # 唯一一次引用替换：成功前旧配置始终可用
        if snapshot.version_source == "bumped" and previous is not None:
            logger.info(
                "动力学配置热加载生效 %s → %s（revision=%s）",
                previous.config_version,
                snapshot.config_version,
                snapshot.revision,
            )
        return ReloadOutcome(
            snapshot,
            True,
            reason="reloaded" if previous is not None else "loaded",
        )

    def _record_rejection(
        self, exc: ConfigError, previous: AffectConfigSnapshot | None
    ) -> None:
        """记录一次拒绝（含出错文件定位），旧配置保持生效。"""
        location = f" [{exc.source}]" if exc.source else ""
        message = f"{type(exc).__name__}{location}: {exc}"
        self._last_error = message
        self._errors.append(message)
        logger.warning(
            "动力学配置非法，保留旧配置 revision=%s: %s",
            previous.revision if previous is not None else None,
            message,
        )

    def _build(
        self,
        documents: Mapping[str, Any],
        files: Mapping[str, str],
        signature: str,
        *,
        source: str,
        revision: int,
        previous: AffectConfigSnapshot | None,
    ) -> AffectConfigSnapshot:
        """按文档构建快照（任何结构/取值非法都抛 ``ConfigError``）。"""
        needs = _build_needs(
            documents[NEEDS_CATALOG_FILE],
            self._preset,
            source=source,
            require_contract=self._require_contract,
        )
        params, coupling, impulse = _build_dynamics_params(
            documents[DYNAMICS_FILE],
            self._preset,
            owner=self._owner,
            preset_name=self._preset_name,
            source=source,
            need_ids=frozenset(spec.need_id for spec in needs),
        )
        emotion = _build_emotion_mapping(documents[EMOTION_MAPPING_FILE], source=source)
        episode = _build_episode_rules(documents[EPISODE_FILE], source=source)

        declared = _declared_version(documents[DYNAMICS_FILE]) or _declared_version(
            documents[NEEDS_CATALOG_FILE]
        )
        config_version, version_source = _compose_version(
            previous=previous,
            declared=declared,
            signature=signature,
            revision=revision,
        )
        config = DynamicsConfig(
            config_version=config_version,
            needs=needs,
            coupling=coupling,
            impulse=impulse,
            **params,
        )
        try:
            validate_config(config)
        except DynamicsConfigError as exc:
            raise ConfigError(
                f"动力学配置校验失败: {exc}", source=source, field_name="dynamics"
            ) from exc

        return AffectConfigSnapshot(
            config=config,
            needs_catalog=_as_mapping_or_empty(documents[NEEDS_CATALOG_FILE]),
            dynamics=_as_mapping_or_empty(documents[DYNAMICS_FILE]),
            emotion_mapping=emotion,
            episode=episode,
            dynamics_owner=self._owner,
            preset=self._preset_name,
            declared_version=declared,
            version_source=version_source,
            source=source,
            loaded_at=_format_ts(self._clock()),
            revision=revision,
            signature=signature,
            files=dict(files),
        )


def load_affect_config(
    config_dir: str | Path | None = None,
    *,
    owner: str = DEFAULT_OWNER,
    preset: str = DEFAULT_PRESET,
    require_contract_needs: bool = True,
) -> AffectConfigSnapshot:
    """一次性加载配置目录（等价于 ``AffectConfigLoader(...).load()``）。"""
    return AffectConfigLoader(
        config_dir,
        owner=owner,
        preset=preset,
        require_contract_needs=require_contract_needs,
    ).load()


# ====================================================================== 通用校验
def _validate_owner(owner: Any) -> str:
    """校验 ``dynamics_owner``。"""
    if owner not in DYNAMICS_OWNERS:
        raise ConfigError(
            f"dynamics_owner 必须是 {DYNAMICS_OWNERS} 之一，收到 {owner!r}",
            field_name="dynamics_owner",
        )
    return str(owner)


def _validate_preset(preset: Any) -> tuple[str, DynamicsConfig]:
    """校验预设名并返回 ``(名称, 预设配置)``。"""
    if not isinstance(preset, str) or preset not in PRESETS:
        raise ConfigError(
            f"preset 必须是 {tuple(PRESETS)} 之一，收到 {preset!r}", field_name="preset"
        )
    try:
        return preset, resolve_preset(preset)
    except DynamicsConfigError as exc:  # pragma: no cover - 上面已挡住
        raise ConfigError(f"预设不可用: {exc}", field_name="preset") from exc


def _format_ts(moment: datetime) -> str:
    """把时间归一为 UTC ISO 串（秒级定宽，便于审计比对）。"""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def _require_mapping(value: Any, label: str, source: str) -> Mapping[str, Any]:
    """要求为 JSON 对象。"""
    if not isinstance(value, Mapping):
        raise ConfigError(
            f"{label} 必须是 JSON 对象，收到 {type(value).__name__}",
            source=source,
            field_name=label,
        )
    return value


def _reject_unknown(
    data: Mapping[str, Any], allowed: set[str], label: str, source: str
) -> None:
    """拒绝未知键（防止拼写错误被静默忽略）。"""
    unknown = sorted(str(key) for key in data if str(key) not in allowed)
    if unknown:
        raise ConfigError(
            f"{label} 含未知键 {unknown}，允许 {sorted(allowed)}",
            source=source,
            field_name=label,
        )


def _as_float(value: Any, label: str, source: str) -> float:
    """要求为有限实数（``bool`` 不算数值）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{label} 必须是数值，收到 {value!r}", source=source, field_name=label)
    number = float(value)
    if not math.isfinite(number):
        raise ConfigError(f"{label} 必须是有限值，收到 {value!r}", source=source, field_name=label)
    return number


def _as_float_in(
    value: Any, label: str, source: str, lo: float, hi: float
) -> float:
    """要求为有限实数且落在闭区间 ``[lo, hi]``。"""
    number = _as_float(value, label, source)
    if number < lo or number > hi:
        raise ConfigError(
            f"{label} 必须落在 [{lo}, {hi}]，收到 {number}", source=source, field_name=label
        )
    return number


def _as_non_negative(value: Any, label: str, source: str) -> float:
    """要求为非负有限实数。"""
    number = _as_float(value, label, source)
    if number < 0:
        raise ConfigError(f"{label} 必须非负，收到 {number}", source=source, field_name=label)
    return number


def _as_positive(value: Any, label: str, source: str) -> float:
    """要求为正有限实数（半衰期等）。"""
    number = _as_float(value, label, source)
    if number <= 0:
        raise ConfigError(f"{label} 必须大于 0，收到 {number}", source=source, field_name=label)
    return number


def _first_present(data: Mapping[str, Any], *keys: str) -> Any:
    """按顺序取第一个存在的键值（用于契约别名）。"""
    for key in keys:
        if key in data:
            return data[key]
    return None


def _as_mapping_or_empty(raw: Any) -> Mapping[str, Any]:
    """原始文档留存（非映射时留空，类型校验已由构建函数完成）。"""
    return dict(raw) if isinstance(raw, Mapping) else {}


# ====================================================================== needs 目录
def _build_needs(
    raw: Any,
    preset: DynamicsConfig,
    *,
    source: str,
    require_contract: bool,
) -> tuple[NeedSpec, ...]:
    """构建 need 目录：文档缺失继承预设，存在则逐项校验（允许追加新 need）。"""
    if raw is None:
        if require_contract:
            preset_ids = {spec.need_id for spec in preset.needs}
            missing = [need_id for need_id in MOTIVATION_NEED_IDS if need_id not in preset_ids]
            if missing:  # 预设本身覆盖八维，这里只是防御
                raise ConfigError(
                    f"缺少 {NEEDS_CATALOG_FILE} 且预设未覆盖八维 need {missing}", source=source
                )
        return preset.needs

    if isinstance(raw, list):
        entries: Any = raw
    elif isinstance(raw, Mapping):
        _reject_unknown(raw, _NEEDS_DOC_KEYS, NEEDS_CATALOG_FILE, source)
        entries = raw.get("needs")
        if entries is None:
            raise ConfigError(
                f"{NEEDS_CATALOG_FILE} 缺少 needs 列表", source=source, field_name="needs"
            )
    else:
        raise ConfigError(
            f"{NEEDS_CATALOG_FILE} 必须是 JSON 对象或列表，收到 {type(raw).__name__}",
            source=source,
        )

    if not isinstance(entries, list) or not entries:
        raise ConfigError(
            f"{NEEDS_CATALOG_FILE}.needs 必须是非空列表", source=source, field_name="needs"
        )

    specs: list[NeedSpec] = []
    seen: dict[str, int] = {}
    for index, entry in enumerate(entries):
        label = f"{NEEDS_CATALOG_FILE}.needs[{index}]"
        mapping = _require_mapping(entry, label, source)
        _reject_unknown(mapping, _NEED_KEYS, label, source)
        need_id = mapping.get("need_id", mapping.get("id"))
        if not isinstance(need_id, str) or not need_id.strip():
            raise ConfigError(
                f"{label}.need_id 必须是非空字符串，收到 {need_id!r}", source=source, field_name=label
            )
        if need_id in seen:
            raise ConfigError(
                f"{label}.need_id 与 needs[{seen[need_id]}] 重复: {need_id!r}",
                source=source,
                field_name=label,
            )
        seen[need_id] = index

        initial = _first_present(mapping, "initial_value", "initial")
        setpoint = _first_present(mapping, "setpoint", "homeostasis_target")
        if setpoint is None:
            setpoint = initial
        initial_value = _as_float(initial, f"{label}.initial_value", source)
        setpoint_value = _as_float(setpoint, f"{label}.setpoint", source)
        lo = _as_float(_first_present(mapping, "lo", "min_value"), f"{label}.lo", source)
        hi = _as_float(_first_present(mapping, "hi", "max_value"), f"{label}.hi", source)
        if not lo < hi:
            raise ConfigError(
                f"{label} 要求 lo < hi，收到 lo={lo}, hi={hi}",
                source=source,
                field_name=label,
            )
        for name, value in (("initial_value", initial_value), ("setpoint", setpoint_value)):
            if value < lo or value > hi:
                raise ConfigError(
                    f"{label}.{name} 必须落在 [lo, hi]=[{lo}, {hi}]，收到 {value}",
                    source=source,
                    field_name=f"{label}.{name}",
                )
        specs.append(
            NeedSpec(
                need_id=need_id,
                initial_value=initial_value,
                setpoint=setpoint_value,
                lo=lo,
                hi=hi,
                growth=_as_float(
                    _first_present(mapping, "growth", "time_evolution_per_hour") or 0.0,
                    f"{label}.growth",
                    source,
                ),
                decay=_as_float(mapping.get("decay", 0.0), f"{label}.decay", source),
                curve=_as_curve(mapping.get("curve"), label, source),
            )
        )

    if require_contract:
        missing = [need_id for need_id in MOTIVATION_NEED_IDS if need_id not in seen]
        if missing:
            raise ConfigError(
                f"{NEEDS_CATALOG_FILE}.needs 缺少契约八维 need {missing}",
                source=source,
                field_name="needs",
            )
    return tuple(specs)


def _as_curve(value: Any, label: str, source: str) -> str:
    """need 级曲线：``None``/空串表示继承配置级曲线。"""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ConfigError(
            f"{label}.curve 必须是字符串，收到 {value!r}", source=source, field_name=label
        )
    if value and value not in GROWTH_CURVES:
        raise ConfigError(
            f"{label}.curve 必须是 {GROWTH_CURVES} 之一或空串，收到 {value!r}",
            source=source,
            field_name=label,
        )
    return value


# ====================================================================== dynamics 参数
def _build_dynamics_params(
    raw: Any,
    preset: DynamicsConfig,
    *,
    owner: str,
    preset_name: str,
    source: str,
    need_ids: frozenset[str],
) -> tuple[dict[str, float | str], dict[str, dict[str, float]], dict[str, dict[str, float]]]:
    """构建非线性开关、非线性参数、耦合矩阵 W 与冲量矩阵 I；缺省继承预设。"""
    params: dict[str, float | str] = {
        "coupling_mode": preset.coupling_mode,
        "impulse_mode": preset.impulse_mode,
        "growth_curve": preset.growth_curve,
        "coupling_scale": preset.coupling_scale,
        "impulse_scale": preset.impulse_scale,
        "impulse_gain": preset.impulse_gain,
        "logistic_k": preset.logistic_k,
        "capacity": preset.capacity,
        "max_abs_delta_per_step": preset.max_abs_delta_per_step,
    }
    if raw is None:
        return params, {}, {}

    data = _require_mapping(raw, DYNAMICS_FILE, source)
    _reject_unknown(data, _DYNAMICS_DOC_KEYS, DYNAMICS_FILE, source)

    _check_declared(
        data,
        key="preset",
        expected=preset_name,
        source=source,
    )
    _check_declared(
        data,
        key="dynamics_owner",
        expected=owner,
        source=source,
    )

    for key, allowed in (
        ("coupling_mode", NONLINEAR_MODES),
        ("impulse_mode", NONLINEAR_MODES),
        ("growth_curve", GROWTH_CURVES),
    ):
        if key not in data:
            continue
        value = data[key]
        if not isinstance(value, str) or value not in allowed:
            raise ConfigError(
                f"{DYNAMICS_FILE}.{key} 必须是 {allowed} 之一，收到 {value!r}",
                source=source,
                field_name=key,
            )
        params[key] = value

    for key in (
        "coupling_scale",
        "impulse_scale",
        "impulse_gain",
        "logistic_k",
        "capacity",
        "max_abs_delta_per_step",
    ):
        if key in data:
            params[key] = _as_float(data[key], f"{DYNAMICS_FILE}.{key}", source)

    coupling = _build_matrix(
        data.get("coupling"), f"{DYNAMICS_FILE}.coupling", source, need_ids=need_ids, columns_must_exist=True
    )
    impulse = _build_matrix(
        data.get("impulse"), f"{DYNAMICS_FILE}.impulse", source, need_ids=need_ids, columns_must_exist=False
    )
    return params, coupling, impulse


def _check_declared(
    data: Mapping[str, Any], *, key: str, expected: str, source: str
) -> None:
    """文档内的 ``preset`` / ``dynamics_owner`` 只允许与加载器参数一致（单一真相源）。"""
    if key not in data:
        return
    declared = data[key]
    if declared != expected:
        raise ConfigError(
            f"{DYNAMICS_FILE}.{key} 声明为 {declared!r}，与加载器参数 {expected!r} 冲突"
            f"（单一真相源：以加载器参数为准，文件声明只作一致性冗余）",
            source=source,
            field_name=key,
        )


def _build_matrix(
    raw: Any,
    label: str,
    source: str,
    *,
    need_ids: frozenset[str],
    columns_must_exist: bool,
) -> dict[str, dict[str, float]]:
    """构建稀疏矩阵 ``{目标键: {源键/事件键: 权重}}``。

    Args:
        need_ids: 本次生效的 need 集合（行键必须在内）。
        columns_must_exist: 列键是否也必须是 need（耦合矩阵是；冲量矩阵的列是事件键）。
    """
    if raw is None:
        return {}
    matrix = _require_mapping(raw, label, source)
    result: dict[str, dict[str, float]] = {}
    for row_key, row in matrix.items():
        row_label = f"{label}.{row_key}"
        if not isinstance(row_key, str) or not row_key.strip():
            raise ConfigError(
                f"{label} 的行键必须是非空字符串，收到 {row_key!r}", source=source, field_name=label
            )
        if row_key not in need_ids:
            raise ConfigError(
                f"{label} 的目标 need 未知: {row_key!r}", source=source, field_name=row_label
            )
        row_map = _require_mapping(row, row_label, source)
        result[row_key] = {}
        for column, weight in row_map.items():
            if columns_must_exist and column not in need_ids:
                raise ConfigError(
                    f"{row_label} 的源 need 未知: {column!r}",
                    source=source,
                    field_name=f"{row_label}.{column}",
                )
            result[row_key][str(column)] = _as_float(weight, f"{row_label}.{column}", source)
    return result


# ====================================================================== 情绪映射
def _build_emotion_mapping(raw: Any, *, source: str) -> EmotionMapping:
    """构建情绪映射：词坐标 / 类别先验 / 选择规则（缺失记空，不造假数据）。"""
    if raw is None:
        return EmotionMapping()
    data = _require_mapping(raw, EMOTION_MAPPING_FILE, source)
    _reject_unknown(data, _EMOTION_DOC_KEYS, EMOTION_MAPPING_FILE, source)

    coordinates: dict[str, WordCoordinate] = {}
    words_raw = data.get("word_coordinates")
    if words_raw is not None:
        words_map = _require_mapping(words_raw, f"{EMOTION_MAPPING_FILE}.word_coordinates", source)
        for word, entry in words_map.items():
            label = f"{EMOTION_MAPPING_FILE}.word_coordinates.{word}"
            if not isinstance(word, str) or not word.strip():
                raise ConfigError(
                    f"{EMOTION_MAPPING_FILE}.word_coordinates 的键必须是非空字符串，收到 {word!r}",
                    source=source,
                    field_name="word_coordinates",
                )
            item = _require_mapping(entry, label, source)
            _reject_unknown(item, _WORD_KEYS, label, source)
            category = item.get("category", "")
            if not isinstance(category, str):
                raise ConfigError(
                    f"{label}.category 必须是字符串，收到 {category!r}",
                    source=source,
                    field_name=label,
                )
            coordinates[word] = WordCoordinate(
                word=word,
                valence=_as_float_in(item.get("valence"), f"{label}.valence", source, -1.0, 1.0),
                arousal=_as_float_in(item.get("arousal"), f"{label}.arousal", source, 0.0, 1.0),
                category=category,
            )

    priors: dict[str, float] = {}
    priors_raw = data.get("category_priors")
    if priors_raw is not None:
        priors_map = _require_mapping(priors_raw, f"{EMOTION_MAPPING_FILE}.category_priors", source)
        for category, weight in priors_map.items():
            label = f"{EMOTION_MAPPING_FILE}.category_priors.{category}"
            priors[str(category)] = _as_float_in(weight, label, source, 0.0, 1.0)

    rules: list[Mapping[str, Any]] = []
    rules_raw = data.get("rules")
    if rules_raw is not None:
        if not isinstance(rules_raw, list):
            raise ConfigError(
                f"{EMOTION_MAPPING_FILE}.rules 必须是列表，收到 {type(rules_raw).__name__}",
                source=source,
                field_name="rules",
            )
        for index, entry in enumerate(rules_raw):
            label = f"{EMOTION_MAPPING_FILE}.rules[{index}]"
            item = _require_mapping(entry, label, source)
            _reject_unknown(item, _RULE_KEYS, label, source)
            rule_id = item.get("rule_id", item.get("id"))
            if not isinstance(rule_id, str) or not rule_id.strip():
                raise ConfigError(
                    f"{label}.rule_id 必须是非空字符串，收到 {rule_id!r}",
                    source=source,
                    field_name=label,
                )
            for key in ("when", "then"):
                if key in item:
                    _require_mapping(item[key], f"{label}.{key}", source)
            if "priority" in item:
                _as_float(item["priority"], f"{label}.priority", source)
            rules.append(dict(item))

    return EmotionMapping(
        word_coordinates=coordinates,
        category_priors=priors,
        rules=tuple(rules),
    )


# ====================================================================== episode 参数
def _build_episode_rules(raw: Any, *, source: str) -> EpisodeRules:
    """构建 episode 参数：触发阈值 / 峰值 / 半衰期 / 合并规则（缺失取默认）。"""
    if raw is None:
        return EpisodeRules()
    data = _require_mapping(raw, EPISODE_FILE, source)
    _reject_unknown(data, _EPISODE_DOC_KEYS, EPISODE_FILE, source)

    trigger = _require_mapping(
        data.get("trigger", {}), f"{EPISODE_FILE}.trigger", source
    )
    _reject_unknown(trigger, _TRIGGER_KEYS, f"{EPISODE_FILE}.trigger", source)
    peak = _require_mapping(data.get("peak", {}), f"{EPISODE_FILE}.peak", source)
    _reject_unknown(peak, _PEAK_KEYS, f"{EPISODE_FILE}.peak", source)
    merge = _require_mapping(data.get("merge", {}), f"{EPISODE_FILE}.merge", source)
    _reject_unknown(merge, _MERGE_KEYS, f"{EPISODE_FILE}.merge", source)

    defaults = EpisodeRules()
    confidence_min = _as_float_in(
        trigger.get("confidence_min", defaults.confidence_min),
        f"{EPISODE_FILE}.trigger.confidence_min",
        source,
        0.0,
        1.0,
    )
    sustain_s = _as_non_negative(
        trigger.get("sustain_s", defaults.trigger_sustain_s),
        f"{EPISODE_FILE}.trigger.sustain_s",
        source,
    )
    peak_valence = _as_float_in(
        peak.get("valence_abs_min", defaults.peak_valence_abs_min),
        f"{EPISODE_FILE}.peak.valence_abs_min",
        source,
        0.0,
        1.0,
    )
    peak_arousal = _as_float_in(
        peak.get("arousal_min", defaults.peak_arousal_min),
        f"{EPISODE_FILE}.peak.arousal_min",
        source,
        0.0,
        1.0,
    )
    peak_hold = _as_non_negative(
        peak.get("hold_s", defaults.peak_hold_s), f"{EPISODE_FILE}.peak.hold_s", source
    )
    quiet_s = _as_non_negative(
        data.get("quiet_s", defaults.quiet_s), f"{EPISODE_FILE}.quiet_s", source
    )
    end_s = _as_non_negative(
        data.get("end_s", defaults.end_s), f"{EPISODE_FILE}.end_s", source
    )
    if end_s <= quiet_s:
        raise ConfigError(
            f"{EPISODE_FILE}.end_s({end_s}) 必须大于 quiet_s({quiet_s})",
            source=source,
            field_name="end_s",
        )
    half_life_s = _as_positive(
        data.get("half_life_s", defaults.half_life_s), f"{EPISODE_FILE}.half_life_s", source
    )
    merge_mode = merge.get("mode", defaults.merge_mode)
    if merge_mode not in MERGE_MODES:
        raise ConfigError(
            f"{EPISODE_FILE}.merge.mode 必须是 {MERGE_MODES} 之一，收到 {merge_mode!r}",
            source=source,
            field_name="merge.mode",
        )
    merge_window = _as_non_negative(
        merge.get("window_s", defaults.merge_window_s),
        f"{EPISODE_FILE}.merge.window_s",
        source,
    )
    merge_max_confidence = _as_float_in(
        merge.get("max_confidence", defaults.merge_max_confidence),
        f"{EPISODE_FILE}.merge.max_confidence",
        source,
        1e-9,
        1.0,
    )
    return EpisodeRules(
        confidence_min=confidence_min,
        trigger_sustain_s=sustain_s,
        peak_valence_abs_min=peak_valence,
        peak_arousal_min=peak_arousal,
        peak_hold_s=peak_hold,
        quiet_s=quiet_s,
        end_s=end_s,
        half_life_s=half_life_s,
        merge_mode=merge_mode,
        merge_window_s=merge_window,
        merge_max_confidence=merge_max_confidence,
    )


# ====================================================================== 版本合成
def _declared_version(document: Any) -> str:
    """取文档内声明的 ``config_version``（非字符串 / 空白视为未声明）。"""
    if not isinstance(document, Mapping):
        return ""
    value = document.get("config_version")
    return value.strip() if isinstance(value, str) else ""


def _compose_version(
    *,
    previous: AffectConfigSnapshot | None,
    declared: str,
    signature: str,
    revision: int,
) -> tuple[str, str]:
    """合成生效版本与来源：``declared``（人维护）/ ``bumped``（递增）/ ``hash``（内容指纹）。"""
    if previous is None:
        if declared:
            return declared, "declared"
        return f"auto-{signature[:12]}", "hash"
    if declared and declared != previous.declared_version:
        return declared, "declared"
    candidate = bump_version(previous.config_version, revision=revision)
    if candidate == previous.config_version:  # 防御：极端版本串仍保证严格递增
        candidate = f"{previous.config_version}-r{revision}"
    return candidate, "bumped"


__all__ = [
    "CONFIG_FILES",
    "DEFAULT_CONFIG_DIR",
    "DEFAULT_OWNER",
    "DEFAULT_PRESET",
    "DYNAMICS_FILE",
    "DYNAMICS_OWNERS",
    "EMOTION_MAPPING_FILE",
    "EPISODE_FILE",
    "MERGE_MODES",
    "MOTIVATION_NEED_IDS",
    "NEEDS_CATALOG_FILE",
    "AffectConfigLoader",
    "AffectConfigSnapshot",
    "ConfigError",
    "EmotionMapping",
    "EpisodeRules",
    "ReloadOutcome",
    "WordCoordinate",
    "bump_version",
    "load_affect_config",
    "read_documents",
    "resolve_config_dir",
]
