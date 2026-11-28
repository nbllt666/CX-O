"""通用工具函数——共享 HTTP 客户端、深度合并、有界 IO 执行器等跨模块复用能力。"""
import asyncio
import hashlib
import json
import logging
import os
import re
import socket
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

import httpx


def iso_now() -> str:
    """返回 ISO 8601 带时区（UTC）时间戳。"""
    return datetime.now(timezone.utc).isoformat()


# ============================================================================
# per-agent 存储落点命名（记忆表 / Weaviate collection / 知识库 db+目录）
# ----------------------------------------------------------------------------
# 旧规则（v1）把 agent_id 中非 [a-zA-Z0-9_] 字符替换为 `_` 作为落点后缀，存在
# 跨角色串库：`a-b` 与 `a_b` 清洗后同名；中文名（「张三」「李四」）全部塌缩为
# `__`，不同 agent 落进同一张表 / 同一个 collection。
#
# 新规则（v2）：可读前缀 + sha1(agent_id)[:8]
#     slug = {cleaned[:24]}_{sha1(raw)[:8]}
# 同一 agent_id 恒定得到同一后缀（确定性）；不同 agent_id 极难碰撞；
# 最长 24+1+8=33 字符，叠加 memories_ / schema_class_ / knowledge_ 前缀后仍远低于
# SQLite 表名、Windows 文件名与 Weaviate collection 命名上限。
#
# 存量兼容：`legacy_agent_slug` 保留旧规则，`resolve_agent_slug` 在新落点不存在
# 而旧落点存在时回退旧名（只读复用；不迁移、不重命名、不删除任何既有数据）。
# ============================================================================

_AGENT_SLUG_UNSAFE_RE = re.compile(r"[^a-zA-Z0-9_]")
_AGENT_SLUG_READABLE_MAX = 24
_AGENT_SLUG_HASH_LEN = 8
DEFAULT_AGENT_ID = "default"

_agent_slug_logger = logging.getLogger(__name__)


def legacy_agent_slug(agent_id: Any) -> str:
    """旧版（v1）agent_id 清洗规则，仅用于存量落点回退。

    与改造前 memory / knowledge 三处实现逐字符等价：`default` / 空值 →
    ``default``；非 ``[a-zA-Z0-9_]`` 替换为 ``_``；清洗后不以字母或下划线
    开头时补 ``agent_`` 前缀。

    Args:
        agent_id: 原始 agent 标识

    Returns:
        旧规则后缀；default / 空值返回 ``default``
    """
    raw = str(agent_id or "").strip()
    if not raw or raw == DEFAULT_AGENT_ID:
        return DEFAULT_AGENT_ID
    cleaned = _AGENT_SLUG_UNSAFE_RE.sub("_", raw)
    if not cleaned:
        return DEFAULT_AGENT_ID
    if not (cleaned[0].isalpha() or cleaned[0] == "_"):
        cleaned = f"agent_{cleaned}"
    return cleaned


def agent_storage_slug(agent_id: Any) -> str:
    """新版（v2）碰撞安全的 agent 落点后缀。

    公式 ``{可读前缀}_{sha1(agent_id)[:8]}``：
      - 可读前缀：非 ``[a-zA-Z0-9_]`` 替换为 ``_`` 后截断到 24 字符；不以字母
        或下划线开头时补 ``agent_``；
      - 哈希：取 ``str(agent_id).strip()`` 原始字节的 sha1 前 8 位十六进制
        （≈4.3e9 空间，两个不同 agent 碰撞概率可忽略）。

    Args:
        agent_id: 原始 agent 标识

    Returns:
        稳定后缀；default / 空值返回空串（调用方保留「无后缀」主落点）
    """
    raw = str(agent_id or "").strip()
    if not raw or raw == DEFAULT_AGENT_ID:
        return ""
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:_AGENT_SLUG_HASH_LEN]
    readable = _AGENT_SLUG_UNSAFE_RE.sub("_", raw)[:_AGENT_SLUG_READABLE_MAX]
    if not readable:
        readable = "agent"
    elif not (readable[0].isalpha() or readable[0] == "_"):
        readable = f"agent_{readable}"
    return f"{readable}_{digest}"


