"""Send authenticated Pam texts and make their outcomes ready for checkpointing."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from henk.audit.logger import AuditLog
from henk.audit.relay import RelayReceipts
from henk.channel.base import SendOutcome
from henk.channel.signal import SignalAdapter
from henk.config import RelayConfig
from henk.relay.envelope import INBOX, OUTBOX, build_envelope, parse_envelope, serialize_envelope
from henk.relay.guard import RunawayGuard
from tests.conftest import FakeBridge
from tests.test_relay_adapter import verify_relay


KEY = bytes(32)
GROUP = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
OWNER = "00000000-0000-4000-8000-000000000000"
ACCOUNT = "+31600000000"
BASE_URL = "https://relay.example.invalid/ntfy"
TEXT = "outbox-canary-é"
ALERT = (
    "Henk paused Pam's messages to Signal: Pam tried to send more than 30 "
    "within 10 minutes. Restart Henk to resume."
)


class Clock:
    elapsed = 0.0

    def monotonic(self):
        return self.elapsed

    def time(self):
        return 1_700_000_000 + self.elapsed

    def now_ms(self):
        return round(self.time() * 1000)


class Channel:
    def __init__(self, events):
        self.events = events
        self.results = {}

    async def send_relay(self, text, *, check_first_send=None):
        if check_first_send is not None:
            check_first_send()
        self.events.append(("group", text))
        result = self.results.get(text, (SendOutcome.DELIVERED, None))
        if isinstance(result, Exception):
            raise result
        return result


class Rig:
    def __init__(self, factory, path):
        self.factory = factory
        self.clock = Clock()
        self.audit_path = path / "audit.jsonl"
        self.seen_path = path / "seen.json"
        self.events = []
        self.alerts = []
        self.channel = Channel(self.events)
        self.requests = []
        self.acks = []
        self.ack_hook = None
        self.ack_status = 200

    async def notify(self, line):
        self.alerts.append(line)

    async def post(self, request):
        self.requests.append(request)
        assert request.method == "POST"
        assert str(request.url) == f"{BASE_URL}/{INBOX}"
        if self.ack_hook is not None:
            self.ack_hook()
        ack = parse_envelope(INBOX, KEY, request.content, now_ms=self.clock.now_ms())
        self.events.append(("ack", ack.ref))
        if self.ack_status == 200:
            self.acks.append(ack)
        return httpx.Response(self.ack_status)

    def restart(self, channel=None):
        self.guard = RunawayGuard(30, 10, clock=self.clock.monotonic, alert=self.notify)
        self.sender = self.factory(
            self.client, self.channel if channel is None else channel, self.guard,
            seen_path=self.seen_path, receipts=self.receipts,
            base_url=f"{BASE_URL}/", key=KEY, token="test-token",
            clock=self.clock.monotonic, wall_clock=self.clock.time,
        )

    def envelope(self, text=TEXT, *, part=(1, 1), earlier=None, age_ms=0):
        envelope = build_envelope(
            OUTBOX, KEY, kind="text", text=text, ts=self.clock.now_ms() - age_ms,
            part=part, message_id=earlier.id if earlier else None,
        )
        return parse_envelope(
            OUTBOX, KEY, serialize_envelope(envelope), now_ms=self.clock.now_ms(),
        )

    def audit(self):
        if not self.audit_path.exists():
            return []
        return [json.loads(line) for line in self.audit_path.read_text().splitlines()]

    def seen(self):
        return json.loads(self.seen_path.read_text())

    def adapter(self, bridge, **options):
        return SignalAdapter(
            bridge, owner=OWNER, account=ACCOUNT,
            relay=RelayConfig("pam", GROUP, (OWNER,)), **options,
        )


@pytest.fixture
async def rig(tmp_path):
    # Collect the tests before the outbound sender exists.
    from henk.relay.outbound import OutboundRelay

    rig = Rig(OutboundRelay, tmp_path)
    rig.receipts = RelayReceipts(AuditLog(rig.audit_path, clock=rig.clock.time))
    async with httpx.AsyncClient(transport=httpx.MockTransport(rig.post)) as client:
        rig.client = client
        rig.restart()
        yield rig


def assert_completion(results, frames, outcome, *, ack=False, written=True):
    result, = results
    assert result.frames == frames
    assert result.outcome == outcome
    assert result.ack_published is ack
    assert result.receipt_written is written


async def test_pams_reply_reaches_the_group_and_is_acked(rig):
    bridge = FakeBridge()
    bridge.send_results = [123456789]
    adapter = rig.adapter(bridge)
    await verify_relay(adapter, clock=rig.clock.monotonic)
    rig.restart(adapter)
    reply = rig.envelope()

    result = await rig.sender.accept("frame-1", reply)

    assert bridge.sends == [(GROUP, TEXT)]
    ack, = rig.acks
    assert (ack.kind, ack.ref, ack.text, ack.part) == ("ack", reply.id, "", (1, 1))
    assert rig.requests[0].headers["Authorization"] == "Bearer test-token"
    assert rig.audit()[0]["outcome"] == "sent"
    assert_completion(result, ("frame-1",), "sent", ack=True)


async def test_parts_are_sent_in_part_order_and_receipted_at_their_send_outcome(rig):
    second = rig.envelope("seconđ", part=(2, 2))
    first = rig.envelope("first", part=(1, 2), earlier=second)
    assert await rig.sender.accept("frame-2", second) == ()
    assert await rig.sender.accept("duplicate-2", second) == ()
    assert rig.events == rig.audit() == []

    def inspect_ack_entry():
        assert rig.audit() == []
        assert rig.seen()[second.id]["outcome"] == "sent"

    rig.ack_hook = inspect_ack_entry
    rig.clock.elapsed = 0.5
    result = await rig.sender.accept("frame-1", first)

    assert rig.events == [("group", "first"), ("group", "seconđ"), ("ack", first.id)]
    assert rig.audit() == [{
        "schema_version": 7, "record_type": "relay", "relay": "pam",
        "at": rig.clock.time(), "direction": "out", "outcome": "sent",
        "envelope_id": first.id, "ts": first.ts, "parts_sent": 2, "parts_total": 2,
        "byte_length": len("firstseconđ".encode()), "ack_published": True,
    }]
    assert rig.sender.next_deadline is None
    assert_completion(result, ("frame-2", "duplicate-2", "frame-1"), "sent", ack=True)


async def test_a_missing_part_closes_the_id_after_five_seconds_without_more_frames(rig):
    first = rig.envelope("first", part=(1, 3))
    third = rig.envelope("third", part=(3, 3), earlier=first)
    late = rig.envelope("second", part=(2, 3), earlier=first)
    assert await rig.sender.accept("frame-1", first) == ()
    rig.clock.elapsed = 3
    assert await rig.sender.accept("frame-3", third) == ()
    assert rig.sender.next_deadline == 5
    rig.clock.elapsed = 4.999
    assert await rig.sender.expire() == ()
    assert rig.events == rig.audit() == []

    rig.clock.elapsed = 5
    result = await rig.sender.expire()
    assert rig.sender.next_deadline is None
    assert_completion(result, ("frame-1", "frame-3"), "partial")
    assert rig.audit()[0]["parts_sent"] == 2

    result = await rig.sender.accept("frame-2", late)
    assert_completion(result, ("frame-2",), "late")
    assert [record["outcome"] for record in rig.audit()] == ["partial", "late"]
    assert rig.events == [("group", "first"), ("group", "third")]
    assert rig.requests == []


@pytest.mark.parametrize(("held", "outcome"), [(1, "sent"), (1.001, "stale")])
async def test_send_time_freshness_uses_the_oldest_buffered_part_at_240_seconds(
    rig, held, outcome,
):
    first = rig.envelope("first", part=(1, 2), age_ms=239_000)
    assert await rig.sender.accept("frame-1", first) == ()
    rig.clock.elapsed = held
    second = rig.envelope("second", part=(2, 2), earlier=first)

    result = await rig.sender.accept("frame-2", second)

    record, = rig.audit()
    assert record["ts"] == first.ts
    if outcome == "stale":
        assert rig.events == rig.requests == []
        assert record["parts_sent"] == 0
        assert_completion(result, ("frame-1", "frame-2"), "stale")
    else:
        assert rig.events == [("group", "first"), ("group", "second"), ("ack", first.id)]
        assert record["parts_sent"] == 2
        assert_completion(result, ("frame-1", "frame-2"), "sent", ack=True)
    assert record["outcome"] == outcome


async def test_a_stale_duplicate_of_a_fully_sent_id_is_acked_again(rig):
    reply = rig.envelope()
    await rig.sender.accept("frame-1", reply)
    rig.clock.elapsed += 300

    result = await rig.sender.accept("replay-1", reply)

    assert rig.events == [("group", TEXT), ("ack", reply.id), ("ack", reply.id)]
    assert len({ack.id for ack in rig.acks}) == 2
    assert [record["outcome"] for record in rig.audit()] == ["sent", "duplicate"]
    assert rig.audit()[1]["ack_published"] is True
    assert_completion(result, ("replay-1",), "duplicate", ack=True)


async def test_a_crash_before_the_ack_does_not_resend(rig):
    reply = rig.envelope()
    rig.channel.results[TEXT] = SendOutcome.DELIVERED, "123456789"

    def interrupt_at_ack_entry():
        assert rig.seen()[reply.id] == {
            "closed_at": rig.clock.time(), "outcome": "sent", "sent_refs": {"1": "123456789"},
        }
        assert rig.audit() == []
        raise asyncio.CancelledError

    rig.ack_hook = interrupt_at_ack_entry
    with pytest.raises(asyncio.CancelledError):
        await rig.sender.accept("frame-1", reply)

    rig.ack_hook = None
    rig.restart()
    result = await rig.sender.accept("frame-1", reply)

    assert rig.events == [("group", TEXT), ("ack", reply.id)]
    ack, = rig.acks
    assert ack.ref == reply.id
    record, = rig.audit()
    assert (record["outcome"], record["envelope_id"], record["ack_published"]) == (
        "duplicate", reply.id, True,
    )
    assert_completion(result, ("frame-1",), "duplicate", ack=True)


async def test_ack_failure_is_receipted_and_does_not_resend(rig):
    reply = rig.envelope()
    rig.ack_status = 503

    result = await rig.sender.accept("frame-1", reply)
    assert_completion(result, ("frame-1",), "sent")
    assert rig.audit()[0]["ack_published"] is False
    assert len(rig.requests) == 1
    assert rig.acks == []

    rig.ack_status = 200
    rig.restart()
    result = await rig.sender.accept("replay-1", reply)

    assert_completion(result, ("replay-1",), "duplicate", ack=True)
    assert rig.events == [("group", TEXT), ("ack", reply.id), ("ack", reply.id)]


async def test_a_failed_receipt_reports_that_the_frames_are_not_ready_to_checkpoint(rig):
    rig.audit_path.mkdir()  # AuditLog cannot append to a directory.
    reply = rig.envelope()

    result = await rig.sender.accept("frame-1", reply)

    assert rig.events == [("group", TEXT), ("ack", reply.id)]
    assert_completion(result, ("frame-1",), "sent", ack=True, written=False)


@pytest.mark.parametrize(
    ("earlier_delivery", "adapter_outcome", "outcome", "refs"),
    [
        (False, SendOutcome.FAILED, "failed", {}),
        (False, SendOutcome.PARTIAL, "partial", {"1": "123456782"}),
        (True, SendOutcome.FAILED, "partial", {"1": "123456781"}),
        (True, SendOutcome.PARTIAL, "partial", {"1": "123456781", "2": "123456782"}),
    ],
)
async def test_unsuccessful_sends_keep_only_delivery_metadata_and_never_ack(
    rig, earlier_delivery, adapter_outcome, outcome, refs,
):
    if earlier_delivery:
        first = rig.envelope("delivered-canary", part=(1, 2))
        rig.channel.results[first.text] = SendOutcome.DELIVERED, "123456781"
        assert await rig.sender.accept("frame-1", first) == ()
        failing = rig.envelope(part=(2, 2), earlier=first)
        frames = ("frame-1", "frame-2")
    else:
        failing = rig.envelope()
        frames = ("frame-2",)
    rig.channel.results[TEXT] = (
        adapter_outcome, "123456782" if adapter_outcome is SendOutcome.PARTIAL else None,
    )

    result = await rig.sender.accept("frame-2", failing)

    assert_completion(result, frames, outcome)
    assert rig.requests == []
    record, = rig.audit()
    assert record["parts_sent"] == int(earlier_delivery)
    assert record["parts_total"] == (2 if earlier_delivery else 1)
    assert record["ack_published"] is False
    assert rig.seen() == {failing.id: {
        "closed_at": rig.clock.time(), "outcome": outcome, "sent_refs": refs,
    }}
    for value in (TEXT, "delivered-canary", GROUP, *refs.values()):
        assert value not in rig.audit_path.read_text()

    rig.clock.elapsed = 72 * 3600 - 1
    rig.restart()
    assert failing.id in rig.seen()
    rig.clock.elapsed += 1
    assert await rig.sender.expire() == ()
    assert rig.seen() == {}


async def test_sender_transport_diagnostics_are_content_free(rig, caplog):
    failed = rig.envelope()
    rig.channel.results[TEXT] = RuntimeError(TEXT)
    result = await rig.sender.accept("frame-1", failed)
    assert_completion(result, ("frame-1",), "failed")

    def break_ack():
        raise RuntimeError(TEXT)

    rig.ack_hook = break_ack
    result = await rig.sender.accept("frame-2", rig.envelope("next"))
    assert_completion(result, ("frame-2",), "sent")
    assert len(caplog.records) >= 2
    assert all(TEXT not in repr(record.__dict__) for record in caplog.records)


async def test_adapter_serializes_sender_chunks_and_a_concurrent_dm_reply(rig):
    group_started = asyncio.Event()
    release_group = asyncio.Event()
    dm_started = asyncio.Event()

    class HoldingBridge(FakeBridge):
        async def send(self, recipient, text, **kwargs):
            timestamp = await super().send(recipient, text, **kwargs)
            if (recipient, text) == (GROUP, "aaaa"):
                group_started.set()
                await release_group.wait()
            return timestamp

    bridge = HoldingBridge()
    adapter = rig.adapter(bridge, safe_length=4)
    await verify_relay(adapter, clock=rig.clock.monotonic)
    rig.restart(adapter)

    async def reply():
        dm_started.set()
        return await adapter.send("ccccdddd")

    async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
        relay = tasks.create_task(rig.sender.accept("frame-1", rig.envelope("aaaabbbb")))
        await group_started.wait()
        dm = tasks.create_task(reply())
        await dm_started.wait()
        assert not dm.done()
        assert bridge.sends == [(GROUP, "aaaa")]
        release_group.set()

    assert bridge.sends == [(GROUP, "aaaa"), (GROUP, "bbbb"), (OWNER, "cccc"), (OWNER, "dddd")]
    assert dm.result() is SendOutcome.DELIVERED
    assert_completion(relay.result(), ("frame-1",), "sent", ack=True)


@pytest.mark.parametrize(("messages", "parts"), [(31, 1), (8, 4)])
async def test_guard_trips_on_the_31st_successful_part_and_pauses_later_texts(
    rig, messages, parts,
):
    for text, outcome in (("failed-canary", SendOutcome.FAILED), (TEXT, SendOutcome.PARTIAL)):
        rig.channel.results[text] = outcome, None
        await rig.sender.accept(text, rig.envelope(text))

    attempted = []
    delivered_ids = []
    for index in range(messages):
        rig.clock.elapsed = 12 * index
        first = None
        frames = []
        for part in range(1, parts + 1):
            text = f"flood-canary-{index}-{part}"
            item = rig.envelope(text, part=(part, parts), earlier=first)
            if first is None:
                first = item
            frame = f"frame-{index}-{part}"
            frames.append(frame)
            result = await rig.sender.accept(frame, item)
            if part < parts:
                assert result == ()
            attempted.append(text)
        if (index + 1) * parts <= 30:
            delivered_ids.append(first.id)
            assert_completion(result, tuple(frames), "sent", ack=True)
        else:
            assert_completion(result, tuple(frames), "paused")

    after_trip = rig.envelope("after-trip-canary")
    result = await rig.sender.accept("after-trip", after_trip)

    assert_completion(result, ("after-trip",), "paused")
    assert rig.guard.tripped
    assert rig.alerts == [ALERT]
    assert [data for kind, data in rig.events if kind == "group"] == [
        "failed-canary", TEXT, *attempted[:30],
    ]
    assert [ack.ref for ack in rig.acks] == delivered_ids
    assert len(rig.requests) == len(delivered_ids)
    assert rig.audit()[-2]["parts_sent"] == (2 if parts == 4 else 0)
    assert rig.audit()[-2]["outcome"] == rig.audit()[-1]["outcome"] == "paused"
    assert rig.audit()[-2]["ack_published"] is rig.audit()[-1]["ack_published"] is False


@pytest.mark.parametrize("close_with", ["accept", "expire"])
async def test_seen_write_failure_does_not_resend_in_the_same_sender(rig, monkeypatch, close_with):
    from henk.relay.outbound import SeenStateError

    reply = rig.envelope(part=(1, 1) if close_with == "accept" else (1, 2))

    def fail(_source, _destination):
        raise OSError("simulated seen write failure")

    if close_with == "expire":
        assert await rig.sender.accept("first", reply) == ()
        rig.clock.elapsed = 5

    with monkeypatch.context() as patch:
        patch.setattr("henk.relay.outbound.os.replace", fail)
        with pytest.raises(SeenStateError):
            if close_with == "accept":
                await rig.sender.accept("first", reply)
            else:
                await rig.sender.expire()

    assert rig.events == [("group", TEXT)]
    assert not rig.seen_path.exists()
    assert rig.audit() == []
    rig.clock.elapsed += 6
    assert await rig.sender.expire() == ()

    def check_seen_before_ack():
        assert rig.seen()[reply.id]["outcome"] == "sent"

    rig.ack_hook = check_seen_before_ack
    result, = await rig.sender.accept("duplicate", reply)
    assert result.outcome == ("duplicate" if close_with == "accept" else "late")
    assert result.ack_published is (close_with == "accept")
    assert [text for kind, text in rig.events if kind == "group"] == [TEXT]


@pytest.mark.parametrize(
    ("age_ms", "lock_wait", "parts", "outcome"),
    [
        pytest.param(239_000, 2, 1, "stale", id="aged-out-behind-dm"),
        pytest.param(240_000, 0, 1, "sent", id="exactly-240"),
        pytest.param(239_000, 0, 2, "sent", id="later-part-aged-out"),
    ],
)
async def test_first_bridge_attempt_applies_send_deadline(rig, age_ms, lock_wait, parts, outcome):
    dm_started = asyncio.Event()
    release_dm = asyncio.Event()
    group_ages = []

    class HoldingBridge(FakeBridge):
        async def send(self, recipient, text, **kwargs):
            if recipient == OWNER:
                dm_started.set()
                await release_dm.wait()
            else:
                group_ages.append(rig.clock.now_ms() - first.ts)
                rig.clock.elapsed += 2
            return await super().send(recipient, text, **kwargs)

    bridge = HoldingBridge()
    adapter = rig.adapter(bridge)
    await verify_relay(adapter, clock=rig.clock.monotonic)
    rig.restart(adapter)
    first = rig.envelope("part 1", part=(1, parts), age_ms=age_ms)
    if parts == 2:
        assert await rig.sender.accept("part-1", first) == ()
        final = rig.envelope("part 2", part=(2, parts), earlier=first, age_ms=age_ms)
    else:
        final = first

    async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
        dm = tasks.create_task(adapter.send("owner reply"))
        await dm_started.wait()
        relay = tasks.create_task(rig.sender.accept(f"part-{parts}", final))
        while not adapter._send_lock._waiters:
            assert not relay.done()
            await asyncio.sleep(0)
        assert bridge.send_attempts == []
        rig.clock.elapsed += lock_wait
        release_dm.set()

    frames = tuple(f"part-{index}" for index in range(1, parts + 1))
    assert_completion(relay.result(), frames, outcome, ack=outcome == "sent")
    assert dm.result() is SendOutcome.DELIVERED
    assert rig.audit()[0]["outcome"] == outcome
    if outcome == "stale":
        assert group_ages == []
        assert bridge.sends == [(OWNER, "owner reply")]
        assert rig.acks == []
    else:
        assert group_ages == [age_ms + 2000 * index for index in range(parts)]
        assert bridge.sends == [(OWNER, "owner reply")] + [
            (GROUP, f"part {index}") for index in range(1, parts + 1)
        ]
        assert [ack.ref for ack in rig.acks] == [first.id]


@pytest.mark.parametrize("interrupt", ["stop", "seen-write"])
async def test_restart_after_two_delivered_parts_closes_the_reply_as_partial(
    rig, monkeypatch, interrupt,
):
    from henk.relay.outbound import SeenStateError

    first = rig.envelope("part-1-canary", part=(1, 4))
    parts = [first, *(rig.envelope(f"part-{i}-canary", part=(i, 4), earlier=first)
                      for i in range(2, 5))]
    refs = {str(i): str(123456780 + i) for i in range(1, 5)}
    for i, part in enumerate(parts, 1):
        rig.channel.results[part.text] = SendOutcome.DELIVERED, refs[str(i)]
    sending = rig.channel.send_relay
    next_part = asyncio.Event()

    async def hold_before_part_three(text, **kwargs):
        if interrupt == "stop" and text == parts[2].text:
            next_part.set()
            await asyncio.Future()
        return await sending(text, **kwargs)

    monkeypatch.setattr(rig.channel, "send_relay", hold_before_part_three)
    for i, part in enumerate(parts[:3], 1):
        assert await rig.sender.accept(f"frame-{i}", part) == ()

    if interrupt == "stop":
        task = asyncio.create_task(rig.sender.accept("frame-4", parts[3]))
        try:
            async with asyncio.timeout(2):
                await next_part.wait()
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    else:
        from henk.relay import outbound

        replace = outbound.os.replace
        failed = False

        def fail_once_after_part_two(source, destination):
            nonlocal failed
            if ("group", parts[1].text) in rig.events and not failed:
                failed = True
                raise OSError("simulated seen write failure")
            replace(source, destination)

        with monkeypatch.context() as patch:
            patch.setattr(outbound.os, "replace", fail_once_after_part_two)
            with pytest.raises(SeenStateError):
                await rig.sender.accept("frame-4", parts[3])
        assert failed

    assert rig.events == [("group", part.text) for part in parts[:2]]
    rig.restart()
    for i, part in enumerate(parts, 1):
        result = await rig.sender.accept(f"frame-{i}", part)
        assert_completion(result, (f"frame-{i}",), "late")
    assert rig.events == [("group", part.text) for part in parts[:2]]
    assert rig.requests == []
    assert [record["outcome"] for record in rig.audit()] == ["late"] * 4
    assert rig.seen()[first.id]["outcome"] == "partial"
    assert rig.seen()[first.id]["sent_refs"] == {"1": refs["1"], "2": refs["2"]}
    assert all(part.text not in rig.seen_path.read_text() for part in parts)


@pytest.mark.parametrize("stop_at", ["before-acceptance", "before-record", "after-record"])
async def test_stop_during_first_part_closes_the_rest_of_the_reply_on_replay(rig, monkeypatch, stop_at):
    first = rig.envelope("first part", part=(1, 4))
    parts = [first, *(rig.envelope(f"part {i}", part=(i, 4), earlier=first) for i in range(2, 5))]
    stopped_at = asyncio.Event()
    reached_bridge = []

    async def hold():
        stopped_at.set()
        await asyncio.Future()

    class StoppedBridge(FakeBridge):
        async def send(self, recipient, text, **kwargs):
            reached_bridge.append((recipient, text))
            if not stopped_at.is_set() and stop_at == "before-acceptance":
                await hold()
            result = await super().send(recipient, text, **kwargs)
            if not stopped_at.is_set() and stop_at == "before-record":
                await hold()
            return result

    bridge = StoppedBridge()
    adapter = rig.adapter(bridge)
    await verify_relay(adapter, clock=rig.clock.monotonic)
    rig.restart(adapter)
    first_ref = str(bridge.next_timestamp)
    allows_send = rig.guard.allows_send

    async def hold_before_part_two():
        if stop_at == "after-record" and bridge.sends:
            await hold()
        return await allows_send()

    monkeypatch.setattr(rig.guard, "allows_send", hold_before_part_two)
    for i, part in enumerate(parts[:3], 1):
        assert await rig.sender.accept(f"frame-{i}", part) == ()
    task = asyncio.create_task(rig.sender.accept("frame-4", parts[3]))
    try:
        async with asyncio.timeout(2):
            await stopped_at.wait()
            assert reached_bridge == [(GROUP, first.text)]
            assert bridge.sends == ([] if stop_at == "before-acceptance" else [(GROUP, first.text)])
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    accepted_before_stop = bridge.sends.copy()
    rig.restart(adapter)
    completed = []
    for i, part in enumerate(parts, 1):
        completed.extend(await rig.sender.accept(f"frame-{i}", part))

    if stop_at == "after-record":
        assert bridge.sends == accepted_before_stop
        assert [item.outcome for item in completed] == ["late"] * 4
        assert not any(item.ack_published for item in completed)
        assert rig.requests == []
        assert rig.seen()[first.id]["outcome"] == "partial"
        assert rig.seen()[first.id]["sent_refs"] == {"1": first_ref}
    else:
        assert bridge.sends == accepted_before_stop + [(GROUP, part.text) for part in parts]
        assert_completion(tuple(completed), tuple(f"frame-{i}" for i in range(1, 5)), "sent", ack=True)
        assert [ack.ref for ack in rig.acks] == [first.id]
        assert rig.seen()[first.id]["outcome"] == "sent"


@pytest.mark.parametrize("represented", ["replay", "completion"])
async def test_outbound_replay_diagnostics_hide_frame_id_and_text(rig, monkeypatch, represented):
    reply = rig.envelope("private-text-canary")
    await rig.sender.accept("original", reply)
    enqueued = []
    enqueue = rig.sender._enqueue

    def record(ident, work):
        enqueued.append(work)
        enqueue(ident, work)

    monkeypatch.setattr(rig.sender, "_enqueue", record)
    completion, = await rig.sender.accept("private-frame-id-canary", reply)
    replay, = enqueued
    diagnostic = repr(replay if represented == "replay" else completion)
    assert "private-frame-id-canary" not in diagnostic
    assert reply.text not in diagnostic
