"""T3 事件存储：SQLite 单库实现（WAL + 原子 checkpoint + 幂等/定序/缺口/删除/回放）。

实现依据 ``contracts/design/t3_event_store.md`` §2-§7 与同名 ``.sql`` 的 DDL 草案，
字段与取值域来自 ``contracts/core/motivation_v2.schema.json`` (``event`` / ``deletionReceipt``)
与 ``motivation_v2_ext.schema.json`` (``*Payload``)。

边界（本模块只做存储层，不接 manager/engine）：

* 不导入 CX-S / 其它模块内部实现，只用标准库 ``sqlite3``。
* 不做 TTL 清理（design §5 属后续 T14/T15 范围）、不做加密（D-3）、不做跨进程写锁协议（D-4）。
* 水位内乱序事件只驻**内存缓冲**，不落盘（D-5）：进程崩溃即丢，依赖对端按 ``event_id`` 重投。
* ``export`` 作用域成员表属 T14，本层只接受调用方显式给出的 ``export_event_ids``。

关键语义：

1. 幂等：``event_id`` 唯一；同 ``event_id`` 且同 payload 指纹与位置 → ``duplicate_ignored``；
   内容或位置不同 → ``event_sequence_conflict``（不得覆盖旧行）。
2. 定序：同一 ``(cxo_agent_id, session_id)`` 内 ``seq`` 唯一；任何顺序相关操作只用
   ``(seq, event_id)``，**绝不用 ``ts``**（同 ``ts`` 由 seq 决定顺序，AC-1）。
3. 缺口：``expected = applied + 1``；缺口未超水位时事件进内存缓冲（全局上限
   ``event_buffer_max``），超水位或缓冲满 → ``event_gap_closed``，状态不推进、不跳过。
4. 迟到：``seq <= applied`` → ``event_too_late``，不改状态。
5. 原子 checkpoint：事件行与 ``schema_meta`` 的三个 checkpoint 键同一事务提交，不存在撕裂态。
6. 删除：就地脱敏（``payload`` / 指纹置 NULL、``deleted=1``、``deletion_epoch=N``）+ 审计
   tombstone（只存 ``event_id`` 哈希与 ``seq``）同事务；``status='deleted'`` 只在两仓均成功时成立。
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import stat
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .models import (
    DELETION_SCOPES,
    DeletionReceipt,
    EventEnvelope,
    MotivationV2Error,
    StoredEvent,
    canonical_json,
    invalid_event,
    sha256_hex,
    normalize_timestamp,
)

logger = logging.getLogger(__name__)

DDL_VERSION = 1

CHECKPOINT_STATE_VERSION = "checkpoint.state_version"
CHECKPOINT_EPOCH = "checkpoint.epoch"
LAST_DELETION_EPOCH = "last_deletion_epoch"

#: 配置缺失时唯一允许的回落值（逐字取自 ``motivation_v2_config.schema.json`` 的 ``const``）。
SCHEMA_DEFAULT_WATERMARK_MS = 2000
SCHEMA_DEFAULT_BUFFER_MAX = 1000
SCHEMA_DEFAULT_PROBABILITY_SUM_TOLERANCE = 1e-5

#: 设计草案默认值（历史别名，只指向 schema 默认值；实际取值由构造参数 / config / schema_meta 提供）。
DEFAULT_WATERMARK_MS = SCHEMA_DEFAULT_WATERMARK_MS
DEFAULT_BUFFER_MAX = SCHEMA_DEFAULT_BUFFER_MAX
DEFAULT_RETENTION_DAYS = 30
DEFAULT_RETRY_INTERVAL_S = 5

# -------------------------------------------------------------------- motivation_v2 配置绑定
#: ``contracts/core/motivation_v2_config.schema.json`` 中本层消费的键（均为 const 形态）。
CONFIG_KEY_WATERMARK_MS = "out_of_order_watermark_ms"
CONFIG_KEY_BUFFER_MAX = "event_buffer_max"
CONFIG_KEY_PROBABILITY_SUM_TOLERANCE = "probability_sum_tolerance"

#: 概率和容差在 affect 内的**唯一来源**（AC-12）：``jev_client`` / ``evaluator`` 只引用本符号，
#: 不得各自另写一份字面量。运行时取值经 :func:`resolve_probability_sum_tolerance` 从 config 读取。
PROBABILITY_SUM_TOLERANCE = SCHEMA_DEFAULT_PROBABILITY_SUM_TOLERANCE

#: server 配置文件路径的环境变量覆盖（与 ``server.config.Settings._get_config_path`` 同口径）。
_CONFIG_PATH_ENV = "CXO_CONFIG"

#: 配置来源标签（写入启动日志与 ``config_source`` 属性，便于审计“值从哪来”）。
SOURCE_INJECTED = "injected"
SOURCE_CONFIG_FILE = "config_file"
SOURCE_SCHEMA_DEFAULT = "schema_default"
SOURCE_FROZEN = "schema_meta_frozen"


def _settings_config_path() -> Path:
    """server 统一配置文件路径（``CXO_CONFIG`` 覆盖，否则 ``<CX-O-SERVER>/config.json``）。"""
    override = os.environ.get(_CONFIG_PATH_ENV, "").strip()
    if override:
        return Path(override)
    return Path(__file__).resolve().parents[4] / "config.json"


def _config_file_motivation_v2() -> dict[str, Any]:
    """从 server 配置文件原始 JSON 读 ``autonomy.motivation_v2`` 段（只读，失败即空）。"""
    path = _settings_config_path()
    try:
        with path.open("r", encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        logger.debug("[INFO] 读取 motivation_v2 配置失败（按缺失处理）：%s（%s）", path, exc)
        return {}
    if not isinstance(raw, Mapping):
        return {}
    autonomy = raw.get("autonomy")
    if not isinstance(autonomy, Mapping):
        return {}
    section = autonomy.get("motivation_v2")
    return dict(section) if isinstance(section, Mapping) else {}


def load_motivation_v2_config(
    config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """返回 ``motivation_v2`` 配置快照：显式注入 > server 配置文件 > 空（全默认）。

    Args:
        config: 调用方已持有的配置快照（优先级最高；``None`` 时读取 server 配置文件）。

    Returns:
        配置字典；缺失键由 :func:`resolve_event_store_limits` /
        :func:`resolve_probability_sum_tolerance` 按 schema 默认值回落。
    """
    if config is not None:
        return dict(config)
    return _config_file_motivation_v2()


def _config_int(
    config: Mapping[str, Any], key: str, fallback: int
) -> tuple[int, bool]:
    """取整数配置项，返回 ``(值, 是否命中)``；非法值按缺失处理并告警。"""
    if key not in config:
        return fallback, False
    raw = config[key]
    if isinstance(raw, bool) or raw is None:
        logger.warning("[WARN] motivation_v2.%s 非法（%r），回落 %s", key, raw, fallback)
        return fallback, False
    try:
        value = int(raw)
    except (TypeError, ValueError):
        logger.warning("[WARN] motivation_v2.%s 非法（%r），回落 %s", key, raw, fallback)
        return fallback, False
    if value <= 0:
        logger.warning("[WARN] motivation_v2.%s 必须 > 0（%r），回落 %s", key, raw, fallback)
        return fallback, False
    return value, True


def resolve_event_store_limits(
    config: Mapping[str, Any] | None = None,
) -> tuple[int, int, str]:
    """解析 ``EventStore`` 的 ``(watermark_ms, buffer_max, source)``。

    取值优先级：显式 ``config`` 注入 > server 配置文件 > schema 默认（2000 / 1000）。
    只要有一个键来自前三者中的“真实配置”，``source`` 即标为配置来源；全缺时标
    :data:`SOURCE_SCHEMA_DEFAULT`（供启动日志标注来源）。

    Args:
        config: 配置快照；``None`` 时读取 server 配置文件。
    """
    source = SOURCE_INJECTED if config is not None else SOURCE_CONFIG_FILE
    snapshot = load_motivation_v2_config(config)
    watermark_ms, watermark_hit = _config_int(
        snapshot, CONFIG_KEY_WATERMARK_MS, SCHEMA_DEFAULT_WATERMARK_MS
    )
    buffer_max, buffer_hit = _config_int(
        snapshot, CONFIG_KEY_BUFFER_MAX, SCHEMA_DEFAULT_BUFFER_MAX
    )
    if not (watermark_hit or buffer_hit):
        source = SOURCE_SCHEMA_DEFAULT
    return watermark_ms, buffer_max, source


def resolve_probability_sum_tolerance(
    config: Mapping[str, Any] | None = None,
) -> float:
    """从 config 读取概率和容差（AC-12 const 1e-5），缺失/非法时回落 schema 默认值。"""
    snapshot = load_motivation_v2_config(config)
    raw = snapshot.get(CONFIG_KEY_PROBABILITY_SUM_TOLERANCE)
    if raw is None:
        return SCHEMA_DEFAULT_PROBABILITY_SUM_TOLERANCE
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        logger.warning(
            "[WARN] motivation_v2.%s 非法（%r），回落 %s",
            CONFIG_KEY_PROBABILITY_SUM_TOLERANCE, raw, SCHEMA_DEFAULT_PROBABILITY_SUM_TOLERANCE,
        )
        return SCHEMA_DEFAULT_PROBABILITY_SUM_TOLERANCE
    value = float(raw)
    if value <= 0.0:
        logger.warning(
            "[WARN] motivation_v2.%s 必须 > 0（%r），回落 %s",
            CONFIG_KEY_PROBABILITY_SUM_TOLERANCE, raw, SCHEMA_DEFAULT_PROBABILITY_SUM_TOLERANCE,
        )
        return SCHEMA_DEFAULT_PROBABILITY_SUM_TOLERANCE
    return value

DDL = """
CREATE TABLE IF NOT EXISTS schema_meta (
  meta_key   TEXT PRIMARY KEY CHECK (length(meta_key) BETWEEN 1 AND 256),
  meta_value TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
  event_id           TEXT    PRIMARY KEY,
  cxo_agent_id       TEXT    NOT NULL CHECK (length(cxo_agent_id) BETWEEN 1 AND 128),
  session_id         TEXT    NOT NULL CHECK (length(session_id) BETWEEN 1 AND 128),
  turn_id            TEXT,
  generation_round   INTEGER CHECK (generation_round IS NULL OR generation_round >= 1),
  seq                INTEGER NOT NULL CHECK (seq >= 0),
  ts                 TEXT    NOT NULL,
  type               TEXT    NOT NULL CHECK (type IN (
                       'observation.text', 'observation.asr', 'observation.visual',
                       'action.result', 'appraisal.created', 'calibration.manual',
                       'lifecycle', 'deletion.tombstone')),
  privacy_class      TEXT    NOT NULL CHECK (privacy_class IN (
                       'ephemeral', 'local_metadata', 'sensitive_content', 'research_authorized')),
  causation_id       TEXT,
  state_version      INTEGER CHECK (state_version IS NULL OR state_version >= 0),
  schema_version     INTEGER NOT NULL CHECK (schema_version = 1),
  payload_json       TEXT,
  payload_sha256     TEXT    CHECK (payload_sha256 IS NULL
                                    OR (length(payload_sha256) = 64
                                        AND payload_sha256 GLOB '[0-9a-f]*')),
  evidence_refs_json TEXT    NOT NULL DEFAULT '[]' CHECK (json_valid(evidence_refs_json)),
  deleted            INTEGER NOT NULL DEFAULT 0 CHECK (deleted IN (0, 1)),
  deletion_epoch     INTEGER NOT NULL DEFAULT 0 CHECK (deletion_epoch >= 0),

  CHECK (generation_round IS NULL OR turn_id IS NOT NULL),
  CHECK (payload_json IS NULL OR json_valid(payload_json)),
  CHECK ((deleted = 0 AND payload_json IS NOT NULL AND payload_sha256 IS NOT NULL
          AND deletion_epoch = 0)
      OR (deleted = 1 AND payload_json IS NULL AND payload_sha256 IS NULL
          AND deletion_epoch >= 1)),
  UNIQUE (cxo_agent_id, session_id, seq)
);

