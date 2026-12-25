# SPDX-License-Identifier: GPL-3.0-or-later
"""MeshCore packet reader.

OpenWebRX+ passes MeshCore's LoRa packets on undecoded, so the client reads
them. Format: `docs/packet_format.md` and `docs/payloads.md` in
meshcore-dev/MeshCore. Matches `MeshCore.swift` in the iOS client.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import hmac
import struct
from typing import Any, Iterable

# Statewide and regional channels in Texas.
DEFAULT_HASHTAGS: tuple[str, ...] = (
    "#meshtexas", "#bot", "#weather", "#hamradio", "#jokes", "#satmesh", "#sanantonio",
    "#sabot", "#austin", "#newbraunfels", "#houston", "#sanangelo", "#dfw", "#ntxmesh",
)

NODE_KINDS = {1: "Chat node", 2: "Repeater", 3: "Room server", 4: "Sensor"}


@dataclass(frozen=True)
class MeshChannel:
    """A group channel we can read."""

    name: str
    key: bytes

    @property
    def hash(self) -> int:
        return hashlib.sha256(self.key).digest()[0]


# The channel every node starts with, and its published key.
PUBLIC = MeshChannel("Public", bytes.fromhex("8b3387e9c5cdea6ac9e5edbaa115cd72"))


def normalize_hashtag(text: str) -> str | None:
    """Add a missing '#'; None when there's no name. Names are case-sensitive."""
    name = str(text).strip().lstrip("#")
    return f"#{name}" if name else None


def hashtag_channel(text: str) -> MeshChannel | None:
    """A '#name' channel: its key comes from the name."""
    name = normalize_hashtag(text)
    return MeshChannel(name, hashlib.sha256(name.encode("utf-8")).digest()[:16]) if name else None


def hashtag_channels(names: Iterable[str]) -> tuple[MeshChannel, ...]:
    return tuple(ch for ch in map(hashtag_channel, names) if ch is not None)


# ---------------------------------------------------------------------------
# AES-128 decryption. Python has none built in; these packets are at most a few
# blocks long, and only ones with the right MAC get here.
# ---------------------------------------------------------------------------

def _xtime(a: int) -> int:
    return ((a << 1) ^ 0x1B) & 0xFF if a & 0x80 else a << 1


def _gmul(a: int, b: int) -> int:
    out = 0
    while b:
        if b & 1:
            out ^= a
        a = _xtime(a)
        b >>= 1
    return out


def _make_sbox() -> bytes:
    sbox = bytearray(256)
    p = q = 1
    while True:
        p ^= _xtime(p)              # p * 3
        q ^= q << 1                 # q / 3
        q ^= q << 2
        q ^= q << 4
        q &= 0xFF
        if q & 0x80:
            q ^= 0x09
        x = q
        for shift in (1, 2, 3, 4):
            x ^= ((q << shift) | (q >> (8 - shift))) & 0xFF
        sbox[p] = x ^ 0x63
        if p == 1:
            break
    sbox[0] = 0x63
    return bytes(sbox)


_SBOX = _make_sbox()
_INV_SBOX = bytes(_SBOX.index(i) for i in range(256))
_MUL = {f: bytes(_gmul(i, f) for i in range(256)) for f in (9, 11, 13, 14)}


def _expand_key(key: bytes) -> list[bytes]:
    words = [key[i:i + 4] for i in range(0, 16, 4)]
    rcon = 1
    for i in range(4, 44):
        w = words[-1]
        if i % 4 == 0:
            w = bytes(_SBOX[b] for b in w[1:] + w[:1])
            w = bytes([w[0] ^ rcon]) + w[1:]
            rcon = _xtime(rcon)
        words.append(bytes(a ^ b for a, b in zip(words[i - 4], w)))
    return [b"".join(words[i:i + 4]) for i in range(0, 44, 4)]


