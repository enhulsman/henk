"""Outbox transport, authenticated handoff, and durable resume behavior."""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import aclosing, asynccontextmanager, suppress
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from henk.audit.logger import AuditLog
from henk.audit.relay import RelayReceipts
from henk.events.checkpoint import OffsetCheckpoint
from henk.events.coordinator import EventCoordinator
from henk.events.intake import LIVENESS_TRIP_MARKER, EventIntake, EventStreamError
from henk.events.pipeline import EventPipeline, PipelineConfig
from henk.relay.envelope import EnvelopeReceiver
from henk.relay.outbound import OutboundRelay, SeenStateError
from tests.test_relay_outbound import ALERT, BASE_URL, KEY, TEXT, Clock, Rig
from tests.test_triage_recording import ScriptedSdkFactory, _core, _three_call_turn


class DrivenClock(Clock):
    """Drive the actual asyncio timeout scopes with a controlled clock."""

    def __init__(self):
        self.timers = {}
        self.delays = []
        self.wall_offset = 0

    def time(self):
        return super().time() + self.wall_offset

    @asynccontextmanager
    async def timeout(self, budget):
        async with asyncio.timeout(None) as timer:
            self.timers[timer] = self.monotonic() + budget
            self.advance(0)
            try:
                yield
            finally:
                del self.timers[timer]

    def advance(self, seconds):
        self.elapsed += seconds
        for timer, deadline in self.timers.items():
            if deadline <= self.elapsed and not timer.expired():
                timer.reschedule(asyncio.get_running_loop().time())

    async def sleep(self, delay):
        self.delays.append(delay)
        await asyncio.sleep(0)


class ScriptedStream:
    """One script per connection, with an open read once the script is spent."""

    def __init__(self, *scripts):
        self.scripts = scripts
        self.calls = []
        self.closed = []
        self.parked = asyncio.Queue()

    async def subscribe(self, since):
        index = len(self.calls)
        self.calls.append(since)
        try:
            for item in self.scripts[index]:
                if isinstance(item, Exception):
                    raise item
                if isinstance(item, asyncio.Event):
                    await item.wait()
                else:
                    yield item
            self.parked.put_nowait(index)
            await asyncio.Future()
        finally:
            self.closed.append(index)

    async def idle(self, index=0):
        assert await self.parked.get() == index


class OutboxRig(Rig):
    def __init__(self, path):
        super().__init__(OutboundRelay, path)
        self.clock = DrivenClock()
        self.checkpoint_path = path / "outbox.cursor"
        self.texts = []
        self.observed_acks = []

    async def on_text(self, message_id, ts):
        self.texts.append((message_id, ts))

    async def on_ack(self, ref, ts):
        self.observed_acks.append((ref, ts))

    def worker(self, stream=None, *, liveness_deadline=135):
        from henk.relay.outbound import OutboxSubscriber

        self.checkpoint = OffsetCheckpoint(self.checkpoint_path)
        self.restart()
        return OutboxSubscriber(
            self.sender, EnvelopeReceiver(KEY, self.notify), self.checkpoint,
            base_url=BASE_URL, token="test-token", stream=stream,
            clock=self.clock.time, mono_clock=self.clock.monotonic,
            timeout_ctx=self.clock.timeout, sleep=self.clock.sleep,
            liveness_deadline=liveness_deadline, on_ack=self.on_ack, on_text=self.on_text,
        )

    def sends(self):
        return [text for kind, text in self.events if kind == "group"]


@pytest.fixture
async def outbox(tmp_path):
    rig = OutboxRig(tmp_path)
    rig.receipts = RelayReceipts(AuditLog(rig.audit_path, clock=rig.clock.time))
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(rig.post), follow_redirects=True,
    ) as client:
        rig.client = client
        yield rig


def frame(frame_id, envelope, *, topic="pam-outbox"):
    from henk.relay.envelope import serialize_envelope

    body = envelope if isinstance(envelope, str) else serialize_envelope(envelope)
    return {"id": frame_id, "topic": topic, "event": "message", "message": body}


@asynccontextmanager
async def running(worker):
    task = asyncio.create_task(worker.run())
    try:
        async with asyncio.timeout(3):
            yield
        if task.done():
            task.result()
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