def resolve_agent_slug(agent_id: Any, exists: Callable[[str], bool]) -> Tuple[str, bool]:
    """解析 agent 落点后缀，必要时回退旧版落点（存量数据可见性）。

    回退条件（同时成立）：旧落点存在（``exists(legacy)`` 为真）且新落点不存在
    （``exists(new)`` 为假）。命中时返回旧后缀并写一条 INFO，说明沿用旧落点、
    不做迁移。

    Args:
        agent_id: 原始 agent 标识
        exists: 探测「某后缀对应的落点是否已存在」的回调（SQLite 表 /
            Weaviate collection / 知识库 db 文件各自实现）

    Returns:
        ``(slug, using_legacy)``；default / 空值返回 ``("", False)``
    """
    new_slug = agent_storage_slug(agent_id)
    if not new_slug:
        return "", False

    legacy = legacy_agent_slug(agent_id)
    if legacy != DEFAULT_AGENT_ID and legacy != new_slug:
        try:
            legacy_present = bool(exists(legacy))
            new_present = bool(exists(new_slug))
        except Exception as exc:  # 探测失败按新规则处理，不阻断业务
            _agent_slug_logger.debug(f"agent 落点存在性探测失败，按新规则处理: {exc}")
            legacy_present = new_present = False
        if legacy_present and not new_present:
            _agent_slug_logger.info(
                f"Agent '{agent_id}' 沿用旧版落点后缀 '{legacy}'"
                f"（新规则后缀 '{new_slug}' 尚不存在，为保证既有数据可见不做迁移）"
            )
            return legacy, True
    return new_slug, False


def new_uuid() -> str:
    """生成 UUID v4 字符串。"""
    return str(uuid.uuid4())


def deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    """递归合并两个字典，嵌套字典按 key 逐层合并，override 覆盖 base。"""
    result = base.copy()
    for key, value in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def format_messages_for_summary(messages: List[Dict], max_content_length: int = 500) -> str:
    """将消息列表格式化为「序号 角色: 内容」多行文本，超长内容截断。"""
    lines = []
    for i, msg in enumerate(messages, 1):
        role = msg.get("role", "unknown")
        content = msg.get("content", "")
        if len(content) > max_content_length:
            content = content[:max_content_length] + "..."
        lines.append(f"[{i}] {role}: {content}")
    return "\n".join(lines)


def _strip_trailing_commas(s: str) -> str:
    """移除对象/数组中的尾随逗号（字符串感知，不破坏字符串内逗号）。

    仅在 json.loads 直接失败时调用，用于处理 LLM 输出的 `{"a": 1,}` 这类噪声。
    """
    out = []
    in_str = False
    escape = False
    i, n = 0, len(s)
    while i < n:
        ch = s[i]
        if escape:
            out.append(ch)
            escape = False
            i += 1
            continue
        if in_str:
            out.append(ch)
            if ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == ",":
            j = i + 1
            while j < n and s[j].isspace():
                j += 1
            if j < n and s[j] in "}]":
                i += 1  # 尾随逗号：跳过
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def extract_json(text: Any, default: Any = None) -> Any:
    """从文本中提取并解析 JSON 对象或数组。

    统一处理 LLM 输出的常见噪声：markdown 代码栅栏、前后缀说明文字、
    括号不平衡、尾随逗号等。解析失败返回 default。

    Args:
        text: 含 JSON 的字符串（或已是可解析值）
        default: 解析失败时的回退值

    Returns:
        解析后的 JSON 值；失败返回 default。
    """
    if text is None:
        return default
    if not isinstance(text, str):
        return text
    s = text.strip()
    if not s:
        return default

    # 剥 markdown 代码栅栏
    if s.startswith("```"):
        s = s.strip("`")
        s = s[4:].strip() if s[:4].lower() == "json" else s

    # 直接解析
    try:
        return json.loads(s)
    except (ValueError, TypeError):
        pass

    # 括号平衡提取最外层 JSON 对象/数组（逐字符扫描，正确处理字符串内括号）
    for open_ch, close_ch in (("{", "}"), ("[", "]")):
        start = s.find(open_ch)
        if start == -1:
            continue
        depth = 0
        in_str = False
        escape = False
        for i in range(start, len(s)):
            ch = s[i]
            if escape:
                escape = False
                continue
            if in_str:
                if ch == "\\":
                    escape = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == open_ch:
                depth += 1
            elif ch == close_ch:
                depth -= 1
                if depth == 0:
                    sub = s[start : i + 1]
                    try:
                        return json.loads(sub)
                    except (ValueError, TypeError):
                        # 尾随逗号等噪声：清理后重试
                        try:
                            return json.loads(_strip_trailing_commas(sub))
                        except (ValueError, TypeError):
                            break
    return default


