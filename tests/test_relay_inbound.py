"""The inbound worker's wire output, wait bound and fixed Signal notices."""

import asyncio
import gc
import json
import logging
import weakref
from contextlib import asynccontextmanager, suppress
from uuid import UUID

import httpx
import pytest

from henk.app import Dispatcher, MatchedRelayReaction, RelayQueue
from henk.audit.logger import AuditLog
from henk.channel.base import NotRelayable, RelayMessage, RelayReaction, SendOutcome
from henk.relay.envelope import parse_envelope

BASE_URL = "https://relay.example.invalid/ntfy"
KEY = bytes(32)
CANARY = "canary-7f3a"
NOT_PASSED = (
    "Not passed to Pam: I only pass plain text up to about 1,800 characters. "
    "Send it again as text, in shorter pieces."
)
LOST = "One message could not be passed to Pam and is lost. Send it again later."


class Clock:
    def __init__(self):
        self.elapsed = 0.0

    def monotonic(self):
        return self.elapsed

    def time(self):
        return 1_700_000_000 + self.elapsed

    async def sleep(self, seconds):
        self.elapsed += seconds
        await asyncio.sleep(0)


class NtfyStub:
    def __init__(self, clock):
        self.clock = clock
        self.available_at = 0
        self.requests = []
        self.published = []
        self.redirect_once = False
        self.hold = False
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.on_hold = None

    async def __call__(self, request):
        self.requests.append((self.clock.elapsed, request))
        self.started.set()
        if self.hold:
            if self.on_hold is not None:
                self.on_hold()
            await self.release.wait()
        if self.redirect_once:
            self.redirect_once = False
            return httpx.Response(307, headers={"Location": f"{BASE_URL}/pam-outbox"})
        if self.clock.elapsed < self.available_at:
            raise httpx.ConnectError(CANARY, request=request)
        self.published.append(request.content)
        return httpx.Response(200)


class ChannelStub:
    def __init__(self):
        self.lines = []
        self.outcome = SendOutcome.DELIVERED

    async def send_relay(self, text):
        self.lines.append(text)
        return self.outcome, None


class Rig:
    def __init__(self, worker, clock, ntfy, channel, audit_path):
        self.worker = worker
        self.clock = clock
        self.ntfy = ntfy
        self.channel = channel
        self.audit_path = audit_path
        self.queue = RelayQueue(maxsize=20, clock=clock.monotonic)

    def message(self, text=CANARY, *, sent_ago=0):
        """A relay message whose Signal timestamp lies `sent_ago` seconds back."""
        return RelayMessage(
            text, int((self.clock.time() - sent_ago) * 1000), "opaque-channel-ref"
        )

    def add(self, text=CANARY, *, age=0, sent_ago=0):
        """Queue a message that arrived at Henk `age` seconds ago."""
        item = self.message(text, sent_ago=sent_ago)
        self.clock.elapsed -= age
        self.queue.put_nowait(item)
        self.clock.elapsed += age
        return item

    @asynccontextmanager
    async def running(self):
        task = asyncio.create_task(self.worker.run(self.queue))
        try:
            yield task
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    async def drain(self):
        async with self.running():
            async with asyncio.timeout(2):
                await self.queue.join()

    def records(self, direction):
        if not self.audit_path.exists():
            return []
        return [
            record
            for line in self.audit_path.read_text().splitlines()
            if (record := json.loads(line))["direction"] == direction
        ]


@pytest.fixture
async def rig(tmp_path):
    # Keep the tests collectible while the production module is still missing.
    from henk.relay.inbound import InboundRelay

    clock = Clock()
    ntfy = NtfyStub(clock)
    channel = ChannelStub()
    audit_path = tmp_path / "audit.jsonl"
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(ntfy), follow_redirects=True,
    ) as client:
        worker = InboundRelay(
            client, channel, base_url=f"{BASE_URL}/", token="test-token", key=KEY,
            audit=AuditLog(audit_path, clock=clock.time),
            clock=clock.monotonic, sleep=clock.sleep,
        )
        yield Rig(worker, clock, ntfy, channel, audit_path)


async def test_retries_with_backoff_then_publishes_in_queue_order(rig):
    rig.ntfy.available_at = 180
    rig.add("first")
    rig.add("second")
    await rig.drain()

    times = [at for at, _ in rig.ntfy.requests]
    assert 0 < times[1] - times[0] < times[2] - times[1]
    assert times[-2] >= 180
    assert [json.loads(body)["text"] for body in rig.ntfy.published] == ["first", "second"]
    # Retry the same logical envelope even if the server accepted an earlier attempt.
    assert len({request.content for _, request in rig.ntfy.requests[:-1]}) == 1
    assert [record["outcome"] for record in rig.records("in")] == ["published", "published"]
    assert rig.channel.lines == []


