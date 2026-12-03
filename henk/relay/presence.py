"""Track what Pam has accepted and when Henk should say she is not answering."""

from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from time import monotonic
from typing import Literal, Protocol

from henk.audit.relay import RelayReceipts
from henk.channel.acknowledge import OwnerAcknowledgement
from henk.channel.base import SendOutcome
from henk.relay.envelope import MAX_AGE_MS, MAX_FUTURE_MS
from henk.relay.membership import RelayMembership, RelaySendBlocked

logger = logging.getLogger(__name__)

NOT_ANSWERING = "Pam is not answering right now. Your messages wait up to 72 hours."
_MAX_HELD = 500
_HOLD_SECONDS = MAX_AGE_MS / 1000
_TEXT_ID_SECONDS = (MAX_AGE_MS + MAX_FUTURE_MS) / 1000
_NOTICE_RETRY_SECONDS = 600
_MAX_MEMBER_BACKOFF = 30
_Kind = Literal["text", "reaction"]


class _RelayChannel(Protocol):
    async def send_relay(
        self, text: str, *, check_first_send: Callable[[], None] | None = None,
    ) -> tuple[SendOutcome, str | None]: ...


class _NoticeCancelled(Exception):
    """A held ack ended the period before the notice reached the bridge."""


@dataclass
class _Held:
    kind: _Kind
    channel_ref: str | None = field(repr=False)
    expires_at: float
    ack_due: float | None


@dataclass
class _Publishing:
    ident: str = field(repr=False)
    kind: _Kind
    channel_ref: str | None = field(repr=False)
    acknowledged: bool = False


@dataclass
class _PendingNotice:
    retry_at: float
    cancelled: asyncio.Event = field(default_factory=asyncio.Event)


