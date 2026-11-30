"""Membership at the dispatch, publish, and Signal transport boundaries."""

import asyncio
import json
from collections import deque
from contextlib import asynccontextmanager, suppress
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from henk.app import Dispatcher, RelayQueue
from henk.audit.logger import AuditLog
from henk.channel.allowlist import AllowlistFilter
from henk.channel.base import RelayMembershipChanged, RelayReaction, SendOutcome
from henk.channel.signal import SignalBridgeError
from henk.relay.envelope import OUTBOX, build_envelope
from henk.relay.guard import RunawayGuard
from henk.relay.inbound import InboundRelay
from henk.relay.outbound import OutboundRelay
from tests.conftest import FakeBridge
from tests.test_relay_adapter import (
    ACCOUNT, EXTRA_MEMBER, GROUP_ID, OWNER, group_reaction, group_text, relay_adapter,
)

KEY = bytes(32)
LOST = "One message could not be passed to Pam and is lost. Send it again later."
ROSTER = frozenset({OWNER, ACCOUNT})
SHARED_ROSTER = ROSTER | {EXTRA_MEMBER}
PAUSE_ALERT = (
    "Henk paused the Pam relay: the Pam group has members that are not configured, or is "
    "missing one. It resumes by itself when the members match the configuration."
)
STARTUP_ALERT = (
    "Henk did not start the Pam relay: the configured Pam group is not known to Signal "
    "on rp5. Check group_id under signal.relays."
)


class Clock:
    def __init__(self, monkeypatch):
        loop = asyncio.get_running_loop()
        start = loop.time()
        self.now = 0.0
        monkeypatch.setattr(loop, "time", lambda: start + self.now)

    def monotonic(self):
        return self.now

    def time(self):
        return 1_700_000_000 + self.now


class MemberReader:
    def __init__(self, clock):
        self.clock = clock
        self.calls = []
        self.roster = ROSTER
        self.script = deque()

    async def __call__(self):
        self.calls.append(self.clock.now)
        result = self.script.popleft() if self.script else self.roster
        if isinstance(result, asyncio.Future):
            return await result
        if isinstance(result, Exception):
            raise result
        return result


async def until(predicate):
    for _ in range(100):
        if predicate():
            return
        await asyncio.sleep(0)
    assert predicate(), "condition did not settle"


@asynccontextmanager
async def running(operation):
    task = asyncio.create_task(operation)
    try:
        yield task
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


class Rig:
    def __init__(self, tmp_path, monkeypatch):
        self.tmp_path = tmp_path
        self.clock = Clock(monkeypatch)
        self.reader = MemberReader(self.clock)
        self.bridge = FakeBridge()
        self.alert = AsyncMock()
        self.requests = []
        self.published = []
        self.reject_text = False
        self.on_reject = None

    @asynccontextmanager
    async def configured(self, members=(OWNER,), *, production_reader=False, attach=True):
        from henk.relay.membership import RelayMembership

        self.adapter = relay_adapter(self.bridge, members=members)
        self.membership = RelayMembership(
            members, account=ACCOUNT,
            read=self.adapter.read_relay_members if production_reader else self.reader,
            alert=self.alert, clock=self.clock.monotonic,
        )
        if attach:
            self.adapter.attach_relay_membership(self.membership)
        self.audit_path = self.tmp_path / "audit.jsonl"
        async with httpx.AsyncClient(transport=httpx.MockTransport(self.ntfy)) as client:
            self.inbound = InboundRelay(
                client, self.adapter, base_url="https://relay.example.invalid", token="", key=KEY,
                audit=AuditLog(self.audit_path, clock=self.clock.time),
                clock=self.clock.monotonic, membership=self.membership if attach else None,
            )
            self.outbound = OutboundRelay(
                client, self.adapter, RunawayGuard(30, 10, alert=self.alert),
                seen_path=self.tmp_path / "seen.json", receipts=self.inbound.receipts,
                base_url="https://relay.example.invalid", token="", key=KEY,
                clock=self.clock.monotonic, wall_clock=self.clock.time,
                membership=self.membership if attach else None,
            )
            self.dispatcher = Dispatcher(
                AllowlistFilter(OWNER), Mock(has_pending=lambda: False),
                Mock(submit=AsyncMock(side_effect=self.adapter.send)), relay=self.inbound,
            )
            self.queue = self.dispatcher.relay_queue
            yield self

    async def ntfy(self, request):
        body = json.loads(request.content)
        self.requests.append(body)
        if self.reject_text and body["kind"] == "text":
            if self.on_reject is not None:
                await self.on_reject()
            return httpx.Response(503)
        self.published.append(body)
        return httpx.Response(200)

    async def update(self):
        raw = group_text(None, sender=EXTRA_MEMBER)
        raw["envelope"]["dataMessage"]["groupInfo"]["type"] = "UPDATE"
        item = self.adapter._convert(raw)
        assert item == RelayMembershipChanged()
        await self.dispatcher.on_inbound(item)

    async def submit_text(self):
        await self.dispatcher.on_inbound(self.adapter._convert(group_text()))

    async def submit_notice(self):
        await self.dispatcher.on_inbound(self.adapter._convert(group_text(None)))

    async def dm(self, text):
        raw = group_text(text)
        del raw["envelope"]["dataMessage"]["groupInfo"]
        await self.dispatcher.on_inbound(self.adapter._convert(raw))

    async def reply(self, *, age=0, part=(1, 1), ident=None):
        envelope = build_envelope(
            OUTBOX, KEY, text=f"reply {part[0]}", kind="text",
            ts=int((self.clock.time() - age) * 1000), part=part, message_id=ident,
        )
        results = await self.outbound.accept(f"frame-{envelope.id}-{part[0]}", envelope)
        return results, envelope.id

    async def assert_reply(self, outcome):
        (result,), ident = await self.reply()
        assert (result.outcome, result.ack_published, result.receipt_written) == (
            outcome, outcome == "sent", True,
        )
        assert any(body["kind"] == "ack" and body["ref"] == ident for body in self.published) == (
            outcome == "sent"
        )
        assert self.outcomes("out")[-1] == outcome

    def group_attempts(self):
        return [
            req["text"] for req in self.bridge.send_attempts if req["recipient"] == GROUP_ID
        ]

    def outcomes(self, direction):
        if not self.audit_path.exists():
            return []
        records = [json.loads(line) for line in self.audit_path.read_text().splitlines()]
        return [record["outcome"] for record in records if record["direction"] == direction]


