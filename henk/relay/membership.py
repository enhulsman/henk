"""Verify the relay roster and share its permission across relay workers."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable
from time import monotonic
from typing import Literal

_LOG = logging.getLogger(__name__)
_RECHECK_SECONDS = 300

_PAUSE_ALERT = (
    "Henk paused the Pam relay: the Pam group has members that are not configured, or is "
    "missing one. It resumes by itself when the members match the configuration."
)
_STARTUP_ALERT = (
    "Henk did not start the Pam relay: the configured Pam group is not known to Signal "
    "on rp5. Check group_id under signal.relays."
)

MembershipStatus = Literal["allowed", "paused", "unknown"]


class RelaySendBlocked(Exception):
    """The adapter withheld the relay send because membership needs a check."""


class RelayMembership:
    """One roster for startup, inbound publishing and all group sends.

    The reader returns normalized identities for the configured group, or
    None when it cannot verify the group and its roster. After startup
    succeeds, run() alongside the relay workers to handle updates and resume
    a paused relay even when there is no traffic.
    """

    def __init__(
        self,
        members: Iterable[str],
        *,
        account: str,
        read: Callable[[], Awaitable[frozenset[str] | None]],
        alert: Callable[[str], Awaitable[object]],
        clock: Callable[[], float] = monotonic,
        read_timeout: float = 10.0,
    ) -> None:
        self._expected = frozenset(members) | {account}
        self._read = read
        self._alert = alert
        self._clock = clock
        self._read_timeout = read_timeout
        self._read_lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._send_allowed = asyncio.Event()
        self._generation = 0
        self._verified_at: float | None = None
        self._last_attempt = 0.0
        self._paused = False
        self._pause_count = 0
        self._last_resumed_at: float | None = None
        self._startup_ok: bool | None = None
        self._alert_tasks: set[asyncio.Task[None]] = set()

    async def startup(self) -> bool:
        """Refuse an unknown group. A known mismatch can run in a paused state."""
        if self._startup_ok is None:
            self._startup_ok = await self.check() != "unknown"
            if self.can_send():
                self._send_allowed.set()
            elif not self._startup_ok:
                await self._publish_alert(_STARTUP_ALERT)
        return self._startup_ok

    def invalidate(self) -> None:
        """Revoke cached permission synchronously, including an in-flight read."""
        self._generation += 1
        self._verified_at = None
        self._send_allowed.clear()
        self._wake.set()

    @property
    def startup_passed(self) -> bool:
        """Whether the startup check found the configured group."""
        return self._startup_ok is True

    @property
    def paused(self) -> bool:
        """A mismatch remains paused until a verified matching roster arrives."""
        return self._paused

    @property
    def pause_count(self) -> int:
        """The number of confirmed pauses, including the current one."""
        return self._pause_count

    def was_paused_since(self, arrived_at: float) -> bool:
        """Whether work admitted at this monotonic time has crossed a pause."""
        return self._paused or (
            self._last_resumed_at is not None and arrived_at < self._last_resumed_at
        )

    def can_send(self) -> bool:
        """Local permission only, safe to check under the Signal send lock."""
        return self.startup_passed and not self._paused and self._is_fresh()

    async def wait_for_send_permission(self, timeout: float) -> None:
        """Wake on verification or when the caller should retry its check."""
        if not self.can_send():
            self._send_allowed.clear()
            try:
                async with asyncio.timeout(timeout):
                    await self._send_allowed.wait()
            except TimeoutError:
                pass

    def _is_fresh(self) -> bool:
        return (
            self._verified_at is not None
            and self._clock() - self._verified_at < _RECHECK_SECONDS
        )

    async def check(self) -> MembershipStatus:
        """Use a fresh roster or read again, outside the Signal send lock."""
        async with self._read_lock:
            if self._startup_ok is False:
                return "unknown"
            while not self._is_fresh():
                generation = self._generation
                roster = await self._read_roster()
                if generation != self._generation:
                    continue
                self._last_attempt = self._clock()
                if roster is None:
                    self._verified_at = None
                else:
                    self._verified_at = self._last_attempt
                    mismatch = roster != self._expected
                    if mismatch and not self._paused:
                        self._pause_count += 1
                        self._schedule_pause_alert()
                        self._wake.set()
                    elif self._paused and not mismatch:
                        self._last_resumed_at = self._last_attempt
                    self._paused = mismatch
                if self.can_send():
                    self._send_allowed.set()
                else:
                    self._send_allowed.clear()
                break

        if self._paused:
            return "paused"
        return "allowed" if self._is_fresh() else "unknown"

    async def _read_roster(self) -> frozenset[str] | None:
        try:
            async with asyncio.timeout(self._read_timeout):
                roster = await self._read()
        except Exception:
            _LOG.warning("Pam relay member read failed")
            return None
        # Require the reader's normalized shape before comparing any identities.
        if isinstance(roster, frozenset) and all(isinstance(member, str) and member for member in roster):
            return roster
        return None

    def _schedule_pause_alert(self) -> None:
        # A sender's deadline or cancellation must not cancel the pause alert.
        task = asyncio.create_task(self._publish_alert(_PAUSE_ALERT))
        self._alert_tasks.add(task)
        task.add_done_callback(self._alert_tasks.discard)

    async def _publish_alert(self, text: str) -> None:
        try:
            await self._alert(text)
        except Exception:
            _LOG.warning("Pam relay membership alert failed")

    async def run(self) -> None:
        """Refresh on updates and while paused. Stop this after the relay workers."""
        try:
            while True:
                if self._wake.is_set():
                    self._wake.clear()
                    await self.check()
                elif self._paused:
                    delay = self._last_attempt + _RECHECK_SECONDS - self._clock()
                    if delay <= 0:
                        await self.check()
                        continue
                    try:
                        async with asyncio.timeout(delay):
                            await self._wake.wait()
                    except TimeoutError:
                        pass
                else:
                    await self._wake.wait()
        finally:
            await asyncio.gather(*self._alert_tasks)
