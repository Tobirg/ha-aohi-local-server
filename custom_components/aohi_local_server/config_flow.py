"""Configure the two AOHI listeners from Home Assistant."""

from ipaddress import IPv4Address
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.const import CONF_HOST

from .const import (
    CONF_HTTP_PORT,
    CONF_MQTT_PORT,
    DEFAULT_HTTP_PORT,
    DEFAULT_MQTT_PORT,
    DOMAIN,
)

PORT = vol.All(vol.Coerce(int), vol.Range(min=1, max=65535))
CONFIG_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_HOST): str,
        vol.Required(CONF_HTTP_PORT, default=DEFAULT_HTTP_PORT): PORT,
        vol.Required(CONF_MQTT_PORT, default=DEFAULT_MQTT_PORT): PORT,
    }
)


class AohiLocalServerFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Set up or reconfigure the single local server."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        return self._show_settings("user", user_input)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        return self._show_settings("reconfigure", user_input)

    def _show_settings(
        self, step: str, user_input: dict[str, Any] | None
    ) -> config_entries.ConfigFlowResult:
        entry = self._get_reconfigure_entry() if step == "reconfigure" else None
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                ip = IPv4Address(user_input[CONF_HOST].strip())
                if (
                    ip.is_loopback
                    or ip.is_multicast
                    or ip.is_unspecified
                    or ip.is_link_local
                    or ip.is_reserved
                ):
                    raise ValueError
            except ValueError:
                errors[CONF_HOST] = "invalid_lan_ip"
            if user_input[CONF_HTTP_PORT] == user_input[CONF_MQTT_PORT]:
                errors[CONF_MQTT_PORT] = "ports_must_differ"

            if not errors:
                data = {**user_input, CONF_HOST: str(ip)}
                if entry is not None:
                    return self.async_update_reload_and_abort(entry, data_updates=data)
                return self.async_create_entry(title="AOHI Local Server", data=data)

        return self.async_show_form(
            step_id=step,
            data_schema=self.add_suggested_values_to_schema(
                CONFIG_SCHEMA, user_input or (entry.data if entry else {})
            ),
            errors=errors,
        )
