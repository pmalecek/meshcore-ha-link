"""One-click pairing of two Home Assistants.

A (initiator)                                   B (responder)
-------------                                   -------------
"Add peer" with pairing on:
  random secret + pairing id, peer = pending
  --- pair/req {pid, secret, name} ----------->  repair issue "A wants to pair"
                                                 user clicks Fix -> Approve
  <-- pair/ack {pid, proof=HMAC(secret,pid)} ---  sends ack, then creates peer A
  verifies proof, peer = paired                   with the same secret
  (or pair/reject -> peer = rejected)

Pairing messages are unsigned and carried with the "pairing" transport flag,
which is the only thing accepted from nodes that are not configured peers.
The secret itself is protected by MeshCore's end-to-end DM encryption.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import secrets
import time
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigSubentry
from homeassistant.helpers import issue_registry as ir

from .const import (
    CONF_NAME,
    CONF_PAIR_ID,
    CONF_PAIR_STATUS,
    CONF_PEER_KEY,
    CONF_SHARED_SECRET,
    DOMAIN,
    ISSUE_PAIR_PREFIX,
    MAX_PENDING_PAIR_REQUESTS,
    PAIR_PAIRED,
    PAIR_PENDING,
    PAIR_REJECTED,
    PAIR_RESEND_S,
    PEER_DEFAULTS,
    PRESETS,
    SUBENTRY_PEER,
)
from .peers import seen_senders
from .protocol import LinkError

if TYPE_CHECKING:
    from . import LinkRuntime

_LOGGER = logging.getLogger(__name__)
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_PID = re.compile(r"^[0-9a-f]{8,32}$")


def new_pairing_data() -> dict[str, Any]:
    """Fresh secret + pairing id for a peer that should be paired."""
    return {
        CONF_SHARED_SECRET: secrets.token_hex(32),
        CONF_PAIR_ID: secrets.token_hex(8),
        CONF_PAIR_STATUS: PAIR_PENDING,
    }


def make_proof(secret: str | bytes, pid: str) -> str:
    key = secret if isinstance(secret, bytes) else secret.encode()
    return hmac.new(key, f"ack:{pid}".encode(), hashlib.sha256).hexdigest()[:32]


def pair_requests(hass) -> dict[str, dict[str, Any]]:
    return hass.data.setdefault(DOMAIN, {}).setdefault("pair_requests", {})


def _sent_log(hass) -> dict[str, float]:
    return hass.data.setdefault(DOMAIN, {}).setdefault("pair_sent", {})


class Pairing:
    """Pairing logic bound to one loaded runtime."""

    def __init__(self, runtime: LinkRuntime) -> None:
        self.rt = runtime
        self.hass = runtime.hass

    # ------------------------------------------------------------ initiator

    def start(self) -> None:
        """Send requests for peers waiting for pairing (once per pid / 10 min)."""
        log = _sent_log(self.hass)
        now = time.time()
        for peer in self.rt.peers.values():
            if peer.pair_status != PAIR_PENDING or not peer.pair_id:
                continue
            if now - log.get(peer.pair_id, 0) < PAIR_RESEND_S:
                continue
            log[peer.pair_id] = now
            self.hass.async_create_background_task(
                self.send_request(peer.key), f"{DOMAIN}_pair_{peer.key}"
            )

    async def send_request(self, key: str) -> None:
        peer = self.rt.peers.get(key)
        if peer is None or peer.secret is None or not peer.pair_id:
            return
        _LOGGER.info("Sending pairing request to %s (%s)", peer.name, key)
        try:
            await self.rt.link.send_pair(
                key,
                stage="req",
                pid=peer.pair_id,
                secret=peer.secret.decode(),
                name=self.hass.config.location_name,
            )
        except LinkError as err:
            _LOGGER.warning("Pairing request to %s failed: %s", key, err)
            self._notify(
                f"pair_{key}",
                "MeshCore HA Link: párování neodesláno",
                f"Žádost o spárování s **{peer.name}** (`{key}`) se nepodařilo doručit ({err}).\n\n"
                "Zkuste to znovu akcí `meshcore_ha_link.pair` nebo později "
                "(žádost se znovu odešle i po restartu HA).",
            )

    def restart_pairing(self, key: str) -> None:
        """New secret + pid for an existing peer; reload then sends the request."""
        peer = self.rt.peers[key]
        entry = self.rt.entry
        sub = entry.subentries[peer.subentry_id]
        self.hass.config_entries.async_update_subentry(
            entry, sub, data={**sub.data, **new_pairing_data()}
        )

    def _on_ack(self, key: str, env: dict) -> None:
        peer = self.rt.peers.get(key)
        pid = env.get("pid")
        if peer is None or peer.pair_status != PAIR_PENDING or pid != peer.pair_id:
            _LOGGER.debug("Unexpected pairing ack from %s", key)
            return
        if peer.secret is None or not hmac.compare_digest(
            str(env.get("proof", "")), make_proof(peer.secret, pid)
        ):
            _LOGGER.warning("Pairing ack from %s has an invalid proof", key)
            return
        entry = self.rt.entry
        sub = entry.subentries[peer.subentry_id]
        remote_name = str(env.get("name") or "")[:60]
        title = sub.title
        data = {**sub.data, CONF_PAIR_STATUS: PAIR_PAIRED, CONF_PAIR_ID: None}
        if remote_name and sub.title == key:
            title = remote_name
            data[CONF_NAME] = remote_name
        self._notify(
            f"pair_{key}",
            "MeshCore HA Link: spárováno",
            f"**{title}** (`{key}`) přijal spárování. Komunikace je teď podepsaná sdíleným tajemstvím.",
        )
        self.hass.config_entries.async_update_subentry(entry, sub, data=data, title=title)

    def _on_reject(self, key: str, env: dict) -> None:
        peer = self.rt.peers.get(key)
        if peer is None or peer.pair_status != PAIR_PENDING or env.get("pid") != peer.pair_id:
            return
        entry = self.rt.entry
        sub = entry.subentries[peer.subentry_id]
        self._notify(
            f"pair_{key}",
            "MeshCore HA Link: spárování odmítnuto",
            f"**{peer.name}** (`{key}`) žádost o spárování odmítl.",
        )
        self.hass.config_entries.async_update_subentry(
            entry, sub, data={**sub.data, CONF_PAIR_STATUS: PAIR_REJECTED}
        )

    # ------------------------------------------------------------ responder

    async def handle(self, key: str, env: dict) -> None:
        stage = env.get("stage")
        if stage == "req":
            self._on_request(key, env)
        elif stage == "ack":
            self._on_ack(key, env)
        elif stage == "reject":
            self._on_reject(key, env)

    def _on_request(self, key: str, env: dict) -> None:
        pid = str(env.get("pid", ""))
        secret = str(env.get("secret", ""))
        if not _PID.match(pid) or not _HEX64.match(secret):
            _LOGGER.warning("Malformed pairing request from %s", key)
            return
        requests = pair_requests(self.hass)
        if key not in requests and len(requests) >= MAX_PENDING_PAIR_REQUESTS:
            _LOGGER.warning("Too many pending pairing requests, ignoring %s", key)
            return
        sender = seen_senders(self.hass).get(key, {}).get("name") or None
        name = str(env.get("name") or sender or key)[:60]
        requests[key] = {"pid": pid, "secret": secret, "name": name, "sender": sender, "ts": time.time()}
        existing = self.rt.peers.get(key)
        _LOGGER.info("Pairing request from %s (%s)", name, key)
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            f"{ISSUE_PAIR_PREFIX}{key}",
            is_fixable=True,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="pair_request_existing" if existing else "pair_request",
            translation_placeholders={"name": name, "key": key, "node": sender or "?"},
            data={"peer": key},
        )

    async def approve(self, key: str, name: str, preset: str) -> None:
        req = pair_requests(self.hass).pop(key, None)
        if req is None:
            return
        try:
            await self.rt.link.send_pair(
                key,
                stage="ack",
                pid=req["pid"],
                proof=make_proof(req["secret"], req["pid"]),
                name=self.hass.config.location_name,
            )
        except LinkError as err:
            _LOGGER.warning("Pairing confirmation to %s failed: %s", key, err)
            pair_requests(self.hass)[key] = req
            self._notify(
                f"pair_{key}",
                "MeshCore HA Link: potvrzení párování nedoručeno",
                f"Potvrzení pro **{req['name']}** (`{key}`) se nepodařilo doručit ({err}). "
                "Zkuste ho schválit znovu v **Nastavení → Opravy**.",
            )
            self._recreate_issue(key, req)
            return

        entry = self.rt.entry
        pairing_data = {
            CONF_SHARED_SECRET: req["secret"],
            CONF_PAIR_STATUS: PAIR_PAIRED,
            CONF_PAIR_ID: None,
        }
        sub = next(
            (s for s in entry.subentries.values() if s.subentry_type == SUBENTRY_PEER and s.unique_id == key),
            None,
        )
        self._notify(
            f"pair_{key}",
            "MeshCore HA Link: spárováno",
            f"**{name}** (`{key}`) je spárovaný. Oprávnění upravíte u peera přes ⋮ → Upravit oprávnění.",
        )
        if sub is not None:
            self.hass.config_entries.async_update_subentry(
                entry, sub, data={**sub.data, **pairing_data}
            )
            return
        data = {
            **PEER_DEFAULTS,
            **PRESETS.get(preset, {}),
            CONF_PEER_KEY: key,
            CONF_NAME: name,
            **pairing_data,
        }
        self.hass.config_entries.async_add_subentry(
            entry,
            ConfigSubentry(
                data=MappingProxyType(data),
                subentry_type=SUBENTRY_PEER,
                title=name,
                unique_id=key,
            ),
        )

    async def reject(self, key: str) -> None:
        req = pair_requests(self.hass).pop(key, None)
        if req is None:
            return
        try:
            await self.rt.link.send_pair(key, stage="reject", pid=req["pid"])
        except LinkError as err:
            _LOGGER.info("Pairing reject to %s not delivered: %s", key, err)

    def _recreate_issue(self, key: str, req: dict) -> None:
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            f"{ISSUE_PAIR_PREFIX}{key}",
            is_fixable=True,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="pair_request_existing" if key in self.rt.peers else "pair_request",
            translation_placeholders={"name": req["name"], "key": key, "node": req.get("sender") or "?"},
            data={"peer": key},
        )

    def _notify(self, nid: str, title: str, message: str) -> None:
        persistent_notification.async_create(
            self.hass, message, title=title, notification_id=f"{DOMAIN}_{nid}"
        )
