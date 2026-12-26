"""观众弹幕连接器（T3 / Task4）：可插拔的弹幕源采集连接器。

提供：
- ``DanmakuConnector``：基类（running 标志 + 后台 asyncio task + start/stop）。
- ``RdfConnector``：通用 WebSocket 文本行弹幕源（``username: message`` 或 JSON），
  承接原「第三方转换网关」用法。
- ``BilibiliConnector``：B 站直播弹幕**真协议**实现（房间初始化取 token/地址 →
  WS 二进制定长头解包 → zlib/brotli 解压 → 事件解析 → 定时心跳 → 断线重连）。
- ``create_connector``：工厂，按 ``source_config.type``（none|rdf|bilibili）分发。

协议层纯函数（离线可测，不依赖网络）：
- ``decode_packet_header``：解 16 字节定长大端头。
- ``decode_frames``：循环切包 + 按 protover 解压/解析，返回 ``(messages, error_count)``。
- ``parse_command``：把 B 站 ``cmd`` 归一化为 ``(kind, userid, username, text)``。

用法（互动协调器 toggle_audience 内部装配）::

    connector = create_connector(source_config, on_danmaku=async_cb)
    await connector.start()   # 后台采集
    await connector.stop()    # 取消后台 task

``on_danmaku`` 为 ``async (userid, username, text) -> None`` 回调（弹幕）。
``on_event`` 为 ``async (kind, userid, username, text) -> None`` 回调（gift / enter），
可选；为 ``None`` 时事件静默丢弃，不影响既有调用方。
"""
from __future__ import annotations

import asyncio
import json
import logging
import struct
import urllib.request
import zlib
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

import websockets

try:  # brotli 为可选依赖：缺失时 protover=3 帧降级为「丢弃并计数」，不得崩溃
    import brotli
except ImportError:  # pragma: no cover - 取决于运行环境是否安装 brotli
    brotli = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

# 弹幕回调类型：async (userid, username, text) -> None
DanmakuCallback = Callable[[str, str, str], Awaitable[None]]
# 事件回调类型：async (kind, userid, username, text) -> None，kind ∈ {gift, enter}
EventCallback = Callable[[str, str, str, str], Awaitable[None]]

# B 站二进制协议：16 字节定长大端头（packet_len / header_len / protover / operation / sequence）
HEADER_STRUCT = struct.Struct(">IHHII")
HEADER_LEN = HEADER_STRUCT.size


# ====================================================================== 协议解析层
def decode_packet_header(data: bytes) -> Dict[str, int]:
    """解 16 字节定长大端协议头。

    Args:
        data: 至少 16 字节的帧数据（允许更长，仅取前 16 字节）。

    Returns:
        ``{"packet_len", "header_len", "protover", "operation", "sequence"}``。

    Raises:
        ValueError: 数据不足 16 字节。
    """
    if len(data) < HEADER_LEN:
        raise ValueError(f"帧头不足 {HEADER_LEN} 字节: 实际 {len(data)}")
    packet_len, header_len, protover, operation, sequence = HEADER_STRUCT.unpack(
        data[:HEADER_LEN]
    )
    return {
        "packet_len": packet_len,
        "header_len": header_len,
        "protover": protover,
        "operation": operation,
        "sequence": sequence,
    }