_shared_http_client: Optional[httpx.AsyncClient] = None
# 按事件循环隔离的 client（id(loop) → client）。httpx 连接池中的 keep-alive 连接
# 绑定创建它的事件循环；多 loop 共用一个 client 时，短命/后台 loop 的连接死后留在
# 共享池里，主 loop 复用即报 "Event loop is closed"。主服务存在两个稳定 loop：
# uvicorn 主循环与记忆向量化的持久后台循环，各自持有独立 client 实例。
_loop_http_clients: Dict[int, httpx.AsyncClient] = {}


def _create_shared_http_client() -> httpx.AsyncClient:
    """构造共享参数的 httpx.AsyncClient（禁用系统代理，显式 TCP_NODELAY）。"""
    # 显式禁用 Windows 系统代理检测（trust_env=False + proxy=None）
    # 不依赖 main.py 的 monkey-patch（某些导入顺序下 patch 可能未生效）
    # 实测：仅 trust_env=False 仍耗时 7.8s（httpx 内部代理检测残留）；
    # 必须同时 proxy=None 才能降到 ~10ms（与 requests 一致）
    return httpx.AsyncClient(
        timeout=httpx.Timeout(connect=10.0, read=120.0, write=120.0, pool=10.0),
        limits=httpx.Limits(max_keepalive_connections=5, max_connections=10, keepalive_expiry=30.0),
        trust_env=False,
        proxy=None,
        transport=httpx.AsyncHTTPTransport(
            socket_options=[(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)],
        ),
    )


def get_shared_http_client() -> httpx.AsyncClient:
    """获取与当前事件循环绑定的 httpx.AsyncClient（主 loop 单例语义不变）。

    - 无运行中循环（同步上下文）：返回主单例（与既有调用方行为兼容）。
    - 有运行中循环且非主单例的绑定 loop：返回该 loop 专属 client（惰性创建）。
    """
    global _shared_http_client
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if loop is not None and _shared_http_client is not None:
        bound = getattr(_shared_http_client, "_bound_loop", None)
        if bound is not None and bound is not loop:
            client = _loop_http_clients.get(id(loop))
            if client is None:
                client = _create_shared_http_client()
                client._bound_loop = loop
                _loop_http_clients[id(loop)] = client
            return client

    if _shared_http_client is None:
        _shared_http_client = _create_shared_http_client()
        _shared_http_client._bound_loop = loop
    return _shared_http_client


async def close_shared_http_client():
    """关闭共享 HTTP 客户端（含各 loop 隔离实例）并置空，供服务关闭时调用。"""
    global _shared_http_client
    if _shared_http_client:
        await _shared_http_client.aclose()
        _shared_http_client = None
    while _loop_http_clients:
        _, client = _loop_http_clients.popitem()
        try:
            await client.aclose()
        except Exception:
            pass


# ============================================================================
# 统一并发原语（语音链路多会话并发治理模块，供 ASR / TTS / 声纹等复用）
# - make_semaphore      : 统一 in-flight 信号量；count<=0 时不限（零侵入默认）
# - make_bounded_queue  : 有界 asyncio.Queue；maxsize<=0 时不限（兼容既有无界默认）
#
# 调用点统一走 acquire/release 或 async with，无论“有信号量”还是“占位不限”，
# 语义都一致：locked()==True 表示当前不可再进入（供“丢弃”模式用）。
# ============================================================================


