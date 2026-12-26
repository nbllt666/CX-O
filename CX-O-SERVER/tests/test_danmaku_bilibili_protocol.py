"""B 站直播弹幕真协议离线回放测试（Task 4）。

不联网：所有帧用 ``struct.pack`` 现场构造，HTTP/WS 用注入的假实现。

覆盖：
- ``decode_packet_header``：16 字节大端头字段
- ``decode_frames``：单帧 / zlib 压缩包 / 损坏包 / 超长包 / brotli 缺失降级
- ``parse_command``：DANMU_MSG / SEND_GIFT / INTERACT_WORD 三类映射
- ``BilibiliConnector``：鉴权包字段、心跳包、收帧分发（on_danmaku / on_event）、
  stats 计数、初始化失败显性化
- ``create_connector``：三分支 + 缺 room_id + rdf 文本行回归

运行：python -m pytest tests/test_danmaku_bilibili_protocol.py -v
"""
import asyncio
import json
import struct
import zlib

import pytest

from server.core.meeting import danmaku_connector as dc
from server.core.meeting.danmaku_connector import (
    BilibiliConnector,
    RdfConnector,
    create_connector,
    decode_frames,
    decode_packet_header,
    parse_command,
)

HEADER_LEN = 16


# ================================================================ 帧构造函数
def pack_frame(body: bytes, protover: int = 0, operation: int = 5) -> bytes:
    """按 16 字节定长大端头封装一帧。"""
    return struct.pack(">IHHII", HEADER_LEN + len(body), HEADER_LEN, protover, operation, 1) + body


def pack_raw(packet_len: int, body: bytes, header_len: int = HEADER_LEN, protover: int = 0) -> bytes:
    """故意构造非法长度帧（用于损坏/超长包测试）。"""
    return struct.pack(">IHHII", packet_len, header_len, protover, 5, 1) + body


def danmu_msg(text: str = "主播好", uid: int = 10086, name: str = "水友甲") -> dict:
    """最小 DANMU_MSG 结构：info[1]=文本，info[2][0]=uid，info[2][1]=昵称。"""
    return {
        "cmd": "DANMU_MSG",
        "info": [[], text, [uid, name, 0, 0, 0], [0, 0, 0]],
    }


def send_gift(uid: int = 20001, name: str = "观众乙", gift: str = "小心心", num: int = 3) -> dict:
    return {
        "cmd": "SEND_GIFT",
        "data": {"uid": uid, "uname": name, "giftName": gift, "num": num},
    }


def interact_word(uid: int = 30001, name: str = "观众丙", msg_type: int = 1) -> dict:
    return {"cmd": "INTERACT_WORD", "data": {"uid": uid, "uname": name, "msg_type": msg_type}}


# ================================================================ 头部解包
class TestDecodeHeader:
    def test_header_fields(self):
        """16 字节大端头解出 packet_len/header_len/protover/operation/sequence。"""
        frame = pack_frame(b"{}", protover=0, operation=5)
        header = decode_packet_header(frame)
        assert header == {
            "packet_len": HEADER_LEN + 2,
            "header_len": HEADER_LEN,
            "protover": 0,
            "operation": 5,
            "sequence": 1,
        }

    def test_header_too_short(self):
        with pytest.raises(ValueError):
            decode_packet_header(b"\x00" * 8)


