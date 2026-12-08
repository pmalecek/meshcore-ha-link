"""Integration tests against a real Home Assistant core (pytest-homeassistant-custom-component).

Home Assistant with meshcore_ha_link  <-- fake meshcore radio -->  standalone Link ("remote HA")

Run:  pip install pytest-homeassistant-custom-component
      pytest
"""

from __future__ import annotations

import asyncio
import pathlib
import sys
import types

import pytest

from homeassistant.config_entries import ConfigSubentryData
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.setup import async_setup_component

ROOT = pathlib.Path(__file__).resolve().parents[1]
PKG_DIR = ROOT / "custom_components" / "meshcore_ha_link"
pkg = types.ModuleType("mhl_remote")
pkg.__path__ = [str(PKG_DIR)]
sys.modules["mhl_remote"] = pkg
from mhl_remote.link import Link, RemoteError  # noqa: E402
from mhl_remote.protocol import TransportConfig  # noqa: E402

from pytest_homeassistant_custom_component.common import MockConfigEntry  # noqa: E402

DOMAIN = "meshcore_ha_link"
LOCAL = "aaaaaaaaaaaa"   # this HA's companion
REMOTE = "bbbbbbbbbbbb"  # remote companion
FAST = dict(status_timeout=3.0, rx_idle=0.5, inter_frame_delay=0.0)

ENTRY_OPTIONS = {"meshcore_entry": "any", "wait_for_ack": True, "max_chars": 140, "ack_timeout": 5}
PEER_DATA = {
    "peer_key": REMOTE,
    "name": "Chata",
    "read_all": True,
    "read_entities": [],
    "control_entities": ["input_boolean.router"],
    "extra_services": [],
    "control_all": False,
    "allow_templates": False,
    "text_commands": True,
    "shared_secret": "",
}


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


def _meshcore_entry(hass: HomeAssistant) -> None:
    MockConfigEntry(domain="meshcore", title="MeshCore Dílna").add_to_hass(hass)


def _contact(hass: HomeAssistant, key: str, name: str, node_type: int = 1) -> None:
    hass.states.async_set(
        f"binary_sensor.meshcore_{name.lower()}_{key}_contact",
        "on",
        {"pubkey_prefix": key, "public_key": key + "0" * 52, "adv_name": name,
         "type": node_type, "out_path_len": 0},
    )


async def _setup(hass: HomeAssistant, **peer_overrides):
    plain: list[str] = []
    remote_msgs: list = []

    async def remote_handler(peer, op, args):
        return {"remote": True, "op": op, "args": args}

    async def remote_on_msg(peer, data):
        remote_msgs.append(data)

    async def remote_send(peer: str, text: str) -> bool:
        hass.bus.async_fire(
            "meshcore_message",
            {"message": text, "pubkey_prefix": REMOTE, "message_type": "direct",
             "sender_name": "Chata", "receiver_name": "meshcore"},
        )
        return True

    remote = Link(remote_send, remote_handler, remote_on_msg, TransportConfig(**FAST))

    async def fake_send_message(call: ServiceCall) -> None:
        text = call.data["message"]
        assert len(text.encode()) <= 140
        hass.bus.async_fire(
            "meshcore_delivery_update",
            {"message": text, "pubkey_prefix": call.data["pubkey_prefix"], "message_type": "direct",
             "outgoing": True, "ack_received": True, "progressive": False},
        )
        if call.data["pubkey_prefix"] == REMOTE and not remote.handle_text(LOCAL, text):
            plain.append(text)

    hass.services.async_register("meshcore", "send_message", fake_send_message)

    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        options=ENTRY_OPTIONS,
        subentries_data=[
            ConfigSubentryData(
                data={**PEER_DATA, **peer_overrides}, subentry_type="peer",
                title="Chata", unique_id=REMOTE,
            )
        ],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    tcfg = entry.runtime_data.link.transport.cfg
    tcfg.status_timeout, tcfg.rx_idle, tcfg.inter_frame_delay = 3.0, 0.5, 0.0
    return entry, remote, plain, remote_msgs


