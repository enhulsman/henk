"""Write Pam relay receipts from outcome metadata."""

from __future__ import annotations

import re

from henk.audit.logger import SCHEMA_VERSION, AuditLog


_OUTCOMES = (
    "published", "lost", "not_relayed", "paused", "sent",
    "partial", "failed", "duplicate", "stale", "late",
)
_NOTICE_LINES = ("not_answering", "not_passed", "lost")
_NOTICE_OUTCOMES = ("sent", "failed")
# Relay contract v1 bounds, including the aggregate size of a four-part reply.
_MAX_PARTS = 4
_MAX_TEXT_BYTES = 1800
_ENVELOPE_ID = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
)


def _check_envelope_id(value: str) -> None:
    if type(value) is not str or _ENVELOPE_ID.fullmatch(value) is None:
        raise ValueError("invalid relay envelope ID")


def _count_in_range(value: int | None, minimum: int, maximum: int) -> bool:
    return type(value) is int and minimum <= value <= maximum


class RelayReceipts:
    """Append one receipt when the caller knows the outcome.

    The caller supplies metadata from its own inbox items or authenticated outbox
    envelopes. Outbound `ts` is Pam's envelope time. AuditLog supplies the write
    time for every receipt. Write failures are logged and reported as False.
    """

    def __init__(self, audit: AuditLog | None) -> None:
        self._audit = audit

    def inbound(
        self,
        *,
        outcome: str,
        envelope_id: str | None = None,
        kind: str | None = None,
        ref: str | None = None,
        byte_length: int | None = None,
    ) -> bool:
        if outcome == "not_relayed" and kind is None and ref is None and byte_length is None:
            return self._write("in", outcome, envelope_id)
        if type(kind) is str and outcome != "not_relayed":
            if kind == "text" and ref is None and _count_in_range(byte_length, 1, _MAX_TEXT_BYTES):
                return self._write("in", outcome, envelope_id, kind=kind, byte_length=byte_length)
            if kind == "reaction" and ref is not None and byte_length is None:
                _check_envelope_id(ref)
                return self._write("in", outcome, envelope_id, kind=kind, ref=ref)
        raise ValueError("invalid inbound relay metadata")

    def outbound(
        self,
        *,
        outcome: str,
        ts: int,
        parts_sent: int,
        parts_total: int,
        byte_length: int,
        ack_published: bool,
        envelope_id: str | None = None,
    ) -> bool:
        if (
            type(ts) is not int or ts < 0
            or not _count_in_range(parts_total, 1, _MAX_PARTS)
            or not _count_in_range(parts_sent, 0, parts_total)
            or not _count_in_range(byte_length, 1, _MAX_TEXT_BYTES * _MAX_PARTS)
            or type(ack_published) is not bool
        ):
            raise ValueError("invalid outbound relay metadata")
        return self._write(
            "out", outcome, envelope_id, ts=ts, parts_sent=parts_sent,
            parts_total=parts_total, byte_length=byte_length, ack_published=ack_published,
        )

    def notice(self, *, line: str, outcome: str) -> bool:
        if type(line) is not str or line not in _NOTICE_LINES:
            raise ValueError("invalid relay notice line")
        if type(outcome) is not str or outcome not in _NOTICE_OUTCOMES:
            raise ValueError("invalid relay notice outcome")
        return self._write("notice", outcome, line=line)

    def _write(
        self,
        direction: str,
        outcome: str,
        envelope_id: str | None = None,
        **metadata: str | int | bool | None,
    ) -> bool:
        if type(outcome) is not str or outcome not in _OUTCOMES:
            raise ValueError("invalid relay outcome")
        record = {
            "schema_version": SCHEMA_VERSION,
            "record_type": "relay",
            "relay": "pam",
            "direction": direction,
            "outcome": outcome,
            **metadata,
        }
        if envelope_id is not None:
            _check_envelope_id(envelope_id)
            record["envelope_id"] = envelope_id
        return self._audit is None or self._audit.write(record)
