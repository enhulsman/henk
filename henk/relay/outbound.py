"""Send verified Pam texts and report the frames whose outcomes have settled."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import tempfile
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager, nullcontext, suppress
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from time import monotonic, time
from typing import Any, Literal, NotRequired, Protocol, TypedDict
from uuid import UUID

import httpx

from henk.app import AdmitReaction, MatchedRelayReaction, ReactionLookup
from henk.audit.relay import RelayReceipts
from henk.channel.base import RelayReaction, SendOutcome
from henk.events.checkpoint import OffsetCheckpoint
from henk.events.intake import (
    RETENTION_REPLAY_SINCE,
    EventStream,
    NtfyEventStream,
    ResumableEventStream,
)
from henk.relay.envelope import (
    INBOX,
    MAX_FUTURE_MS,
    MAX_REACTION_BYTES,
    OUTBOX,
    EnvelopeReceiver,
    RelayEnvelope,
    build_envelope,
    serialize_envelope,
)
from henk.relay.guard import RunawayGuard
from henk.relay.membership import RelayMembership, RelaySendBlocked


_LOG = logging.getLogger(__name__)
_PART_WAIT_SECONDS = 5
_MAX_SEND_AGE_MS = 240_000
_MAX_MEMBERSHIP_BACKOFF = 30
_SEEN_RETENTION_SECONDS = 72 * 3600
_MAX_WAITING_IDS = 20
_MAX_HELD_REACTIONS = 20
_RECEIPT_RETRY_SECONDS = 1.0
_RECEIPT_TIMEOUT_SECONDS = 60.0

_ClosedOutcome = Literal["sent", "partial", "stale", "paused", "failed"]
_Outcome = Literal[_ClosedOutcome, "duplicate", "late"]
_CLOSED_OUTCOMES = {"sent", "partial", "stale", "paused", "failed"}


class _RelayChannel(Protocol):
    async def send_relay(
        self, text: str, *, check_first_send: Callable[[], None] | None = None,
    ) -> tuple[SendOutcome, str | None]: ...


class _SeenEntry(TypedDict):
    closed_at: float
    outcome: _ClosedOutcome
    sent_refs: dict[str, str]
    # Older entries use closed_at for all their references.
    sent_at: NotRequired[dict[str, float]]


class _ReceiptFields(TypedDict):
    envelope_id: str
    outcome: _Outcome
    ts: int
    parts_sent: int
    parts_total: int
    byte_length: int
    ack_published: bool


class SeenStateError(RuntimeError):
    """The sender could not load or commit the state needed for replay safety."""


class OutboxCheckpointError(RuntimeError):
    """The subscriber could not establish a cold-start replay point."""


class OutboundReceiptError(RuntimeError):
    """An outcome receipt could not be written within the retry window."""


class _StaleBeforeSend(Exception):
    """The first bridge attempt would start after the envelope's deadline."""


@dataclass(frozen=True, slots=True)
class OutboundCompletion:
    """A terminal outcome and the input frames it covers.

    The subscriber can checkpoint these frames once receipt_written is true
    and all earlier frames are also complete. An ack failure is itself recorded.
    """

    frames: tuple[str, ...] = field(repr=False)
    envelope_id: str
    outcome: _Outcome
    ack_published: bool
    receipt_written: bool
    unwritten_receipt: _ReceiptFields | None = field(default=None, repr=False)
    _frame_generations: tuple[int, ...] = field(default=(), repr=False, compare=False, kw_only=True)


@dataclass(frozen=True, slots=True)
class _Frame:
    id: str = field(repr=False)
    generation: int


@dataclass(slots=True)
class _Batch:
    total: int
    deadline: float
    pause_count: int
    parts: dict[int, RelayEnvelope] = field(default_factory=dict)
    frames: list[_Frame] = field(default_factory=list, repr=False)
    outcome: _ClosedOutcome | None = None


@dataclass(slots=True)
class _PartAttempts:
    first_at: float | None = None


@dataclass(frozen=True, slots=True)
class _Replay:
    frame: _Frame = field(repr=False)
    envelope: RelayEnvelope
    outcome: _Outcome | None


