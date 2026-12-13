"""T13a 动机/情绪界面与隐私端点测试（``/api/autonomy/affect/*`` + ``/api/autonomy/privacy/*``）。

覆盖（对齐 ``contracts/design/t13_ui_privacy.md`` §6.4 A1–A11 与 §4.2 R1–R9）：

① A1 状态投影形状（旧四维 + 8 needs + focus + episode + 视觉 + 生效 + cause）
② 生效口径 fail-closed（``enabled && auto_start && mode`` 求交；``cause`` 逐值）
③ A3/A4 设置局部更新、非法 mode 422、刷新后持久化
④ ``effective_egress`` 三态（True / False / None 不得互顶）
⑤ A2 时间线分页与"某段缺失即 null"
⑥ A5 归零（state_version 递增 + intent superseded + 不承诺当轮撤销）
⑦ A6 手动校准（before/after/delta、冷却 409、safety 确认、上限 422）
⑧ A7 反馈三档（无 active intent → 409，不伪成功；契约缺口显式回传）
⑨ A8/A9 授权（默认最小、撤回记录 revoked_at、刷新不回 True、非法 key 422）
⑩ A10/A11 删除（真实回执：非法 scope 422、缺目标 422、未知 id 404；详见 tests/test_affect_deletion.py）
⑪ 视觉 fail-closed（入站自称 ``calibration_passed=true`` 一律不采信）

运行：python -m pytest tests/test_motivation_api.py -q
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.api.routers import motivation as motivation_router
from server.autonomy.core.affect.models import NEED_IDS


@pytest.fixture(autouse=True)
def _store(tmp_path: Path):
    """每个测试独立的临时落盘目录 + 默认启停闸门（enabled=True / auto_start=True）。"""
    store = motivation_router.MotivationUiStore(tmp_path / "ui_state.json")
    motivation_router.set_store(store)
    motivation_router.set_visual_calibration_checker(None)
    yield store
    motivation_router.set_store(None)
    motivation_router.set_visual_calibration_checker(None)


@pytest.fixture(autouse=True)
def _gate(monkeypatch):
    """默认放行启停闸门（需要 fail-closed 的用例自行覆盖）。"""

    monkeypatch.setattr(motivation_router, "_autonomy_gate", lambda: (True, True))


@pytest.fixture
def client():
    """仅挂载 motivation 路由的测试客户端（/api 前缀），写端点鉴权放行。"""
    from server.api.routers.admin import verify_admin_api_key

    app = FastAPI()
    app.include_router(motivation_router.router, prefix="/api")
    app.dependency_overrides[verify_admin_api_key] = lambda: True
    return TestClient(app)


# ---------------------------------------------------------------------- A1 状态
def test_status_shape(client, _store):
    """"A1 状态投影必须同时给出旧四维、8 项 needs、focus、episode、视觉与生效口径。"""
    body = client.get("/api/autonomy/affect/status").json()

    assert set(body["motivations"]) == {
        "curiosity",
        "social_need",
        "creative_drive",
        "fatigue",
    }
    assert [row["need_id"] for row in body["needs"]] == list(NEED_IDS)
    assert set(body["focus"]) == {"topic", "level"}
    assert body["episode"] is None
    assert body["last_appraisal"] is None
    assert body["visual"]["visual_status"] == "missing"
    assert body["visual"]["calibration_passed"] is False
    assert body["effective_mode"] == "shadow"
    assert body["configured_mode"] == "shadow"
    assert body["cause"] == "ok"
    assert body["forced_off"] is False
    assert set(body["effective_egress"]) == {
        "prompt_context",
        "tts",
        "steer",
        "visual_influence",
    }
    assert body["state_version"] == 0
    # 视觉缺失必须可区分于"中性"：显式降级原因，而不是空数据
    assert "visual_evidence_missing" in body["degraded_reasons"]


