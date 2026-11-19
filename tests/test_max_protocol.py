import struct
from unittest.mock import AsyncMock

import lz4.block
import msgpack
import pytest

from app.max_client import MaxClient, OpCode
from app.max_protocol import decode_packet, encode_packet


def frame(body, compression=0):
    return struct.pack(">BBhhB", 10, 1, 3, 19, compression) + len(body).to_bytes(3, "big") + body


def test_wire_header_and_unicode_payload():
    packet = {"cmd": 0, "seq": 7, "opcode": 64, "payload": {"text": "Привет", "chatId": -68500380043982}}
    data = encode_packet(packet)
    assert data[:7] == b"\x0a\x00\x00\x07\x00\x40\x00"
    assert int.from_bytes(data[7:10], "big") == len(data) - 10
    assert decode_packet(data) == {"ver": 10, **packet}


def test_compressed_snapshot_with_int64_extension():
    large_id = 117476161968233876
    payload = {"profile": {"id": msgpack.ExtType(1, msgpack.packb(large_id))}, "chats": ["a" * 1000]}
    raw = msgpack.packb(payload, use_bin_type=True)
    compressed = lz4.block.compress(raw, store_size=False)
    factor = (len(raw) + len(compressed) - 1) // len(compressed)
    result = decode_packet(frame(compressed, factor))
    assert result["payload"]["profile"]["id"] == large_id
    assert result["payload"]["chats"] == ["a" * 1000]


def test_empty_heartbeat_acknowledgement():
    data = struct.pack(">BBhhB", 10, 1, 2, 1, 0) + b"\x00\x00\x00"
    assert decode_packet(data) == {"ver": 10, "cmd": 1, "seq": 2, "opcode": 1, "payload": {}}


@pytest.mark.parametrize("data", [b"\x0a", frame(b"\x80")[:-1], b"\x0b" + frame(b"\x80")[1:], frame(msgpack.packb([1, 2]))])
def test_rejects_invalid_frames(data):
    with pytest.raises(ValueError):
        decode_packet(data)


@pytest.mark.asyncio
async def test_auth_uses_binary_and_does_not_log_token(caplog):
    client = MaxClient("secret-token-never-log", "test-device")
    client._ws = AsyncMock()
    client._ws.closed = False
    with caplog.at_level("DEBUG"):
        await client._send(OpCode.AUTH_SNAPSHOT, {"token": client.token})
    packet = decode_packet(client._ws.send_bytes.call_args.args[0])
    assert packet["payload"]["token"] == client.token
    assert client.token not in caplog.text
    client._ws.send_str.assert_not_called()


@pytest.mark.asyncio
async def test_auth_rejection_closes_socket_and_logs_error_code(caplog):
    client = MaxClient("secret-token", "test-device")
    client._ws = AsyncMock()
    await client._handle({"cmd": 3, "opcode": 19, "payload": {"error": "auth.token", "token": client.token}})
    client._ws.close.assert_awaited_once()
    assert "auth.token" in caplog.text
    assert client.token not in caplog.text


@pytest.mark.asyncio
async def test_sequence_wraps_within_signed_wire_range():
    client = MaxClient("token", "device")
    client._ws = AsyncMock()
    client._ws.closed = False
    client._seq = 32767
    await client._send(OpCode.HEARTBEAT_PING, {})
    await client._send(OpCode.HEARTBEAT_PING, {})
    assert [decode_packet(call.args[0])["seq"] for call in client._ws.send_bytes.call_args_list] == [32767, 0]


@pytest.mark.asyncio
async def test_binary_values_in_event_do_not_break_packet_handling():
    client = MaxClient("token", "device")
    await client._handle({"cmd": 1, "opcode": 1, "payload": {"binary": b"\x00\xff"}})


@pytest.mark.asyncio
@pytest.mark.parametrize("nested", [False, True])
async def test_auth_normalizes_profile_for_client_and_resolver(nested):
    client = MaxClient("token", "device")
    contact = {"id": 123456, "names": [{"firstName": "Test"}]}
    profile = {"contact": contact, "profileOptions": {"example": True}} if nested else contact
    client._on_ready_cb = AsyncMock()
    await client._handle({"cmd": 1, "opcode": 19, "payload": {"profile": profile, "chats": []}})
    assert client._my_id == 123456
    ready_profile = client._on_ready_cb.call_args.args[0]["profile"]
    assert ready_profile["id"] == 123456
    assert ready_profile["names"] == contact["names"]
    if nested:
        assert ready_profile["profileOptions"] == {"example": True}
