"""Standalone simulation of meshcore-ha-link over a lossy, slow "radio".

Run:  python3 tests/sim_test.py
No Home Assistant needed - loads protocol.py and link.py directly.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import random
import sys
import time
import types

PKG_DIR = pathlib.Path(__file__).resolve().parents[1] / "custom_components" / "meshcore_ha_link"
pkg = types.ModuleType("mhl")
pkg.__path__ = [str(PKG_DIR)]
sys.modules["mhl"] = pkg

from mhl.link import Link, RemoteError  # noqa: E402
from mhl.protocol import MARKER, LinkError, TransportConfig  # noqa: E402

FAST = dict(
    status_timeout=3.0, rx_idle=0.6, inter_frame_delay=0.0,
    max_timeouts=6, max_repairs=40,
)


class Radio:
    """Delivers DM texts between nodes with loss and latency."""

    def __init__(self, loss: float, max_chars: int) -> None:
        self.loss = loss
        self.max_chars = max_chars
        self.nodes: dict[str, Link] = {}
        self.sent = 0
        self.dropped = 0

    def sender(self, me: str):
        async def send_text(peer: str, text: str) -> bool:
            assert len(text.encode()) <= self.max_chars, len(text)
            self.sent += 1
            await asyncio.sleep(random.uniform(0.002, 0.02))
            if random.random() < self.loss:
                self.dropped += 1
                return False
            node = self.nodes[peer]
            delay = random.uniform(0.0, 0.05)
            asyncio.get_running_loop().call_later(delay, self._deliver, node, me, text)
            return True
        return send_text

    @staticmethod
    def _deliver(node: Link, frm: str, text: str) -> None:
        if not node.handle_text(frm, text):
            print(f"  plain text to node: {text}")


def make_states(n: int) -> list[dict]:
    rnd = random.Random(1)
    return [
        {
            "entity_id": f"sensor.obyvak_teplota_{i}",
            "state": f"{rnd.uniform(15, 30):.1f}",
            "attributes": {"unit_of_measurement": "°C", "friendly_name": f"Teplota {i}",
                           "device_class": "temperature"},
        }
        for i in range(n)
    ]


async def scenario(loss: float, secret: bytes | None, label: str) -> None:
    radio = Radio(loss, 140)
    states = make_states(150)
    received: list = []

    async def handler_a(peer, op, args):
        return {"node": "A", "op": op}

    async def handler_b(peer, op, args):
        if op == "get_states":
            return states
        if op == "echo":
            return args
        if op == "fail":
            raise ValueError("intentional")
        raise ValueError(f"unknown op {op}")

    async def on_msg(peer, data):
        received.append((peer, data))

    cfg = dict(FAST, secret=secret, max_chars=140)
    a = Link(radio.sender("aaaaaaaaaaaa"), handler_a, on_msg, TransportConfig(**cfg))
    b = Link(radio.sender("bbbbbbbbbbbb"), handler_b, on_msg, TransportConfig(**cfg))
    radio.nodes = {"aaaaaaaaaaaa": a, "bbbbbbbbbbbb": b}

    t0 = time.monotonic()
    # concurrent, bidirectional traffic
    big, echo, back, _ = await asyncio.gather(
        a.request("bbbbbbbbbbbb", "get_states", timeout=120),
        a.request("bbbbbbbbbbbb", "echo", {"text": "Příliš žluťoučký kůň" * 3}, timeout=120),
        b.request("aaaaaaaaaaaa", "ping", timeout=120),
        b.send_message("aaaaaaaaaaaa", {"hello": "world", "list": list(range(50))}),
    )
    assert big == states, "big payload mismatch"
    assert echo == {"text": "Příliš žluťoučký kůň" * 3}
    assert back == {"node": "A", "op": "ping"}
    assert received == [("bbbbbbbbbbbb", {"hello": "world", "list": list(range(50))})]
    try:
        await a.request("bbbbbbbbbbbb", "fail", timeout=60)
        raise AssertionError("expected RemoteError")
    except RemoteError as err:
        assert "intentional" in str(err)

    raw = len(json.dumps(states, ensure_ascii=False).encode())
    st = a.transport.stats
    print(
        f"[{label}] OK in {time.monotonic() - t0:.1f}s | loss {loss:.0%} | "
        f"DMs sent {radio.sent}, dropped {radio.dropped} | "
        f"states JSON {raw}B | A resent {st['frames_resent']}, B resent "
        f"{b.transport.stats['frames_resent']}"
    )
    await a.close()
    await b.close()


async def secret_mismatch() -> None:
    radio = Radio(0.0, 140)

    async def h(peer, op, args):
        return "x"

    async def m(peer, data):
        pass

    a = Link(radio.sender("aaaaaaaaaaaa"), h, m, TransportConfig(**FAST, secret=b"one"))
    b = Link(radio.sender("bbbbbbbbbbbb"), h, m, TransportConfig(**FAST, secret=b"two"))
    radio.nodes = {"aaaaaaaaaaaa": a, "bbbbbbbbbbbb": b}
    try:
        await a.request("bbbbbbbbbbbb", "ping", timeout=20)
        raise AssertionError("expected failure")
    except LinkError as err:
        print(f"[secret mismatch] rejected as expected: {err}")
    await a.close()
    await b.close()


async def replay() -> None:
    radio = Radio(0.0, 140)
    calls = []
    captured: list[str] = []

    async def h(peer, op, args):
        calls.append(op)
        return "ok"

    async def m(peer, data):
        pass

    a = Link(radio.sender("aaaaaaaaaaaa"), h, m, TransportConfig(**FAST))
    b = Link(radio.sender("bbbbbbbbbbbb"), h, m, TransportConfig(**FAST))
    radio.nodes = {"aaaaaaaaaaaa": a, "bbbbbbbbbbbb": b}
    orig = b.handle_text

    def spy(peer, text):
        captured.append(text)
        return orig(peer, text)

    b.handle_text = spy  # type: ignore[method-assign]
    await a.request("bbbbbbbbbbbb", "ping", timeout=20)
    data_frames = [t for t in captured if t.startswith(MARKER)]
    # attacker replays the frames later with a fresh transfer id collision
    # is not possible, so replay against a fresh receiver instance:
    c = Link(radio.sender("cccccccccccc"), h, m, TransportConfig(**FAST))
    radio.nodes["cccccccccccc"] = c
    for t in data_frames:
        c.handle_text("aaaaaaaaaaaa", t)
    await asyncio.sleep(0.5)
    for t in data_frames:  # second time -> nonce already seen
        c.transport._done.clear()
        c.handle_text("aaaaaaaaaaaa", t)
    await asyncio.sleep(0.5)
    assert calls.count("ping") == 2, calls  # original + first replay, second blocked
    print("[replay] duplicate nonce blocked")
    for x in (a, b, c):
        await x.close()


async def main() -> None:
    random.seed(42)
    await scenario(0.0, None, "clean")
    await scenario(0.25, None, "25% loss")
    await scenario(0.4, b"tajne-heslo", "40% loss + HMAC")
    await secret_mismatch()
    await replay()
    print("ALL TESTS PASSED")


if __name__ == "__main__":
    asyncio.run(main())