def decode_frames(data: bytes) -> Tuple[List[Dict[str, Any]], int]:
    """循环切包并解析 B 站二进制帧。

    - ``protover == 0``：body 直接按 UTF-8 JSON 解析成 dict；
    - ``protover == 2``：``zlib.decompress`` 后递归 ``decode_frames``（结果合并）；
    - ``protover == 3``：``brotli.decompress`` 后递归；``brotli`` 缺失时记 warning
      并把该帧计入 ``error_count``（不崩溃）；
    - ``protover == 1``：心跳回包/人气值等非弹幕帧，静默跳过（不计错）；
    - 长度非法（``header_len < 16`` / ``packet_len < header_len`` / 声明长度超出剩余
      字节）与 JSON 解析失败均计入 ``error_count`` 并跳过该帧。

    Args:
        data: 一段 WebSocket 二进制载荷（可能包含多个帧）。

    Returns:
        ``(messages, error_count)``：messages 为已解析的 dict 列表（解压后的子帧被摊平）。
    """
    messages: List[Dict[str, Any]] = []
    errors = 0
    offset = 0
    total = len(data or b"")

    while offset < total:
        remaining = total - offset
        if remaining < HEADER_LEN:
            # 残包：不足一个头，无法继续切分
            errors += 1
            break
        header = decode_packet_header(data[offset : offset + HEADER_LEN])
        packet_len = header["packet_len"]
        header_len = header["header_len"]
        if header_len < HEADER_LEN or packet_len < header_len or packet_len > remaining:
            # 长度非法：视为损坏帧，丢弃并停止切包（后续偏移不可信）
            errors += 1
            break

        body = data[offset + header_len : offset + packet_len]
        offset += packet_len
        protover = header["protover"]

        if protover == 0:
            try:
                msg = json.loads(body.decode("utf-8"))
            except (ValueError, UnicodeDecodeError) as e:
                logger.warning("弹幕帧 JSON 解析失败: %s", e)
                errors += 1
                continue
            if isinstance(msg, dict):
                messages.append(msg)
            else:
                errors += 1
        elif protover == 1:
            # 心跳回应（op=3）等非弹幕帧：跳过，不算解析错误
            continue
        elif protover == 2:
            try:
                inner = zlib.decompress(body)
            except zlib.error as e:
                logger.warning("弹幕帧 zlib 解压失败: %s", e)
                errors += 1
                continue
            sub_messages, sub_errors = decode_frames(inner)
            messages.extend(sub_messages)
            errors += sub_errors
        elif protover == 3:
            if brotli is None:
                logger.warning("收到 protover=3（brotli）帧，但未安装 brotli，整帧丢弃")
                errors += 1
                continue
            try:
                inner = brotli.decompress(body)
            except Exception as e:  # brotli 的异常类型随版本变化，统一兜底
                logger.warning("弹幕帧 brotli 解压失败: %s", e)
                errors += 1
                continue
            sub_messages, sub_errors = decode_frames(inner)
            messages.extend(sub_messages)
            errors += sub_errors
        else:
            logger.warning("未知 protover=%s，帧丢弃", protover)
            errors += 1

    return messages, errors


def parse_command(msg: Dict[str, Any]) -> Optional[Tuple[str, str, str, str]]:
    """把 B 站 ``cmd`` 消息归一化为 ``(kind, userid, username, text)``。

    - ``DANMU_MSG`` → ``("danmaku", info[2][0], info[2][1], info[1])``；
    - ``SEND_GIFT`` → ``("gift", data.uid, data.uname, f"{giftName}x{num}")``；
    - ``INTERACT_WORD`` 且 ``data.msg_type == 1``（进入直播间）→
      ``("enter", data.uid, data.uname, "enter")``；
    - 其他（含缺字段的结构）返回 ``None``。
    """
    if not isinstance(msg, dict):
        return None
    # cmd 可能带后缀，如 "DANMU_MSG:4:0:2:2:2:0"
    raw_cmd = msg.get("cmd")
    if not isinstance(raw_cmd, str):
        return None
    cmd = raw_cmd.split(":", 1)[0]

    if cmd == "DANMU_MSG":
        info = msg.get("info")
        if not isinstance(info, (list, tuple)) or len(info) < 3:
            return None
        user = info[2]
        if not isinstance(user, (list, tuple)) or len(user) < 2:
            return None
        text = info[1]
        if not isinstance(text, str):
            return None
        return ("danmaku", str(user[0]), str(user[1]), text)

    if cmd == "SEND_GIFT":
        data = msg.get("data")
        if not isinstance(data, dict):
            return None
        userid = data.get("uid")
        username = data.get("uname")
        gift = data.get("giftName") or data.get("gift_name") or ""
        if userid is None or username is None:
            return None
        num = data.get("num", 1)
        return ("gift", str(userid), str(username), f"{gift}x{num}")

    if cmd == "INTERACT_WORD":
        data = msg.get("data")
        if not isinstance(data, dict):
            return None
        # msg_type: 1=进入直播间，2=关注，3=分享 —— 只把「进入」当事件
        try:
            msg_type = int(data.get("msg_type", 0))
        except (TypeError, ValueError):
            return None
        if msg_type != 1:
            return None
        userid = data.get("uid")
        username = data.get("uname")
        if userid is None or username is None:
            return None
        return ("enter", str(userid), str(username), "enter")

    return None


