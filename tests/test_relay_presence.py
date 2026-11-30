"""Receipt and presence behavior through the inbound and authenticated outbox workers."""

import asyncio
import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest

from henk.app import Dispatcher
from henk.audit.logger import AuditLog
from henk.audit.relay import RelayReceipts
from henk.channel.acknowledge import OwnerAcknowledgement
from henk.channel.allowlist import AllowlistFilter
from henk.config import RelayConfig
from henk.events.checkpoint import OffsetCheckpoint
from henk.relay.envelope import OUTBOX, EnvelopeReceiver, build_envelope
from henk.relay.guard import RunawayGuard
from henk.relay.inbound import InboundRelay
from henk.relay.membership import RelayMembership
from henk.relay.outbound import OutboundRelay, OutboxSubscriber
from tests.conftest import FakeBridge
from tests.test_relay_adapter import (
    ACCOUNT, GROUP_ID, MESSAGE_TS, OWNER, group_reaction, group_text, relay_adapter,
)
from tests.test_relay_membership import Clock, MemberReader, ROSTER, SHARED_ROSTER, running, until
from tests.test_relay_outbox import frame

BASE_URL = "https://relay.example.invalid"
KEY = bytes(32)
NOT_ANSWERING = "Pam is not answering right now. Your messages wait up to 72 hours."
NOT_PASSED = (
    "Not passed to Pam: I only pass plain text up to about 1,800 characters. "
    "Send it again as text, in shorter pieces."
)
LOST = "One message could not be passed to Pam and is lost. Send it again later."


class Stream:
    def __init__(self):
        self.frames = asyncio.Queue()

    async def subscribe(self, since):
        while True:
            raw, observed = await self.frames.get()
            yield raw
            observed.set()

    async def feed(self, envelope):
        observed = asyncio.Event()
        self.frames.put_nowait((frame(str(uuid4()), envelope), observed))
        await until(observed.is_set)