async def test_ten_minute_deadline_expires_head_and_messages_queued_behind_it(rig):
    rig.ntfy.available_at = float("inf")
    rig.add("first")
    rig.add("second")
    await rig.drain()

    assert rig.clock.elapsed == 600
    assert rig.ntfy.published == []
    assert all(at < 600 for at, _ in rig.ntfy.requests)
    assert {json.loads(request.content)["text"] for _, request in rig.ntfy.requests} == {"first"}
    assert [record["outcome"] for record in rig.records("in")] == ["lost", "lost"]
    assert rig.channel.lines == [LOST]
    assert [(r["line"], r["outcome"]) for r in rig.records("notice")] == [("lost", "sent")]


async def test_held_publish_is_lost_at_the_arrival_deadline(rig, monkeypatch):
    loop = asyncio.get_running_loop()
    start = loop.time()
    # The POST starts with one second left. Advance both the worker clock and
    # asyncio's timeout clock while the transport stays blocked.
    monkeypatch.setattr(loop, "time", lambda: start + rig.clock.elapsed)

    rig.ntfy.hold = True
    cancelled = asyncio.Event()
    wait = rig.ntfy.release.wait

    async def held_post():
        try:
            await wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(rig.ntfy.release, "wait", held_post)
    rig.add(age=599)
    deadline = rig.clock.time() + 1
    async with rig.running():
        await rig.ntfy.started.wait()
        rig.clock.elapsed = 0.999
        for _ in range(4):
            await asyncio.sleep(0)
        assert not cancelled.is_set()
        assert rig.records("in") == []
        rig.clock.elapsed = 1
        for _ in range(4):
            await asyncio.sleep(0)
        assert cancelled.is_set()
        await rig.queue.join()

    assert [at for at, _ in rig.ntfy.requests] == [0]
    assert rig.ntfy.published == []
    (receipt,) = rig.records("in")
    assert (receipt["outcome"], receipt["at"]) == ("lost", deadline)
    assert rig.channel.lines == [LOST]


@pytest.mark.parametrize("sent_ago", [7200, -7200], ids=["delivered-late", "phone-clock-ahead"])
async def test_wait_counts_from_arrival_not_from_the_signal_timestamp(rig, sent_ago):
    item = rig.add(sent_ago=sent_ago)
    await rig.drain()

    (body,) = rig.ntfy.published
    assert json.loads(body)["ts"] == item.timestamp
    assert [record["outcome"] for record in rig.records("in")] == ["published"]
    assert rig.channel.lines == []


async def test_a_message_behind_the_head_keeps_its_own_ten_minutes(rig):
    rig.ntfy.available_at = float("inf")
    rig.add("first")
    async with rig.running():
        async with asyncio.timeout(2):
            while rig.clock.elapsed < 300:
                await asyncio.sleep(0)
            arrived = rig.clock.elapsed
            # Its Signal timestamp is hours old: only the arrival counts.
            rig.add("second", sent_ago=7200)
            await rig.queue.join()

    assert 300 <= arrived < 600
    assert rig.clock.elapsed == arrived + 600
    second_attempts = [
        at for at, request in rig.ntfy.requests if json.loads(request.content)["text"] == "second"
    ]
    assert second_attempts
    assert min(second_attempts) >= 600 and max(second_attempts) < arrived + 600
    assert rig.ntfy.published == []
    assert [record["outcome"] for record in rig.records("in")] == ["lost", "lost"]
    assert rig.channel.lines == [LOST]


async def test_many_losses_give_one_line_per_ten_minutes(rig):
    for elapsed in (0, 120, 240, 599):
        rig.clock.elapsed = elapsed
        rig.add(age=601)
        await rig.drain()
    assert rig.channel.lines == [LOST]

    rig.clock.elapsed = 600
    rig.add(age=601)
    await rig.drain()

    assert len([r for r in rig.records("in") if r["outcome"] == "lost"]) == 5
    assert rig.channel.lines == [LOST, LOST]
    assert rig.ntfy.requests == []


