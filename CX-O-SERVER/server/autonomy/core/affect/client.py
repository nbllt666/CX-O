"""T8 CX-S affect 客户端：超时、有限重试、熔断、能力缓存与显式 ``null`` 继续。

口径来源（只读）：

* ``contracts/design/t8_arbitration.md`` §4（端点分类、熔断状态机、两类有限重试、
  两种 CX-S 故障的区分、生成前 vs 流开始后、能力缓存）、§3.3 P10。
* ``contracts/core/motivation_v2.pyi::AffectClient``：``precheck`` / ``submit_binding`` /
  ``delete`` 的返回与异常。
* ``contracts/design/t7_precheck_service.md`` §2：E1~E6 端点与路径；同文件
  ``/v1/affect/decision`` 为纯判定端点（``state/episode/knob`` → ``Decision``，
  判定与推理归 CX-S，CX-O 只装配与降级）。
* ``contracts/core/errors.md``：六值 ``retry``（**不新增码**）。

三条硬约束（写死）：

1. **affect 故障可退化**：``affect_precheck`` / ``affect_binding`` / ``capability`` 的
   503/超时 → :class:`AffectUnavailable`（``cx_s_unavailable``，``retry=same_request_limited``），
   由编排层 ``steer:null`` 继续聊天（:func:`null_continue` 返回 ``None``）。
2. **聊天端点故障不可伪报**：主生成 provider 的连接失败/5xx/中断属于既有错误路径，
   一律走 :class:`ChatEndpointUnavailable` 并**原样抛出**——本模块没有任何"把聊天失败
   翻译成 ``steer:null`` 成功"的代码路径（:func:`null_continue` 会重新抛出它）。
3. **两类重试不可互换**：``same_request_limited`` 只允许同一 ``request_key``（同一
   ``steer_request_id`` + 同一 payload）再发一次；``stream_started=true`` 之后任何重试都被
   禁止（改报 ``decision_stream_started`` / ``retry=no``）。
"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Mapping
from urllib import error as urlerror
from urllib import parse as urlparse
from urllib import request as urlrequest

from .models import RETRY_VALUES, MotivationV2Error

#: 端点类（熔断按端点类独立；``deletion`` / ``ack`` 不参与熔断，见 design §4.2）。
ENDPOINT_PRECHECK = "affect_precheck"
ENDPOINT_BINDING = "affect_binding"
ENDPOINT_CAPABILITY = "capability"
#: 纯判定端点类：**不参与熔断**（design §4.2 的熔断只作用于三类端点），
#: 判定失败由调用方按 ``AffectUnavailable`` 降级。
ENDPOINT_DECISION = "affect_decision"

#: 判定端点路径（``contracts/design/t7_precheck_service.md`` / CX-S ``app.py`` 同名）。
DECISION_PATH = "/v1/affect/decision"

#: 参与熔断的三类端点（design §4.2 明文只作用于这三类）。
BREAKER_ENDPOINTS: tuple[str, ...] = (
    ENDPOINT_PRECHECK,
    ENDPOINT_BINDING,
    ENDPOINT_CAPABILITY,
)

#: 单次调用超时（秒）：affect 全流程在 t0 之前的有限预算内。
DEFAULT_TIMEOUT_S = 2.0

#: 同一 request_key 的最大传输次数（``same_request_limited`` = 至多再发一次）。
DEFAULT_MAX_ATTEMPTS = 2

#: 熔断三阈值（design §4.2 / D-5：实现期常量，允许覆盖）。
DEFAULT_FAILURE_THRESHOLD = 3
DEFAULT_COOLDOWN_S = 30.0
DEFAULT_MAX_COOLDOWN_S = 300.0

#: 能力缓存 TTL：复用 ``request_cache_ttl_s``（默认 300s）。
DEFAULT_CAPABILITY_TTL_S = 300.0

#: 负缓存时长（design §4.6 D-5 暂定 5s）。
DEFAULT_NEGATIVE_TTL_S = 5.0

#: 可重试的 HTTP 状态（5xx / 408 / 429）。
RETRYABLE_STATUS: frozenset[int] = frozenset({408, 429, 500, 502, 503, 504})

#: 命中即立即清除能力缓存（design §4.6「失效触发」）。
INVALIDATE_CODES: frozenset[str] = frozenset(
    {"model_incompatible", "compat_mismatch", "unsupported_model_for_affect"}
)

#: ``request_key`` 记账上限（防止长跑进程无限增长）。
MAX_TRACKED_REQUESTS = 512


# ====================================================================== 传输层
@dataclass(frozen=True)
class HttpResponse:
    """传输层返回的最小信封（``transport`` 只需提供 ``status`` 与已解析的 ``body``）。"""

    status: int
    body: Any = None


def _urllib_transport(
    method: str, url: str, payload: Mapping[str, Any] | None, *, timeout_s: float
) -> HttpResponse:
    """标准库传输（默认实现）：超时由 ``timeout_s`` 控制，4xx/5xx 以 ``HttpResponse`` 返回。"""
    data = None
    headers = {"Content-Type": "application/json"}
    if method.upper() != "GET" and payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urlrequest.Request(url, data=data, method=method.upper(), headers=headers)
    try:
        with urlrequest.urlopen(request, timeout=float(timeout_s)) as response:
            raw = response.read()
            return HttpResponse(status=int(response.status), body=_loads(raw))
    except urlerror.HTTPError as exc:  # 4xx/5xx 也要读回错误信封
        raw = exc.read()
        return HttpResponse(status=int(exc.code), body=_loads(raw))


def _loads(raw: bytes) -> Any:
    """字节 → JSON（空体返回 ``None``，非 JSON 原样解码为文本）。"""
    if not raw:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return raw.decode("utf-8", errors="replace")


# ====================================================================== 异常
class AffectUnavailable(MotivationV2Error):
    """affect 端点不可用（503/超时/熔断）：可退化为 ``steer:null`` 并继续聊天。"""

    def __init__(
        self,
        message: str,
        *,
        retry: str = "same_request_limited",
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__("cx_s_unavailable", message, retry, dict(details or {}) or None)


class DecisionStreamStarted(MotivationV2Error):
    """首 token 已对外可见：禁止任何整轮重试（``retry=no``）。"""

    def __init__(self, message: str, *, details: Mapping[str, Any] | None = None) -> None:
        super().__init__("decision_stream_started", message, "no", dict(details or {}) or None)


class ChatEndpointUnavailable(Exception):
    """聊天端点整体不可用（连接失败 / 5xx / 中断）。

    属既有 provider 错误/failover 路径：**不得**被翻译成 ``steer:null`` 成功，
    也不得被 :func:`null_continue` 吞掉（design §4.4）。
    """

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.details = dict(details or {})


def null_continue(error: BaseException) -> None:
    """按故障发生点归因：affect 故障 → ``None``（steer 走 null）；聊天故障 → 原样抛出。

    Args:
        error: 捕获到的异常。

    Returns:
        ``None``：调用方以 ``steer=null`` 继续聊天。

    Raises:
        BaseException: 非 affect 故障（含 :class:`ChatEndpointUnavailable`）原样重抛，
            禁止在这里把聊天端点故障伪报为"已以 null 继续"。
    """
    if isinstance(error, AffectUnavailable):
        return None
    raise error


# ====================================================================== 熔断
@dataclass
class Breaker:
    """端点级熔断：``closed`` →（连续失败 ≥ 阈值）→ ``open`` →（冷却到期）→ ``half_open``。

    ``half_open`` 只放行**单个**探针；探针成功回 ``closed``，失败回 ``open`` 且冷却翻倍
    （上限 :data:`DEFAULT_MAX_COOLDOWN_S`）。
    """

    failure_threshold: int = DEFAULT_FAILURE_THRESHOLD
    cooldown_s: float = DEFAULT_COOLDOWN_S
    max_cooldown_s: float = DEFAULT_MAX_COOLDOWN_S
    state: str = "closed"
    consecutive_failures: int = 0
    opened_at: float | None = None
    cooldown: float = DEFAULT_COOLDOWN_S
    probe_in_flight: bool = False

    def __post_init__(self) -> None:
        """冷却基准从 ``cooldown_s`` 初始化（避免与 ``cooldown_s`` 分叉）。"""
        self.cooldown = float(self.cooldown_s)

    def allow(self, now: float) -> bool:
        """当前时刻是否允许发起一次调用（``open`` 冷却期内一律拒绝，不发起网络）。"""
        if self.state == "closed":
            return True
        if self.state == "open":
            if self.opened_at is not None and float(now) - self.opened_at >= self.cooldown:
                self.state = "half_open"
                self.probe_in_flight = True
                return True
            return False
        if self.probe_in_flight:
            return False
        self.probe_in_flight = True
        return True

    def record_success(self) -> None:
        """单次成功：回到 ``closed`` 并复位计数与冷却。"""
        self.state = "closed"
        self.consecutive_failures = 0
        self.opened_at = None
        self.cooldown = float(self.cooldown_s)
        self.probe_in_flight = False

    def record_failure(self, now: float) -> None:
        """单次失败：累计计数；探针失败或达阈值即 ``open``（探针失败冷却翻倍）。"""
        was_probe = self.state == "half_open"
        self.probe_in_flight = False
        self.consecutive_failures += 1
        if was_probe or self.consecutive_failures >= self.failure_threshold:
            self.state = "open"
            self.opened_at = float(now)
            if was_probe:
                self.cooldown = min(self.cooldown * 2.0, float(self.max_cooldown_s))

    def snapshot(self) -> dict[str, Any]:
        """审计快照（进 ``audit.breaker_state`` 与 ``PolicyDecision`` 留证）。"""
        return {
            "state": self.state,
            "consecutive_failures": self.consecutive_failures,
            "opened_at": self.opened_at,
            "cooldown_s": self.cooldown,
        }


# ====================================================================== 客户端
class AffectClient:
    """CX-S affect 端点客户端（precheck / bind / ack / capabilities / delete）。

    Args:
        base_url: CX-S 基址（``motivation_v2_config.schema.json#cx_s_base_url``）。
        transport: 传输函数 ``(method, url, payload, *, timeout_s) -> HttpResponse``；
            缺省为 :func:`_urllib_transport`（单测注入替身即可零网络）。
        timeout_s: 单次调用超时。
        max_attempts: 同一 ``request_key`` 的最大传输次数（默认 2 = 原发 1 + 限一次重试）。
        failure_threshold / cooldown_s / max_cooldown_s: 熔断三阈值。
        capability_ttl_s: 能力缓存 TTL（复用 ``request_cache_ttl_s``）。
        negative_ttl_s: 能力查询失败的负缓存时长。
        clock: 单调时钟（默认 ``time.monotonic``；单测注入可控时钟）。

    Constraints:
        * 熔断只作用于 :data:`BREAKER_ENDPOINTS` 三类；删除与 ack 不参与熔断。
        * 重试复用**同一** payload 与 ``request_key``（绝不重新分配 ``steer_request_id``）。
        * ``stream_started`` 之后不重试。
    """

    def __init__(
        self,
        *,
        base_url: str = "http://127.0.0.1:8082",
        transport: Callable[..., HttpResponse] | None = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        failure_threshold: int = DEFAULT_FAILURE_THRESHOLD,
        cooldown_s: float = DEFAULT_COOLDOWN_S,
        max_cooldown_s: float = DEFAULT_MAX_COOLDOWN_S,
        capability_ttl_s: float = DEFAULT_CAPABILITY_TTL_S,
        negative_ttl_s: float = DEFAULT_NEGATIVE_TTL_S,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.base_url = str(base_url).rstrip("/")
        self.timeout_s = float(timeout_s)
        self.max_attempts = max(1, int(max_attempts))
        self.capability_ttl_s = float(capability_ttl_s)
        self.negative_ttl_s = float(negative_ttl_s)
        self._transport = transport or _urllib_transport
        self._clock = clock or time.monotonic
        self._breakers = {
            name: Breaker(
                failure_threshold=failure_threshold,
                cooldown_s=cooldown_s,
                max_cooldown_s=max_cooldown_s,
            )
            for name in BREAKER_ENDPOINTS
        }
        self._attempts: dict[str, int] = {}
        self._capability: dict[str, Any] | None = None
        self._stream_started = False
        self.audit: list[dict[str, Any]] = []
        self.transport_calls = 0

    # ------------------------------------------------------------ 状态
    def breaker_state(self, endpoint: str) -> str:
        """读取某端点类的熔断状态（未知端点类按 ``closed``）。"""
        breaker = self._breakers.get(endpoint)
        return breaker.state if breaker is not None else "closed"

    def breaker_snapshot(self) -> dict[str, Any]:
        """全部端点类的熔断快照（审计用）。"""
        return {name: breaker.snapshot() for name, breaker in self._breakers.items()}

    def set_stream_started(self, started: bool = True) -> None:
        """标记首 token 是否已对外可见；为 ``True`` 时禁止任何重试。"""
        self._stream_started = bool(started)

    @property
    def stream_started(self) -> bool:
        """首 token 是否已对外可见。"""
        return self._stream_started

    def invalidate_capabilities(self) -> None:
        """立即清除能力缓存（``model_incompatible`` / ``compat_mismatch`` / 不支持模型）。"""
        self._capability = None

    # ------------------------------------------------------------ 端点
    def precheck(
        self, request: Mapping[str, Any], *, request_key: str | None = None
    ) -> dict[str, Any]:
        """E1 预检，返回 ``precheckResponse`` 信封（``{precheck, bindings[]}``）。

        Raises:
            AffectUnavailable: 5xx/超时/熔断（可 ``steer:null`` 继续）。
            MotivationV2Error: 服务端语义错误（``agent_mapping_missing`` /
                ``a10_unavailable`` / ``intent_expired`` 等），按六值 ``retry`` 处理。
            DecisionStreamStarted: 流已开始且发生可重试失败（禁止重试）。
        """
        return self._request(
            ENDPOINT_PRECHECK,
            "POST",
            "/v1/affect/precheck",
            dict(request),
            request_key=request_key,
        )

    def safe_precheck(
        self, request: Mapping[str, Any], *, request_key: str | None = None
    ) -> dict[str, Any] | None:
        """预检的"显式 null 继续"包装：仅在 :class:`AffectUnavailable` 时返回 ``None``。

        语义错误与聊天端点故障**不会**被吞掉（前者按 ``retry`` 处理，后者由
        :class:`ChatEndpointUnavailable` 原样上报）。
        """
        try:
            return self.precheck(request, request_key=request_key)
        except AffectUnavailable as exc:
            self.audit.append(
                {
                    "event": "steer_null_continue",
                    "error_code": exc.error_code,
                    "retry": exc.retry,
                    "details": dict(exc.details or {}),
                }
            )
            return None

    def bind(
        self, binding: Mapping[str, Any], *, request_key: str | None = None
    ) -> dict[str, Any]:
        """E2 提交 binding（``selected → committed``），返回 ``issuedBinding``。"""
        return self._request(
            ENDPOINT_BINDING,
            "POST",
            "/v1/affect/bind",
            dict(binding),
            request_key=request_key,
        )

    def ack(
        self, steer_request_id: int, *, binding_id: str | None = None
    ) -> dict[str, Any]:
        """E3 查询 binding 状态与引擎 ack（只读，不参与熔断、不重试）。"""
        query = {"steer_request_id": int(steer_request_id)}
        if binding_id:
            query["binding_id"] = str(binding_id)
        return self._request(
            None,
            "GET",
            f"/v1/affect/ack?{urlparse.urlencode(query)}",
            None,
            request_key=f"ack:{steer_request_id}:{binding_id or ''}",
            allow_retry=False,
        )

    def capabilities(self, *, model_tag: str = "", force: bool = False) -> dict[str, Any]:
        """E4 能力查询（带 TTL 缓存与负缓存；失效触发见 :data:`INVALIDATE_CODES`）。"""
        key = f"{self.base_url}|{model_tag}"
        cached = self._capability
        now = self._clock()
        if cached is not None and not force and cached["key"] == key:
            ttl = self.capability_ttl_s if cached["ok"] else self.negative_ttl_s
            age = now - float(cached["fetched_at"])
            if age < ttl:
                self.audit.append({"event": "capability_cache_hit", "age_s": age, "ok": cached["ok"]})
                if not cached["ok"]:
                    raise AffectUnavailable(
                        "能力查询处于负缓存期，不发起新查询",
                        details={"model_tag": model_tag, "age_s": age},
                    )
                return dict(cached["body"] or {})
        path = "/v1/affect/capabilities"
        if model_tag:
            path = f"{path}?{urlparse.urlencode({'model_tag': model_tag})}"
        # 上一份缓存（正/负）已过期：这是一次**新**查询，清掉旧的失败计数
        self._attempts.pop(f"capability:{key}", None)
        try:
            body = self._request(
                ENDPOINT_CAPABILITY, "GET", path, None, request_key=f"capability:{key}"
            )
        except AffectUnavailable:
            self._capability = {"key": key, "ok": False, "body": None, "fetched_at": self._clock()}
            raise
        self._capability = {
            "key": key,
            "ok": True,
            "body": dict(body or {}),
            "fetched_at": self._clock(),
        }
        return dict(body or {})

    def delete(
        self, deletion: Mapping[str, Any], *, deletion_id: str | None = None
    ) -> dict[str, Any]:
        """E5 提交删除作业，返回 ``deletionReceipt``（失败只 ``poll``，不重发）。"""
        return self._request(
            None,
            "POST",
            "/v1/affect/delete",
            dict(deletion),
            request_key=f"delete:{deletion_id or deletion.get('deletion_id') or ''}",
            allow_retry=False,
        )

    def decide(
        self,
        state: Mapping[str, Any] | None,
        episode: Mapping[str, Any] | None,
        knob: float | int | Mapping[str, Any] | None = None,
        *,
        trace_id: str | None = None,
    ) -> dict[str, Any]:
        """判定端点：``state/episode/knob`` → CX-S ``Decision``（纯判定，不伪造）。

        Args:
            state: 动力学状态（``{need_id: value}`` / ``self_*`` / ``user_*``）；``None``
                表示本次没有 needs 快照，CX-S 只按 ``episode`` 的 appraisal 判定。
            episode: ``episode`` 形状的只读快照（``valence`` / ``arousal`` / ``confidence``…）。
            knob: 强度旋钮（``0~1`` 浮点或 ``resolve_knob`` 认的映射）。
            trace_id: 调用链标识（随请求下发，写入 CX-S 审计与 ``Decision.trace_id``）。

        Returns:
            CX-S 原样 ``Decision`` 字典（``emotion_word`` / ``dir_id`` / ``intensity`` /
            ``intent`` / ``knob`` / ``unavailable`` 等）。

        Raises:
            AffectUnavailable: 5xx / 超时 / 同一请求重试上限 / 返回体非对象，以及服务端
                拒绝判定（原 ``error_code`` 保留在 ``details``）——调用方据此降级，
                **不得**用本地标签冒充判定结果。
            DecisionStreamStarted: 首 token 已出后的可重试失败（禁止整轮重试）。
        """
        payload: dict[str, Any] = {
            "state": dict(state) if state is not None else None,
            "episode": dict(episode or {}),
            "knob": knob if knob is None or isinstance(knob, Mapping) else float(knob),
        }
        if trace_id:
            payload["trace_id"] = str(trace_id)
        try:
            body = self._request(
                ENDPOINT_DECISION,
                "POST",
                DECISION_PATH,
                payload,
                # 每次判定是**一次新请求**：不共用 request_key，避免上一次失败的
                # 记账把后续判定永久锁死在"已达重试上限"。
                request_key=f"decision:{uuid.uuid4().hex}",
            )
        except (AffectUnavailable, DecisionStreamStarted):
            raise
        except MotivationV2Error as exc:
            # 服务端拒绝（如 422 ``motivation_event_invalid``）：同样按"没有判定"处理，
            # 原码保留在 details，绝不在这里编造方向。
            raise AffectUnavailable(
                f"判定端点拒绝: {exc.message}",
                retry="no",
                details={"error_code": exc.error_code, "reason": "decision_rejected"},
            ) from exc
        if not isinstance(body, Mapping):
            raise AffectUnavailable(
                "判定端点返回非对象",
                details={"endpoint": ENDPOINT_DECISION, "body_type": type(body).__name__},
            )
        return dict(body)

    # ------------------------------------------------------------ 内核
    def _request(
        self,
        endpoint: str | None,
        method: str,
        path: str,
        payload: Mapping[str, Any] | None,
        *,
        request_key: str | None = None,
        allow_retry: bool = True,
    ) -> Any:
        """统一发送：超时 + 有限重试 + 端点级熔断 + 错误归因。

        Args:
            endpoint: 端点类（``None`` 表示不参与熔断，如 ack/delete）。
            method / path / payload: 请求三元组；重试时**原样复用**。
            request_key: 重试记账键（同一 ``steer_request_id`` 必须复用同一键）。
            allow_retry: 是否允许 ``same_request_limited`` 的一次重试。

        Raises:
            AffectUnavailable: 5xx/超时/熔断。
            MotivationV2Error: 服务端语义错误（4xx 且带 ``error_code``）。
            DecisionStreamStarted: ``stream_started`` 后发生可重试失败。
        """
        key = request_key or f"{endpoint or 'raw'}:{method}:{path}"
        breaker = self._breakers.get(endpoint) if endpoint else None
        attempts = self._attempts.get(key, 0)
        if attempts >= self.max_attempts:
            raise AffectUnavailable(
                "同一请求已达重试上限（same_request_limited 至多一次）",
                details={"request_key": key, "attempts": attempts},
            )
        if breaker is not None and not breaker.allow(self._clock()):
            raise AffectUnavailable(
                "affect 端点熔断中（open，不发起网络）",
                details={"endpoint": endpoint, "breaker": breaker.snapshot()},
            )

        while True:
            attempts += 1
            self._attempts[key] = attempts
            self._trim_attempts()
            self.transport_calls += 1
            error: MotivationV2Error
            retryable: bool
            try:
                response = self._transport(
                    method, f"{self.base_url}{path}", payload, timeout_s=self.timeout_s
                )
            except (TimeoutError, OSError) as exc:
                error = AffectUnavailable(
                    f"affect 端点传输失败: {exc}",
                    details={"endpoint": endpoint, "attempt": attempts},
                )
                retryable = True
            else:
                if 200 <= int(response.status) < 300:
                    if breaker is not None:
                        breaker.record_success()
                    # 成功即清空该 request_key 的失败计数（下次同 key 是一次新请求）
                    self._attempts.pop(key, None)
                    return response.body
                error, retryable = self._map_error(endpoint, response)

            if breaker is not None:
                breaker.record_failure(self._clock())
                if breaker.state == "open":
                    # 熔断已打开：同一请求的剩余重试也不再发起网络（design §4.2）
                    raise error
            self.audit.append(
                {
                    "event": "affect_error",
                    "endpoint": endpoint,
                    "attempt": attempts,
                    "error_code": error.error_code,
                    "retry": error.retry,
                    "retryable": retryable,
                }
            )
            if retryable and self._stream_started:
                raise DecisionStreamStarted(
                    "首 token 已出，禁止整轮重试",
                    details={"endpoint": endpoint, "error_code": error.error_code},
                )
            if not retryable or not allow_retry or attempts >= self.max_attempts:
                raise error

    def _map_error(
        self, endpoint: str | None, response: HttpResponse
    ) -> tuple[MotivationV2Error, bool]:
        """把 HTTP 响应映射为领域异常（5xx/408/429 → 可重试的 affect 不可用）。"""
        status = int(response.status)
        body = response.body if isinstance(response.body, Mapping) else {}
        code = str(body.get("error_code") or "")
        if status in RETRYABLE_STATUS or status >= 500:
            return (
                AffectUnavailable(
                    f"affect {endpoint or 'raw'} 返回 {status}",
                    details={"endpoint": endpoint, "status": status, "error_code": code or None},
                ),
                True,
            )
        if code:
            retry = str(body.get("retry") or "no")
            if retry not in RETRY_VALUES:
                retry = "no"
            error = MotivationV2Error(
                code,
                str(body.get("message") or code),
                retry,
                dict(body.get("details") or {}) or None,
            )
            if code in INVALIDATE_CODES:
                self.invalidate_capabilities()
            return error, False
        return (
            AffectUnavailable(
                f"affect {endpoint or 'raw'} 返回不可解析的 {status}",
                details={"endpoint": endpoint, "status": status},
            ),
            status in RETRYABLE_STATUS,
        )

    def _trim_attempts(self) -> None:
        """记账超限时丢弃最早插入的键（不改变已用次数语义）。"""
        while len(self._attempts) > MAX_TRACKED_REQUESTS:
            self._attempts.pop(next(iter(self._attempts)))


__all__ = [
    "BREAKER_ENDPOINTS",
    "Breaker",
    "ChatEndpointUnavailable",
    "DEFAULT_CAPABILITY_TTL_S",
    "DEFAULT_COOLDOWN_S",
    "DEFAULT_FAILURE_THRESHOLD",
    "DEFAULT_MAX_ATTEMPTS",
    "DEFAULT_MAX_COOLDOWN_S",
    "DEFAULT_NEGATIVE_TTL_S",
    "DEFAULT_TIMEOUT_S",
    "DECISION_PATH",
    "DecisionStreamStarted",
    "ENDPOINT_BINDING",
    "ENDPOINT_CAPABILITY",
    "ENDPOINT_DECISION",
    "ENDPOINT_PRECHECK",
    "INVALIDATE_CODES",
    "RETRYABLE_STATUS",
    "AffectClient",
    "AffectUnavailable",
    "HttpResponse",
    "null_continue",
]
