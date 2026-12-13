"""T6b 动机动力学配置与插件测试。

覆盖口径（对应任务 4) 的五项要求）：

| 组 | 覆盖 |
|---|---|
| four_documents | needs 目录 / 耦合矩阵 / 冲量矩阵 / 曲线与非线性参数四类改动生效；情绪映射与 episode 预留文档原样载入 |
| hot_reload | 不重启进程生效、签名不变不重建、目录后建也能接上 |
| reject_keep_last | 非法 JSON / 非法枚举 / 未知 need / 未知键被拒，旧配置保留并记录原因；首载非法直接抛错 |
| hooks | 冲量/衰减钩子覆盖默认、异常与非法返回回退并记录、多钩子后者覆盖、情绪映射钩子预留 |
| version | 显式版本优先级、版本变化、内容指纹、内容变而版本不变告警 |
| path | 相对路径与 ``..`` 被拒 |

运行：``& 'c:\\CX-O\\py311\\Scripts\\python.exe' -m pytest -q tests/test_affect_dynamics_config.py``
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from server.autonomy.core.affect.dynamics import (
    HOOK_DECAY,
    HOOK_EMOTION_MAP,
    HOOK_EVENT_IMPULSE,
    PRESET_NONLINEAR,
    DynamicsConfigError,
    DynamicsHooks,
    HookContext,
    initial_state,
    step,
)
from server.autonomy.core.affect.dynamics_config import (
    DYNAMICS_FILE,
    EMOTION_MAPPING_FILE,
    EPISODE_FILE,
    NEEDS_CATALOG_FILE,
    DynamicsConfigLoader,
    compute_signature,
    load_dynamics_config,
    resolve_config_dir,
)

TOL = 1e-9


# ====================================================================== 构造助手
def need(need_id: str, **overrides: Any) -> dict[str, Any]:
    """构造单个 need 文档条目（默认零增零衰）。"""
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


def needs_doc(*entries: dict[str, Any], version: str | None = "needs-v1") -> dict[str, Any]:
    """构造 needs_catalog 文档（``version=None`` 表示不声明版本）。"""
    doc: dict[str, Any] = {"needs": list(entries)}
    if version is not None:
        doc["config_version"] = version
    return doc


def dynamics_doc(**overrides: Any) -> dict[str, Any]:
    """构造 dynamics 文档（线性、零耦合、零冲量基线）。"""
    base: dict[str, Any] = {
        "config_version": "dyn-v1",
        "coupling_mode": "linear",
        "impulse_mode": "linear",
        "growth_curve": "linear",
        "coupling_scale": 0.25,
        "impulse_scale": 0.5,
        "impulse_gain": 1.0,
        "logistic_k": 1.0,
        "capacity": 0.90,
        "max_abs_delta_per_step": 0.50,
        "coupling": {},
        "impulse": {},
    }
    base.update(overrides)
    return base


def write_documents(directory: Path, **documents: Any) -> Path:
    """把给定文档写入目录（键为文件名，值为可 JSON 序列化对象）。"""
    directory.mkdir(parents=True, exist_ok=True)
    for name, document in documents.items():
        if document is not None:
            (directory / name).write_text(
                json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8"
            )
    return directory


def write_raw(directory: Path, name: str, text: str) -> None:
    """写入原始文本（用于构造非法 JSON）。"""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / name).write_text(text, encoding="utf-8")


def boot(tmp_path: Path, **documents: Any) -> DynamicsConfigLoader:
    """写入文档并返回已加载的加载器。"""
    write_documents(tmp_path, **documents)
    loader = DynamicsConfigLoader(tmp_path)
    loader.load()
    return loader


# ====================================================================== 四类配置改动
def test_needs_catalog_change_takes_effect(tmp_path: Path) -> None:
    """needs 目录改动生效：初值与增长率来自文件，而非内置预设。"""
    loader = boot(
        tmp_path,
        **{
            NEEDS_CATALOG_FILE: needs_doc(need("curiosity", initial_value=0.50, growth=0.10)),
            DYNAMICS_FILE: dynamics_doc(),
        },
    )
    config = loader.config
    assert tuple(spec.need_id for spec in config.needs) == ("curiosity",)
    assert config.needs[0].growth == pytest.approx(0.10)

    state = initial_state(config)
    assert state.value("curiosity") == pytest.approx(0.50)
    moved = step(state, None, 0.5, config)
    assert moved.value("curiosity") == pytest.approx(0.55)


def test_coupling_matrix_change_takes_effect(tmp_path: Path) -> None:
    """耦合矩阵改动生效：W 减半后同状态同 dt 的耦合增量随之减半。"""
    needs = (
        need("curiosity", initial_value=0.50, setpoint=0.20),
        need("social_need", initial_value=1.00, setpoint=0.20),
    )
    loader = boot(
        tmp_path,
        **{
            NEEDS_CATALOG_FILE: needs_doc(*needs),
            DYNAMICS_FILE: dynamics_doc(coupling={"curiosity": {"social_need": 0.50}}),
        },
    )
    config = loader.config
    state = initial_state(config)
    first = step(state, None, 1.0, config)
    assert first.value("curiosity") - 0.50 == pytest.approx(0.40)

    write_documents(
        tmp_path,
        **{
            DYNAMICS_FILE: dynamics_doc(
                coupling={"curiosity": {"social_need": 0.25}}, config_version="dyn-v2"
            )
        },
    )
    result = loader.reload()
    assert result.changed and not result.rejected
    second = step(state, None, 1.0, result.bundle.config)
    assert second.value("curiosity") - 0.50 == pytest.approx(0.20)


def test_impulse_matrix_change_takes_effect(tmp_path: Path) -> None:
    """冲量矩阵改动生效：事件键权重直接决定 dt=0 时的注入量。"""
    loader = boot(
        tmp_path,
        **{
            NEEDS_CATALOG_FILE: needs_doc(need("curiosity")),
            DYNAMICS_FILE: dynamics_doc(impulse={"curiosity": {"activity": 0.50}}),
        },
    )
    config = loader.config
    state = initial_state(config)
    assert step(state, {"activity": 1.0}, 0.0, config).value("curiosity") == pytest.approx(0.70)

    write_documents(
        tmp_path,
        **{
            DYNAMICS_FILE: dynamics_doc(
                impulse={"curiosity": {"activity": 0.20}}, config_version="dyn-v3"
            )
        },
    )
    result = loader.reload()
    assert result.changed
    assert step(state, {"activity": 1.0}, 0.0, result.bundle.config).value(
        "curiosity"
    ) == pytest.approx(0.40)


def test_curve_and_nonlinear_params_take_effect(tmp_path: Path) -> None:
    """曲线与非线性参数生效：logistic 被 capacity 收住，tanh 开关写入配置。"""
    loader = boot(
        tmp_path,
        **{
            NEEDS_CATALOG_FILE: needs_doc(need("curiosity", growth=0.50)),
            DYNAMICS_FILE: dynamics_doc(
                growth_curve="logistic",
                capacity=0.60,
                coupling_mode="tanh",
                impulse_mode="tanh",
                max_abs_delta_per_step=1.0,
            ),
        },
    )
    config = loader.config
    assert (config.coupling_mode, config.impulse_mode) == ("tanh", "tanh")
    assert config.growth_curve == "logistic"

    state = initial_state(config)
    for _ in range(2000):
        state = step(state, None, 0.01, config)
    assert state.value("curiosity") <= 0.60 + TOL
    assert state.value("curiosity") > 0.55


def test_emotion_mapping_and_episode_are_loaded_raw(tmp_path: Path) -> None:
    """情绪映射与 episode 预留文档原样载入（T6c 消费，本任务不解释语义）。"""
    emotion = {"mapping_version": 1, "rules": [{"word": "curious", "valence": 0.6}]}
    episode = {"trigger_threshold": 0.35, "half_life_s": 12}
    loader = boot(
        tmp_path,
        **{
            NEEDS_CATALOG_FILE: needs_doc(need("curiosity")),
            DYNAMICS_FILE: dynamics_doc(),
            EMOTION_MAPPING_FILE: emotion,
            EPISODE_FILE: episode,
        },
    )
    bundle = loader.current
    assert bundle is not None
    assert bundle.emotion_mapping == emotion
    assert bundle.episode == episode


def test_reserved_document_must_be_object(tmp_path: Path) -> None:
    """预留文档必须是 JSON 对象：列表被拒绝且旧配置保留。"""
    loader = boot(
        tmp_path,
        **{
            NEEDS_CATALOG_FILE: needs_doc(need("curiosity")),
            DYNAMICS_FILE: dynamics_doc(),
        },
    )
    write_documents(tmp_path, **{EMOTION_MAPPING_FILE: [1, 2, 3]})
    result = loader.reload()
    assert result.rejected and not result.changed
    assert "JSON 对象" in result.error
    assert loader.current is result.bundle


# ====================================================================== 热加载
def test_hot_reload_applies_without_restart(tmp_path: Path) -> None:
    """热加载：改文件后 reload 即生效，revision 递增，无需重建加载器。"""
    loader = boot(
        tmp_path,
        **{
            NEEDS_CATALOG_FILE: needs_doc(need("curiosity", growth=0.02)),
            DYNAMICS_FILE: dynamics_doc(),
        },
    )
    first = loader.current
    assert first is not None and first.revision == 1

    write_documents(
        tmp_path,
        **{NEEDS_CATALOG_FILE: needs_doc(need("curiosity", growth=0.20), version="needs-v2")},
    )
    result = loader.reload()
    assert result.changed and not result.rejected
    assert result.reason == "reloaded"
    assert result.bundle.revision == 2
    assert result.bundle.config.needs[0].growth == pytest.approx(0.20)
    assert loader.config is result.bundle.config


def test_reload_is_noop_when_signature_unchanged(tmp_path: Path) -> None:
    """签名不变时不重建配置（同一快照对象返回，避免无意义热替换）。"""
    loader = boot(
        tmp_path,
        **{
            NEEDS_CATALOG_FILE: needs_doc(need("curiosity")),
            DYNAMICS_FILE: dynamics_doc(),
        },
    )
    before = loader.current
    result = loader.reload()
    assert not result.changed and not result.rejected
    assert result.reason == "unchanged"
    assert result.bundle is before


def test_missing_directory_bootstraps_preset_then_accepts_files(tmp_path: Path) -> None:
    """目录不存在时回落预设（默认 nonlinear），目录后建后热加载接上。"""
    absent = tmp_path / "not_created_yet"
    loader = DynamicsConfigLoader(absent)
    bundle = loader.load()
    assert bundle.config.growth_curve == PRESET_NONLINEAR.growth_curve
    assert bundle.config.coupling_mode == PRESET_NONLINEAR.coupling_mode
    assert bundle.revision == 1

    write_documents(
        absent,
        **{
            NEEDS_CATALOG_FILE: needs_doc(need("curiosity")),
            DYNAMICS_FILE: dynamics_doc(growth_curve="linear", coupling_mode="linear"),
        },
    )
    result = loader.reload()
    assert result.changed
    assert tuple(spec.need_id for spec in result.bundle.config.needs) == ("curiosity",)


def test_signature_tracks_content_and_presence(tmp_path: Path) -> None:
    """签名随文件内容与存在性变化（mtime + 内容摘要）。"""
    write_documents(tmp_path, **{DYNAMICS_FILE: dynamics_doc()})
    first, digests = compute_signature(tmp_path)
    assert digests[NEEDS_CATALOG_FILE] == "absent"

    write_documents(tmp_path, **{NEEDS_CATALOG_FILE: needs_doc(need("curiosity"))})
    second, digests = compute_signature(tmp_path)
    assert second != first
    assert digests[NEEDS_CATALOG_FILE] != "absent"

    write_documents(tmp_path, **{DYNAMICS_FILE: dynamics_doc(capacity=0.80)})
    third, _ = compute_signature(tmp_path)
    assert third != second


# ====================================================================== 非法配置拒绝
def test_invalid_json_keeps_previous_config(tmp_path: Path) -> None:
    """坏 JSON 被拒：旧配置保留，原因记录，加载器不抛异常。"""
    loader = boot(
        tmp_path,
        **{
            NEEDS_CATALOG_FILE: needs_doc(need("curiosity")),
            DYNAMICS_FILE: dynamics_doc(),
        },
    )
    before = loader.current
    write_raw(tmp_path, DYNAMICS_FILE, "{not json")

    result = loader.reload()
    assert result.rejected and not result.changed
    assert result.reason == "rejected_invalid"
    assert result.bundle is before
    assert loader.current is before
    assert loader.last_error and "JSON" in loader.last_error
    assert len(loader.errors) == 1


def test_invalid_enum_keeps_previous_config(tmp_path: Path) -> None:
    """非法枚举（coupling_mode=relu）被拒，旧配置保留。"""
    loader = boot(
        tmp_path,
        **{
            NEEDS_CATALOG_FILE: needs_doc(need("curiosity")),
            DYNAMICS_FILE: dynamics_doc(),
        },
    )
    before = loader.current
    write_documents(tmp_path, **{DYNAMICS_FILE: dynamics_doc(coupling_mode="relu")})
    result = loader.reload()
    assert result.rejected
    assert "coupling_mode" in result.error
    assert result.bundle is before


def test_unknown_need_in_matrix_keeps_previous_config(tmp_path: Path) -> None:
    """矩阵指向未知 need 被拒（不静默丢弃行）。"""
    loader = boot(
        tmp_path,
        **{
            NEEDS_CATALOG_FILE: needs_doc(need("curiosity")),
            DYNAMICS_FILE: dynamics_doc(),
        },
    )
    before = loader.current
    write_documents(
        tmp_path,
        **{DYNAMICS_FILE: dynamics_doc(coupling={"curiosity": {"unknown": 0.1}})},
    )
    result = loader.reload()
    assert result.rejected
    assert "unknown" in result.error
    assert result.bundle is before


def test_unknown_key_keeps_previous_config(tmp_path: Path) -> None:
    """未知键（拼写错误）被拒，旧配置保留。"""
    loader = boot(
        tmp_path,
        **{
            NEEDS_CATALOG_FILE: needs_doc(need("curiosity")),
            DYNAMICS_FILE: dynamics_doc(),
        },
    )
    before = loader.current
    write_documents(tmp_path, **{DYNAMICS_FILE: dynamics_doc(coupling_mtx={})})
    result = loader.reload()
    assert result.rejected
    assert "未知键" in result.error
    assert result.bundle is before


def test_first_load_invalid_raises(tmp_path: Path) -> None:
    """无旧配置可保留时，首载非法直接抛 ``DynamicsConfigError``。"""
    write_raw(tmp_path, DYNAMICS_FILE, "[1, 2, 3]")
    loader = DynamicsConfigLoader(tmp_path)
    with pytest.raises(DynamicsConfigError):
        loader.load()


# ====================================================================== 插件钩子
def _single_need_config(loader: DynamicsConfigLoader):
    """取加载器中唯一 need 的配置（钩子测试共用）。"""
    return loader.config


def test_impulse_hook_overrides_default(tmp_path: Path) -> None:
    """冲量钩子按 need 覆盖默认冲量，并记录成功结果。"""
    loader = boot(
        tmp_path,
        **{
            NEEDS_CATALOG_FILE: needs_doc(need("curiosity")),
            DYNAMICS_FILE: dynamics_doc(impulse={"curiosity": {"activity": 0.10}}),
        },
    )
    config = _single_need_config(loader)
    seen: list[HookContext] = []

    def custom_impulse(context: HookContext) -> dict[str, float]:
        seen.append(context)
        return {"curiosity": 0.30}

    hooks = DynamicsHooks()
    name = hooks.register(HOOK_EVENT_IMPULSE, custom_impulse)
    assert name == "custom_impulse"
    records: list[Any] = []
    moved = step(
        initial_state(config), {"activity": 1.0}, 0.0, config, hooks=hooks, hook_log=records
    )
    assert moved.value("curiosity") == pytest.approx(0.50)
    assert seen and seen[0].default == {"curiosity": 0.10}
    assert [record.applied for record in records] == [True]
    assert records[0].need_ids == ("curiosity",)


def test_decay_hook_overrides_default(tmp_path: Path) -> None:
    """衰减钩子按 need 覆盖默认衰减速率。"""
    loader = boot(
        tmp_path,
        **{
            NEEDS_CATALOG_FILE: needs_doc(
                need("curiosity", initial_value=1.00, setpoint=0.20, decay=0.0)
            ),
            DYNAMICS_FILE: dynamics_doc(),
        },
    )
    config = _single_need_config(loader)

    hooks = DynamicsHooks()
    hooks.register(HOOK_DECAY, lambda context: {"curiosity": 0.50})
    moved = step(initial_state(config), None, 1.0, config, hooks=hooks)
    assert moved.value("curiosity") == pytest.approx(1.00 - 0.50 * 0.80)


def test_hook_exception_falls_back_and_records(tmp_path: Path) -> None:
    """钩子抛异常时回退默认并记录，主循环不被打断。"""
    loader = boot(
        tmp_path,
        **{
            NEEDS_CATALOG_FILE: needs_doc(need("curiosity")),
            DYNAMICS_FILE: dynamics_doc(impulse={"curiosity": {"activity": 0.10}}),
        },
    )
    config = _single_need_config(loader)

    def boom(context: HookContext) -> dict[str, float]:
        raise RuntimeError("插件炸了")

    hooks = DynamicsHooks()
    hooks.register(HOOK_EVENT_IMPULSE, boom)
    records: list[Any] = []
    moved = step(
        initial_state(config), {"activity": 1.0}, 0.0, config, hooks=hooks, hook_log=records
    )
    assert moved.value("curiosity") == pytest.approx(0.30)
    assert len(records) == 1
    assert records[0].fallback is True and records[0].applied is False
    assert "RuntimeError" in records[0].error


def test_hook_invalid_result_falls_back(tmp_path: Path) -> None:
    """钩子返回未知 need 时整体丢弃该钩子贡献并记录（不污染状态）。"""
    loader = boot(
        tmp_path,
        **{
            NEEDS_CATALOG_FILE: needs_doc(need("curiosity")),
            DYNAMICS_FILE: dynamics_doc(impulse={"curiosity": {"activity": 0.10}}),
        },
    )
    config = _single_need_config(loader)
    hooks = DynamicsHooks()
    hooks.register(HOOK_EVENT_IMPULSE, lambda context: {"unknown": 9.0})
    records: list[Any] = []
    moved = step(
        initial_state(config), {"activity": 1.0}, 0.0, config, hooks=hooks, hook_log=records
    )
    assert moved.value("curiosity") == pytest.approx(0.30)
    assert records[0].fallback is True
    assert "未知 need" in records[0].error


def test_multiple_hooks_later_overrides_earlier(tmp_path: Path) -> None:
    """同名覆盖与顺序合并：后注册钩子在同一 need 键上覆盖先注册者。"""
    loader = boot(
        tmp_path,
        **{
            NEEDS_CATALOG_FILE: needs_doc(need("curiosity")),
            DYNAMICS_FILE: dynamics_doc(),
        },
    )
    config = _single_need_config(loader)
    hooks = DynamicsHooks()
    hooks.register(HOOK_EVENT_IMPULSE, lambda context: {"curiosity": 0.10}, name="first")
    hooks.register(HOOK_EVENT_IMPULSE, lambda context: {"curiosity": 0.40}, name="second")
    assert hooks.names(HOOK_EVENT_IMPULSE) == ("first", "second")

    moved = step(initial_state(config), {"activity": 1.0}, 0.0, config, hooks=hooks)
    assert moved.value("curiosity") == pytest.approx(0.60)

    hooks.register(HOOK_EVENT_IMPULSE, lambda context: {"curiosity": 0.25}, name="first")
    assert hooks.names(HOOK_EVENT_IMPULSE) == ("first", "second")
    moved = step(initial_state(config), {"activity": 1.0}, 0.0, config, hooks=hooks)
    assert moved.value("curiosity") == pytest.approx(0.60)


def test_hook_registration_guards(tmp_path: Path) -> None:
    """非法阶段 / 不可调用对象被拒；注销返回是否命中。"""
    hooks = DynamicsHooks()
    with pytest.raises(DynamicsConfigError):
        hooks.register("on_tick", lambda context: None)
    with pytest.raises(DynamicsConfigError):
        hooks.register(HOOK_EVENT_IMPULSE, "not-callable")  # type: ignore[arg-type]
    assert hooks.unregister(HOOK_EVENT_IMPULSE, "missing") is False

    name = hooks.register(HOOK_EVENT_IMPULSE, lambda context: None)
    assert hooks.unregister(HOOK_EVENT_IMPULSE, name) is True
    assert hooks.names(HOOK_EVENT_IMPULSE) == ()


def test_emotion_map_hook_is_reserved_and_not_called_by_step(tmp_path: Path) -> None:
    """情绪映射钩子预留：可独立调用，``step`` 不触发它。"""
    loader = boot(
        tmp_path,
        **{
            NEEDS_CATALOG_FILE: needs_doc(need("curiosity")),
            DYNAMICS_FILE: dynamics_doc(),
        },
    )
    config = _single_need_config(loader)
    hooks = DynamicsHooks()
    hooks.register(HOOK_EMOTION_MAP, lambda context: {"curiosity": "curious"})
    records: list[Any] = []

    step(initial_state(config), None, 0.1, config, hooks=hooks, hook_log=records)
    assert records == []

    context = HookContext(
        stage=HOOK_EMOTION_MAP,
        state=initial_state(config),
        values={"curiosity": 0.20},
        event={},
        dt=0.0,
        config=config,
        default={},
    )
    assert hooks.apply_emotion_map(context, records) == {"curiosity": "curious"}
    assert records and records[-1].applied is True


# ====================================================================== config_version
def test_explicit_version_wins_and_propagates_to_state(tmp_path: Path) -> None:
    """dynamics 文档版本优先于 needs 文档版本，并进入状态。"""
    loader = boot(
        tmp_path,
        **{
            NEEDS_CATALOG_FILE: needs_doc(need("curiosity"), version="needs-v1"),
            DYNAMICS_FILE: dynamics_doc(config_version="dyn-v1"),
        },
    )
    bundle = loader.current
    assert bundle is not None
    assert bundle.config_version == "dyn-v1"
    assert bundle.version_components["dynamics"] == "dyn-v1"
    assert bundle.version_components["needs_catalog"] == "needs-v1"
    moved = step(initial_state(bundle.config), None, 0.0, bundle.config)
    assert moved.config_version == "dyn-v1"


def test_version_change_after_reload(tmp_path: Path) -> None:
    """版本号变化：热加载后配置与后续状态都带新版本。"""
    loader = boot(
        tmp_path,
        **{
            NEEDS_CATALOG_FILE: needs_doc(need("curiosity")),
            DYNAMICS_FILE: dynamics_doc(config_version="dyn-v1"),
        },
    )
    write_documents(tmp_path, **{DYNAMICS_FILE: dynamics_doc(config_version="dyn-v2")})
    result = loader.reload()
    assert result.changed
    assert result.bundle.config_version == "dyn-v2"
    state = step(initial_state(result.bundle.config), None, 0.0, result.bundle.config)
    assert state.config_version == "dyn-v2"


def test_auto_version_is_content_fingerprint(tmp_path: Path) -> None:
    """无显式版本时用内容指纹：同内容同版本，内容变化版本随之变化。"""
    write_documents(
        tmp_path,
        **{
            NEEDS_CATALOG_FILE: needs_doc(need("curiosity"), version=None),
            DYNAMICS_FILE: dynamics_doc(config_version=""),
        },
    )
    loader = DynamicsConfigLoader(tmp_path)
    bundle = loader.load()
    assert bundle.config_version.startswith("auto-")

    loader.reload()
    assert loader.config.config_version == bundle.config_version

    write_documents(
        tmp_path,
        **{NEEDS_CATALOG_FILE: needs_doc(need("curiosity", growth=0.05), version=None)},
    )
    result = loader.reload()
    assert result.changed
    assert result.bundle.config_version != bundle.config_version
    assert result.bundle.config_version.startswith("auto-")


def test_version_drift_is_flagged_when_content_changes_without_bump(tmp_path: Path) -> None:
    """内容变了但版本号未变：仍然生效，但标记 version_drift 供审计。"""
    loader = boot(
        tmp_path,
        **{
            NEEDS_CATALOG_FILE: needs_doc(need("curiosity", growth=0.02)),
            DYNAMICS_FILE: dynamics_doc(config_version="dyn-v1"),
        },
    )
    write_documents(
        tmp_path,
        **{NEEDS_CATALOG_FILE: needs_doc(need("curiosity", growth=0.30))},
    )
    result = loader.reload()
    assert result.changed
    assert result.bundle.config_version == "dyn-v1"
    assert result.bundle.version_drift is True
    assert result.bundle.config.needs[0].growth == pytest.approx(0.30)


# ====================================================================== 路径安全
@pytest.mark.parametrize("bad", ["relative/dynamics", "../escape", "data/dynamics/../x"])
def test_unsafe_config_dir_rejected(bad: str) -> None:
    """相对路径 / 含 ``..`` 的目录被拒绝（路径逃逸保护）。"""
    with pytest.raises(DynamicsConfigError):
        resolve_config_dir(bad)


def test_default_directory_is_absolute() -> None:
    """缺省目录基于 ``__file__`` 解析为绝对路径。"""
    resolved = resolve_config_dir(None)
    assert resolved.is_absolute()
    assert ".." not in resolved.parts


def test_convenience_loader_matches_class(tmp_path: Path) -> None:
    """一次性加载与显式加载器结果一致。"""
    write_documents(
        tmp_path,
        **{
            NEEDS_CATALOG_FILE: needs_doc(need("curiosity")),
            DYNAMICS_FILE: dynamics_doc(),
        },
    )
    bundle = load_dynamics_config(tmp_path)
    assert bundle.config_version == "dyn-v1"
    assert bundle.revision == 1
    assert bundle.config_dir == str(tmp_path.resolve())