async def test_graceful_stop_marks_active_and_queued_messages_lost(rig, caplog, monkeypatch):
    caplog.set_level(logging.DEBUG)
    rig.ntfy.hold = True
    texts = ("first-loss-canary", "second-loss-canary", "third-loss-canary")
    loss_counts = []
    record_inbound = rig.worker.receipts.inbound

    def capture_loss(**fields):
        if fields["outcome"] == "lost":
            loss_counts.append(sum("lost" in r.getMessage().lower() for r in caplog.records))
        return record_inbound(**fields)

    monkeypatch.setattr(rig.worker.receipts, "inbound", capture_loss)
    for text in texts:
        rig.add(text)
    async with rig.running():
        async with asyncio.timeout(2):
            await rig.ntfy.started.wait()
        assert rig.queue.qsize() == 2

    await rig.queue.join()
    assert rig.ntfy.published == []
    assert [(r["outcome"], r["byte_length"]) for r in rig.records("in")] == [
        ("lost", len(text.encode("utf-8"))) for text in texts
    ]
    assert rig.channel.lines == [LOST]
    loss_lines = [r.getMessage() for r in caplog.records if "lost" in r.getMessage().lower()]
    assert loss_lines == ["inbound Pam relay text lost"] * 3
    assert loss_counts == [1, 2, 3]
    assert all(text not in caplog.text for text in texts)


@pytest.mark.parametrize("create_worker", [False, True], ids=["never-started", "cancelled-first"])
async def test_shutdown_drains_even_if_worker_never_ran(rig, create_worker):
    dispatcher = Dispatcher(None, None, None, relay=rig.worker)
    rig.queue = dispatcher.relay_queue
    item = rig.message("stóp")
    await dispatcher.on_inbound(item)
    if create_worker:
        task = asyncio.create_task(rig.worker.run(rig.queue))
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert rig.queue.qsize() == 1
    assert rig.records("in") == []

    rig.worker.shutdown(rig.queue)
    assert rig.channel.lines == []
    assert rig.queue.empty()
    (receipt,) = rig.records("in")
    assert (receipt["outcome"], receipt["kind"], receipt["byte_length"]) == (
        "lost", "text", len(item.text.encode("utf-8")),
    )
    await asyncio.sleep(0)
    assert rig.channel.lines == [LOST]

    rig.worker.shutdown(rig.queue)
    await asyncio.sleep(0)
    async with asyncio.timeout(2):
        await rig.queue.join()
    assert rig.queue.empty()
    assert rig.records("in") == [receipt]
    assert [(r["line"], r["outcome"]) for r in rig.records("notice")] == [("lost", "sent")]
    assert rig.channel.lines == [LOST]
    assert rig.ntfy.requests == []


async def test_idle_worker_releases_the_published_message(rig):
    item_ref = weakref.ref(rig.add())
    async with rig.running() as task:
        async with asyncio.timeout(2):
            await rig.queue.join()
        assert not task.done()
        assert rig.queue.empty()
        assert len(rig.ntfy.published) == 1
        gc.collect()
        assert item_ref() is None


async def test_dispatcher_overflow_receipt_schedules_the_lost_line(rig):
    dispatcher = Dispatcher(None, None, None, relay=rig.worker)
    for _ in range(dispatcher.relay_queue.maxsize + 1):
        await dispatcher.on_inbound(rig.message())
    assert rig.channel.lines == []
    assert rig.ntfy.requests == []
    assert [r["outcome"] for r in rig.records("in")] == ["lost"]

    rig.queue = dispatcher.relay_queue
    await rig.drain()
    assert rig.channel.lines == [LOST]
    assert len(rig.ntfy.published) == dispatcher.relay_queue.maxsize


async def test_one_signed_envelope_per_message_uses_signal_timestamp_and_fixed_topic(rig):
    first = rig.add(sent_ago=7)
    second = rig.add(sent_ago=7)
    await rig.drain()

    assert len(rig.ntfy.requests) == len(rig.ntfy.published) == 2
    ids = []
    for (_, request), body, item in zip(rig.ntfy.requests, rig.ntfy.published, (first, second)):
        assert request.method == "POST"
        assert str(request.url) == f"{BASE_URL}/pam-inbox"
        assert request.headers["Authorization"] == "Bearer test-token"
        assert set(json.loads(body)) == {"v", "id", "ts", "kind", "text", "ref", "part", "mac"}
        envelope = parse_envelope("pam-inbox", KEY, body, now_ms=int(rig.clock.time() * 1000))
        assert (envelope.kind, envelope.text, envelope.ref) == ("text", item.text, "")
        assert (envelope.ts, envelope.part) == (item.timestamp, (1, 1))
        assert UUID(envelope.id).version == 4
        ids.append(envelope.id)
    assert len(set(ids)) == 2
    assert [r["envelope_id"] for r in rig.records("in")] == ids