# --------------------------------------------------------------------------
# Wizard
# --------------------------------------------------------------------------


async def test_config_flow_requires_meshcore(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert result["type"] == "abort" and result["reason"] == "meshcore_missing"


async def test_config_flow_and_add_peer(hass: HomeAssistant) -> None:
    _meshcore_entry(hass)
    _contact(hass, REMOTE, "Chata")
    _contact(hass, "cccccccccccc", "Repeater1", 2)
    hass.services.async_register("meshcore", "send_message", lambda call: None)

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert result["type"] == "form"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"meshcore_entry": "any", "advanced": {"wait_for_ack": False, "max_chars": 150, "ack_timeout": 20}},
    )
    assert result["type"] == "create_entry"
    assert result["options"] == {"meshcore_entry": "any", "wait_for_ack": False, "max_chars": 150, "ack_timeout": 20}
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    await hass.async_block_till_done()

    # --- add peer: pick from contacts, preset "emergency"
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "peer"), context={"source": "user"}
    )
    assert result["type"] == "form" and result["step_id"] == "user"
    values = [o["value"] for o in result["data_schema"].schema["peer_key"].config["options"]]
    assert values == [REMOTE, "cccccccccccc"]  # companions first
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"peer_key": REMOTE, "preset": "emergency"}
    )
    assert result["step_id"] == "permissions"
    # preset pre-filled the form
    schema = {str(k): k.default() for k in result["data_schema"].schema if hasattr(k, "default") and callable(k.default)}
    assert schema["name"] == "Chata" and schema["read_all"] is True
    assert "homeassistant.restart" in schema["extra_services"]
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {
            "name": "Chata",
            "read_all": True,
            "control_entities": ["switch.router"],
            "extra_services": ["homeassistant.restart"],
            "text_commands": True,
            "advanced": {"control_all": False, "allow_templates": False, "shared_secret": "x"},
        },
    )
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    sub = next(iter(entry.subentries.values()))
    assert sub.unique_id == REMOTE and sub.title == "Chata"
    assert sub.data["control_entities"] == ["switch.router"]
    assert sub.data["shared_secret"] == "x"
    rt = entry.runtime_data
    assert REMOTE in rt.peers and rt.peers[REMOTE].secret == b"x"

    # --- same contact again -> not offered, typed manually -> abort
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "peer"), context={"source": "user"}
    )
    values = [o["value"] for o in result["data_schema"].schema["peer_key"].config["options"]]
    assert REMOTE not in values
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"peer_key": REMOTE.upper() + "FFFF", "preset": "read_only"}
    )
    assert result["type"] == "abort" and result["reason"] == "already_configured"

    # --- invalid manual key
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "peer"), context={"source": "user"}
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"peer_key": "xyz", "preset": "read_only"}
    )
    assert result["errors"] == {"peer_key": "invalid_peer"}

    # --- reconfigure permissions
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "peer"),
        context={"source": "reconfigure", "subentry_id": sub.subentry_id},
    )
    assert result["step_id"] == "permissions"
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {
            "name": "Chata u lesa",
            "read_all": False,
            "read_entities": ["sensor.teplota"],
            "control_entities": [],
            "extra_services": [],
            "text_commands": False,
            "advanced": {"control_all": False, "allow_templates": False, "shared_secret": ""},
        },
    )
    assert result["type"] == "abort" and result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    sub = entry.subentries[sub.subentry_id]
    assert sub.title == "Chata u lesa" and sub.data["read_entities"] == ["sensor.teplota"]
    peer = entry.runtime_data.peers[REMOTE]  # reloaded runtime
    assert peer.name == "Chata u lesa" and not peer.read_all and peer.secret is None

    # --- options flow
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"meshcore_entry": "any", "advanced": {"wait_for_ack": True, "max_chars": 140, "ack_timeout": 30}},
    )
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    assert entry.runtime_data.wait_for_ack is True