def aes128_ecb_decrypt(data: bytes, key: bytes) -> bytes:
    if len(key) != 16 or len(data) % 16:
        raise ValueError("AES-128 needs a 16-byte key and whole blocks")
    keys = _expand_key(key)
    m9, m11, m13, m14 = _MUL[9], _MUL[11], _MUL[13], _MUL[14]
    out = bytearray()
    for pos in range(0, len(data), 16):
        s = [a ^ b for a, b in zip(data[pos:pos + 16], keys[10])]
        for rnd in range(9, -1, -1):
            # Inverse ShiftRows and SubBytes, then the round key.
            s = [_INV_SBOX[s[(i - 4 * (i % 4)) % 16]] ^ keys[rnd][i] for i in range(16)]
            if rnd:
                mixed: list[int] = []
                for c in range(0, 16, 4):
                    a, b, d, e = s[c:c + 4]
                    mixed += [
                        m14[a] ^ m11[b] ^ m13[d] ^ m9[e],
                        m9[a] ^ m14[b] ^ m11[d] ^ m13[e],
                        m13[a] ^ m9[b] ^ m14[d] ^ m11[e],
                        m11[a] ^ m13[b] ^ m9[d] ^ m14[e],
                    ]
                s = mixed
        out += bytes(s)
    return bytes(out)


# ---------------------------------------------------------------------------
# Packets
# ---------------------------------------------------------------------------

def _text(data: bytes) -> str:
    return data.split(b"\0", 1)[0].decode("utf-8", errors="replace").strip()


def parse(data: bytes, channels: Iterable[MeshChannel] = ()) -> dict[str, Any] | None:
    """Return PacketMessage fields for announcements, and for messages on Public
    and `channels`. None for everything else, which is encrypted or only keeps
    the network running."""
    if len(data) <= 2 or data[0] >> 6:
        return None
    index = 5 if data[0] & 3 in (0, 3) else 1       # those routes have 4 bytes of transport codes
    if len(data) <= index:
        return None
    hops = data[index] & 63
    index += 1 + hops * ((data[index] >> 6) + 1)
    payload = data[index:]
    if not payload:
        return None

    kind = data[0] >> 2 & 15
    fields: dict[str, Any] | None = None
    if kind == 4:
        fields = _announcement(payload)
    elif kind == 5:
        # The one-byte hash only narrows it down; the MAC tells.
        for channel in (PUBLIC, *channels):
            fields = _channel_message(payload, channel)
            if fields is not None:
                break
    if fields is not None:
        fields["path"] = "1 hop" if hops == 1 else f"{hops} hops"
    return fields


def _announcement(payload: bytes) -> dict[str, Any] | None:
    """Public key (32), time (4), signature (64), flags, then optional fields."""
    if len(payload) <= 100:
        return None
    flags = payload[100]
    index = 101
    fields: dict[str, Any] = {"kind": NODE_KINDS.get(flags & 15, "Node")}
    if flags & 0x10:
        if len(payload) < index + 8:
            return None
        lat, lon = struct.unpack_from("<ii", payload, index)
        fields["lat"], fields["lon"] = lat / 1e6, lon / 1e6
        index += 8
    index += 2 * bool(flags & 0x20) + 2 * bool(flags & 0x40)
    name = _text(payload[index:]) if flags & 0x80 else ""
    fields["source"] = name or f"!{payload[:4].hex()}"
    return fields


def _channel_message(payload: bytes, channel: MeshChannel) -> dict[str, Any] | None:
    """Channel hash (1), MAC (2), then time (4), type (1) and 'name: text', encrypted."""
    encrypted = payload[3:]
    if not encrypted or len(encrypted) % 16 or payload[0] != channel.hash:
        return None
    if hmac.new(channel.key, encrypted, hashlib.sha256).digest()[:2] != payload[1:3]:
        return None
    plain = aes128_ecb_decrypt(encrypted, channel.key)
    message = _text(plain[5:])
    if plain[4] >> 2 or not message:
        return None
    source, colon, comment = message.partition(": ")
    if not colon:
        source, comment = "", message
    return {"source": source, "destination": channel.name, "kind": "Text message", "comment": comment}