async def test_publish_does_not_follow_redirects_to_another_topic(rig):
    rig.ntfy.redirect_once = True
    rig.add()
    await rig.drain()

    assert [str(request.url) for _, request in rig.ntfy.requests] == [f"{BASE_URL}/pam-inbox"] * 2
    assert len(rig.ntfy.published) == 1


async def test_refusals_are_all_recorded_but_notice_is_limited_to_once_per_minute(rig):
    for elapsed, notice_count in ((0, 1), (20, 1), (60, 2)):
        rig.clock.elapsed = elapsed
        previous_lines = list(rig.channel.lines)
        rig.worker.not_relayable(NotRelayable())
        assert rig.channel.lines == previous_lines
        await asyncio.sleep(0)
        assert rig.channel.lines == [NOT_PASSED] * notice_count

    assert rig.ntfy.requests == []
    assert len(rig.records("in")) == 3
    for record in rig.records("in"):
        assert record == {
            "schema_version": 7, "record_type": "relay", "relay": "pam",
            "direction": "in", "outcome": "not_relayed", "at": record["at"],
        }
    assert [(r["line"], r["outcome"]) for r in rig.records("notice")] == [
        ("not_passed", "sent"), ("not_passed", "sent"),
    ]


async def test_emoji_heavy_1700_byte_text_fits_without_ascii_escaping(rig):
    text = "🐑" * 425
    assert len(text.encode("utf-8")) == 1700
    assert len(json.dumps(text, ensure_ascii=True).encode("utf-8")) > 3000
    rig.add(text)
    await rig.drain()

    (body,) = rig.ntfy.published
    assert len(body) <= 3000
    assert text.encode("utf-8") in body
    assert json.loads(body)["text"] == text
    assert rig.channel.lines == []


async def test_text_free_logs_and_records_even_when_publish_exception_contains_text(rig, caplog):
    caplog.set_level(logging.INFO)
    rig.ntfy.available_at = 3
    rig.add()
    await rig.drain()
    rig.ntfy.available_at = float("inf")
    rig.add()
    await rig.drain()

    published, lost = rig.records("in")
    for record, outcome in ((published, "published"), (lost, "lost")):
        assert record["outcome"] == outcome
        assert record["kind"] == "text"
        assert record["byte_length"] == len(CANARY.encode("utf-8"))
        assert {"text", "ts", "channel_ref"}.isdisjoint(record)
    assert any("lost" in record.getMessage().lower() for record in caplog.records)
    # One line per message says why the publish is being retried, by class alone.
    failures = [r.getMessage() for r in caplog.records if "publish failed" in r.getMessage()]
    assert len(failures) == 2 and all("ConnectError" in line for line in failures)
    assert CANARY not in caplog.text
    assert CANARY not in rig.audit_path.read_text()
    assert "opaque-channel-ref" not in rig.audit_path.read_text()
    assert rig.channel.lines == [LOST]


async def test_failed_fixed_line_records_failed_and_still_observes_cooldown(rig):
    rig.channel.outcome = SendOutcome.FAILED
    rig.worker.not_relayable(NotRelayable())
    await asyncio.sleep(0)
    rig.worker.not_relayable(NotRelayable())
    await asyncio.sleep(0)

    assert rig.channel.lines == [NOT_PASSED]
    assert [(r["line"], r["outcome"]) for r in rig.records("notice")] == [
        ("not_passed", "failed"),
    ]


async def test_matched_reaction_is_recorded_lost_without_reaction_content(rig, caplog):
    rig.ntfy.available_at = float("inf")
    emoji = "🐑"
    ref = "00000000-0000-4000-8000-000000000000"
    reaction = RelayReaction(emoji, rig.message().timestamp, "opaque-target")
    rig.queue.put_nowait(MatchedRelayReaction(reaction, ref))
    await rig.drain()

    assert rig.ntfy.requests
    (receipt,) = rig.records("in")
    assert (receipt["outcome"], receipt["kind"], receipt["ref"]) == ("lost", "reaction", ref)
    assert "byte_length" not in receipt
    assert any("reaction" in record.getMessage().lower() for record in caplog.records)
    assert emoji not in caplog.text
    assert emoji not in rig.audit_path.read_text()
    assert rig.channel.lines == [LOST]