class Rig:
    def __init__(self, path, monkeypatch):
        self.path = path
        self.clock = Clock(monkeypatch)
        self.bridge = FakeBridge()
        self.adapter = relay_adapter(self.bridge)
        self.reader = MemberReader(self.clock)
        self.alert = AsyncMock()
        self.membership = RelayMembership(
            (OWNER,), account=ACCOUNT, read=self.reader, alert=self.alert,
            clock=self.clock.monotonic,
        )
        self.adapter.attach_relay_membership(self.membership)
        self.audit_path = path / "audit.jsonl"
        self.audit = AuditLog(self.audit_path, clock=self.clock.time)
        self.posts = []
        self.on_post = None
        self.stream = Stream()

    def make_presence(self, *, enabled=True, timings=None):
        from henk.relay.presence import RelayPresence

        timings = timings or RelayConfig("pam", GROUP_ID, (OWNER,))
        return RelayPresence(
            self.adapter, RelayReceipts(self.audit),
            acknowledgement=OwnerAcknowledgement(
                self.adapter, timeout=2, refresh_seconds=10,
            ) if enabled else None,
            membership=self.membership, clock=self.clock.monotonic,
            ack_timeout_seconds=timings.ack_timeout_seconds,
            silence_minutes=timings.silence_minutes,
        )

    @asynccontextmanager
    async def run(self, *, enabled=True, timings=None, guard_max=30):
        assert await self.membership.startup()
        self.presence = self.make_presence(enabled=enabled, timings=timings)
        self.guard = RunawayGuard(guard_max, 10, alert=self.alert, clock=self.clock.monotonic)
        async with httpx.AsyncClient(transport=httpx.MockTransport(self.post)) as client:
            inbound = InboundRelay(
                client, self.adapter, base_url=BASE_URL, token="", key=KEY, audit=self.audit,
                clock=self.clock.monotonic, membership=self.membership, presence=self.presence,
            )
            self.inbound = inbound
            self.dispatcher = Dispatcher(
                AllowlistFilter(OWNER), Mock(has_pending=lambda: False),
                Mock(submit=AsyncMock()), relay=inbound,
            )
            self.queue = self.dispatcher.relay_queue
            sender = OutboundRelay(
                client, self.adapter, self.guard, seen_path=self.path / "seen.json",
                receipts=inbound.receipts, base_url=BASE_URL, token="", key=KEY,
                clock=self.clock.monotonic, wall_clock=self.clock.time, membership=self.membership,
            )
            subscriber = OutboxSubscriber(
                sender, EnvelopeReceiver(KEY, self.alert), OffsetCheckpoint(self.path / "cursor"),
                base_url=BASE_URL, token="", stream=self.stream,
                on_ack=self.presence.on_ack, on_text=self.presence.on_text,
                clock=self.clock.time, mono_clock=self.clock.monotonic, liveness_deadline=7 * 86400,
            )
            async with (
                running(self.presence.run()),
                running(inbound.run(self.queue)),
                running(subscriber.run()),
            ):
                yield

    async def post(self, request):
        body = json.loads(request.content)
        self.posts.append(body)
        if self.on_post is not None and body["kind"] == "text":
            return await self.on_post(body)
        return httpx.Response(200)

    @property
    def ts(self):
        return int(self.clock.time() * 1000)

    async def submit(self, text="Owner text"):
        await self.dispatcher.on_inbound(self.adapter._convert(group_text(text)))

    async def publish(self):
        await self.submit()
        await self.queue.join()
        return self.posts[-1]["id"]

    def reaction(self):
        assert self.adapter._convert(group_reaction()).emoji
        ident = str(uuid4())
        self.presence.published(ident, kind="reaction")
        return ident

    async def ack(self, ref, *, ts=None, key=KEY):
        await self.stream.feed(build_envelope(
            OUTBOX, key, kind="ack", ref=ref, ts=self.ts if ts is None else ts,
        ))

    async def answer(self, text="Pam reply", *, ts=None, ident=None, part=(1, 1)):
        envelope = build_envelope(
            OUTBOX, KEY, kind="text", text=text, ts=self.ts if ts is None else ts,
            message_id=ident, part=part,
        )
        await self.stream.feed(envelope)
        return envelope.id

    async def advance(self, seconds):
        self.clock.now += seconds
        for _ in range(20):
            await asyncio.sleep(0)

    async def roster(self, roster):
        self.reader.roster = roster
        self.membership.invalidate()
        await self.membership.check()

    def group(self):
        return [text for recipient, text in self.bridge.sends if recipient == GROUP_ID]

    def records(self, direction):
        if not self.audit_path.exists():
            return []
        rows = (json.loads(line) for line in self.audit_path.read_text().splitlines())
        return [row for row in rows if row["direction"] == direction]

    def assert_not_answering(self, count):
        assert self.group().count(NOT_ANSWERING) == count
        rows = [row for row in self.records("notice") if row["line"] == "not_answering"]
        assert len(rows) == count
        assert all(
            (row["schema_version"], row["record_type"], row["outcome"]) == (7, "relay", "sent")
            for row in rows
        )


@pytest.fixture
async def rig(tmp_path, monkeypatch):
    return Rig(tmp_path, monkeypatch)


@pytest.mark.parametrize("enabled", [True, False])
async def test_ack_arrives_then_marks_read_only_for_owner(rig, enabled):
    async with rig.run(enabled=enabled):
        ref = await rig.publish()
        assert rig.bridge.ack_attempts == []
        await rig.advance(3)
        await rig.ack(ref, key=bytes([1]) * 32)
        assert rig.bridge.ack_attempts == []
        assert rig.presence.unanswered == 0
        await rig.ack(ref)
        assert rig.bridge.receipts == ([(OWNER, MESSAGE_TS)] if enabled else [])
        assert rig.presence.unanswered == 1
        assert [post["kind"] for post in rig.posts] == ["text"]