@pytest.mark.parametrize("reject", [False, True], ids=["persisted", "rejected"])
async def test_restart_resumes_from_the_cursor_without_resending(outbox, reject):
    completed = [outbox.envelope(f"completed-{index}") for index in range(3)]
    frames = [frame(f"cached-{index}", envelope) for index, envelope in enumerate(completed)]
    stream = ScriptedStream(frames)
    async with running(outbox.worker(stream)):
        await stream.idle()
    assert outbox.checkpoint.read() == "cached-2"

    old_sender, old_checkpoint = outbox.sender, outbox.checkpoint
    outbox.events.clear()
    fresh = outbox.envelope("arrived-during-downtime")
    replay = [*frames, frame("fresh", fresh)]
    stream = ScriptedStream(
        *([[EventStreamError("cursor refused", status=400)], replay] if reject else [replay])
    )
    async with running(outbox.worker(stream)):
        await stream.idle(int(reject))

    assert outbox.sender is not old_sender and outbox.checkpoint is not old_checkpoint
    assert stream.calls == (["cached-2", "all"] if reject else ["cached-2"])
    assert outbox.sends() == [fresh.text]
    assert [record["outcome"] for record in outbox.audit()] == [
        "sent", "sent", "sent", "duplicate", "duplicate", "duplicate", "sent",
    ]
    assert [ack.ref for ack in outbox.acks] == [
        *(envelope.id for envelope in completed), *(envelope.id for envelope in completed),
        fresh.id,
    ]
    assert outbox.checkpoint.read() == "fresh"
    assert all(envelope.text not in outbox.seen_path.read_text() for envelope in completed)


async def test_seen_ack_attempt_receipt_cursor_and_restart_with_an_earlier_gap(
    outbox, monkeypatch,
):
    OffsetCheckpoint(outbox.checkpoint_path).write("previous")
    early = outbox.envelope("early-first", part=(1, 2))
    later = outbox.envelope("later")
    timeline = []
    stream = ScriptedStream([frame("first", early), frame("later", later)])
    worker = outbox.worker(stream)
    outbox.ack_status = 503

    def observe_ack_attempt():
        assert outbox.seen()[later.id]["outcome"] == "sent"
        assert outbox.audit() == []
        assert outbox.checkpoint.read() == "previous"
        timeline.append("ack attempted")

    outbox.ack_hook = observe_ack_attempt
    original_receipt = outbox.receipts.outbound

    def observe_receipt(**fields):
        if not timeline:
            pytest.fail("the outcome was recorded before the ack attempt")
        assert outbox.checkpoint.read() == "previous"
        result = original_receipt(**fields)
        timeline.append(("receipt", fields["outcome"], fields["ack_published"]))
        return result

    monkeypatch.setattr(outbox.receipts, "outbound", observe_receipt)
    async with running(worker):
        await stream.idle()
        assert timeline == ["ack attempted", ("receipt", "sent", False)]
        assert outbox.audit()[0]["ack_published"] is False
        assert outbox.checkpoint.read() == "previous"

    outbox.ack_hook = None
    outbox.ack_status = 200
    rest = outbox.envelope("early-last", part=(2, 2), earlier=early)
    before_last_part = asyncio.Event()
    stream = ScriptedStream([
        frame("first", early), frame("later", later), before_last_part, frame("last", rest),
    ])
    worker = outbox.worker(stream)
    original_write = outbox.checkpoint.write

    def observe_write(offset):
        assert outbox.seen()[early.id]["outcome"] == "sent"
        assert [record["outcome"] for record in outbox.audit()] == ["sent", "duplicate", "sent"]
        assert original_write(offset)
        timeline.append(("cursor", outbox.checkpoint.read()))
        return True

    monkeypatch.setattr(outbox.checkpoint, "write", observe_write)
    async with running(worker):
        async with asyncio.timeout(2):
            while len(outbox.audit()) < 2:
                await asyncio.sleep(0)
        assert outbox.checkpoint.read() == "previous"
        before_last_part.set()
        await stream.idle()

    assert stream.calls == ["previous"]
    assert outbox.sends() == [later.text, early.text, rest.text]
    assert timeline == [
        "ack attempted", ("receipt", "sent", False), ("receipt", "duplicate", True),
        ("receipt", "sent", True), ("cursor", "last"),
    ]


async def test_an_unwritten_receipt_keeps_the_cursor_behind_later_outcomes(outbox, monkeypatch):
    OffsetCheckpoint(outbox.checkpoint_path).write("previous")
    first = outbox.envelope("receipt-will-fail")
    second = outbox.envelope("receipt-will-write")
    original = outbox.receipts.outbound

    def write(**fields):
        if fields["envelope_id"] == first.id:
            return False
        return original(**fields)

    monkeypatch.setattr(outbox.receipts, "outbound", write)
    stream = ScriptedStream([frame("first", first), frame("second", second)])
    async with running(outbox.worker(stream)):
        await stream.idle()
    assert outbox.sends() == [first.text]
    assert [record["envelope_id"] for record in outbox.audit()] == []
    assert outbox.checkpoint.read() == "previous"


async def test_hung_stream_reconnects_and_control_ids_are_never_the_cursor(outbox, caplog):
    OffsetCheckpoint(outbox.checkpoint_path).write("last-message")
    controls = [
        {"event": "open", "id": "before-hang"},
        {"event": "open", "id": "after-reconnect"},
    ]
    stream = ScriptedStream([controls[0]], [controls[1]])
    async with running(outbox.worker(stream, liveness_deadline=20)):
        await stream.idle()
        outbox.clock.advance(20)
        await stream.idle(1)
        assert stream.closed == [0]
        assert stream.calls == ["last-message", "last-message"]
        assert outbox.clock.delays == [1]
        assert outbox.checkpoint.read() == "last-message"
    assert LIVENESS_TRIP_MARKER in caplog.text