class RelayPresence:
    """Consume publication metadata and authenticated callbacks for one relay.

    Metadata is applied in arrival order on the event loop. The notice worker
    and bounded read receipt tasks can wait on the bridge independently of the
    inbox publisher and outbox reader.
    """

    def __init__(
        self,
        channel: _RelayChannel,
        receipts: RelayReceipts,
        *,
        acknowledgement: OwnerAcknowledgement | None,
        membership: RelayMembership,
        ack_timeout_seconds: float = 60,
        silence_minutes: float = 7,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self._channel = channel
        self._receipts = receipts
        self._acknowledgement = acknowledgement
        self._membership = membership
        self._ack_timeout = ack_timeout_seconds
        self._silence_seconds = silence_minutes * 60
        self._clock = clock
        self._held: OrderedDict[str, _Held] = OrderedDict()
        self._publishing: _Publishing | None = None
        self._text_ids: OrderedDict[str, float] = OrderedDict()
        self._latest_text_ts = -1
        self._unanswered = 0
        self._last_life: float | None = None
        self._in_period = False
        self._pending_notice: _PendingNotice | None = None
        self._wake = asyncio.Event()
        self._receipt_tasks: set[asyncio.Task[None]] = set()

    @property
    def unanswered(self) -> int:
        return self._unanswered

    @property
    def last_life(self) -> float | None:
        return self._last_life

    @property
    def in_period(self) -> bool:
        return self._in_period

    @property
    def held_count(self) -> int:
        return len(self._held)

    def begin_publish(self, ident: str, *, kind: _Kind, channel_ref: str | None) -> None:
        """Expose the serial publisher's in-flight id to the ack callback."""
        if len(self._held) == _MAX_HELD:
            self._held.popitem(last=False)
        self._publishing = _Publishing(ident, kind, channel_ref if kind == "text" else None)

    @property
    def publishing_acknowledged(self) -> bool:
        """An authenticated ack also confirms acceptance when the POST response is lost."""
        return self._publishing is not None and self._publishing.acknowledged

    def finish_publish(self, *, published: bool) -> None:
        item, self._publishing = self._publishing, None
        if published and item is not None and not item.acknowledged:
            self.published(item.ident, kind=item.kind, channel_ref=item.channel_ref)

    def published(self, ident: str, *, kind: _Kind, channel_ref: str | None = None) -> None:
        """Hold only metadata after publication. Reactions have no read reference."""
        now = self._clock()
        self._advance(now)
        if ident not in self._held:
            self._held[ident] = _Held(
                kind, channel_ref if kind == "text" else None,
                now + _HOLD_SECONDS, now + self._ack_timeout,
            )
            if len(self._held) + (self._publishing is not None) > _MAX_HELD:
                self._held.popitem(last=False)
        self._wake.set()

    async def on_ack(self, ref: str, ts: int) -> None:
        """Apply an already authenticated ack. Schedule at most one owner receipt."""
        now = self._clock()
        item = self._held.get(ref)
        publishing = self._publishing
        if item is not None and now < item.expires_at:
            self._advance(now)
            del self._held[ref]
            kind, channel_ref = item.kind, item.channel_ref
        elif publishing is not None and publishing.ident == ref and not publishing.acknowledged:
            self._advance(now)
            publishing.acknowledged = True
            kind, channel_ref = publishing.kind, publishing.channel_ref
        else:
            return
        self._last_life = now
        self._in_period = False
        if self._pending_notice is not None:
            self._pending_notice.cancelled.set()
            self._pending_notice = None
        if kind == "text" and ts >= self._latest_text_ts:
            self._unanswered += 1
        if self._acknowledgement is not None and channel_ref is not None:
            task = asyncio.create_task(self._acknowledgement.receipt(channel_ref))
            self._receipt_tasks.add(task)
            task.add_done_callback(self._receipt_tasks.discard)
        self._wake.set()

    async def on_text(self, ident: str, ts: int) -> None:
        """Every authenticated part refreshes life, including failed or replayed sends."""
        now = self._clock()
        self._advance(now)
        self._last_life = now
        self._latest_text_ts = max(self._latest_text_ts, ts)
        if ident not in self._text_ids:
            self._text_ids[ident] = now + _TEXT_ID_SECONDS
            self._unanswered = max(0, self._unanswered - 1)
        self._wake.set()

    def _advance(self, now: float) -> None:
        """Expire metadata and consume deadlines, including ones within an open period."""
        while self._held and next(iter(self._held.values())).expires_at <= now:
            self._held.popitem(last=False)
        while self._text_ids and next(iter(self._text_ids.values())) <= now:
            self._text_ids.popitem(last=False)

        silence_due = self._silence_deadline()
        due = silence_due is not None and now > silence_due
        for item in self._held.values():
            if item.ack_due is not None and now >= item.ack_due:
                due = True
                item.ack_due = None
        if due and not self._in_period:
            self._in_period = True
            self._pending_notice = _PendingNotice(retry_at=now)

    def _silence_deadline(self) -> float | None:
        if self._unanswered and self._last_life is not None:
            return self._last_life + self._silence_seconds
        return None

    def _next_deadline(self) -> float | None:
        deadlines = [item.ack_due for item in self._held.values() if item.ack_due is not None]
        if self._held:
            deadlines.append(next(iter(self._held.values())).expires_at)
        if self._text_ids:
            deadlines.append(next(iter(self._text_ids.values())))
        silence_due = self._silence_deadline()
        if not self._in_period and silence_due is not None:
            deadlines.append(silence_due)
        return min(deadlines, default=None)

    async def run(self) -> None:
        """Drive deadlines and issue the waiting line when membership allows it."""
        try:
            while True:
                self._wake.clear()
                now = self._clock()
                self._advance(now)
                pending = self._pending_notice
                if pending is not None and now >= pending.retry_at:
                    await self._wait_for_notice_membership(pending)
                    if self._pending_notice is pending:
                        await self._send_notice(pending)
                    continue

                deadline = self._next_deadline()
                if pending is not None:
                    deadline = pending.retry_at if deadline is None else min(deadline, pending.retry_at)
                wait = None if deadline is None else max(0.000001, deadline - now)
                try:
                    async with asyncio.timeout(wait):
                        await self._wake.wait()
                except TimeoutError:
                    pass
        finally:
            tasks = tuple(self._receipt_tasks)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _wait_for_notice_membership(self, pending: _PendingNotice) -> None:
        membership = self._membership
        backoff = 1.0
        while not pending.cancelled.is_set() and not membership.can_send():
            await membership.check()
            if pending.cancelled.is_set() or membership.can_send():
                return
            waiters = (
                asyncio.create_task(membership.wait_for_send_permission(backoff)),
                asyncio.create_task(pending.cancelled.wait()),
            )
            try:
                await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in waiters:
                    task.cancel()
                await asyncio.gather(*waiters, return_exceptions=True)
            # Keep expiring held metadata while a notice waits for permission.
            self._advance(self._clock())
            backoff = min(2 * backoff, _MAX_MEMBER_BACKOFF)

    async def _send_notice(self, pending: _PendingNotice) -> None:
        def check_period() -> None:
            if self._pending_notice is not pending:
                raise _NoticeCancelled

        try:
            outcome, _ = await self._channel.send_relay(
                NOT_ANSWERING, check_first_send=check_period,
            )
        except (_NoticeCancelled, RelaySendBlocked):
            return
        except Exception:
            outcome = SendOutcome.FAILED
        delivered = outcome is SendOutcome.DELIVERED
        if self._pending_notice is pending:
            if delivered:
                self._pending_notice = None
            else:
                pending.retry_at = self._clock() + _NOTICE_RETRY_SECONDS
        if not delivered:
            logger.warning("inbound Pam relay notice failed (not_answering)")
        self._receipts.notice(
            line="not_answering",
            outcome="sent" if delivered else "failed",
        )