async def test_verified_ack_racing_the_post_response_counts_immediately(rig):
    async def post(body):
        assert rig.bridge.ack_attempts == []
        await rig.ack(body["id"])
        assert rig.bridge.receipts == [(OWNER, MESSAGE_TS)]
        return httpx.Response(200)

    async with rig.run():
        rig.on_post = post
        await rig.publish()
        assert rig.presence.unanswered == 1
        assert rig.bridge.ack_attempts == [("receipt", OWNER)]


async def test_failed_publication_does_not_hold_a_reference_or_arm_a_timer(rig):
    async def post(body):
        rig.clock.now += 600
        return httpx.Response(503)

    async with rig.run():
        rig.on_post = post
        ref = await rig.publish()
        assert [row["outcome"] for row in rig.records("in")] == ["lost"]
        await rig.ack(ref)
        await rig.advance(481)
        assert rig.presence.unanswered == 0
        assert not rig.presence.in_period
        assert rig.bridge.ack_attempts == []
        rig.assert_not_answering(0)


async def test_receipt_is_bounded_and_never_blocks_text_arrival(rig):
    async with rig.run():
        rig.bridge.ack_faults["receipt"] = asyncio.Event()
        ref = await rig.publish()
        await rig.ack(ref)
        assert rig.bridge.ack_attempts == [("receipt", OWNER)]
        await rig.answer()
        assert rig.presence.unanswered == 0
        await rig.advance(3)
        rig.bridge.ack_faults["receipt"].set()
        await rig.advance(0)
        assert rig.bridge.receipts == []
        assert rig.bridge.ack_attempts == [("receipt", OWNER)]


async def test_repeated_and_unknown_acks_change_nothing_even_in_a_period(rig):
    async with rig.run():
        ref = await rig.publish()
        await rig.ack(ref)
        await rig.advance(300)
        await rig.ack(ref)
        await rig.ack(str(uuid4()))
        assert rig.presence.unanswered == 1
        assert rig.presence.last_life == 0
        assert rig.bridge.ack_attempts == [("receipt", OWNER)]
        await rig.roster(rig.reader.roster)
        await rig.advance(121)
        rig.assert_not_answering(1)
        await rig.ack(ref)
        await rig.ack(str(uuid4()))
        assert rig.presence.in_period
        assert rig.presence.last_life == 0
        assert rig.bridge.ack_attempts == [("receipt", OWNER)]


async def test_hold_caps_at_500_and_evicts_the_oldest_first(rig):
    async with rig.run():
        channel_ref = rig.adapter._convert(group_text()).channel_ref
        refs = [str(uuid4()) for _ in range(502)]
        for ref in refs:
            rig.presence.published(ref, kind="text", channel_ref=channel_ref)
        for ref in refs:
            await rig.ack(ref)
        assert rig.bridge.receipts == [(OWNER, MESSAGE_TS)] * 500
        assert rig.presence.unanswered == 500
        assert rig.presence.held_count == 0
        # Probe the identities as well as the total on a new window.
        for ref in refs:
            rig.presence.published(ref, kind="text", channel_ref=channel_ref)
        for ref in refs[:2]:
            await rig.ack(ref)
        assert len(rig.bridge.receipts) == 500
        await rig.ack(refs[2])
        assert len(rig.bridge.receipts) == 501


async def test_hold_expires_at_72_hours_and_is_lost_on_restart(rig):
    async with rig.run():
        old = await rig.publish()
        await rig.advance(1)
        newer = await rig.publish()
        restarted = rig.make_presence()
        await restarted.on_ack(newer, rig.ts)
        assert restarted.held_count == restarted.unanswered == 0
        assert rig.bridge.receipts == []
        await rig.advance(72 * 3600 - 1)
        await rig.ack(old)
        assert rig.bridge.receipts == []
        await rig.ack(newer)
        assert rig.bridge.receipts == [(OWNER, MESSAGE_TS)]
    assert rig.adapter._convert(group_text()).channel_ref not in rig.audit_path.read_text()


