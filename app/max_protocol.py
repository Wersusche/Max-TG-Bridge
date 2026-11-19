"""Binary MAX WebSocket frames, as used by the official web client."""

import struct

import lz4.block
import msgpack

WIRE_VERSION = 10
HEADER_SIZE = 10
MAX_DECOMPRESSED_SIZE = 64 * 1024 * 1024


def _decode_extension(code: int, data: bytes):
    if code == 1:
        # MAX wraps some int64 identifiers in a nested MessagePack extension.
        value = msgpack.unpackb(data, raw=False, strict_map_key=False)
        if type(value) is not int:
            raise ValueError("Invalid MAX int64 extension")
        return value
    return msgpack.ExtType(code, data)


def encode_packet(packet: dict) -> bytes:
    body = msgpack.packb(packet.get("payload", {}), use_bin_type=True)
    if len(body) > 0xFFFFFF:
        raise ValueError("MAX packet exceeds the 24-bit frame length")
    header = struct.pack(
        ">BBhhB", WIRE_VERSION, packet["cmd"], packet["seq"], packet["opcode"], 0
    )
    return header + len(body).to_bytes(3, "big") + body


def decode_packet(data: bytes) -> dict:
    if len(data) < HEADER_SIZE:
        raise ValueError("Truncated MAX frame header")
    version, cmd, seq, opcode, compression = struct.unpack(
        ">BBhhB", data[:7]
    )
    if version != WIRE_VERSION:
        raise ValueError(f"Unsupported MAX frame version: {version}")
    size = int.from_bytes(data[7:10], "big")
    body = data[HEADER_SIZE:]
    if len(body) != size:
        raise ValueError("MAX frame payload length mismatch")
    if compression:
        capacity = len(body) * compression
        if capacity > MAX_DECOMPRESSED_SIZE:
            raise ValueError("MAX compressed payload exceeds the size limit")
        body = lz4.block.decompress(body, uncompressed_size=capacity)
    # Heartbeat acknowledgements can consist of the header alone.
    payload = msgpack.unpackb(
        body, raw=False, strict_map_key=False, ext_hook=_decode_extension
    ) if body else {}
    if not isinstance(payload, dict):
        raise ValueError("MAX frame payload must be a map")
    return {"ver": version, "cmd": cmd, "seq": seq, "opcode": opcode, "payload": payload}