# ====================================================================== 基类与文本行连接器
def _parse_danmaku_line(raw) -> Optional[tuple]:
    """解析单条弹幕行，返回 (userid, username, text)；解析失败返回 None。

    支持两种格式：
    - JSON：``{"user"|"username", "msg"|"text", "userid"|"uid"?}``
    - 文本行：``username: message``
    """
    stripped = (raw or "").strip()
    if not stripped:
        return None

    if stripped.startswith("{"):
        try:
            obj = json.loads(stripped)
        except (ValueError, TypeError):
            obj = None
        if isinstance(obj, dict):
            text = obj.get("msg") or obj.get("text") or obj.get("message")
            if text:
                userid = str(obj.get("userid") or obj.get("uid") or "")
                username = str(obj.get("username") or obj.get("user") or "")
                return (userid, username, str(text))
        return None

    # 文本行：username: message
    if ":" in stripped:
        name, _, content = stripped.partition(":")
        if content.strip():
            return ("", name.strip(), content.strip())
    return None


class DanmakuConnector:
    """弹幕连接器基类。

    子类实现 ``_parse_line`` 或直接复用基类。基类负责连接生命周期
    （后台 task、running 标志、start/stop 取消兜底、断线重连）。
    """

    MAX_RECONNECT: int = 5  # 断线指数退避重连次数上限

    def __init__(self, url: str, on_danmaku: Optional[DanmakuCallback] = None):
        self.url = url
        self.on_danmaku = on_danmaku
        self.running: bool = False
        self._task: Optional[asyncio.Task] = None

    async def start(self) -> None:
        """启动后台采集 task（幂等：已在运行则不重复启动）。"""
        if self.running:
            return
        self.running = True
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        """停止后台采集 task，取消未完成的连接循环（含异常兜底）。"""
        if not self.running:
            return
        self.running = False
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # 取消/中途异常均吞掉
                pass
        self._task = None

    # ---------------------------------------------------------------- 连接循环
    async def _run(self) -> None:
        """后台主循环：连接 → 逐行读取解析回调 → 断线指数退避重连。"""
        attempt = 0
        while self.running:
            try:
                ws = await websockets.connect(
                    self.url,
                    max_size=None,
                    ping_interval=20,
                    ping_timeout=10,
                )
            except Exception as e:  # 连接失败：退避重试
                logger.warning("弹幕连接器连接失败 %s: %s", self.url, e)
                attempt += 1
                if attempt >= self.MAX_RECONNECT:
                    logger.error("弹幕连接器连续重连失败，退出 %s", self.url)
                    break
                await asyncio.sleep(min(2 ** attempt, 30))
                continue
            attempt = 0
            try:
                async for raw in ws:
                    if not self.running:
                        break
                    await self._dispatch(raw)
            except asyncio.CancelledError:
                raise  # 转发取消，交由 stop() 兜底
            except Exception as e:  # 读取中断：尝试重连
                logger.warning("弹幕连接器读取中断 %s: %s", self.url, e)
            finally:
                try:
                    await ws.close()
                except Exception:  # 关闭失败忽略
                    pass
        self.running = False

    async def _dispatch(self, raw) -> None:
        """解析一行并触发 on_danmaku 回调（回调异常不阻断主循环）。"""
        parsed = self._parse_line(raw)
        if parsed is None:
            return
        userid, username, text = parsed
        if self.on_danmaku is None:
            return
        try:
            await self.on_danmaku(userid, username, text)
        except Exception as e:  # 回调失败仅记录，不阻断采集
            logger.warning("弹幕回调失败: %s", e)

    def _parse_line(self, raw) -> Optional[tuple]:
        """解析单行弹幕；默认走通用解析，子类可覆写。"""
        return _parse_danmaku_line(raw)


class RdfConnector(DanmakuConnector):
    """通用 WebSocket 文本行弹幕连接器（rdf 弹幕源）。

    连接 ``websocket_url``（缺省由工厂按 host/port 构造），逐行读取文本。
    """


# ====================================================================== B 站真协议连接器
async def _default_http_get(url: str) -> str:
    """默认 HTTP GET（标准库 urllib，5s 超时，放入线程避免阻塞事件循环）。"""

    def _fetch() -> str:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
                ),
                "Referer": "https://live.bilibili.com/",
            },
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.read().decode("utf-8", "replace")

    return await asyncio.to_thread(_fetch)


