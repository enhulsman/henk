"""Pause Pam's Signal output when successful sends fill the rolling window."""

from __future__ import annotations

import logging
from collections import deque
from collections.abc import Awaitable, Callable
from time import monotonic


_LOG = logging.getLogger(__name__)


class RunawayGuard:
    """Use from the serial outbound sender, with one check per eligible part."""

    def __init__(
        self,
        max_envelopes: int,
        window_minutes: float,
        *,
        alert: Callable[[str], Awaitable[object]],
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self._max_envelopes = max_envelopes
        self._window_minutes = window_minutes
        self._window_seconds = window_minutes * 60
        self._clock = clock
        self._alert = alert
        self._sent_at: deque[float] = deque()
        self._tripped = False

    @property
    def tripped(self) -> bool:
        """Whether the guard is paused for the lifetime of this instance."""
        return self._tripped

    async def allows_send(self) -> bool:
        """Check the next part before sending, alerting once on the first refusal."""
        if self._tripped:
            return False

        cutoff = self._clock() - self._window_seconds
        while self._sent_at and self._sent_at[0] < cutoff:
            self._sent_at.popleft()
        if len(self._sent_at) < self._max_envelopes:
            return True

        self._tripped = True
        window = str(self._window_minutes).removesuffix(".0")
        try:
            await self._alert(
                "Henk paused Pam's messages to Signal: Pam tried to send more than "
                f"{self._max_envelopes} within {window} minutes. Restart Henk to resume."
            )
        except Exception:
            _LOG.warning("Pam relay runaway guard alert failed")
        return False

    def record_sent(self) -> None:
        """Record one part immediately after its successful send."""
        self._sent_at.append(self._clock())