@pytest.fixture
async def rig(tmp_path, monkeypatch):
    return Rig(tmp_path, monkeypatch)


async def test_unconfigured_member_pauses_both_directions_and_suppresses_fixed_lines(rig):
    async with rig.configured(), running(rig.membership.run()):
        assert await rig.membership.startup() is True
        rig.reader.roster = SHARED_ROSTER
        await rig.update()
        assert not rig.membership.can_send()
        await until(lambda: rig.alert.await_count == 1)
        rig.alert.assert_awaited_once_with(PAUSE_ALERT)
        await rig.assert_reply("paused")
        async with running(rig.inbound.run(rig.queue)):
            await rig.submit_text()
            await rig.submit_notice()
            await until(lambda: rig.queue.empty() and not rig.queue.full())
            await rig.queue.join()
        assert rig.outcomes("in") == ["not_relayed", "paused"]
        assert rig.requests == []
        assert rig.group_attempts() == []


async def test_configured_extra_member_can_receive_fresh_replies(rig):
    rig.reader.roster = SHARED_ROSTER
    async with rig.configured((OWNER, EXTRA_MEMBER)):
        assert await rig.membership.startup() is True
        await rig.assert_reply("sent")
        assert rig.group_attempts() == ["reply 1"]
        rig.alert.assert_not_awaited()


@pytest.mark.parametrize("missing", [OWNER, ACCOUNT, EXTRA_MEMBER], ids=["owner", "henk", "extra"])
async def test_each_missing_member_pauses_and_repeated_reads_alert_once(rig, missing):
    rig.reader.roster = SHARED_ROSTER - {missing}
    async with rig.configured((OWNER, EXTRA_MEMBER)):
        assert await rig.membership.startup() is True  # The group is known.
        async with running(rig.membership.run()):
            await rig.assert_reply("paused")
            await rig.update()
            await until(lambda: len(rig.reader.calls) == 2)
            rig.clock.now = 300
            await until(lambda: len(rig.reader.calls) == 3)
            await rig.assert_reply("paused")
        assert rig.group_attempts() == []
        assert rig.requests == []
        rig.alert.assert_awaited_once_with(PAUSE_ALERT)


async def test_paused_relay_rechecks_at_five_minutes_and_resumes_without_an_update(rig):
    rig.reader.roster = SHARED_ROSTER
    async with rig.configured():
        assert await rig.membership.startup() is True
        async with running(rig.membership.run()):
            await rig.assert_reply("paused")
            rig.reader.roster = ROSTER
            rig.clock.now = 299.999
            for _ in range(6):
                await asyncio.sleep(0)
            assert rig.reader.calls == [0]
            rig.clock.now = 300
            await until(rig.membership.can_send)
            assert rig.reader.calls == [0, 300]
            await rig.assert_reply("sent")
        assert rig.group_attempts() == ["reply 1"]
        rig.alert.assert_awaited_once_with(PAUSE_ALERT)


async def test_five_minute_cutoff_and_unreadable_roster_holds_until_stale(rig):
    async with rig.configured():
        assert await rig.membership.startup() is True
        rig.clock.now = 299.999
        rig.reader.roster = None
        await rig.assert_reply("sent")
        assert rig.reader.calls == [0]
        rig.bridge.send_attempts.clear()
        rig.requests.clear()
        rig.clock.now = 300
        async with running(rig.reply(age=238)) as sending:
            await until(lambda: rig.reader.calls == [0, 300])
            assert not sending.done()
            rig.clock.now = 301
            await until(lambda: len(rig.reader.calls) >= 3)
            assert not sending.done()
            assert rig.group_attempts() == []
            assert rig.requests == []
            rig.clock.now = 302.001
            await until(sending.done)
            ((result,), _) = sending.result()
        assert rig.outcomes("out") == ["sent", "stale"]
        assert (result.outcome, result.ack_published, result.receipt_written) == ("stale", False, True)
        assert rig.group_attempts() == []
        assert rig.requests == []
        rig.alert.assert_not_awaited()