async def test_heartbeats_keep_a_quiet_stream_alive_and_reset_backoff(outbox):
    OffsetCheckpoint(outbox.checkpoint_path).write("last-message")
    gates = [asyncio.Event() for _ in range(4)]
    beats = [{"event": "keepalive", "id": f"heartbeat-{n}"} for n in range(3)]
    stream = ScriptedStream(
        [EventStreamError("first drop")],
        [EventStreamError("second drop")],
        [gates[0], beats[0], gates[1], beats[1], gates[2], beats[2], gates[3],
         EventStreamError("drop after heartbeats")],
        [],
    )
    async with running(outbox.worker(stream, liveness_deadline=20)):
        for index, gate in enumerate(gates):
            async with asyncio.timeout(2):
                while not outbox.clock.timers or min(outbox.clock.timers.values()) != 20 + 12 * index:
                    await asyncio.sleep(0)
            outbox.clock.advance(12)
            gate.set()
        await stream.idle(3)
    assert stream.calls == ["last-message"] * 4
    assert outbox.clock.delays == [1, 2, 1]
    assert outbox.checkpoint.read() == "last-message"


async def test_repeated_cursor_rejection_is_paced_and_diagnostics_carry_no_body(outbox, caplog):
    OffsetCheckpoint(outbox.checkpoint_path).write("persisted")
    errors = [[EventStreamError(TEXT, status=400)] for _ in range(3)]
    stream = ScriptedStream(*errors, [])
    async with running(outbox.worker(stream)):
        await stream.idle(3)
    assert stream.calls == ["persisted", "all", "all", "all"]
    assert outbox.clock.delays == [1, 2]
    assert outbox.alerts == []
    assert outbox.checkpoint.read() == "persisted"
    assert all(TEXT not in repr(record.__dict__) for record in caplog.records)


async def test_outbox_part_deadline_fires_after_five_seconds_on_a_silent_connection(outbox):
    first = outbox.envelope("only-part", part=(1, 2))
    stream = ScriptedStream([frame("first", first)])
    async with running(outbox.worker(stream)):
        await stream.idle()
        outbox.clock.advance(4.999)
        await asyncio.sleep(0)
        assert outbox.sends() == []
        assert outbox.checkpoint.read() == "all"
        outbox.clock.advance(0.001)
        async with asyncio.timeout(2):
            while outbox.checkpoint.read() != "first":
                await asyncio.sleep(0)
        assert stream.calls == [None] and stream.closed == []
    assert outbox.sends() == [first.text]
    assert [record["outcome"] for record in outbox.audit()] == ["partial"]
    assert outbox.requests == []


async def test_relay_frames_bypass_the_recorder_and_http_topics_stay_separate(
    outbox, tmp_path, monkeypatch,
):
    reply = outbox.envelope()
    captured = []
    read_pending = asyncio.Event()

    class NtfyBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield (json.dumps(frame("relay-message", reply)) + "\n").encode()
            read_pending.set()
            await asyncio.Future()

    def http(request):
        captured.append(request)
        if request.method == "GET":
            return httpx.Response(200, stream=NtfyBody())
        return httpx.Response(307, headers={"Location": "https://wrong.example.invalid/redirect"})

    client_class = httpx.AsyncClient

    def make_client(**options):
        return client_class(transport=httpx.MockTransport(http), **options)

    monkeypatch.setattr(httpx, "AsyncClient", make_client)
    async with make_client(follow_redirects=True) as client:
        outbox.client = client
        recorder = Mock()
        core = _core(
            ScriptedSdkFactory([_three_call_turn()]), tmp_path / "intake", recorder=recorder,
        )
        event_stream = ScriptedStream([{
            "event": "message", "id": "event", "topic": "henk-events",
            "title": "Gatus: svc/api", "message": "ordinary intake canary",
        }])
        intake = EventIntake(event_stream, clock=outbox.clock.time)
        coordinator = EventCoordinator(intake, EventPipeline(PipelineConfig()), core)
        async with running(outbox.worker()), running(core):
            frames = intake.events()
            try:
                event = await anext(frames)
                await coordinator.dispatch_batch([event], now=outbox.clock.time())
                await read_pending.wait()
                await core._queue.join()
            finally:
                await frames.aclose()
                await core.aclose()

    recorder.record.assert_called_once()
    assert "ordinary intake canary" in recorder.record.call_args.kwargs["content"]
    assert TEXT not in repr(recorder.mock_calls)
    assert outbox.sends() == [TEXT]
    assert [(request.method, str(request.url)) for request in captured] == [
        ("GET", f"{BASE_URL}/pam-outbox/json"), ("POST", f"{BASE_URL}/pam-inbox"),
    ]
    assert [request.headers["Authorization"] for request in captured] == ["Bearer test-token"] * 2
    assert outbox.audit()[0]["ack_published"] is False
    assert outbox.checkpoint.read() == "relay-message"