# ================================================================ 切包与解压
class TestDecodeFrames:
    def test_single_danmaku_frame(self):
        """单条 protover=0 弹幕帧，正误计数为 (1, 0)。"""
        data = pack_frame(json.dumps(danmu_msg()).encode("utf-8"))
        messages, errors = decode_frames(data)
        assert errors == 0
        assert len(messages) == 1
        assert messages[0]["cmd"] == "DANMU_MSG"
        assert messages[0]["info"][1] == "主播好"

    def test_multiple_frames_in_one_payload(self):
        """一次载荷含三帧（弹幕/礼物/进入）→ 全部解出、零错误。"""
        data = (
            pack_frame(json.dumps(danmu_msg()).encode("utf-8"))
            + pack_frame(json.dumps(send_gift()).encode("utf-8"))
            + pack_frame(json.dumps(interact_word()).encode("utf-8"))
        )
        messages, errors = decode_frames(data)
        assert errors == 0
        assert [m["cmd"] for m in messages] == ["DANMU_MSG", "SEND_GIFT", "INTERACT_WORD"]

    def test_zlib_compressed_frame(self):
        """protover=2：zlib 压缩体内含两条 → 递归解出两条且零错误。"""
        inner = (
            pack_frame(json.dumps(danmu_msg("压缩一")).encode("utf-8"))
            + pack_frame(json.dumps(danmu_msg("压缩二", uid=2, name="水友丁")).encode("utf-8"))
        )
        data = pack_frame(zlib.compress(inner), protover=2)
        messages, errors = decode_frames(data)
        assert errors == 0
        assert [m["info"][1] for m in messages] == ["压缩一", "压缩二"]

    def test_corrupt_packet_len_shorter_than_header(self):
        """packet_len=8 < header_len=16 → 计 1 个错误、无消息。"""
        data = pack_raw(8, json.dumps(danmu_msg()).encode("utf-8"))
        messages, errors = decode_frames(data)
        assert messages == []
        assert errors == 1

    def test_packet_len_longer_than_actual(self):
        """声明长度大于实际字节 → 计 1 个错误、无消息。"""
        body = json.dumps(danmu_msg()).encode("utf-8")
        data = pack_raw(1000, body)
        messages, errors = decode_frames(data)
        assert messages == []
        assert errors == 1

    def test_invalid_json_body(self):
        """protover=0 但 body 非 JSON → 计 1 个错误。"""
        data = pack_frame(b"not-json")
        messages, errors = decode_frames(data)
        assert messages == []
        assert errors == 1

    def test_truncated_payload(self):
        """载荷尾部残包（不足 16 字节）→ 计入错误。"""
        data = pack_frame(json.dumps(danmu_msg()).encode("utf-8")) + b"\x00\x01\x02"
        messages, errors = decode_frames(data)
        assert len(messages) == 1
        assert errors == 1

    def test_brotli_frame_degraded_when_missing(self):
        """brotli 缺失时 protover=3 帧计入错误但不崩溃；可用时正常解出。"""
        compressed = b"\x00\x00"  # 可能是 brotli 也可能是非法数据，由分支决定
        data = pack_frame(compressed, protover=3)

        if dc.brotli is None:
            messages, errors = decode_frames(data)
            assert messages == []
            assert errors == 1
            return

        # 环境装有 brotli：用真实压缩体断言解出
        inner = pack_frame(json.dumps(danmu_msg("brotli 弹幕")).encode("utf-8"))
        messages, errors = decode_frames(pack_frame(dc.brotli.compress(inner), protover=3))
        assert errors == 0
        assert [m["info"][1] for m in messages] == ["brotli 弹幕"]

    def test_heartbeat_reply_skipped(self):
        """protover=1（心跳回包/人气值）静默跳过，不计错也不产消息。"""
        messages, errors = decode_frames(pack_frame(b"\x00\x00\x27\x10", protover=1))
        assert messages == []
        assert errors == 0


# ================================================================ 事件归一化
class TestParseCommand:
    def test_danmaku(self):
        assert parse_command(danmu_msg("你好", uid=7, name="甲乙")) == ("danmaku", "7", "甲乙", "你好")

    def test_danmaku_with_cmd_suffix(self):
        """cmd 带后缀（DANMU_MSG:4:0:2:2:2:0）仍能归一化。"""
        msg = danmu_msg("后缀", uid=8, name="丙丁")
        msg["cmd"] = "DANMU_MSG:4:0:2:2:2:0"
        assert parse_command(msg) == ("danmaku", "8", "丙丁", "后缀")

    def test_gift(self):
        assert parse_command(send_gift(uid=9, name="戊", gift="辣条", num=5)) == (
            "gift",
            "9",
            "戊",
            "辣条x5",
        )

    def test_enter(self):
        assert parse_command(interact_word(uid=10, name="己")) == ("enter", "10", "己", "enter")

    def test_interact_word_not_enter(self):
        """msg_type != 1（关注/分享）不算进入事件。"""
        assert parse_command(interact_word(msg_type=2)) is None

    def test_unknown_and_malformed(self):
        assert parse_command({"cmd": "ONLINE_RANK_V2", "data": {}}) is None
        assert parse_command({"cmd": "DANMU_MSG", "info": []}) is None
        assert parse_command({"cmd": "SEND_GIFT"}) is None
        assert parse_command({}) is None


# ================================================================ 假连接层
class _FakeWS:
    """假 WebSocket：按序 yield 预设帧，记录客户端发送的包。"""

    def __init__(self, frames):
        self.frames = list(frames)
        self.sent = []
        self.closed = False
        self._iter = None

    async def send(self, data):
        self.sent.append(data)

    def __aiter__(self):
        self._iter = iter(self.frames)
        return self

    async def __anext__(self):
        try:
            return next(self._iter)
        except StopIteration:
            raise StopAsyncIteration

    async def close(self):
        self.closed = True


class _FakeConnect:
    """假 ``websockets.connect``：异步上下文管理器，注入固定帧序列。"""

    def __init__(self, frames):
        self.frames = list(frames)
        self.urls = []
        self.ws = None

    def __call__(self, url, **kwargs):
        self.urls.append(url)
        self.kwargs = kwargs
        return self

    async def __aenter__(self):
        self.ws = _FakeWS(self.frames)
        return self.ws

    async def __aexit__(self, *exc_info):
        return False