CREATE INDEX IF NOT EXISTS idx_events_agent_session_ts
  ON events (cxo_agent_id, session_id, ts);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events (ts);
CREATE INDEX IF NOT EXISTS idx_events_live_seq
  ON events (cxo_agent_id, session_id, seq) WHERE deleted = 0;

CREATE TABLE IF NOT EXISTS deletions (
  deletion_id              TEXT    PRIMARY KEY CHECK (length(deletion_id) BETWEEN 1 AND 128),
  scope                    TEXT    NOT NULL CHECK (scope IN ('agent', 'session', 'episode', 'export')),
  scope_agent_id           TEXT,
  scope_session_id         TEXT,
  scope_episode_id         TEXT,
  scope_export_id          TEXT,
  status                   TEXT    NOT NULL CHECK (status IN (
                             'accepted', 'propagating', 'deleted', 'failed', 'pending_retry')),
  deletion_epoch           INTEGER NOT NULL UNIQUE CHECK (deletion_epoch >= 1),
  cxo_delete_ok            INTEGER NOT NULL DEFAULT 0 CHECK (cxo_delete_ok IN (0, 1)),
  cx_s_delete_ok           INTEGER NOT NULL DEFAULT 0 CHECK (cx_s_delete_ok IN (0, 1)),
  cxo_deleted              INTEGER NOT NULL DEFAULT 0 CHECK (cxo_deleted >= 0),
  cx_s_deleted             INTEGER NOT NULL DEFAULT 0 CHECK (cx_s_deleted >= 0),
  all_old_refs_unreadable  INTEGER NOT NULL DEFAULT 0 CHECK (all_old_refs_unreadable IN (0, 1)),
  failures_json            TEXT    NOT NULL DEFAULT '[]' CHECK (json_valid(failures_json)),
  next_retry_at            TEXT,
  requested_at             TEXT    NOT NULL,
  updated_at               TEXT    NOT NULL,

  CHECK (scope <> 'agent'   OR scope_agent_id IS NOT NULL),
  CHECK (scope <> 'session' OR (scope_agent_id IS NOT NULL AND scope_session_id IS NOT NULL)),
  CHECK (scope <> 'episode' OR (scope_agent_id IS NOT NULL AND scope_episode_id IS NOT NULL)),
  CHECK (scope <> 'export'  OR scope_export_id IS NOT NULL),
  CHECK (status <> 'deleted'
         OR (cxo_delete_ok = 1 AND cx_s_delete_ok = 1
             AND all_old_refs_unreadable = 1 AND failures_json = '[]')),
  CHECK (status NOT IN ('failed', 'pending_retry')
         OR (next_retry_at IS NOT NULL AND failures_json <> '[]'))
);

CREATE INDEX IF NOT EXISTS idx_deletions_status ON deletions (status, next_retry_at);
CREATE INDEX IF NOT EXISTS idx_deletions_scope
  ON deletions (scope, scope_agent_id, scope_session_id, scope_episode_id);

CREATE TABLE IF NOT EXISTS tombstones (
  event_id_sha256  TEXT    PRIMARY KEY CHECK (length(event_id_sha256) = 64
                                              AND event_id_sha256 GLOB '[0-9a-f]*'),
  cxo_agent_id     TEXT    NOT NULL,
  session_id       TEXT    NOT NULL,
  seq              INTEGER NOT NULL CHECK (seq >= 0),
  type             TEXT    NOT NULL,
  ts               TEXT    NOT NULL,
  deletion_id      TEXT    NOT NULL,
  deletion_epoch   INTEGER NOT NULL CHECK (deletion_epoch >= 1),
  deleted_at       TEXT    NOT NULL,
  FOREIGN KEY (deletion_id) REFERENCES deletions (deletion_id) ON DELETE RESTRICT
);

CREATE INDEX IF NOT EXISTS idx_tombstones_deletion ON tombstones (deletion_id);
CREATE INDEX IF NOT EXISTS idx_tombstones_agent_session
  ON tombstones (cxo_agent_id, session_id, seq);