async def test_migration_v1(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=1,
        options={
            "meshcore_entry": "any",
            "allowed_peers": "bbbbbbbbbbbb\ndddddddddddd",
            "allowed_services": "switch.*",
            "read_patterns": "sensor.*",
            "allow_templates": False,
            "shared_secret": "s",
            "text_commands": True,
            "wait_for_ack": False,
            "max_chars": 140,
            "ack_timeout": 30,
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.version == 2
    assert "allowed_peers" not in entry.options and entry.options["wait_for_ack"] is False
    peers = entry.runtime_data.peers
    assert set(peers) == {"bbbbbbbbbbbb", "dddddddddddd"}
    p = peers["bbbbbbbbbbbb"]
    assert p.can_read("sensor.x") and not p.can_read("light.x")
    assert p.can_call("switch", "turn_on", ["switch.a"]) and p.secret == b"s"


# --------------------------------------------------------------------------
# Link behaviour with per-peer permissions
# --------------------------------------------------------------------------


async def test_request_both_ways(hass: HomeAssistant) -> None:
    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(
        hass, "input_boolean", {"input_boolean": {"router": {}, "boiler": {}}}
    )
    hass.states.async_set("sensor.teplota", "21.5", {"unit_of_measurement": "°C"})
    _, remote, plain, remote_msgs = await _setup(hass)

    # HA -> remote, peer addressed by name
    resp = await hass.services.async_call(
        DOMAIN, "request",
        {"peer": "chata", "op": "echo", "args": {"x": "ěščř" * 40}},
        blocking=True, return_response=True,
    )
    assert resp["result"] == {"remote": True, "op": "echo", "args": {"x": "ěščř" * 40}}
    assert resp["peer_name"] == "Chata"

    st = await remote.request(LOCAL, "get_state", {"entity_id": "sensor.teplota"}, timeout=30)
    assert st["state"] == "21.5"
    states = await remote.request(LOCAL, "get_states", {}, timeout=30)
    assert states["sensor.teplota"] == "21.5"

    # allowed: controlled entity
    await remote.request(
        LOCAL, "call_service",
        {"domain": "input_boolean", "service": "turn_on", "target": {"entity_id": "input_boolean.router"}},
        timeout=30,
    )
    assert hass.states.get("input_boolean.router").state == "on"
    # allowed: homeassistant.turn_off on controlled entity
    await remote.request(
        LOCAL, "call_service",
        {"domain": "homeassistant", "service": "turn_off", "data": {"entity_id": "input_boolean.router"}},
        timeout=30,
    )
    assert hass.states.get("input_boolean.router").state == "off"

    # denied: other entity of the same domain, area target, no target, other service
    for args in (
        {"domain": "input_boolean", "service": "turn_on", "target": {"entity_id": "input_boolean.boiler"}},
        {"domain": "input_boolean", "service": "turn_on", "target": {"entity_id": "input_boolean.router", "area_id": "x"}},
        {"domain": "input_boolean", "service": "turn_on"},
        {"domain": "homeassistant", "service": "restart"},
    ):
        with pytest.raises(RemoteError, match="not allowed"):
            await remote.request(LOCAL, "call_service", args, timeout=30)
    assert hass.states.get("input_boolean.boiler").state == "off"

    with pytest.raises(RemoteError, match="disabled"):
        await remote.request(LOCAL, "render_template", {"template": "{{ 1 }}"}, timeout=30)

    perms = await remote.request(LOCAL, "list_services", {}, timeout=30)
    assert perms["control_entities"] == ["input_boolean.router"]

    await hass.services.async_call(DOMAIN, "send", {"peer": REMOTE, "data": {"a": 1}}, blocking=True)
    await asyncio.sleep(0.2)
    assert remote_msgs == [{"a": 1}]

    events = []
    hass.bus.async_listen(f"{DOMAIN}_message", lambda e: events.append(e.data))
    await remote.send_message(LOCAL, {"alarm": "power"})
    await hass.async_block_till_done()
    assert events == [{"peer": REMOTE, "peer_name": "Chata", "data": {"alarm": "power"}}]

    status = await hass.services.async_call(DOMAIN, "status", {}, blocking=True, return_response=True)
    assert status["messages_tx"] >= 2 and status["peers"] == {REMOTE: "Chata"}

    with pytest.raises(HomeAssistantError, match="Unknown peer"):
        await hass.services.async_call(
            DOMAIN, "request", {"peer": "cccccccccccc", "op": "ping"},
            blocking=True, return_response=True,
        )
    await remote.close()


async def test_read_restrictions(hass: HomeAssistant) -> None:
    hass.states.async_set("sensor.teplota", "21.5")
    hass.states.async_set("sensor.tajne", "42")
    _, remote, _, _ = await _setup(hass, read_all=False, read_entities=["sensor.teplota"])
    states = await remote.request(LOCAL, "get_states", {}, timeout=30)
    assert states == {"sensor.teplota": "21.5"}  # + controlled entity if it existed
    with pytest.raises(RemoteError, match="not allowed"):
        await remote.request(LOCAL, "get_state", {"entity_id": "sensor.tajne"}, timeout=30)
    await remote.close()


async def test_unknown_peer_notification(hass: HomeAssistant) -> None:
    entry, remote, _, _ = await _setup(hass)
    stranger = Link(lambda p, t: None, None, None, TransportConfig(**FAST))
    frames: list[str] = []

    async def capture(peer, text):
        frames.append(text)
        return True

    stranger.transport._send_text = capture  # type: ignore[assignment]
    task = asyncio.create_task(stranger.send_message(LOCAL, {"hi": 1}))
    await asyncio.sleep(0.1)
    hass.bus.async_fire(
        "meshcore_message",
        {"message": frames[0], "pubkey_prefix": "eeeeeeeeeeee", "message_type": "direct", "sender_name": "Cizak"},
    )
    await hass.async_block_till_done()
    from homeassistant.components.persistent_notification import _async_get_or_create_notifications
    assert f"{DOMAIN}_unknown_eeeeeeeeeeee" in _async_get_or_create_notifications(hass)
    task.cancel()
    await stranger.close()

    # the stranger is now offered in the "Add peer" dialog
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "peer"), context={"source": "user"}
    )
    labels = [o["label"] for o in result["data_schema"].schema["peer_key"].config["options"]]
    assert any(label.startswith("Cizak · eeeeeeeeeeee") for label in labels), labels
    await remote.close()


async def test_text_commands(hass: HomeAssistant, monkeypatch) -> None:
    async def no_net(*a, **k):
        return False

    monkeypatch.setattr(f"custom_components.{DOMAIN}.commands.check_internet", no_net)
    assert await async_setup_component(
        hass, "input_boolean", {"input_boolean": {"router": {}, "boiler": {}}}
    )
    _, remote, plain, _ = await _setup(hass)

    async def cmd(text: str, sender: str = REMOTE) -> str | None:
        plain.clear()
        hass.bus.async_fire("meshcore_message", {"message": text, "pubkey_prefix": sender, "message_type": "direct"})
        for _ in range(40):
            await asyncio.sleep(0.05)
            if plain:
                return plain[0]
        return None

    assert await cmd("!ping") == "pong"
    status = await cmd("!status")
    assert status.startswith("HA ") and "net DOWN" in status, status
    assert "input_boolean.router -> on" in await cmd("!on input_boolean.router")
    assert "not allowed" in await cmd("!on input_boolean.boiler")
    assert "not allowed" in await cmd("!restart")
    assert await cmd("!ping", sender="cccccccccccc") is None
    await remote.close()


async def test_text_commands_disabled(hass: HomeAssistant) -> None:
    _, remote, plain, _ = await _setup(hass, text_commands=False)
    hass.bus.async_fire("meshcore_message", {"message": "!ping", "pubkey_prefix": REMOTE, "message_type": "direct"})
    await asyncio.sleep(0.5)
    assert plain == []
    await remote.close()


async def test_hmac_per_peer(hass: HomeAssistant) -> None:
    _, remote, _, _ = await _setup(hass, shared_secret="heslo")
    remote.transport.cfg.secret = b"heslo"
    assert (await remote.request(LOCAL, "ping", timeout=30))["pong"] is True
    remote.transport.cfg.secret = b"spatne"
    with pytest.raises(Exception):
        await remote.request(LOCAL, "ping", timeout=8)
    await remote.close()


# --------------------------------------------------------------------------
# Pairing
# --------------------------------------------------------------------------


async def _bare_entry(hass: HomeAssistant, subentries=None):
    """Integration with optional peers + fake radio to a standalone remote Link."""
    remote_holder: dict = {}

    async def fake_send_message(call: ServiceCall) -> None:
        text = call.data["message"]
        hass.bus.async_fire(
            "meshcore_delivery_update",
            {"message": text, "pubkey_prefix": call.data["pubkey_prefix"], "message_type": "direct",
             "outgoing": True, "ack_received": True, "progressive": False},
        )
        remote_holder["link"].handle_text(LOCAL, text)

    hass.services.async_register("meshcore", "send_message", fake_send_message)
    _meshcore_entry(hass)
    entry = MockConfigEntry(domain=DOMAIN, version=2, options=ENTRY_OPTIONS, subentries_data=subentries or [])
    entry.add_to_hass(hass)
    return entry, remote_holder


def _remote(hass: HomeAssistant, pair_handler=None, secret=None, is_known=None) -> Link:
    async def remote_send(peer: str, text: str) -> bool:
        hass.bus.async_fire(
            "meshcore_message",
            {"message": text, "pubkey_prefix": REMOTE, "message_type": "direct", "sender_name": "ChataNode"},
        )
        return True

    async def handler(peer, op, args):
        return {"remote": op}

    async def on_msg(peer, data):
        pass

    return Link(
        remote_send, handler, on_msg, TransportConfig(**FAST, secret=secret),
        pair_handler=pair_handler, is_known=is_known,
    )


async def _speed_up(entry) -> None:
    tcfg = entry.runtime_data.link.transport.cfg
    tcfg.status_timeout, tcfg.rx_idle, tcfg.inter_frame_delay = 3.0, 0.5, 0.0


async def test_pairing_responder(hass: HomeAssistant) -> None:
    """Remote node asks this HA to pair; user approves in Repairs."""
    from homeassistant.components.repairs import DOMAIN as REPAIRS_DOMAIN
    from homeassistant.helpers import issue_registry as ir
    from mhl_remote.pairing import make_proof  # noqa: PLC0415

    assert await async_setup_component(hass, REPAIRS_DOMAIN, {})
    assert await async_setup_component(hass, "homeassistant", {})
    hass.states.async_set("sensor.teplota", "21.5")
    entry, holder = await _bare_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await _speed_up(entry)

    acks: list[dict] = []

    async def remote_pair(peer, env):
        acks.append(env)

    remote = _remote(hass, pair_handler=remote_pair)
    holder["link"] = remote
    secret = "ab" * 32

    # unknown node: normal data is rejected
    with pytest.raises(Exception):
        await remote.request(LOCAL, "ping", timeout=10)

    # pairing request goes through and opens a repair issue
    await remote.send_pair(LOCAL, stage="req", pid="0123456789abcdef", secret=secret, name="Chata")
    await hass.async_block_till_done()
    issue_id = f"pair_request_{REMOTE}"
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert issue is not None and issue.is_fixable
    assert issue.translation_placeholders["name"] == "Chata"

    # Fix -> menu -> approve with preset
    from homeassistant.components.repairs import repairs_flow_manager  # noqa: PLC0415

    flow_mgr = repairs_flow_manager(hass)
    result = await flow_mgr.async_init(DOMAIN, data={"issue_id": issue_id})
    assert result["type"] == "menu"
    result = await flow_mgr.async_configure(result["flow_id"], {"next_step_id": "approve"})
    assert result["step_id"] == "approve"
    result = await flow_mgr.async_configure(result["flow_id"], {"name": "Chata", "preset": "read_only"})
    assert result["type"] == "create_entry"
    for _ in range(50):
        await asyncio.sleep(0.05)
        await hass.async_block_till_done()
        if entry.subentries:
            break

    assert acks and acks[0]["stage"] == "ack"
    assert acks[0]["proof"] == make_proof(secret, "0123456789abcdef")
    sub = next(iter(entry.subentries.values()))
    assert sub.unique_id == REMOTE and sub.data["shared_secret"] == secret
    assert sub.data["pair_status"] == "paired" and sub.data["read_all"] is True
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None

    # now signed traffic works
    await _speed_up(entry)
    remote.transport.cfg.secret = secret.encode()
    st = await remote.request(LOCAL, "get_state", {"entity_id": "sensor.teplota"}, timeout=30)
    assert st["state"] == "21.5"
    await remote.close()