def test_status_effective_mode_forced_off(client, monkeypatch):
    """autonomy.enabled=false 时即便用户选了 enabled，也只能是 off + cause（不得显示可注入）。"""
    monkeypatch.setattr(motivation_router, "_autonomy_gate", lambda: (False, True))
    client.put("/api/autonomy/affect/settings", json={"mode": "enabled"})

    body = client.get("/api/autonomy/affect/status").json()

    assert body["configured_mode"] == "enabled"
    assert body["effective_mode"] == "off"
    assert body["cause"] == "enabled_false"
    assert body["forced_off"] is True
    assert "mode_forced_off:enabled_false" in body["degraded_reasons"]
    # 被求交压平时四个通道一律"未发出"，不得出现 True
    assert all(value is False for value in body["effective_egress"].values())


def test_status_auto_start_false_cause(client, monkeypatch):
    """auto_start=false 的 cause 优先级低于 enabled_false，但同样强制 off。"""
    monkeypatch.setattr(motivation_router, "_autonomy_gate", lambda: (True, False))
    client.put("/api/autonomy/affect/settings", json={"mode": "observe"})

    body = client.get("/api/autonomy/affect/status").json()
    assert body["effective_mode"] == "off"
    assert body["cause"] == "auto_start_false"
    assert body["forced_off"] is True


def test_status_mode_off_is_not_forced(client):
    """用户显式 mode=off 不算"被强制关闭"（forced_off=False，cause=mode_off）。"""
    client.put("/api/autonomy/affect/settings", json={"mode": "off"})
    body = client.get("/api/autonomy/affect/status").json()
    assert body["effective_mode"] == "off"
    assert body["cause"] == "mode_off"
    assert body["forced_off"] is False


# ---------------------------------------------------------------------- A3/A4 设置
def test_settings_defaults_and_partial_update(client, _store):
    """局部更新只改提交字段，其余开关与值域保持服务端原值。"""
    initial = client.get("/api/autonomy/affect/settings").json()
    assert initial["mode"] == "shadow"
    assert all(
        initial[field] is False
        for field in (
            "prompt_context_enabled",
            "tts_enabled",
            "steer_enabled",
            "visual_influence_enabled",
        )
    )

    updated = client.put(
        "/api/autonomy/affect/settings", json={"steer_enabled": True}
    ).json()

    assert updated["steer_enabled"] is True
    assert updated["tts_enabled"] is False
    assert updated["mode"] == "shadow"
    assert updated["updated_at"]


def test_settings_invalid_mode_422(client):
    """非法 mode 一律 422（不得就近取值或静默忽略）。"""
    response = client.put("/api/autonomy/affect/settings", json={"mode": "turbo"})
    assert response.status_code == 422
    assert client.get("/api/autonomy/affect/settings").json()["mode"] == "shadow"


def test_settings_empty_patch_422(client):
    """空 patch 422（避免"看起来保存成功"却什么都没改）。"""
    assert client.put("/api/autonomy/affect/settings", json={}).status_code == 422


def test_settings_persist_across_reload(client, _store, tmp_path):
    """刷新持久化：重新加载 store 后设置不回到默认值。"""
    client.put(
        "/api/autonomy/affect/settings",
        json={"mode": "enabled", "visual_influence_enabled": True},
    )

    reloaded = motivation_router.MotivationUiStore(tmp_path / "ui_state.json")
    assert reloaded.settings()["mode"] == "enabled"
    assert reloaded.settings()["visual_influence_enabled"] is True


# ------------------------------------------------------------- effective_egress
def test_effective_egress_unknown_when_no_ack(client):
    """enabled + steer 开关已开但无 ack → None（当前不可判定，不得显示"未注入"）。"""
    client.put(
        "/api/autonomy/affect/settings",
        json={"mode": "enabled", "steer_enabled": True, "prompt_context_enabled": True},
    )
    body = client.get("/api/autonomy/affect/status").json()

    assert body["effective_egress"]["steer"] is None
    assert body["effective_egress"]["prompt_context"] is None
    assert body["effective_egress"]["tts"] is False


def test_effective_egress_applied_true(client):
    """生效只认 applied && units>0 && degraded=false。"""
    client.put(
        "/api/autonomy/affect/settings", json={"mode": "enabled", "steer_enabled": True}
    )
    motivation_router.ingest_ack(
        {
            "intent_id": "intent-1",
            "applied": True,
            "units": 3,
            "degraded": False,
            "t4_ms": 12,
            "t5_ms": 8,
            "stream_started": True,
        }
    )
    body = client.get("/api/autonomy/affect/status").json()
    assert body["effective_egress"]["steer"] is True
    assert body["last_ack"]["units"] == 3


