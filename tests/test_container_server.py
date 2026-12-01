"""Exercise the actual Home Assistant entry and the two AOHI transports."""

import asyncio
import socket
import ssl
import tempfile
import unittest
from pathlib import Path
from stat import S_IMODE
from time import time

from aiohttp import ClientSession, ClientTimeout, WSMsgType
from custom_components.aohi_local_server.const import DOMAIN
from custom_components.aohi_local_server.local_mqtt import field, packet
from homeassistant import bootstrap, loader
from homeassistant.config_entries import ConfigEntries, ConfigEntryState
from homeassistant.core import HomeAssistant

SERIAL = "SIM-C022"
TOPIC = f"dev/I4SEASON/{SERIAL}/command"
REQUEST = b'{"cmd":3,"user":"ha_test"}'
REPLY = b'{"cmd":3,"result":{"poweron":true}}'


def mqtt_connect(client_id, *, legacy=False, credentials=None, will=None):
    protocol, version = (b"MQIsdp", 3) if legacy else (b"MQTT", 4)
    flags = 2 | (0xC0 if credentials else 0) | (4 if will else 0)
    fields = (client_id.encode(), *(will or ()), *(credentials or ()))
    return packet(
        0x10,
        field(protocol) + bytes((version, flags, 0, 30)) + b"".join(map(field, fields)),
    )


def free_ports():
    with socket.socket() as first, socket.socket() as second:
        first.bind(("127.0.0.1", 0))
        second.bind(("127.0.0.1", 0))
        return first.getsockname()[1], second.getsockname()[1]


class ContainerServerTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.hass = HomeAssistant(directory.name)
        self.addAsyncCleanup(self.hass.async_stop)
        loader.async_setup(self.hass)
        self.hass.config_entries = ConfigEntries(self.hass, {})
        self.assertTrue(await bootstrap.async_load_base_functionality(self.hass))
        await self.hass.async_start()
        self.http_port, self.mqtt_port = free_ports()
        self.flow = self.hass.config_entries.flow
        self.session = ClientSession(timeout=ClientTimeout(total=5))
        self.addAsyncCleanup(self.session.close)

    @property
    def http(self):
        return f"http://127.0.0.1:{self.http_port}"

    @property
    def tls(self):
        return f"https://127.0.0.1:{self.mqtt_port}"

    @property
    def settings(self):
        return {
            "host": "192.168.1.50",
            "http_port": self.http_port,
            "mqtt_port": self.mqtt_port,
        }

    async def configure(self):
        result = await self.flow.async_init(DOMAIN, context={"source": "user"})
        self.assertEqual(result["type"], "form")
        result = await self.flow.async_configure(
            result["flow_id"],
            {**self.settings, "host": "127.0.0.1", "mqtt_port": self.http_port},
        )
        self.assertEqual(
            result["errors"],
            {"host": "invalid_lan_ip", "mqtt_port": "ports_must_differ"},
        )
        result = await self.flow.async_configure(result["flow_id"], self.settings)
        self.assertEqual(result["type"], "create_entry")
        await self.hass.async_block_till_done()
        return result["result"]

    async def get(self, url, **kwargs):
        async with self.session.get(url, **kwargs) as response:
            response.raise_for_status()
            return (await response.json())["data"]

    async def test_http_and_mqtt_31_to_311_round_trip(self):
        entry = await self.configure()
        self.assertEqual(entry.state, ConfigEntryState.LOADED)
        self.assertEqual(await self.get(self.http + "/local/devices"), [])
        async with self.session.post(
            self.http + "/iot1/device/login",
            json={"deviceSn": SERIAL, "clientSecret": "simulated"},
        ) as response:
            login = (await response.json())["data"]
        self.assertEqual(login["expires_in"], 604800)
        credentials = await self.get(
            self.http + "/iot1/device/mqtt/info",
            headers={"Authorization": f"Bearer {login['access_token']}"},
        )
        self.assertEqual(credentials["clientId"], f"dev_{SERIAL}")
        now = await self.get(self.tls + "/iot1/time/second", ssl=False)
        self.assertLess(abs(now - time()), 5)
        self.assertIn(
            "zone_offset", await self.get(self.http + "/iot1/weather/current")
        )

        legacy = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        legacy.check_hostname = False
        legacy.verify_mode = ssl.CERT_NONE
        legacy.maximum_version = ssl.TLSVersion.TLSv1_2
        legacy.set_ciphers("AES256-SHA256")
        async with (
            self.session.ws_connect(
                self.tls + "/ws/iot1/", protocols=["mqttv3.1"], ssl=legacy
            ) as charger,
            self.session.ws_connect(
                self.tls + "/ws/", protocols=["mqtt"], ssl=False
            ) as ha,
        ):
            self.assertEqual(charger.protocol, "mqttv3.1")
            self.assertEqual(ha.protocol, "mqtt")
            will = (f"lwt/I4SEASON/{SERIAL}".encode(), b"\xff\x00")
            connect = mqtt_connect(
                credentials["clientId"],
                legacy=True,
                credentials=tuple(
                    credentials[key].encode() for key in ("username", "password")
                ),
                will=will,
            )
            await charger.send_bytes(connect[:3])
            await charger.send_bytes(connect[3:])
            self.assertEqual(
                await charger.receive_bytes(timeout=5), b"\x20\x02\x00\x00"
            )
            await ha.send_bytes(mqtt_connect("ha-aohi-sim"))
            self.assertEqual(await ha.receive_bytes(timeout=5), b"\x20\x02\x00\x00")

            request_topic = field(f"{TOPIC}/request".encode())
            reply_topic = field(f"{TOPIC}/reply".encode())
            await charger.send_bytes(
                packet(0x82, b"\x00\x01" + request_topic + b"\x01") + b"\xc0\x00"
            )
            self.assertEqual(
                await charger.receive_bytes(timeout=5), b"\x90\x03\x00\x01\x01"
            )
            self.assertEqual(await charger.receive_bytes(timeout=5), b"\xd0\x00")
            await ha.send_bytes(
                packet(
                    0x82,
                    b"\x00\x01"
                    + field(b"dev/I4SEASON/+/command/reply")
                    + b"\x00"
                    + field(b"lwt/I4SEASON/#")
                    + b"\x00",
                )
            )
            self.assertEqual(
                await ha.receive_bytes(timeout=5), b"\x90\x04\x00\x01\x00\x00"
            )

            await ha.send_bytes(packet(0x30, request_topic + REQUEST))
            self.assertEqual(
                await charger.receive_bytes(timeout=5),
                packet(0x30, request_topic + REQUEST),
            )
            await charger.send_bytes(packet(0x32, reply_topic + b"\x00\x02" + REPLY))
            self.assertEqual(
                await charger.receive_bytes(timeout=5), b"\x40\x02\x00\x02"
            )
            self.assertEqual(
                await ha.receive_bytes(timeout=5), packet(0x30, reply_topic + REPLY)
            )
            self.assertTrue((await self.get(self.http + "/local/devices"))[0]["online"])

            # Replacing a session must leave the charger online and suppress its old will.
            async with self.session.ws_connect(
                self.tls + "/ws/", ssl=legacy
            ) as replacement:
                await replacement.send_bytes(connect)
                self.assertEqual(
                    await replacement.receive_bytes(timeout=5), b"\x20\x02\x00\x00"
                )
                self.assertEqual(
                    (await charger.receive(timeout=5)).type, WSMsgType.CLOSE
                )
                self.assertTrue(
                    (await self.get(self.http + "/local/devices"))[0]["online"]
                )
            self.assertEqual(
                await ha.receive_bytes(timeout=5),
                packet(0x30, field(will[0]) + will[1]),
            )
            self.assertFalse(
                (await self.get(self.http + "/local/devices"))[0]["online"]
            )
            await ha.send_bytes(b"\xc0\x00")
            self.assertEqual(await ha.receive_bytes(timeout=5), b"\xd0\x00")

    async def test_reconfigure_reuses_certificate_and_stop_closes_ports(self):
        entry = await self.configure()
        cert_path = self.directory / DOMAIN / "server.pem"
        cert_before = cert_path.read_bytes()
        self.assertEqual(S_IMODE(cert_path.stat().st_mode), 0o600)

        result = await self.flow.async_init(
            DOMAIN, context={"source": "reconfigure", "entry_id": entry.entry_id}
        )
        previous_http = self.http
        self.http_port, _ = free_ports()
        result = await self.flow.async_configure(result["flow_id"], self.settings)
        self.assertEqual(result["reason"], "reconfigure_successful")
        await self.hass.async_block_till_done()
        self.assertEqual(entry.state, ConfigEntryState.LOADED)
        self.assertEqual(cert_path.read_bytes(), cert_before)
        with self.assertRaises(OSError):
            await self.get(previous_http + "/local/devices")
        self.assertEqual(await self.get(self.http + "/local/devices"), [])
        async with self.session.ws_connect(self.tls + "/ws/", ssl=False) as charger:
            await charger.send_bytes(mqtt_connect("shutdown-test"))
            self.assertEqual(
                await charger.receive_bytes(timeout=5), b"\x20\x02\x00\x00"
            )
            shutdown = asyncio.create_task(self.hass.async_stop())
            self.assertEqual((await charger.receive(timeout=5)).type, WSMsgType.CLOSE)
            await shutdown
        with self.assertRaises(OSError):
            await self.get(self.http + "/local/devices")
        with self.assertRaises(OSError):
            await self.get(self.tls + "/iot1/time/second", ssl=False)

    async def test_conflicting_wss_port_rolls_back_http(self):
        with socket.socket() as blocker:
            blocker.bind(("0.0.0.0", self.mqtt_port))
            blocker.listen()
            entry = await self.configure()
            self.assertEqual(entry.state, ConfigEntryState.SETUP_RETRY)
            with self.assertRaises(OSError):
                await self.get(self.http + "/local/devices")
