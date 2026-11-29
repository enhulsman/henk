"""Membership at the dispatch, publish, and Signal transport boundaries."""

import asyncio
import json
from collections import deque
from contextlib import asynccontextmanager, suppress
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from henk.app import Dispatcher
from henk.audit.logger import AuditLog
from henk.channel.allowlist import AllowlistFilter
from henk.channel.base import RelayMembershipChanged
from henk.channel.signal import SignalBridgeError
from henk.relay.envelope import OUTBOX, build_envelope
from henk.relay.guard import RunawayGuard
from henk.relay.inbound import InboundRelay
from henk.relay.outbound import OutboundRelay
from tests.conftest import FakeBridge
from tests.test_relay_adapter import ACCOUNT, EXTRA_MEMBER, GROUP_ID, OWNER, group_text, relay_adapter

KEY = bytes(32)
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

    @asynccontextmanager
    async def configured(self, members=(OWNER,), *, production_reader=False):
        from henk.relay.membership import RelayMembership

        self.adapter = relay_adapter(self.bridge, members=members)
        self.membership = RelayMembership(
            members, account=ACCOUNT,
            read=self.adapter.read_relay_members if production_reader else self.reader,
            alert=self.alert, clock=self.clock.monotonic,
        )
        self.adapter.attach_relay_membership(self.membership)
        self.audit_path = self.tmp_path / "audit.jsonl"
        async with httpx.AsyncClient(transport=httpx.MockTransport(self.ntfy)) as client:
            self.inbound = InboundRelay(
                client, self.adapter, base_url="https://relay.example.invalid", token="", key=KEY,
                audit=AuditLog(self.audit_path, clock=self.clock.time),
                clock=self.clock.monotonic, membership=self.membership,
            )
            self.outbound = OutboundRelay(
                client, self.adapter, RunawayGuard(30, 10, alert=self.alert),
                seen_path=self.tmp_path / "seen.json", receipts=self.inbound.receipts,
                base_url="https://relay.example.invalid", token="", key=KEY,
                clock=self.clock.monotonic, wall_clock=self.clock.time, membership=self.membership,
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