def _conf_payload(token: str = "tok-abc", host: str = "broadcastlv.example", port: int = 443) -> str:
    return json.dumps(
        {"code": 0, "data": {"token": token, "host_list": [{"host": host, "wss_port": port}]}}
    )


async def _wait_until(predicate, timeout: float = 2.0) -> bool:
    """轮询等待断言条件成立（避免依赖固定 sleep 时长）。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return predicate()


# ================================================================ 连接器
class TestBilibiliConnector:
    def test_requires_room_id(self):
        with pytest.raises(ValueError):
            BilibiliConnector("")

    def test_auth_packet_fields(self):
        """op=7 鉴权包：头字段正确且 JSON 含 uid/roomid/protover/platform/type/key。"""
        conn = BilibiliConnector("12345", token="tok")
        packet = conn._build_auth_packet()
        header = decode_packet_header(packet)
        assert header["operation"] == 7
        assert header["packet_len"] == len(packet)
        body = json.loads(packet[HEADER_LEN:].decode("utf-8"))
        assert body == {
            "uid": 0,
            "roomid": 12345,
            "protover": 3,
            "platform": "web",
            "type": 2,
            "key": "tok",
        }

    def test_heartbeat_packet_fields(self):
        """op=2 心跳包：空 body、长度=16。"""
        conn = BilibiliConnector("1")
        packet = conn._build_heartbeat_packet()
        header = decode_packet_header(packet)
        assert header == {
            "packet_len": 16,
            "header_len": 16,
            "protover": 1,
            "operation": 2,
            "sequence": 1,
        }
        assert packet[HEADER_LEN:] == b""

    @pytest.mark.asyncio
    async def test_run_dispatches_danmaku_gift_enter(self):
        """一轮收发：on_danmaku 收到 (uid,name,text)，on_event 收到 gift/enter，stats 计数正确。"""
        got_danmaku = []
        got_events = []

        async def on_danmaku(userid, username, text):
            got_danmaku.append((userid, username, text))

        async def on_event(kind, userid, username, text):
            got_events.append((kind, userid, username, text))

        frames = [
            pack_frame(json.dumps(danmu_msg("晚上好", uid=10086, name="水友甲")).encode("utf-8")),
            pack_frame(json.dumps(send_gift(uid=20001, name="观众乙")).encode("utf-8")),
            pack_frame(json.dumps(interact_word(uid=30001, name="观众丙")).encode("utf-8")),
            # 一帧内含 zlib 压缩的两条弹幕
            pack_frame(
                zlib.compress(
                    pack_frame(json.dumps(danmu_msg("压缩弹幕", uid=4, name="压缩者")).encode("utf-8"))
                ),
                protover=2,
            ),
            # 一帧损坏包（packet_len=8）
            pack_raw(8, b"{}"),
        ]

        async def http_get(url):
            return _conf_payload()

        fake_connect = _FakeConnect(frames)
        conn = BilibiliConnector(
            "12345",
            on_danmaku=on_danmaku,
            on_event=on_event,
            http_get=http_get,
            ws_connect=fake_connect,
        )

        await conn.start()
        try:
            ok = await _wait_until(lambda: conn.stats["frames"] >= len(frames))
            assert ok, f"未在超时内收完帧: {conn.stats}"
        finally:
            await conn.stop()

        # 鉴权包先发、且携带注入 conf 的 token
        assert fake_connect.urls and fake_connect.urls[0] == "wss://broadcastlv.example:443/sub"
        assert json.loads(fake_connect.ws.sent[0][HEADER_LEN:].decode("utf-8"))["key"] == "tok-abc"
        # 三参回调契约保持
        assert got_danmaku[0] == ("10086", "水友甲", "晚上好")
        assert ("4", "压缩者", "压缩弹幕") in got_danmaku
        assert ("gift", "20001", "观众乙", "小心心x3") in got_events
        assert ("enter", "30001", "观众丙", "enter") in got_events
        # 统计计数
        assert conn.stats["danmaku"] == 2
        assert conn.stats["gift"] == 1
        assert conn.stats["enter"] == 1
        assert conn.stats["decode_errors"] == 1
        assert conn.last_error is None

    @pytest.mark.asyncio
    async def test_event_dropped_when_on_event_none(self):
        """on_event 为 None 时事件静默丢弃，不影响弹幕回调与统计。"""
        got = []

        async def on_danmaku(userid, username, text):
            got.append(text)

        frames = [
            pack_frame(json.dumps(send_gift()).encode("utf-8")),
            pack_frame(json.dumps(danmu_msg("只留弹幕")).encode("utf-8")),
        ]

        async def http_get(url):
            return _conf_payload()

        conn = BilibiliConnector("1", on_danmaku=on_danmaku, http_get=http_get, ws_connect=_FakeConnect(frames))
        await conn.start()
        try:
            await _wait_until(lambda: conn.stats["frames"] >= 2)
        finally:
            await conn.stop()
        assert got == ["只留弹幕"]
        assert conn.stats["gift"] == 1
        assert conn.last_error is None

    @pytest.mark.asyncio
    async def test_conf_failure_is_explicit(self):
        """getDanmuInfo / getConf 均失败 → last_error 非空、running 为 False（不伪装）。"""

        async def bad_http(url):
            raise OSError("network down")

        conn = BilibiliConnector("1", http_get=bad_http, ws_connect=_FakeConnect([]))
        conn.running = True
        await conn._run()

        assert conn.running is False
        assert conn.last_error
        assert "network down" in conn.last_error
        assert conn.stats["frames"] == 0

    @pytest.mark.asyncio
    async def test_conf_nonzero_code_falls_back_and_fails(self):
        """两个接口都返回 code != 0 → 显性失败（不进入 running 假状态）。"""
        calls = []

        async def http_get(url):
            calls.append(url)
            return json.dumps({"code": -400, "message": "bad room"})

        conn = BilibiliConnector("1", http_get=http_get, ws_connect=_FakeConnect([]))
        conn.running = True
        await conn._run()

        assert conn.running is False
        assert conn.last_error and "code=-400" in conn.last_error
        # 主接口失败后回退 getConf
        assert len(calls) == 2

    @pytest.mark.asyncio
    async def test_injected_host_and_token_skip_http(self):
        """注入 host_list/token 时跳过房间初始化请求（离线联调路径）。"""

        async def http_get(url):  # 不应被调用
            raise AssertionError("注入 host/token 后不应发 HTTP 请求")

        frames = [pack_frame(json.dumps(danmu_msg("离线联调")).encode("utf-8"))]
        got = []

        async def on_danmaku(userid, username, text):
            got.append(text)

        conn = BilibiliConnector(
            "1",
            on_danmaku=on_danmaku,
            http_get=http_get,
            ws_connect=_FakeConnect(frames),
            host_list=[{"host": "h1", "wss_port": 1234}],
            token="injected-token",
        )
        await conn.start()
        try:
            await _wait_until(lambda: conn.stats["frames"] >= 1)
        finally:
            await conn.stop()
        assert got == ["离线联调"]
        assert conn.url == "wss://h1:1234/sub"


# ================================================================ 工厂
class TestCreateConnector:
    def test_none_and_unknown(self):
        assert create_connector({"type": "none"}) is None
        assert create_connector({}) is None
        with pytest.raises(ValueError) as exc:
            create_connector({"type": "weird"})
        assert "none|rdf|bilibili" in str(exc.value)

    def test_bilibili_branch(self):
        async def cb(u, un, t):
            pass

        async def ev(k, u, un, t):
            pass

        conn = create_connector(
            {
                "type": "bilibili",
                "room_id": 9527,
                "host_list": [{"host": "h2", "wss_port": 8443}],
                "token": "tk",
            },
            on_danmaku=cb,
            on_event=ev,
        )
        assert isinstance(conn, BilibiliConnector)
        assert conn.room_id == "9527"
        assert conn.on_danmaku is cb and conn.on_event is ev
        assert conn.host_list == [{"host": "h2", "wss_port": 8443}]
        assert conn.token == "tk"

    def test_bilibili_missing_room_id(self):
        with pytest.raises(ValueError) as exc:
            create_connector({"type": "bilibili"})
        assert "room_id" in str(exc.value)

    def test_rdf_regression_text_line(self):
        """rdf 分支保持原文本行网关语义（url 与解析行为不变）。"""
        conn = create_connector({"type": "rdf", "host": "1.2.3.4", "port": 9000})
        assert isinstance(conn, RdfConnector)
        assert conn.url == "ws://1.2.3.4:9000"
        assert conn._parse_line("水友: 大家好") == ("", "水友", "大家好")

    @pytest.mark.asyncio
    async def test_rdf_dispatch_unchanged(self):
        """rdf 文本行调度路径回归：username: message → on_danmaku。"""
        got = []

        async def cb(userid, username, text):
            got.append((userid, username, text))

        conn = RdfConnector("ws://x", on_danmaku=cb)
        await conn._dispatch("水友1: 你好")
        assert got == [("", "水友1", "你好")]

    def test_bilibili_url_not_local_8080(self):
        """E1 回归：bilibili 分支不再指向 127.0.0.1:8080 文本行伪实现。"""
        conn = create_connector({"type": "bilibili", "room_id": "123"})
        assert "127.0.0.1" not in conn.url
        assert "8080" not in conn.url
        assert "room_id=123" in conn.url
