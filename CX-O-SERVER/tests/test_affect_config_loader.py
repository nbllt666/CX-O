"""T6b 配置加载与插件测试（对应 spec「可自定义动机动力学模型」「非线性动力学」）。

覆盖口径：

| 组 | 覆盖 |
|---|---|
| sample_data | 随包 ``affect/data`` 四份示例配置可加载，且与 ``dynamics`` 预设数值一致（needs/W/I/曲线/非线性参数） |
| four_documents | 四类配置各自改动都生效：needs 目录（含契约别名与追加新 need）、W/I 与曲线参数、情绪映射（词坐标/类别先验/规则）、episode（触发/峰值/半衰期/合并） |
| reject_invalid | 非法 JSON / 未知键 / 重复或缺失 need / 越界 / 未知名矩阵键 / 非法枚举 / episode 关系错乱等一律抛 ``ConfigError``，且**旧配置保留**；首载即非法直接抛错 |
| hot_reload | 改文件后不重启生效、签名不变不重建、``reload(path)`` 换目录、失败不动旧配置、快照不可变 |
| version | 声明版本优先、内容变版本递增、连续递增、改声明版本被采纳、无声明走内容指纹 |
| owner_preset | ``dynamics_owner`` 校验与切换、``preset`` 校验与 linear/nonlinear 切换、文件声明与参数冲突被拒 |
| plugins | 钩子覆盖默认、异常回退、越权（未知 need / 非映射 / 改 state 结构）被拒并记 ``plugin_error``、不阻断 ``step`` 主循环 |

运行：``& 'c:\\CX-O\\py311\\Scripts\\python.exe' -m pytest -q tests/test_affect_config_loader.py``
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from server.autonomy.core.affect.config_loader import (
    CONFIG_FILES,
    DEFAULT_CONFIG_DIR,
    DEFAULT_OWNER,
    DEFAULT_PRESET,
    DYNAMICS_FILE,
    EMOTION_MAPPING_FILE,
    EPISODE_FILE,
    MOTIVATION_NEED_IDS,
    NEEDS_CATALOG_FILE,
    AffectConfigLoader,
    ConfigError,
    EmotionMapping,
    EpisodeRules,
    bump_version,
    load_affect_config,
    read_documents,
    resolve_config_dir,
)
from server.autonomy.core.affect.dynamics import (
    HOOK_DECAY,
    HOOK_EMOTION_MAP,
    HOOK_EVENT_IMPULSE,
    PRESET_LINEAR,
    PRESET_NONLINEAR,
    HookContext,
    initial_state,
    step,
)
from server.autonomy.core.affect.plugins import (
    PLUGIN_ERROR_TYPE,
    PLUGIN_MISUSE_TYPE,
    AffectPluginRegistry,
    PluginRegistrationError,
    build_plugin_registry,
)


# ====================================================================== 构造助手
def need_entry(need_id: str, **overrides: Any) -> dict[str, Any]:
    """构造单个 need 文档条目（默认零增零衰，便于断言）。"""
    base: dict[str, Any] = {
        "need_id": need_id,
        "initial_value": 0.20,
        "setpoint": 0.20,
        "lo": 0.02,
        "hi": 1.0,
        "growth": 0.0,
        "decay": 0.0,
    }
    base.update(overrides)
    return base


def needs_catalog(entries: list[dict[str, Any]] | None = None, **doc: Any) -> dict[str, Any]:
    """构造 needs_catalog 文档（默认八维齐全）。"""
    body: dict[str, Any] = {
        "catalog_version": "draft-v1",
        "needs": entries if entries is not None else [need_entry(nid) for nid in MOTIVATION_NEED_IDS],
    }
    body.update(doc)
    return body


DEFAULT_DYNAMICS_DOC: dict[str, Any] = {
    "coupling_mode": "linear",
    "impulse_mode": "linear",
    "growth_curve": "linear",
    "coupling": {"curiosity": {"creative_drive": 0.10}},
    "impulse": {"curiosity": {"novelty": -0.20}},
}


def write_json(path: Path, payload: Any) -> Path:
    """把对象写成 UTF-8 JSON 文件。"""
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def make_dir(
    tmp_path: Path,
    *,
    needs: Any = "default",
    dynamics: Any = "default",
    emotion: Any = "absent",
    episode: Any = "absent",
    name: str = "cfg",
) -> Path:
    """在 ``tmp_path/name`` 写四份文档；``"default"`` 用内置样板，``"absent"`` 表示不落盘。"""
    directory = tmp_path / name
    directory.mkdir(parents=True, exist_ok=True)
    payloads = {
        NEEDS_CATALOG_FILE: needs_catalog() if needs == "default" else needs,
        DYNAMICS_FILE: DEFAULT_DYNAMICS_DOC if dynamics == "default" else dynamics,
        EMOTION_MAPPING_FILE: emotion,
        EPISODE_FILE: episode,
    }
    for filename, payload in payloads.items():
        if payload == "absent":
            continue
        if isinstance(payload, str):  # 直接写原始文本（用于非法 JSON 用例）
            (directory / filename).write_text(payload, encoding="utf-8")
            continue
        write_json(directory / filename, payload)
    return directory


class FakeClock:
    """每次调用前进 1 秒的伪时钟（用于断言 ``loaded_at`` 变化，不触真实 wall clock）。"""

    def __init__(self, start: float = 1_700_000_000.0) -> None:
        """从固定起点开始计时。"""
        self._seconds = start

    def __call__(self) -> datetime:
        """返回当前伪时间（UTC）。"""
        self._seconds += 1.0
        return datetime.fromtimestamp(self._seconds, tz=timezone.utc)


def make_loader(directory: Path, **kwargs: Any) -> AffectConfigLoader:
    """构造带伪时钟的加载器。"""
    kwargs.setdefault("clock", FakeClock())
    return AffectConfigLoader(directory, **kwargs)


def make_context(
    config: Any,
    state: Any,
    stage: str,
    *,
    default: dict[str, float] | None = None,
) -> HookContext:
    """构造钩子入参（values/default 取状态与给定默认值）。"""
    return HookContext(
        stage=stage,
        state=state,
        values=dict(state.needs),
        event={"novelty": 1.0},
        dt=0.5,
        config=config,
        default=dict(default or {}),
    )


# ====================================================================== 示例配置
class TestSampleData:
    """随包四份示例配置：可加载，且与 ``dynamics`` 预设默认一致。"""

    def test_default_dir_is_package_data(self) -> None:
        """默认目录指向包内 ``affect/data``（绝对路径，可移植）。"""
        assert DEFAULT_CONFIG_DIR.is_absolute()
        assert DEFAULT_CONFIG_DIR.name == "data"
        assert resolve_config_dir(None) == DEFAULT_CONFIG_DIR

    def test_sample_matches_nonlinear_defaults(self) -> None:
        """示例 needs/W/I/曲线/非线性参数与 ``PRESET_NONLINEAR`` 数值一致。"""
        snapshot = load_affect_config()
        assert snapshot.preset == DEFAULT_PRESET == "nonlinear"
        assert snapshot.dynamics_owner == DEFAULT_OWNER == "cx_o"
        assert snapshot.config.needs == PRESET_NONLINEAR.needs
        assert dict(snapshot.config.coupling) == dict(PRESET_NONLINEAR.coupling)
        assert dict(snapshot.config.impulse) == dict(PRESET_NONLINEAR.impulse)
        assert snapshot.config.coupling_mode == PRESET_NONLINEAR.coupling_mode == "tanh"
        assert snapshot.config.impulse_mode == PRESET_NONLINEAR.impulse_mode == "tanh"
        assert snapshot.config.growth_curve == PRESET_NONLINEAR.growth_curve == "logistic"
        for name in (
            "coupling_scale",
            "impulse_scale",
            "impulse_gain",
            "logistic_k",
            "capacity",
            "max_abs_delta_per_step",
        ):
            assert getattr(snapshot.config, name) == getattr(PRESET_NONLINEAR, name)

    def test_sample_emotion_mapping(self) -> None:
        """情绪映射示例：词坐标、类别先验、规则都载入并通过校验。"""
        snapshot = load_affect_config()
        mapping = snapshot.emotion_mapping
        assert isinstance(mapping, EmotionMapping)
        assert len(mapping.words) == 8
        assert mapping.coordinate("joy").valence == pytest.approx(0.85)
        assert mapping.coordinate("joy").arousal == pytest.approx(0.65)
        assert mapping.coordinate("joy").category == "joy"
        assert mapping.prior("joy") == pytest.approx(1.0)
        assert mapping.prior("未知类别") == pytest.approx(1.0)  # 未登记取 default
        assert [rule["rule_id"] for rule in mapping.rules] == [
            "nearest-neighbor-v1",
            "softmax-fallback-v1",
        ]

    def test_sample_episode_matches_reducer_defaults(self) -> None:
        """episode 示例的触发/静置/结束/半衰期与 ``reducer.ReducerConfig`` 默认值一致。"""
        snapshot = load_affect_config()
        assert snapshot.episode.confidence_min == pytest.approx(0.30)
        assert snapshot.episode.quiet_s == pytest.approx(60.0)
        assert snapshot.episode.end_s == pytest.approx(180.0)
        assert snapshot.episode.half_life_s == pytest.approx(30.0)
        assert snapshot.episode.merge_mode == "merge"
        assert snapshot.episode.peak_valence_abs_min == pytest.approx(0.05)
        assert snapshot.episode.merge_window_s == pytest.approx(60.0)
        assert snapshot.episode.reducer_overrides() == {
            "episode_start_confidence_min": 0.30,
            "episode_quiet_s": 60.0,
            "episode_end_s": 180.0,
            "episode_decay_half_life_s": 30.0,
        }

    def test_sample_audit_records_source_and_time(self) -> None:
        """快照记录版本来源、目录、逐文件指纹与加载时间。"""
        snapshot = load_affect_config()
        audit = snapshot.to_audit()
        assert audit["config_version"] == "motivation-dynamics-v2.0.0-draft-nonlinear"
        assert audit["version_source"] == "declared"
        assert audit["source"] == str(DEFAULT_CONFIG_DIR)
        assert set(audit["files"]) == set(CONFIG_FILES)
        assert all(value != "absent" for value in audit["files"].values())
        assert audit["need_ids"] == list(MOTIVATION_NEED_IDS)
        assert audit["emotion_words"] == 8
        assert datetime.fromisoformat(audit["loaded_at"]).tzinfo is not None


# ====================================================================== 四类配置
class TestFourDocuments:
    """四类配置各自改动都直接影响生效配置。"""

    def test_needs_catalog_changes(self, tmp_path: Path) -> None:
        """改 needs 条目（初值/设定点/上下限/增长率/衰减率/曲线）即时生效。"""
        directory = make_dir(tmp_path)
        entries = [need_entry(nid) for nid in MOTIVATION_NEED_IDS]
        entries[0] = need_entry("curiosity", initial_value=0.4, setpoint=0.55, lo=0.1, hi=0.9,
                                growth=0.07, decay=0.11, curve="exp")
        write_json(directory / NEEDS_CATALOG_FILE, needs_catalog(entries))

        spec = make_loader(directory).config.need_specs()["curiosity"]
        assert spec.initial_value == pytest.approx(0.4)
        assert spec.setpoint == pytest.approx(0.55)
        assert spec.lo == pytest.approx(0.1)
        assert spec.hi == pytest.approx(0.9)
        assert spec.growth == pytest.approx(0.07)
        assert spec.decay == pytest.approx(0.11)
        assert spec.curve == "exp"

    def test_needs_catalog_contract_aliases(self, tmp_path: Path) -> None:
        """接受契约别名 ``min_value``/``max_value``/``time_evolution_per_hour``/``homeostasis_target``。"""
        entries = [
            {
                "need_id": nid,
                "initial_value": 0.2,
                "min_value": 0.02,
                "max_value": 1.0,
                "time_evolution_per_hour": 0.03,
            }
            for nid in MOTIVATION_NEED_IDS
        ]
        entries[7] = {
            "need_id": "safety",
            "initial_value": 0.8,
            "min_value": 0.02,
            "max_value": 1.0,
            "time_evolution_per_hour": 0.0,
            "homeostasis_target": 0.75,
        }
        directory = make_dir(tmp_path, needs=needs_catalog(entries))
        specs = make_loader(directory).config.need_specs()
        assert specs["curiosity"].lo == pytest.approx(0.02)
        assert specs["curiosity"].hi == pytest.approx(1.0)
        assert specs["curiosity"].growth == pytest.approx(0.03)
        assert specs["curiosity"].decay == pytest.approx(0.0)  # 未给 decay → 0（不回退速率）
        assert specs["safety"].setpoint == pytest.approx(0.75)

    def test_needs_catalog_extensible(self, tmp_path: Path) -> None:
        """needs 目录可扩展：追加第 9 个 need 被接受并参与动力学。"""
        entries = [need_entry(nid) for nid in MOTIVATION_NEED_IDS]
        entries.append(need_entry("novelty_seek", initial_value=0.3, setpoint=0.3))
        directory = make_dir(tmp_path, needs=needs_catalog(entries))
        config = make_loader(directory).config
        assert [spec.need_id for spec in config.needs][-1] == "novelty_seek"
        assert config.need_specs()["novelty_seek"].initial_value == pytest.approx(0.3)

    def test_missing_contract_need_rejected_unless_relaxed(self, tmp_path: Path) -> None:
        """默认要求契约八维齐全；``require_contract_needs=False`` 时允许子集。"""
        entries = [need_entry("curiosity"), need_entry("safety")]
        directory = make_dir(
            tmp_path,
            needs=needs_catalog(entries),
            dynamics={"coupling_mode": "linear", "impulse_mode": "linear"},
        )
        with pytest.raises(ConfigError, match="缺少契约八维 need"):
            make_loader(directory).load()
        relaxed = make_loader(directory, require_contract_needs=False)
        assert [spec.need_id for spec in relaxed.config.needs] == ["curiosity", "safety"]

    def test_dynamics_document_changes(self, tmp_path: Path) -> None:
        """改 W / I / 曲线 / 非线性参数即时生效。"""
        dynamics = {
            "coupling_mode": "tanh",
            "impulse_mode": "tanh",
            "growth_curve": "logistic",
            "coupling_scale": 0.4,
            "impulse_scale": 0.6,
            "impulse_gain": 0.5,
            "logistic_k": 2.0,
            "capacity": 0.85,
            "max_abs_delta_per_step": 0.3,
            "coupling": {"social_need": {"belonging": 0.25}},
            "impulse": {"social_need": {"social_interaction": -0.45}},
        }
        directory = make_dir(tmp_path, dynamics=dynamics)
        config = make_loader(directory).config
        assert config.coupling_mode == "tanh"
        assert config.impulse_mode == "tanh"
        assert config.growth_curve == "logistic"
        assert config.coupling_scale == pytest.approx(0.4)
        assert config.impulse_scale == pytest.approx(0.6)
        assert config.impulse_gain == pytest.approx(0.5)
        assert config.logistic_k == pytest.approx(2.0)
        assert config.capacity == pytest.approx(0.85)
        assert config.max_abs_delta_per_step == pytest.approx(0.3)
        assert dict(config.coupling["social_need"]) == {"belonging": 0.25}
        assert dict(config.impulse["social_need"]) == {"social_interaction": -0.45}

    def test_emotion_mapping_document(self, tmp_path: Path) -> None:
        """情绪映射：词坐标 / 类别先验 / 规则随之变化。"""
        emotion = {
            "word_coordinates": {
                "awe": {"valence": 0.6, "arousal": 0.8, "category": "awe"},
                "boredom": {"valence": -0.2, "arousal": 0.05},
            },
            "category_priors": {"awe": 0.42},
            "rules": [{"rule_id": "power-law-v1", "then": {"selection": "power_law", "gamma": 1.5}}],
        }
        directory = make_dir(tmp_path, emotion=emotion)
        mapping = make_loader(directory).emotion_mapping
        assert mapping.words == ("awe", "boredom")
        assert mapping.coordinate("awe").category == "awe"
        assert mapping.coordinate("boredom").category == ""
        assert mapping.prior("awe") == pytest.approx(0.42)
        assert mapping.rules[0]["rule_id"] == "power-law-v1"

    def test_episode_document(self, tmp_path: Path) -> None:
        """episode：触发 / 峰值 / 半衰期 / 合并规则生效。"""
        episode = {
            "trigger": {"confidence_min": 0.45, "sustain_s": 2.5},
            "peak": {"valence_abs_min": 0.2, "arousal_min": 0.3, "hold_s": 1.5},
            "quiet_s": 90.0,
            "end_s": 300.0,
            "half_life_s": 12.0,
            "merge": {"mode": "overwrite", "window_s": 15.0, "max_confidence": 0.9},
        }
        directory = make_dir(tmp_path, episode=episode)
        rules = make_loader(directory).episode
        assert rules.confidence_min == pytest.approx(0.45)
        assert rules.trigger_sustain_s == pytest.approx(2.5)
        assert rules.peak_valence_abs_min == pytest.approx(0.2)
        assert rules.peak_arousal_min == pytest.approx(0.3)
        assert rules.peak_hold_s == pytest.approx(1.5)
        assert rules.quiet_s == pytest.approx(90.0)
        assert rules.end_s == pytest.approx(300.0)
        assert rules.half_life_s == pytest.approx(12.0)
        assert rules.merge_mode == "overwrite"
        assert rules.merge_window_s == pytest.approx(15.0)
        assert rules.merge_max_confidence == pytest.approx(0.9)
        assert rules.reducer_overrides()["episode_decay_half_life_s"] == pytest.approx(12.0)

    def test_absent_documents_fall_back_to_preset(self, tmp_path: Path) -> None:
        """四份文档全缺 → 完全回落 ``PRESET_NONLINEAR``（非线性默认）。"""
        directory = make_dir(
            tmp_path, needs="absent", dynamics="absent", emotion="absent", episode="absent"
        )
        snapshot = make_loader(directory).load()
        assert snapshot.config.needs == PRESET_NONLINEAR.needs
        assert snapshot.config.coupling_mode == "tanh"
        assert snapshot.config.growth_curve == "logistic"
        assert snapshot.emotion_mapping == EmotionMapping()
        assert snapshot.episode == EpisodeRules()
        assert snapshot.version_source == "hash"
        assert snapshot.config_version.startswith("auto-")


# ====================================================================== 非法拒绝
INVALID_CASES: list[tuple[str, str, Any]] = [
    ("bad_json", NEEDS_CATALOG_FILE, '{"needs": ['),
    ("unknown_doc_key", NEEDS_CATALOG_FILE, {"needs": [], "extra": 1}),
    (
        "unknown_need_key",
        NEEDS_CATALOG_FILE,
        needs_catalog([need_entry(nid, magic=1) for nid in MOTIVATION_NEED_IDS]),
    ),
    (
        "duplicate_need",
        NEEDS_CATALOG_FILE,
        needs_catalog([need_entry("curiosity") for _ in MOTIVATION_NEED_IDS]),
    ),
    (
        "lo_not_less_than_hi",
        NEEDS_CATALOG_FILE,
        needs_catalog([need_entry(nid, lo=0.5, hi=0.5) for nid in MOTIVATION_NEED_IDS]),
    ),
    (
        "initial_out_of_bounds",
        NEEDS_CATALOG_FILE,
        needs_catalog([need_entry(nid, initial_value=1.5) for nid in MOTIVATION_NEED_IDS]),
    ),
    (
        "unknown_coupling_need",
        DYNAMICS_FILE,
        {"coupling": {"nope": {"curiosity": 0.1}}},
    ),
    (
        "bad_mode_enum",
        DYNAMICS_FILE,
        {"coupling_mode": "sigmoid"},
    ),
    (
        "bad_growth_curve",
        DYNAMICS_FILE,
        {"growth_curve": "quadratic"},
    ),
    (
        "emotion_valence_out_of_range",
        EMOTION_MAPPING_FILE,
        {"word_coordinates": {"joy": {"valence": 2.0, "arousal": 0.5}}},
    ),
    (
        "emotion_word_unknown_key",
        EMOTION_MAPPING_FILE,
        {"word_coordinates": {"joy": {"valence": 0.5, "arousal": 0.5, "color": "red"}}},
    ),
    (
        "emotion_rule_without_id",
        EMOTION_MAPPING_FILE,
        {"rules": [{"when": {}}]},
    ),
    (
        "episode_end_not_after_quiet",
        EPISODE_FILE,
        {"quiet_s": 120.0, "end_s": 120.0},
    ),
    (
        "episode_negative_half_life",
        EPISODE_FILE,
        {"half_life_s": 0.0},
    ),
    (
        "episode_bad_merge_mode",
        EPISODE_FILE,
        {"merge": {"mode": "replace-all"}},
    ),
    (
        "episode_unknown_key",
        EPISODE_FILE,
        {"trigger": {"confidence_min": 0.3}, "mystery": True},
    ),
]


class TestRejectInvalid:
    """非法配置一律拒绝，且旧配置完整保留。"""

    @pytest.mark.parametrize("case_id,filename,payload", INVALID_CASES, ids=[c[0] for c in INVALID_CASES])
    def test_invalid_rejected_and_previous_kept(
        self, tmp_path: Path, case_id: str, filename: str, payload: Any
    ) -> None:
        """改坏任意一份文档 → reload 抛 ``ConfigError``，旧快照对象与版本保持不变。"""
        directory = make_dir(tmp_path)
        loader = make_loader(directory)
        before = loader.load()
        if isinstance(payload, str):
            (directory / filename).write_text(payload, encoding="utf-8")
        else:
            write_json(directory / filename, payload)

        with pytest.raises(ConfigError):
            loader.reload()

        assert loader.current is before
        assert loader.config is before.config
        assert loader.config_version == before.config_version
        assert loader.last_error
        assert filename in loader.last_error
        assert len(loader.errors) >= 1

    def test_try_reload_returns_old_without_raising(self, tmp_path: Path) -> None:
        """主循环友好的 ``try_reload``：拒绝时返回旧快照并标 ``rejected``。"""
        directory = make_dir(tmp_path)
        loader = make_loader(directory)
        before = loader.load()
        write_json(directory / DYNAMICS_FILE, {"coupling_mode": "sigmoid"})

        outcome = loader.try_reload()

        assert outcome.rejected is True
        assert outcome.changed is False
        assert outcome.reason == "rejected_invalid"
        assert outcome.snapshot is before
        assert "coupling_mode" in outcome.error

    def test_first_load_invalid_raises(self, tmp_path: Path) -> None:
        """首载即非法（无旧配置）直接抛错，不留半成品快照。"""
        directory = make_dir(tmp_path, dynamics={"impulse": {"curiosity": {"novelty": 5.0}}})
        loader = make_loader(directory)
        with pytest.raises(ConfigError):
            loader.load()
        assert loader.current is None
        assert loader.last_error

    def test_relative_and_parent_paths_rejected(self, tmp_path: Path) -> None:
        """相对路径与含 ``..`` 的目录被拒（对齐 rules 路径口径）。"""
        for bad in ("relative/cfg", "../escape", str(tmp_path / "a" / ".." / "b")):
            with pytest.raises(ConfigError):
                resolve_config_dir(bad)
        with pytest.raises(ConfigError):
            AffectConfigLoader("relative/cfg")


# ====================================================================== 热加载
class TestHotReload:
    """改文件即生效（不重启），签名不变不重建，失败不动旧配置。"""

    def test_reload_applies_changes_without_restart(self, tmp_path: Path) -> None:
        """改 W 权重后 ``reload`` 立即生效，旧快照对象保持不变（不可变/原子替换）。"""
        directory = make_dir(tmp_path)
        loader = make_loader(directory)
        before = loader.load()
        write_json(
            directory / DYNAMICS_FILE,
            {**DEFAULT_DYNAMICS_DOC, "coupling": {"curiosity": {"creative_drive": 0.42}}},
        )

        outcome = loader.reload()

        assert outcome.changed is True
        assert outcome.reason == "reloaded"
        after = outcome.snapshot
        assert after.config.coupling["curiosity"]["creative_drive"] == pytest.approx(0.42)
        assert before.config.coupling["curiosity"]["creative_drive"] == pytest.approx(0.10)
        assert loader.current is after
        assert after.signature != before.signature
        assert after.revision == before.revision + 1
        assert after.loaded_at != before.loaded_at

    def test_reload_unchanged_signature_is_noop(self, tmp_path: Path) -> None:
        """签名不变时 ``reload`` 不重建（同一对象），``force`` 时才重建。"""
        loader = make_loader(make_dir(tmp_path))
        before = loader.load()
        unchanged = loader.reload()
        assert unchanged.changed is False
        assert unchanged.reason == "unchanged"
        assert unchanged.snapshot is before

        forced = loader.reload(force=True)
        assert forced.changed is True
        assert forced.snapshot is not before
        assert forced.snapshot.revision == before.revision + 1

    def test_reload_switches_directory(self, tmp_path: Path) -> None:
        """``reload(path)`` 可换配置目录热切换（来源随之更新）。"""
        first = make_dir(tmp_path, name="cfg-a")
        second = make_dir(
            tmp_path,
            name="cfg-b",
            dynamics={**DEFAULT_DYNAMICS_DOC, "coupling_mode": "tanh", "impulse_mode": "tanh"},
        )
        loader = make_loader(first)
        assert loader.config.coupling_mode == "linear"

        outcome = loader.reload(second)

        assert outcome.changed is True
        assert loader.config_dir == str(second.resolve())
        assert outcome.snapshot.source == str(second.resolve())
        assert loader.config.coupling_mode == "tanh"

    def test_rejected_reload_keeps_directory(self, tmp_path: Path) -> None:
        """目标目录非法时既不换目录也不换配置。"""
        good = make_dir(tmp_path, name="good")
        bad = make_dir(tmp_path, name="bad", dynamics={"coupling_mode": "sigmoid"})
        loader = make_loader(good)
        before = loader.load()

        with pytest.raises(ConfigError):
            loader.reload(bad)

        assert loader.current is before
        assert loader.config_dir == str(good.resolve())

    def test_read_documents_signature_tracks_content(self, tmp_path: Path) -> None:
        """逐文件指纹与整体签名随内容变化（不是只看 mtime）。"""
        directory = make_dir(tmp_path)
        _, files_before, signature_before = read_documents(directory)
        write_json(directory / NEEDS_CATALOG_FILE, needs_catalog([need_entry("curiosity")]))
        _, files_after, signature_after = read_documents(directory)

        assert files_before[NEEDS_CATALOG_FILE] != files_after[NEEDS_CATALOG_FILE]
        assert files_before[EPISODE_FILE] == files_after[EPISODE_FILE] == "absent"
        assert signature_before != signature_after


# ====================================================================== 版本
class TestVersion:
    """``config_version`` 递增口径与来源标注。"""

    def test_declared_version_wins_on_first_load(self, tmp_path: Path) -> None:
        """首载取文档声明的版本，来源标 ``declared``。"""
        directory = make_dir(
            tmp_path, dynamics={**DEFAULT_DYNAMICS_DOC, "config_version": "cfg-v1.0.0"}
        )
        snapshot = make_loader(directory).load()
        assert snapshot.config_version == "cfg-v1.0.0"
        assert snapshot.declared_version == "cfg-v1.0.0"
        assert snapshot.version_source == "declared"

    def test_content_change_bumps_patch(self, tmp_path: Path) -> None:
        """内容变但声明版本没变 → patch 递增，连续两次严格递增。"""
        directory = make_dir(
            tmp_path, dynamics={**DEFAULT_DYNAMICS_DOC, "config_version": "cfg-v1.0.0"}
        )
        loader = make_loader(directory)
        first = loader.load()

        write_json(
            directory / DYNAMICS_FILE,
            {
                **DEFAULT_DYNAMICS_DOC,
                "config_version": "cfg-v1.0.0",
                "coupling": {"curiosity": {"creative_drive": 0.21}},
            },
        )
        second = loader.reload().snapshot
        assert second.config_version == "cfg-v1.0.1"
        assert second.version_source == "bumped"

        write_json(
            directory / DYNAMICS_FILE,
            {
                **DEFAULT_DYNAMICS_DOC,
                "config_version": "cfg-v1.0.0",
                "coupling": {"curiosity": {"creative_drive": 0.22}},
            },
        )
        third = loader.reload().snapshot
        assert third.config_version == "cfg-v1.0.2"
        assert first.config_version == "cfg-v1.0.0"
        assert [first, second, third] == sorted(
            [first, second, third], key=lambda item: item.config_version
        )

    def test_declared_version_change_is_adopted(self, tmp_path: Path) -> None:
        """人维护的版本号变化时直接采纳，不改写成 patch。"""
        directory = make_dir(
            tmp_path, dynamics={**DEFAULT_DYNAMICS_DOC, "config_version": "cfg-v1.0.0"}
        )
        loader = make_loader(directory)
        loader.load()
        write_json(
            directory / DYNAMICS_FILE,
            {**DEFAULT_DYNAMICS_DOC, "config_version": "cfg-v2.0.0", "capacity": 0.9},
        )
        snapshot = loader.reload().snapshot
        assert snapshot.config_version == "cfg-v2.0.0"
        assert snapshot.version_source == "declared"

    def test_hash_version_when_undeclared(self, tmp_path: Path) -> None:
        """无任何声明版本 → 内容指纹版本；内容变化后追加 revision 保证递增。"""
        directory = make_dir(tmp_path, needs=needs_catalog(), dynamics=DEFAULT_DYNAMICS_DOC)
        loader = make_loader(directory)
        first = loader.load()
        assert first.version_source == "hash"
        assert first.config_version == f"auto-{first.signature[:12]}"

        write_json(directory / DYNAMICS_FILE, {**DEFAULT_DYNAMICS_DOC, "capacity": 0.8})
        second = loader.reload().snapshot
        assert second.version_source == "bumped"
        assert second.config_version == f"{first.config_version}-r2"

    def test_bump_version_helper(self) -> None:
        """``bump_version`` 覆盖语义版本与无版本串两种形态。"""
        assert bump_version("1.2.3", revision=1) == "1.2.4"
        assert bump_version("v1.0.9-rc1", revision=1) == "v1.0.10-rc1"
        assert bump_version("motivation-dynamics-v2.0.0-draft", revision=1) == (
            "motivation-dynamics-v2.0.1-draft"
        )
        assert bump_version("auto-abc123", revision=4) == "auto-abc123-r4"


# ====================================================================== 归属与预设
class TestOwnerPreset:
    """``dynamics_owner``（cx_o / cx_s）与 ``preset``（linear / nonlinear）切换。"""

    def test_owner_default_and_validation(self, tmp_path: Path) -> None:
        """默认 owner 为 ``cx_o``；非法 owner 被拒。"""
        loader = make_loader(make_dir(tmp_path))
        assert loader.owner == "cx_o"
        assert loader.load().runs_dynamics_locally is True
        for bad in ("cx_x", "", "CX_O", None):
            with pytest.raises(ConfigError):
                AffectConfigLoader(make_dir(tmp_path, name=f"x-{bad}"), owner=bad)

    def test_set_owner_switches_and_bumps_version(self, tmp_path: Path) -> None:
        """``set_owner('cx_s')`` 生效、记录在快照并推进版本（配置面变更留痕）。"""
        loader = make_loader(make_dir(tmp_path))
        before = loader.load()
        outcome = loader.set_owner("cx_s")
        assert outcome.changed is True
        assert loader.owner == "cx_s"
        assert outcome.snapshot.dynamics_owner == "cx_s"
        assert outcome.snapshot.runs_dynamics_locally is False
        assert outcome.snapshot.config_version != before.config_version
        assert outcome.snapshot.to_audit()["dynamics_owner"] == "cx_s"

    def test_owner_declaration_in_document_must_match(self, tmp_path: Path) -> None:
        """dynamics.json 声明 owner 与加载器参数一致才放行（单一真相源）。"""
        matching = make_dir(
            tmp_path, name="match", dynamics={**DEFAULT_DYNAMICS_DOC, "dynamics_owner": "cx_o"}
        )
        assert make_loader(matching).load().dynamics_owner == "cx_o"

        conflicting = make_dir(
            tmp_path, name="conflict", dynamics={**DEFAULT_DYNAMICS_DOC, "dynamics_owner": "cx_s"}
        )
        with pytest.raises(ConfigError, match="dynamics_owner"):
            make_loader(conflicting).load()

    def test_preset_validation_and_switch(self, tmp_path: Path) -> None:
        """空目录下 preset 决定缺省曲线；``set_preset`` 一键回退 linear。"""
        directory = make_dir(
            tmp_path, needs="absent", dynamics="absent", emotion="absent", episode="absent"
        )
        loader = make_loader(directory)
        before = loader.load()
        assert before.preset == "nonlinear"
        assert before.config.coupling_mode == "tanh"
        assert before.config.impulse_mode == "tanh"
        assert before.config.growth_curve == "logistic"

        outcome = loader.set_preset("linear")
        assert loader.preset_name == "linear"
        assert outcome.snapshot.preset == "linear"
        assert outcome.snapshot.config.coupling_mode == PRESET_LINEAR.coupling_mode == "linear"
        assert outcome.snapshot.config.impulse_mode == "linear"
        assert outcome.snapshot.config.growth_curve == "linear"
        assert outcome.snapshot.config.needs == PRESET_LINEAR.needs
        assert outcome.snapshot.config_version != before.config_version

    def test_preset_validation_rejects_unknown(self, tmp_path: Path) -> None:
        """未知 preset 在构造与切换时都被拒（不静默回落）。"""
        directory = make_dir(tmp_path)
        with pytest.raises(ConfigError, match="preset"):
            AffectConfigLoader(directory, preset="cubic")
        loader = make_loader(directory)
        loader.load()
        with pytest.raises(ConfigError, match="preset"):
            loader.set_preset("cubic")

    def test_preset_declaration_conflict_rejected(self, tmp_path: Path) -> None:
        """dynamics.json 声明的 preset 与加载器参数冲突时拒绝。"""
        directory = make_dir(
            tmp_path, dynamics={**DEFAULT_DYNAMICS_DOC, "preset": "linear"}
        )
        with pytest.raises(ConfigError, match="preset"):
            make_loader(directory, preset="nonlinear").load()
        assert make_loader(directory, preset="linear").load().preset == "linear"

    def test_owner_and_preset_are_audited(self, tmp_path: Path) -> None:
        """审计字典同时含 owner 与 preset（供 API/UI 展示与回放比对）。"""
        loader = make_loader(make_dir(tmp_path))
        loader.set_owner("cx_s")
        audit = loader.load().to_audit()
        assert audit["dynamics_owner"] == "cx_s"
        assert audit["preset"] == "nonlinear"


# ====================================================================== 插件
class TestPlugins:
    """插件钩子：只在声明阶段生效、异常回退默认、越权被拒、不阻断主循环。"""

    def _config_and_state(self, tmp_path: Path) -> tuple[Any, Any]:
        """取一份可用配置与初始状态。"""
        config = make_loader(make_dir(tmp_path)).config
        return config, initial_state(config)

    def test_impulse_hook_overrides_default(self, tmp_path: Path) -> None:
        """``on_event_impulse`` 钩子返回的冲量覆盖默认值。"""
        config, state = self._config_and_state(tmp_path)
        registry = AffectPluginRegistry()
        registry.register_hook(HOOK_EVENT_IMPULSE, lambda ctx: {"curiosity": 0.5})

        context = make_context(
            config, state, HOOK_EVENT_IMPULSE, default={"curiosity": 0.0, "social_need": 0.0}
        )
        merged = registry.run(HOOK_EVENT_IMPULSE, context, default=context.default)

        assert merged["curiosity"] == pytest.approx(0.5)
        assert merged["social_need"] == pytest.approx(0.0)  # 未声明的键保持默认
        assert registry.plugin_errors == ()
        assert [item.applied for item in registry.outcomes] == [True]

    def test_decay_hook_overrides_default(self, tmp_path: Path) -> None:
        """``on_decay`` 钩子返回的衰减速率覆盖默认值。"""
        config, state = self._config_and_state(tmp_path)
        registry = AffectPluginRegistry()
        registry.register_hook(HOOK_DECAY, lambda ctx: {"fatigue": 0.02})
        context = make_context(config, state, HOOK_DECAY, default={"fatigue": 0.08})

        assert registry.run(HOOK_DECAY, context, default=context.default)["fatigue"] == pytest.approx(0.02)

    def test_hook_returning_none_keeps_default(self, tmp_path: Path) -> None:
        """返回 ``None`` 表示不参与，默认值原样保留。"""
        config, state = self._config_and_state(tmp_path)
        registry = AffectPluginRegistry()
        registry.register_hook(HOOK_EVENT_IMPULSE, lambda ctx: None)
        context = make_context(config, state, HOOK_EVENT_IMPULSE, default={"curiosity": 0.11})

        assert registry.run(HOOK_EVENT_IMPULSE, context, default=context.default) == {
            "curiosity": 0.11
        }
        assert registry.plugin_errors == ()

    def test_hook_exception_falls_back_and_is_recorded(self, tmp_path: Path) -> None:
        """钩子抛异常 → 该钩子回退默认、记 ``plugin_error``，其它钩子照常生效。"""
        config, state = self._config_and_state(tmp_path)

        def boom(context: HookContext) -> dict[str, float]:
            raise RuntimeError("插件炸了")

        registry = AffectPluginRegistry()
        registry.register_hook(HOOK_EVENT_IMPULSE, boom, name="boom")
        registry.register_hook(HOOK_EVENT_IMPULSE, lambda ctx: {"social_need": 0.3}, name="good")
        context = make_context(config, state, HOOK_EVENT_IMPULSE, default={"curiosity": 0.0})

        merged = registry.run(HOOK_EVENT_IMPULSE, context, default=context.default)

        assert merged["curiosity"] == pytest.approx(0.0)  # 异常钩子的键回退默认
        assert merged["social_need"] == pytest.approx(0.3)  # 其它钩子不受影响
        errors = registry.plugin_errors
        assert len(errors) == 1
        assert errors[0].kind == PLUGIN_ERROR_TYPE
        assert errors[0].hook_name == "boom"
        assert "RuntimeError" in errors[0].reason
        assert errors[0].to_dict()["type"] == PLUGIN_ERROR_TYPE

    def test_unknown_need_key_rejected(self, tmp_path: Path) -> None:
        """钩子返回未声明的 need 键 → 整条丢弃并记录。"""
        config, state = self._config_and_state(tmp_path)
        registry = AffectPluginRegistry()
        registry.register_hook(HOOK_EVENT_IMPULSE, lambda ctx: {"not_a_need": 0.4})
        context = make_context(config, state, HOOK_EVENT_IMPULSE, default={"curiosity": 0.0})

        merged = registry.run(HOOK_EVENT_IMPULSE, context, default=context.default)

        assert "not_a_need" not in merged
        assert registry.plugin_errors[0].kind == PLUGIN_ERROR_TYPE
        assert "未知 need" in registry.plugin_errors[0].reason

    def test_non_mapping_result_rejected(self, tmp_path: Path) -> None:
        """钩子返回非映射（列表 / 数字）→ 丢弃并记录。"""
        config, state = self._config_and_state(tmp_path)
        for bad in ([0.1, 0.2], 3.0, "curiosity"):
            registry = AffectPluginRegistry()
            registry.register_hook(HOOK_EVENT_IMPULSE, lambda ctx, bad=bad: bad)
            context = make_context(config, state, HOOK_EVENT_IMPULSE, default={"curiosity": 0.0})
            assert registry.run(HOOK_EVENT_IMPULSE, context, default=context.default) == {
                "curiosity": 0.0
            }
            assert registry.plugin_errors[0].kind == PLUGIN_ERROR_TYPE

    def test_negative_decay_rejected(self, tmp_path: Path) -> None:
        """``on_decay`` 返回负衰减速率 → 丢弃（衰减速率必须非负）。"""
        config, state = self._config_and_state(tmp_path)
        registry = AffectPluginRegistry()
        registry.register_hook(HOOK_DECAY, lambda ctx: {"fatigue": -0.5})
        context = make_context(config, state, HOOK_DECAY, default={"fatigue": 0.08})

        assert registry.run(HOOK_DECAY, context, default=context.default)["fatigue"] == pytest.approx(0.08)
        assert "非负" in registry.plugin_errors[0].reason

    def test_hook_cannot_mutate_values(self, tmp_path: Path) -> None:
        """钩子改 ``values`` 被只读映射拦下（``TypeError`` → 回退 + 记录）。"""
        config, state = self._config_and_state(tmp_path)

        def tamper(context: HookContext) -> dict[str, float]:
            context.values["curiosity"] = 0.99  # type: ignore[index]
            return {}

        registry = AffectPluginRegistry()
        registry.register_hook(HOOK_EVENT_IMPULSE, tamper)
        context = make_context(config, state, HOOK_EVENT_IMPULSE, default={"curiosity": 0.05})

        merged = registry.run(HOOK_EVENT_IMPULSE, context, default=context.default)

        assert merged["curiosity"] == pytest.approx(0.05)
        assert registry.plugin_errors[0].kind == PLUGIN_ERROR_TYPE
        assert "TypeError" in registry.plugin_errors[0].reason

    def test_hook_cannot_mutate_state_structure(self, tmp_path: Path) -> None:
        """钩子改 ``state.needs``（结构）被识别为越权，整阶段回退且调用方状态不变。"""
        config, state = self._config_and_state(tmp_path)
        original = dict(state.needs)

        def tamper(context: HookContext) -> dict[str, float]:
            context.state.needs["curiosity"] = 0.99  # type: ignore[index]
            return {"curiosity": 0.7}

        registry = AffectPluginRegistry()
        registry.register_hook(HOOK_EVENT_IMPULSE, tamper)
        context = make_context(config, state, HOOK_EVENT_IMPULSE, default={"curiosity": 0.05})

        merged = registry.run(HOOK_EVENT_IMPULSE, context, default=context.default)

        assert merged == {"curiosity": 0.05}  # 越权 → 整阶段回退默认，不采纳 0.7
        assert dict(state.needs) == original  # 调用方状态结构未被污染
        errors = registry.plugin_errors
        assert errors[-1].kind == PLUGIN_MISUSE_TYPE
        assert "越权" in errors[-1].reason

    def test_hook_cannot_mutate_config_matrices(self, tmp_path: Path) -> None:
        """钩子改耦合矩阵 W 被只读映射拦下，配置结构不变。"""
        config, state = self._config_and_state(tmp_path)

        def tamper(context: HookContext) -> dict[str, float]:
            context.config.coupling["curiosity"]["creative_drive"] = 0.9  # type: ignore[index]
            return {}

        registry = AffectPluginRegistry()
        registry.register_hook(HOOK_EVENT_IMPULSE, tamper)
        context = make_context(config, state, HOOK_EVENT_IMPULSE, default={"curiosity": 0.05})
        registry.run(HOOK_EVENT_IMPULSE, context, default=context.default)

        assert config.coupling["curiosity"]["creative_drive"] == pytest.approx(0.10)
        assert registry.plugin_errors[0].kind == PLUGIN_ERROR_TYPE

    def test_registration_validation(self, tmp_path: Path) -> None:
        """未知阶段与不可调用对象在注册时被拒。"""
        registry = AffectPluginRegistry()
        with pytest.raises(PluginRegistrationError, match="未知钩子阶段"):
            registry.register_hook("on_everything", lambda ctx: {})
        with pytest.raises(PluginRegistrationError, match="可调用"):
            registry.register_hook(HOOK_EVENT_IMPULSE, 42)  # type: ignore[arg-type]
        assert registry.plugin_errors == ()

    def test_duplicate_name_keeps_last(self, tmp_path: Path) -> None:
        """同名钩子后者覆盖前者（保留顺序位），不重复执行。"""
        config, state = self._config_and_state(tmp_path)
        registry = AffectPluginRegistry()
        registry.register_hook(HOOK_EVENT_IMPULSE, lambda ctx: {"curiosity": 0.1}, name="same")
        registry.register_hook(HOOK_EVENT_IMPULSE, lambda ctx: {"curiosity": 0.2}, name="same")
        assert registry.names(HOOK_EVENT_IMPULSE) == ("same",)

        context = make_context(config, state, HOOK_EVENT_IMPULSE, default={"curiosity": 0.0})
        assert registry.run(HOOK_EVENT_IMPULSE, context, default=context.default)["curiosity"] == pytest.approx(0.2)

    def test_emotion_map_hook(self, tmp_path: Path) -> None:
        """``on_emotion_map``（T6c 预留）可注册并按需执行。"""
        config, state = self._config_and_state(tmp_path)
        registry = AffectPluginRegistry()
        registry.register_hook(HOOK_EMOTION_MAP, lambda ctx: {"curiosity": {"word": "curious"}})
        context = make_context(config, state, HOOK_EMOTION_MAP, default={})

        result = registry.apply_emotion_map(context)
        assert result == {"curiosity": {"word": "curious"}}

    def test_build_registry_from_mapping(self, tmp_path: Path) -> None:
        """配置面装配入口：一次注册多阶段钩子（值可为单个或列表）。"""
        def impulse_a(context: HookContext) -> dict[str, float]:
            return {"curiosity": 0.1}

        def impulse_b(context: HookContext) -> dict[str, float]:
            return {"safety": 0.2}

        def decay(context: HookContext) -> dict[str, float]:
            return {"fatigue": 0.01}

        registry = build_plugin_registry(
            {HOOK_EVENT_IMPULSE: [impulse_a, impulse_b], HOOK_DECAY: decay}
        )
        assert registry.names(HOOK_EVENT_IMPULSE) == ("impulse_a", "impulse_b")
        assert registry.names(HOOK_DECAY) == ("decay",)
        assert registry.has(HOOK_EMOTION_MAP) is False

    def test_plugin_errors_drain(self, tmp_path: Path) -> None:
        """错误台账可整批取走（主循环按轮落审计）。"""
        config, state = self._config_and_state(tmp_path)
        registry = AffectPluginRegistry()
        registry.register_hook(HOOK_EVENT_IMPULSE, lambda ctx: 1 / 0)
        context = make_context(config, state, HOOK_EVENT_IMPULSE, default={})
        registry.run(HOOK_EVENT_IMPULSE, context, default=context.default)

        drained = registry.drain_errors()
        assert len(drained) == 1
        assert registry.plugin_errors == ()
        assert registry.last_error is None

    def test_hooks_do_not_block_step(self, tmp_path: Path) -> None:
        """钩子异常不影响 ``step`` 主循环：状态仍合法推进。"""
        config, state = self._config_and_state(tmp_path)
        registry = AffectPluginRegistry()
        registry.register_hook(HOOK_EVENT_IMPULSE, lambda ctx: 1 / 0)
        registry.register_hook(HOOK_DECAY, lambda ctx: {"curiosity": 0.01})

        advanced = step(state, {"novelty": 1.0}, 0.5, config, hooks=registry.hooks)

        assert advanced.step_index == state.step_index + 1
        assert set(advanced.needs) == set(state.needs)
        assert all(0.0 <= value <= 1.0 for value in advanced.needs.values())
        assert advanced.config_version == config.config_version
        assert registry.plugin_errors[0].kind == PLUGIN_ERROR_TYPE

    def test_step_path_protects_state_structure(self, tmp_path: Path) -> None:
        """经 ``step(hooks=registry.hooks)`` 调用时护栏同样生效：调用方状态不被改写。"""
        config, state = self._config_and_state(tmp_path)
        original = dict(state.needs)

        def tamper(context: HookContext) -> dict[str, float]:
            context.state.needs["curiosity"] = 0.99  # type: ignore[index]
            return {"curiosity": 0.7}

        registry = AffectPluginRegistry()
        registry.register_hook(HOOK_EVENT_IMPULSE, tamper)

        advanced = step(state, {"novelty": 1.0}, 0.5, config, hooks=registry.hooks)

        assert dict(state.needs) == original  # 入参状态结构未被污染
        assert advanced.value("curiosity") != pytest.approx(0.99)
        assert registry.plugin_errors[-1].kind == PLUGIN_MISUSE_TYPE

    def test_working_hook_changes_step_output(self, tmp_path: Path) -> None:
        """生效钩子确实改变 ``step`` 输出（不是只记录不生效）。"""
        config, state = self._config_and_state(tmp_path)
        baseline = step(state, {"novelty": 1.0}, 0.5, config)

        registry = AffectPluginRegistry()
        registry.register_hook(HOOK_EVENT_IMPULSE, lambda ctx: {"curiosity": 0.5})
        hooked = step(state, {"novelty": 1.0}, 0.5, config, hooks=registry.hooks)

        assert hooked.value("curiosity") != pytest.approx(baseline.value("curiosity"))
        assert hooked.value("curiosity") > baseline.value("curiosity")
        assert all(0.0 <= value <= 1.0 for value in hooked.needs.values())


# ====================================================================== 综合
class TestEndToEnd:
    """加载 → 热加载 → 插件 → 推进 的串联闭环。"""

    def test_reload_then_hook_then_step(self, tmp_path: Path) -> None:
        """改配置热加载后再挂插件推进：版本进入状态，钩子生效且越权不落地。"""
        directory = make_dir(tmp_path)
        loader = make_loader(directory)
        loader.load()
        write_json(
            directory / DYNAMICS_FILE,
            {**DEFAULT_DYNAMICS_DOC, "config_version": "cfg-v1.0.0", "impulse_gain": 0.5},
        )
        snapshot = loader.reload().snapshot
        assert snapshot.config.impulse_gain == pytest.approx(0.5)
        assert snapshot.config_version == "cfg-v1.0.0"

        registry = AffectPluginRegistry()
        registry.register_hook(HOOK_DECAY, lambda ctx: {"fatigue": 0.03})
        state = initial_state(snapshot.config)
        advanced = step(state, {"novelty": 1.0}, 0.5, snapshot.config, hooks=registry.hooks)

        assert advanced.config_version == snapshot.config_version
        assert advanced.value("fatigue") == pytest.approx(state.value("fatigue"))
        assert registry.plugin_errors == ()