async def test_full_queue_update_discards_an_inflight_old_roster_and_stops_inbound_retry(rig):
    async with rig.configured():
        assert await rig.membership.startup() is True
        async with running(rig.membership.run()), running(rig.inbound.run(rig.queue)):
            rig.reject_text = True
            rig.clock.now = 299.5
            for _ in range(20):
                await rig.submit_text()
            await until(lambda: len(rig.requests) == 1)
            assert rig.queue.full() and rig.queue.qsize() == 19
            old_result = asyncio.get_running_loop().create_future()
            fresh_result = asyncio.get_running_loop().create_future()
            rig.reader.script.extend([old_result, fresh_result])
            rig.reader.roster = SHARED_ROSTER
            rig.clock.now = 300
            async with running(rig.reply()) as sending:
                await until(lambda: rig.reader.calls == [0, 300])
                await rig.update()
                assert rig.queue.full() and rig.queue.qsize() == 19
                assert not rig.membership.can_send()
                old_result.set_result(ROSTER)
                await until(lambda: len(rig.reader.calls) == 3)
                rig.clock.now = 300.5
                for _ in range(8):
                    await asyncio.sleep(0)
                assert not rig.membership.can_send()
                assert not sending.done()
                assert rig.group_attempts() == []
                assert len(rig.requests) == 1
                rig.reject_text = False
                fresh_result.set_result(SHARED_ROSTER)
                await until(sending.done)
                ((result,), _) = sending.result()
                assert (result.outcome, result.ack_published) == ("paused", False)
            await until(lambda: rig.outcomes("in") == ["paused"] * 20)
            await rig.queue.join()
        assert rig.published == []
        assert rig.group_attempts() == []
        rig.alert.assert_awaited_once_with(PAUSE_ALERT)


@pytest.mark.parametrize("waiting", ["reply", "notice"])
async def test_group_send_waiting_for_the_real_send_lock_rechecks_permission(rig, monkeypatch, waiting):
    async with rig.configured():
        assert await rig.membership.startup() is True
        send = rig.bridge.send
        release_dm = asyncio.Event()
        started = asyncio.Event()

        async def bridge_send(recipient, text, **kwargs):
            if text == "first DM":
                started.set()
                await release_dm.wait()
            return await send(recipient, text, **kwargs)

        monkeypatch.setattr(rig.bridge, "send", bridge_send)
        fresh_read = asyncio.get_running_loop().create_future()
        rig.reader.script.append(fresh_read)
        rig.reader.roster = SHARED_ROSTER
        async with running(rig.membership.run()), running(rig.dm("first DM")) as first_dm:
            await until(started.is_set)
            action = rig.reply() if waiting == "reply" else rig.submit_notice()
            async with running(action) as group_send:
                await until(lambda: bool(rig.adapter._send_lock._waiters))
                await rig.update()
                await until(lambda: len(rig.reader.calls) == 2)
                release_dm.set()
                await until(first_dm.done)
                await rig.dm("second DM")
                assert rig.bridge.sends == [(OWNER, "first DM"), (OWNER, "second DM")]
                assert rig.group_attempts() == []
                if waiting == "reply":
                    assert not group_send.done()
                fresh_read.set_result(SHARED_ROSTER)
                await until(lambda: rig.alert.await_count == 1)
                if waiting == "reply":
                    await until(group_send.done)
                    ((result,), _) = group_send.result()
                    assert (result.outcome, result.ack_published) == ("paused", False)
        assert rig.group_attempts() == []
        assert rig.requests == []


async def test_group_retry_rechecks_after_signal_backoff_and_leaves_dm_available(rig):
    async with rig.configured():
        assert await rig.membership.startup() is True
        rig.bridge.send_faults.append(SignalBridgeError("local stub failure"))
        fresh_read = asyncio.get_running_loop().create_future()
        rig.reader.script.append(fresh_read)
        rig.reader.roster = SHARED_ROSTER
        async with running(rig.membership.run()), running(rig.reply()) as sending:
            await until(lambda: rig.group_attempts() == ["reply 1"])
            await rig.update()
            await until(lambda: len(rig.reader.calls) == 2)
            rig.clock.now = 1
            async with running(rig.dm("owner reply")) as dm:
                await until(dm.done)
                dm.result()
            assert rig.bridge.sends == [(OWNER, "owner reply")]
            assert rig.group_attempts() == ["reply 1"]
            fresh_read.set_result(SHARED_ROSTER)
            await until(sending.done)
            ((result,), _) = sending.result()
        assert (result.outcome, result.ack_published) == ("paused", False)
        assert rig.requests == []


async def test_next_multipart_send_checks_again_after_a_group_update(rig, monkeypatch):
    async with rig.configured():
        assert await rig.membership.startup() is True
        send = rig.bridge.send

        async def bridge_send(recipient, text, **kwargs):
            result = await send(recipient, text, **kwargs)
            if recipient == GROUP_ID and text == "reply 1":
                rig.reader.roster = SHARED_ROSTER
                await rig.update()
            return result

        monkeypatch.setattr(rig.bridge, "send", bridge_send)
        results, ident = await rig.reply(part=(1, 2))
        assert results == ()
        (result,), _ = await rig.reply(part=(2, 2), ident=ident)
        assert (result.outcome, result.ack_published) == ("paused", False)
        assert rig.group_attempts() == ["reply 1"]
        assert rig.requests == []