@dataclass(frozen=True, slots=True)
class _HeldReaction:
    item: RelayReaction
    arrived_at: float
    admit: AdmitReaction


class OutboundRelay:
    """Assemble and send outbox text for one relay group.

    Construction loads and prunes seen state. The subscriber collects verified
    frames and closes due batches while one task settles queued outcomes.
    If seen persistence fails, reopen the sender from disk before resuming.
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
        membership: RelayMembership | None = None,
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
        self._membership = membership
        self._lock = asyncio.Lock()
        self._pending: dict[str, _Batch] = {}
        self._ready: deque[tuple[str, _Batch | _Replay]] = deque()
        self._scheduled: set[str] = set()
        self._work_ready = asyncio.Event()
        self._space_available = asyncio.Event()
        self._seen = _load_seen(self._seen_path)
        self._seen_dirty = False
        self._seen_write_failures: set[str] = set()
        self._reaction_refs: dict[str, tuple[str, float]] = {}
        self._held_reactions: deque[_HeldReaction] = deque(maxlen=_MAX_HELD_REACTIONS)
        self._send_in_flight = False
        self._prune_seen()
        for ident, entry in self._seen.items():
            sent_times = entry.get("sent_at", {})
            for index, ref in entry["sent_refs"].items():
                self._reaction_refs[ref] = ident, sent_times.get(index, entry["closed_at"])

    def lookup_reaction(
        self, item: RelayReaction, *, arrived_at: float, admit: AdmitReaction,
    ) -> ReactionLookup:
        """Match a group reaction or hold it until the current Pam part settles."""
        try:
            size = len(item.emoji.encode("utf-8"))
        except UnicodeEncodeError:
            return "missed"
        if not 1 <= size <= MAX_REACTION_BYTES:
            return "missed"
        match = self._match_reaction(item)
        if match is not None:
            return match
        if not self._send_in_flight:
            return "missed"
        if len(self._held_reactions) == _MAX_HELD_REACTIONS:
            _LOG.info("dropped oldest relay reaction while awaiting a send")
        self._held_reactions.append(_HeldReaction(item, arrived_at, admit))
        return "held"

    def _match_reaction(self, item: RelayReaction) -> MatchedRelayReaction | None:
        entry = self._reaction_refs.get(item.target_ref)
        if entry is None:
            return None
        ident, sent_at = entry
        if sent_at <= self._wall_clock() - _SEEN_RETENTION_SECONDS:
            del self._reaction_refs[item.target_ref]
            return None
        return MatchedRelayReaction(item, ident)

    def _settle_held_reactions(self) -> None:
        while self._held_reactions:
            held = self._held_reactions.popleft()
            match = self._match_reaction(held.item)
            if match is None:
                _LOG.info("dropped relay reaction with no matching outbox message")
            else:
                try:
                    held.admit(match, held.arrived_at)
                except Exception as exc:
                    _LOG.warning("held Pam relay reaction admission failed (%s)", type(exc).__name__)

    @property
    def next_deadline(self) -> float | None:
        """Earliest pending part deadline on the injected monotonic clock."""
        return min((batch.deadline for batch in self._pending.values()), default=None)

    async def accept(
        self, frame_id: str, envelope: RelayEnvelope,
    ) -> tuple[OutboundCompletion, ...]:
        """Collect and settle a text when driving the sender without a subscriber."""
        pause_state = self._pause_state()
        arrived_at = self._clock()
        async with self._lock:
            self._collect(_Frame(frame_id, 0), envelope, arrived_at, pause_state)
            return await self._drain_ready()

    async def expire(self) -> tuple[OutboundCompletion, ...]:
        """Close and settle due batches when driving the sender directly."""
        async with self._lock:
            self._expire_due(self._clock())
            self._prune_seen()
            return await self._drain_ready()

    def _pause_state(self) -> tuple[bool, int]:
        membership = self._membership
        return (membership.paused, membership.pause_count) if membership is not None else (False, 0)

    def _collect(
        self, frame: _Frame, envelope: RelayEnvelope, arrived_at: float,
        pause_state: tuple[bool, int],
    ) -> None:
        if envelope.kind != "text":
            raise ValueError("outbound sender requires a verified text envelope")
        self._expire_due(arrived_at)
        ident = envelope.id
        seen = self._seen.get(ident)
        if ident in self._scheduled:
            self._enqueue(ident, _Replay(frame, envelope, None))
            return
        cutoff = self._wall_clock() - _SEEN_RETENTION_SECONDS
        if (seen is not None and seen["closed_at"] > cutoff) or ident in self._seen_write_failures:
            self._enqueue(ident, _Replay(frame, envelope, self._replay_outcome(seen)))
            return

        index, total = envelope.part
        paused_at_arrival, pause_count = pause_state
        batch = self._pending.get(ident)
        if batch is None:
            batch = _Batch(total, arrived_at + _PART_WAIT_SECONDS, pause_count)
            self._pending[ident] = batch
        batch.frames.append(frame)
        if paused_at_arrival or self._paused_since(batch.pause_count):
            batch.parts.setdefault(index, envelope)
            self._schedule(ident, "paused")
        elif index not in batch.parts:
            if total != batch.total:
                _LOG.warning("Pam relay parts disagree on their total")
                self._schedule(ident, "failed")
            else:
                batch.parts[index] = envelope
                if len(batch.parts) == batch.total:
                    self._schedule(ident)

    def _expire_due(self, cutoff: float) -> None:
        for ident, batch in tuple(self._pending.items()):
            if batch.deadline <= cutoff:
                self._schedule(ident)

    def _schedule(self, ident: str, outcome: _ClosedOutcome | None = None) -> None:
        batch = self._pending.pop(ident)
        batch.outcome = outcome
        self._scheduled.add(ident)
        self._enqueue(ident, batch)

    def _enqueue(self, ident: str, work: _Batch | _Replay) -> None:
        self._ready.append((ident, work))
        self._work_ready.set()

    @property
    def _full(self) -> bool:
        # Unassembled IDs also occupy a waiting slot so expiry can enqueue
        # them even when the reader has reached capacity.
        return len(self._pending) + len(self._ready) >= _MAX_WAITING_IDS

    async def _wait_for_space(self) -> None:
        if self._full:
            self._space_available.clear()
            await self._space_available.wait()

    async def _wait_for_work(self) -> None:
        if not self._ready:
            self._work_ready.clear()
            await self._work_ready.wait()

    async def _drain_ready(self) -> tuple[OutboundCompletion, ...]:
        completed = []
        while self._ready:
            completed.append(await self._settle_next())
        return tuple(completed)

    @staticmethod
    def _replay_outcome(seen: _SeenEntry | None) -> _Outcome:
        return "duplicate" if seen is not None and seen["outcome"] == "sent" else "late"

    async def _settle_next(self) -> OutboundCompletion:
        self._prune_seen()
        ident, work = self._ready.popleft()
        self._space_available.set()
        if isinstance(work, _Replay):
            if self._seen_dirty:
                # Direct callers may try again after a seen write failure.
                # Make the state durable before publishing any duplicate ack.
                self._write_seen(self._seen)
            outcome = work.outcome or self._replay_outcome(self._seen.get(ident))
            return await self._receipt(
                ident, (work.frame,), outcome, (work.envelope,),
                parts_total=work.envelope.part[1], parts_sent=0,
            )
        try:
            if work.outcome is not None:
                return await self._close(ident, work, work.outcome, 0, {})
            return await self._send(ident, work)
        finally:
            self._scheduled.remove(ident)

    def _discard_pending(self) -> None:
        self._pending.clear()
        self._ready.clear()
        self._scheduled.clear()

    def _paused_since(self, pause_count: int) -> bool:
        membership = self._membership
        return membership is not None and (membership.paused or membership.pause_count != pause_count)

    async def _send(self, ident: str, batch: _Batch) -> OutboundCompletion:
        oldest_ts = min(part.ts for part in batch.parts.values())
        membership = self._membership
        if self._guard.tripped or self._paused_since(batch.pause_count):
            return await self._close(ident, batch, "paused", 0, {})
        if self._wall_clock() * 1000 - oldest_ts > _MAX_SEND_AGE_MS:
            return await self._close(ident, batch, "stale", 0, {})

        started = False

        def check_first_send(retrying: bool) -> None:
            nonlocal started
            if retrying:
                # A second callback within the same send follows a bridge attempt.
                started = True
            if not started and self._wall_clock() * 1000 - oldest_ts > _MAX_SEND_AGE_MS:
                raise _StaleBeforeSend

        parts_sent = 0
        sent_parts: dict[str, tuple[str, float]] = {}
        incomplete_outcome: _ClosedOutcome = "partial" if len(batch.parts) < batch.total else "failed"
        for index, part in sorted(batch.parts.items()):
            attempts = _PartAttempts()
            while True:
                if membership is not None:
                    withheld = await self._wait_for_membership(
                        membership, batch.pause_count, oldest_ts, started=started,
                        started_expiry=incomplete_outcome,
                    )
                    if withheld is not None:
                        return await self._close(ident, batch, withheld, parts_sent, sent_parts)
                if not await self._guard.allows_send():
                    return await self._close(ident, batch, "paused", parts_sent, sent_parts)
                try:
                    delivery = await self._send_part(
                        ident, part.text, str(index), sent_parts, check_first_send, attempts,
                    )
                except _StaleBeforeSend:
                    return await self._close(ident, batch, "stale", 0, {})
                except SeenStateError:
                    raise
                except RelaySendBlocked:
                    # A group update or expiry won the race for the adapter lock.
                    # Refresh only after the adapter has released that lock.
                    if membership is not None:
                        continue
                    delivery = SendOutcome.FAILED
                except Exception:
                    _LOG.warning("Pam relay send failed")
                    delivery = SendOutcome.FAILED
                break
            started = True
            if delivery is SendOutcome.DELIVERED:
                self._guard.record_sent()
                parts_sent += 1
            if delivery in (SendOutcome.DELIVERED, SendOutcome.PARTIAL):
                incomplete_outcome = "partial"
                if len(batch.parts) > 1:
                    # Preserve accumulated references before attempting another part.
                    self._record_seen(ident, "partial", sent_parts, retry_on_error=True)
        outcome = "sent" if parts_sent == batch.total else incomplete_outcome
        return await self._close(ident, batch, outcome, parts_sent, sent_parts)

    async def _send_part(
        self, ident: str, text: str, index: str, sent_parts: dict[str, tuple[str, float]],
        check_first_send: Callable[[bool], None], attempts: _PartAttempts,
    ) -> SendOutcome:
        callback_at: float | None = None

        def check_send() -> None:
            nonlocal callback_at
            retrying = callback_at is not None
            # Only a retry proves the earlier callback led to a bridge call
            # if the adapter then raises RelaySendBlocked.
            if retrying and attempts.first_at is None:
                attempts.first_at = callback_at
            check_first_send(retrying)
            if not retrying:
                callback_at = self._wall_clock()

        self._send_in_flight = True
        try:
            started_at = self._wall_clock()
            delivery, reference = await self._channel.send_relay(
                text, check_first_send=check_send,
            )
            if reference is not None:
                sent_at = attempts.first_at
                if sent_at is None:
                    sent_at = callback_at if callback_at is not None else started_at
                self._reaction_refs[reference] = ident, sent_at
                sent_parts[index] = reference, sent_at
            return delivery
        finally:
            self._send_in_flight = False
            self._settle_held_reactions()

    async def _wait_for_membership(
        self, membership: RelayMembership, pause_count: int, oldest_ts: int, *, started: bool,
        started_expiry: _ClosedOutcome,
    ) -> _ClosedOutcome | None:
        # An envelope is stale once its age exceeds 240 s. Allow the boundary
        # millisecond, as on the immediate send path.
        deadline = (oldest_ts + _MAX_SEND_AGE_MS + 1) / 1000
        expired = started_expiry if started else "stale"
        backoff = 1.0
        while True:
            if self._paused_since(pause_count):
                return "paused"
            if not membership.startup_passed:
                return "failed"
            if membership.can_send():
                if not started and self._wall_clock() * 1000 - oldest_ts > _MAX_SEND_AGE_MS:
                    return "stale"
                return None
            remaining = deadline - self._wall_clock()
            if remaining <= 0:
                return expired
            try:
                async with asyncio.timeout(remaining):
                    status = await membership.check()
                    if status == "paused" or self._paused_since(pause_count):
                        return "paused"
                    if membership.can_send():
                        continue
                    remaining = deadline - self._wall_clock()
                    if remaining > 0:
                        await asyncio.sleep(min(backoff, remaining))
            except TimeoutError:
                return "paused" if self._paused_since(pause_count) else expired
            backoff = min(2 * backoff, _MAX_MEMBERSHIP_BACKOFF)

    async def _close(
        self, ident: str, batch: _Batch, outcome: _ClosedOutcome, parts_sent: int,
        sent_parts: dict[str, tuple[str, float]],
    ) -> OutboundCompletion:
        self._record_seen(ident, outcome, sent_parts)
        return await self._receipt(
            ident, tuple(batch.frames), outcome, tuple(batch.parts.values()),
            parts_total=batch.total, parts_sent=parts_sent,
        )

    def _record_seen(
        self, ident: str, outcome: _ClosedOutcome, sent_parts: dict[str, tuple[str, float]],
        *, retry_on_error: bool = False,
    ) -> None:
        closed_at = self._wall_clock()
        entry: _SeenEntry = {
            "closed_at": closed_at, "outcome": outcome,
            "sent_refs": {index: ref for index, (ref, _) in sent_parts.items()},
        }
        sent_times = {
            index: sent_at for index, (_, sent_at) in sent_parts.items() if sent_at != closed_at
        }
        if sent_times:
            entry["sent_at"] = sent_times
        self._seen[ident] = entry
        self._seen_dirty = True
        live = self._live_seen(closed_at)
        try:
            self._write_seen(live)
        except SeenStateError:
            self._seen_write_failures.add(ident)
            if retry_on_error:
                # A transient failure can still leave the accepted part's
                # reference durable. Stop this run even if the retry succeeds.
                with suppress(SeenStateError):
                    self._write_seen(live)
            raise

    async def _receipt(
        self, ident: str, frames: tuple[_Frame, ...], outcome: _Outcome,
        parts: tuple[RelayEnvelope, ...], *, parts_total: int, parts_sent: int,
    ) -> OutboundCompletion:
        ack = outcome in ("sent", "duplicate") and await self._publish_ack(ident)
        fields = _ReceiptFields(
            envelope_id=ident, outcome=outcome, ts=min(part.ts for part in parts),
            parts_sent=parts_sent, parts_total=parts_total,
            byte_length=sum(len(part.text.encode("utf-8")) for part in parts),
            ack_published=ack,
        )
        written = self._write_receipt(fields)
        return OutboundCompletion(
            tuple(frame.id for frame in frames), ident, outcome, ack, written,
            None if written else fields,
            _frame_generations=tuple(frame.generation for frame in frames),
        )

    def _write_receipt(self, fields: _ReceiptFields) -> bool:
        return self._receipts.outbound(**fields)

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
        live: dict[str, _SeenEntry] = {}
        for ident, entry in self._seen.items():
            if entry["closed_at"] <= cutoff:
                continue
            sent_times = entry.get("sent_at", {})
            expired = {index for index, sent_at in sent_times.items() if sent_at <= cutoff}
            if expired:
                entry = {
                    "closed_at": entry["closed_at"], "outcome": entry["outcome"],
                    "sent_refs": {
                        index: ref for index, ref in entry["sent_refs"].items() if index not in expired
                    },
                }
                remaining = {index: sent_at for index, sent_at in sent_times.items() if index not in expired}
                if remaining:
                    entry["sent_at"] = remaining
            live[ident] = entry
        return live

    def _prune_seen(self) -> None:
        now = self._wall_clock()
        seen = self._live_seen(now)
        if seen != self._seen:
            self._write_seen(seen)
        cutoff = now - _SEEN_RETENTION_SECONDS
        self._reaction_refs = {
            ref: entry for ref, entry in self._reaction_refs.items() if entry[1] > cutoff
        }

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
            self._seen_dirty = False
            return
        raise SeenStateError("could not persist Pam relay seen state")


class OutboxSubscriber:
    """Consume Pam's stream independently of event intake and its recorder.

    The sender must be constructed before starting the subscription so its seen
    state is already loaded. The presence callbacks receive metadata only.
    ``on_ack(ref, ts)`` runs for each verified ack. ``on_text(id, ts)`` runs
    for every verified text part, before assembly and the send-time checks.
    """

    def __init__(
        self,
        sender: OutboundRelay,
        receiver: EnvelopeReceiver,
        checkpoint: OffsetCheckpoint,
        *,
        base_url: str,
        token: str,
        stream: EventStream | None = None,
        on_ack: Callable[[str, int], Awaitable[None]] | None = None,
        on_text: Callable[[str, int], Awaitable[None]] | None = None,
        seed_checkpoint: Callable[[str], bool] | None = None,
        confirm_checkpoint: Callable[[], bool] | None = None,
        clock: Callable[[], float] = time,
        mono_clock: Callable[[], float] = monotonic,
        timeout_ctx: Callable[[float], AbstractAsyncContextManager[Any]] = asyncio.timeout,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        liveness_deadline: float = 135.0,
    ) -> None:
        self._sender = sender
        self._receiver = receiver
        self._checkpoint = checkpoint
        self._on_ack = on_ack
        self._on_text = on_text
        self._clock = clock
        self._mono_clock = mono_clock
        self._timeout_ctx = timeout_ctx
        initial_offset = checkpoint.read()
        if initial_offset is None and seed_checkpoint is not None:
            initial_offset = str(int(clock()) - MAX_FUTURE_MS // 1000)
            if not seed_checkpoint(initial_offset):
                raise OutboxCheckpointError("could not establish Pam relay outbox checkpoint")
        elif initial_offset is not None and confirm_checkpoint is not None:
            # A restart after a failed directory sync can still see the file.
            if not confirm_checkpoint():
                raise OutboxCheckpointError("could not establish Pam relay outbox checkpoint")
        self._has_resume_point = initial_offset is not None
        if stream is None:
            stream = NtfyEventStream(base_url, OUTBOX, token=token, trust_env=False)
        self._stream = ResumableEventStream(
            stream, initial_offset=initial_offset, clock=clock, mono_clock=mono_clock,
            timeout_ctx=timeout_ctx, sleep=sleep, liveness_deadline=liveness_deadline,
        )
        self._frames: OrderedDict[str, bool] = OrderedDict()
        self._generation = 0
        self._ready_offset: str | None = None

    async def run(self) -> None:
        """Own the stream and serial sender until cancellation or failure."""
        reader = asyncio.create_task(self._run_reader())
        sender = asyncio.create_task(self._run_sender())
        tasks = (reader, sender)
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in tasks:
                if task.done():
                    task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._sender._discard_pending()

    async def _run_sender(self) -> None:
        while True:
            await self._sender._wait_for_work()
            completion = await self._sender._settle_next()
            if completion.unwritten_receipt is not None:
                await self._retry_receipt(completion.unwritten_receipt)
            self._finish(completion)

    async def _retry_receipt(self, fields: _ReceiptFields) -> None:
        deadline = self._mono_clock() + _RECEIPT_TIMEOUT_SECONDS
        while True:
            delay = min(_RECEIPT_RETRY_SECONDS, deadline - self._mono_clock())
            try:
                async with self._timeout_ctx(max(0, delay)):
                    await asyncio.Future()
            except TimeoutError:
                pass
            if self._sender._write_receipt(fields):
                return
            if self._mono_clock() >= deadline:
                raise OutboundReceiptError("could not write Pam relay outcome receipt within 60 seconds")

    async def _run_reader(self) -> None:
        messages = self._stream.messages(on_subscribe=self._reset_frames)
        read: asyncio.Task[dict] | None = None
        try:
            while True:
                self._sender._expire_due(self._mono_clock())
                deadline = self._sender.next_deadline
                if not self._sender._full and read is None:
                    read = asyncio.create_task(anext(messages))
                part_timeout = (
                    nullcontext() if deadline is None
                    else self._timeout_ctx(max(0, deadline - self._mono_clock()))
                )
                try:
                    async with part_timeout:
                        if read is None:
                            await self._sender._wait_for_space()
                            continue
                        # The part deadline must leave the subscription and
                        # its liveness timer running on the same read.
                        raw = await asyncio.shield(read)
                except TimeoutError:
                    if deadline is None:
                        raise
                    if read is None or not read.done():
                        continue
                    raw = read.result()
                read = None
                await self._receive(raw)
        finally:
            if read is not None:
                read.cancel()
                await asyncio.gather(read, return_exceptions=True)
            await messages.aclose()

    def _reset_frames(self) -> None:
        # Rebuild cursor order from the new connection, including when the
        # server falls back to retention replay. Pending parts remain in the
        # sender, whose completions may also refer to the old connection.
        self._generation += 1
        self._frames.clear()
        self._ready_offset = None

    async def _receive(self, raw: dict) -> None:
        pause_state = self._sender._pause_state()
        frame_id = raw.get("id")
        if not isinstance(frame_id, str) or not frame_id:
            return
        frame = _Frame(frame_id, self._generation)
        if not self._has_resume_point:
            # A disconnect or process stop before the first completed frame
            # needs retention replay to recover the observed backlog.
            if not self._checkpoint.write(RETENTION_REPLAY_SINCE):
                raise OutboxCheckpointError("could not establish Pam relay outbox checkpoint")
            self._stream.set_offset(RETENTION_REPLAY_SINCE)
            self._has_resume_point = True
        self._frames.setdefault(frame_id, False)
        arrived_at = self._mono_clock()
        now = self._clock()
        envelope = await self._receiver.receive(
            OUTBOX, raw.get("message"), now_ms=int(now * 1000),
            day=datetime.fromtimestamp(now).date(),
        )
        if envelope is not None and envelope.kind == "text":
            if self._on_text is not None:
                await self._on_text(envelope.id, envelope.ts)
            self._sender._collect(frame, envelope, arrived_at, pause_state)
            return
        if envelope is not None and envelope.kind == "ack" and self._on_ack is not None:
            await self._on_ack(envelope.ref, envelope.ts)
        # Discards and verified acks have no outbound outcome receipt.
        self._frames[frame_id] = True
        self._checkpoint_prefix()

    def _finish(self, completion: OutboundCompletion) -> None:
        for frame_id, generation in zip(completion.frames, completion._frame_generations, strict=True):
            if generation == self._generation and frame_id in self._frames:
                self._frames[frame_id] = True
        self._checkpoint_prefix()

    def _checkpoint_prefix(self) -> None:
        while self._frames and next(iter(self._frames.values())):
            self._ready_offset, _ = self._frames.popitem(last=False)
        if self._ready_offset is not None and self._checkpoint.write(self._ready_offset):
            self._stream.set_offset(self._ready_offset)
            self._ready_offset = None


def _load_seen(path: Path) -> dict[str, _SeenEntry]:
    try:
        seen = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(seen, dict):
            raise ValueError
        for ident, entry in seen.items():
            if (
                str(UUID(ident, version=4)) != ident
                or not isinstance(entry, dict)
                or set(entry) - {"closed_at", "outcome", "sent_refs", "sent_at"}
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
            sent_times = entry.get("sent_at", {})
            if not isinstance(sent_times, dict) or any(
                index not in entry["sent_refs"]
                or type(sent_at) not in (int, float)
                or not math.isfinite(sent_at)
                for index, sent_at in sent_times.items()
            ):
                raise ValueError
        return seen
    except FileNotFoundError:
        return {}
    except (OSError, KeyError, ValueError, TypeError, OverflowError, RecursionError):
        pass
    raise SeenStateError("could not load Pam relay seen state")
