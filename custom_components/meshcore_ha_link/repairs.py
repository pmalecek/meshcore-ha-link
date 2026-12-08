"""Repairs: approve or reject an incoming pairing request with one click."""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.components.repairs import RepairsFlow
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
)

from .const import (
    CONF_NAME,
    CONF_PRESET,
    DOMAIN,
    PRESET_CUSTOM,
    PRESET_EMERGENCY,
    PRESET_FULL,
    PRESET_READ_ONLY,
)
from .pairing import pair_requests


class PairRequestFlow(RepairsFlow):
    """Approve / reject a pairing request from a remote Home Assistant."""

    def __init__(self, peer: str) -> None:
        self.peer = peer

    def _runtime(self):
        for entry in self.hass.config_entries.async_loaded_entries(DOMAIN):
            return entry.runtime_data
        return None

    def _placeholders(self, req: dict[str, Any]) -> dict[str, str]:
        return {"name": req["name"], "key": self.peer, "node": req.get("sender") or "?"}

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        req = pair_requests(self.hass).get(self.peer)
        if req is None or self._runtime() is None:
            return self.async_abort(reason="request_expired")
        return self.async_show_menu(
            step_id="init",
            menu_options=["approve", "reject"],
            description_placeholders=self._placeholders(req),
        )

    async def async_step_approve(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        req = pair_requests(self.hass).get(self.peer)
        rt = self._runtime()
        if req is None or rt is None:
            return self.async_abort(reason="request_expired")
        existing = rt.peers.get(self.peer)
        if user_input is not None:
            name = existing.name if existing else str(user_input.get(CONF_NAME) or req["name"]).strip()
            preset = user_input.get(CONF_PRESET, PRESET_READ_ONLY)
            self.hass.async_create_background_task(
                rt.pairing.approve(self.peer, name, preset), f"{DOMAIN}_approve_{self.peer}"
            )
            return self.async_create_entry(data={})
        if existing:
            schema = vol.Schema({})
        else:
            schema = vol.Schema(
                {
                    vol.Required(CONF_NAME, default=req["name"]): TextSelector(),
                    vol.Required(CONF_PRESET, default=PRESET_READ_ONLY): SelectSelector(
                        SelectSelectorConfig(
                            options=[PRESET_READ_ONLY, PRESET_EMERGENCY, PRESET_FULL, PRESET_CUSTOM],
                            mode=SelectSelectorMode.LIST,
                            translation_key=CONF_PRESET,
                        )
                    ),
                }
            )
        return self.async_show_form(
            step_id="approve_existing" if existing else "approve",
            data_schema=schema,
            description_placeholders=self._placeholders(req),
        )

    async def async_step_approve_existing(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        return await self.async_step_approve(user_input)

    async def async_step_reject(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        rt = self._runtime()
        if rt is not None and self.peer in pair_requests(self.hass):
            self.hass.async_create_background_task(
                rt.pairing.reject(self.peer), f"{DOMAIN}_reject_{self.peer}"
            )
        return self.async_create_entry(data={})


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict[str, Any] | None
) -> RepairsFlow:
    return PairRequestFlow(str((data or {}).get("peer", "")))
