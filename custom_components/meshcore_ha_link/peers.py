"""Peers: one config subentry per remote companion, each with own permissions."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import HomeAssistant

from .const import (
    CONF_ALLOW_TEMPLATES,
    CONF_CONTROL_ALL,
    CONF_CONTROL_ENTITIES,
    CONF_EXTRA_SERVICES,
    CONF_NAME,
    CONF_PAIR_ID,
    CONF_PAIR_STATUS,
    CONF_PEER_KEY,
    CONF_READ_ALL,
    CONF_READ_ENTITIES,
    CONF_READ_PATTERNS,
    CONF_SHARED_SECRET,
    CONF_TEXT_COMMANDS,
    DOMAIN,
    NODE_TYPES,
    PEER_DEFAULTS,
)
from .helpers import match_any, normalize_peer

# entity-level services a peer may use on entities it is allowed to control
HOMEASSISTANT_ENTITY_SERVICES = {"turn_on", "turn_off", "toggle", "update_entity"}


@dataclass
class Peer:
    key: str
    name: str
    subentry_id: str | None = None
    read_all: bool = False
    read_entities: set[str] = field(default_factory=set)
    read_patterns: list[str] = field(default_factory=list)
    control_all: bool = False
    control_entities: set[str] = field(default_factory=set)
    extra_services: list[str] = field(default_factory=list)
    allow_templates: bool = False
    text_commands: bool = True
    secret: bytes | None = None
    pair_status: str | None = None
    pair_id: str | None = None

    @classmethod
    def from_subentry(cls, sub: ConfigSubentry) -> Peer | None:
        d = {**PEER_DEFAULTS, **sub.data}
        key = normalize_peer(str(d.get(CONF_PEER_KEY) or sub.unique_id or ""))
        if key is None:
            return None
        secret = str(d.get(CONF_SHARED_SECRET) or "")
        return cls(
            key=key,
            name=str(d.get(CONF_NAME) or sub.title or key),
            subentry_id=sub.subentry_id,
            read_all=bool(d[CONF_READ_ALL]),
            read_entities=set(d[CONF_READ_ENTITIES] or []),
            read_patterns=list(d[CONF_READ_PATTERNS] or []),
            control_all=bool(d[CONF_CONTROL_ALL]),
            control_entities=set(d[CONF_CONTROL_ENTITIES] or []),
            extra_services=list(d[CONF_EXTRA_SERVICES] or []),
            allow_templates=bool(d[CONF_ALLOW_TEMPLATES]),
            text_commands=bool(d[CONF_TEXT_COMMANDS]),
            secret=secret.encode() if secret else None,
            pair_status=d.get(CONF_PAIR_STATUS),
            pair_id=d.get(CONF_PAIR_ID),
        )

    # ------------------------------------------------------------ permissions

    def can_read(self, entity_id: str) -> bool:
        return (
            self.read_all
            or entity_id in self.read_entities
            or entity_id in self.control_entities
            or match_any(entity_id, self.read_patterns)
        )

    def can_call(
        self,
        domain: str,
        service: str,
        entity_ids: list[str] | None = None,
        other_targets: bool = False,
    ) -> bool:
        """May this peer call domain.service on the given targets?

        - control_all: anything
        - extra_services (patterns): that service with any target
        - control_entities: services of the entity's own domain (or
          homeassistant.turn_on/off/toggle) targeting only those entities
        """
        if self.control_all:
            return True
        if match_any(f"{domain}.{service}", self.extra_services):
            return True
        if not entity_ids or other_targets or not self.control_entities:
            return False
        if not all(e in self.control_entities for e in entity_ids):
            return False
        if domain == "homeassistant":
            return service in HOMEASSISTANT_ENTITY_SERVICES
        return all(e.split(".", 1)[0] == domain for e in entity_ids)

    def summary(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "key": self.key,
            "read_all": self.read_all,
            "read_entities": sorted(self.read_entities),
            "control_all": self.control_all,
            "control_entities": sorted(self.control_entities),
            "extra_services": self.extra_services,
            "templates": self.allow_templates,
            "text_commands": self.text_commands,
            "signed": self.secret is not None,
            "pairing": self.pair_status,
        }


# --------------------------------------------------------------------------
# Discovery of candidate peers (for the config flow)
# --------------------------------------------------------------------------


def seen_senders(hass: HomeAssistant) -> dict[str, dict[str, Any]]:
    """DM senders noticed by the running integration: pk12 -> {name, ts}."""
    return hass.data.setdefault(DOMAIN, {}).setdefault("seen", {})


def note_sender(hass: HomeAssistant, key: str, name: str | None) -> None:
    seen_senders(hass)[key] = {"name": name or "", "ts": time.time()}


def discover_contacts(hass: HomeAssistant) -> list[dict[str, Any]]:
    """MeshCore contacts from meshcore-ha contact entities + recent DM senders."""
    found: dict[str, dict[str, Any]] = {}
    for state in hass.states.async_all("binary_sensor"):
        if not (state.entity_id.startswith("binary_sensor.meshcore_") and state.entity_id.endswith("_contact")):
            continue
        attrs = state.attributes
        key = normalize_peer(str(attrs.get("pubkey_prefix") or attrs.get("public_key") or ""))
        if key is None:
            continue
        node_type = attrs.get("type")
        hops = attrs.get("out_path_len")
        found[key] = {
            "key": key,
            "name": str(attrs.get("adv_name") or attrs.get("friendly_name") or key),
            "type": node_type,
            "type_str": NODE_TYPES.get(node_type, str(attrs.get("node_type_str") or "?")),
            "hops": hops if isinstance(hops, int) else None,
            "source": "contact",
        }
    for key, info in seen_senders(hass).items():
        if key not in found:
            found[key] = {
                "key": key,
                "name": info.get("name") or key,
                "type": 1,
                "type_str": "psal DM",
                "hops": None,
                "source": "seen",
            }
    # clients (companions) first, then by name
    return sorted(found.values(), key=lambda c: (c["type"] != 1, c["name"].lower()))


def contact_label(c: dict[str, Any]) -> str:
    hops = ""
    if c["hops"] is not None:
        hops = " · přímo" if c["hops"] == 0 else (" · bez cesty" if c["hops"] < 0 else f" · {c['hops']} hop")
    return f"{c['name']} · {c['key']} · {c['type_str']}{hops}"