@pytest.mark.parametrize(
    "ack",
    [
        {"applied": True, "units": 0, "degraded": True},
        {"applied": True, "units": 2, "degraded": True},
        {"applied": False, "units": 2, "degraded": False},
    ],
)
def test_effective_egress_not_applied(client, ack):
    """任一条件不满足即 False：units=0 / degraded / applied=false 都不得算已生效。"""
    client.put(
        "/api/autonomy/affect/settings", json={"mode": "enabled", "steer_enabled": True}
    )
    motivation_router.ingest_ack({"intent_id": "intent-1", **ack})
    body = client.get("/api/autonomy/affect/status").json()
    assert body["effective_egress"]["steer"] is False


def test_effective_egress_shadow_zero(client):
    """shadow 下即使开关全开也必须零出站（R4）。"""
    client.put(
        "/api/autonomy/affect/settings",
        json={
            "mode": "shadow",
            "prompt_context_enabled": True,
            "tts_enabled": True,
            "steer_enabled": True,
            "visual_influence_enabled": True,
        },
    )
    motivation_router.ingest_ack({"applied": True, "units": 4, "degraded": False})
    body = client.get("/api/autonomy/affect/status").json()
    assert body["effective_mode"] == "shadow"
    assert all(value is False for value in body["effective_egress"].values())


# ---------------------------------------------------------------------- A2 时间线
def test_timeline_pagination_and_missing_segments(client):
    """时间线分页；ack 段缺失必须为 None（提示"当前不可判定"而非默认未注入）。"""
    motivation_router.ingest_intent(
        {
            "intent_id": "intent-a",
            "intent_version": 1,
            "state_version": 3,
            "status": "active",
            "ttl_s": 30,
            "expires_at": "2026-12-12T00:00:30Z",
            "candidate_execution_hash": "a" * 64,
            "a10": {"verdict": "pass", "a10_status": "passed", "coverage": {"mode": "exact", "spec_count": 1}},
        }
    )
    motivation_router.ingest_intent(
        {
            "intent_id": "intent-b",
            "intent_version": 2,
            "state_version": 4,
            "status": "active",
        }
    )

    page = client.get("/api/autonomy/affect/timeline", params={"limit": 1, "offset": 0}).json()
    assert page["total"] == 2
    assert len(page["items"]) == 1
    newest = page["items"][0]
    assert newest["intent_id"] == "intent-b"
    # intent-b 没有 a10 / ack 段 → 两段均为 None（不得补默认值）
    assert newest["a10"] is None
    assert newest["ack"] is None

    second = client.get("/api/autonomy/affect/timeline", params={"limit": 1, "offset": 1}).json()
    assert second["items"][0]["a10"]["verdict"] == "pass"


def test_timeline_ack_attached_to_intent(client):
    """ack 落到对应 intent 行（不新造一行、不改 intent 段）。"""
    motivation_router.ingest_intent({"intent_id": "intent-a", "intent_version": 1, "status": "active"})
    motivation_router.ingest_ack(
        {"intent_id": "intent-a", "applied": True, "units": 1, "degraded": False}
    )
    page = client.get("/api/autonomy/affect/timeline").json()
    assert page["total"] == 1
    assert page["items"][0]["ack"]["units"] == 1


# ---------------------------------------------------------------------- A5 归零
def test_reset_invalidates_active_intent(client):
    """归零：state_version 前进 + active intent 置 superseded + steer_force_null。"""
    motivation_router.ingest_intent(
        {"intent_id": "intent-a", "intent_version": 1, "status": "active"}
    )
    before = client.get("/api/autonomy/affect/status").json()["state_version"]

    body = client.post("/api/autonomy/affect/reset", json={"reason": "user_zero"}).json()

    assert body["state_version"] == before + 1
    assert body["invalidated_intents"] == [{"intent_id": "intent-a", "reason": "user_zero"}]
    assert body["next_turn_only"] is True
    timeline = client.get("/api/autonomy/affect/timeline").json()["items"]
    assert timeline[0]["status"] == "superseded"
    assert client.get("/api/autonomy/affect/status").json()["last_intent"] is None