async def test_subscriber_discards_forged_envelopes_and_notifies_once_per_cause_per_day(
    outbox, caplog,
):
    from henk.relay.envelope import build_envelope, serialize_envelope

    # The approved wording lives in proposal.md, decision 2.
    proposal = (
        Path(__file__).resolve().parents[1]
        / "openspec/changes/pam-group-relay/proposal.md"
    ).read_text()
    lines = [
        line.split("`")[1] for line in proposal.splitlines()
        if line.startswith("  - `Henk discarded a Pam relay message:")
    ]
    assert len(lines) == 3
    caplog.set_level(logging.INFO, logger="henk.relay.envelope")

    valid = outbox.envelope()
    signed = json.loads(serialize_envelope(valid))
    moved = build_envelope("pam-inbox", KEY, kind="text", text=TEXT, ts=valid.ts)
    forged = json.dumps({**signed, "mac": "0" * 64})
    future = build_envelope("pam-outbox", KEY, kind="text", text=TEXT, ts=valid.ts + 301_000)
    malformed = [
        json.dumps({**signed, **overrides}) for overrides in (
            {"v": True}, {"ts": float(valid.ts)}, {"part": [5, 5]}, {"text": "é" * 901},
        )
    ]

    new_day = asyncio.Event()
    repeated = [moved, forged, future, future, *malformed]
    too_old = build_envelope(
        "pam-outbox", KEY, kind="text", text=TEXT, ts=valid.ts - 73 * 3600_000,
    )
    next_day = [moved, too_old, malformed[0]]
    stream = ScriptedStream([
        *(frame(f"today-{n}", item) for n, item in enumerate(repeated)),
        new_day,
        *(frame(f"tomorrow-{n}", item) for n, item in enumerate(next_day)),
    ])
    async with running(outbox.worker(stream)):
        async with asyncio.timeout(2):
            while outbox.checkpoint.read() != "today-7":
                await asyncio.sleep(0)
        assert outbox.alerts == lines
        outbox.clock.wall_offset += 24 * 3600
        new_day.set()
        await stream.idle()

    assert outbox.alerts == lines * 2
    assert outbox.sends() == outbox.requests == outbox.audit() == outbox.texts == []
    assert not outbox.seen_path.exists()
    assert outbox.observed_acks == []
    logs = [record for record in caplog.records if record.name == "henk.relay.envelope"]
    assert [record.getMessage() for record in logs] == [
        "Pam relay discard (bad MAC)",
        "Pam relay discard (bad MAC)",
        "Pam relay discard (clock)",
        "Pam relay discard (clock)",
        *(["Pam relay discard (malformed)"] * 4),
        "Pam relay discard (bad MAC)",
        "Pam relay discard (clock)",
        "Pam relay discard (malformed)",
    ]
    assert all(TEXT not in repr(record.__dict__) for record in caplog.records)


async def test_ack_and_text_callbacks_receive_only_metadata_at_receipt(outbox):
    from henk.relay.envelope import build_envelope

    stale = outbox.envelope("stale", age_ms=300_000)
    paused = outbox.envelope("paused")
    ack = build_envelope("pam-outbox", KEY, kind="ack", ref=stale.id, ts=stale.ts)
    after_trip = asyncio.Event()
    stream = ScriptedStream([
        frame("stale", stale), frame("ack-1", ack), after_trip,
        frame("paused", paused), frame("ack-2", ack),
    ])

    async def observe_text(ident, ts):
        assert ident not in [record["envelope_id"] for record in outbox.audit()]
        await OutboxRig.on_text(outbox, ident, ts)

    outbox.on_text = observe_text
    async with running(outbox.worker(stream, liveness_deadline=100)):
        async with asyncio.timeout(2):
            while not outbox.observed_acks:
                await asyncio.sleep(0)
        for _ in range(30):
            assert await outbox.guard.allows_send()
            outbox.guard.record_sent()
        assert not await outbox.guard.allows_send()
        after_trip.set()
        await stream.idle()

    assert outbox.texts == [(stale.id, stale.ts), (paused.id, paused.ts)]
    assert outbox.observed_acks == [(stale.id, stale.ts)] * 2
    assert outbox.sends() == outbox.requests == []
    assert [record["outcome"] for record in outbox.audit()] == ["stale", "paused"]
    assert outbox.checkpoint.read() == "ack-2"


