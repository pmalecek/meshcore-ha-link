"""Request handler: what a remote peer may do on this Home Assistant.

Every request is checked against the permissions of the peer that sent it.
"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any

from homeassistant.const import __version__ as HA_VERSION
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers.template import Template

from .helpers import check_internet, match_any
from .peers import Peer

if TYPE_CHECKING:
    from . import LinkRuntime

DELAYED_SERVICES = {
    ("homeassistant", "restart"),
    ("homeassistant", "stop"),
    ("hassio", "host_reboot"),
    ("hassio", "host_shutdown"),
}
DELAY_S = 45
OTHER_TARGET_KEYS = ("device_id", "area_id", "floor_id", "label_id")


def state_to_dict(state: State, attrs: bool = True) -> dict[str, Any]:
    data: dict[str, Any] = {
        "entity_id": state.entity_id,
        "state": state.state,
        "last_changed": state.last_changed.isoformat(),
    }
    if attrs:
        data["attributes"] = dict(state.attributes)
    return data


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [v.strip() for v in value.split(",") if v.strip()]
    return [str(v) for v in value]


def collect_targets(data: dict, target: dict | None) -> tuple[list[str], bool]:
    """Entity ids targeted by a service call + whether other targets are used."""
    entity_ids = _as_list(data.get("entity_id"))
    other = any(data.get(k) for k in OTHER_TARGET_KEYS)
    if target:
        entity_ids += _as_list(target.get("entity_id"))
        other = other or any(target.get(k) for k in OTHER_TARGET_KEYS)
    return entity_ids, other


class ApiHandler:
    """Executes requests coming from configured peers."""

    def __init__(self, hass: HomeAssistant, runtime: LinkRuntime) -> None:
        self.hass = hass
        self.rt = runtime
        self._ops = {
            "ping": self.op_ping,
            "info": self.op_info,
            "get_state": self.op_get_state,
            "get_states": self.op_get_states,
            "call_service": self.op_call_service,
            "render_template": self.op_render_template,
            "list_services": self.op_list_services,
            "ops": self.op_ops,
        }

    async def __call__(self, peer_key: str, op: str, args: dict) -> Any:
        peer = self.rt.peers.get(peer_key)
        if peer is None:
            raise PermissionError("unknown peer")
        func = self._ops.get(op)
        if func is None:
            raise ValueError(f"unknown op '{op}', available: {', '.join(self._ops)}")
        return await func(peer, args)

    # -------------------------------------------------------------------- ops

    async def op_ping(self, peer: Peer, args: dict) -> dict:
        return {"pong": True, "ts": time.time()}

    async def op_ops(self, peer: Peer, args: dict) -> list[str]:
        return list(self._ops)

    async def op_info(self, peer: Peer, args: dict) -> dict:
        return {
            "ha_version": HA_VERSION,
            "location": self.hass.config.location_name,
            "time": time.time(),
            "internet": await check_internet(),
            "entities": len(self.hass.states.async_entity_ids()),
            "link": self.rt.status(),
            "your_permissions": peer.summary(),
        }

    async def op_get_state(self, peer: Peer, args: dict) -> dict:
        entity_id = str(args.get("entity_id", ""))
        if not peer.can_read(entity_id):
            raise PermissionError(f"reading {entity_id} is not allowed")
        state = self.hass.states.get(entity_id)
        if state is None:
            raise KeyError(f"{entity_id} not found")
        return state_to_dict(state, bool(args.get("attrs", True)))

    async def op_get_states(self, peer: Peer, args: dict) -> Any:
        """args: pattern (glob, default *), attrs (bool, default False).

        Without attributes returns compact {entity_id: state}.
        """
        pattern = str(args.get("pattern", "*"))
        attrs = bool(args.get("attrs", False))
        states = [
            s
            for s in self.hass.states.async_all()
            if match_any(s.entity_id, [pattern]) and peer.can_read(s.entity_id)
        ]
        if attrs:
            return [state_to_dict(s, True) for s in states]
        return {s.entity_id: s.state for s in states}

    async def op_call_service(self, peer: Peer, args: dict) -> Any:
        domain = str(args.get("domain", ""))
        service = str(args.get("service", ""))
        if "." in domain and not service:
            domain, service = domain.split(".", 1)
        data = dict(args.get("data") or {})
        target = args.get("target") or None
        entity_ids, other = collect_targets(data, target)
        if not peer.can_call(domain, service, entity_ids, other):
            raise PermissionError(f"service {domain}.{service} is not allowed for these targets")
        if not self.hass.services.has_service(domain, service):
            raise KeyError(f"service {domain}.{service} does not exist")
        if (domain, service) in DELAYED_SERVICES:
            # answer first, HA would not live long enough to send the response
            self.hass.async_create_task(self._delayed_call(domain, service, data))
            return {"scheduled_in_s": DELAY_S}
        want_response = bool(args.get("return_response", False))
        result = await self.hass.services.async_call(
            domain,
            service,
            data,
            blocking=True,
            target=target,
            return_response=want_response,
        )
        return result if want_response else {"done": True}

    async def _delayed_call(self, domain: str, service: str, data: dict) -> None:
        await asyncio.sleep(DELAY_S)
        await self.hass.services.async_call(domain, service, data, blocking=False)

    async def op_render_template(self, peer: Peer, args: dict) -> str:
        if not peer.allow_templates:
            raise PermissionError("templates are disabled for this peer")
        tpl = Template(str(args.get("template", "")), self.hass)
        return str(tpl.async_render(parse_result=False))

    async def op_list_services(self, peer: Peer, args: dict) -> dict:
        """What this peer is allowed to call."""
        if peer.control_all:
            return {"control_all": True}
        services: dict[str, list[str]] = {}
        for domain, items in self.hass.services.async_services().items():
            allowed = [s for s in items if match_any(f"{domain}.{s}", peer.extra_services)]
            if allowed:
                services[domain] = sorted(allowed)
        return {"services": services, "control_entities": sorted(peer.control_entities)}
