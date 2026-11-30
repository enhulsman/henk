"""Composition layer for relay and owner traffic from the channel adapter.

This is the run path the security controls actually live in. Without it, the
allowlist, the gate, and the core are unwired islands (scrutiny C3). The
``Dispatcher`` enforces the ordering the specs require:

1. relay items go to the relay before the owner path;
   other inbound items pass the owner allowlist (strangers dropped);
2. while an approval is pending, the message is classified by the gate BEFORE
   normal queueing — an unrelated message fails the pending approval closed and
   is then re-queued as a normal turn (never swallowed);
3. otherwise it is queued for serial processing by the core;
4. only then, with owner acknowledgement enabled, the owner gets a read receipt
   for it (owner-acknowledgement D1). After the allowlist, because this is the
   one line where "this message passed the check" is a fact; after routing,
   because the receipt is awaited inside the receive loop, and a hung one must
   delay at most the *next* message, never the one it acknowledges.

A reaction takes the same allowlist and then goes to the gate and nowhere else
(approval-reactions D3, D4): it is never queued as a turn, whether or not an
approval is pending, and it gets no read receipt.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Callable
from contextlib import aclosing, nullcontext
from dataclasses import dataclass
from time import monotonic
from typing import Literal, Protocol

from henk.agent.core import AgentCore
from henk.audit.relay import RelayReceipts
from henk.channel.acknowledge import OwnerAcknowledgement
from henk.channel.allowlist import AllowlistFilter
from henk.channel.base import (
    ChannelAdapter,
    InboundMessage,
    InboundReaction,
    NotRelayable,
    RelayMembershipChanged,
    RelayMessage,
    RelayReaction,
)
from henk.gate.approval import ApprovalGate, Classification

logger = logging.getLogger("henk.app")
_RELAY_QUEUE_LIMIT = 20
_RelayItem = RelayMessage | RelayReaction | NotRelayable | RelayMembershipChanged


@dataclass(frozen=True)
class MatchedRelayReaction:
    """A reaction bound at admission to the outbox ID it refers to."""

    reaction: RelayReaction
    ref: str


ReactionLookup = MatchedRelayReaction | Literal["held", "missed"]
AdmitReaction = Callable[[MatchedRelayReaction, float], None]


class RelayQueue(asyncio.Queue[RelayMessage | MatchedRelayReaction]):
    """The bounded relay queue, which remembers when each waiting item arrived.

    A taken item still occupies a slot until the worker calls `task_done()`.

    The ten-minute hold counts from arrival at Henk. The Signal timestamp cannot
    stand in for it: a message delivered late, or a phone clock that is off,
    would be declared lost with ntfy healthy. A deferred match supplies its
    original arrival stamp. A refused put leaves no stamp behind.
    """

    def __init__(self, maxsize: int, *, clock: Callable[[], float] = monotonic) -> None:
        super().__init__(maxsize)
        self._clock = clock
        self._arrived: deque[float] = deque()
        self._last_arrived = 0.0

    def full(self) -> bool:
        return self.maxsize > 0 and self._unfinished_tasks >= self.maxsize

    def task_done(self) -> None:
        super().task_done()
        self._wakeup_next(self._putters)

    def put_nowait(
        self, item: RelayMessage | MatchedRelayReaction, *, arrived_at: float | None = None,
    ) -> None:
        super().put_nowait(item)
        self._arrived.append(self._clock() if arrived_at is None else arrived_at)

    def _get(self) -> RelayMessage | MatchedRelayReaction:
        self._last_arrived = self._arrived.popleft()
        return super()._get()

    async def get_waited(self) -> tuple[RelayMessage | MatchedRelayReaction, float]:
        """The next item and the seconds it has waited. For the one worker only."""
        item = await self.get()
        return item, max(0.0, self._clock() - self._last_arrived)


class RelayDispatch(Protocol):
    """Relay services used from the receive loop. Callbacks do no network I/O."""

    receipts: RelayReceipts

    def membership_changed(self, item: RelayMembershipChanged) -> None:
        """Invalidate the last membership read immediately."""
        ...

    def not_relayable(self, item: NotRelayable) -> None: ...

    def lookup_reaction(
        self, item: RelayReaction, *, arrived_at: float, admit: AdmitReaction,
    ) -> ReactionLookup:
        """Resolve now, or hold until the current send settles and call admit on a match."""
        ...


class Dispatcher:
    """Routes relay items first, then applies the owner allowlist and gate."""

    def __init__(
        self,
        allowlist: AllowlistFilter,
        gate: ApprovalGate,
        core: AgentCore,
        *,
        acknowledgement: OwnerAcknowledgement | None = None,
        relay: RelayDispatch | None = None,
    ) -> None:
        self._allowlist = allowlist
        self._gate = gate
        self._core = core
        # The bounded read receipt, or None when `signal.acknowledge_owner` is
        # false (and in every test that predates it): then nothing is sent and
        # routing is exactly as before.
        self._acknowledgement = acknowledgement
        self._relay = relay
        self.relay_queue = RelayQueue(_RELAY_QUEUE_LIMIT)

    def attach_relay(self, relay: RelayDispatch) -> None:
        """Install the relay before the adapter starts producing relay items."""
        self._relay = relay

    async def on_inbound(self, message: InboundMessage | InboundReaction | _RelayItem) -> None:
        if isinstance(message, _RelayItem):
            self._dispatch_relay(message)
            return
        if not self._allowlist.allows(message):
            return  # stranger / group: dropped silently, already logged
        if isinstance(message, InboundReaction):
            # The gate decides whether it answers the pending prompt; with nothing
            # pending it is ignored there. Never `core.submit`: a reaction is not a
            # turn. No receipt: the spec acknowledges messages only.
            classification = self._gate.deliver_reaction(message)
            logger.info("owner reaction classified as %s", classification)
            return
        if self._gate.has_pending():
            # Classify against the pending approval before normal queueing.
            classification, requeue = self._gate.deliver(message.text)
            logger.info("pending-approval message classified as %s", classification)
            if classification is Classification.UNRELATED and requeue:
                # Fail-closed already happened inside deliver(); the message is
                # not an approval, so process it as a normal new turn.
                await self._core.submit(message.text)
        else:
            await self._core.submit(message.text)
        # Every allowlisted message is acknowledged once, whichever way it was
        # routed: an approval keyword and a message that failed an approval closed
        # were both received and accepted. The receipt goes to the owner the
        # adapter was built with; nothing here can name another recipient.
        if self._acknowledgement is not None and message.channel_ref is not None:
            await self._acknowledgement.receipt(message.channel_ref)

    def _dispatch_relay(self, item: _RelayItem) -> None:
        relay = self._relay
        if relay is None:
            logger.warning("dropped relay item with no relay configured")
            return
        if isinstance(item, RelayMembershipChanged):
            relay.membership_changed(item)
            return
        if isinstance(item, NotRelayable):
            relay.not_relayable(item)
            return

        if isinstance(item, RelayReaction):
            arrived_at = self.relay_queue._clock()
            result = relay.lookup_reaction(item, arrived_at=arrived_at, admit=self.admit_relay)
            if result == "missed":
                logger.info("dropped relay reaction with no matching outbox message")
            elif isinstance(result, MatchedRelayReaction):
                self.admit_relay(result, arrived_at)
            return

        self.admit_relay(item)

    def admit_relay(
        self, queued: RelayMessage | MatchedRelayReaction, arrived_at: float | None = None,
    ) -> None:
        """Try bounded admission and record any loss synchronously."""
        relay = self._relay
        assert relay is not None
        try:
            if arrived_at is None:
                self.relay_queue.put_nowait(queued)
            else:
                self.relay_queue.put_nowait(queued, arrived_at=arrived_at)
        except asyncio.QueueFull:
            logger.warning("relay item lost because the queue is full")
            if isinstance(queued, MatchedRelayReaction):
                relay.receipts.inbound(outcome="lost", kind="reaction", ref=queued.ref)
            else:
                relay.receipts.inbound(
                    outcome="lost", kind="text", byte_length=len(queued.text.encode("utf-8"))
                )


class App:
    """Top-level runner: consumes the channel and pumps the core worker.

    When events are enabled a coordinator task runs alongside, feeding debounced
    event turns into the same serial core queue (design D5). When reminders are
    enabled a scheduler task runs alongside too — but unlike the coordinator it
    never enqueues a turn: a due reminder goes straight out through the channel
    adapter, so delivery costs no session and cannot queue behind one. When the
    calendar is enabled the maintenance-window provider refreshes its snapshot in
    its own task, and when events are enabled the hold releaser ticks in another,
    submitting release turns through the coordinator (maintenance-calendar D6, D8).
    Every task is cancelled on shutdown, and the open session is flushed to the
    audit log.

    The tasks are deliberately independent. One of them failing must not stop the
    others: a scheduler that died would otherwise take replies and triage with it,
    and a triage failure would otherwise stop the owner's reminders arriving.
    """

    def __init__(
        self,
        adapter: ChannelAdapter,
        dispatcher: Dispatcher,
        core: AgentCore,
        *,
        coordinator: "_Runnable | None" = None,
        scheduler: "_Runnable | None" = None,
        windows: "_Runnable | None" = None,
        releaser: "_Runnable | None" = None,
        relay: "_Runnable | None" = None,
    ) -> None:
        self._adapter = adapter
        self._dispatcher = dispatcher
        self._core = core
        self._coordinator = coordinator
        self._scheduler = scheduler
        # The window provider. Its snapshot was loaded by the runtime before this
        # runs (D6: before intake starts); its task only refreshes it.
        self._windows = windows
        self._releaser = releaser
        self._relay = relay

    async def run(self) -> None:
        tasks = [asyncio.create_task(self._core.run())]
        for background in (
            self._coordinator,
            self._scheduler,
            self._windows,
            self._releaser,
        ):
            if background is not None:
                tasks.append(asyncio.create_task(background.run()))
        if self._relay is not None:
            tasks.append(asyncio.create_task(self._run_relay(self._relay)))
        try:
            messages = self._adapter.messages()
            async with aclosing(messages) if hasattr(messages, "aclose") else nullcontext(messages):
                async for message in messages:
                    await self._dispatcher.on_inbound(message)
        finally:
            for task in tasks:
                task.cancel()
            for task in tasks:
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    # A background task that died on its own is reaped here, and its
                    # exception must NOT propagate: re-raising it would turn one
                    # subsystem's failure into a crash during shutdown, and would mask
                    # whatever actually ended the message stream. Each task owns its
                    # own error handling; this is only the funeral.
                    logger.error(
                        "a background task ended with an error", exc_info=True
                    )
            await self._core.aclose()

    async def _run_relay(self, relay: _Runnable) -> None:
        try:
            await relay.run()
        except Exception as error:
            logger.error("Pam relay stopped (%s)", type(error).__name__)


class _Runnable:
    async def run(self) -> None: ...