async def test_first_send_check_must_precede_fresh_permission_under_signal_lock(rig, monkeypatch):
    async with rig.configured():
        assert await rig.membership.startup()
        rig.clock.now = 299
        lock = rig.adapter._send_lock
        send_relay = rig.adapter.send_relay
        can_send = rig.membership.can_send
        last_check = None
        reached_bridge = []

        def check_permission():
            nonlocal last_check
            allowed = can_send()
            if lock.locked() and allowed:
                last_check = object()
                token = last_check

                def yielded_after_check():
                    nonlocal last_check
                    if last_check is token:
                        last_check = None

                asyncio.get_running_loop().call_soon(yielded_after_check)
            return allowed

        async def expire_during_first_check(text, *, check_first_send=None):
            def check():
                nonlocal last_check
                last_check = None
                rig.clock.now = 300
                check_first_send()

            return await send_relay(text, check_first_send=check if check_first_send else None)

        bridge_send = rig.bridge.send

        async def checked_bridge_send(recipient, text, **kwargs):
            nonlocal last_check
            reached_bridge.append(text)
            if not (lock.locked() and last_check is not None and can_send()):
                pytest.fail("group bridge called without an immediately preceding fresh permission check")
            last_check = None
            return await bridge_send(recipient, text, **kwargs)

        write_seen = rig.outbound._write_seen

        def checked_write_seen(state):
            if lock.locked():
                pytest.fail("seen state written with the Signal send lock held")
            write_seen(state)

        monkeypatch.setattr(rig.membership, "can_send", check_permission)
        monkeypatch.setattr(rig.adapter, "send_relay", expire_during_first_check)
        monkeypatch.setattr(rig.bridge, "send", checked_bridge_send)
        monkeypatch.setattr(rig.outbound, "_write_seen", checked_write_seen)
        fresh_read = asyncio.get_running_loop().create_future()
        rig.reader.script.append(fresh_read)
        pending, ident = await rig.reply(part=(1, 2))
        assert pending == ()

        async with running(rig.reply(part=(2, 2), ident=ident)) as sending:
            await until(lambda: len(rig.reader.calls) == 2 or sending.done())
            assert rig.reader.calls == [0, 300]
            assert not sending.done() and not lock.locked()
            assert reached_bridge == []
            assert not (rig.tmp_path / "seen.json").exists()
            fresh_read.set_result(ROSTER)
            await until(sending.done)
            ((result,), _) = sending.result()
        assert reached_bridge == ["reply 1", "reply 2"]
        assert (result.outcome, result.ack_published) == ("sent", True)


@pytest.mark.parametrize(
    ("production_reader", "read_result"),
    [
        pytest.param(False, None, id="unknown-group"),
        pytest.param(False, OSError("local stub failure"), id="unavailable"),
        pytest.param(False, {"members": list(ROSTER)}, id="unverified-shape"),
        pytest.param(True, None, id="probe-7.5-pending"),
    ],
)
async def test_unknown_startup_keeps_relay_off_and_alerts_once(rig, production_reader, read_result):
    rig.reader.script.append(read_result)
    async with rig.configured(production_reader=production_reader):
        assert await rig.membership.startup() is False
        assert not rig.membership.can_send()
        rig.alert.assert_awaited_once_with(STARTUP_ALERT)
        assert rig.group_attempts() == []
        assert rig.requests == []


@pytest.mark.parametrize("startup", ["missing", "not-started", "failed"])
async def test_unverified_startup_blocks_every_group_send_but_allows_dm(rig, startup):
    async with rig.configured(attach=startup != "missing"):
        if startup == "failed":
            rig.reader.roster = None
            assert await rig.membership.startup() is False

        assert await rig.adapter.send_relay("group text") == (SendOutcome.FAILED, None)
        await rig.assert_reply("failed")
        await rig.submit_notice()
        async with running(rig.inbound.run(rig.queue)):
            await until(lambda: rig.inbound._notice_tasks["not_passed"].done())
        await rig.dm("direct reply")

        assert rig.outcomes("in") == ["not_relayed"]
        assert rig.requests == []
        assert rig.group_attempts() == []
        assert rig.bridge.sends == [(OWNER, "direct reply")]


async def test_unreadable_roster_allows_inbox_text_after_startup(rig):
    async with rig.configured():
        assert await rig.membership.startup() is True
        rig.reader.roster = OSError("roster unavailable")
        await rig.update()
        async with running(rig.inbound.run(rig.queue)):
            await rig.submit_text()
            await until(lambda: bool(rig.outcomes("in")))
            assert rig.outcomes("in") == ["published"]
            assert [body["kind"] for body in rig.published] == ["text"]
            assert not rig.membership.can_send()

            rig.reader.roster = SHARED_ROSTER
            await rig.update()
            assert await rig.membership.check() == "paused"
            await rig.submit_text()
            await rig.queue.join()
        assert rig.outcomes("in") == ["published", "paused"]
        assert len(rig.requests) == 1


