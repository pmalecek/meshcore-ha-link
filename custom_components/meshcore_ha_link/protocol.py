"""Transport layer of meshcore-ha-link.

Pure asyncio, no Home Assistant imports (testable standalone).

Every frame travels as one MeshCore DM text:  "#~" + Base85(frame)

Frame layout (binary):
  byte 0      : protocol version (high nibble) | frame type (low nibble)
  bytes 1-2   : transfer id (uint16 BE), chosen by the sender of the data
  DATA (1):
    bytes 3-5 : fragment index (12 bit) | fragment count (12 bit)
    bytes 6-9 : CRC32 of the whole blob (only in fragment 0)
    rest      : chunk of the blob
  STATUS (2), sent by the receiver about a transfer of the peer:
    byte 3    : 0 = incomplete, 1 = complete, 2 = error
    rest      : incomplete -> missing fragment indexes (uint16 BE each)
                error      -> reason code (1 byte)

Blob (the thing that gets fragmented):
  byte 0      : flags (bit0 = zlib, bit1 = HMAC, bit2 = pairing message)
  8 bytes     : HMAC-SHA256(secret, flags + body)[:8]   (only with secret)
  rest        : body = payload, zlib-compressed when it helps

Reliability: the sender transmits all fragments, then waits for a STATUS.
The receiver answers COMPLETE when it has everything, otherwise it lists the
missing fragments (right after the last fragment, after a poke, or after a
short idle period). Only missing fragments are resent.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import logging
import random
import struct
import time
import zlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

_LOGGER = logging.getLogger(__name__)

MARKER = "#~"
VERSION = 1

FT_DATA = 1
FT_STATUS = 2

ST_INCOMPLETE = 0
ST_COMPLETE = 1
ST_ERROR = 2

ERR_CRC = 1
ERR_AUTH = 2
ERR_TOO_BIG = 3
ERR_FORMAT = 4
ERR_UNKNOWN = 5
ERR_NAMES = {
    ERR_UNKNOWN: "this node is not a configured peer on the remote side",
    ERR_CRC: "crc mismatch",
    ERR_AUTH: "authentication failed (shared secret mismatch)",
    ERR_TOO_BIG: "payload too big",
    ERR_FORMAT: "invalid format",
}

FLAG_ZLIB = 0x01
FLAG_HMAC = 0x02
FLAG_PAIR = 0x04  # unsigned pairing control message (accepted from anyone)
HMAC_LEN = 8
LIMITED_MAX_FRAGMENTS = 4  # max transfer size accepted from unknown nodes

MAX_FRAGMENTS = 4095
MAX_PAYLOAD = 1_048_576  # 1 MiB after decompression

DATA_HDR = 6
DATA_HDR_FIRST = 10
STATUS_HDR = 4


class LinkError(Exception):
    """A transfer failed."""


class LinkAuthError(LinkError):
    """HMAC verification failed."""


# --------------------------------------------------------------------------
# Encoding helpers
# --------------------------------------------------------------------------


def b85_len(n: int) -> int:
    """Length of base64.b85encode output (no padding) for n bytes."""
    rem = n % 4
    return (n // 4) * 5 + (rem + 1 if rem else 0)


def max_raw_for_chars(chars: int) -> int:
    """Max number of raw bytes that fit into `chars` Base85 characters."""
    n = 0
    while b85_len(n + 1) <= chars:
        n += 1
    return n


def encode_frame(raw: bytes) -> str:
    return MARKER + base64.b85encode(raw).decode("ascii")


def decode_frame(text: str) -> bytes | None:
    if not text.startswith(MARKER):
        return None
    try:
        return base64.b85decode(text[len(MARKER) :].strip())
    except (ValueError, TypeError):
        return None


def build_blob(payload: bytes, secret: bytes | None, pairing: bool = False) -> bytes:
    flags = FLAG_PAIR if pairing else 0
    body = payload
    compressed = zlib.compress(payload, 9)
    if len(compressed) < len(payload):
        body = compressed
        flags |= FLAG_ZLIB
    if secret and not pairing:
        flags |= FLAG_HMAC
        mac = hmac.new(secret, bytes([flags]) + body, hashlib.sha256).digest()
        return bytes([flags]) + mac[:HMAC_LEN] + body
    return bytes([flags]) + body


def open_blob(blob: bytes, secret: bytes | None) -> tuple[bytes, bool]:
    """Verify and decompress. Returns (payload, is_pairing_message)."""
    if not blob:
        raise LinkError("empty blob")
    flags = blob[0]
    rest = blob[1:]
    pairing = bool(flags & FLAG_PAIR)
    if pairing:
        if flags & FLAG_HMAC:
            raise LinkError("pairing message must not be signed")
        body = rest
    elif flags & FLAG_HMAC:
        if not secret:
            raise LinkAuthError("peer signs messages but no shared secret is set")
        if len(rest) < HMAC_LEN:
            raise LinkError("short blob")
        mac, body = rest[:HMAC_LEN], rest[HMAC_LEN:]
        expected = hmac.new(secret, bytes([flags]) + body, hashlib.sha256).digest()
        if not hmac.compare_digest(mac, expected[:HMAC_LEN]):
            raise LinkAuthError("bad HMAC")
    else:
        if secret:
            raise LinkAuthError("unsigned message but shared secret is required")
        body = rest
    if flags & FLAG_ZLIB:
        dec = zlib.decompressobj()
        try:
            out = dec.decompress(body, MAX_PAYLOAD + 1)
        except zlib.error as err:
            raise LinkError(f"zlib: {err}") from err
        if len(out) > MAX_PAYLOAD or dec.unconsumed_tail:
            raise LinkError("payload too big")
        if not dec.eof:
            raise LinkError("truncated zlib stream")
        return out, pairing
    return body, pairing


# --------------------------------------------------------------------------
# Transport
# --------------------------------------------------------------------------

SendTextFn = Callable[[str, str], Awaitable[bool]]
PayloadFn = Callable[[str, bytes, bool], Awaitable[None]]  # peer, payload, pairing


@dataclass
class TransportConfig:
    max_chars: int = 140  # max DM text length incl. marker
    secret: bytes | None = None
    status_timeout: float = 90.0  # wait for STATUS after sending a batch
    max_timeouts: int = 5  # consecutive STATUS timeouts before giving up
    max_repairs: int = 12  # resend rounds before giving up
    rx_idle: float = 20.0  # receiver: idle time before reporting missing
    rx_expiry: float = 900.0  # receiver: drop unfinished transfers
    done_cache: float = 1800.0  # receiver: remember finished transfers
    inter_frame_delay: float = 1.0  # pause after every transmitted DM
    nack_retries: int = 2  # immediate resends of a DM that was not ACKed


@dataclass
class _Outgoing:
    peer: str
    xid: int
    total: int
    event: asyncio.Event = field(default_factory=asyncio.Event)
    final: tuple[int, int | None] | None = None
    latest: tuple[list[int], float] | None = None
    mark: float = 0.0


@dataclass
class _Incoming:
    peer: str
    xid: int
    total: int
    parts: dict[int, bytes] = field(default_factory=dict)
    crc: int | None = None
    limited: bool = False
    last_seen: float = 0.0
    timer: asyncio.TimerHandle | None = None

    def cancel_timer(self) -> None:
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None


class Transport:
    """Reliable, compressed, fragmented message transport over DM texts."""

    def __init__(
        self,
        send_text: SendTextFn,
        on_payload: PayloadFn,
        config: TransportConfig | None = None,
        secret_for: Callable[[str], bytes | None] | None = None,
        on_unknown: Callable[[str], None] | None = None,
    ) -> None:
        self._send_text = send_text
        self._on_unknown = on_unknown
        self._on_payload = on_payload
        self.cfg = config or TransportConfig()
        # per-peer shared secret (falls back to cfg.secret)
        self._secret_for = secret_for or (lambda peer: self.cfg.secret)
        self._raw_max = max_raw_for_chars(self.cfg.max_chars - len(MARKER))
        if self._raw_max < DATA_HDR_FIRST + 8:
            raise ValueError("max_chars too small")
        self._tx_lock = asyncio.Lock()
        self._out: dict[tuple[str, int], _Outgoing] = {}
        self._in: dict[tuple[str, int], _Incoming] = {}
        self._done: dict[tuple[str, int, int], float] = {}
        self._done_reply: dict[tuple[str, int], float] = {}
        self._xid: dict[str, int] = {}
        self._tasks: set[asyncio.Task] = set()
        self._closed = False
        self.stats = {
            "frames_tx": 0,
            "frames_rx": 0,
            "frames_resent": 0,
            "frames_retried": 0,
            "messages_tx": 0,
            "messages_rx": 0,
            "failures": 0,
            "bytes_payload_tx": 0,
            "bytes_wire_tx": 0,
        }

    # ---------------------------------------------------------------- public

    @property
    def chunk_size(self) -> int:
        return self._raw_max - DATA_HDR

    def active(self) -> dict[str, int]:
        return {"outgoing": len(self._out), "incoming": len(self._in)}

    async def close(self) -> None:
        self._closed = True
        for inc in self._in.values():
            inc.cancel_timer()
        for out in self._out.values():
            out.final = (ST_ERROR, None)
            out.event.set()
        for task in list(self._tasks):
            task.cancel()
        self._in.clear()

    async def send(self, peer: str, payload: bytes, pairing: bool = False) -> None:
        """Send a payload of any size. Returns once the peer confirmed it.

        pairing=True sends an unsigned pairing control message that the
        remote side accepts even from nodes it does not know yet.
        """
        if self._closed:
            raise LinkError("transport closed")
        if len(payload) > MAX_PAYLOAD:
            raise LinkError("payload too big")
        self._cleanup()
        blob = build_blob(payload, self._secret_for(peer), pairing)
        xid = self._next_xid(peer)
        frames = self._fragment(xid, blob)
        out = _Outgoing(peer=peer, xid=xid, total=len(frames))
        key = (peer, xid)
        self._out[key] = out
        _LOGGER.debug(
            "TX start peer=%s xid=%d payload=%dB blob=%dB frames=%d",
            peer, xid, len(payload), len(blob), len(frames),
        )
        try:
            await self._run_outgoing(out, frames)
            self.stats["messages_tx"] += 1
            self.stats["bytes_payload_tx"] += len(payload)
        except LinkError:
            self.stats["failures"] += 1
            raise
        finally:
            self._out.pop(key, None)

    async def send_text(self, peer: str, text: str) -> bool:
        """Send a plain DM text, serialized with protocol frames."""
        return await self._tx(peer, text)

    def handle_text(self, peer: str, text: str, limited: bool = False) -> bool:
        """Feed an incoming DM text. Returns True if it was a protocol frame.

        limited=True for nodes that are not configured peers: only small
        pairing messages are accepted from them.
        """
        if not text.startswith(MARKER):
            return False
        raw = decode_frame(text)
        if raw is None or len(raw) < STATUS_HDR:
            _LOGGER.debug("Malformed frame from %s", peer)
            return True
        self.stats["frames_rx"] += 1
        self._cleanup()
        ver, ftype = raw[0] >> 4, raw[0] & 0x0F
        if ver != VERSION:
            _LOGGER.warning("Peer %s uses protocol version %d (we %d)", peer, ver, VERSION)
            return True
        xid = struct.unpack(">H", raw[1:3])[0]
        if ftype == FT_DATA:
            self._on_data(peer, xid, raw, limited)
        elif ftype == FT_STATUS:
            self._on_status(peer, xid, raw)
        return True

    # ---------------------------------------------------------------- sender

    def _next_xid(self, peer: str) -> int:
        cur = self._xid.get(peer)
        cur = random.randint(0, 0xFFFF) if cur is None else (cur + 1) & 0xFFFF
        while (peer, cur) in self._out:
            cur = (cur + 1) & 0xFFFF
        self._xid[peer] = cur
        return cur

    def _fragment(self, xid: int, blob: bytes) -> list[str]:
        first_cap = self._raw_max - DATA_HDR_FIRST
        cap = self._raw_max - DATA_HDR
        chunks = [blob[:first_cap]]
        pos = first_cap
        while pos < len(blob):
            chunks.append(blob[pos : pos + cap])
            pos += cap
        total = len(chunks)
        if total > MAX_FRAGMENTS:
            raise LinkError(f"payload too big ({total} fragments)")
        crc = zlib.crc32(blob) & 0xFFFFFFFF
        frames = []
        for idx, chunk in enumerate(chunks):
            hdr = bytes([(VERSION << 4) | FT_DATA]) + struct.pack(">H", xid)
            hdr += ((idx << 12) | total).to_bytes(3, "big")
            if idx == 0:
                hdr += struct.pack(">I", crc)
            frames.append(encode_frame(hdr + chunk))
        return frames

    async def _run_outgoing(self, out: _Outgoing, frames: list[str]) -> None:
        last = len(frames) - 1
        to_send = list(range(len(frames)))
        timeouts = 0
        repairs = 0
        first_round = True
        while True:
            for idx in to_send:
                if out.final is not None:
                    break
                await self._tx(out.peer, frames[idx], out)
                if not first_round:
                    self.stats["frames_resent"] += 1
            first_round = False
            status = await self._await_status(out)
            if self._closed:
                raise LinkError("transport closed")
            if status is None:
                timeouts += 1
                if timeouts >= self.cfg.max_timeouts:
                    raise LinkError(f"no answer from {out.peer}")
                _LOGGER.debug("TX xid=%d status timeout %d, poking", out.xid, timeouts)
                to_send = [last]
                continue
            timeouts = 0
            state, data = status
            if state == ST_COMPLETE:
                _LOGGER.debug("TX xid=%d complete", out.xid)
                return
            if state == ST_ERROR:
                raise LinkError(f"peer rejected transfer: {ERR_NAMES.get(data, data)}")
            repairs += 1
            if repairs > self.cfg.max_repairs:
                raise LinkError("too many resend rounds")
            to_send = sorted({i for i in data if 0 <= i <= last}) or [last]
            _LOGGER.debug("TX xid=%d resending %s", out.xid, to_send)

    async def _await_status(self, out: _Outgoing):
        deadline = time.monotonic() + self.cfg.status_timeout
        while True:
            if out.final is not None:
                return out.final
            if out.latest is not None and out.latest[1] >= out.mark:
                missing = out.latest[0]
                out.latest = None
                return (ST_INCOMPLETE, missing)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            out.event.clear()
            try:
                await asyncio.wait_for(out.event.wait(), remaining)
            except asyncio.TimeoutError:
                return None

    def _on_status(self, peer: str, xid: int, raw: bytes) -> None:
        out = self._out.get((peer, xid))
        if out is None:
            return
        state = raw[3]
        if state == ST_COMPLETE:
            out.final = (ST_COMPLETE, None)
        elif state == ST_ERROR:
            out.final = (ST_ERROR, raw[4] if len(raw) > 4 else 0)
        elif state == ST_INCOMPLETE:
            body = raw[4:]
            missing = [
                struct.unpack(">H", body[i : i + 2])[0]
                for i in range(0, len(body) - 1, 2)
            ]
            out.latest = (missing, time.monotonic())
        out.event.set()

    # -------------------------------------------------------------- receiver

    def _on_data(self, peer: str, xid: int, raw: bytes, limited: bool = False) -> None:
        if len(raw) < DATA_HDR:
            return
        val = int.from_bytes(raw[3:6], "big")
        idx, total = val >> 12, val & 0xFFF
        if total == 0 or idx >= total:
            return
        if limited and total > LIMITED_MAX_FRAGMENTS:
            self._reject_unknown(peer, xid)
            return
        offset = DATA_HDR
        crc = None
        if idx == 0:
            if len(raw) < DATA_HDR_FIRST:
                return
            crc = struct.unpack(">I", raw[6:10])[0]
            offset = DATA_HDR_FIRST
        key = (peer, xid)
        if (peer, xid, total) in self._done:
            self._reply_complete(peer, xid)
            return
        inc = self._in.get(key)
        if inc is None or inc.total != total:
            if inc is not None:
                inc.cancel_timer()
            inc = _Incoming(peer=peer, xid=xid, total=total, limited=limited)
            self._in[key] = inc
        dup = idx in inc.parts
        inc.parts[idx] = raw[offset:]
        if crc is not None:
            inc.crc = crc
        inc.last_seen = time.monotonic()
        if len(inc.parts) == total:
            self._complete(inc)
            return
        inc.cancel_timer()
        if idx == total - 1 or dup:
            self._send_missing(inc)
        else:
            loop = asyncio.get_running_loop()
            inc.timer = loop.call_later(self.cfg.rx_idle, self._idle_fire, key)

    def _idle_fire(self, key: tuple[str, int]) -> None:
        inc = self._in.get(key)
        if inc is None:
            return
        inc.timer = None
        self._send_missing(inc)

    def _send_missing(self, inc: _Incoming) -> None:
        limit = (self._raw_max - STATUS_HDR) // 2
        missing = [i for i in range(inc.total) if i not in inc.parts][:limit]
        body = b"".join(struct.pack(">H", i) for i in missing)
        self._send_status(inc.peer, inc.xid, ST_INCOMPLETE, body)

    def _complete(self, inc: _Incoming) -> None:
        inc.cancel_timer()
        self._in.pop((inc.peer, inc.xid), None)
        blob = b"".join(inc.parts[i] for i in range(inc.total))
        if inc.crc is None or (zlib.crc32(blob) & 0xFFFFFFFF) != inc.crc:
            _LOGGER.warning("RX xid=%d from %s: CRC mismatch", inc.xid, inc.peer)
            self._send_status(inc.peer, inc.xid, ST_ERROR, bytes([ERR_CRC]))
            return
        try:
            payload, pairing = open_blob(blob, self._secret_for(inc.peer))
        except LinkAuthError as err:
            _LOGGER.warning("RX xid=%d from %s: %s", inc.xid, inc.peer, err)
            self._send_status(inc.peer, inc.xid, ST_ERROR, bytes([ERR_AUTH]))
            return
        except LinkError as err:
            _LOGGER.warning("RX xid=%d from %s: %s", inc.xid, inc.peer, err)
            self._send_status(inc.peer, inc.xid, ST_ERROR, bytes([ERR_FORMAT]))
            return
        if inc.limited and not pairing:
            self._reject_unknown(inc.peer, inc.xid)
            return
        self._done[(inc.peer, inc.xid, inc.total)] = time.monotonic()
        self.stats["messages_rx"] += 1
        _LOGGER.debug("RX xid=%d from %s complete, %dB", inc.xid, inc.peer, len(payload))
        self._send_status(inc.peer, inc.xid, ST_COMPLETE)
        self._spawn(self._deliver(inc.peer, payload, pairing))

    def _reply_complete(self, peer: str, xid: int) -> None:
        now = time.monotonic()
        if now - self._done_reply.get((peer, xid), 0.0) < 2.0:
            return
        self._done_reply[(peer, xid)] = now
        self._send_status(peer, xid, ST_COMPLETE)

    def _reject_unknown(self, peer: str, xid: int) -> None:
        now = time.monotonic()
        if now - self._done_reply.get((peer, xid), 0.0) < 2.0:
            return
        self._done_reply[(peer, xid)] = now
        self._in.pop((peer, xid), None)
        self._send_status(peer, xid, ST_ERROR, bytes([ERR_UNKNOWN]))
        if self._on_unknown is not None:
            try:
                self._on_unknown(peer)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("on_unknown callback failed")

    async def _deliver(self, peer: str, payload: bytes, pairing: bool) -> None:
        try:
            await self._on_payload(peer, payload, pairing)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Payload handler failed")

    # ---------------------------------------------------------------- common

    def _send_status(self, peer: str, xid: int, state: int, body: bytes = b"") -> None:
        raw = bytes([(VERSION << 4) | FT_STATUS]) + struct.pack(">H", xid)
        raw += bytes([state]) + body
        self._spawn(self._tx(peer, encode_frame(raw)))

    async def _tx(self, peer: str, text: str, out: _Outgoing | None = None) -> bool:
        async with self._tx_lock:
            ok = False
            for attempt in range(1 + self.cfg.nack_retries):
                if self._closed:
                    break
                if out is not None:
                    out.mark = time.monotonic()
                try:
                    ok = await self._send_text(peer, text)
                except Exception as err:  # noqa: BLE001
                    _LOGGER.warning("Sending DM to %s failed: %s", peer, err)
                    ok = False
                self.stats["frames_tx"] += 1
                self.stats["bytes_wire_tx"] += len(text)
                if attempt:
                    self.stats["frames_retried"] += 1
                if self.cfg.inter_frame_delay:
                    await asyncio.sleep(self.cfg.inter_frame_delay)
                if ok:
                    break
        return ok

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _cleanup(self) -> None:
        now = time.monotonic()
        for key, inc in list(self._in.items()):
            if now - inc.last_seen > self.cfg.rx_expiry:
                inc.cancel_timer()
                del self._in[key]
        for key, ts in list(self._done.items()):
            if now - ts > self.cfg.done_cache:
                del self._done[key]
        for key, ts in list(self._done_reply.items()):
            if now - ts > 60:
                del self._done_reply[key]