def test_reset_without_intent_does_not_fake(client):
    """无 active intent 时归零不伪造失效清单（[] 而非编造 intent）。"""
    body = client.post("/api/autonomy/affect/reset", json={}).json()
    assert body["invalidated_intents"] == []
    assert body["state_version"] == 1


# ---------------------------------------------------------------------- A6 校准
def test_calibration_ok(client):
    """手动校准回显 before→after/delta/source=manual，并推进 state_version。"""
    before_status = client.get("/api/autonomy/affect/status").json()
    before_value = next(
        row["value"] for row in before_status["needs"] if row["need_id"] == "curiosity"
    )

    body = client.post(
        "/api/autonomy/affect/calibration",
        json={"need_id": "curiosity", "delta": 0.1, "reason": "manual_nudge"},
    ).json()

    assert body["before"] == pytest.approx(before_value)
    assert body["after"] == pytest.approx(before_value + 0.1)
    assert body["delta"] == pytest.approx(0.1)
    assert body["source"] == "manual"
    assert body["state_version"] == before_status["state_version"] + 1
    assert body["cooldown_s"] == 60

    after_status = client.get("/api/autonomy/affect/status").json()
    need = next(row for row in after_status["needs"] if row["need_id"] == "curiosity")
    assert need["value"] == pytest.approx(before_value + 0.1)
    assert need["source"] == "manual"


def test_calibration_cooldown_409(client):
    """冷却窗口内第二次提交必须 409 且不回显成功。"""
    first = client.post(
        "/api/autonomy/affect/calibration", json={"need_id": "curiosity", "delta": 0.05}
    )
    assert first.status_code == 200

    second = client.post(
        "/api/autonomy/affect/calibration", json={"need_id": "curiosity", "delta": 0.05}
    )
    assert second.status_code == 409
    detail = second.json()["detail"]
    assert detail["reason"] == "cooldown_active"
    assert detail["remaining_s"] > 0
    # 值不得被第二次（失败的）请求改写
    need = next(
        row
        for row in client.get("/api/autonomy/affect/status").json()["needs"]
        if row["need_id"] == "curiosity"
    )
    assert need["value"] == pytest.approx(0.25)


def test_calibration_invalid_need_422(client):
    """非法 need_id 422（NEED_IDS 之外一律拒绝）。"""
    response = client.post(
        "/api/autonomy/affect/calibration", json={"need_id": "valence", "delta": 0.1}
    )
    assert response.status_code == 422


def test_calibration_requires_exactly_one_of_value_and_delta(client):
    """value 与 delta 必须二选一（同给/都不给一律 422）。"""
    assert (
        client.post(
            "/api/autonomy/affect/calibration",
            json={"need_id": "curiosity", "value": 0.3, "delta": 0.1},
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/autonomy/affect/calibration", json={"need_id": "curiosity"}
        ).status_code
        == 422
    )


def test_calibration_offset_limit_422(client):
    """单次调整超过 manual_offset_max（0.20）一律 422。"""
    response = client.post(
        "/api/autonomy/affect/calibration", json={"need_id": "curiosity", "delta": 0.5}
    )
    assert response.status_code == 422
    assert response.json()["detail"]["reason"] == "manual_offset_exceeded"


def test_calibration_safety_requires_confirmation(client):
    """safety 调整必须显式确认（confirmed_by_human=true 才放行）。"""
    denied = client.post(
        "/api/autonomy/affect/calibration", json={"need_id": "safety", "delta": 0.05}
    )
    assert denied.status_code == 422

    allowed = client.post(
        "/api/autonomy/affect/calibration",
        json={"need_id": "safety", "delta": 0.05, "confirmed_by_human": True},
    )
    assert allowed.status_code == 200