@pytest.mark.parametrize("blocked", ["unknown", "paused"])
async def test_blocked_losses_flush_once_on_verification_and_share_the_cooldown(rig, blocked):
    async with rig.configured():
        assert await rig.membership.startup() is True
        rig.queue = rig.dispatcher.relay_queue = RelayQueue(20, clock=rig.clock.monotonic)
        rig.reject_text = True
        rig.reader.roster = None
        await rig.update()
        async with running(rig.inbound.run(rig.queue)):
            await rig.submit_notice()
            await until(lambda: rig.inbound._notice_tasks["not_passed"].done())
            assert rig.group_attempts() == []

            async def end_outage_attempt():
                # The POST fails after its arrival deadline, with no group
                # permission at the moment the worker records the loss.
                rig.clock.now = 600
                if blocked == "paused":
                    rig.reader.roster = SHARED_ROSTER
                    await rig.update()
                    assert await rig.membership.check() == "paused"

            rig.on_reject = end_outage_attempt
            if blocked == "paused":
                # Let this POST start on a verified roster before the mismatch.
                rig.reader.roster = ROSTER
                await rig.update()
                assert await rig.membership.check() == "allowed"
            await rig.submit_text()
            await until(lambda: "lost" in rig.outcomes("in"))
            # The dispatcher uses this same receipt when an arrival overflows.
            rig.inbound.receipts.inbound(outcome="lost", kind="text", byte_length=1)
            rig.inbound.receipts.inbound(outcome="lost", kind="text", byte_length=1)
            for _ in range(8):
                await asyncio.sleep(0)
            assert rig.outcomes("in").count("lost") == 3
            assert rig.group_attempts() == []
            assert rig.published == []

            rig.reader.roster = ROSTER
            await rig.update()
            assert await rig.membership.check() == "allowed"
            await until(lambda: rig.group_attempts() == [LOST])
            rig.inbound.receipts.inbound(outcome="lost", kind="text", byte_length=1)
            for _ in range(8):
                await asyncio.sleep(0)
            assert rig.group_attempts() == [LOST]

            rig.clock.now += 600
            assert await rig.membership.check() == "allowed"
            rig.inbound.receipts.inbound(outcome="lost", kind="text", byte_length=1)
            await until(lambda: len(rig.group_attempts()) == 2)
            assert rig.group_attempts() == [LOST, LOST]


@pytest.mark.parametrize("blocked_at_minute_one", [False, True], ids=["allowed", "blocked"])
async def test_loss_inside_cooldown_is_dropped_even_if_blocked(rig, blocked_at_minute_one):
    async with rig.configured(), running(rig.inbound.run(rig.queue)):
        assert await rig.membership.startup()

        def lose_text():
            rig.inbound.receipts.inbound(outcome="lost", kind="text", byte_length=1)

        lose_text()
        await until(lambda: rig.outcomes("notice") == ["sent"])
        rig.clock.now = 60
        if blocked_at_minute_one:
            rig.reader.roster = SHARED_ROSTER
            await rig.update()
            assert await rig.membership.check() == "paused"
        lose_text()

        rig.clock.now = 599
        rig.reader.roster = ROSTER
        await rig.update()
        assert await rig.membership.check() == "allowed"
        for _ in range(10):
            await asyncio.sleep(0)
        rig.clock.now = 600
        for _ in range(10):
            await asyncio.sleep(0)
        assert rig.bridge.sends == [(GROUP_ID, LOST)]
        assert rig.outcomes("notice") == ["sent"]
        assert not rig.inbound._lost_pending.is_set()

        rig.reader.roster = SHARED_ROSTER
        await rig.update()
        assert await rig.membership.check() == "paused"
        lose_text()
        await until(rig.inbound._lost_pending.is_set)
        assert rig.bridge.sends == [(GROUP_ID, LOST)]
        rig.reader.roster = ROSTER
        await rig.update()
        assert await rig.membership.check() == "allowed"
        await until(lambda: rig.outcomes("notice") == ["sent", "sent"])
        assert rig.bridge.sends == [(GROUP_ID, LOST)] * 2
        assert not rig.inbound._lost_pending.is_set()


async def test_failed_waiting_loss_retries_after_ten_minutes(rig, monkeypatch):
    async with rig.configured(), running(rig.inbound.run(rig.queue)):
        assert await rig.membership.startup()
        rig.reader.roster = SHARED_ROSTER
        await rig.update()
        assert await rig.membership.check() == "paused"
        rig.inbound.receipts.inbound(outcome="lost", kind="text", byte_length=1)
        await until(rig.inbound._lost_pending.is_set)
        assert rig.group_attempts() == []

        monkeypatch.setattr(rig.adapter, "_sleep", AsyncMock())
        rig.bridge.send_faults.extend(SignalBridgeError("local stub failure") for _ in range(3))
        rig.reader.roster = ROSTER
        await rig.update()
        assert await rig.membership.check() == "allowed"
        await until(lambda: rig.outcomes("notice") == ["failed"])
        assert rig.group_attempts() == [LOST] * 3
        assert rig.bridge.sends == []
        assert rig.inbound._lost_pending.is_set()

        rig.clock.now = 599
        assert await rig.membership.check() == "allowed"
        for _ in range(10):
            await asyncio.sleep(0)
        assert rig.group_attempts() == [LOST] * 3
        assert rig.outcomes("notice") == ["failed"]

        rig.clock.now = 600
        await until(lambda: rig.outcomes("notice") == ["failed", "sent"])
        assert rig.group_attempts() == [LOST] * 4
        assert rig.bridge.sends == [(GROUP_ID, LOST)]
        assert not rig.inbound._lost_pending.is_set()