async def test_replayed_and_stale_texts_do_not_trip_the_guard(outbox, monkeypatch):
    completed = outbox.envelope("already-sent")
    stream = ScriptedStream([frame("completed", completed)])
    async with running(outbox.worker(stream)):
        await stream.idle()

    outbox.events.clear()
    stale = [outbox.envelope(f"stale-{n}", age_ms=300_000) for n in range(25)]
    stream = ScriptedStream([
        *(frame(f"replayed-{n}", completed) for n in range(25)),
        *(frame(f"stale-{n}", envelope) for n, envelope in enumerate(stale)),
    ])
    worker = outbox.worker(stream)
    count = Mock(wraps=outbox.guard.record_sent)
    monkeypatch.setattr(outbox.guard, "record_sent", count)
    async with running(worker):
        await stream.idle()

    assert outbox.sends() == []
    count.assert_not_called()
    assert not outbox.guard.tripped and outbox.alerts == []
    assert [record["outcome"] for record in outbox.audit()[1:]] == (
        ["duplicate"] * 25 + ["stale"] * 25
    )
    assert outbox.checkpoint.read() == "stale-24"


async def test_a_restart_after_a_trip_does_not_replay_the_flood(outbox):
    flood = [outbox.envelope(f"flood-{index}") for index in range(34)]
    frames = [frame(f"flood-{index}", envelope) for index, envelope in enumerate(flood)]
    stream = ScriptedStream(frames)
    async with running(outbox.worker(stream)):
        await stream.idle()
    assert outbox.guard.tripped
    assert outbox.sends() == [envelope.text for envelope in flood[:30]]
    assert outbox.alerts == [ALERT]
    assert [record["outcome"] for record in outbox.audit()[-4:]] == ["paused"] * 4
    assert outbox.checkpoint.read() == "flood-33"

    outbox.events.clear()
    fresh = outbox.envelope("fresh after restart")
    stream = ScriptedStream(
        [EventStreamError("lost cursor", status=400)], [*frames, frame("fresh", fresh)],
    )
    async with running(outbox.worker(stream)):
        await stream.idle(1)
    assert stream.calls == ["flood-33", "all"]
    assert outbox.sends() == [fresh.text]
    assert not outbox.guard.tripped and outbox.alerts == [ALERT]
    assert outbox.checkpoint.read() == "fresh"


async def test_seen_state_error_stops_the_subscription_without_advancing(outbox, monkeypatch):
    OffsetCheckpoint(outbox.checkpoint_path).write("previous")
    first = outbox.envelope()
    later = outbox.envelope("later frame must not send")
    stream = ScriptedStream([frame("first", first), frame("later", later)])
    worker = outbox.worker(stream)

    def fail(_source, _destination):
        raise OSError("simulated seen write failure")

    monkeypatch.setattr("henk.relay.outbound.os.replace", fail)
    async with asyncio.timeout(2):
        with pytest.raises(SeenStateError):
            await worker.run()

    assert stream.calls == ["previous"] and stream.closed == [0]
    assert outbox.sends() == [TEXT]
    assert outbox.audit() == outbox.requests == []
    assert outbox.checkpoint.read() == "previous"


async def wait_for(predicate):
    for _ in range(1000):
        if predicate():
            return
        await asyncio.sleep(0)
    assert predicate()


@pytest.mark.parametrize("hold", ["bridge", "membership"])
async def test_reader_assembles_and_observes_callbacks_while_sender_waits(
    outbox, monkeypatch, hold,
):
    from henk.relay.envelope import OUTBOX, build_envelope
    from henk.relay.membership import RelayMembership
    from tests.test_relay_outbound import ACCOUNT, GROUP, OWNER
    from tests.conftest import FakeBridge

    OffsetCheckpoint(outbox.checkpoint_path).write("previous")
    entered, release = asyncio.Event(), asyncio.Event()

    async def wait():
        entered.set()
        await release.wait()

    class HeldBridge(FakeBridge):
        async def send(self, recipient, text, **kwargs):
            if text == "held" and hold == "bridge":
                await wait()
            return await super().send(recipient, text, **kwargs)

    bridge = HeldBridge()
    adapter = outbox.adapter(bridge)
    roster = frozenset({OWNER, ACCOUNT})

    async def read_members():
        if hold == "membership" and membership.startup_passed and not release.is_set():
            await wait()
        return roster

    membership = RelayMembership(
        (OWNER,), account=ACCOUNT, read=read_members, alert=outbox.notify,
        clock=outbox.clock.monotonic,
    )
    adapter.attach_relay_membership(membership)
    assert await membership.startup()
    if hold == "membership":
        membership.invalidate()

    first = outbox.envelope("held")
    whole_first = outbox.envelope("whole-first", part=(1, 2))
    whole_last = outbox.envelope("whole-last", part=(2, 2), earlier=whole_first)
    expiring = outbox.envelope("expiring", part=(1, 2), age_ms=235_000)
    late = outbox.envelope("too late", part=(2, 2), earlier=expiring)
    faster = outbox.envelope("completed ahead of the multipart")
    ack = build_envelope(OUTBOX, KEY, kind="ack", ref=first.id, ts=first.ts)
    after_deadline = asyncio.Event()
    stream = ScriptedStream([
        frame("held", first), entered, frame("whole-first", whole_first),
        frame("expiring", expiring), frame("ack", ack), frame("faster", faster),
        frame("whole-last", whole_last), after_deadline, frame("late", late),
    ])
    worker = outbox.worker(stream)
    monkeypatch.setattr(outbox.sender, "_channel", adapter)
    monkeypatch.setattr(outbox.sender, "_membership", membership)

    async with running(worker):
        await wait_for(lambda: len(outbox.texts) == 5)
        assert outbox.observed_acks == [(first.id, first.ts)]
        assert outbox.texts == [
            (item.id, item.ts) for item in (first, whole_first, expiring, faster, whole_last)
        ]
        assert bridge.sends == []
        assert outbox.audit() == []
        assert outbox.checkpoint.read() == "previous"
        assert outbox.sender.next_deadline == 5
        outbox.clock.advance(6)
        await wait_for(lambda: outbox.sender.next_deadline is None)
        after_deadline.set()
        await stream.idle()
        assert outbox.texts[-1] == (late.id, late.ts)
        assert outbox.checkpoint.read() == "previous"
        release.set()
        await wait_for(lambda: outbox.checkpoint.read() == "late")

    assert bridge.sends == [(GROUP, item.text) for item in (first, faster, whole_first, whole_last)]
    assert [record["outcome"] for record in outbox.audit()] == [
        "sent", "sent", "sent", "stale", "late",
    ]
    assert [ack.ref for ack in outbox.acks] == [first.id, faster.id, whole_first.id]
    assert not worker._frames
    assert stream.closed == [0]