"""

INSERT_EVENT_SQL = """
INSERT INTO events (
  event_id, cxo_agent_id, session_id, turn_id, generation_round, seq, ts,
  type, privacy_class, causation_id, state_version, schema_version,
  payload_json, payload_sha256, evidence_refs_json
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (event_id) DO NOTHING
RETURNING event_id
"""

EVENT_COLUMNS = (
    "event_id, cxo_agent_id, session_id, turn_id, generation_round, seq, ts, type, "
    "privacy_class, causation_id, state_version, payload_json, payload_sha256, "
    "evidence_refs_json, deleted, deletion_epoch"
)


def _utc_now() -> str:
    """当前 UTC 时间的规范化串（``YYYY-MM-DDTHH:MM:SS.sssZ``）。"""
    return normalize_timestamp(datetime.now(timezone.utc).isoformat())


def _applied_key(cxo_agent_id: str, session_id: str) -> str:
    """会话连续已应用前缀的 ``schema_meta`` 键。"""
    return f"checkpoint.applied.{cxo_agent_id}.{session_id}"


def _gap_audit_key(cxo_agent_id: str, session_id: str) -> str:
    """缺口关闭审计的 ``schema_meta`` 键。"""
    return f"audit.gap.{cxo_agent_id}.{session_id}"


@dataclass(frozen=True)
class AppendResult:
    """``append`` 的判定结果（错误码/HTTP/retry 逐字对齐 ``errors.md`` §1-2）。"""

    status: str
    event_id: str
    seq: int
    state_version: int
    applied_seq: int
    pending_seqs: tuple[int, ...] = ()
    error_code: str | None = None
    http_status: int = 200
    retry: str | None = None
    gap_must_be_filled_explicitly: bool = False
    buffered_count: int = 0

    @property
    def accepted(self) -> bool:
        """是否 200 语义（含 buffered / duplicate_ignored）。"""
        return self.error_code is None

    @property
    def persisted(self) -> bool:
        """本次调用是否真的把事件写进了 ``events``。"""
        return self.status == "applied"

    def to_dict(self) -> dict[str, Any]:
        """导出为可审计字典。"""
        return {
            "status": self.status,
            "event_id": self.event_id,
            "seq": self.seq,
            "state_version": self.state_version,
            "applied_seq": self.applied_seq,
            "pending_seqs": list(self.pending_seqs),
            "error_code": self.error_code,
            "http_status": self.http_status,
            "retry": self.retry,
            "gap_must_be_filled_explicitly": self.gap_must_be_filled_explicitly,
            "buffered_count": self.buffered_count,
        }


@dataclass(frozen=True)
class _PreparedEvent:
    """入库前已规范化的事件（幂等指纹只算一次）。"""

    envelope: EventEnvelope
    ts: str
    payload_json: str
    payload_sha256: str
    evidence_refs_json: str


class EventStore:
    """事件库。一个实例对应一个写连接（``BEGIN IMMEDIATE`` 串行化本进程写入）。"""

    def __init__(
        self,
        db_path: str | os.PathLike[str],
        *,
        watermark_ms: int | None = None,
        buffer_max: int | None = None,
        retention_days: int = DEFAULT_RETENTION_DAYS,
        clock: Callable[[], float] | None = None,
        retry_interval_s: int = DEFAULT_RETRY_INTERVAL_S,
        quarantine_on_corrupt: bool = True,
        config: Mapping[str, Any] | None = None,
    ) -> None:
        """打开/初始化事件库。

        Args:
            db_path: SQLite 文件路径（``:memory:`` 亦可用，但 WAL 仅在文件库生效）。
            watermark_ms: 乱序水印（AC-1 冻结量）；``None`` 时从 config
                ``out_of_order_watermark_ms`` 读取，缺失回落 schema 默认 2000。
            buffer_max: 内存缓冲上限（AC-1 冻结量）；``None`` 时从 config
                ``event_buffer_max`` 读取，缺失回落 schema 默认 1000。
            retention_days: 留存天数（本层只镜像进 ``schema_meta``，不做清理）。
            clock: 单调时钟（默认 ``time.monotonic``，测试可注入以驱动水印到期）。
            retry_interval_s: 删除失败后的下一次重试间隔（写入 ``next_retry_at``）。
            quarantine_on_corrupt: 启动自检失败时是否把原库改名隔离（design §3.5）。
            config: ``motivation_v2`` 配置快照（显式注入优先）；``None`` 时读 server 配置文件。
        """
        self._db_path = Path(db_path) if str(db_path) != ":memory:" else Path(":memory:")
        self._is_memory = str(db_path) == ":memory:"
        self._clock = clock or time.monotonic
        self._retry_interval_s = retry_interval_s
        self._quarantine_on_corrupt = quarantine_on_corrupt
        self._lock = threading.RLock()

        # 水位/缓冲：显式构造参数 > config > schema 默认（唯一来源见 resolve_event_store_limits）
        config_watermark, config_buffer, config_source = resolve_event_store_limits(config)
        self.watermark_ms = int(watermark_ms) if watermark_ms is not None else config_watermark
        self.buffer_max = int(buffer_max) if buffer_max is not None else config_buffer
        self.config_source = (
            SOURCE_INJECTED if (watermark_ms is not None or buffer_max is not None) else config_source
        )

        # 内存态：会话连续前缀、缺口计时、缓冲（按 (agent,session) 分桶，全局计数）
        self._applied: dict[tuple[str, str], int] = {}
        self._buffers: dict[tuple[str, str], dict[int, _PreparedEvent]] = {}
        self._buffer_total = 0
        self._gap_started: dict[tuple[str, str], float] = {}
        self._gap_closed: set[tuple[str, str]] = set()
        self._state_version = 0
        self._epoch = 0

        self._conn = self._connect()
        self._apply_ddl(self.watermark_ms, self.buffer_max, retention_days)
        frozen_watermark = self._frozen_int("watermark_ms", self.watermark_ms)
        frozen_buffer = self._frozen_int("buffer_max", self.buffer_max)
        if (frozen_watermark, frozen_buffer) != (self.watermark_ms, self.buffer_max):
            # 同一库已有冻结值：以库内为准，来源改标 schema_meta（避免日志把旧值说成新配置）
            self.config_source = SOURCE_FROZEN
        self.watermark_ms, self.buffer_max = frozen_watermark, frozen_buffer
        self.retention_days = self._frozen_int("retention_days", retention_days)
        logger.info(
            "[INFO] EventStore 配置来源=%s watermark_ms=%s buffer_max=%s",
            self.config_source, self.watermark_ms, self.buffer_max,
        )
        self._recover()

    # ------------------------------------------------------------------ 连接与建表
    def _connect(self) -> sqlite3.Connection:
        """建立连接并按 design §0 设置连接级 PRAGMA（``foreign_keys`` 每连接必须重设）。"""
        if not self._is_memory:
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(self._db_path), isolation_level=None, timeout=5.0, check_same_thread=False
        )
        conn.row_factory = sqlite3.Row
        if not self._is_memory:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = FULL")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        self.journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        return conn

    def _apply_ddl(self, watermark_ms: int, buffer_max: int, retention_days: int) -> None:
        """建表并补齐 ``schema_meta`` 默认键（幂等）。"""
        self._conn.executescript(DDL)
        now = _utc_now()
        defaults = {
            "schema_version": str(DDL_VERSION),
            CHECKPOINT_STATE_VERSION: "0",
            CHECKPOINT_EPOCH: "0",
            "watermark_ms": str(int(watermark_ms)),
            "buffer_max": str(int(buffer_max)),
            "retention_days": str(int(retention_days)),
            LAST_DELETION_EPOCH: "0",
        }
        self._conn.executemany(
            "INSERT OR IGNORE INTO schema_meta (meta_key, meta_value, updated_at) "
            "VALUES (?, ?, ?)",
            [(key, value, now) for key, value in defaults.items()],
        )

    # ------------------------------------------------------------------ schema_meta
    def _meta(self, key: str) -> str | None:
        """读单个元数据键（不存在返回 None）。"""
        row = self._conn.execute(
            "SELECT meta_value FROM schema_meta WHERE meta_key = ?", (key,)
        ).fetchone()
        return None if row is None else row["meta_value"]

    def _set_meta(self, key: str, value: str, now: str | None = None) -> None:
        """写单个元数据键（upsert，自动提交）。"""
        self._conn.execute(
            "INSERT INTO schema_meta (meta_key, meta_value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT (meta_key) DO UPDATE SET meta_value = excluded.meta_value, "
            "updated_at = excluded.updated_at",
            (key, value, now or _utc_now()),
        )

    def _frozen_int(self, key: str, fallback: int) -> int:
        """读取库内冻结参数；库内已有值时以库内为准（避免同一库被两套参数解释）。"""
        raw = self._meta(key)
        if raw is None:
            return int(fallback)
        try:
            return int(raw)
        except (TypeError, ValueError):
            logger.warning("[WARN] schema_meta.%s 非整数 %r，回退 %s", key, raw, fallback)
            return int(fallback)

    # ------------------------------------------------------------------ 启动自检与恢复
    def _recover(self) -> None:
        """重启恢复：校验 DDL 版本、checkpoint 与事件一致，重算 state_version。"""
        stored_version = self._meta("schema_version")
        if stored_version is not None and int(stored_version) != DDL_VERSION:
            self._corrupt(f"DDL 版本不匹配：库内 {stored_version} != 期望 {DDL_VERSION}")

        self._state_version = int(self._meta(CHECKPOINT_STATE_VERSION) or 0)
        self._epoch = int(self._meta(CHECKPOINT_EPOCH) or 0) + 1
        self._set_meta(CHECKPOINT_EPOCH, str(self._epoch))

        sessions = self._conn.execute(
            "SELECT cxo_agent_id, session_id, MAX(seq) AS max_seq, "
            "SUM(deleted) AS redacted_count FROM events GROUP BY cxo_agent_id, session_id"
        ).fetchall()

        recomputed_state_version = 0
        for row in sessions:
            key = (row["cxo_agent_id"], row["session_id"])
            max_seq = int(row["max_seq"])
            redacted_count = int(row["redacted_count"] or 0)
            applied_raw = self._meta(_applied_key(*key))
            if applied_raw is None:
                applied = max_seq
            else:
                applied = int(applied_raw)
                if applied > max_seq:
                    self._corrupt(
                        f"{key} 的 checkpoint.applied={applied} 大于该会话 MAX(seq)={max_seq}"
                    )
            if redacted_count == 0:
                self._assert_no_hole(key, applied)
            self._applied[key] = applied

            latest = self._conn.execute(
                "SELECT state_version FROM events WHERE cxo_agent_id = ? AND session_id = ? "
                "AND seq <= ? AND state_version IS NOT NULL ORDER BY seq DESC LIMIT 1",
                (key[0], key[1], applied),
            ).fetchone()
            if latest is not None:
                recomputed_state_version = max(recomputed_state_version, int(latest["state_version"]))

        if recomputed_state_version > self._state_version:
            self._set_meta("audit.state_version_deviation", json.dumps(
                {"checkpoint": self._state_version, "recomputed": recomputed_state_version,
                 "adopted_at": _utc_now()}, ensure_ascii=False, sort_keys=True))
            logger.warning(
                "[WARN] checkpoint.state_version=%s 落后于事件重算值 %s，以事件为准",
                self._state_version, recomputed_state_version,
            )
            self._state_version = recomputed_state_version
            self._set_meta(CHECKPOINT_STATE_VERSION, str(self._state_version))

        # 水位内未落盘事件不存在（D-5），重启后清空内存缓冲，等对端按 event_id 重投
        self._buffers.clear()
        self._buffer_total = 0
        self._gap_started.clear()
        self._gap_closed.clear()

    def _assert_no_hole(self, key: tuple[str, str], applied: int) -> None:
        """检查连续前缀是否存在「缺 seq 但更大 seq 已存在」的损坏。

        仅在该会话**没有脱敏行**时检查：删除会刻意在活行里留下空洞，
        与真正的损坏不可区分，故脱敏过的会话跳过此项（design §3.5 的落地取舍）。
        """
        rows = self._conn.execute(
            "SELECT seq FROM events WHERE cxo_agent_id = ? AND session_id = ? ORDER BY seq ASC",
            key,
        ).fetchall()
        seqs = [int(row["seq"]) for row in rows]
        if not seqs:
            return
        base = seqs[0]
        prefix = [seq for seq in seqs if seq <= applied]
        expected = list(range(base, applied + 1))
        if prefix != expected:
            self._corrupt(
                f"{key} 连续前缀缺口：applied={applied}，实际 seq={prefix[:16]}…"
            )

    def _corrupt(self, reason: str) -> None:
        """隔离原库并抛 ``motivation_state_corrupt``（禁止静默覆盖/重建）。

        Windows 上占用中的文件不可改名，故先关闭连接再改名；隔离副本标只读，
        不给「静默重建」留路径。
        """
        logger.error("[ERROR] 事件库自检失败：%s", reason)
        try:
            self._conn.close()
        except sqlite3.Error:  # pragma: no cover - 关闭失败不应掩盖根因
            pass
        quarantined: list[str] = []
        if self._quarantine_on_corrupt and not self._is_memory:
            stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
            for suffix in ("", "-wal", "-shm"):
                src = Path(str(self._db_path) + suffix)
                if not src.exists():
                    continue
                dst = Path(f"{self._db_path}.corrupt-{stamp}{suffix}")
                os.replace(src, dst)
                if suffix == "":
                    try:
                        os.chmod(dst, stat.S_IREAD)
                    except OSError:  # pragma: no cover - 只读标记失败不阻断隔离结论
                        logger.warning("[WARN] 隔离库只读标记失败：%s", dst)
                quarantined.append(str(dst))
        raise MotivationV2Error(
            "motivation_state_corrupt",
            f"事件库自检失败：{reason}",
            "no",
            {"reason": reason, "db_path": str(self._db_path), "quarantined": quarantined},
        )

    # ------------------------------------------------------------------ 事务 seam（供原子性测试注入）
    def _begin(self) -> None:
        """开启写事务（``BEGIN IMMEDIATE`` 先取锁，避免读后写升级死锁）。"""
        self._conn.execute("BEGIN IMMEDIATE")

    def _commit(self) -> None:
        """提交当前事务（独立 seam：原子 checkpoint 测试在此前后注入强杀）。"""
        self._conn.execute("COMMIT")

    def _rollback(self) -> None:
        """回滚当前事务（无事务时静默）。"""
        try:
            self._conn.execute("ROLLBACK")
        except sqlite3.OperationalError:
            pass

    # ------------------------------------------------------------------ 写入
    def append(self, event: EventEnvelope | Mapping[str, Any]) -> AppendResult:
        """唯一写入入口：幂等 → 定序 → 缺口 → 原子落库。

        Args:
            event: ``EventEnvelope`` 或 schema 形状的 dict。

        Returns:
            ``AppendResult``；非法载荷返回 ``motivation_event_invalid``（422），
            冲突/缺口/迟到分别返回 409 语义的错误码，均不抛异常。

        Raises:
            MotivationV2Error: ``motivation_persist_error``（事务失败）。
        """
        try:
            envelope = event if isinstance(event, EventEnvelope) else EventEnvelope.from_dict(event)
        except MotivationV2Error as exc:
            return AppendResult(
                status="rejected",
                event_id=str(_peek(event, "event_id") or ""),
                seq=_safe_int(_peek(event, "seq"), -1),
                state_version=_safe_int(_peek(event, "state_version"), 0),
                applied_seq=-1,
                error_code=exc.error_code,
                http_status=422,
                retry=exc.retry,
            )

        key = (envelope.cxo_agent_id, envelope.session_id)
        prepared = self._prepare(envelope)
        with self._lock:
            # ⓪ tombstone 闸门：已进入传播的删除作用域不得被在途请求写回（AC-10）
            blocked_epoch = self.active_deletion_epoch(*key)
            if blocked_epoch is not None:
                logger.warning(
                    "[INFO] deletion_tombstoned agent=%s session=%s seq=%s epoch=%s",
                    key[0], key[1], envelope.seq, blocked_epoch,
                )
                return AppendResult(
                    status="rejected", event_id=envelope.event_id, seq=envelope.seq,
                    state_version=self._state_version, applied_seq=self._applied.get(key, -1),
                    pending_seqs=self._pending_seqs(key),
                    error_code="deletion_in_progress", http_status=409, retry="poll",
                )

            # ① event_id 幂等（含内存缓冲内的同一 event_id）
            verdict = self._duplicate_verdict(prepared)
            if verdict is not None:
                return verdict

            # ② (agent, session, seq) 已被别的 event_id 占用
            occupied = self._select_by_seq(key, envelope.seq)
            if occupied is not None:
                return self._conflict_result(prepared, "seq 已被其它 event_id 占用")

            applied = self._applied.get(key)
            # ③ 迟到：该 seq 落在已应用连续前缀内
            if applied is not None and envelope.seq <= applied:
                logger.warning(
                    "[INFO] event_too_late agent=%s session=%s seq=%s applied=%s",
                    key[0], key[1], envelope.seq, applied,
                )
                return AppendResult(
                    status="rejected", event_id=envelope.event_id, seq=envelope.seq,
                    state_version=self._state_version, applied_seq=applied,
                    pending_seqs=self._pending_seqs(key),
                    error_code="event_too_late", http_status=409, retry="no",
                )

            # ④ 顺序到达；会话首事件直接建立基线（对齐 event.gap.json 从 seq=1 起算）
            if applied is None or envelope.seq == applied + 1:
                result = self._apply_prepared(prepared)
                if result is None:
                    return self._duplicate_verdict(prepared) or self._conflict_result(
                        prepared, "并发写入已占用该 event_id"
                    )
                if result.error_code is not None:
                    return result
                return self._drain(key, result)

            # ⑤ 缺口
            return self._on_gap(key, prepared)

    def _prepare(self, envelope: EventEnvelope) -> _PreparedEvent:
        """规范化一次：``ts`` 定宽、payload 紧凑序列化 + 指纹、证据引用原样保存。"""
        return _PreparedEvent(
            envelope=envelope,
            ts=normalize_timestamp(envelope.ts),
            payload_json=canonical_json(envelope.payload),
            payload_sha256=envelope.payload_hash,
            evidence_refs_json=canonical_json([ref.to_dict() for ref in envelope.evidence_refs]),
        )

    def _duplicate_verdict(self, prepared: _PreparedEvent) -> AppendResult | None:
        """① 判定：同 ``event_id`` 同内容 → duplicate；内容/位置不同 → conflict。"""
        envelope = prepared.envelope
        key = (envelope.cxo_agent_id, envelope.session_id)

        row = self._select_by_event_id(envelope.event_id)
        if row is not None:
            same = (
                row["payload_sha256"] == prepared.payload_sha256
                and row["cxo_agent_id"] == envelope.cxo_agent_id
                and row["session_id"] == envelope.session_id
                and int(row["seq"]) == envelope.seq
            )
            if same:
                return self._duplicate_result(prepared)
            return self._conflict_result(prepared, "同 event_id 但内容或位置不同")

        buffered = self._buffers.get(key, {}).get(envelope.seq)
        if buffered is not None:
            if buffered.envelope.event_id == envelope.event_id \
                    and buffered.payload_sha256 == prepared.payload_sha256:
                return self._duplicate_result(prepared)
            return self._conflict_result(prepared, "缓冲区内同 seq 已被其它 event_id 占用")
        return None

    def _duplicate_result(self, prepared: _PreparedEvent) -> AppendResult:
        """构造 ``duplicate_ignored``（200、落库 0 行、状态增量 0）。"""
        envelope = prepared.envelope
        key = (envelope.cxo_agent_id, envelope.session_id)
        applied = self._applied.get(key, -1)
        return AppendResult(
            status="duplicate_ignored", event_id=envelope.event_id, seq=envelope.seq,
            state_version=self._state_version, applied_seq=applied,
            pending_seqs=self._pending_seqs(key), buffered_count=self._buffer_total,
        )

    def _conflict_result(self, prepared: _PreparedEvent, reason: str) -> AppendResult:
        """构造 ``event_sequence_conflict``（409、不覆盖旧行、状态不变）。"""
        envelope = prepared.envelope
        key = (envelope.cxo_agent_id, envelope.session_id)
        logger.warning(
            "[INFO] event_sequence_conflict agent=%s session=%s seq=%s event_id=%s：%s",
            key[0], key[1], envelope.seq, envelope.event_id, reason,
        )
        return AppendResult(
            status="rejected", event_id=envelope.event_id, seq=envelope.seq,
            state_version=self._state_version, applied_seq=self._applied.get(key, -1),
            pending_seqs=self._pending_seqs(key),
            error_code="event_sequence_conflict", http_status=409, retry="no",
        )

    def _apply_prepared(self, prepared: _PreparedEvent) -> AppendResult | None:
        """单事务写入事件行 + 三个 checkpoint 键（原子 checkpoint）。

        Returns:
            成功返回 ``applied`` 结果；``INSERT ... RETURNING`` 空行（并发下已被别的连接写入）
            返回 None，由调用方回 ① 重新判定；约束冲突返回 rejected 结果。
        """
        envelope = prepared.envelope
        key = (envelope.cxo_agent_id, envelope.session_id)
        now = _utc_now()
        try:
            self._begin()
            cursor = self._conn.execute(
                INSERT_EVENT_SQL,
                (
                    envelope.event_id, envelope.cxo_agent_id, envelope.session_id,
                    envelope.turn_id, envelope.generation_round, envelope.seq, prepared.ts,
                    envelope.type, envelope.privacy_class, envelope.causation_id,
                    envelope.state_version, envelope.schema_version,
                    prepared.payload_json, prepared.payload_sha256, prepared.evidence_refs_json,
                ),
            )
            if cursor.fetchone() is None:
                self._rollback()
                return None
            self._set_meta(CHECKPOINT_STATE_VERSION, str(envelope.state_version), now)
            self._set_meta(_applied_key(*key), str(envelope.seq), now)
            self._commit()
        except sqlite3.IntegrityError as exc:
            self._rollback()
            if "UNIQUE" in str(exc).upper():
                return self._conflict_result(prepared, f"唯一约束冲突：{exc}")
            return AppendResult(
                status="rejected", event_id=envelope.event_id, seq=envelope.seq,
                state_version=self._state_version, applied_seq=self._applied.get(key, -1),
                error_code="motivation_event_invalid", http_status=422, retry="no",
            )
        except BaseException as exc:  # noqa: BLE001 - 任何异常都必须先回滚再上抛
            self._rollback()
            if isinstance(exc, MotivationV2Error):
                raise
            raise MotivationV2Error(
                "motivation_persist_error",
                f"事件持久化失败：{exc}",
                "same_request_limited",
                {"event_id": envelope.event_id, "error": type(exc).__name__},
            ) from exc

        self._applied[key] = envelope.seq
        self._state_version = envelope.state_version
        return AppendResult(
            status="applied", event_id=envelope.event_id, seq=envelope.seq,
            state_version=self._state_version, applied_seq=envelope.seq,
            pending_seqs=self._pending_seqs(key),
        )

    def _drain(self, key: tuple[str, str], result: AppendResult) -> AppendResult:
        """依次应用缓冲区中连续的后续事件（缺口补齐后一次性推进前缀）。"""
        bucket = self._buffers.get(key)
        while bucket:
            applied = self._applied.get(key)
            expected = 0 if applied is None else applied + 1
            prepared = bucket.pop(expected, None)
            if prepared is None:
                break
            self._buffer_total = max(0, self._buffer_total - 1)
            applied_result = self._apply_prepared(prepared)
            if applied_result is None:
                return self._duplicate_verdict(prepared) or self._conflict_result(
                    prepared, "并发写入已占用该 event_id"
                )
            if applied_result.error_code is not None:
                return applied_result
            result = append_with_pending(applied_result, self._pending_seqs(key))
            if not bucket:
                break
        if not bucket:
            self._buffers.pop(key, None)
            # 缓冲排空 ⇒ 回到 S0 IN_ORDER，缺口状态复位
            self._gap_started.pop(key, None)
            self._gap_closed.discard(key)
        return append_with_pending(result, self._pending_seqs(key))

    def _on_gap(self, key: tuple[str, str], prepared: _PreparedEvent) -> AppendResult:
        """缺口状态机：水位内缓冲 / 超水位或缓冲满关闭缺口。"""
        if key in self._gap_closed:
            return self._gap_closed_result(prepared, "缺口未补齐，禁止跳过")

        started = self._gap_started.get(key)
        if started is None:
            started = self._clock()
            self._gap_started[key] = started

        if self._buffer_total >= self.buffer_max:
            return self._close_gap(key, prepared, "buffer_full")
        if (self._clock() - started) * 1000.0 >= self.watermark_ms:
            return self._close_gap(key, prepared, "watermark_exceeded")

        bucket = self._buffers.setdefault(key, {})
        bucket[prepared.envelope.seq] = prepared
        self._buffer_total += 1
        return AppendResult(
            status="buffered", event_id=prepared.envelope.event_id, seq=prepared.envelope.seq,
            state_version=self._state_version, applied_seq=self._applied.get(key, -1),
            pending_seqs=self._pending_seqs(key), buffered_count=self._buffer_total,
        )

    def _close_gap(self, key: tuple[str, str], prepared: _PreparedEvent, reason: str) -> AppendResult:
        """关闭缺口：登记缺失区间到 ``schema_meta`` 审计键，状态不推进。"""
        missing = self._pending_seqs(key)
        if not missing:
            missing = (prepared.envelope.seq,)
        audit = {
            "reason": reason,
            "applied_seq": self._applied.get(key, -1),
            "incoming_seq": prepared.envelope.seq,
            "missing_seqs": list(missing[:64]),
            "missing_count": len(missing),
            "watermark_ms": self.watermark_ms,
            "buffer_max": self.buffer_max,
            "recorded_at": _utc_now(),
        }
        self._set_meta(_gap_audit_key(*key), json.dumps(audit, ensure_ascii=False, sort_keys=True))
        self._gap_closed.add(key)
        self._gap_started.pop(key, None)
        logger.warning(
            "[INFO] event_gap_closed agent=%s session=%s reason=%s missing=%s",
            key[0], key[1], reason, list(missing[:16]),
        )
        return self._gap_closed_result(prepared, f"缺口关闭（{reason}）", pending=missing)

    def _gap_closed_result(
        self,
        prepared: _PreparedEvent,
        reason: str,
        pending: Sequence[int] | None = None,
    ) -> AppendResult:
        """构造 ``event_gap_closed``（409 / retry=after_repair / 必须显式补齐）。"""
        envelope = prepared.envelope
        key = (envelope.cxo_agent_id, envelope.session_id)
        return AppendResult(
            status="rejected", event_id=envelope.event_id, seq=envelope.seq,
            state_version=self._state_version, applied_seq=self._applied.get(key, -1),
            pending_seqs=tuple(pending) if pending is not None else self._pending_seqs(key),
            error_code="event_gap_closed", http_status=409, retry="after_repair",
            gap_must_be_filled_explicitly=True, buffered_count=self._buffer_total,
        )

    def _pending_seqs(self, key: tuple[str, str]) -> tuple[int, ...]:
        """缺失 seq 集合：``[applied+1, 缓冲区最大 seq]`` 内未被缓冲的 seq。"""
        applied = self._applied.get(key)
        start = 0 if applied is None else applied + 1
        bucket = self._buffers.get(key) or {}
        if not bucket:
            return ()
        buffered = set(bucket)
        top = max(buffered)
        if top < start:
            return ()
        return tuple(seq for seq in range(start, top + 1) if seq not in buffered)

    # ------------------------------------------------------------------ 查询
    def _select_by_event_id(self, event_id: str) -> sqlite3.Row | None:
        """按 ``event_id`` 点查（含已脱敏行）。"""
        return self._conn.execute(
            f"SELECT {EVENT_COLUMNS} FROM events WHERE event_id = ?", (event_id,)
        ).fetchone()

    def _select_by_seq(self, key: tuple[str, str], seq: int) -> sqlite3.Row | None:
        """按 ``(agent, session, seq)`` 点查（含已脱敏行：seq 不因脱敏而释放）。"""
        return self._conn.execute(
            f"SELECT {EVENT_COLUMNS} FROM events "
            "WHERE cxo_agent_id = ? AND session_id = ? AND seq = ?",
            (key[0], key[1], seq),
        ).fetchone()

    @property
    def state_version(self) -> int:
        """当前已应用的全局 ``state_version``（来自 checkpoint）。"""
        return self._state_version

    @property
    def epoch(self) -> int:
        """本写进程的启动 epoch（用于识别旧进程迟到写入）。"""
        return self._epoch

    def checkpoint(self, cxo_agent_id: str, session_id: str) -> int:
        """该会话的连续已应用前缀 ``last_applied_seq``（无记录返回 -1）。"""
        return self._applied.get((cxo_agent_id, session_id), -1)

    def pending_seqs(self, cxo_agent_id: str, session_id: str) -> tuple[int, ...]:
        """该会话当前缺失的 ``seq`` 区间（未超水位时即为缓冲缺口）。"""
        return self._pending_seqs((cxo_agent_id, session_id))

    def buffered_seqs(self, cxo_agent_id: str, session_id: str) -> tuple[int, ...]:
        """该会话内存缓冲中的 ``seq``（用于与 ``pending_seqs`` 对账）。"""
        return tuple(sorted(self._buffers.get((cxo_agent_id, session_id), {})))

    def buffered_count(self) -> int:
        """全局缓冲条数（不得超过 ``buffer_max``）。"""
        return self._buffer_total

    def gap_audit(self, cxo_agent_id: str, session_id: str) -> dict[str, Any] | None:
        """读取缺口关闭审计记录（无记录返回 None）。"""
        raw = self._meta(_gap_audit_key(cxo_agent_id, session_id))
        return None if raw is None else json.loads(raw)

    def read_event(self, event_id: str) -> StoredEvent | None:
        """按 ``event_id`` 读取一行（已脱敏行照常返回，但 ``payload`` 为 None）。"""
        row = self._select_by_event_id(event_id)
        return None if row is None else _row_to_stored(row)

    def read_live_payload(self, event_id: str) -> dict[str, Any]:
        """读取活行 payload；已脱敏行按删除状态返回 ``deletion_in_progress``/``deletion_failed``。

        Raises:
            MotivationV2Error: ``motivation_event_invalid``（未知 id）或
                ``deletion_in_progress`` / ``deletion_failed``（旧 ref 不可读）。
        """
        row = self._select_by_event_id(event_id)
        if row is None:
            raise invalid_event(f"未知 event_id：{event_id}")
        if not int(row["deleted"]):
            return json.loads(row["payload_json"])
        epoch = int(row["deletion_epoch"])
        deletion = self._conn.execute(
            "SELECT status FROM deletions WHERE deletion_epoch = ?", (epoch,)
        ).fetchone()
        status = deletion["status"] if deletion is not None else "failed"
        code = "deletion_in_progress" if status in ("accepted", "propagating") else "deletion_failed"
        raise MotivationV2Error(
            code,
            f"旧 ref 不可读：event_id={event_id} 已被 deletion_epoch={epoch} 脱敏",
            "poll",
            {"event_id": event_id, "deletion_epoch": epoch, "deletion_status": status},
        )

    def replay(self, cxo_agent_id: str, session_id: str | None = None) -> list[StoredEvent]:
        """按 ``(seq, event_id)`` 升序回放；同 ``ts`` 由 ``seq`` 决定顺序（AC-1）。

        Args:
            cxo_agent_id: 会话所属 agent。
            session_id: 指定会话；None 表示该 agent 全部会话（先按 session 再按 seq 排序）。
        """
        if session_id is None:
            rows = self._conn.execute(
                f"SELECT {EVENT_COLUMNS} FROM events WHERE cxo_agent_id = ? "
                "ORDER BY session_id ASC, seq ASC, event_id ASC",
                (cxo_agent_id,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                f"SELECT {EVENT_COLUMNS} FROM events "
                "WHERE cxo_agent_id = ? AND session_id = ? ORDER BY seq ASC, event_id ASC",
                (cxo_agent_id, session_id),
            ).fetchall()
        return [_row_to_stored(row) for row in rows]

    def snapshot_hash(self, cxo_agent_id: str, session_id: str | None = None) -> str:
        """回放状态哈希（design §4.4 口径）。

        输入为按 ``(seq, event_id)`` 升序的逐行
        ``[seq, event_id, ts, type, privacy_class, state_version, payload_sha256,
        deleted, deletion_epoch]``，canonical JSON 后整体 SHA-256。
        未删除数据两次回放必然一致；删除后 ``payload_sha256`` 变 None、``deleted=1``、
        ``deletion_epoch>=1``，哈希必然改变（回放产物须标注 redacted）。
        """
        rows = [
            [
                item.seq, item.event_id, item.ts, item.type, item.privacy_class,
                item.state_version, item.payload_sha256, item.deleted, item.deletion_epoch,
            ]
            for item in self.replay(cxo_agent_id, session_id)
        ]
        return sha256_hex(canonical_json(rows))

    def redacted_entries(self, cxo_agent_id: str, session_id: str | None = None) -> tuple[tuple[int, int], ...]:
        """回放中已被脱敏的 ``(seq, deletion_epoch)`` 集合（回放产物必须显式列出）。"""
        return tuple(
            (item.seq, item.deletion_epoch)
            for item in self.replay(cxo_agent_id, session_id)
            if item.redacted
        )

    # ------------------------------------------------------------------ 删除与 tombstone
    def create_deletion(
        self,
        *,
        scope: str,
        cxo_agent_id: str | None = None,
        session_id: str | None = None,
        episode_id: str | None = None,
        export_id: str | None = None,
        deletion_id: str | None = None,
        now: str | None = None,
    ) -> DeletionReceipt:
        """登记删除请求并分配全局单调 ``deletion_epoch``（状态 ``accepted``）。

        Args:
            scope: ``agent`` / ``session`` / ``episode`` / ``export``。
            cxo_agent_id: 作用域 agent（``export`` 可空）。
            session_id: ``scope='session'`` 必填。
            episode_id: ``scope='episode'`` 必填。
            export_id: ``scope='export'`` 必填（成员表属 T14，删除时由调用方给出 id 列表）。
            deletion_id: 指定 id（缺省自动生成）。
            now: 覆盖时间戳（测试用）。
        """
        if scope not in DELETION_SCOPES:
            raise invalid_event(f"scope 非法：{scope!r}")
        if scope != "export" and not cxo_agent_id:
            raise invalid_event(f"scope={scope} 必须给出 cxo_agent_id")
        if scope == "session" and not session_id:
            raise invalid_event("scope=session 必须给出 session_id")
        if scope == "episode" and not episode_id:
            raise invalid_event("scope=episode 必须给出 episode_id")
        if scope == "export" and not export_id:
            raise invalid_event("scope=export 必须给出 export_id")

        stamp = now or _utc_now()
        with self._lock:
            self._begin()
            try:
                current = int(self._meta(LAST_DELETION_EPOCH) or 0)
                epoch = current + 1
                self._set_meta(LAST_DELETION_EPOCH, str(epoch), stamp)
                new_id = deletion_id or f"del-{uuid.uuid4().hex[:16]}"
                self._conn.execute(
                    "INSERT INTO deletions (deletion_id, scope, scope_agent_id, scope_session_id, "
                    "scope_episode_id, scope_export_id, status, deletion_epoch, requested_at, "
                    "updated_at) VALUES (?, ?, ?, ?, ?, ?, 'accepted', ?, ?, ?)",
                    (new_id, scope, cxo_agent_id, session_id, episode_id, export_id,
                     epoch, stamp, stamp),
                )
                self._commit()
            except BaseException:
                self._rollback()
                raise
        return DeletionReceipt(
            deletion_id=new_id,
            status="accepted",
            cxo_delete_ok=False,
            cx_s_delete_ok=False,
            all_old_refs_unreadable=False,
            deletion_epoch=epoch,
            scope=scope,
        )

    def delete_by_scope(
        self,
        deletion_id: str,
        *,
        cx_s_delete_ok: bool = False,
        failures: Sequence[str] = (),
        next_retry_at: str | None = None,
        export_event_ids: Sequence[str] | None = None,
        retry: bool = True,
        cx_s_deleted: int | None = None,
        now: str | None = None,
    ) -> DeletionReceipt:
        """执行本地脱敏 + tombstone，并按对端结果推进回执状态（单事务，幂等可重放）。

        Args:
            deletion_id: ``create_deletion`` 返回的 id。
            cx_s_delete_ok: 对端（CX-S）是否已确认删除；只有两仓均 ok 才写 ``deleted``。
            failures: 失败项（非空则落 ``pending_retry`` 并给出 ``next_retry_at``）。
            next_retry_at: 显式指定下一次重试时间（缺省按重试间隔推算）。
            export_event_ids: ``scope='export'`` 时的成员 event_id 列表（T14 提供）。
            retry: 失败时是否排定重试（``False`` → ``failed``，``True`` → ``pending_retry``）。
            cx_s_deleted: 对端自报的删除条数（``None`` 时沿用本地条数，保持历史口径）。
            now: 覆盖时间戳（测试用）。
        """
        stamp = now or _utc_now()
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM deletions WHERE deletion_id = ?", (deletion_id,)
            ).fetchone()
            if row is None:
                raise MotivationV2Error(
                    "deletion_failed",
                    f"未登记的 deletion_id：{deletion_id}（必须先 create_deletion）",
                    "poll",
                )
            scope = row["scope"]
            epoch = int(row["deletion_epoch"])

            self._begin()
            try:
                targets = self._select_deletion_targets(dict(row), export_event_ids)
                ids = [item["event_id"] for item in targets]
                if ids:
                    self._conn.executemany(
                        "UPDATE events SET payload_json = NULL, payload_sha256 = NULL, "
                        "deleted = 1, deletion_epoch = ? WHERE event_id = ?",
                        [(epoch, event_id) for event_id in ids],
                    )
                    self._conn.executemany(
                        "INSERT OR IGNORE INTO tombstones (event_id_sha256, cxo_agent_id, "
                        "session_id, seq, type, ts, deletion_id, deletion_epoch, deleted_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        [
                            (
                                sha256_hex(item["event_id"]), item["cxo_agent_id"],
                                item["session_id"], int(item["seq"]), item["type"],
                                item["ts"], deletion_id, epoch, stamp,
                            )
                            for item in targets
                        ],
                    )

                cxo_deleted = int(self._conn.execute(
                    "SELECT COUNT(*) AS n FROM events WHERE deletion_epoch = ?", (epoch,)
                ).fetchone()["n"])
                failure_list = list(failures)
                if cx_s_delete_ok:
                    status = "deleted"
                    failures_json = "[]"
                    next_retry = None
                    cx_s_ok = 1
                    cx_s_count = cxo_deleted if cx_s_deleted is None else int(cx_s_deleted)
                elif failure_list:
                    status = "pending_retry" if retry else "failed"
                    failures_json = canonical_json(failure_list)
                    next_retry = next_retry_at or self._default_retry_at(stamp)
                    cx_s_ok = 0
                    cx_s_count = 0
                else:
                    status = "propagating"
                    failures_json = "[]"
                    next_retry = next_retry_at
                    cx_s_ok = 0
                    cx_s_count = 0

                if row["status"] == "deleted" and not failure_list:
                    # 已是两仓终态：幂等重放不得把回执降级回 propagating
                    status, cx_s_ok, cx_s_count = "deleted", 1, cxo_deleted
                    failures_json, next_retry = "[]", None

                # all_old_refs_unreadable 只在两仓均删净时为真（AC-10：单侧删净不得宣称）
                all_refs_unreadable = 1 if status == "deleted" else 0

                self._conn.execute(
                    "UPDATE deletions SET status = ?, cx_s_delete_ok = ?, cx_s_deleted = ?, "
                    "cxo_delete_ok = 1, cxo_deleted = ?, all_old_refs_unreadable = ?, "
                    "failures_json = ?, next_retry_at = ?, updated_at = ? "
                    "WHERE deletion_id = ?",
                    (status, cx_s_ok, cx_s_count, cxo_deleted, all_refs_unreadable,
                     failures_json, next_retry, stamp, deletion_id),
                )
                self._commit()
            except BaseException:
                self._rollback()
                raise

        logger.info(
            "[INFO] deletion %s scope=%s epoch=%s status=%s redacted=%s",
            deletion_id, scope, epoch, status, cxo_deleted,
        )
        return self.get_deletion(deletion_id)

    def _select_deletion_targets(
        self, deletion: Mapping[str, Any], export_event_ids: Sequence[str] | None
    ) -> list[dict[str, Any]]:
        """按作用域选出待脱敏的活行（选择集必须与 tombstone 集完全一致）。

        注意：``episode`` 作用域只能命中 ``appraisal.created`` 的 ``episode_id`` 与
        ``evidence_refs[kind=episode]``，信封本身没有 ``episode_id``，覆盖不足（design D-6）。
        """
        base = "SELECT event_id, cxo_agent_id, session_id, seq, type, ts FROM events " \
               "WHERE deleted = 0"
        scope = deletion["scope"]
        if scope == "agent":
            sql = base + " AND cxo_agent_id = ?"
            params: list[Any] = [deletion["scope_agent_id"]]
        elif scope == "session":
            sql = base + " AND cxo_agent_id = ? AND session_id = ?"
            params = [deletion["scope_agent_id"], deletion["scope_session_id"]]
        elif scope == "episode":
            sql = (
                base + " AND cxo_agent_id = ? AND ("
                "json_extract(payload_json, '$.episode_id') = ?"
                " OR EXISTS (SELECT 1 FROM json_each(events.evidence_refs_json) AS r "
                "WHERE json_extract(r.value, '$.kind') = 'episode' "
                "AND json_extract(r.value, '$.ref') = ?))"
            )
            params = [
                deletion["scope_agent_id"], deletion["scope_episode_id"],
                deletion["scope_episode_id"],
            ]
        else:  # export：成员表属 T14，本层只接受显式列表
            ids = list(export_event_ids or ())
            if not ids:
                return []
            placeholders = ",".join("?" for _ in ids)
            sql = base + f" AND event_id IN ({placeholders})"
            params = ids
        return [dict(row) for row in self._conn.execute(sql, params).fetchall()]

    def deletion_target_ids(
        self, deletion_id: str, export_event_ids: Sequence[str] | None = None
    ) -> list[str]:
        """本次删除将要脱敏的 ``event_id`` 列表（必须在 ``delete_by_scope`` **之前**取）。

        删除后选择集恒为空（``deleted=0`` 过滤），因此该列表也是事后校验"旧 ref 是否
        全部不可读"的唯一凭据（AC-10：不得只信单侧自述）。

        Raises:
            MotivationV2Error: ``deletion_failed``（未登记的 deletion_id）。
        """
        row = self._conn.execute(
            "SELECT * FROM deletions WHERE deletion_id = ?", (deletion_id,)
        ).fetchone()
        if row is None:
            raise MotivationV2Error(
                "deletion_failed", f"未登记的 deletion_id：{deletion_id}", "poll"
            )
        targets = self._select_deletion_targets(dict(row), export_event_ids)
        return [str(item["event_id"]) for item in targets]

    def active_deletion_epoch(
        self, cxo_agent_id: str, session_id: str | None = None
    ) -> int | None:
        """覆盖该 ``(agent, session)`` 且已进入传播的删除 ``deletion_epoch``（无则 None）。

        用于 tombstone 写入闸门：``accepted`` 尚未传播，不算已墓碑化。
        """
        rows = self._conn.execute(
            "SELECT deletion_epoch FROM deletions WHERE status IN "
            "('propagating', 'pending_retry', 'failed', 'deleted') "
            "AND scope IN ('agent', 'session') "
            "AND (scope_agent_id IS NULL OR scope_agent_id = ?) "
            "AND (scope_session_id IS NULL OR scope_session_id = ?) "
            "ORDER BY deletion_epoch DESC",
            (cxo_agent_id, session_id),
        ).fetchall()
        return int(rows[0]["deletion_epoch"]) if rows else None

    def _default_retry_at(self, stamp: str) -> str:
        """按重试间隔推算下一次重试时间（``next_retry_at`` 必须非空）。"""
        parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        return normalize_timestamp(
            (parsed + timedelta(seconds=self._retry_interval_s)).isoformat()
        )

    def get_deletion(self, deletion_id: str) -> DeletionReceipt:
        """读取删除回执（``deletionReceipt`` 形状）。

        Raises:
            MotivationV2Error: ``deletion_failed``（未知 id）。
        """
        row = self._conn.execute(
            "SELECT * FROM deletions WHERE deletion_id = ?", (deletion_id,)
        ).fetchone()
        if row is None:
            raise MotivationV2Error("deletion_failed", f"未登记的 deletion_id：{deletion_id}", "poll")
        return DeletionReceipt(
            deletion_id=row["deletion_id"],
            status=row["status"],
            cxo_delete_ok=bool(row["cxo_delete_ok"]),
            cx_s_delete_ok=bool(row["cx_s_delete_ok"]),
            all_old_refs_unreadable=bool(row["all_old_refs_unreadable"]),
            deletion_epoch=int(row["deletion_epoch"]),
            failures=tuple(json.loads(row["failures_json"])),
            cxo_deleted=int(row["cxo_deleted"]),
            cx_s_deleted=int(row["cx_s_deleted"]),
            next_retry_at=row["next_retry_at"],
            scope=row["scope"],
        )

    def tombstones(self, deletion_id: str | None = None) -> list[dict[str, Any]]:
        """读取删除审计行（只含 ``event_id`` 哈希与 ``seq``，不含原文）。"""
        if deletion_id is None:
            rows = self._conn.execute(
                "SELECT * FROM tombstones ORDER BY deletion_epoch ASC, seq ASC"
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM tombstones WHERE deletion_id = ? ORDER BY seq ASC",
                (deletion_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------------ 生命周期
    def close(self) -> None:
        """关闭连接（幂等）。"""
        with self._lock:
            try:
                self._conn.close()
            except sqlite3.Error:  # pragma: no cover - 重复关闭不报错
                pass

    def __enter__(self) -> "EventStore":
        """支持 ``with EventStore(...) as store:``。"""
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        """退出时关闭连接。"""
        self.close()


def append_with_pending(result: AppendResult, pending: tuple[int, ...]) -> AppendResult:
    """替换结果的 ``pending_seqs``（保持不可变语义，避免就地修改）。"""
    return AppendResult(
        status=result.status,
        event_id=result.event_id,
        seq=result.seq,
        state_version=result.state_version,
        applied_seq=result.applied_seq,
        pending_seqs=pending,
        error_code=result.error_code,
        http_status=result.http_status,
        retry=result.retry,
        gap_must_be_filled_explicitly=result.gap_must_be_filled_explicitly,
        buffered_count=result.buffered_count,
    )


def _row_to_stored(row: sqlite3.Row) -> StoredEvent:
    """``events`` 行 → ``StoredEvent``（脱敏行 payload 为 None）。"""
    payload_raw = row["payload_json"]
    return StoredEvent(
        event_id=row["event_id"],
        cxo_agent_id=row["cxo_agent_id"],
        session_id=row["session_id"],
        seq=int(row["seq"]),
        ts=row["ts"],
        type=row["type"],
        privacy_class=row["privacy_class"],
        state_version=None if row["state_version"] is None else int(row["state_version"]),
        payload=None if payload_raw is None else json.loads(payload_raw),
        payload_sha256=row["payload_sha256"],
        evidence_refs=tuple(json.loads(row["evidence_refs_json"] or "[]")),
        turn_id=row["turn_id"],
        generation_round=(
            None if row["generation_round"] is None else int(row["generation_round"])
        ),
        causation_id=row["causation_id"],
        deleted=int(row["deleted"]),
        deletion_epoch=int(row["deletion_epoch"]),
    )


def _peek(event: Any, key: str) -> Any:
    """从入参中尽力取出字段值（构造拒绝结果用，不做校验）。"""
    if isinstance(event, EventEnvelope):
        return getattr(event, key, None)
    if isinstance(event, Mapping):
        return event.get(key)
    return None


def _safe_int(value: Any, fallback: int) -> int:
    """宽松取整（拒绝结果里只做展示，不因入参类型再次抛错）。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback
