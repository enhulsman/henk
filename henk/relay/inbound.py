"""Publish the dispatcher's inbound relay queue and send its fixed notices."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from time import monotonic
from typing import Literal, Protocol

import httpx

from henk.app import MatchedRelayReaction, RelayQueue
from henk.audit.logger import AuditLog
from henk.audit.relay import RelayReceipts
from henk.channel.base import NotRelayable, RelayMembershipChanged, RelayMessage, SendOutcome
from henk.relay.envelope import INBOX, EnvelopeError, build_envelope, serialize_envelope
from henk.relay.membership import RelayMembership, RelaySendBlocked
from henk.relay.presence import RelayPresence

logger = logging.getLogger(__name__)

_MAX_WAIT = 600
_MAX_BACKOFF = 30
_PublishOutcome = Literal["published", "paused", "lost"]
_Notice = Literal["not_passed", "lost"]
_NOTICES: dict[_Notice, tuple[str, int]] = {
    "not_passed": (
        "Not passed to Pam: I only pass plain text up to about 1,800 characters. "
        "Send it again as text, in shorter pieces.",
        60,
    ),
    "lost": (
        "One message could not be passed to Pam and is lost. Send it again later.",
        600,
    ),
}


class _RelayChannel(Protocol):
    async def send_relay(
        self, text: str, *, check_first_send: Callable[[], None] | None = None,
    ) -> tuple[SendOutcome, str | None]: ...


class _InboundReceipts(RelayReceipts):
    """Schedule a notice for losses recorded by either the dispatcher or the worker."""

    def __init__(self, audit: AuditLog | None, on_loss: Callable[[], None]) -> None:
        super().__init__(audit)
        self._on_loss = on_loss

    def inbound(
        self,
        *,
        outcome: str,
        envelope_id: str | None = None,
        kind: str | None = None,
        ref: str | None = None,
        byte_length: int | None = None,
    ) -> bool:
        written = super().inbound(
            outcome=outcome, envelope_id=envelope_id, kind=kind, ref=ref,
            byte_length=byte_length,
        )
        if outcome == "lost":
            self._on_loss()
        return written


class InboundRelay:
    """One publisher for the bounded queue owned by Dispatcher."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        channel: _RelayChannel,
        *,
        base_url: str,
        token: str,
        key: bytes,
        audit: AuditLog | None,
        timeout: float = 10.0,
        clock: Callable[[], float] = monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        membership: RelayMembership | None = None,
        presence: RelayPresence | None = None,
    ) -> None:
        if not isinstance(key, bytes) or len(key) != 32:
            raise ValueError("invalid relay key")
        self._client = client
        self._channel = channel
        self._url = f"{base_url.rstrip('/')}/{INBOX}"
        self._headers = {"Authorization": f"Bearer {token}"} if token else {}
        self._key = key
        self._timeout = timeout
        self._clock = clock
        self._sleep = sleep
        self._membership = membership
        self._presence = presence
        self._notice_tasks: dict[_Notice, asyncio.Task[bool]] = {}
        self._last_notice: dict[_Notice, float] = {}
        self._lost_pending = asyncio.Event()
        self.receipts: RelayReceipts = _InboundReceipts(
            audit, lambda: self._schedule_notice("lost")
        )

    def membership_changed(self, item: RelayMembershipChanged) -> None:
        """Dispatch invalidates permission before returning to the receive loop."""
        if self._membership is not None:
            self._membership.invalidate()

    def not_relayable(self, item: NotRelayable) -> None:
        """Record a refusal synchronously and schedule its fixed group line."""
        self.receipts.inbound(outcome="not_relayed")
        self._schedule_notice("not_passed")

    async def run(self, queue: RelayQueue) -> None:
        """Drain in order until cancelled. Stop intake before cancelling this worker."""
        pending_loss_worker = (
            asyncio.create_task(self._retry_pending_loss(self._membership))
            if self._membership is not None else None
        )
        try:
            while True:
                item, waited = await queue.get_waited()
                try:
                    await self._publish_item(item, waited)
                finally:
                    queue.task_done()
                    del item
        finally:
            if pending_loss_worker is not None:
                pending_loss_worker.cancel()
                await asyncio.gather(pending_loss_worker, return_exceptions=True)
            self.shutdown(queue)
            await asyncio.gather(*self._notice_tasks.values())

    async def _publish_item(self, item: RelayMessage | MatchedRelayReaction, waited: float) -> None:
        arrived_at = self._clock() - waited
        if self._membership is not None and self._membership.was_paused_since(arrived_at):
            self._record_item(item, "paused")
            return

        # The hold counts from arrival at Henk: `waited` is the time the item
        # spent in the queue, behind the head included. The Signal timestamp
        # plays no part, so late delivery or a phone clock that is off costs
        # no waiting time.
        if waited >= _MAX_WAIT:
            self._record_item(item, "lost")
            return
        deadline = arrived_at + _MAX_WAIT

        if isinstance(item, MatchedRelayReaction):
            ts, kind, text, ref = item.reaction.timestamp, "reaction", item.reaction.emoji, item.ref
            text_presence, channel_ref = None, None
        else:
            ts, kind, text, ref = item.timestamp, "text", item.text, ""
            text_presence, channel_ref = self._presence, item.channel_ref

        try:
            envelope = build_envelope(INBOX, self._key, ts=ts, kind=kind, text=text, ref=ref)
            body = serialize_envelope(envelope).encode("utf-8")
        except EnvelopeError:
            if kind == "text":
                self.not_relayable(NotRelayable())
            else:
                logger.info("dropped invalid Pam relay reaction")
            return

        outcome: _PublishOutcome = "lost"
        try:
            outcome = await self._publish_until(
                body, arrived_at, deadline, envelope.id, channel_ref, text_presence=text_presence,
            )
        finally:
            if text_presence is not None:
                if text_presence.publishing_text_acknowledged:
                    outcome = "published"
                text_presence.finish_text(published=outcome == "published")
            elif kind == "reaction" and outcome == "published" and self._presence is not None:
                self._presence.published(envelope.id, kind="reaction")
            self._record_item(item, outcome, envelope.id)

    async def _publish_until(
        self, body: bytes, arrived_at: float, deadline: float,
        ident: str, channel_ref: str | None,
        *, text_presence: RelayPresence | None,
    ) -> _PublishOutcome:
        backoff = 1.0
        said = False
        membership = self._membership
        started = False
        while (remaining := deadline - self._clock()) > 0:
            if text_presence is not None and text_presence.publishing_text_acknowledged:
                return "published"
            try:
                async with asyncio.timeout(remaining):
                    if membership is not None:
                        status = await membership.check()
                        if status == "paused" or membership.was_paused_since(arrived_at):
                            return "paused"
                    if (membership is None or membership.startup_passed) and self._clock() < deadline:
                        if text_presence is not None and not started:
                            text_presence.begin_text(ident, channel_ref)
                            started = True
                        response = await self._client.post(
                            self._url, content=body, headers=self._headers,
                            timeout=self._timeout, follow_redirects=False,
                        )
                        response.raise_for_status()
                        return "published"
            except Exception as exc:  # noqa: BLE001
                if text_presence is not None and text_presence.publishing_text_acknowledged:
                    return "published"
                # Transport exceptions may include the request or response body:
                # say why once per message, by status or class alone.
                if not said:
                    said = True
                    if isinstance(exc, httpx.HTTPStatusError):
                        reason = f"HTTP {exc.response.status_code}"
                    else:
                        reason = type(exc).__name__
                    logger.warning("inbound Pam relay publish failed, retrying (%s)", reason)
            remaining = deadline - self._clock()
            if remaining > 0:
                await self._sleep(min(backoff, remaining))
                if membership is not None and membership.was_paused_since(arrived_at):
                    return "paused"
            backoff = min(2 * backoff, _MAX_BACKOFF)
        return "lost"

    def shutdown(self, queue: RelayQueue) -> None:
        """Record waiting items as lost and schedule the notice.

        The wiring calls this after intake has stopped, even if `run()` never started.
        """
        while True:
            try:
                item = queue.get_nowait()
            except asyncio.QueueEmpty:
                return
            try:
                self._record_item(item, "lost")
            finally:
                queue.task_done()

    def _record_item(
        self, item: RelayMessage | MatchedRelayReaction, outcome: _PublishOutcome,
        envelope_id: str | None = None,
    ) -> None:
        if isinstance(item, MatchedRelayReaction):
            kind, ref, byte_length = "reaction", item.ref, None
        else:
            kind, ref, byte_length = "text", None, len(item.text.encode("utf-8"))
        if outcome == "lost":
            logger.warning("inbound Pam relay %s lost", kind)
        self.receipts.inbound(
            outcome=outcome, envelope_id=envelope_id, kind=kind, ref=ref, byte_length=byte_length,
        )

    def _schedule_notice(self, line: _Notice) -> None:
        if line == "lost" and self._lost_pending.is_set():
            return
        pending = self._notice_tasks.get(line)
        if pending is not None and not pending.done():
            return
        _, interval = _NOTICES[line]
        last = self._last_notice.get(line)
        if last is None or self._clock() - last >= interval:
            self._notice_tasks[line] = asyncio.create_task(self._attempt_notice(line))

    async def _retry_pending_loss(self, membership: RelayMembership) -> None:
        backoff = 1.0
        while True:
            await self._lost_pending.wait()
            last = self._last_notice.get("lost")
            if last is not None:
                delay = last + _NOTICES["lost"][1] - self._clock()
                if delay > 0:
                    await asyncio.sleep(delay)
                    continue
            await membership.wait_for_send_permission(backoff)
            task = asyncio.create_task(self._attempt_notice("lost"))
            self._notice_tasks["lost"] = task
            if await asyncio.shield(task):
                backoff = 1.0
            else:
                backoff = min(2 * backoff, _MAX_BACKOFF)

    async def _attempt_notice(self, line: _Notice) -> bool:
        delivered = await self._send_notice(line)
        if line == "lost" and self._membership is not None and self._membership.startup_passed:
            if delivered:
                self._lost_pending.clear()
            else:
                self._lost_pending.set()
        return delivered

    async def _send_notice(self, line: _Notice) -> bool:
        text, _ = _NOTICES[line]
        membership = self._membership
        if membership is not None:
            if not membership.startup_passed or membership.paused:
                return False
            if await membership.check() != "allowed" or not membership.can_send():
                return False
        started = self._clock()
        try:
            outcome, _ = await self._channel.send_relay(text)
        except RelaySendBlocked:
            return False
        except Exception:
            outcome = SendOutcome.FAILED
        # A send can wait behind other work on the adapter. Count a loss
        # notice's cooldown from its result so that wait cannot shorten it.
        self._last_notice[line] = self._clock() if line == "lost" else started
        if outcome is not SendOutcome.DELIVERED:
            logger.warning("inbound Pam relay notice failed (%s)", line)
        self.receipts.notice(
            line=line, outcome="sent" if outcome is SendOutcome.DELIVERED else "failed",
        )
        return outcome is SendOutcome.DELIVERED