async def test_reader_stops_taking_frames_at_twenty_waiting_ids(outbox, monkeypatch):
    first = outbox.envelope("in-flight")
    waiting = [outbox.envelope(f"waiting-{index}") for index in range(20)]
    extra = outbox.envelope("after capacity")
    entered, release = asyncio.Event(), asyncio.Event()
    pulled = []

    class CountingStream(ScriptedStream):
        async def subscribe(self, since):
            async with aclosing(super().subscribe(since)) as source:
                async for item in source:
                    pulled.append(item["id"])
                    yield item

    stream = CountingStream([
        frame("first", first), entered,
        *(frame(f"waiting-{n}", item) for n, item in enumerate(waiting)), frame("extra", extra),
    ])
    send = outbox.channel.send_relay

    async def hold_first(text, **kwargs):
        if text == first.text:
            entered.set()
            await release.wait()
        return await send(text, **kwargs)

    monkeypatch.setattr(outbox.channel, "send_relay", hold_first)
    async with running(outbox.worker(stream)):
        await wait_for(lambda: len(outbox.texts) == 21)
        for _ in range(20):
            await asyncio.sleep(0)
        assert pulled == ["first", *(f"waiting-{n}" for n in range(20))]
        assert outbox.audit() == outbox.sends() == []
        release.set()
        await wait_for(lambda: outbox.checkpoint.read() == "extra")

    assert outbox.sends() == [item.text for item in (first, *waiting, extra)]
    assert len(outbox.audit()) == 22


async def test_cold_start_persists_replay_before_accepting_first_unfinished_frame(outbox):
    empty = ScriptedStream([])
    async with running(outbox.worker(empty)):
        await empty.idle()
        assert empty.calls == [None]
        assert not outbox.checkpoint_path.exists()

    first = outbox.envelope("first", part=(1, 2))
    last = outbox.envelope("last", part=(2, 2), earlier=first)
    cold = ScriptedStream([frame("first", first)])
    async with running(outbox.worker(cold)):
        await cold.idle()
    assert cold.calls == [None]
    assert outbox.sends() == outbox.audit() == []
    assert outbox.checkpoint.read() == "all"

    resumed = ScriptedStream([frame("first", first), frame("last", last)])
    async with running(outbox.worker(resumed)):
        await wait_for(lambda: outbox.checkpoint.read() == "last")
    assert resumed.calls == ["all"]
    assert outbox.sends() == [first.text, last.text]
    assert [record["outcome"] for record in outbox.audit()] == ["sent"]
    assert [ack.ref for ack in outbox.acks] == [first.id]