# ---------------------------------------------------------------------- A7 反馈
@pytest.mark.parametrize("rating", ["appropriate", "too_strong", "uncomfortable"])
def test_feedback_records_all_ratings(client, rating):
    """三档各自可记录，并显式回传契约缺口（不冒充 action.result）。"""
    motivation_router.ingest_intent(
        {"intent_id": "intent-a", "intent_version": 2, "status": "active"}
    )
    body = client.post(
        "/api/autonomy/affect/feedback",
        json={"rating": rating, "intent_id": "intent-a", "intent_version": 2},
    ).json()
    assert body["recorded"] is True
    assert body["at"]
    assert body["contract_gap"] == motivation_router.FEEDBACK_CONTRACT_GAP


def test_feedback_without_intent_409(client):
    """无 active intent 时 409（不得显示"已记录"）。"""
    response = client.post(
        "/api/autonomy/affect/feedback",
        json={"rating": "appropriate", "intent_id": "intent-a", "intent_version": 1},
    )
    assert response.status_code == 409
    assert response.json()["detail"]["reason"] == "no_active_intent"


def test_feedback_intent_version_mismatch_409(client):
    """intent 版本不匹配 409（防把反馈记到旧轮方向）。"""
    motivation_router.ingest_intent(
        {"intent_id": "intent-a", "intent_version": 3, "status": "active"}
    )
    response = client.post(
        "/api/autonomy/affect/feedback",
        json={"rating": "too_strong", "intent_id": "intent-a", "intent_version": 2},
    )
    assert response.status_code == 409
    assert response.json()["detail"]["reason"] == "intent_version_mismatch"


def test_feedback_invalid_rating_422(client):
    """非法 rating 422。"""
    response = client.post(
        "/api/autonomy/affect/feedback",
        json={"rating": "meh", "intent_id": "intent-a", "intent_version": 1},
    )
    assert response.status_code == 422


# ----------------------------------------------------------------- A8/A9 授权
def test_consents_defaults_minimal(client):
    """8 类授权逐项独立、默认最小：只有 text_observation 为 True。"""
    body = client.get("/api/autonomy/privacy/consents").json()
    assert [row["consent_key"] for row in body["items"]] == list(
        motivation_router.CONSENT_KEYS
    )
    granted = {row["consent_key"]: row["granted"] for row in body["items"]}
    assert granted["text_observation"] is True
    assert all(value is False for key, value in granted.items() if key != "text_observation")


def test_consents_revoke_records_time_and_persists(client, tmp_path):
    """撤回后 granted=false + revoked_at 有值，刷新（重载）不得回到 true。"""
    body = client.put(
        "/api/autonomy/privacy/consents",
        json={"consent_key": "camera_capture", "granted": True},
    ).json()
    assert body["granted"] is True
    assert body["revoked_at"] is None

    revoked = client.put(
        "/api/autonomy/privacy/consents",
        json={"consent_key": "camera_capture", "granted": False},
    ).json()
    assert revoked["granted"] is False
    assert revoked["revoked_at"]

    reloaded = motivation_router.MotivationUiStore(tmp_path / "ui_state.json")
    by_key = {row["consent_key"]: row for row in reloaded.consents()}
    assert by_key["camera_capture"]["granted"] is False
    assert by_key["camera_capture"]["revoked_at"]


def test_consents_invalid_key_422(client):
    """未知 consent_key 422。"""
    response = client.put(
        "/api/autonomy/privacy/consents", json={"consent_key": "telepathy", "granted": True}
    )
    assert response.status_code == 422


def test_revoked_source_gate(client):
    """撤回后 ``is_source_authorized`` 必须为 False（服务端据此拒绝新写）。"""
    store = motivation_router.get_store()
    assert store.is_source_authorized("text_observation") is True
    store.update_consent("text_observation", False)
    assert store.is_source_authorized("text_observation") is False