class BilibiliConnector(DanmakuConnector):
    """bilibili 直播弹幕**真协议**连接器。

    链路：``getDanmuInfo``（失败回退 ``getConf``）取 ``token`` 与弹幕服务器地址 →
    连接 ``wss://{host}:{wss_port}/sub`` → 发 ``op=7`` 鉴权包 → 起 30s ``op=2`` 心跳 →
    循环收二进制帧解包解析分发。

    失败显性化：初始化为失败则不进入 running 假状态，``last_error`` 保留原因；
    连接中断按 ``MAX_RECONNECT`` 指数退避重连，且重连前重新解析 conf/token。
    """

    DANMU_INFO_URL = (
        "https://api.live.bilibili.com/xlive/web-room/v1/index/getDanmuInfo"
        "?id={room_id}&type=0"
    )
    CONF_URL = "https://api.live.bilibili.com/room/v1/Danmu/getConf?room_id={room_id}&platform=pc"
    DEFAULT_HOST = "broadcastlv.chat.bilibili.com"
    HEARTBEAT_INTERVAL: int = 30  # 心跳间隔（秒）

    def __init__(
        self,
        room_id: str,
        on_danmaku: Optional[DanmakuCallback] = None,
        on_event: Optional[EventCallback] = None,
        http_get: Optional[Callable[[str], Awaitable[Any]]] = None,
        ws_connect: Optional[Callable[..., Any]] = None,
        host_list: Optional[List[Any]] = None,
        token: Optional[str] = None,
    ):
        """构造连接器。

        Args:
            room_id: 真实直播间号（数字串）；空则抛 ValueError。
            on_danmaku: 弹幕回调 ``async (userid, username, text)``。
            on_event: 礼物/进入事件回调 ``async (kind, userid, username, text)``，可选。
            http_get: 可注入的 HTTP GET（测试用；默认 urllib，5s 超时）。
            ws_connect: 可注入的 WS 连接工厂（测试用；默认 ``websockets.connect``）。
            host_list: 可注入的弹幕服务器列表（离线联调，跳过房间初始化请求）。
            token: 可注入的鉴权 token（离线联调）。
        """
        room = str(room_id or "").strip()
        if not room:
            raise ValueError("bilibili 弹幕源缺少 room_id")
        # url 仅为默认弹幕网关提示（解析 conf 成功后覆写为真实地址），便于排障与日志；
        # 既有调用方/测试按 conn.url 观察地址，故保留该属性。
        super().__init__(
            url=f"wss://{self.DEFAULT_HOST}/sub?room_id={room}", on_danmaku=on_danmaku
        )
        self.room_id = room
        self.on_event = on_event
        self._http_get = http_get or _default_http_get
        self._ws_connect = ws_connect or websockets.connect
        self.host_list = host_list
        self.token = token
        self.last_error: Optional[str] = None
        self.stats: Dict[str, int] = {
            "frames": 0,
            "decode_errors": 0,
            "danmaku": 0,
            "gift": 0,
            "enter": 0,
        }

    # ------------------------------------------------------------ 房间初始化
    @staticmethod
    def _pick_host(host_list: List[Any]) -> Tuple[str, int]:
        """从 host_list 取第一个可用的 (host, wss_port)。"""
        for item in host_list or []:
            if isinstance(item, dict):
                host = str(item.get("host") or "").strip()
                port = item.get("wss_port") or item.get("port") or 443
            else:
                host = str(item or "").strip()
                port = 443
            if not host:
                continue
            try:
                return host, int(port)
            except (TypeError, ValueError):
                continue
        raise RuntimeError("弹幕服务器列表为空或格式非法")

    async def _fetch_conf(self) -> Tuple[Optional[str], List[str]]:
        """请求房间配置，返回 ``(token, host_list)`` 或 ``(None, 错误列表)``。"""
        errors: List[str] = []
        for url in (
            self.DANMU_INFO_URL.format(room_id=self.room_id),
            self.CONF_URL.format(room_id=self.room_id),
        ):
            try:
                payload = await self._http_get(url)
                data = (
                    json.loads(payload)
                    if isinstance(payload, (str, bytes, bytearray))
                    else payload
                )
            except Exception as e:  # 网络/JSON 失败：尝试下一个接口
                errors.append(f"{url} -> {type(e).__name__}: {e}")
                continue
            if not isinstance(data, dict):
                errors.append(f"{url} -> 响应非 JSON 对象")
                continue
            if data.get("code") != 0:
                errors.append(f"{url} -> code={data.get('code')}")
                continue
            info = data.get("data") or {}
            token = info.get("token") if isinstance(info, dict) else None
            host_list = info.get("host_list") if isinstance(info, dict) else None
            if not token or not host_list:
                errors.append(f"{url} -> 缺少 token 或 host_list")
                continue
            return str(token), list(host_list)
        return None, errors

    async def _resolve_conf(self) -> Tuple[str, int, str]:
        """解析弹幕服务器地址与 token；注入优先，失败抛 RuntimeError。"""
        if self.host_list and self.token:
            host, port = self._pick_host(self.host_list)
            return host, port, str(self.token)

        try:
            token, host_list = await self._fetch_conf()
        except Exception as e:  # _pick_host 等意外异常
            self.last_error = f"获取弹幕服务器配置失败: {type(e).__name__}: {e}"
            raise RuntimeError(self.last_error)
        if not token:
            self.last_error = "获取弹幕服务器配置失败: " + "; ".join(host_list[:4])
            raise RuntimeError(self.last_error)
        host, port = self._pick_host(host_list)
        self.token = self.token or token
        return host, port, str(self.token)

    # ------------------------------------------------------------ 包构造
    @staticmethod
    def _build_packet(operation: int, body: bytes = b"", protover: int = 1) -> bytes:
        """按 16 字节定长大端头封装一个协议包。"""
        return (
            HEADER_STRUCT.pack(HEADER_LEN + len(body), HEADER_LEN, protover, operation, 1)
            + body
        )

    def _build_auth_packet(self, token: Optional[str] = None) -> bytes:
        """构造 ``op=7`` 鉴权包（uid/roomid/protover=3/platform=web/type=2/key）。"""
        try:
            roomid: Any = int(self.room_id)
        except (TypeError, ValueError):
            roomid = 0
        payload = {
            "uid": 0,
            "roomid": roomid,
            "protover": 3,
            "platform": "web",
            "type": 2,
            "key": token if token is not None else (self.token or ""),
        }
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        return self._build_packet(7, body, protover=1)

    def _build_heartbeat_packet(self) -> bytes:
        """构造 ``op=2`` 心跳包（空 body）。"""
        return self._build_packet(2, b"", protover=1)

    # ------------------------------------------------------------ 接收与分发
    def _inspect_auth_reply(self, data: bytes) -> None:
        """解析 ``op=8`` 鉴权回包，code != 0 时显性记录失败原因。"""
        try:
            header = decode_packet_header(data[:HEADER_LEN])
        except ValueError:
            return
        if header["operation"] != 8:
            return
        body = data[header["header_len"] : header["packet_len"]]
        try:
            payload = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return
        code = payload.get("code") if isinstance(payload, dict) else None
        if code:
            self.last_error = f"弹幕服务器鉴权失败 code={code}"
            logger.error("bilibili 鉴权失败 room_id=%s code=%s", self.room_id, code)

    async def _handle_frame(self, raw: Any) -> None:
        """处理一帧载荷：解包 → 解析 → 分发（回调异常不阻断收帧）。"""
        if isinstance(raw, (bytes, bytearray, memoryview)):
            data = bytes(raw)
        elif isinstance(raw, str):  # 兼容异常源下发的文本帧
            data = raw.encode("utf-8")
        else:
            self.stats["decode_errors"] += 1
            return

        self.stats["frames"] += 1
        self._inspect_auth_reply(data)
        messages, errors = decode_frames(data)
        self.stats["decode_errors"] += errors
        for msg in messages:
            parsed = parse_command(msg)
            if parsed is None:
                continue
            await self._emit(parsed)

    async def _emit(self, parsed: Tuple[str, str, str, str]) -> None:
        """按 kind 分发到 on_danmaku / on_event，并累计统计。"""
        kind, userid, username, text = parsed
        if kind in self.stats:
            self.stats[kind] += 1
        if kind == "danmaku":
            if self.on_danmaku is None:
                return
            try:
                await self.on_danmaku(userid, username, text)
            except Exception as e:  # 回调失败仅记录，不阻断采集
                logger.warning("bilibili 弹幕回调失败(danmaku): %s", e)
            return
        if self.on_event is None:  # 无事件消费者时静默丢弃，不破坏既有调用方
            return
        try:
            await self.on_event(kind, userid, username, text)
        except Exception as e:  # 回调失败仅记录，不阻断采集
            logger.warning("bilibili 弹幕回调失败(%s): %s", kind, e)

    async def _heartbeat_loop(self, ws: Any) -> None:
        """定时发送 ``op=2`` 心跳（30s），stop 时由 ``_run`` 取消。"""
        try:
            while self.running:
                await asyncio.sleep(self.HEARTBEAT_INTERVAL)
                await ws.send(self._build_heartbeat_packet())
        except asyncio.CancelledError:
            raise
        except Exception as e:  # 心跳失败不致命：连接循环会感知断开并重连
            logger.warning("bilibili 心跳发送失败: %s", e)

    # ------------------------------------------------------------ 连接循环
    async def _run(self) -> None:
        """后台主循环：解析 conf → 连接 → 鉴权 → 心跳 → 收帧分发 → 退避重连。"""
        attempt = 0
        while self.running:
            try:
                host, port, token = await self._resolve_conf()
            except Exception as e:
                # 房间初始化失败不可在无参数变化下自愈（房间号/token/网络），
                # 显性失败退出，绝不伪装 running。
                logger.error("bilibili 弹幕源初始化失败 room_id=%s: %s", self.room_id, e)
                self.last_error = str(e) or type(e).__name__
                self.running = False
                return

            url = f"wss://{host}:{port}/sub"
            self.url = url
            received = 0
            heartbeat: Optional[asyncio.Task] = None
            try:
                # B 站不以 WS 控制帧 ping 回应，关闭协议层 ping，改用应用层 op=2 心跳
                async with self._ws_connect(
                    url, max_size=None, ping_interval=None, ping_timeout=None
                ) as ws:
                    await ws.send(self._build_auth_packet(token))
                    heartbeat = asyncio.create_task(self._heartbeat_loop(ws))
                    async for raw in ws:
                        if not self.running:
                            break
                        received += 1
                        await self._handle_frame(raw)
            except asyncio.CancelledError:
                raise  # 转发取消，交由 stop() 兜底
            except Exception as e:  # 连接/收发中断：记错并退避重连
                logger.error("bilibili 弹幕连接中断 %s: %s", url, e)
                self.last_error = f"{type(e).__name__}: {e}"
            finally:
                if heartbeat is not None and not heartbeat.done():
                    heartbeat.cancel()
                    try:
                        await heartbeat
                    except (asyncio.CancelledError, Exception):
                        pass

            if not self.running:
                break
            if received == 0:
                self.last_error = "服务端在无数据帧的情况下关闭连接（可能鉴权失败或 token 失效）"
                logger.error("bilibili %s: %s", url, self.last_error)
            else:
                attempt = 0
            attempt += 1
            if attempt >= self.MAX_RECONNECT:
                logger.error(
                    "bilibili 弹幕源连续重连 %d 次失败，退出 room_id=%s", attempt, self.room_id
                )
                self.running = False
                return
            # 重连前不直接复用 host/token：下一轮循环回到 _resolve_conf 重新解析
            await asyncio.sleep(min(2 ** attempt, 30))
        self.running = False


