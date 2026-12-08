"""Message layer of meshcore-ha-link: request / response / one-way messages.

Pure asyncio, no Home Assistant imports.

Envelope (JSON, compressed by the transport):
  {"v":1,"t":"req","id":17,"ts":1764420000,"n":"a1b2c3d4","op":"get_state","a":{...}}
  {"v":1,"t":"res","id":17,"ts":...,"n":...,"ok":true,"r":<result>}
  {"v":1,"t":"res","id":17,"ts":...,"n":...,"ok":false,"e":"error text"}
  {"v":1,"t":"msg","ts":...,"n":...,"d":<any JSON data>}
  {"v":1,"t":"pair","ts":...,"n":...,"stage":"req"|"ack"|"reject",...}
      pairing control messages: unsigned, accepted also from unknown nodes

"ts" + "n" (nonce) protect against replayed messages.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import time
from collections.abc import Awaitable, Callable
from typing import Any

from .protocol import LinkError, Transport, TransportConfig

_LOGGER = logging.getLogger(__name__)

RequestHandler = Callable[[str, str, dict], Awaitable[Any]]
MessageHandler = Callable[[str, Any], Awaitable[None]]
PairHandler = Callable[[str, dict], Awaitable[None]]


class RemoteError(Exception):
    """The remote side answered with an error."""


def _dumps(obj: Any) -> bytes:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False, default=str).encode()


class Link:
    """Symmetric request/response + messaging on top of the transport."""

    def __init__(
        self,
        send_text: Callable[[str, str], Awaitable[bool]],
        request_handler: RequestHandler,
        message_handler: MessageHandler,
        config: TransportConfig | None = None,
        ts_window: int = 900,
        secret_for: Callable[[str], bytes | None] | None = None,
        is_known: Callable[[str], bool] | None = None,
        pair_handler: PairHandler | None = None,
        on_unknown: Callable[[str], None] | None = None,
    ) -> None:
        self.transport = Transport(
            send_text, self._on_payload, config, secret_for, on_unknown
        )
        self._is_known = is_known or (lambda peer: True)
        self._pair_handler = pair_handler
        self._handler = request_handler
        self._on_message = message_handler
        self._ts_window = ts_window
        self._pending: dict[tuple[str, int], asyncio.Future] = {}
        self._req_id = random.randint(1, 1 << 30)
        self._nonces: dict[tuple[str, str], float] = {}
        self._tasks: set[asyncio.Task] = set()

    # ---------------------------------------------------------------- public

    def handle_text(self, peer: str, text: str) -> bool:
        return self.transport.handle_text(peer, text, limited=not self._is_known(peer))

    async def request(
        self, peer: str, op: str, args: dict | None = None, timeout: float = 300
    ) -> Any:
        self._req_id = (self._req_id + 1) & 0x7FFFFFFF
        rid = self._req_id
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        key = (peer, rid)
        self._pending[key] = fut
        env = self._envelope("req", id=rid, op=op, a=args or {})
        try:
            async with asyncio.timeout(timeout):
                try:
                    await self.transport.send(peer, env)
                except LinkError:
                    # the confirmation may be lost while the response arrives
                    if not fut.done():
                        raise
                resp = await fut
        except TimeoutError as err:
            raise LinkError(f"request '{op}' to {peer} timed out") from err
        finally:
            self._pending.pop(key, None)
        if not resp.get("ok"):
            raise RemoteError(str(resp.get("e", "unknown error")))
        return resp.get("r")

    async def send_message(self, peer: str, data: Any) -> None:
        await self.transport.send(peer, self._envelope("msg", d=data))

    async def send_pair(self, peer: str, **fields: Any) -> None:
        """Send an unsigned pairing control message (works with unknown peers)."""
        await self.transport.send(peer, self._envelope("pair", **fields), pairing=True)

    async def close(self) -> None:
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(LinkError("link closed"))
        for task in list(self._tasks):
            task.cancel()
        await self.transport.close()

    # --------------------------------------------------------------- private

    def _envelope(self, kind: str, **kwargs: Any) -> bytes:
        env = {"v": 1, "t": kind, "ts": int(time.time()), "n": os.urandom(4).hex()}
        env.update(kwargs)
        return _dumps(env)

    def _check_replay(self, peer: str, env: dict) -> bool:
        now = time.time()
        for key, exp in list(self._nonces.items()):
            if exp < now:
                del self._nonces[key]
        ts, nonce = env.get("ts"), env.get("n")
        if not isinstance(ts, int) or not isinstance(nonce, str):
            return False
        if abs(now - ts) > self._ts_window:
            _LOGGER.warning(
                "Message from %s rejected: clock skew %ds (check time on both servers)",
                peer, int(now - ts),
            )
            return False
        if (peer, nonce) in self._nonces:
            _LOGGER.warning("Replayed message from %s rejected", peer)
            return False
        self._nonces[(peer, nonce)] = now + 2 * self._ts_window
        return True

    async def _on_payload(self, peer: str, payload: bytes, pairing: bool = False) -> None:
        try:
            env = json.loads(payload)
        except ValueError:
            _LOGGER.warning("Invalid JSON from %s", peer)
            return
        if not isinstance(env, dict) or not self._check_replay(peer, env):
            return
        kind = env.get("t")
        if pairing or kind == "pair":
            # pairing messages travel unsigned; nothing else may
            if pairing and kind == "pair" and self._pair_handler is not None:
                await self._pair_handler(peer, env)
            return
        if not self._is_known(peer):
            return
        if kind == "req":
            task = asyncio.ensure_future(self._serve(peer, env))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        elif kind == "res":
            fut = self._pending.get((peer, env.get("id")))
            if fut is not None and not fut.done():
                fut.set_result(env)
        elif kind == "msg":
            await self._on_message(peer, env.get("d"))

    async def _serve(self, peer: str, env: dict) -> None:
        op = str(env.get("op", ""))
        args = env.get("a") if isinstance(env.get("a"), dict) else {}
        try:
            result = await self._handler(peer, op, args)
            resp = self._envelope("res", id=env.get("id"), ok=True, r=result)
        except Exception as err:  # noqa: BLE001
            _LOGGER.info("Request '%s' from %s failed: %s", op, peer, err)
            resp = self._envelope("res", id=env.get("id"), ok=False, e=f"{type(err).__name__}: {err}")
        try:
            await self.transport.send(peer, resp)
        except LinkError as err:
            _LOGGER.warning("Sending response to %s failed: %s", peer, err)
