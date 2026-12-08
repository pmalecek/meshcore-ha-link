"""MeshCore HA Link - compressed request/response link between Home Assistant
instances over MeshCore direct messages.

Sits on top of the meshcore-ha integration: listens to `meshcore_message`
events and sends DMs through the `meshcore.send_message` service.

Configuration: one config entry (MeshCore device + radio settings) and one
"peer" subentry per remote companion, each with its own permissions.
"""

from __future__ import annotations

import asyncio
import logging
from types import MappingProxyType
from typing import Any

import voluptuous as vol

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.core import (
    Event,
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import HomeAssistantError
import homeassistant.helpers.config_validation as cv

from .api import ApiHandler
from .commands import TextCommands
from .const import (
    ANY_ENTRY,
    CONF_ACK_TIMEOUT,
    CONF_ALLOW_TEMPLATES,
    CONF_EXTRA_SERVICES,
    CONF_MAX_CHARS,
    CONF_MESHCORE_ENTRY,
    CONF_NAME,
    CONF_PEER_KEY,
    CONF_READ_ALL,
    CONF_READ_PATTERNS,
    CONF_SHARED_SECRET,
    CONF_TEXT_COMMANDS,
    CONF_WAIT_FOR_ACK,
    DOMAIN,
    ENTRY_DEFAULTS,
    EVENT_LINK_MESSAGE,
    EVENT_MESHCORE_DELIVERY,
    EVENT_MESHCORE_MESSAGE,
    LEGACY_ALLOWED_PEERS,
    LEGACY_ALLOWED_SERVICES,
    MESHCORE_DOMAIN,
    MESHCORE_MAX_TEXT,
    PEER_DEFAULTS,
    SERVICE_REQUEST,
    SERVICE_PAIR,
    SERVICE_SEND,
    SERVICE_STATUS,
    SUBENTRY_PEER,
)
from .helpers import normalize_peer, parse_list, truncate_utf8
from .link import Link, RemoteError
from .pairing import Pairing
from .peers import Peer, note_sender, seen_senders
from .protocol import MARKER, LinkError, TransportConfig

_LOGGER = logging.getLogger(__name__)

type LinkConfigEntry = ConfigEntry[LinkRuntime]


class LinkRuntime:
    """Everything that lives while the config entry is loaded."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        opts = {**ENTRY_DEFAULTS, **entry.options}
        entry_id = opts[CONF_MESHCORE_ENTRY]
        self.meshcore_entry: str | None = None if entry_id in ("", ANY_ENTRY) else entry_id
        self.wait_for_ack = bool(opts[CONF_WAIT_FOR_ACK])
        self.max_chars = min(int(opts[CONF_MAX_CHARS]), MESHCORE_MAX_TEXT)
        self.ack_timeout = float(opts[CONF_ACK_TIMEOUT])

        self.peers: dict[str, Peer] = {}
        for sub in entry.subentries.values():
            if sub.subentry_type != SUBENTRY_PEER:
                continue
            peer = Peer.from_subentry(sub)
            if peer is not None:
                self.peers[peer.key] = peer

        self._ack_waiters: dict[tuple[str, str], list[asyncio.Future]] = {}
        self._unsubs: list = []
        self._notified: set[str] = hass.data.setdefault(DOMAIN, {}).setdefault("notified", set())
        self.api = ApiHandler(hass, self)
        self.commands = TextCommands(hass, self)
        self.pairing = Pairing(self)
        self.link = Link(
            self._send_text,
            self.api,
            self._on_message,
            TransportConfig(max_chars=self.max_chars),
            secret_for=self._secret_for,
            is_known=lambda key: key in self.peers,
            pair_handler=self.pairing.handle,
            on_unknown=self._notify_unknown,
        )

    # ------------------------------------------------------------- lifecycle

    def start(self) -> None:
        bus = self.hass.bus
        self._unsubs.append(bus.async_listen(EVENT_MESHCORE_MESSAGE, self._on_meshcore_message))
        self._unsubs.append(bus.async_listen(EVENT_MESHCORE_DELIVERY, self._on_delivery))
        if not self.peers:
            _LOGGER.info("No peers configured yet - add one with 'Add peer'")
        self.pairing.start()

    async def stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        for futs in self._ack_waiters.values():
            for fut in futs:
                if not fut.done():
                    fut.set_result(False)
        await self.link.close()

    def status(self) -> dict[str, Any]:
        return {
            **self.link.transport.active(),
            **self.link.transport.stats,
            "peers": {p.key: p.name for p in self.peers.values()},
        }

    def resolve_peer(self, value: str) -> Peer:
        """Find a peer by public key (prefix) or by its name."""
        key = normalize_peer(value)
        if key and key in self.peers:
            return self.peers[key]
        wanted = value.strip().casefold()
        for peer in self.peers.values():
            if peer.name.casefold() == wanted:
                return peer
        raise HomeAssistantError(
            f"Unknown peer '{value}'. Add it in the integration settings (Add peer)."
        )

    def _secret_for(self, key: str) -> bytes | None:
        peer = self.peers.get(key)
        return peer.secret if peer else None

    # ---------------------------------------------------------------- radio

    async def _send_text(self, peer: str, text: str) -> bool:
        """Send one DM via meshcore-ha. Returns True if the peer ACKed it."""
        fut: asyncio.Future | None = None
        key = (peer, text)
        if self.wait_for_ack:
            fut = self.hass.loop.create_future()
            self._ack_waiters.setdefault(key, []).append(fut)
        data: dict[str, Any] = {"pubkey_prefix": peer, "message": text}
        if self.meshcore_entry:
            data["entry_id"] = self.meshcore_entry
        try:
            for attempt in range(4):
                try:
                    await self.hass.services.async_call(
                        MESHCORE_DOMAIN, "send_message", data, blocking=True
                    )
                    break
                except Exception as err:  # noqa: BLE001 - traffic policy, radio busy ...
                    if attempt == 3:
                        raise
                    _LOGGER.debug("send_message failed (%s), retrying", err)
                    await asyncio.sleep(5 * (attempt + 1))
            if fut is None:
                return True
            try:
                async with asyncio.timeout(self.ack_timeout):
                    return await fut
            except TimeoutError:
                return False
        finally:
            if fut is not None:
                waiters = self._ack_waiters.get(key)
                if waiters and fut in waiters:
                    waiters.remove(fut)
                if not waiters:
                    self._ack_waiters.pop(key, None)

    async def send_plain(self, peer: str, text: str) -> None:
        await self.link.transport.send_text(peer, truncate_utf8(text, self.max_chars))

    @callback
    def _on_delivery(self, event: Event) -> None:
        d = event.data
        if d.get("message_type") != "direct" or d.get("progressive"):
            return
        key = ((d.get("pubkey_prefix") or "").lower(), d.get("message"))
        for fut in self._ack_waiters.get(key, []):
            if not fut.done():
                fut.set_result(bool(d.get("ack_received")))
                break

    @callback
    def _on_meshcore_message(self, event: Event) -> None:
        d = event.data
        if d.get("message_type") != "direct" or d.get("outgoing"):
            return
        if self.meshcore_entry and d.get("entry_id") not in (None, self.meshcore_entry):
            return
        text = d.get("message")
        key = normalize_peer(str(d.get("pubkey_prefix") or ""))
        if not isinstance(text, str) or not key:
            return
        note_sender(self.hass, key, d.get("sender_name"))
        is_frame = text.startswith(MARKER)
        is_cmd = text.startswith("!")
        if not (is_frame or is_cmd):
            return
        if is_frame:
            # unknown nodes go through too, but only pairing messages are accepted
            self.link.handle_text(key, text)
            return
        peer = self.peers.get(key)
        if peer is None:
            _LOGGER.debug("Ignoring text command from unknown node %s", key)
            return
        if peer.text_commands:
            self.hass.async_create_task(self.commands.handle(peer, text))

    def _notify_unknown(self, key: str) -> None:
        if key in self._notified:
            return
        self._notified.add(key)
        name = seen_senders(self.hass).get(key, {}).get("name")
        label = f"**{name}** (`{key}`)" if name else f"`{key}`"
        persistent_notification.async_create(
            self.hass,
            f"Uzel {label} posílá data přes MeshCore HA Link, ale není mezi peery, "
            "takže jsou ignorována.\n\n"
            f"Pokud ho chcete povolit, otevřete [MeshCore HA Link](/config/integrations/integration/{DOMAIN}) "
            "a klikněte na **Přidat peera** – uzel už bude v nabídce.",
            title="MeshCore HA Link: neznámý uzel",
            notification_id=f"{DOMAIN}_unknown_{key}",
        )

    async def _on_message(self, peer: str, data: Any) -> None:
        p = self.peers.get(peer)
        self.hass.bus.async_fire(
            EVENT_LINK_MESSAGE, {"peer": peer, "peer_name": p.name if p else None, "data": data}
        )


# --------------------------------------------------------------------------
# Services
# --------------------------------------------------------------------------

REQUEST_SCHEMA = vol.Schema(
    {
        vol.Required("peer"): cv.string,
        vol.Required("op"): cv.string,
        vol.Optional("args", default={}): dict,
        vol.Optional("timeout", default=300): vol.All(vol.Coerce(int), vol.Range(min=10, max=7200)),
    }
)
SEND_SCHEMA = vol.Schema(
    {
        vol.Required("peer"): cv.string,
        vol.Required("data"): object,
        vol.Optional("timeout", default=600): vol.All(vol.Coerce(int), vol.Range(min=10, max=7200)),
    }
)


def _runtime(hass: HomeAssistant) -> LinkRuntime:
    for entry in hass.config_entries.async_loaded_entries(DOMAIN):
        return entry.runtime_data
    raise HomeAssistantError("MeshCore HA Link is not loaded")


async def _svc_request(call: ServiceCall) -> ServiceResponse:
    rt = _runtime(call.hass)
    peer = rt.resolve_peer(call.data["peer"])
    try:
        result = await rt.link.request(
            peer.key, call.data["op"], call.data["args"], timeout=call.data["timeout"]
        )
    except RemoteError as err:
        raise HomeAssistantError(f"Remote error: {err}") from err
    except LinkError as err:
        raise HomeAssistantError(f"Link error: {err}") from err
    return {"peer": peer.key, "peer_name": peer.name, "op": call.data["op"], "result": result}


async def _svc_send(call: ServiceCall) -> None:
    rt = _runtime(call.hass)
    peer = rt.resolve_peer(call.data["peer"])
    try:
        async with asyncio.timeout(call.data["timeout"]):
            await rt.link.send_message(peer.key, call.data["data"])
    except TimeoutError as err:
        raise HomeAssistantError("Link error: timeout") from err
    except LinkError as err:
        raise HomeAssistantError(f"Link error: {err}") from err


async def _svc_status(call: ServiceCall) -> ServiceResponse:
    return _runtime(call.hass).status()


async def _svc_pair(call: ServiceCall) -> None:
    """(Re)start pairing with a peer: new secret, request sent after reload."""
    rt = _runtime(call.hass)
    peer = rt.resolve_peer(call.data["peer"])
    rt.pairing.restart_pairing(peer.key)


PAIR_SCHEMA = vol.Schema({vol.Required("peer"): cv.string})


# --------------------------------------------------------------------------
# Setup / unload / migration
# --------------------------------------------------------------------------


async def async_setup_entry(hass: HomeAssistant, entry: LinkConfigEntry) -> bool:
    runtime = LinkRuntime(hass, entry)
    runtime.start()
    entry.runtime_data = runtime

    if not hass.services.has_service(DOMAIN, SERVICE_REQUEST):
        hass.services.async_register(
            DOMAIN, SERVICE_REQUEST, _svc_request, REQUEST_SCHEMA,
            supports_response=SupportsResponse.ONLY,
        )
        hass.services.async_register(DOMAIN, SERVICE_SEND, _svc_send, SEND_SCHEMA)
        hass.services.async_register(
            DOMAIN, SERVICE_STATUS, _svc_status, vol.Schema({}),
            supports_response=SupportsResponse.ONLY,
        )
        hass.services.async_register(DOMAIN, SERVICE_PAIR, _svc_pair, PAIR_SCHEMA)

    # options or peers changed -> reload
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: LinkConfigEntry) -> bool:
    await entry.runtime_data.stop()
    if not [e for e in hass.config_entries.async_loaded_entries(DOMAIN) if e is not entry]:
        for svc in (SERVICE_REQUEST, SERVICE_SEND, SERVICE_STATUS, SERVICE_PAIR):
            hass.services.async_remove(DOMAIN, svc)
    return True


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """v1 (flat options, one permission set) -> v2 (peer subentries)."""
    if entry.version > 2:
        return False
    if entry.version == 1:
        old = dict(entry.options)
        new_options = {k: old.get(k, v) for k, v in ENTRY_DEFAULTS.items()}
        read_patterns = parse_list(old.get(CONF_READ_PATTERNS, "*"))
        peer_data_base = {
            **PEER_DEFAULTS,
            CONF_READ_ALL: "*" in read_patterns,
            CONF_READ_PATTERNS: [] if "*" in read_patterns else read_patterns,
            CONF_EXTRA_SERVICES: parse_list(old.get(LEGACY_ALLOWED_SERVICES, "")),
            CONF_ALLOW_TEMPLATES: bool(old.get(CONF_ALLOW_TEMPLATES, False)),
            CONF_TEXT_COMMANDS: bool(old.get(CONF_TEXT_COMMANDS, True)),
            CONF_SHARED_SECRET: str(old.get(CONF_SHARED_SECRET, "") or ""),
        }
        hass.config_entries.async_update_entry(entry, options=new_options, version=2)
        for raw in parse_list(old.get(LEGACY_ALLOWED_PEERS, "")):
            key = normalize_peer(raw)
            if key is None:
                continue
            hass.config_entries.async_add_subentry(
                entry,
                ConfigSubentry(
                    data=MappingProxyType({**peer_data_base, CONF_PEER_KEY: key, CONF_NAME: key}),
                    subentry_type=SUBENTRY_PEER,
                    title=key,
                    unique_id=key,
                ),
            )
        _LOGGER.info("Migrated MeshCore HA Link configuration to version 2 (peers)")
    return True
