"""主动加好友用的 QQ 封包。

OneBot 没有这个接口，协议端只提供「发送原始封包」。字段布局来自 Lagrange.Core 的公开
实现（OidbSvcTrpcTcp0x7C2_5）。协议端返回成功只代表封包送达，是否被 QQ 接受要看响应里的
业务码；有的 QQ 版本返回空响应，这时只能确定申请已经交给服务器。

加群没有可用的封包：老协议 ProfileService.GroupMngReq 现在对任何目标都返回 -4。
"""

from __future__ import annotations

FRIEND_COMMAND = "OidbSvcTrpcTcp.0x7c2_5"


class PacketError(ValueError):
    """响应解析不了。"""


# ---------- protobuf ----------


def _varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        out.append(byte | 0x80 if value else byte)
        if not value:
            return bytes(out)


def pb_encode(fields: list[tuple[int, int | str | bytes]]) -> bytes:
    out = bytearray()
    for number, value in fields:
        if isinstance(value, int):
            out += _varint(number << 3) + _varint(value)
        else:
            data = value.encode() if isinstance(value, str) else value
            out += _varint(number << 3 | 2) + _varint(len(data)) + data
    return bytes(out)


def pb_decode(data: bytes) -> dict[int, int | bytes]:
    """只取每个字段最后一次出现的值，够解析这里用到的响应。"""
    result: dict[int, int | bytes] = {}
    pos = 0

    def varint() -> int:
        nonlocal pos
        value = shift = 0
        while True:
            if pos >= len(data) or shift > 63:
                raise PacketError("响应不完整")
            byte = data[pos]
            pos += 1
            value |= (byte & 0x7F) << shift
            shift += 7
            if not byte & 0x80:
                return value

    while pos < len(data):
        key = varint()
        wire = key & 7
        if wire == 0:
            result[key >> 3] = varint()
            continue
        size = {1: 8, 5: 4}.get(wire)
        if size is None:
            if wire != 2:
                raise PacketError("响应格式不对")
            size = varint()
        if pos + size > len(data):
            raise PacketError("响应不完整")
        result[key >> 3] = data[pos : pos + size]
        pos += size
    return result


# ---------- 加好友 ----------


def friend_request(self_id: int, uid: int, text: str, remark: str = "") -> bytes:
    """text 是验证消息；对方设了问题时就是答案。

    公开实现对 18、26 两个字段哪个是附言、哪个是答案说法不一，两边都填最稳妥。
    """
    body = pb_encode(
        [
            (1, self_id),
            (2, uid),
            (3, 1),
            (4, 1),
            (5, 0),
            (7, remark),
            (11, 1),
            (12, 3),
            (18, text),
            (20, 0),
            (26, text),
            (28, 1),
            (29, 1),
        ]
    )
    return pb_encode([(1, 0x7C2), (2, 5), (4, body), (12, 1)])


def friend_result(data: bytes) -> tuple[int, str]:
    """(业务码, 说明)；0 表示 QQ 已接受申请。"""
    fields = pb_decode(data)
    code, message = fields.get(3, 0), fields.get(5, b"")
    if not isinstance(code, int):
        raise PacketError("响应格式不对")
    return code, message.decode(errors="replace") if isinstance(message, bytes) else ""
