"""Plain-text emergency commands ("!status", "!on switch.router" ...).

Usable from the normal MeshCore phone app. Same per-peer permissions as
the compressed protocol.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant

from .helpers import check_internet
from .peers import Peer

if TYPE_CHECKING:
    from . import LinkRuntime

_LOGGER = logging.getLogger(__name__)

HELP = "!ping !status !state <entita> !on|!off|!toggle <entita> !call <domena.sluzba> [entita] !restart"


class TextCommands:
    def __init__(self, hass: HomeAssistant, runtime: LinkRuntime) -> None:
        self.hass = hass
        self.rt = runtime

    async def handle(self, peer: Peer, text: str) -> None:
        parts = text[1:].strip().split()
        cmd = parts[0].lower() if parts else "help"
        args = parts[1:]
        _LOGGER.info("Text command from %s (%s): %s", peer.name, peer.key, text)
        try:
            reply = await self._dispatch(peer, cmd, args)
        except Exception as err:  # noqa: BLE001
            reply = f"ERR {err}"
        await self.rt.send_plain(peer.key, reply)

    async def _dispatch(self, peer: Peer, cmd: str, args: list[str]) -> str:
        api = self.rt.api
        if cmd in ("help", "?"):
            return HELP
        if cmd == "ping":
            return "pong"
        if cmd == "status":
            inet = await check_internet()
            st = self.rt.status()
            return (
                f"HA {self.hass.state.value} | net {'OK' if inet else 'DOWN'} | "
                f"entit {len(self.hass.states.async_entity_ids())} | "
                f"link out {st['outgoing']} in {st['incoming']}"
            )
        if cmd == "state":
            if not args:
                return "pouziti: !state <entita>"
            res = await api.op_get_state(peer, {"entity_id": args[0], "attrs": True})
            unit = res.get("attributes", {}).get("unit_of_measurement", "")
            return f"{res['entity_id']} = {res['state']} {unit}".strip()
        if cmd in ("on", "off", "toggle"):
            if not args:
                return f"pouziti: !{cmd} <entita>"
            entity_id = args[0]
            domain = entity_id.split(".", 1)[0]
            service = {"on": "turn_on", "off": "turn_off", "toggle": "toggle"}[cmd]
            if not self.hass.services.has_service(domain, service):
                domain = "homeassistant"
            await api.op_call_service(
                peer, {"domain": domain, "service": service, "target": {"entity_id": entity_id}}
            )
            await asyncio.sleep(1.5)
            state = self.hass.states.get(entity_id)
            return f"{entity_id} -> {state.state if state else '?'}"
        if cmd == "call":
            if not args or "." not in args[0]:
                return "pouziti: !call <domena.sluzba> [entita]"
            domain, service = args[0].split(".", 1)
            target = {"entity_id": args[1]} if len(args) > 1 else None
            await api.op_call_service(peer, {"domain": domain, "service": service, "target": target})
            return f"OK {domain}.{service}"
        if cmd == "restart":
            if not peer.can_call("homeassistant", "restart"):
                raise PermissionError("homeassistant.restart is not allowed")
            # give the reply time to leave the radio before HA stops
            self.hass.async_create_task(self._delayed_restart())
            return "HA se restartuje za 20 s"
        return f"neznamy prikaz '{cmd}'. {HELP}"

    async def _delayed_restart(self) -> None:
        await asyncio.sleep(20)
        await self.hass.services.async_call("homeassistant", "restart", {}, blocking=False)