async def test_no_ack_gives_one_line_until_a_known_ack_ends_the_period(rig):
    async with rig.run():
        ref = await rig.publish()
        await rig.advance(59)
        rig.assert_not_answering(0)
        await rig.advance(1)
        rig.assert_not_answering(1)
        await rig.publish()
        await rig.advance(61)
        rig.assert_not_answering(1)
        await rig.ack(ref)
        assert not rig.presence.in_period
        await rig.publish()
        await rig.advance(61)
        rig.assert_not_answering(2)


async def test_acked_but_silent_for_seven_minutes(rig):
    async with rig.run():
        await rig.ack(await rig.publish())
        await rig.advance(300)
        await rig.roster(rig.reader.roster)
        await rig.advance(119)
        rig.assert_not_answering(0)
        await rig.advance(2)
        rig.assert_not_answering(1)
        await rig.advance(1)
        rig.assert_not_answering(1)


async def test_busy_pam_stays_alive_through_three_answers_and_repeated_parts(rig):
    async with rig.run():
        for _ in range(3):
            await rig.ack(await rig.publish())
        assert rig.presence.unanswered == 3
        for index in range(3):
            await rig.advance(240)
            await rig.roster(rig.reader.roster)
            ident = await rig.answer(part=(1, 2))
            for part in [(1, 2), (2, 2)]:
                await rig.advance(1)
                await rig.answer(ident=ident, part=part)
            assert rig.presence.unanswered == 2 - index
            assert rig.presence.last_life == rig.clock.now
            rig.assert_not_answering(0)
        await rig.answer()
        assert rig.presence.unanswered == 0
        await rig.advance(481)
        rig.assert_not_answering(0)


async def test_authenticated_text_refreshes_life_even_when_stale_or_paused(rig):
    async with rig.run():
        for _ in range(3):
            await rig.ack(await rig.publish())
        await rig.advance(250)
        await rig.answer(ts=rig.ts - 241_000)
        await until(lambda: any(row["outcome"] == "stale" for row in rig.records("out")))
        assert rig.presence.last_life == 250
        assert rig.presence.unanswered == 2
        await rig.advance(250)
        await rig.roster(SHARED_ROSTER)
        await rig.answer()
        await until(lambda: any(row["outcome"] == "paused" for row in rig.records("out")))
        assert rig.presence.last_life == 500
        assert rig.presence.unanswered == 1
        await rig.roster(ROSTER)
        await rig.advance(419)
        assert not rig.presence.in_period
        rig.assert_not_answering(0)


@pytest.mark.parametrize("answer_first", [True, False])
async def test_answer_that_overtakes_its_ack_arms_nothing(rig, answer_first):
    async with rig.run():
        ref = await rig.publish()
        if answer_first:
            await rig.answer()
        await rig.ack(ref, ts=rig.ts - 1)
        assert rig.presence.unanswered == (0 if answer_first else 1)
        if not answer_first:
            await rig.answer()
        assert rig.presence.unanswered == 0
        await rig.advance(481)
        rig.assert_not_answering(0)


async def test_equal_timestamp_counts_and_configured_timings_apply(rig):
    timings = RelayConfig("pam", GROUP_ID, (OWNER,), ack_timeout_seconds=11, silence_minutes=0.5)
    async with rig.run(timings=timings):
        ref = await rig.publish()
        await rig.advance(10)
        rig.assert_not_answering(0)
        await rig.advance(1)
        rig.assert_not_answering(1)
        await rig.answer()
        await rig.ack(ref)
        assert rig.presence.unanswered == 1
        await rig.advance(29)
        rig.assert_not_answering(1)
        await rig.advance(2)
        rig.assert_not_answering(2)


async def test_reaction_timeout_and_ack_end_period_without_arming_silence_or_typing(rig):
    async with rig.run():
        await rig.ack(await rig.publish())
        await rig.answer()
        ref = rig.reaction()
        await rig.advance(61)
        rig.assert_not_answering(1)
        await rig.ack(ref)
        assert rig.presence.last_life == 61
        assert rig.presence.unanswered == 0
        assert not rig.presence.in_period
        await rig.advance(481)
        rig.assert_not_answering(1)
        assert rig.bridge.ack_attempts == [("receipt", OWNER)]
        assert rig.bridge.typing == []
        assert [post["kind"] for post in rig.posts] == ["text", "ack"]


@pytest.mark.parametrize("blocked_roster", [SHARED_ROSTER, None], ids=["mismatch", "unreadable"])
@pytest.mark.parametrize("mode", ["single", "ack", "reaction_ack", "two", "loss"])
async def test_notice_pending_during_membership_block(rig, blocked_roster, mode):
    async with rig.run():
        ref = await rig.publish()
        reaction = rig.reaction() if mode == "reaction_ack" else None
        await rig.advance(10)
        if mode == "two":
            await rig.publish()
        await rig.roster(blocked_roster)
        assert not rig.membership.can_send()
        if mode == "loss":
            # Job 22's dispatcher-side loss triggers its own waiting notice.
            rig.inbound.receipts.inbound(outcome="lost", kind="text", byte_length=1)
        await rig.advance(61)
        assert rig.presence.in_period
        assert rig.bridge.send_attempts == []
        assert rig.records("notice") == []
        if mode in ("ack", "reaction_ack"):
            await rig.ack(reaction if reaction is not None else ref)
            assert not rig.presence.in_period
        await rig.roster(ROSTER)
        await rig.advance(0)
        rig.assert_not_answering(0 if mode in ("ack", "reaction_ack") else 1)
        assert rig.group().count(LOST) == (1 if mode == "loss" else 0)
        await rig.advance(20)
        rig.assert_not_answering(0 if mode in ("ack", "reaction_ack") else 1)
        assert rig.group().count(LOST) == (1 if mode == "loss" else 0)


async def test_ack_cancels_waiting_line_while_queued_for_signal(rig):
    async with rig.run():
        ref = await rig.publish()
        await rig.roster(SHARED_ROSTER)
        await rig.advance(61)
        assert rig.presence.in_period
        async with rig.adapter._send_lock:
            rig.adapter.send_relay = AsyncMock(wraps=rig.adapter.send_relay)
            await rig.roster(ROSTER)
            await until(lambda: rig.adapter.send_relay.await_count == 1)
            await rig.ack(ref)
        await rig.advance(0)
        assert rig.bridge.send_attempts == []
        rig.assert_not_answering(0)


async def test_scripted_day_has_only_pam_text_and_three_receipted_lines(rig):
    async with rig.run(guard_max=1):
        await rig.answer("Pam's allowed reply")
        await until(lambda: len(rig.group()) == 1)
        await rig.answer("Pam's guard-blocked reply")
        await until(lambda: rig.guard.tripped)
        await rig.ack(await rig.publish())
        assert rig.bridge.receipts == [(OWNER, MESSAGE_TS)]

        await rig.submit(None)
        await until(lambda: NOT_PASSED in rig.group())
        rig.inbound.receipts.inbound(outcome="lost", kind="text", byte_length=1)
        await until(lambda: LOST in rig.group())

        await rig.roster(SHARED_ROSTER)
        await rig.advance(86400)
        before = list(rig.bridge.send_attempts)
        await rig.answer("Pam's membership-blocked reply")
        await rig.submit(None)
        await rig.advance(0)
        assert rig.bridge.send_attempts == before

        await rig.roster(ROSTER)
        await rig.advance(0)
        assert rig.group() == ["Pam's allowed reply", NOT_PASSED, LOST, NOT_ANSWERING]
        assert sorted(
            (row["line"], row["outcome"], row["schema_version"]) for row in rig.records("notice")
        ) == [("lost", "sent", 7), ("not_answering", "sent", 7), ("not_passed", "sent", 7)]
        assert rig.bridge.typing == []


@pytest.mark.parametrize("backoffs", [(), (1, 2), (1, 2, 4, 8, 16, 30, 30)])
async def test_silence_refreshes_an_expired_roster_without_traffic(rig, backoffs):
    async with rig.run(), running(rig.membership.run()):
        await rig.ack(await rig.publish())
        await rig.advance(420)
        assert not rig.membership.can_send()
        assert rig.reader.calls == [0]
        rig.assert_not_answering(0)

        read = asyncio.get_running_loop().create_future()
        rig.reader.script.extend([None] * len(backoffs) + [read])
        await rig.advance(1)
        expected_reads = [0, 421]
        for delay in backoffs:
            assert rig.reader.calls == expected_reads
            rig.assert_not_answering(0)
            await rig.advance(delay - 0.5)
            assert rig.reader.calls == expected_reads
            await rig.advance(0.5)
            expected_reads.append(expected_reads[-1] + delay)

        assert rig.reader.calls == expected_reads
        rig.assert_not_answering(0)
        read.set_result(ROSTER)
        await rig.advance(0)
        rig.assert_not_answering(1)
        await rig.advance(31)
        assert rig.reader.calls == expected_reads
        rig.assert_not_answering(1)


@pytest.mark.parametrize("ack_kind", [None, "text", "reaction"], ids=["recover", "text-ack", "reaction-ack"])
async def test_failed_not_answering_notice_retries_unless_ack_ends_period(rig, monkeypatch, ack_kind):
    from henk.channel.signal import SignalBridgeError

    monkeypatch.setattr(rig.adapter, "_sleep", AsyncMock())
    rig.bridge.send_faults.extend(SignalBridgeError("local stub failure") for _ in range(3))

    async with rig.run():
        ref = rig.reaction() if ack_kind == "reaction" else await rig.publish()
        await rig.advance(60)
        assert rig.presence.in_period
        assert len(rig.bridge.send_attempts) == 3
        assert rig.group() == []
        assert [(row["line"], row["outcome"]) for row in rig.records("notice")] == [
            ("not_answering", "failed"),
        ]

        await rig.advance(599)
        assert len(rig.bridge.send_attempts) == 3
        if ack_kind is not None:
            await rig.ack(ref)
            assert not rig.presence.in_period
        await rig.advance(1)

        expected = [("not_answering", "failed")]
        if ack_kind is None:
            expected.append(("not_answering", "sent"))
        assert [(row["line"], row["outcome"]) for row in rig.records("notice")] == expected
        assert rig.group() == ([NOT_ANSWERING] if ack_kind is None else [])
        assert len(rig.bridge.send_attempts) == (4 if ack_kind is None else 3)
        await rig.advance(60 if ack_kind == "text" else 601)
        assert [(row["line"], row["outcome"]) for row in rig.records("notice")] == expected
        assert rig.presence.in_period is (ack_kind is None)


async def test_ack_during_bridge_backoff_cancels_notice_before_membership_check(rig, monkeypatch):
    from henk.channel.signal import SignalBridgeError

    steps = []
    retry_wait = asyncio.Event()
    release_retry = asyncio.Event()
    send_relay = rig.adapter.send_relay
    can_send = rig.membership.can_send
    bridge_send = rig.bridge.send

    async def observed_send(text, *, check_first_send):
        def check_period():
            steps.append("period")
            check_first_send()

        return await send_relay(text, check_first_send=check_period)

    def check_permission():
        if rig.adapter._send_lock.locked():
            steps.append("member")
            asyncio.get_running_loop().call_soon(steps.append, "yield")
        return can_send()

    async def send(recipient, text, **kwargs):
        steps.append("bridge")
        return await bridge_send(recipient, text, **kwargs)

    async def backoff(_delay):
        retry_wait.set()
        await release_retry.wait()

    monkeypatch.setattr(rig.adapter, "send_relay", observed_send)
    monkeypatch.setattr(rig.membership, "can_send", check_permission)
    monkeypatch.setattr(rig.bridge, "send", send)
    monkeypatch.setattr(rig.adapter, "_sleep", backoff)
    rig.bridge.send_faults.append(SignalBridgeError("local stub failure"))

    async with rig.run():
        ref = await rig.publish()
        await rig.advance(60)
        assert retry_wait.is_set()
        assert steps == ["period", "member", "bridge", "yield"]
        await rig.ack(ref)
        assert not rig.presence.in_period
        release_retry.set()
        await rig.advance(0)

        assert len(rig.bridge.send_attempts) == 1
        assert steps == ["period", "member", "bridge", "yield", "period"]
        rig.assert_not_answering(0)