class _AlwaysAvailable:
    """占位信号量：acquire/release 为空操作、locked() 恒 False，等效“不限并发”。

    使调用点无需为“未配置信号量”分支各自兜底；任何 count 取值（含 0/None）
    下 acquire / release / locked / async with 语义都成立。
    """

    def locked(self) -> bool:
        return False

    async def acquire(self) -> None:
        return None

    def release(self) -> None:
        return None

    async def __aenter__(self) -> "_AlwaysAvailable":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False


def make_semaphore(count: Optional[int]):
    """创建统一 in-flight 信号量；``count`` 为 None/<=0 时返回不限并发的占位信号量。

    Args:
        count: 并发上限；None/<=0 表示不限制（保持默认行为零侵入）。

    Returns:
        ``asyncio.Semaphore`` 或 ``_AlwaysAvailable``（不限并发）。
    """
    if count is None or count <= 0:
        return _AlwaysAvailable()
    return asyncio.Semaphore(count)


def make_bounded_queue(maxsize: Optional[int]) -> asyncio.Queue:
    """创建 asyncio 队列；``maxsize`` 为 None/<=0 时返回无界队列（兼容既有默认）。

    Args:
        maxsize: 队列有界上限；None/<=0 表示无界（保持默认行为零侵入）。

    Returns:
        ``asyncio.Queue``；消费者慢于生产者时，有界队列的 ``put`` 会自然背压，
        避免无界堆积。
    """
    if maxsize is None or maxsize <= 0:
        return asyncio.Queue()
    return asyncio.Queue(maxsize=int(maxsize))


async def retry_with_backoff(
    func,
    max_retries: int = 3,
    base_delay: float = 1.0,
    max_delay: float = 30.0,
    service_name: str = "Service",
    *args,
    **kwargs
):
    """带指数退避的异步请求重试包装器，对连接/超时/5xx 错误按约定次数重试。"""
    last_exception = None
    for attempt in range(max_retries):
        try:
            return await func(*args, **kwargs)
        except (httpx.ConnectError, httpx.ReadTimeout, httpx.WriteTimeout, httpx.ConnectTimeout) as e:
            last_exception = e
            if attempt < max_retries - 1:
                delay = min(base_delay * (2 ** attempt), max_delay)
                logging.getLogger(__name__).warning(f"{service_name} request failed (attempt {attempt + 1}/{max_retries}): {e}. Retrying in {delay:.1f}s...")
                await asyncio.sleep(delay)
            else:
                logging.getLogger(__name__).error(f"{service_name} request failed after {max_retries} attempts: {e}")
                raise
        except httpx.HTTPStatusError as e:
            if e.response.status_code >= 500 and attempt < max_retries - 1:
                delay = min(base_delay * (2 ** attempt), max_delay)
                logging.getLogger(__name__).warning(f"{service_name} server error (attempt {attempt + 1}/{max_retries}): {e}. Retrying in {delay:.1f}s...")
                await asyncio.sleep(delay)
            else:
                raise
        except Exception as e:
            logging.getLogger(__name__).error(f"Unexpected error in {service_name} request: {e}")
            raise
    if last_exception:
        raise last_exception


# ============================================================================
# 有界 IO 执行器
# ----------------------------------------------------------------------------
# 供 async 热路径把同步 sqlite/文件 IO/CPU 段移出事件循环。这是一个进程级共享、
# 有界（并发上限可配置）的线程池。默认行为零侵入：io_pool_size<=0 时按
# min(32, (os.cpu_count() or 4) + 4) 自动取值，不改变既有并发上限。
# ============================================================================

_io_executor: Optional[ThreadPoolExecutor] = None


def get_io_executor() -> ThreadPoolExecutor:
    """获取模块级惰性构造的有界 IO 线程池执行器（单例）。

    池大小取 ``config.executor.io_pool_size``；当该值 <=0（含默认 0）时
    自动回退到 ``min(32, (os.cpu_count() or 4) + 4)``，保持默认行为零侵入。

    Returns:
        共享的 ``concurrent.futures.ThreadPoolExecutor`` 实例。
    """
    global _io_executor
    if _io_executor is None:
        from server.config import get_config

        size = get_config().executor.io_pool_size
        if not size or size <= 0:
            size = min(32, (os.cpu_count() or 4) + 4)
        _io_executor = ThreadPoolExecutor(max_workers=size, thread_name_prefix="cxo-io")
    return _io_executor