@pytest.mark.parametrize("recovers", [True, False], ids=["recovers", "fails-for-60s"])
async def test_unwritten_receipt_is_retried_before_another_id_sends(outbox, monkeypatch, recovers):
    OffsetCheckpoint(outbox.checkpoint_path).write("previous")
    first, later = outbox.envelope("first receipt canary"), outbox.envelope("held receipt canary")
    stream = ScriptedStream([frame("first", first), frame("later", later)])
    worker = outbox.worker(stream)
    original = outbox.receipts.outbound
    attempts = []
    writable = False

    def write(**fields):
        if fields["envelope_id"] == first.id:
            attempts.append(fields)
            if not writable:
                return False
        return original(**fields)

    monkeypatch.setattr(outbox.receipts, "outbound", write)
    task = asyncio.create_task(worker.run())
    try:
        async with asyncio.timeout(3):
            await stream.idle()
            await wait_for(lambda: bool(attempts))
            assert outbox.sends() == [first.text]
            assert outbox.audit() == []
            assert outbox.checkpoint.read() == "previous"
            assert not task.done()
            if recovers:
                writable = True
                outbox.clock.advance(1)
                await wait_for(lambda: outbox.checkpoint.read() == "later")
                assert not worker._frames
                assert len(attempts) == 2 and attempts[0] == attempts[1]
                assert [ack.ref for ack in outbox.acks] == [first.id, later.id]
                assert [record["envelope_id"] for record in outbox.audit()] == [first.id, later.id]
            else:
                outbox.clock.advance(59)
                await wait_for(lambda: len(attempts) >= 2)
                assert not task.done()
                assert outbox.sends() == [first.text]
                outbox.clock.advance(1)
                with pytest.raises(RuntimeError, match="outcome receipt") as failure:
                    await task
                assert type(failure.value).__name__ == "OutboundReceiptError"
                assert first.id not in str(failure.value) and "previous" not in str(failure.value)
                assert outbox.checkpoint.read() == "previous"
                assert outbox.audit() == []
                assert stream.closed == [0]
            assert all(first.text not in repr(attempt) for attempt in attempts)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    if not recovers:
        writable = True
        replay = ScriptedStream([frame("first", first)])
        async with running(outbox.worker(replay)):
            await wait_for(lambda: outbox.checkpoint.read() == "first")
        assert replay.calls == ["previous"]
        assert outbox.sends() == [first.text]
        assert outbox.audit()[0]["outcome"] == "duplicate"
        assert [ack.ref for ack in outbox.acks] == [first.id, first.id]


@pytest.mark.parametrize("suspended_in", ["latched-on-text", "crosses-on-text", "crosses-envelope"])
async def test_subscriber_keeps_pause_state_from_frame_arrival(outbox, monkeypatch, suspended_in):
    from henk.relay.membership import RelayMembership
    from tests.test_relay_outbound import ACCOUNT, GROUP, OWNER
    from tests.conftest import FakeBridge

    bridge = FakeBridge()
    adapter = outbox.adapter(bridge)
    matching = frozenset({OWNER, ACCOUNT})
    mismatch = matching | {"unconfigured-member"}
    roster = matching

    async def read_members():
        return roster

    membership = RelayMembership(
        (OWNER,), account=ACCOUNT, read=read_members, alert=outbox.notify,
        clock=outbox.clock.monotonic,
    )
    adapter.attach_relay_membership(membership)
    assert await membership.startup()
    if suspended_in == "latched-on-text":
        roster = mismatch
        membership.invalidate()
        assert await membership.check() == "paused"

    entered, release = asyncio.Event(), asyncio.Event()
    first = outbox.envelope("arrived before recovery", part=(1, 2))
    sibling = outbox.envelope("late sibling", part=(2, 2), earlier=first)
    fresh = outbox.envelope("arrived after recovery")
    stream = ScriptedStream([frame("first", first), frame("sibling", sibling), frame("fresh", fresh)])
    worker = outbox.worker(stream)
    monkeypatch.setattr(outbox.sender, "_channel", adapter)
    monkeypatch.setattr(outbox.sender, "_membership", membership)

    async def suspend_once():
        if not entered.is_set():
            entered.set()
            await release.wait()

    if suspended_in == "crosses-envelope":
        receive = worker._receiver.receive

        async def receive_held(*args, **kwargs):
            await suspend_once()
            return await receive(*args, **kwargs)

        monkeypatch.setattr(worker._receiver, "receive", receive_held)
    else:
        async def on_text_held(_ident, _ts):
            await suspend_once()

        monkeypatch.setattr(worker, "_on_text", on_text_held)

    async with running(worker):
        await entered.wait()
        if suspended_in != "latched-on-text":
            roster = mismatch
            membership.invalidate()
            assert await membership.check() == "paused"
        roster = matching
        membership.invalidate()
        assert await membership.check() == "allowed"
        release.set()
        await wait_for(lambda: outbox.checkpoint.read() == "fresh")

    assert [record["outcome"] for record in outbox.audit()] == ["paused", "late", "sent"]
    assert bridge.sends == [(GROUP, fresh.text)]
    assert [ack.ref for ack in outbox.acks] == [fresh.id]