# ====================================================================== 工厂
def create_connector(
    source_config: Optional[Dict[str, Any]],
    on_danmaku: Optional[DanmakuCallback] = None,
    on_event: Optional[EventCallback] = None,
) -> Optional[DanmakuConnector]:
    """按配置创建弹幕连接器实例。

    Args:
        source_config: 弹幕源配置 dict（含 type/room_id/host/port/websocket_url/
            host_list/token）。
        on_danmaku: 弹幕回调 async (userid, username, text) -> None。
        on_event: 礼物/进入事件回调 async (kind, userid, username, text) -> None（可选）。

    Returns:
        对应类型的连接器；``type=="none"`` 返回 None；未知类型抛 ValueError。

    Raises:
        ValueError: 未知类型，或 ``type=="bilibili"`` 但缺少 ``room_id``。
    """
    cfg = source_config or {}
    typ = cfg.get("type", "none")

    if typ == "none":
        return None
    if typ == "rdf":
        # 原「第三方转换网关」用法：文本行 / JSON 行，回归不可破
        url = cfg.get("websocket_url") or _default_host_port_url(cfg)
        return RdfConnector(url, on_danmaku)
    if typ == "bilibili":
        room_id = str(cfg.get("room_id") or "").strip()
        if not room_id:
            raise ValueError(
                "弹幕源类型 bilibili 需要 room_id（真实直播间号），请在 danmaku_source 配置中填写"
            )
        return BilibiliConnector(
            room_id=room_id,
            on_danmaku=on_danmaku,
            on_event=on_event,
            host_list=cfg.get("host_list"),
            token=cfg.get("token"),
        )
    raise ValueError(f"未知弹幕源类型: {typ!r}（支持 none|rdf|bilibili）")


def _default_host_port_url(cfg: Dict[str, Any]) -> str:
    """由 host/port 构造默认 ws 地址（仅 rdf 文本行网关使用）。"""
    host = cfg.get("host") or "127.0.0.1"
    port = cfg.get("port") or 8080
    return f"ws://{host}:{port}"