async def test_inbox_retry_and_queued_text_remember_a_pause_that_ended(rig):
    async with rig.configured():
        assert await rig.membership.startup() is True
        rig.queue = rig.dispatcher.relay_queue = RelayQueue(20, clock=rig.clock.monotonic)
        rig.reject_text = True
        await rig.submit_text()
        await rig.submit_text()
        async with running(rig.inbound.run(rig.queue)):
            await until(lambda: len(rig.requests) == 1)
            rig.clock.now = 0.25
            rig.reader.roster = SHARED_ROSTER
            await rig.update()
            assert await rig.membership.check() == "paused"
            rig.clock.now = 0.5
            rig.reader.roster = ROSTER
            await rig.update()
            assert await rig.membership.check() == "allowed"
            assert len(rig.requests) == 1

            rig.reject_text = False
            rig.clock.now = 1.1
            await rig.submit_text()
            await rig.queue.join()
        assert rig.outcomes("in") == ["paused", "paused", "published"]
        assert len(rig.requests) == 2
        assert len(rig.published) == 1


async def test_first_outbox_part_during_pause_closes_immediately_and_sibling_is_late(rig):
    async with rig.configured():
        assert await rig.membership.startup() is True
        rig.reader.roster = SHARED_ROSTER
        await rig.update()
        assert await rig.membership.check() == "paused"
        results, ident = await rig.reply(part=(1, 2))
        assert [result.outcome for result in results] == ["paused"]
        assert results[0].ack_published is False
        assert rig.outbound.next_deadline is None

        rig.clock.now = 1
        rig.reader.roster = ROSTER
        await rig.update()
        assert await rig.membership.check() == "allowed"
        (late,), _ = await rig.reply(part=(2, 2), ident=ident)
        assert (late.outcome, late.ack_published) == ("late", False)
        assert rig.outcomes("out") == ["paused", "late"]
        assert rig.group_attempts() == []
        assert rig.requests == []
        await rig.assert_reply("sent")


async def test_direct_accept_samples_pause_before_waiting_for_sender_lock(rig, monkeypatch):
    async with rig.configured():
        assert await rig.membership.startup()
        bridge_send = rig.bridge.send
        entered, release, arriving = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def hold_first_response(recipient, text, **kwargs):
            result = await bridge_send(recipient, text, **kwargs)
            if not entered.is_set():
                entered.set()
                await release.wait()
            return result

        async def arrive_during_pause():
            arriving.set()
            return await rig.reply(part=(1, 2))

        monkeypatch.setattr(rig.bridge, "send", hold_first_response)
        async with running(rig.reply()) as first:
            await until(entered.is_set)
            rig.reader.roster = SHARED_ROSTER
            await rig.update()
            assert await rig.membership.check() == "paused"
            async with running(arrive_during_pause()) as paused:
                await until(arriving.is_set)
                assert rig.outbound._lock.locked() and not paused.done()
                rig.reader.roster = ROSTER
                await rig.update()
                assert await rig.membership.check() == "allowed"
                release.set()
                await until(paused.done)
                results, ident = paused.result()
            ((initial,), initial_id) = first.result()

        assert (initial.outcome, initial.ack_published) == ("sent", True)
        assert [(result.outcome, result.ack_published) for result in results] == [("paused", False)]
        (late,), _ = await rig.reply(part=(2, 2), ident=ident)
        assert (late.outcome, late.ack_published) == ("late", False)
        assert rig.group_attempts() == ["reply 1"]
        assert [body["ref"] for body in rig.published] == [initial_id]
        await rig.assert_reply("sent")


async def test_outbox_part_wait_remembers_a_pause_that_ended(rig):
    async with rig.configured():
        assert await rig.membership.startup() is True
        results, ident = await rig.reply(part=(1, 2))
        assert results == ()
        rig.clock.now = 1
        rig.reader.roster = SHARED_ROSTER
        await rig.update()
        assert await rig.membership.check() == "paused"
        rig.clock.now = 2
        rig.reader.roster = ROSTER
        await rig.update()
        assert await rig.membership.check() == "allowed"
        rig.clock.now = 5
        (result,) = await rig.outbound.expire()
        assert (result.envelope_id, result.outcome, result.ack_published) == (ident, "paused", False)
        assert rig.outcomes("out") == ["paused"]
        assert rig.group_attempts() == []
        assert rig.requests == []
        await rig.assert_reply("sent")


@pytest.mark.parametrize("age, expected", [(240, "sent"), (239, "sent")])
async def test_reply_age_is_not_checked_again_after_a_bridge_try(rig, monkeypatch, age, expected):
    async with rig.configured():
        assert await rig.membership.startup()
        rig.bridge.send_faults.append(SignalBridgeError("local stub failure"))
        delays = []

        async def backoff(delay):
            delays.append(delay)
            assert rig.group_attempts() == ["reply 1"]
            assert rig.bridge.sends == []
            assert not (rig.tmp_path / "seen.json").exists()
            rig.clock.now += delay

        monkeypatch.setattr(rig.adapter, "_sleep", backoff)
        (result,), ident = await rig.reply(age=age)
        sent = expected == "sent"
        assert delays == [1]
        assert (result.outcome, result.ack_published, result.receipt_written) == (
            expected, sent, True,
        )
        assert rig.group_attempts() == ["reply 1"] * (2 if sent else 1)
        assert rig.bridge.sends == ([(GROUP_ID, "reply 1")] if sent else [])
        assert rig.outcomes("out") == [expected]
        rows = [json.loads(line) for line in rig.audit_path.read_text().splitlines()]
        assert [row["parts_sent"] for row in rows if row["direction"] == "out"] == [int(sent)]
        assert [body["ref"] for body in rig.published if body["kind"] == "ack"] == (
            [ident] if sent else []
        )