@pytest.mark.parametrize("receipt_writes", [False, True], ids=["fails-for-60s", "writes"])
async def test_old_subscription_completion_cannot_checkpoint_replayed_frame(outbox, monkeypatch, receipt_writes):
    from henk.relay.outbound import OutboundReceiptError
    from tests.conftest import FakeBridge
    from tests.test_relay_adapter import verify_relay
    from tests.test_relay_outbound import GROUP

    OffsetCheckpoint(outbox.checkpoint_path).write("previous")
    reply = outbox.envelope("held at the Signal bridge")
    entered, release = asyncio.Event(), asyncio.Event()

    class HeldBridge(FakeBridge):
        async def send(self, recipient, text, **kwargs):
            entered.set()
            await release.wait()
            return await super().send(recipient, text, **kwargs)

    bridge = HeldBridge()
    adapter = outbox.adapter(bridge)
    membership = await verify_relay(adapter, clock=outbox.clock.monotonic)
    raw = frame("same-frame", reply)
    stream = ScriptedStream([raw, entered, EventStreamError("connection dropped")], [raw])
    worker = outbox.worker(stream)
    monkeypatch.setattr(outbox.sender, "_channel", adapter)
    monkeypatch.setattr(outbox.sender, "_membership", membership)
    receipt = outbox.receipts.outbound
    write = outbox.checkpoint.write
    attempts, writes = [], []

    def write_receipt(**fields):
        if fields["outcome"] == "duplicate":
            attempts.append(outbox.checkpoint.read())
            if not receipt_writes:
                return False
        return receipt(**fields)

    def write_checkpoint(offset):
        writes.append((offset, [record["outcome"] for record in outbox.audit()]))
        return write(offset)

    monkeypatch.setattr(outbox.receipts, "outbound", write_receipt)
    monkeypatch.setattr(outbox.checkpoint, "write", write_checkpoint)
    task = asyncio.create_task(worker.run())
    try:
        async with asyncio.timeout(3):
            await stream.idle(1)
            assert stream.calls == ["previous", "previous"]
            assert bridge.sends == [] and outbox.audit() == []
            assert outbox.checkpoint.read() == "previous"
            release.set()
            await wait_for(lambda: bool(attempts))
            if receipt_writes:
                await wait_for(lambda: outbox.checkpoint.read() == "same-frame")
            else:
                outbox.clock.advance(59)
                await wait_for(lambda: len(attempts) == 2)
                assert not task.done()
                outbox.clock.advance(1)
                with pytest.raises(OutboundReceiptError):
                    await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert bridge.sends == [(GROUP, reply.text)]
    assert [ack.ref for ack in outbox.acks] == [reply.id, reply.id]
    if receipt_writes:
        assert attempts == ["previous"]
        assert writes == [("same-frame", ["sent", "duplicate"])]
    else:
        assert attempts == ["previous"] * 3
        assert writes == [] and stream.closed == [0, 1]
        assert outbox.checkpoint.read() == "previous"
        assert [record["outcome"] for record in outbox.audit()] == ["sent"]
        monkeypatch.setattr(outbox.receipts, "outbound", receipt)
        restarted = ScriptedStream([raw])
        restart_worker = outbox.worker(restarted)
        monkeypatch.setattr(outbox.sender, "_channel", adapter)
        monkeypatch.setattr(outbox.sender, "_membership", membership)
        async with running(restart_worker):
            await wait_for(lambda: outbox.checkpoint.read() == "same-frame")
        assert restarted.calls == ["previous"]
        assert bridge.sends == [(GROUP, reply.text)]
        assert [record["outcome"] for record in outbox.audit()] == ["sent", "duplicate"]
        assert [ack.ref for ack in outbox.acks] == [reply.id] * 3


async def test_production_logging_hides_rejected_subscribe_cursor(outbox, monkeypatch, caplog):
    from henk import __main__ as entry

    canary = "CURSOR_CANARY"
    OffsetCheckpoint(outbox.checkpoint_path).write(canary)
    requested = []
    fallback = asyncio.Event()

    class ParkedBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"event":"open"}\n'
            fallback.set()
            await asyncio.Future()

    def transport(request):
        requested.append(request.url.params["since"])
        if len(requested) == 1:
            return httpx.Response(400)
        return httpx.Response(200, stream=ParkedBody())

    client_class = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient",
        lambda **options: client_class(transport=httpx.MockTransport(transport), **options),
    )
    live_worker = outbox.worker()

    async def run_test(_config):
        async with running(live_worker):
            await fallback.wait()

    caplog.set_level(logging.INFO)
    monkeypatch.setattr(entry.Config, "load", lambda _path: None)
    monkeypatch.setattr(entry, "_amain", run_test)
    # Run the real main() logger setup inside the existing asyncio test loop.
    # Restore the levels using setLevel so the logging cache is cleared too.
    set_level = logging.Logger.setLevel
    levels = {}

    def track_level(logger, level):
        levels.setdefault(logger, logger.level)
        set_level(logger, level)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(logging.Logger, "setLevel", track_level)
            coroutines = []
            patch.setattr(entry.asyncio, "run", coroutines.append)
            entry.main()
        await coroutines[0]
    finally:
        for logger, level in levels.items():
            set_level(logger, level)

    assert requested == [canary, "all"]
    assert any("HTTP 400" in record.getMessage() for record in caplog.records)
    assert all(canary not in repr(record.__dict__) for record in caplog.records)
    assert all(
        "since=" not in record.getMessage() or "since=[redacted]" in record.getMessage()
        for record in caplog.records
    )
