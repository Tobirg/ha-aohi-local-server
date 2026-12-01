"""AOHI bootstrap HTTP and MQTT over TLS WebSocket, hosted by Home Assistant."""

from __future__ import annotations

import asyncio
import logging
import os
import ssl
from collections import OrderedDict
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import UTC, datetime, timedelta
from hashlib import sha1
from ipaddress import IPv4Address
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import time, time_ns
from uuid import uuid4
from zoneinfo import ZoneInfo

from aiohttp import WSMsgType, web
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from .local_mqtt import MAX_PACKET, Reader, field, matches, next_packet, packet

_LOGGER = logging.getLogger(__name__)
_MAX_CLIENTS = 32
_MAX_RECORDS = 512


def tls_context(directory: Path, lan_ip: str) -> ssl.SSLContext:
    """Load or atomically create the private key and certificate on disk."""
    address = IPv4Address(lan_ip)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    bundle = directory / "server.pem"
    now = datetime.now(UTC)
    cert = None
    if bundle.exists():
        cert = x509.load_pem_x509_certificate(bundle.read_bytes())
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName)
        if address not in san.value.get_values_for_type(x509.IPAddress) or (
            cert.not_valid_after_utc < now + timedelta(days=1)
        ):
            cert = None

    if cert is None:
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, lan_ip)])
        cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(days=3650))
            .add_extension(
                x509.SubjectAlternativeName([x509.IPAddress(address)]), False
            )
            .sign(key, hashes.SHA256())
        )
        with NamedTemporaryFile(dir=directory, delete=False) as tmp:
            temp_path = Path(tmp.name)
            try:
                tmp.write(cert.public_bytes(serialization.Encoding.PEM))
                tmp.write(
                    key.private_bytes(
                        serialization.Encoding.PEM,
                        serialization.PrivateFormat.PKCS8,
                        serialization.NoEncryption(),
                    )
                )
                tmp.close()
                temp_path.replace(bundle)
            finally:
                temp_path.unlink(missing_ok=True)
    os.chmod(bundle, 0o600)

    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.minimum_version = ssl.TLSVersion.TLSv1_2
    # AOC-C022 firmware 1.0.16 offers static RSA suites. Keep this exception
    # confined to the AOHI listener, independent of HA's HTTPS configuration.
    server.set_ciphers("ECDHE+AESGCM:ECDHE+CHACHA20:AES256-SHA256")
    server.load_cert_chain(bundle)

    return server


def _serial(value: object) -> str:
    if (
        isinstance(value, str)
        and 0 < len(value) <= 128
        and value.isascii()
        and value.isprintable()
        and not any(char in value for char in "/+#")
    ):
        return value
    return ""


@dataclass(eq=False)
class _Connection:
    ws: web.WebSocketResponse
    client_id: str = ""
    subscriptions: set[str] = dataclass_field(default_factory=set)
    will: tuple[str, bytes] | None = None
    timeout: float | None = 10
    graceful: bool = False

    @property
    def serial(self) -> str:
        return _serial(self.client_id[4:]) if self.client_id.startswith("dev_") else ""

    async def send(self, data: bytes) -> None:
        try:
            await asyncio.wait_for(self.ws.send_bytes(data), 3)
        except (TimeoutError, ConnectionError):
            await self.ws.close(drain=False)