async def test_reply_accepted_before_lost_bridge_response_is_retried_after_age_limit(
    rig, monkeypatch,
):
    async with rig.configured():
        assert await rig.membership.startup()
        send = rig.bridge.send

        async def lose_first_response(recipient, text, **kwargs):
            timestamp = await send(recipient, text, **kwargs)
            if len(rig.bridge.sends) == 1:
                raise SignalBridgeError("local stub lost the response")
            return timestamp

        async def backoff(delay):
            assert delay == 1
            assert rig.bridge.sends == [(GROUP_ID, "reply 1")]
            assert rig.outcomes("out") == []
            assert rig.published == []
            assert not (rig.tmp_path / "seen.json").exists()
            rig.clock.now += delay

        monkeypatch.setattr(rig.bridge, "send", lose_first_response)
        monkeypatch.setattr(rig.adapter, "_sleep", backoff)
        (result,), ident = await rig.reply(age=240)

        assert (result.outcome, result.ack_published, result.receipt_written) == ("sent", True, True)
        assert rig.bridge.sends == [(GROUP_ID, "reply 1")] * 2
        assert [(body["kind"], body["ref"]) for body in rig.published] == [("ack", ident)]
        rows = [json.loads(line) for line in rig.audit_path.read_text().splitlines()]
        out = [row for row in rows if row["direction"] == "out"]
        assert [(row["outcome"], row["parts_sent"]) for row in out] == [("sent", 1)]


async def test_reply_expiring_in_membership_wait_after_a_bridge_try_closes_failed(rig, monkeypatch):
    async with rig.configured():
        assert await rig.membership.startup()
        rig.clock.now = 299
        rig.bridge.send_faults.append(SignalBridgeError("local stub failure"))

        async def expire_roster_during_backoff(delay):
            assert delay == 1
            assert rig.group_attempts() == ["reply 1"]
            rig.clock.now += delay
            assert not rig.membership.can_send()

        monkeypatch.setattr(rig.adapter, "_sleep", expire_roster_during_backoff)
        (result,), _ = await rig.reply(age=240)

        assert (result.outcome, result.ack_published, result.receipt_written) == (
            "failed", False, True,
        )
        assert rig.group_attempts() == ["reply 1"]
        assert rig.bridge.sends == []
        assert rig.requests == []
        rows = [json.loads(line) for line in rig.audit_path.read_text().splitlines()]
        assert [(row["outcome"], row["parts_sent"]) for row in rows] == [("failed", 0)]


async def test_reply_still_expires_when_permission_blocks_its_first_bridge_call(rig, monkeypatch):
    async with rig.configured():
        assert await rig.membership.startup()
        rig.clock.now = 299
        send_relay = rig.adapter.send_relay

        async def expire_roster_before_first_attempt(text, *, check_first_send):
            def check():
                rig.clock.now = 300
                check_first_send()

            return await send_relay(text, check_first_send=check)

        async def restore_permission():
            assert rig.clock.now == 300
            assert rig.group_attempts() == []
            rig.clock.now = 301
            return ROSTER

        monkeypatch.setattr(rig.adapter, "send_relay", expire_roster_before_first_attempt)
        monkeypatch.setattr(rig.membership, "_read", restore_permission)
        (result,), _ = await rig.reply(age=239)

        assert rig.membership.can_send()
        assert (result.outcome, result.ack_published, result.receipt_written) == (
            "stale", False, True,
        )
        assert rig.group_attempts() == []
        assert rig.bridge.sends == []
        assert rig.requests == []
        assert rig.outcomes("out") == ["stale"]


async def send_reply_after_membership_recovers(rig, monkeypatch, bridge_error):
    assert await rig.membership.startup()
    if bridge_error:
        rig.bridge.send_faults.append(SignalBridgeError("local stub failure"))

        async def backoff(delay):
            rig.clock.now += delay
            rig.membership.invalidate()

        monkeypatch.setattr(rig.adapter, "_sleep", backoff)
    else:
        send_relay = rig.adapter.send_relay

        async def block_first_callback(text, *, check_first_send):
            def check():
                check_first_send()
                if rig.clock.now == 0:
                    rig.membership.invalidate()

            return await send_relay(text, check_first_send=check)

        monkeypatch.setattr(rig.adapter, "send_relay", block_first_callback)

    fresh_read = asyncio.get_running_loop().create_future()
    rig.reader.script.append(fresh_read)
    async with running(rig.reply(age=30)) as sending:
        await until(lambda: len(rig.reader.calls) == 2 or sending.done())
        assert not sending.done()
        assert len(rig.reader.calls) == 2
        assert rig.group_attempts() == (["reply 1"] if bridge_error else [])
        assert rig.requests == []
        assert rig.outcomes("out") == []
        rig.clock.now = 60
        fresh_read.set_result(ROSTER)
        await until(sending.done)
        (result,), ident = sending.result()
    assert rig.group_attempts() == ["reply 1"] * (2 if bridge_error else 1)
    assert rig.bridge.sends == [(GROUP_ID, "reply 1")]
    return result, ident


