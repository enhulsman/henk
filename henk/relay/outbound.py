"""Send verified Pam texts and report the frames whose outcomes have settled."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import tempfile
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic, time
from typing import Literal, Protocol, TypedDict
from uuid import UUID

import httpx

from henk.audit.relay import RelayReceipts
from henk.channel.base import SendOutcome
from henk.relay.envelope import INBOX, RelayEnvelope, build_envelope, serialize_envelope
from henk.relay.guard import RunawayGuard


_LOG = logging.getLogger(__name__)
_PART_WAIT_SECONDS = 5
_MAX_SEND_AGE_MS = 240_000
_SEEN_RETENTION_SECONDS = 72 * 3600

_ClosedOutcome = Literal["sent", "partial", "stale", "paused", "failed"]
_Outcome = Literal[_ClosedOutcome, "duplicate", "late"]
_CLOSED_OUTCOMES = {"sent", "partial", "stale", "paused", "failed"}


class _RelayChannel(Protocol):
    async def send_relay(self, text: str) -> tuple[SendOutcome, str | None]: ...


class _SeenEntry(TypedDict):
    closed_at: float
    outcome: _ClosedOutcome
    sent_refs: dict[str, str]


class SeenStateError(RuntimeError):
    """The sender could not load or commit the state needed for replay safety."""


@dataclass(frozen=True, slots=True)
class OutboundCompletion:
    """A terminal outcome and the input frames it covers.

    The subscriber can checkpoint these frames once receipt_written is true
    and all earlier frames are also complete. An ack failure is itself recorded.
    """

    frames: tuple[str, ...]
    envelope_id: str
    outcome: _Outcome
    ack_published: bool
    receipt_written: bool


@dataclass(slots=True)
class _Batch:
    total: int
    deadline: float
    parts: dict[int, RelayEnvelope] = field(default_factory=dict)
    frames: list[str] = field(default_factory=list)


class OutboundRelay:
    """Assemble and send outbox text for one relay group.

    Construction loads and prunes seen state. The caller supplies unique input
    frame IDs, verifies envelopes, and drives expire() at next_deadline even
    when no frames arrive. If seen persistence fails, let the worker stop before
    advancing its cursor and recover by reopening the sender from disk.
    """

    def __init__(
        self,
        client: httpx.AsyncClient,
        channel: _RelayChannel,
        guard: RunawayGuard,
        *,
        seen_path: str | Path,
        receipts: RelayReceipts,
        base_url: str,
        token: str,
        key: bytes,
        timeout: float = 10.0,
        clock: Callable[[], float] = monotonic,
        wall_clock: Callable[[], float] = time,
    ) -> None:
        if not isinstance(key, bytes) or len(key) != 32:
            raise ValueError("invalid relay key")
        self._client = client
        self._channel = channel
        self._guard = guard
        self._seen_path = Path(seen_path)
        self._receipts = receipts
        self._url = f"{base_url.rstrip('/')}/{INBOX}"
        self._headers = {"Authorization": f"Bearer {token}"} if token else {}
        self._key = key
        self._timeout = timeout
        self._clock = clock
        self._wall_clock = wall_clock
        self._lock = asyncio.Lock()
        self._pending: dict[str, _Batch] = {}
        self._seen = _load_seen(self._seen_path)
        self._prune_seen()

    @property
    def next_deadline(self) -> float | None:
        """Earliest pending part deadline on the injected monotonic clock."""
        return min((batch.deadline for batch in self._pending.values()), default=None)

    async def accept(
        self, frame_id: str, envelope: RelayEnvelope,
    ) -> tuple[OutboundCompletion, ...]:
        """Accept a verified outbox text and return all outcomes settled by this call."""
        if envelope.kind != "text":
            raise ValueError("outbound sender requires a verified text envelope")
        arrived_at = self._clock()
        async with self._lock:
            self._prune_seen()
            completed = await self._expire_due(arrived_at)
            if (seen := self._seen.get(envelope.id)) is not None:
                outcome = "duplicate" if seen["outcome"] == "sent" else "late"
                completed.append(await self._receipt(
                    envelope.id, (frame_id,), outcome, (envelope,),
                    parts_total=envelope.part[1], parts_sent=0,
                ))
                return tuple(completed)

            index, total = envelope.part
            batch = self._pending.get(envelope.id)
            if batch is None:
                batch = _Batch(total, arrived_at + _PART_WAIT_SECONDS)
                self._pending[envelope.id] = batch
            batch.frames.append(frame_id)
            if index in batch.parts:
                return tuple(completed)

            if total != batch.total:
                # The parts must agree on the total before they can form a message.
                _LOG.warning("Pam relay parts disagree on their total")
                completed.append(await self._close(envelope.id, batch, "failed", 0, {}))
            else:
                batch.parts[index] = envelope
                if len(batch.parts) == batch.total:
                    completed.append(await self._send(envelope.id, batch))
            return tuple(completed)

    async def expire(self) -> tuple[OutboundCompletion, ...]:
        """Close due batches without another frame and prune expired seen entries."""
        async with self._lock:
            self._prune_seen()
            return tuple(await self._expire_due(self._clock()))

    async def _expire_due(self, cutoff: float) -> list[OutboundCompletion]:
        due = [ident for ident, batch in self._pending.items() if batch.deadline <= cutoff]
        return [await self._send(ident, self._pending[ident]) for ident in due]

    async def _send(self, ident: str, batch: _Batch) -> OutboundCompletion:
        oldest_ts = min(part.ts for part in batch.parts.values())
        if self._guard.tripped:
            return await self._close(ident, batch, "paused", 0, {})
        if self._wall_clock() * 1000 - oldest_ts > _MAX_SEND_AGE_MS:
            return await self._close(ident, batch, "stale", 0, {})

        parts_sent = 0
        sent_refs: dict[str, str] = {}
        adapter_partial = False
        for index, part in sorted(batch.parts.items()):
            if not await self._guard.allows_send():
                return await self._close(ident, batch, "paused", parts_sent, sent_refs)
            try:
                delivery, reference = await self._channel.send_relay(part.text)
            except Exception:
                _LOG.warning("Pam relay send failed")
                delivery, reference = SendOutcome.FAILED, None
            if reference is not None:
                sent_refs[str(index)] = reference
            if delivery is SendOutcome.DELIVERED:
                self._guard.record_sent()
                parts_sent += 1
            elif delivery is SendOutcome.PARTIAL:
                adapter_partial = True
        if parts_sent == batch.total:
            outcome: _ClosedOutcome = "sent"
        elif parts_sent or adapter_partial or len(batch.parts) < batch.total:
            outcome = "partial"
        else:
            outcome = "failed"
        return await self._close(ident, batch, outcome, parts_sent, sent_refs)

    async def _close(
        self, ident: str, batch: _Batch, outcome: _ClosedOutcome, parts_sent: int,
        sent_refs: dict[str, str],
    ) -> OutboundCompletion:
        closed_at = self._wall_clock()
        seen = self._live_seen(closed_at)
        seen[ident] = {"closed_at": closed_at, "outcome": outcome, "sent_refs": sent_refs}
        self._write_seen(seen)
        del self._pending[ident]
        return await self._receipt(
            ident, tuple(batch.frames), outcome, tuple(batch.parts.values()),
            parts_total=batch.total, parts_sent=parts_sent,
        )

    async def _receipt(
        self, ident: str, frames: tuple[str, ...], outcome: _Outcome,
        parts: tuple[RelayEnvelope, ...], *, parts_total: int, parts_sent: int,
    ) -> OutboundCompletion:
        ack = outcome in ("sent", "duplicate") and await self._publish_ack(ident)
        written = self._receipts.outbound(
            envelope_id=ident, outcome=outcome, ts=min(part.ts for part in parts),
            parts_sent=parts_sent, parts_total=parts_total,
            byte_length=sum(len(part.text.encode("utf-8")) for part in parts),
            ack_published=ack,
        )
        return OutboundCompletion(frames, ident, outcome, ack, written)

    async def _publish_ack(self, ident: str) -> bool:
        envelope = build_envelope(
            INBOX, self._key, ts=int(self._wall_clock() * 1000), kind="ack", ref=ident,
        )
        try:
            response = await self._client.post(
                self._url, content=serialize_envelope(envelope).encode("utf-8"),
                headers=self._headers, timeout=self._timeout, follow_redirects=False,
            )
            response.raise_for_status()
        except Exception:
            _LOG.warning("Pam relay ack publish failed")
            return False
        return True

    def _live_seen(self, now: float) -> dict[str, _SeenEntry]:
        cutoff = now - _SEEN_RETENTION_SECONDS
        return {ident: entry for ident, entry in self._seen.items() if entry["closed_at"] > cutoff}

    def _prune_seen(self) -> None:
        seen = self._live_seen(self._wall_clock())
        if len(seen) != len(self._seen):
            self._write_seen(seen)

    def _write_seen(self, seen: dict[str, _SeenEntry]) -> None:
        path = self._seen_path
        temporary: Path | None = None
        try:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=path.parent, delete=False,
            ) as handle:
                temporary = Path(handle.name)
                json.dump(seen, handle, separators=(",", ":"))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except OSError:
            if temporary is not None:
                with suppress(OSError):
                    temporary.unlink()
        else:
            self._seen = seen
            return
        raise SeenStateError("could not persist Pam relay seen state")


def _load_seen(path: Path) -> dict[str, _SeenEntry]:
    try:
        seen = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(seen, dict):
            raise ValueError
        for ident, entry in seen.items():
            if (
                str(UUID(ident, version=4)) != ident
                or not isinstance(entry, dict)
                or set(entry) != {"closed_at", "outcome", "sent_refs"}
                or type(entry["closed_at"]) not in (float, int)
                or not math.isfinite(entry["closed_at"])
                or entry["outcome"] not in _CLOSED_OUTCOMES
                or not isinstance(entry["sent_refs"], dict)
                or any(
                    index not in ("1", "2", "3", "4") or not isinstance(ref, str)
                    for index, ref in entry["sent_refs"].items()
                )
            ):
                raise ValueError
        return seen
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, TypeError, OverflowError, RecursionError):
        pass
    raise SeenStateError("could not load Pam relay seen state")
