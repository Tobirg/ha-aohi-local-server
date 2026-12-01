"""MQTT 3.1/3.1.1 framing for the AOHI device and its controller."""

from struct import Struct

MAX_PACKET = 1024 * 1024
_UINT16 = Struct("!H")


def next_packet(buffer: bytearray) -> tuple[int, bytes] | None:
    """Extract one packet, leaving incomplete frames in the receive buffer."""
    size = 0
    for index in range(1, 5):
        if index >= len(buffer):
            return None
        octet = buffer[index]
        size |= (octet & 127) << (7 * (index - 1))
        if not octet & 128:
            end = index + 1 + size
            if end > MAX_PACKET:
                raise ValueError("MQTT packet too large")
            if len(buffer) < end:
                return None
            header = buffer[0]
            body = bytes(buffer[index + 1 : end])
            del buffer[:end]
            return header, body
    raise ValueError("Invalid MQTT remaining length")


def packet(header: int, body: bytes) -> bytes:
    length = len(body)
    prefix = bytearray([header])
    while length >= 128:
        prefix.append((length & 127) | 128)
        length >>= 7
    prefix.append(length)
    return bytes(prefix) + body


def field(data: bytes) -> bytes:
    return _UINT16.pack(len(data)) + data


class Reader:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.offset = 0

    def __bool__(self) -> bool:
        return self.offset < len(self.data)

    def take(self, size: int) -> bytes:
        end = self.offset + size
        if end > len(self.data):
            raise ValueError("Truncated MQTT field")
        value = self.data[self.offset : end]
        self.offset = end
        return value

    def byte(self) -> int:
        return self.take(1)[0]

    def uint16(self) -> int:
        return _UINT16.unpack(self.take(2))[0]

    def field(self) -> bytes:
        return self.take(self.uint16())

    def text(self) -> str:
        value = self.field().decode()
        if "\x00" in value:
            raise ValueError("NUL in MQTT string")
        return value

    def remainder(self) -> bytes:
        return self.take(len(self.data) - self.offset)


def matches(topic_filter: str, topic: str) -> bool:
    """Match whole-level + and terminal # filters."""
    if topic.startswith("$") and topic_filter.startswith(("+", "#")):
        return False
    levels = topic.split("/")
    filters = topic_filter.split("/")
    for index, level in enumerate(filters):
        if level == "#":
            return index == len(filters) - 1
        if index >= len(levels) or level not in ("+", levels[index]):
            return False
    return len(filters) == len(levels)
