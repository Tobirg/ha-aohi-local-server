"""Run the AOHI Local Server as a Home Assistant config entry."""

from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from cryptography import x509
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady

from .const import CONF_HTTP_PORT, CONF_MQTT_PORT, DOMAIN
from .local_server import AohiLocalServer, tls_context


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry[AohiLocalServer]
) -> bool:
    """Start listening even before a charger is paired."""
    lan_ip = entry.data[CONF_HOST]
    try:
        zone = await hass.async_add_executor_job(ZoneInfo, hass.config.time_zone)
        context = await hass.async_add_executor_job(
            tls_context, Path(hass.config.path(DOMAIN)), lan_ip
        )
        server = AohiLocalServer(
            lan_ip,
            entry.data[CONF_HTTP_PORT],
            entry.data[CONF_MQTT_PORT],
            hass.config.location_name or "Local",
            zone,
        )
        await server.start(context)
    except (OSError, ValueError, ZoneInfoNotFoundError, x509.ExtensionNotFound) as err:
        raise ConfigEntryNotReady(f"Could not start AOHI Local Server: {err}") from err

    async def async_stop(_event: Event) -> None:
        await server.stop()

    entry.runtime_data = server
    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, async_stop)
    )
    return True


async def async_unload_entry(
    hass: HomeAssistant, entry: ConfigEntry[AohiLocalServer]
) -> bool:
    """Close the listeners and their WebSockets before reloading the entry."""
    await entry.runtime_data.stop()
    return True