@pytest.mark.parametrize("bridge_error", [False, True], ids=["first-callback", "retry"])
async def test_fresh_reply_resumes_after_membership_blocks_a_send(rig, monkeypatch, bridge_error):
    async with rig.configured():
        result, ident = await send_reply_after_membership_recovers(rig, monkeypatch, bridge_error)
        assert (result.outcome, result.ack_published, result.receipt_written) == ("sent", True, True)
        assert [(body["kind"], body["ref"]) for body in rig.published] == [("ack", ident)]
        rows = [json.loads(line) for line in rig.audit_path.read_text().splitlines()]
        assert [(row["outcome"], row["parts_sent"]) for row in rows] == [("sent", 1)]


async def test_reply_becoming_stale_under_signal_lock_never_reaches_bridge(rig):
    async with rig.configured():
        assert await rig.membership.startup()
        lock = rig.adapter._send_lock
        async with running(rig.reply(age=239)) as sending:
            async with lock:
                await until(lambda: bool(lock._waiters))
                rig.clock.now = 2
            await until(sending.done)
            (result,), _ = sending.result()
        assert (result.outcome, result.ack_published, result.receipt_written) == ("stale", False, True)
        assert rig.group_attempts() == []
        assert rig.requests == []
        assert rig.outcomes("out") == ["stale"]


@pytest.mark.parametrize(("parts_sent", "outcome"), [(0, "failed"), (1, "partial")])
async def test_multipart_reply_expiring_in_membership_wait_uses_confirmed_progress(
    rig, monkeypatch, parts_sent, outcome,
):
    async with rig.configured():
        assert await rig.membership.startup()
        rig.bridge.send_faults.extend([None] * parts_sent + [SignalBridgeError("local stub failure")])

        async def backoff(delay):
            rig.clock.now += delay
            rig.membership.invalidate()

        monkeypatch.setattr(rig.adapter, "_sleep", backoff)
        fresh_read = asyncio.get_running_loop().create_future()
        rig.reader.script.append(fresh_read)
        pending, ident = await rig.reply(part=(1, 2), age=230)
        assert pending == ()
        async with running(rig.reply(part=(2, 2), ident=ident, age=230)) as sending:
            await until(lambda: len(rig.reader.calls) == 2 or sending.done())
            assert not sending.done()
            assert len(rig.reader.calls) == 2
            assert rig.group_attempts() == ["reply 1", "reply 2"][:parts_sent + 1]
            assert rig.bridge.sends == [(GROUP_ID, "reply 1")][:parts_sent]
            assert rig.outcomes("out") == []
            rig.clock.now = 11
            await until(sending.done)
            (result,), _ = sending.result()
        assert (result.outcome, result.ack_published, result.receipt_written) == (outcome, False, True)
        assert rig.group_attempts() == ["reply 1", "reply 2"][:parts_sent + 1]
        assert rig.requests == []
        rows = [json.loads(line) for line in rig.audit_path.read_text().splitlines()]
        assert [(row["outcome"], row["parts_sent"], row["parts_total"]) for row in rows] == [
            (outcome, parts_sent, 2),
        ]


@pytest.mark.parametrize("bridge_error", [False, True], ids=["first-callback", "retry"])
async def test_reaction_window_uses_first_bridge_attempt_after_membership_block(
    rig, monkeypatch, bridge_error,
):
    async with rig.configured():
        result, ident = await send_reply_after_membership_recovers(rig, monkeypatch, bridge_error)
        assert result.outcome == "sent"
        monkeypatch.setattr(rig.inbound, "lookup_reaction", rig.outbound.lookup_reaction, raising=False)
        admit = Mock(wraps=rig.dispatcher.admit_relay)
        monkeypatch.setattr(rig.dispatcher, "admit_relay", admit)

        async def react():
            raw = group_reaction()
            raw["envelope"]["timestamp"] = int(rig.clock.time() * 1000)
            raw["envelope"]["dataMessage"]["reaction"]["targetSentTimestamp"] = (
                rig.bridge.requests[0]["returned"]
            )
            item = rig.adapter._convert(raw)
            assert isinstance(item, RelayReaction)
            await rig.dispatcher.on_inbound(item)
            return item

        first_attempt = 0 if bridge_error else 60
        rig.clock.now = first_attempt + 72 * 3600 - 1
        item = await react()
        queued = rig.queue.get_nowait()
        rig.queue.task_done()
        assert (queued.reaction, queued.ref) == (item, ident)
        admit.assert_called_once()
        admit.reset_mock()

        rig.clock.now = first_attempt + 72 * 3600 + 1
        await react()
        admit.assert_not_called()
        assert rig.queue.empty()
        assert rig.outcomes("in") == rig.outcomes("notice") == []
        assert rig.bridge.receipts == []
        assert rig.bridge.sends == [(GROUP_ID, "reply 1")]
        seen = json.loads((rig.tmp_path / "seen.json").read_text())[ident]
        stamp = seen.get("sent_at", {}).get("1", seen["closed_at"])
        assert stamp == rig.clock.time() - 72 * 3600 - 1
