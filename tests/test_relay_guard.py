"""The runaway guard counts successful outbound parts in a rolling window."""

from inspect import signature


class FakeClock:
    seconds = 0.0

    def __call__(self):
        return self.seconds


def make_guard(max_envelopes=30, window_minutes=10):
    # Import inside the test path so this file collects before the guard exists.
    from henk.relay.guard import RunawayGuard

    clock = FakeClock()
    alerts = []

    async def alert(line):
        alerts.append(line)

    guard = RunawayGuard(max_envelopes, window_minutes, clock=clock, alert=alert)
    return guard, clock, alerts


async def send_parts(guard, count):
    for _ in range(count):
        assert await guard.allows_send()
        guard.record_sent()


async def test_guard_refuses_the_31st_part_and_alerts_once():
    guard, clock, alerts = make_guard()
    for index in range(30):
        clock.seconds = 19 * index
        await send_parts(guard, 1)

    assert not guard.tripped
    assert alerts == []
    clock.seconds = 599
    assert not await guard.allows_send()
    assert guard.tripped
    assert alerts == [
        "Henk paused Pam's messages to Signal: Pam tried to send more than 30 "
        "within 10 minutes. Restart Henk to resume."
    ]


async def test_eight_four_part_messages_trip_on_the_third_part_of_the_eighth():
    guard, _, alerts = make_guard()
    sent = []
    refused = []
    for message in range(1, 9):
        for part in range(1, 5):
            if await guard.allows_send():
                guard.record_sent()
                sent.append((message, part))
            else:
                refused.append((message, part))

    assert len(sent) == 30
    assert refused == [(8, 3), (8, 4)]
    assert len(alerts) == 1


async def test_checks_without_a_successful_send_do_not_count():
    guard, _, alerts = make_guard()
    await send_parts(guard, 29)

    # An abandoned check (stale, duplicate, paused, late, or a failed send)
    # has no corresponding call to record_sent().
    for _ in range(50):
        assert await guard.allows_send()

    assert not guard.tripped
    assert alerts == []
    await send_parts(guard, 1)
    assert not await guard.allows_send()
    assert len(alerts) == 1


async def test_thirty_more_parts_fit_after_an_eleven_minute_gap():
    guard, clock, alerts = make_guard()
    await send_parts(guard, 30)
    clock.seconds += 11 * 60
    await send_parts(guard, 30)
    assert not guard.tripped
    assert alerts == []


async def test_rolling_window_keeps_recent_sends_by_their_completion_time():
    guard, clock, alerts = make_guard()
    await send_parts(guard, 29)
    assert await guard.allows_send()
    clock.seconds = 2 * 60
    guard.record_sent()

    clock.seconds = 11 * 60
    await send_parts(guard, 29)
    assert not await guard.allows_send()
    assert len(alerts) == 1


async def test_trip_stays_latched_even_if_the_clock_moves():
    guard, clock, alerts = make_guard()
    await send_parts(guard, 30)
    assert not await guard.allows_send()

    for seconds in (11 * 60, -60, 100 * 60):
        clock.seconds = seconds
        assert guard.tripped
        assert not await guard.allows_send()

    assert len(alerts) == 1


async def test_custom_limit_and_window_control_the_trip_and_alert():
    guard, clock, alerts = make_guard(max_envelopes=5, window_minutes=2)
    await send_parts(guard, 5)
    clock.seconds = 121
    await send_parts(guard, 5)
    assert alerts == []
    assert not await guard.allows_send()
    assert alerts == [
        "Henk paused Pam's messages to Signal: Pam tried to send more than 5 "
        "within 2 minutes. Restart Henk to resume."
    ]


async def test_guard_keeps_text_out_of_its_calls_repr_and_failure_diagnostics(caplog):
    from henk.relay.guard import RunawayGuard

    synthetic_text = "synthetic relay payload"
    attempts = []

    class BrokenAlert:
        def __repr__(self):
            return synthetic_text

        async def __call__(self, line):
            attempts.append(line)
            raise RuntimeError(synthetic_text)

    guard = RunawayGuard(1, 10, clock=FakeClock(), alert=BrokenAlert())
    assert not signature(guard.allows_send).parameters
    assert not signature(guard.record_sent).parameters

    with caplog.at_level("DEBUG"):
        await send_parts(guard, 1)
        assert not await guard.allows_send()
        assert not await guard.allows_send()

    assert guard.tripped
    assert len(attempts) == 1
    assert synthetic_text not in repr(guard)
    assert synthetic_text not in caplog.text
