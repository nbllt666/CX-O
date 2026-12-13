"""T6b 动机动力学配置加载与热加载（对应 spec「可自定义动机动力学模型」）。

本模块把 T6a ``dynamics.py`` 的纯数学与「配置从哪来」解耦：只做文件读取、
结构校验、版本合成与热加载判定，不参与演化计算，也不触碰 CX-S 判定服务。

四份配置文档（同目录，全部可选；整目录缺失时回落到预设）：

``needs_catalog.json``
    需要目录：``{"config_version": str, "needs": [need, ...]}``；
    need 字段与 ``dynamics.NeedSpec`` 一一对应
    （``need_id`` / ``initial_value`` / ``setpoint`` / ``lo`` / ``hi`` /
    ``growth`` / ``decay`` / ``curve``；``id`` 与 ``initial`` 为读入别名）。
``dynamics.json``
    耦合矩阵 ``coupling``、冲量矩阵 ``impulse``、非线性开关
    （``coupling_mode`` / ``impulse_mode`` / ``growth_curve``）与非线性参数
    （``coupling_scale`` / ``impulse_scale`` / ``impulse_gain`` /
    ``logistic_k`` / ``capacity`` / ``max_abs_delta_per_step``）。
``emotion_mapping.json``
    情绪映射规则（预留，原样载入，T6c 消费；必须是 JSON 对象）。
``episode.json``
    episode 参数（预留，原样载入，T6c 消费；必须是 JSON 对象）。

口径：

* **非法即拒**：JSON 解析失败、未知键、取值越界、矩阵指向未知 need 均由
  ``validate_config`` / 本模块显式抛 ``DynamicsConfigError``；
  ``reload`` 捕获后**保留上一份可用配置**并记录原因，不静默 clamp。
* **热加载**：签名 = 逐文件 ``mtime_ns:size:sha256 前 16 位``，再整体 sha256；
  签名不变则不重建配置，签名变化才重读（不重启进程即生效）。
* **config_version**：优先取 ``dynamics.json.config_version``，其次
  ``needs_catalog.json.config_version``；均缺省时用 ``auto-<签名前 12 位>``
  （内容指纹，保证同内容同版本）。内容变了但版本号没变时置
  ``version_drift=True`` 并告警（版本号由人维护，不自动改写）。

配置面接入草案（``autonomy.motivation_v2``，因 ``extra="forbid"`` 暂不可写入）::

    "dynamics": {
      "enabled": true,
      "preset": "nonlinear",
      "config_dir": "server/autonomy/core/affect/data/dynamics",
      "hot_reload_enabled": true,
      "hot_reload_poll_s": 5,
      "on_invalid": "keep_last",
      "hooks": {"on_event_impulse": [], "on_decay": [], "on_emotion_map": []}
    }

四个子文档（needs_catalog / dynamics / emotion_mapping / episode）仍留在
``config_dir`` 内，不重复搬进 ``autonomy_config.json``；``config_version``
以文件内声明为准，避免配置面与文件面出现两个真相源。
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from .dynamics import (
    GROWTH_CURVES,
    NONLINEAR_MODES,
    DynamicsConfig,
    DynamicsConfigError,
    NeedSpec,
    resolve_preset,
    validate_config,
)

logger = logging.getLogger(__name__)

#: 默认配置目录（基于 ``__file__`` 绝对路径，禁止相对路径）。
DEFAULT_CONFIG_DIR = Path(__file__).resolve().parent / "data" / "dynamics"

#: 四份配置文档文件名（顺序即签名顺序，变更会让签名变化）。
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

#: 目录内无任何配置文档时的默认预设（spec：默认 nonlinear，可一键回退）。
DEFAULT_PRESET = "nonlinear"

#: needs 目录文档合法键（``metadata`` 为审计备注位）。
_NEEDS_DOC_KEYS = {"config_version", "schema_version", "description", "comment", "notes", "metadata", "needs"}
#: 单个 need 合法键（``id``/``initial`` 为读入别名）。
_NEED_KEYS = {
    "need_id",
    "id",
    "initial_value",
    "initial",
    "setpoint",
    "lo",
    "hi",
    "growth",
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
}


# ====================================================================== 数据结构
@dataclass(frozen=True)
class DynamicsConfigBundle:
    """一次成功加载的完整配置快照（配置 + 预留文档 + 版本 + 签名）。"""

    config: DynamicsConfig
    needs_catalog: Mapping[str, Any]
    dynamics: Mapping[str, Any]
    emotion_mapping: Mapping[str, Any]
    episode: Mapping[str, Any]
    signature: str
    revision: int
    config_dir: str
    files: Mapping[str, str] = field(default_factory=dict)
    version_components: Mapping[str, str] = field(default_factory=dict)
    version_drift: bool = False

    @property
    def config_version(self) -> str:
        """生效版本号（来自 ``DynamicsConfig.config_version``）。"""
        return self.config.config_version

    @property
    def needs(self) -> tuple[NeedSpec, ...]:
        """need 目录（与 ``config.needs`` 同一对象）。"""
        return self.config.needs


@dataclass(frozen=True)
class ReloadResult:
    """一次热加载检查的结果。

    Attributes:
        bundle: 结果快照（拒绝时为**旧配置**）。
        changed: 是否换上了新配置。
        rejected: 是否因非法配置被拒。
        reason: ``loaded`` / ``unchanged`` / ``reloaded`` / ``rejected_invalid``。
        error: 拒绝原因（合法时为空串）。
    """

    bundle: DynamicsConfigBundle
    changed: bool
    rejected: bool = False
    reason: str = "unchanged"
    error: str = ""


# ====================================================================== 路径与签名
def resolve_config_dir(config_dir: str | Path | None = None) -> Path:
    """解析配置目录为绝对路径；相对路径或含 ``..`` 一律拒绝（对齐 rules 路径口径）。"""
    raw = DEFAULT_CONFIG_DIR if config_dir in (None, "") else Path(config_dir)
    if not raw.is_absolute():
        raise DynamicsConfigError(f"动力学配置目录必须是绝对路径，收到 {raw}")
    if ".." in raw.parts:
        raise DynamicsConfigError(f"动力学配置目录禁止包含 '..'，收到 {raw}")
    return raw.resolve()


def compute_signature(config_dir: str | Path) -> tuple[str, dict[str, str]]:
    """计算目录签名，返回 ``(整体签名, {文件名: 单文件指纹})``。

    单文件指纹为 ``mtime_ns:size:sha256 前 16 位``（缺失记 ``absent``），
    因此「改内容」「换文件」都会让签名变化，不只是 mtime 抖动。
    """
    directory = Path(config_dir)
    digests: dict[str, str] = {}
    for name in CONFIG_FILES:
        path = directory / name
        try:
            stat = path.stat()
        except FileNotFoundError:
            digests[name] = "absent"
            continue
        except OSError as exc:
            digests[name] = f"unreadable:{type(exc).__name__}"
            continue
        try:
            payload = path.read_bytes()
        except OSError as exc:
            digests[name] = f"unreadable:{type(exc).__name__}"
            continue
        digest = hashlib.sha256(payload).hexdigest()[:16]
        digests[name] = f"{stat.st_mtime_ns}:{stat.st_size}:{digest}"
    joined = "|".join(f"{name}={digests[name]}" for name in CONFIG_FILES)
    signature = hashlib.sha256(joined.encode("utf-8")).hexdigest()
    return signature, digests


# ====================================================================== 加载器
class DynamicsConfigLoader:
    """动力学配置加载器：首次加载 + 按签名热加载 + 非法拒绝保旧。

    实例级状态（``current`` / ``errors``），无模块级可变全局；同一实例可被
    主循环反复 ``reload()``，签名不变时无文件重读、无对象重建。
    """

    def __init__(
        self,
        config_dir: str | Path | None = None,
        *,
        preset: str = DEFAULT_PRESET,
    ) -> None:
        self._dir = resolve_config_dir(config_dir)
        self._preset_name = preset
        self._preset = resolve_preset(preset)
        self._current: DynamicsConfigBundle | None = None
        self._last_error = ""
        self._errors: list[str] = []

    # ------------------------------------------------------------ 只读视图
    @property
    def config_dir(self) -> str:
        """配置目录（绝对路径字符串）。"""
        return str(self._dir)

    @property
    def preset_name(self) -> str:
        """无配置文档时使用的预设名。"""
        return self._preset_name

    @property
    def current(self) -> DynamicsConfigBundle | None:
        """当前生效快照；尚未加载时为 ``None``。"""
        return self._current

    @property
    def config(self) -> DynamicsConfig:
        """当前生效配置（未加载则先加载）。"""
        return self.load().config

    @property
    def last_error(self) -> str:
        """最近一次拒绝原因；无拒绝时为空串。"""
        return self._last_error

    @property
    def errors(self) -> tuple[str, ...]:
        """历次拒绝原因（只追加）。"""
        return tuple(self._errors)

    def signature(self) -> str:
        """当前磁盘签名（不加载配置）。"""
        return compute_signature(self._dir)[0]

    # ------------------------------------------------------------ 加载 / 热加载
    def load(self) -> DynamicsConfigBundle:
        """首次加载；已加载则直接返回当前快照（幂等）。

        Raises:
            DynamicsConfigError: 配置非法且没有可回退的旧配置。
        """
        if self._current is not None:
            return self._current
        signature, files = compute_signature(self._dir)
        bundle = self._build(signature, files, revision=1, previous=None)
        self._current = bundle
        return bundle

    def reload(self, *, force: bool = False) -> ReloadResult:
        """检查并热加载配置。

        Args:
            force: ``True`` 时即使签名不变也重建（用于显式重放配置）。

        Returns:
            ``ReloadResult``；非法配置时 ``rejected=True`` 且 ``bundle`` 为旧配置。

        Raises:
            DynamicsConfigError: 首次加载即非法（无可保留的旧配置）。
        """
        if self._current is None:
            return ReloadResult(self.load(), True, reason="loaded")

        signature, files = compute_signature(self._dir)
        if not force and signature == self._current.signature:
            return ReloadResult(self._current, False, reason="unchanged")

        try:
            bundle = self._build(
                signature,
                files,
                revision=self._current.revision + 1,
                previous=self._current,
            )
        except (DynamicsConfigError, ValueError, TypeError, OSError) as exc:
            message = f"{type(exc).__name__}: {exc}"
            self._last_error = message
            self._errors.append(message)
            logger.warning(
                "动力学配置非法，保留旧配置 revision=%s: %s",
                self._current.revision,
                message,
            )
            return ReloadResult(
                self._current,
                False,
                rejected=True,
                reason="rejected_invalid",
                error=message,
            )

        self._last_error = ""
        self._current = bundle
        if bundle.version_drift:
            logger.warning(
                "动力学配置内容已变但 config_version 未变（%s），revision=%s",
                bundle.config_version,
                bundle.revision,
            )
        return ReloadResult(bundle, True, reason="reloaded")

    # ------------------------------------------------------------ 内部实现
    def _build(
        self,
        signature: str,
        files: Mapping[str, str],
        *,
        revision: int,
        previous: DynamicsConfigBundle | None,
    ) -> DynamicsConfigBundle:
        """按磁盘文档构建快照（任何结构/取值非法都抛 ``DynamicsConfigError``）。"""
        documents = _load_documents(self._dir)
        needs_doc = documents[NEEDS_CATALOG_FILE]
        dynamics_doc = documents[DYNAMICS_FILE]
        emotion_doc = _reserved_document(documents[EMOTION_MAPPING_FILE], EMOTION_MAPPING_FILE)
        episode_doc = _reserved_document(documents[EPISODE_FILE], EPISODE_FILE)

        needs = _build_needs(needs_doc, self._preset)
        params, coupling, impulse = _build_dynamics_params(dynamics_doc, self._preset)
        config_version = _compose_config_version(dynamics_doc, needs_doc, signature)
        config = DynamicsConfig(
            config_version=config_version,
            needs=needs,
            coupling=coupling,
            impulse=impulse,
            **params,
        )
        validate_config(config)

        version_drift = bool(
            previous is not None
            and previous.signature != signature
            and previous.config_version == config_version
        )
        return DynamicsConfigBundle(
            config=config,
            needs_catalog=_as_mapping_or_empty(needs_doc),
            dynamics=_as_mapping_or_empty(dynamics_doc),
            emotion_mapping=emotion_doc,
            episode=episode_doc,
            signature=signature,
            revision=revision,
            config_dir=str(self._dir),
            files=dict(files),
            version_components=_version_components(dynamics_doc, needs_doc, self._preset),
            version_drift=version_drift,
        )


def load_dynamics_config(
    config_dir: str | Path | None = None,
    *,
    preset: str = DEFAULT_PRESET,
) -> DynamicsConfigBundle:
    """一次性加载配置目录（等价于新建 ``DynamicsConfigLoader(...).load()``）。"""
    return DynamicsConfigLoader(config_dir, preset=preset).load()


# ====================================================================== 文档读取
def _load_documents(config_dir: Path) -> dict[str, Any]:
    """读取四份文档；缺失记 ``None``，存在但不可解析则抛 ``DynamicsConfigError``。"""
    documents: dict[str, Any] = {}
    for name in CONFIG_FILES:
        path = config_dir / name
        if not path.exists():
            documents[name] = None
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise DynamicsConfigError(f"无法读取 {name}: {exc}") from exc
        try:
            documents[name] = json.loads(text)
        except json.JSONDecodeError as exc:
            raise DynamicsConfigError(f"{name} 不是合法 JSON: {exc}") from exc
    return documents


def _reserved_document(raw: Any, name: str) -> dict[str, Any]:
    """预留文档（emotion_mapping / episode）必须是 JSON 对象，缺失记空对象。"""
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise DynamicsConfigError(f"{name} 必须是 JSON 对象，收到 {type(raw).__name__}")
    return dict(raw)


def _as_mapping_or_empty(raw: Any) -> Mapping[str, Any]:
    """原始文档留存（非映射时留空，真正的类型校验由构建函数负责）。"""
    return dict(raw) if isinstance(raw, Mapping) else {}


# ====================================================================== 结构校验
def _require_mapping(value: Any, label: str) -> Mapping[str, Any]:
    """要求为 JSON 对象。"""
    if not isinstance(value, Mapping):
        raise DynamicsConfigError(f"{label} 必须是 JSON 对象，收到 {type(value).__name__}")
    return value


def _reject_unknown(data: Mapping[str, Any], allowed: set[str], label: str) -> None:
    """拒绝未知键（防止拼写错误被静默忽略）。"""
    unknown = sorted(str(key) for key in data if str(key) not in allowed)
    if unknown:
        raise DynamicsConfigError(f"{label} 含未知键 {unknown}，允许 {sorted(allowed)}")


def _as_float(value: Any, label: str) -> float:
    """要求为有限实数（``bool`` 不算数值）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise DynamicsConfigError(f"{label} 必须是数值，收到 {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise DynamicsConfigError(f"{label} 必须是有限值，收到 {value!r}")
    return number


def _as_curve(value: Any, label: str) -> str:
    """need 级曲线：``None``/空串表示继承配置级曲线。"""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise DynamicsConfigError(f"{label}.curve 必须是字符串，收到 {value!r}")
    if value and value not in GROWTH_CURVES:
        raise DynamicsConfigError(f"{label}.curve 必须是 {GROWTH_CURVES} 之一或空串，收到 {value!r}")
    return value


def _build_needs(raw: Any, preset: DynamicsConfig) -> tuple[NeedSpec, ...]:
    """构建 need 目录：文档缺失则继承预设目录。"""
    if raw is None:
        return preset.needs
    if isinstance(raw, list):
        entries: Any = raw
    elif isinstance(raw, Mapping):
        _reject_unknown(raw, _NEEDS_DOC_KEYS, NEEDS_CATALOG_FILE)
        entries = raw.get("needs")
        if entries is None:
            raise DynamicsConfigError(f"{NEEDS_CATALOG_FILE} 缺少 needs 列表")
    else:
        raise DynamicsConfigError(
            f"{NEEDS_CATALOG_FILE} 必须是 JSON 对象或列表，收到 {type(raw).__name__}"
        )

    if not isinstance(entries, list) or not entries:
        raise DynamicsConfigError(f"{NEEDS_CATALOG_FILE}.needs 必须是非空列表")

    specs: list[NeedSpec] = []
    for index, entry in enumerate(entries):
        label = f"{NEEDS_CATALOG_FILE}.needs[{index}]"
        mapping = _require_mapping(entry, label)
        _reject_unknown(mapping, _NEED_KEYS, label)
        need_id = mapping.get("need_id", mapping.get("id"))
        if not isinstance(need_id, str) or not need_id.strip():
            raise DynamicsConfigError(f"{label}.need_id 必须是非空字符串，收到 {need_id!r}")
        initial = mapping["initial_value"] if "initial_value" in mapping else mapping.get("initial")
        specs.append(
            NeedSpec(
                need_id=need_id,
                initial_value=_as_float(initial, f"{label}.initial_value"),
                setpoint=_as_float(mapping.get("setpoint"), f"{label}.setpoint"),
                lo=_as_float(mapping.get("lo"), f"{label}.lo"),
                hi=_as_float(mapping.get("hi"), f"{label}.hi"),
                growth=_as_float(mapping.get("growth"), f"{label}.growth"),
                decay=_as_float(mapping.get("decay"), f"{label}.decay"),
                curve=_as_curve(mapping.get("curve"), label),
            )
        )
    return tuple(specs)


def _build_dynamics_params(
    raw: Any,
    preset: DynamicsConfig,
) -> tuple[dict[str, float | str], dict[str, dict[str, float]], dict[str, dict[str, float]]]:
    """构建动力学参数、耦合矩阵与冲量矩阵；文档缺失则继承预设。"""
    defaults: dict[str, float | str] = {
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
        return defaults, {}, {}

    data = _require_mapping(raw, DYNAMICS_FILE)
    _reject_unknown(data, _DYNAMICS_DOC_KEYS, DYNAMICS_FILE)

    for key, allowed in (
        ("coupling_mode", NONLINEAR_MODES),
        ("impulse_mode", NONLINEAR_MODES),
        ("growth_curve", GROWTH_CURVES),
    ):
        if key not in data:
            continue
        value = data[key]
        if not isinstance(value, str) or value not in allowed:
            raise DynamicsConfigError(f"{DYNAMICS_FILE}.{key} 必须是 {allowed} 之一，收到 {value!r}")
        defaults[key] = value

    for key in (
        "coupling_scale",
        "impulse_scale",
        "impulse_gain",
        "logistic_k",
        "capacity",
        "max_abs_delta_per_step",
    ):
        if key in data:
            defaults[key] = _as_float(data[key], f"{DYNAMICS_FILE}.{key}")

    coupling = _build_matrix(data.get("coupling"), f"{DYNAMICS_FILE}.coupling")
    impulse = _build_matrix(data.get("impulse"), f"{DYNAMICS_FILE}.impulse")
    return defaults, coupling, impulse


def _build_matrix(raw: Any, label: str) -> dict[str, dict[str, float]]:
    """构建稀疏矩阵 ``{目标键: {源键/事件键: 权重}}``。"""
    if raw is None:
        return {}
    matrix = _require_mapping(raw, label)
    result: dict[str, dict[str, float]] = {}
    for row_key, row in matrix.items():
        row_label = f"{label}.{row_key}"
        if not isinstance(row_key, str) or not row_key.strip():
            raise DynamicsConfigError(f"{label} 的行键必须是非空字符串，收到 {row_key!r}")
        row_map = _require_mapping(row, row_label)
        result[row_key] = {
            str(column): _as_float(weight, f"{row_label}.{column}")
            for column, weight in row_map.items()
        }
    return result


# ====================================================================== 版本
def _declared_version(document: Any) -> str:
    """取文档内声明的 ``config_version``（非字符串/空白视为未声明）。"""
    if not isinstance(document, Mapping):
        return ""
    value = document.get("config_version")
    return value.strip() if isinstance(value, str) else ""


def _compose_config_version(dynamics_doc: Any, needs_doc: Any, signature: str) -> str:
    """合成生效版本：dynamics > needs > 内容指纹。"""
    dynamics_version = _declared_version(dynamics_doc)
    if dynamics_version:
        return dynamics_version
    needs_version = _declared_version(needs_doc)
    if needs_version:
        return needs_version
    return f"auto-{signature[:12]}"


def _version_components(
    dynamics_doc: Any,
    needs_doc: Any,
    preset: str,
) -> dict[str, str]:
    """记录版本来源（配置面与文件面比对用）。"""
    return {
        "dynamics": _declared_version(dynamics_doc),
        "needs_catalog": _declared_version(needs_doc),
        "preset": preset,
    }


__all__ = [
    "CONFIG_FILES",
    "DEFAULT_CONFIG_DIR",
    "DEFAULT_PRESET",
    "DYNAMICS_FILE",
    "DynamicsConfigBundle",
    "EMOTION_MAPPING_FILE",
    "EPISODE_FILE",
    "NEEDS_CATALOG_FILE",
    "ReloadResult",
    "DynamicsConfigLoader",
    "compute_signature",
    "load_dynamics_config",
    "resolve_config_dir",
]
