"""Build and verify relay contract v1 envelopes."""

from __future__ import annotations

import hmac
import json
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import date
from typing import Literal
from uuid import uuid4


INBOX = "pam-inbox"
OUTBOX = "pam-outbox"
MAX_BODY_BYTES = 3000
MAX_TEXT_BYTES = 1800
MAX_REACTION_BYTES = 64
MAX_AGE_MS = 72 * 60 * 60 * 1000
MAX_FUTURE_MS = 300 * 1000

_FIELDS = ("v", "id", "ts", "kind", "text", "ref", "part", "mac")
_UUID4 = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
_KEY_HEX = re.compile(r"[0-9a-fA-F]{64}")
_MAC_HEX = re.compile(r"[0-9a-f]{64}")
_LOG = logging.getLogger(__name__)

DiscardCause = Literal["malformed", "bad MAC", "clock"]
_DISCARD_LINES: dict[DiscardCause, str] = {
    "bad MAC": "Henk discarded a Pam relay message: the two keys differ or a message was altered.",
    "clock": (
        "Henk discarded a Pam relay message: it was dated in the future or too old; "
        "check the clocks on rp5 and the workstation."
    ),
    "malformed": "Henk discarded a Pam relay message: it was not in the relay format.",
}


class EnvelopeError(ValueError):
    """A discard that can be reported without any envelope content."""

    def __init__(self, cause: DiscardCause) -> None:
        self.cause = cause
        super().__init__(cause)


@dataclass(frozen=True, slots=True)
class RelayEnvelope:
    v: int
    id: str
    ts: int
    kind: str
    text: str = field(repr=False)
    ref: str
    part: tuple[int, int]
    mac: str = field(repr=False)


def parse_key(value: str | None) -> bytes:
    """Decode a configured relay key without including it in errors."""
    if isinstance(value, str):
        trimmed = value.strip()
        if _KEY_HEX.fullmatch(trimmed):
            return bytes.fromhex(trimmed)
    raise ValueError("invalid relay key")


def _utf8(value: str) -> bytes:
    try:
        return value.encode("utf-8")
    except UnicodeError:
        pass
    raise EnvelopeError("malformed")


def canonical_string(topic: str, envelope: RelayEnvelope) -> str:
    """Return the text to authenticate for a structurally validated envelope."""
    if topic not in (INBOX, OUTBOX):
        raise EnvelopeError("malformed")
    i, n = envelope.part
    return (
        f"{envelope.v}|{topic}|{envelope.id}|{envelope.ts}|{envelope.kind}|"
        f"{envelope.ref}|{i},{n}|{envelope.text}"
    )


def _mac(topic: str, key: bytes, envelope: RelayEnvelope) -> str:
    if not isinstance(key, bytes) or len(key) != 32:
        raise ValueError("invalid relay key")
    return hmac.digest(key, _utf8(canonical_string(topic, envelope)), "sha256").hex()


def _read_fields(raw: object) -> RelayEnvelope:
    if not isinstance(raw, dict) or not all(name in raw for name in _FIELDS):
        raise EnvelopeError("malformed")

    v, ident, ts, kind, text, ref, part, mac = (raw[name] for name in _FIELDS)
    if type(v) is not int or v != 1 or type(ts) is not int or ts < 0:
        raise EnvelopeError("malformed")
    if not all(isinstance(value, str) for value in (ident, kind, text, ref, mac)):
        raise EnvelopeError("malformed")
    if not _UUID4.fullmatch(ident) or kind not in ("text", "ack", "reaction"):
        raise EnvelopeError("malformed")
    if not isinstance(part, list) or len(part) != 2:
        raise EnvelopeError("malformed")
    i, n = part
    if type(i) is not int or type(n) is not int:
        raise EnvelopeError("malformed")

    size = len(_utf8(text))
    if kind == "text" and (not 1 <= size <= MAX_TEXT_BYTES or ref or not 1 <= i <= n <= 4):
        raise EnvelopeError("malformed")
    if kind == "ack" and (text or (i, n) != (1, 1) or not _UUID4.fullmatch(ref)):
        raise EnvelopeError("malformed")
    return RelayEnvelope(v=v, id=ident, ts=ts, kind=kind, text=text, ref=ref, part=(i, n), mac=mac)


def _check_direction(topic: str, envelope: RelayEnvelope) -> None:
    # The contract checks these rules after authentication and the receipt clock.
    if envelope.kind == "reaction":
        if (
            topic != INBOX
            or not 1 <= len(_utf8(envelope.text)) <= MAX_REACTION_BYTES
            or not _UUID4.fullmatch(envelope.ref)
            or envelope.part != (1, 1)
        ):
            raise EnvelopeError("malformed")
    if topic == INBOX and envelope.kind == "text" and envelope.part != (1, 1):
        raise EnvelopeError("malformed")


def build_envelope(
    topic: str,
    key: bytes,
    *,
    ts: int,
    kind: str,
    text: str = "",
    ref: str = "",
    part: tuple[int, int] = (1, 1),
    message_id: str | None = None,
) -> RelayEnvelope:
    """Sign a publishable envelope. Pass the same ID for all parts of an outbox text."""
    envelope = _read_fields({
        "v": 1,
        "id": str(uuid4()) if message_id is None else message_id,
        "ts": ts,
        "kind": kind,
        "text": text,
        "ref": ref,
        "part": list(part) if isinstance(part, tuple) else part,
        "mac": "",
    })
    _check_direction(topic, envelope)
    signed = replace(envelope, mac=_mac(topic, key, envelope))
    # JSON escaping can push an otherwise in-budget text over the wire limit.
    serialize_envelope(signed)
    return signed


def serialize_envelope(envelope: RelayEnvelope) -> str:
    """Encode an envelope as compact JSON for UTF-8 transport."""
    wire = {name: getattr(envelope, name) for name in _FIELDS}
    body = json.dumps(wire, ensure_ascii=False, separators=(",", ":"))
    if len(_utf8(body)) > MAX_BODY_BYTES:
        raise EnvelopeError("malformed")
    return body


def inbox_text_fits(text: str) -> bool:
    """Check both wire limits for an inbox text without a signing key."""
    try:
        if not 1 <= len(_utf8(text)) <= MAX_TEXT_BYTES:
            return False
        # A UUID and MAC always have these widths. Signal timestamps are
        # signed 64-bit milliseconds, so budget for the longest positive one.
        serialize_envelope(RelayEnvelope(
            v=1, id="00000000-0000-4000-8000-000000000000", ts=2**63 - 1,
            kind="text", text=text, ref="", part=(1, 1), mac="0" * 64,
        ))
    except EnvelopeError:
        return False
    return True


def _reject_json_constant(_value: str) -> None:
    raise EnvelopeError("malformed")


def _read_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    members = dict(pairs)
    if len(members) != len(pairs):
        raise EnvelopeError("malformed")
    return members


def _decode_body(body: str | bytes) -> object:
    if not isinstance(body, (str, bytes)) or len(body) > MAX_BODY_BYTES:
        raise EnvelopeError("malformed")
    if isinstance(body, str) and len(_utf8(body)) > MAX_BODY_BYTES:
        raise EnvelopeError("malformed")

    try:
        decoded = body.decode("utf-8") if isinstance(body, bytes) else body
        return json.loads(
            decoded, object_pairs_hook=_read_json_object, parse_constant=_reject_json_constant,
        )
    except (ValueError, RecursionError):
        pass
    # Decoder errors can carry the input body.
    raise EnvelopeError("malformed")


def parse_envelope(topic: str, key: bytes, body: str | bytes, *, now_ms: int) -> RelayEnvelope:
    """Validate in contract order or raise a content-free discard cause."""
    envelope = _read_fields(_decode_body(body))
    if not _MAC_HEX.fullmatch(envelope.mac) or not hmac.compare_digest(
        envelope.mac, _mac(topic, key, envelope)
    ):
        raise EnvelopeError("bad MAC")
    delta = envelope.ts - now_ms
    if not -MAX_AGE_MS <= delta <= MAX_FUTURE_MS:
        raise EnvelopeError("clock")
    _check_direction(topic, envelope)
    return envelope


class EnvelopeReceiver:
    """Drop invalid envelopes and notify once per cause on the caller's current date."""

    def __init__(self, key: bytes, notify: Callable[[str], Awaitable[object]]) -> None:
        self._key = key
        self._notify = notify
        self._notification_attempts: set[tuple[date, DiscardCause]] = set()

    async def receive(
        self, topic: str, body: str | bytes, *, now_ms: int, day: date,
    ) -> RelayEnvelope | None:
        try:
            return parse_envelope(topic, self._key, body, now_ms=now_ms)
        except EnvelopeError as error:
            cause = error.cause

        _LOG.info("Pam relay discard (%s)", cause)
        attempt = (day, cause)
        if attempt not in self._notification_attempts:
            # Reserve the day's attempt before yielding to the notifier.
            self._notification_attempts.add(attempt)
            try:
                await self._notify(_DISCARD_LINES[cause])
            except Exception:
                _LOG.warning("Pam relay discard notification failed (%s)", cause)
        return None