async def test_pairing_initiator(hass: HomeAssistant) -> None:
    """User adds a peer with pairing; remote approves; peer becomes paired."""
    from mhl_remote.pairing import make_proof  # noqa: PLC0415

    _contact(hass, REMOTE, "ChataNode")
    entry, holder = await _bare_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await _speed_up(entry)

    requests: list[dict] = []
    remote_state: dict = {"known": False}

    async def remote_pair(peer, env):
        requests.append(env)

    remote = _remote(hass, pair_handler=remote_pair, is_known=lambda p: remote_state["known"])
    holder["link"] = remote

    result = await hass.config_entries.subentries.async_init((entry.entry_id, "peer"), context={"source": "user"})
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"peer_key": REMOTE, "preset": "full", "pair": True}
    )
    assert "čeká" in result["description_placeholders"]["pairing"]
    # submit permissions with defaults from the form (keeps the generated secret)
    defaults = {}
    for key in result["data_schema"].schema:
        if hasattr(key, "default") and callable(key.default):
            defaults[str(key)] = key.default()
    adv_section = result["data_schema"].schema[next(k for k in result["data_schema"].schema if str(k) == "advanced")]
    defaults["advanced"] = {str(k): k.default() for k in adv_section.schema.schema if callable(getattr(k, "default", None))}
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], defaults)
    assert result["type"] == "create_entry"

    for _ in range(60):  # reload -> pairing.start() sends the request
        await asyncio.sleep(0.05)
        await hass.async_block_till_done()
        if requests:
            break
    assert requests, "no pairing request sent"
    req = requests[0]
    sub = next(iter(entry.subentries.values()))
    assert sub.data["pair_status"] == "pending" and req["secret"] == sub.data["shared_secret"]
    await _speed_up(entry)

    # remote approves
    await remote.send_pair(LOCAL, stage="ack", pid=req["pid"], proof=make_proof(req["secret"], req["pid"]), name="Chata")
    for _ in range(60):
        await asyncio.sleep(0.05)
        await hass.async_block_till_done()
        if entry.subentries[sub.subentry_id].data["pair_status"] == "paired":
            break
    sub = entry.subentries[sub.subentry_id]
    assert sub.data["pair_status"] == "paired" and sub.data["pair_id"] is None
    await _speed_up(entry)

    # signed request HA -> remote
    remote_state["known"] = True
    remote.transport.cfg.secret = req["secret"].encode()
    resp = await hass.services.async_call(
        DOMAIN, "request", {"peer": REMOTE, "op": "ping"}, blocking=True, return_response=True
    )
    assert resp["result"] == {"remote": "ping"}

    # forged ack with a bad proof is ignored (re-pair via service first)
    await hass.services.async_call(DOMAIN, "pair", {"peer": REMOTE}, blocking=True)
    await hass.async_block_till_done()
    await asyncio.sleep(0.3)
    sub = entry.subentries[sub.subentry_id]
    assert sub.data["pair_status"] == "pending" and sub.data["shared_secret"] != req["secret"]
    await remote.close()
