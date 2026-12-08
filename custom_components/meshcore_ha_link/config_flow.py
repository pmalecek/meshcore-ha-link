"""Config flow, options flow and the "peer" subentry flow."""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import section
from homeassistant.helpers.selector import (
    BooleanSelector,
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .const import (
    ADVANCED_KEYS,
    ANY_ENTRY,
    CONF_ACK_TIMEOUT,
    CONF_ADVANCED,
    CONF_ALLOW_TEMPLATES,
    CONF_CONTROL_ALL,
    CONF_CONTROL_ENTITIES,
    CONF_EXTRA_SERVICES,
    CONF_MAX_CHARS,
    CONF_MESHCORE_ENTRY,
    CONF_NAME,
    CONF_PAIR,
    CONF_PAIR_STATUS,
    CONF_PEER_KEY,
    CONF_PRESET,
    CONF_READ_ALL,
    CONF_READ_ENTITIES,
    CONF_SHARED_SECRET,
    CONF_TEXT_COMMANDS,
    CONF_WAIT_FOR_ACK,
    DOMAIN,
    ENTRY_DEFAULTS,
    MESHCORE_DOMAIN,
    MESHCORE_MAX_TEXT,
    PAIR_PAIRED,
    PAIR_PENDING,
    PAIR_REJECTED,
    PEER_DEFAULTS,
    PRESET_CUSTOM,
    PRESET_EMERGENCY,
    PRESET_FULL,
    PRESET_READ_ONLY,
    PRESETS,
    SUBENTRY_PEER,
)
from .helpers import normalize_peer
from .pairing import new_pairing_data
from .peers import contact_label, discover_contacts

PAIRING_TEXT = {
    PAIR_PENDING: "⏳ čeká na schválení druhou stranou (Nastavení → Opravy na jejím HA)",
    PAIR_PAIRED: "✅ spárováno",
    PAIR_REJECTED: "❌ druhá strana párování odmítla (znovu: akce meshcore_ha_link.pair)",
    None: "nepárováno (ruční nastavení)",
}

# services offered first in the "extra services" picker
SUGGESTED_SERVICES = [
    "homeassistant.restart",
    "homeassistant.reload_all",
    "homeassistant.reload_core_config",
    "automation.trigger",
    "script.turn_on",
    "scene.turn_on",
    "notify.notify",
    "persistent_notification.create",
]


# --------------------------------------------------------------------------
# Main entry: MeshCore device + radio settings
# --------------------------------------------------------------------------


def _entry_schema(hass: HomeAssistant, values: dict[str, Any]) -> vol.Schema:
    entries = hass.config_entries.async_entries(MESHCORE_DOMAIN)
    options = [SelectOptionDict(value=ANY_ENTRY, label="(libovolný / jediný MeshCore companion)")]
    options += [SelectOptionDict(value=e.entry_id, label=e.title) for e in entries]
    current = values.get(CONF_MESHCORE_ENTRY, ANY_ENTRY)
    if current not in {o["value"] for o in options}:
        current = ANY_ENTRY
    return vol.Schema(
        {
            vol.Required(CONF_MESHCORE_ENTRY, default=current): SelectSelector(
                SelectSelectorConfig(options=options, mode=SelectSelectorMode.DROPDOWN)
            ),
            vol.Required(CONF_ADVANCED): section(
                vol.Schema(
                    {
                        vol.Required(CONF_WAIT_FOR_ACK, default=values[CONF_WAIT_FOR_ACK]): BooleanSelector(),
                        vol.Required(CONF_MAX_CHARS, default=values[CONF_MAX_CHARS]): NumberSelector(
                            NumberSelectorConfig(min=40, max=MESHCORE_MAX_TEXT, step=1, mode=NumberSelectorMode.BOX)
                        ),
                        vol.Required(CONF_ACK_TIMEOUT, default=values[CONF_ACK_TIMEOUT]): NumberSelector(
                            NumberSelectorConfig(
                                min=5, max=120, step=1, mode=NumberSelectorMode.BOX,
                                unit_of_measurement="s",
                            )
                        ),
                    }
                ),
                {"collapsed": True},
            ),
        }
    )


def _flatten_entry(user_input: dict[str, Any]) -> dict[str, Any]:
    adv = user_input.get(CONF_ADVANCED) or {}
    out = {**ENTRY_DEFAULTS, CONF_MESHCORE_ENTRY: user_input.get(CONF_MESHCORE_ENTRY, ANY_ENTRY)}
    for key in ADVANCED_KEYS:
        if key in adv:
            out[key] = adv[key]
    out[CONF_MAX_CHARS] = min(int(out[CONF_MAX_CHARS]), MESHCORE_MAX_TEXT)
    out[CONF_ACK_TIMEOUT] = int(out[CONF_ACK_TIMEOUT])
    out[CONF_WAIT_FOR_ACK] = bool(out[CONF_WAIT_FOR_ACK])
    return out


class MeshcoreHaLinkConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 2

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if self._async_current_entries():
            return self.async_abort(reason="single_instance_allowed")
        if not self.hass.config_entries.async_entries(MESHCORE_DOMAIN):
            return self.async_abort(reason="meshcore_missing")
        if user_input is not None:
            return self.async_create_entry(
                title="MeshCore HA Link", data={}, options=_flatten_entry(user_input)
            )
        return self.async_show_form(
            step_id="user", data_schema=_entry_schema(self.hass, dict(ENTRY_DEFAULTS))
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return MeshcoreHaLinkOptionsFlow()

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        return {SUBENTRY_PEER: PeerSubentryFlow}


class MeshcoreHaLinkOptionsFlow(OptionsFlow):
    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(title="", data=_flatten_entry(user_input))
        values = {**ENTRY_DEFAULTS, **self.config_entry.options}
        return self.async_show_form(step_id="init", data_schema=_entry_schema(self.hass, values))


# --------------------------------------------------------------------------
# Peer subentry: pick a contact, preset, permissions
# --------------------------------------------------------------------------


def _service_options(hass: HomeAssistant) -> list[str]:
    available = [
        f"{domain}.{service}"
        for domain, services in hass.services.async_services().items()
        for service in services
    ]
    suggested = [s for s in SUGGESTED_SERVICES if s in available]
    return suggested + sorted(s for s in available if s not in suggested)


def _permissions_schema(hass: HomeAssistant, d: dict[str, Any]) -> vol.Schema:
    services = _service_options(hass)
    # keep selected values even if the service is not (yet) registered
    services += [s for s in d[CONF_EXTRA_SERVICES] if s not in services]
    return vol.Schema(
        {
            vol.Required(CONF_NAME, default=d[CONF_NAME]): TextSelector(),
            vol.Required(CONF_READ_ALL, default=d[CONF_READ_ALL]): BooleanSelector(),
            vol.Optional(CONF_READ_ENTITIES, default=d[CONF_READ_ENTITIES]): EntitySelector(
                EntitySelectorConfig(multiple=True)
            ),
            vol.Optional(CONF_CONTROL_ENTITIES, default=d[CONF_CONTROL_ENTITIES]): EntitySelector(
                EntitySelectorConfig(multiple=True)
            ),
            vol.Optional(CONF_EXTRA_SERVICES, default=d[CONF_EXTRA_SERVICES]): SelectSelector(
                SelectSelectorConfig(
                    options=services,
                    multiple=True,
                    custom_value=True,
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Required(CONF_TEXT_COMMANDS, default=d[CONF_TEXT_COMMANDS]): BooleanSelector(),
            vol.Required(CONF_ADVANCED): section(
                vol.Schema(
                    {
                        vol.Required(CONF_CONTROL_ALL, default=d[CONF_CONTROL_ALL]): BooleanSelector(),
                        vol.Required(CONF_ALLOW_TEMPLATES, default=d[CONF_ALLOW_TEMPLATES]): BooleanSelector(),
                        vol.Optional(CONF_SHARED_SECRET, default=d[CONF_SHARED_SECRET]): TextSelector(
                            TextSelectorConfig(type=TextSelectorType.PASSWORD)
                        ),
                    }
                ),
                {"collapsed": not (d[CONF_CONTROL_ALL] or d[CONF_ALLOW_TEMPLATES] or d[CONF_SHARED_SECRET])},
            ),
        }
    )


def _apply_permissions(base: dict[str, Any], user_input: dict[str, Any]) -> dict[str, Any]:
    adv = user_input.get(CONF_ADVANCED) or {}
    data = dict(base)
    data[CONF_NAME] = str(user_input.get(CONF_NAME) or base.get(CONF_NAME) or base[CONF_PEER_KEY]).strip()
    data[CONF_READ_ALL] = bool(user_input.get(CONF_READ_ALL, False))
    data[CONF_READ_ENTITIES] = list(user_input.get(CONF_READ_ENTITIES) or [])
    data[CONF_CONTROL_ENTITIES] = list(user_input.get(CONF_CONTROL_ENTITIES) or [])
    data[CONF_EXTRA_SERVICES] = [s.strip() for s in user_input.get(CONF_EXTRA_SERVICES) or [] if s.strip()]
    data[CONF_TEXT_COMMANDS] = bool(user_input.get(CONF_TEXT_COMMANDS, True))
    data[CONF_CONTROL_ALL] = bool(adv.get(CONF_CONTROL_ALL, False))
    data[CONF_ALLOW_TEMPLATES] = bool(adv.get(CONF_ALLOW_TEMPLATES, False))
    data[CONF_SHARED_SECRET] = str(adv.get(CONF_SHARED_SECRET) or "")
    return data


class PeerSubentryFlow(ConfigSubentryFlow):
    """Add / edit one remote companion."""

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        entry = self._get_entry()
        existing = {sub.unique_id for sub in entry.subentries.values()}
        contacts = [c for c in discover_contacts(self.hass) if c["key"] not in existing]
        errors: dict[str, str] = {}

        if user_input is not None:
            key = normalize_peer(str(user_input.get(CONF_PEER_KEY, "")))
            if key is None:
                errors[CONF_PEER_KEY] = "invalid_peer"
            elif key in existing:
                return self.async_abort(reason="already_configured")
            else:
                contact = next((c for c in contacts if c["key"] == key), None)
                preset = user_input.get(CONF_PRESET, PRESET_READ_ONLY)
                self._data = {
                    **PEER_DEFAULTS,
                    **PRESETS.get(preset, {}),
                    CONF_PEER_KEY: key,
                    CONF_NAME: contact["name"] if contact else key,
                }
                if user_input.get(CONF_PAIR, True):
                    self._data.update(new_pairing_data())
                return await self.async_step_permissions()

        options = [SelectOptionDict(value=c["key"], label=contact_label(c)) for c in contacts]
        schema = vol.Schema(
            {
                vol.Required(CONF_PEER_KEY): SelectSelector(
                    SelectSelectorConfig(
                        options=options, custom_value=True, mode=SelectSelectorMode.DROPDOWN
                    )
                ),
                vol.Required(CONF_PRESET, default=PRESET_READ_ONLY): SelectSelector(
                    SelectSelectorConfig(
                        options=[PRESET_READ_ONLY, PRESET_EMERGENCY, PRESET_FULL, PRESET_CUSTOM],
                        mode=SelectSelectorMode.LIST,
                        translation_key=CONF_PRESET,
                    )
                ),
                vol.Required(CONF_PAIR, default=True): BooleanSelector(),
            }
        )
        return self.async_show_form(
            step_id="user",
            data_schema=schema,
            errors=errors,
            description_placeholders={"count": str(len(contacts))},
        )

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        sub = self._get_reconfigure_subentry()
        self._data = {**PEER_DEFAULTS, **sub.data}
        self._data.setdefault(CONF_PEER_KEY, sub.unique_id)
        self._data.setdefault(CONF_NAME, sub.title)
        return await self.async_step_permissions()

    async def async_step_permissions(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        if user_input is not None:
            data = _apply_permissions(self._data, user_input)
            if self.source == SOURCE_RECONFIGURE:
                return self.async_update_and_abort(
                    self._get_entry(),
                    self._get_reconfigure_subentry(),
                    title=data[CONF_NAME],
                    data=data,
                )
            return self.async_create_entry(
                title=data[CONF_NAME], data=data, unique_id=data[CONF_PEER_KEY]
            )
        return self.async_show_form(
            step_id="permissions",
            data_schema=_permissions_schema(self.hass, self._data),
            description_placeholders={
                "name": str(self._data.get(CONF_NAME, "")),
                "key": str(self._data.get(CONF_PEER_KEY, "")),
                "pairing": PAIRING_TEXT.get(self._data.get(CONF_PAIR_STATUS), PAIRING_TEXT[None]),
            },
        )