def shutdown_io_executor() -> None:
    """关闭有界 IO 线程池（同步，等待在途任务完成），幂等。

    供服务关闭流程调用。用 try…finally 保证在执行器本就不可用时也不抛异常。
    """
    global _io_executor
    ex = _io_executor
    _io_executor = None
    if ex is None:
        return
    try:
        ex.shutdown(wait=True)
    except Exception as e:  # 关闭失败不影响进程退出
        logging.getLogger(__name__).warning(f"关闭 IO 执行器失败: {e}")
    finally:
        pass


async def run_io(func, *args, **kwargs):
    """在共享有界 IO 线程池中异步执行同步函数，返回其结果。

    把阻塞调用（同步 sqlite / 文件 IO / CPU 段）移出事件循环，避免卡住
    asyncio 事件循环。支持位置与关键字参数；内部以闭包转发，线程安全。

    Args:
        func: 需在 IO 线程池执行的同步可调用对象（可为绑定方法）。
        *args / **kwargs: 传给 func 的参数。

    Returns:
        func 的返回值。
    """
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        get_io_executor(), lambda: func(*args, **kwargs)
    )


# ============================================================================
# 审计日志追加写（decision_core._append_audit_entry / distillation_service
# ._write_audit_log 共享入口，P1 修复）
# ----------------------------------------------------------------------------
# 旧实现为「读整个 JSON 数组 → append → indent=2 全量写回」：文件随条目数
# O(N²) 写放大且无界增长。此处提供统一修复：
# - per-path 锁注册表：同一文件（即同一 session）的读改写串行化，不同
#   session 互不阻塞（替代原模块级全局锁的跨 session 串行）；
# - 软上限 max_entries（默认 200）：仅保留最后 N 条，消除无界增长；
# - tmp + os.replace 原子替换：避免半写损坏。
# JSONL 方案被否决：public/schema/distillation_log.schema.json 锁定
# {session_id}.json 路径（public/ 只读，变更须走契约流程）。
# ============================================================================

_AUDIT_LOCKS: Dict[str, threading.Lock] = {}
_AUDIT_LOCKS_GUARDIAN = threading.Lock()


def _get_audit_lock(path: str) -> threading.Lock:
    """取 per-path 审计锁（不存在则创建）。

    guardian 锁只保护注册表字典本身的读写，锁内操作极短；
    返回的 per-path 锁用于串行化该文件的读-改-写。
    """
    with _AUDIT_LOCKS_GUARDIAN:
        lock = _AUDIT_LOCKS.get(path)
        if lock is None:
            lock = threading.Lock()
            _AUDIT_LOCKS[path] = lock
        return lock


def append_audit_entry(path: str, entry: Dict[str, Any], max_entries: int = 200) -> None:
    """向 JSON 数组格式的审计日志文件追加一条记录（加锁读改写 + 原子替换）。

    行为约定：
    - 文件为 JSON 数组，条目结构由 distillation_log.schema.json 契约约束；
    - 同一 path 的读-改-写由 per-path 锁串行化，保证基于最新完整内容追加；
    - 解析失败（JSONDecodeError / OSError / 非 list）→ 从空数组重建
      （与旧实现的容错口径一致）；
    - 追加后仅保留最后 ``max_entries`` 条（默认 200），消除 O(N²) 写放大
      与无界增长；``max_entries`` <=0 时不截断；
    - 写回先写 ``{path}.tmp`` 再 ``os.replace``，原子替换防半写。

    Args:
        path: 审计日志文件路径（JSON 数组）。
        entry: 待追加的日志条目（dict）。
        max_entries: 保留条数上限；超过时丢弃最旧条目。<=0 表示不截断。
    """
    with _get_audit_lock(path):
        logs: List[Dict[str, Any]] = []
        try:
            with open(path, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, list):
                logs = loaded
        except (json.JSONDecodeError, OSError, ValueError):
            logs = []

        logs.append(entry)
        if max_entries and max_entries > 0 and len(logs) > max_entries:
            logs = logs[-max_entries:]

        directory = os.path.dirname(path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        tmp_path = path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(logs, fh, ensure_ascii=False, indent=2)
        os.replace(tmp_path, path)