async def test_inflight_ack_shares_held_id_budget_and_evicts_oldest(rig):
    async with rig.run():
        refs = [str(uuid4()) for _ in range(500)]
        channel_ref = rig.adapter._convert(group_text()).channel_ref
        for ref in refs:
            rig.presence.published(ref, kind="text", channel_ref=channel_ref)
        assert rig.presence.held_count == 500
        await rig.advance(60)
        rig.assert_not_answering(1)

        held_during_post = []

        async def post(body):
            held_during_post.append(rig.presence.held_count)
            await rig.ack(body["id"])
            held_during_post.append(rig.presence.held_count)
            return httpx.Response(200)

        rig.on_post = post
        await rig.publish()
        rig.on_post = None
        assert not rig.presence.in_period
        assert rig.bridge.receipts == [(OWNER, MESSAGE_TS)]
        assert held_during_post == [499, 499]
        await rig.advance(421)
        assert rig.presence.in_period

        await rig.ack(refs[0])
        assert rig.presence.in_period
        assert rig.bridge.receipts == [(OWNER, MESSAGE_TS)]
        await rig.ack(refs[1])
        assert not rig.presence.in_period
        assert rig.bridge.receipts == [(OWNER, MESSAGE_TS)] * 2
        assert [row["outcome"] for row in rig.records("in")] == ["published"]


@pytest.mark.parametrize("post_outcome", ["transport-error", "cancelled", "paused"])
async def test_inflight_ack_confirms_publication_despite_post_outcome(rig, monkeypatch, post_outcome):
    post_waiting = asyncio.Event()
    release_post = asyncio.Event()
    retry_waiting = asyncio.Event()
    release_retry = asyncio.Event()
    publisher = None

    async def post(_body):
        nonlocal publisher
        publisher = asyncio.current_task()
        post_waiting.set()
        await release_post.wait()
        if post_outcome == "transport-error":
            rig.clock.now += 600  # A failed POST with no remaining retry window.
        raise httpx.ReadError("local stub failure")

    async def retry_sleep(_delay):
        retry_waiting.set()
        await release_retry.wait()

    async with rig.run():
        rig.on_post = post
        if post_outcome == "paused":
            monkeypatch.setattr(rig.inbound, "_sleep", retry_sleep)
        await rig.submit()
        await until(post_waiting.is_set)
        ref = rig.posts[0]["id"]

        if post_outcome == "paused":
            release_post.set()
            await until(retry_waiting.is_set)
        await rig.ack(ref)
        if post_outcome == "cancelled":
            publisher.cancel()
        elif post_outcome == "paused":
            await rig.roster(SHARED_ROSTER)
            assert rig.membership.paused
            release_retry.set()
        else:
            release_post.set()

        await rig.queue.join()
        assert [row["outcome"] for row in rig.records("in")] == ["published"]
        assert len(rig.posts) == 1
        await rig.ack(ref)
        assert rig.bridge.receipts == [(OWNER, MESSAGE_TS)]
        assert rig.bridge.ack_attempts == [("receipt", OWNER)]