# ------------------------------------------------------------------ A10/A11 删除
@pytest.fixture()
def _deletion(tmp_path: Path):
    """删除协调器替身：本地事件库 + 已删净的 CX-S 替身（不触网、不写仓内 data/）。"""
    from server.autonomy.core.affect.deletion import DeletionCoordinator
    from server.autonomy.core.affect.events import EventStore

    class _RemoteOk:
        """CX-S 删除端点替身：一律返回两仓可闭环的回执。"""

        def delete(self, payload, *, deletion_id=None):
            """模拟 ``POST /v1/affect/delete``。"""
            return {
                "deletion_id": deletion_id,
                "status": "deleted",
                "cx_s_delete_ok": True,
                "all_old_refs_unreadable": True,
                "deletion_epoch": 1,
                "cx_s_deleted": 0,
                "failures": [],
                "next_retry_at": None,
            }

    store = EventStore(tmp_path / "events.db")
    motivation_router.set_deletion_coordinator(DeletionCoordinator(store, _RemoteOk()))
    yield store
    motivation_router.set_deletion_coordinator(None)
    store.close()


def test_deletion_invalid_scope_422(client, _deletion):
    """非法 scope 422（词表与 deletionTombstonePayload 同源，先于任何写操作拒绝）。"""
    response = client.post("/api/autonomy/privacy/deletions", json={"scope": "planet"})
    assert response.status_code == 422


def test_deletion_requires_scope_target_422(client, _deletion):
    """scope 目标缺失一律 422（不得用默认 agent/session 猜一个）。"""
    assert (
        client.post(
            "/api/autonomy/privacy/deletions", json={"scope": "session", "target_id": "s-1"}
        ).status_code
        == 422
    )


def test_deletion_progress_unknown_is_404(client, _deletion):
    """未知 deletion_id → 404（不伪造 accepted/propagating/deleted 回执）。"""
    response = client.get("/api/autonomy/privacy/deletions/abc")
    assert response.status_code == 404
    assert response.json()["detail"]["deletion_id"] == "abc"
    assert "deleted" not in response.text.replace("deletion_not_found", "")


# --------------------------------------------------------------- 视觉 fail-closed
def test_visual_self_claim_rejected(client):
    """入站证据自称 calibration_passed=true 一律不采信（服务端门槛未接入时恒 False）。"""
    motivation_router.ingest_visual(
        {
            "visual_status": "observed",
            "calibration_passed": True,
            "visual_single_weight": 0.2,
        }
    )
    visual = client.get("/api/autonomy/affect/status").json()["visual"]
    assert visual["calibration_passed"] is False
    assert visual["visual_status"] == "uncalibrated"
    assert visual["calibration_source"] == "unavailable"


def test_visual_calibration_checker_injection(client):
    """注入服务端判据后才可能出现 calibration_passed=true。"""
    motivation_router.set_visual_calibration_checker(lambda _e: True, source="t10a_registry")
    motivation_router.ingest_visual({"visual_status": "observed"})
    visual = client.get("/api/autonomy/affect/status").json()["visual"]
    assert visual["calibration_passed"] is True
    assert visual["visual_status"] == "observed"
    assert visual["calibration_source"] == "t10a_registry"


def test_visual_gate_blocks_egress(client):
    """enabled + visual_influence 开但校准未通过 → 该通道"未发出"（融合零增量）。"""
    client.put(
        "/api/autonomy/affect/settings",
        json={"mode": "enabled", "visual_influence_enabled": True},
    )
    motivation_router.ingest_visual({"visual_status": "observed"})
    body = client.get("/api/autonomy/affect/status").json()
    assert body["effective_egress"]["visual_influence"] is False


# ------------------------------------------------------------------- 手的校准回执
def test_calibration_manual_continuous_sequence(client):
    """连续两轮（过了冷却的）校准各自留下 before→after 轨迹，state_version 单调前进。"""
    first = client.post(
        "/api/autonomy/affect/calibration", json={"need_id": "competence", "delta": 0.05}
    ).json()
    # competence 冷却 30s：把时间戳回拨后重试，模拟冷却结束
    store = motivation_router.get_store()
    with store._lock:  # noqa: SLF001 - 测试直接改写冷却记录
        for row in store._doc["calibrations"]:  # noqa: SLF001
            row["at"] = "2026-01-01T00:00:00.000Z"
    second = client.post(
        "/api/autonomy/affect/calibration", json={"need_id": "competence", "delta": 0.05}
    ).json()

    assert second["before"] == pytest.approx(first["after"])
    assert second["state_version"] == first["state_version"] + 1