class AohiLocalServer:
    """Own the two AOHI listeners and their in-memory sessions."""

    def __init__(
        self, lan_ip: str, http_port: int, mqtt_port: int, city: str, zone: ZoneInfo
    ) -> None:
        self.lan_ip = lan_ip
        self.http_port = http_port
        self.mqtt_port = mqtt_port
        self.city = city
        self.zone = zone
        self.devices: dict[str, dict] = {}
        self._tokens: OrderedDict[str, str] = OrderedDict()
        self._last_serial = ""
        self._clients: dict[str, _Connection] = {}
        self._sockets: set[_Connection] = set()
        self._runners: list[web.AppRunner] = []
        self._stop_lock = asyncio.Lock()
        self._stopping = False

    async def start(self, context: ssl.SSLContext) -> None:
        """Open both ports or release any port acquired so far."""
        self._stopping = False
        try:
            await self._listen(self.http_port, None)
            await self._listen(self.mqtt_port, context)
        except BaseException:
            await self.stop()
            raise
        _LOGGER.info(
            "AOHI local endpoints are http://%s:%d and wss://%s:%d/ws/",
            self.lan_ip,
            self.http_port,
            self.lan_ip,
            self.mqtt_port,
        )

    async def _listen(self, port: int, context: ssl.SSLContext | None) -> None:
        app = web.Application(client_max_size=16 * 1024)
        if context is not None:
            app.on_shutdown.append(self._close_websockets)
            app.router.add_route("*", "/{path:.*}", self._tls_request)
        else:
            app.router.add_route("*", "/{path:.*}", self._bootstrap)
        runner = web.AppRunner(app, access_log=None, shutdown_timeout=3)
        await runner.setup()
        self._runners.append(runner)
        await web.TCPSite(runner, "0.0.0.0", port, ssl_context=context).start()

    async def stop(self) -> None:
        """Close WebSockets and release both ports on unload or HA shutdown."""
        async with self._stop_lock:
            self._stopping = True
            while self._runners:
                runner = self._runners.pop()
                await runner.cleanup()

    async def _close_websockets(self, _app: web.Application) -> None:
        await asyncio.gather(*(c.ws.close(code=1001) for c in self._sockets))

    def _record(self, serial: str) -> dict | None:
        if serial in self.devices or len(self.devices) < _MAX_RECORDS:
            return self.devices.setdefault(
                serial,
                {
                    "sn": serial,
                    "clientId": f"dev_{serial}",
                    "online": False,
                    "lastSeen": 0,
                },
            )
        return None

    async def _bootstrap(self, request: web.Request) -> web.Response:
        path = request.path.rstrip("/")
        data: dict | list | int = {}
        if path.endswith("/device/login"):
            try:
                body = await request.json()
            except (ValueError, LookupError):
                body = {}
            if not isinstance(body, dict):
                body = {}
            serial = _serial(body.get("deviceSn"))
            secret = body.get("clientSecret")
            secret = secret if isinstance(secret, str) else ""
            token = sha1(f"{serial}:{secret}".encode(errors="replace")).hexdigest()
            if serial:
                self._tokens[token] = serial
                self._tokens.move_to_end(token)
                if len(self._tokens) > _MAX_RECORDS:
                    self._tokens.popitem(last=False)
                self._last_serial = serial
                self._record(serial)
            data = {
                "access_token": token,
                "expires_in": 604800,
                "scope": "all",
                "token_type": "Bearer",
            }
        elif path.endswith("/device/mqtt/info"):
            auth = request.headers.get("Authorization", "").split()
            token = auth[-1] if auth else ""
            serial = self._tokens.get(token, self._last_serial)
            data = {
                "clientId": f"dev_{serial}",
                "username": sha1(f"u:{serial}".encode()).hexdigest(),
                "password": sha1(f"p:{serial}".encode()).hexdigest(),
            }
        elif path.endswith("/time/second"):
            data = int(time())
        elif path.endswith("/weather/current"):
            offset = datetime.now(self.zone).utcoffset()
            data = {
                "city": self.city,
                "condition": {
                    "text": "Sunny",
                    "icon": "//cdn.weatherapi.com/weather/64x64/day/113.png",
                    "code": 1000,
                },
                "temp_c": 20,
                "temp_f": 68,
                "time_zone": self.zone.key,
                "zone_offset": int(offset.total_seconds()) if offset else 0,
            }
        elif path == "/local/devices":
            data = list(self.devices.values())
        return web.json_response({"code": 0, "msg": "ok", "data": data})

    async def _tls_request(self, request: web.Request) -> web.StreamResponse:
        if request.headers.get("Upgrade", "").lower() != "websocket":
            return await self._bootstrap(request)
        if len(self._sockets) >= _MAX_CLIENTS:
            raise web.HTTPServiceUnavailable()

        offered = request.headers.get("Sec-WebSocket-Protocol", "")
        protocols = [item.strip() for item in offered.split(",") if item.strip()]
        selected = ["mqtt"] if "mqtt" in protocols else protocols[:1]
        ws = web.WebSocketResponse(
            protocols=selected, max_msg_size=MAX_PACKET, compress=False, timeout=2
        )
        client = _Connection(ws)
        self._sockets.add(client)
        try:
            await ws.prepare(request)
            buffer = bytearray()
            while not ws.closed:
                message = await ws.receive(timeout=client.timeout)
                if message.type != WSMsgType.BINARY:
                    break
                buffer.extend(message.data)
                while (parsed := next_packet(buffer)) is not None:
                    if not await self._handle_packet(client, *parsed):
                        return ws
        except (TimeoutError, ValueError, ConnectionError):
            _LOGGER.debug(
                "Closing interrupted or invalid AOHI connection from %s", request.remote
            )
        finally:
            self._sockets.discard(client)
            if client.client_id and self._clients.get(client.client_id) is client:
                del self._clients[client.client_id]
                if (device := self.devices.get(client.serial)) is not None:
                    device["online"] = False
                if client.will and not client.graceful and not self._stopping:
                    await self._route(client, *client.will)
            if ws.prepared:
                await ws.close()
        return ws

    async def _connect(self, client: _Connection, reader: Reader) -> bool:
        protocol = reader.text(), reader.byte()
        flags = reader.byte()
        keepalive = reader.uint16()
        client_id = reader.text() or f"anon_{uuid4().hex[:8]}"
        if protocol not in (("MQIsdp", 3), ("MQTT", 4)):
            await client.send(packet(0x20, b"\x00\x01"))
            return False
        if flags & 4:
            client.will = reader.text(), reader.field()
        if flags & 128:
            reader.field()  # Credentials are informational on a trusted LAN.
        if flags & 64:
            reader.field()
        if reader or flags & 1:
            raise ValueError("Invalid MQTT CONNECT")
        client.client_id = client_id
        client.timeout = 1.5 * keepalive if keepalive else None
        previous = self._clients.get(client_id)
        self._clients[client_id] = client
        if client.serial and (device := self._record(client.serial)) is not None:
            device.update(online=True, lastSeen=time_ns() // 1_000_000)
        await client.send(packet(0x20, b"\x00\x00"))
        if previous is not None:
            await previous.ws.close(drain=False)
        return True

    async def _handle_packet(
        self, client: _Connection, header: int, body: bytes
    ) -> bool:
        kind = header >> 4
        reader = Reader(body)
        if not client.client_id:
            return header == 0x10 and await self._connect(client, reader)
        if self._clients.get(client.client_id) is not client:
            return False

        if kind == 3:
            topic = reader.text()
            qos = (header >> 1) & 3
            if not topic or "+" in topic or "#" in topic or qos > 1:
                raise ValueError("Unsupported MQTT PUBLISH")
            if qos == 1:
                await client.send(packet(0x40, reader.take(2)))
            if (device := self.devices.get(client.serial)) is not None:
                device["lastSeen"] = time_ns() // 1_000_000
            await self._route(client, topic, reader.remainder())
        elif header in (0x82, 0xA2):
            packet_id = reader.take(2)
            grants = bytearray()
            while reader:
                topic = reader.text()
                if header == 0x82:
                    qos = reader.byte()
                    if topic and qos <= 2 and len(client.subscriptions) < 512:
                        client.subscriptions.add(topic)
                        grants.append(min(qos, 1))
                    else:
                        grants.append(0x80)
                else:
                    client.subscriptions.discard(topic)
            await client.send(
                packet(0x90, packet_id + grants)
                if header == 0x82
                else packet(0xB0, packet_id)
            )
        elif header == 0xC0 and not body:
            await client.send(packet(0xD0, b""))
        elif header == 0xE0 and not body:
            client.graceful = True
            return False
        elif header != 0x40:
            raise ValueError("Unsupported MQTT packet")
        return True

    async def _route(self, sender: _Connection, topic: str, payload: bytes) -> None:
        data = packet(0x30, field(topic.encode()) + payload)
        await asyncio.gather(
            *(
                client.send(data)
                for client in self._clients.values()
                if client is not sender
                and any(matches(sub, topic) for sub in client.subscriptions)
            )
        )
