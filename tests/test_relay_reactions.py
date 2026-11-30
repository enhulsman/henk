"""Relay owner reactions from raw Signal input to signed inbox output and receipts."""

import asyncio
import hmac
import json
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest

from henk.app import Dispatcher, RelayQueue
from henk.audit.logger import AuditLog
from henk.audit.relay import RelayReceipts
from henk.channel.acknowledge import OwnerAcknowledgement
from henk.channel.allowlist import AllowlistFilter
from henk.channel.base import SendOutcome
from henk.channel.signal import SignalBridgeError
from henk.events.checkpoint import OffsetCheckpoint
from henk.gate.approval import ApprovalGate, ApprovalOutcome
from henk.relay.envelope import INBOX, OUTBOX, EnvelopeReceiver, build_envelope, parse_envelope
from henk.relay.guard import RunawayGuard
from henk.relay.inbound import InboundRelay
from henk.relay.membership import RelayMembership
from henk.relay.outbound import OutboundRelay, OutboxSubscriber
from henk.relay.presence import RelayPresence
from tests.conftest import FakeBridge
from tests.test_approval_gate import SpyMutatingTool
from tests.test_relay_adapter import (
    ACCOUNT, EMOJI, GROUP_ID, OWNER, STRANGER, group_reaction, group_text, relay_adapter,
)
from tests.test_relay_inbound import BASE_URL, KEY, LOST, Clock
from tests.test_relay_membership import ROSTER, SHARED_ROSTER, running, until
from tests.test_relay_presence import NOT_ANSWERING, Stream

LONG_EMOJI = "👍" * 16 + "!"
JOINED_EMOJI = "👩🏽‍💻"
UNKNOWN_TARGET = 1_700_000_000_071


class Rig:
    def __init__(self, client, path):
        self.client = client
        self.path = path
        self.clock = Clock()
        self.bridge = FakeBridge()
        self.bridge.next_timestamp = self.ts - 20_000
        self.adapter = relay_adapter(self.bridge, max_send_attempts=1)
        self.reader = AsyncMock(return_value=ROSTER)
        self.alert = AsyncMock()
        self.membership = RelayMembership(
            (OWNER,), account=ACCOUNT, read=self.reader, alert=self.alert,
            clock=self.clock.monotonic,
        )
        self.adapter.attach_relay_membership(self.membership)
        audit = AuditLog(path / "audit.jsonl", clock=self.clock.time)
        self.acknowledgement = OwnerAcknowledgement(
            self.adapter, timeout=2, refresh_seconds=10,
        )
        self.gate = ApprovalGate(self.adapter)
        self.gate.has_pending = Mock(wraps=self.gate.has_pending)
        self.gate.deliver = Mock(wraps=self.gate.deliver)
        self.gate.deliver_reaction = Mock(wraps=self.gate.deliver_reaction)
        self.core = Mock(submit=AsyncMock())
        self.presence = RelayPresence(
            self.adapter, RelayReceipts(audit), acknowledgement=self.acknowledgement,
            membership=self.membership, clock=self.clock.monotonic,
        )
        self.inbound = InboundRelay(
            client, self.adapter, base_url=BASE_URL, token="", key=KEY, audit=audit,
            clock=self.clock.monotonic, sleep=self.clock.sleep, membership=self.membership,
            presence=self.presence,
        )
        self.restart_sender()
        self.requests = []
        self.published = []
        self.on_post = None

    @property
    def ts(self):
        return int(self.clock.time() * 1000)

    def restart_sender(self):
        self.outbound = OutboundRelay(
            self.client, self.adapter, RunawayGuard(30, 600, alert=self.alert),
            seen_path=self.path / "seen.json", receipts=self.inbound.receipts,
            base_url=BASE_URL, token="", key=KEY, clock=self.clock.monotonic,
            wall_clock=self.clock.time, membership=self.membership,
        )
        self.dispatcher = Dispatcher(
            AllowlistFilter(OWNER), self.gate, self.core, acknowledgement=self.acknowledgement,
            relay=SimpleNamespace(
                receipts=self.inbound.receipts, not_relayable=self.inbound.not_relayable,
                membership_changed=self.inbound.membership_changed,
                lookup_reaction=self.outbound.lookup_reaction,
            ),
        )
        self.queue = self.dispatcher.relay_queue = RelayQueue(20, clock=self.clock.monotonic)

    @asynccontextmanager
    async def subscribe(self):
        stream = Stream()
        subscriber = OutboxSubscriber(
            self.outbound, EnvelopeReceiver(KEY, self.alert),
            OffsetCheckpoint(self.path / "cursor"), base_url=BASE_URL, token="",
            stream=stream, on_ack=self.presence.on_ack, on_text=self.presence.on_text,
            clock=self.clock.time, mono_clock=self.clock.monotonic,
        )
        async with running(subscriber.run()):
            yield stream

    async def post(self, request):
        payload = json.loads(request.content)
        self.requests.append((self.clock.elapsed, request))
        if self.on_post is not None:
            await self.on_post(request, payload)
        self.published.append(request)
        return httpx.Response(200)

    async def dispatch(self, raw):
        item = self.adapter._convert(raw)
        if item is not None:
            await self.dispatcher.on_inbound(item)

    async def react(self, target, *, emoji=EMOJI, ts=None, **fields):
        ts = self.ts if ts is None else ts
        raw = group_reaction(**fields)
        env = raw["envelope"]
        env["timestamp"] = ts + 70
        data = env["dataMessage"]
        data["timestamp"] = ts
        data["reaction"].update(emoji=emoji, targetSentTimestamp=target)
        await self.dispatch(raw)

    async def roster(self, roster):
        self.reader.return_value = roster
        self.membership.invalidate()
        return await self.membership.check()

    def reply(self, text="Pam reply", **fields):
        return build_envelope(OUTBOX, KEY, ts=self.ts, kind="text", text=text, **fields)

    async def send_reply(self):
        reply = self.reply()
        (result,) = await self.outbound.accept("reply", reply)
        assert result.outcome == "sent"
        return reply, self.bridge.requests[-1]["returned"]

    async def fixed_line(self):
        outcome, _ = await self.adapter.send_relay(NOT_ANSWERING)
        assert outcome is SendOutcome.DELIVERED
        return self.bridge.requests[-1]["returned"]

    async def drain(self):
        async with running(self.inbound.run(self.queue)), asyncio.timeout(2):
            await self.queue.join()

    def verified(self, request):
        assert request.method == "POST"
        assert str(request.url) == f"{BASE_URL}/pam-inbox"
        return parse_envelope(INBOX, KEY, request.content, now_ms=self.ts)

    def reactions(self):
        envelopes = map(self.verified, self.published)
        return [envelope for envelope in envelopes if envelope.kind == "reaction"]

    def records(self, direction=None):
        path = self.path / "audit.jsonl"
        if not path.exists():
            return []
        rows = map(json.loads, path.read_text().splitlines())
        return [row for row in rows if direction is None or row["direction"] == direction]

    def group(self):
        return [text for recipient, text in self.bridge.sends if recipient == GROUP_ID]

    def side_effects(self):
        return len(self.requests), self.bridge.send_attempts.copy(), self.records()

    def assert_isolated(self):
        self.gate.has_pending.assert_not_called()
        self.gate.deliver.assert_not_called()
        self.gate.deliver_reaction.assert_not_called()
        assert self.core.mock_calls == []
        assert self.bridge.ack_attempts == []
        assert self.bridge.typing == []


@pytest.fixture
async def rig(tmp_path):
    async def post(request):
        return await wired.post(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(post)) as client:
        wired = Rig(client, tmp_path)
        assert await wired.membership.startup()
        yield wired


def reaction_record(outcome, ref, envelope_id=None):
    row = {
        "schema_version": 7, "record_type": "relay", "relay": "pam",
        "direction": "in", "outcome": outcome, "kind": "reaction", "ref": ref, "at": ANY,
    }
    if envelope_id is not None:
        row["envelope_id"] = envelope_id
    return row


async def test_each_emoji_set_is_signed_and_receipted_without_signal_metadata(rig, caplog):
    caplog.set_level(logging.DEBUG)
    reply, target = await rig.send_reply()
    ts = rig.ts - 15_123
    events = [(EMOJI, ts), (JOINED_EMOJI, ts + 1), (JOINED_EMOJI, ts + 2)]
    for emoji, event_ts in events:
        await rig.react(target, emoji=emoji, ts=event_ts)
    await rig.drain()

    published = rig.reactions()
    assert [(e.text, e.ts, e.ref, e.part) for e in published] == [
        (emoji, event_ts, reply.id, (1, 1)) for emoji, event_ts in events
    ]
    assert len({reply.id, *(e.id for e in published)}) == 4
    assert [rig.verified(r).kind for r in rig.published] == ["ack", "reaction", "reaction", "reaction"]
    assert rig.records("in") == [reaction_record("published", reply.id, e.id) for e in published]
    assert rig.records("notice") == []
    assert rig.group() == [reply.text]
    assert EMOJI not in caplog.text and JOINED_EMOJI not in caplog.text
    rig.assert_isolated()


@pytest.mark.parametrize("restart", [False, True], ids=["live", "seen-reloaded"])
@pytest.mark.parametrize("partial", [False, True], ids=["complete", "partial"])
async def test_later_part_names_the_message_after_complete_or_partial_delivery(rig, restart, partial):
    first = rig.reply("part one", part=(1, 3))
    second = rig.reply("part two", part=(2, 3), message_id=first.id)
    third = rig.reply("part three", part=(3, 3), message_id=first.id)
    if partial:
        rig.bridge.send_faults = [None, SignalBridgeError("scripted refusal"), None]
    for index, part in enumerate((first, second, third)):
        results = await rig.outbound.accept(str(index), part)
    (result,) = results
    assert (result.outcome, result.ack_published) == (
        ("partial", False) if partial else ("sent", True)
    )
    assert rig.bridge.requests[-1]["text"] == third.text
    target = rig.bridge.requests[-1]["returned"]
    if restart:
        assert (rig.path / "seen.json").is_file()
        rig.restart_sender()
    await rig.react(target)
    await rig.drain()

    (reaction,) = rig.reactions()
    assert reaction.ref == first.id
    assert rig.records("in") == [reaction_record("published", first.id, reaction.id)]


async def test_reaction_matches_while_outbox_ack_is_blocked(rig):
    started, release = asyncio.Event(), asyncio.Event()

    async def block_ack(_request, payload):
        if payload["kind"] == "ack":
            started.set()
            await release.wait()

    rig.on_post = block_ack
    reply = rig.reply()
    async with running(rig.outbound.accept("reply", reply)) as send, asyncio.timeout(2):
        await started.wait()
        await rig.react(rig.bridge.requests[-1]["returned"])
        await rig.drain()
        assert [e.ref for e in rig.reactions()] == [reply.id]
        assert [rig.verified(r).kind for r in rig.published] == ["reaction"]
        release.set()
        (result,) = await send
        assert result.ack_published


@asynccontextmanager
async def held_send(rig, monkeypatch):
    release = asyncio.Event()
    original = rig.bridge.send

    async def blocked_response(*args, **kwargs):
        sent_ts = await original(*args, **kwargs)
        await release.wait()
        return sent_ts

    with monkeypatch.context() as patch:
        patch.setattr(rig.bridge, "send", blocked_response)
        reply = rig.reply()
        async with running(rig.outbound.accept("reply", reply)) as send, asyncio.timeout(2):
            await until(lambda: bool(rig.bridge.requests))
            yield reply, rig.bridge.requests[-1]["returned"], release
            (result,) = await send
            assert result.ack_published


async def test_reaction_that_beats_send_response_publishes_after_it(rig, monkeypatch):
    async with held_send(rig, monkeypatch) as (reply, target, release):
        rig.clock.elapsed = 1
        ts = rig.ts
        await rig.react(target, ts=ts)
        assert rig.queue.empty() and not rig.requests
        assert rig.records() == []
        rig.clock.elapsed = 3
        release.set()
        await until(lambda: not rig.queue.empty())
        await rig.drain()
    (reaction,) = rig.reactions()
    assert (reaction.ref, reaction.ts) == (reply.id, ts)
    assert rig.records("in") == [reaction_record("published", reply.id, reaction.id)]


async def test_relay_thumbs_up_leaves_a_real_henk_approval_pending(rig):
    reply, target = await rig.send_reply()
    tool = SpyMutatingTool()
    async with running(rig.gate.authorize(tool, {"x": 1})) as decision:
        await until(lambda: any(recipient == OWNER for recipient, _ in rig.bridge.sends))
        assert rig.gate.has_pending()
        rig.gate.has_pending.reset_mock()
        sends = rig.bridge.sends.copy()
        await rig.react(target)
        await rig.drain()

        assert [e.ref for e in rig.reactions()] == [reply.id]
        rig.assert_isolated()
        assert rig.gate.has_pending() and not decision.done()
        assert tool.calls == [] and rig.bridge.sends == sends

        dm = group_text("yes")
        del dm["envelope"]["dataMessage"]["groupInfo"]
        await rig.dispatch(dm)
        assert (await asyncio.wait_for(decision, 2)).outcome is ApprovalOutcome.APPROVED


@pytest.mark.parametrize(
    "case", ["removed", "fixed-line", "old", "long-emoji", "no-sent-ref", "stranger", "owner-target"],
)
async def test_unrelayable_reactions_leave_no_side_effects(rig, caplog, case):
    caplog.set_level(logging.DEBUG)
    if case == "no-sent-ref":
        rig.bridge.send_results.append(None)
    _, target = await rig.send_reply()
    if case == "fixed-line":
        target = await rig.fixed_line()
    if case == "old":
        rig.clock.elapsed += 73 * 3600
    if case == "no-sent-ref":
        assert target is None
        target = UNKNOWN_TARGET
    assert len(LONG_EMOJI.encode("utf-8")) == 65
    before = rig.side_effects()
    caplog.clear()
    await rig.react(
        target, emoji=LONG_EMOJI if case == "long-emoji" else EMOJI,
        removed=case == "removed", sender=STRANGER if case == "stranger" else OWNER,
        target_author=OWNER if case == "owner-target" else ACCOUNT,
    )
    await rig.drain()
    assert rig.side_effects() == before
    assert any("drop" in record.getMessage().lower() for record in caplog.records)
    assert all(EMOJI not in repr(row.__dict__) and LONG_EMOJI not in repr(row.__dict__)
               for row in caplog.records)
    rig.assert_isolated()


async def test_unmatched_reactions_never_enter_a_full_queue_or_get_a_line(rig, caplog):
    caplog.set_level(logging.DEBUG)
    for _ in range(20):
        await rig.dispatch(group_text())
    assert rig.queue.full() and rig.queue.qsize() == 20
    rig.queue.put_nowait = Mock(wraps=rig.queue.put_nowait)

    await rig.react(UNKNOWN_TARGET, target_author=OWNER)
    await rig.react(UNKNOWN_TARGET)
    await asyncio.sleep(0)

    rig.queue.put_nowait.assert_not_called()
    assert rig.queue.qsize() == 20
    assert rig.side_effects() == (0, [], [])
    assert len([row for row in caplog.records if "dropped" in row.getMessage()]) == 2
    assert all(word not in caplog.text for word in (EMOJI, "lost", "not_relayed", "not_passed"))
    rig.assert_isolated()


@pytest.mark.parametrize("resume", [False, True], ids=["still-paused", "paused-then-resumed"])
async def test_only_a_matched_reaction_records_paused(rig, resume):
    reply, target = await rig.send_reply()
    fixed_line = await rig.fixed_line()
    assert await rig.roster(SHARED_ROSTER) == "paused"
    before, sends, _ = rig.side_effects()

    await rig.react(target)
    await rig.react(fixed_line)
    if resume:
        rig.clock.elapsed += 1
        assert await rig.roster(ROSTER) == "allowed"
    await rig.drain()

    assert len(rig.requests) == before
    assert rig.bridge.send_attempts == sends
    assert rig.records("in") == [reaction_record("paused", reply.id)]
    assert rig.records("notice") == []
    assert rig.presence.held_count == 0


async def test_reaction_retry_rechecks_membership(rig):
    reply, target = await rig.send_reply()

    async def pause_after_failed_post(request, payload):
        assert payload["kind"] == "reaction"
        assert await rig.roster(SHARED_ROSTER) == "paused"
        raise httpx.ConnectError("simulated outage", request=request)

    rig.on_post = pause_after_failed_post
    await rig.react(target)
    await rig.drain()
    _, attempt = rig.requests[-1]
    assert len(rig.requests) == 2
    assert rig.reactions() == []
    assert rig.records("in") == [reaction_record("paused", reply.id, rig.verified(attempt).id)]
    assert rig.group() == [reply.text] and rig.records("notice") == []
    assert rig.presence.held_count == 0


async def test_held_reaction_retries_one_envelope_until_original_arrival_deadline(rig, monkeypatch):
    async def unreachable(request, payload):
        if payload["kind"] == "reaction":
            raise httpx.ConnectError("simulated outage", request=request)

    rig.on_post = unreachable
    async with held_send(rig, monkeypatch) as (reply, target, release):
        rig.clock.elapsed = 1
        ts = rig.ts - 10_000
        await rig.react(target, ts=ts)
        assert rig.queue.empty() and rig.records() == []
        rig.clock.elapsed = 571
        release.set()
        await until(lambda: not rig.queue.empty())
    await rig.drain()

    attempts = [(at, req) for at, req in rig.requests if rig.verified(req).kind == "reaction"]
    assert len(attempts) > 1
    assert attempts[0][0] == 571 and all(571 <= at < 601 for at, _ in attempts)
    assert rig.clock.elapsed == 601
    assert len({request.content for _, request in attempts}) == 1
    reaction = rig.verified(attempts[0][1])
    assert (reaction.ts, reaction.ref) == (ts, reply.id)
    assert rig.reactions() == [] and rig.presence.held_count == 0
    assert rig.records("in") == [reaction_record("lost", reply.id, reaction.id)]
    assert rig.group() == [reply.text, LOST]
    assert [(r["line"], r["outcome"]) for r in rig.records("notice")] == [("lost", "sent")]


async def test_reaction_overflow_and_shutdown_share_texts_loss_notice_cooldown(rig):
    reply, target = await rig.send_reply()

    for _ in range(20):
        await rig.react(target)
    assert rig.queue.full() and rig.queue.qsize() == 20
    await rig.dispatch(group_text("text overflow"))
    await until(lambda: bool(rig.records("notice")))
    assert rig.group() == [reply.text, LOST]

    await rig.react(target)
    text_loss, overflow = rig.records("in")
    assert (text_loss["kind"], text_loss["outcome"]) == ("text", "lost")
    assert overflow == reaction_record("lost", reply.id)
    assert rig.queue.qsize() == 20

    rig.clock.elapsed = 599
    rig.inbound.shutdown(rig.queue)
    await rig.drain()
    assert rig.records("in") == [text_loss] + [reaction_record("lost", reply.id)] * 21
    assert rig.group() == [reply.text, LOST]

    rig.clock.elapsed = 600
    await rig.react(target)
    rig.inbound.shutdown(rig.queue)
    await rig.drain()
    assert rig.records("in")[-1] == reaction_record("lost", reply.id)
    assert rig.group() == [reply.text, LOST, LOST]
    assert [(r["line"], r["outcome"]) for r in rig.records("notice")] == [("lost", "sent")] * 2
    assert rig.reactions() == [] and rig.presence.held_count == 0


async def test_shutdown_loses_both_the_in_flight_and_waiting_reaction(rig):
    reply, target = await rig.send_reply()
    started = asyncio.Event()

    async def hold_post(_request, payload):
        assert payload["kind"] == "reaction"
        started.set()
        await asyncio.Future()

    rig.on_post = hold_post
    async with running(rig.inbound.run(rig.queue)), asyncio.timeout(2):
        await rig.react(target)
        await until(lambda: started.is_set() or bool(rig.records("in")))
        assert started.is_set(), "reaction did not reach the held inbox POST"
        await rig.react(target)
        assert rig.queue.qsize() == 1
    await rig.drain()

    reaction = rig.verified(rig.requests[-1][1])
    assert rig.records("in") == [
        reaction_record("lost", reply.id, reaction.id), reaction_record("lost", reply.id),
    ]
    assert rig.group() == [reply.text, LOST]
    assert rig.reactions() == [] and rig.presence.held_count == 0


async def test_outbox_reaction_with_valid_outbox_mac_is_discarded(rig, caplog):
    caplog.set_level(logging.DEBUG)
    ident, ref = str(uuid4()), str(uuid4())
    ts = rig.ts
    canonical = f"1|pam-outbox|{ident}|{ts}|reaction|{ref}|1,1|{EMOJI}"
    body = json.dumps({
        "v": 1, "id": ident, "ts": ts, "kind": "reaction", "text": EMOJI,
        "ref": ref, "part": [1, 1], "mac": hmac.digest(KEY, canonical.encode(), "sha256").hex(),
    })
    async with rig.subscribe() as stream:
        await stream.feed(body)
    assert rig.side_effects() == (0, [], [])
    assert not (rig.path / "seen.json").exists()
    assert rig.presence.held_count == 0 and rig.presence.last_life is None
    assert [r.getMessage() for r in caplog.records if "Pam relay discard" in r.getMessage()] == [
        "Pam relay discard (malformed)",
    ]
    assert EMOJI not in caplog.text
    rig.alert.assert_awaited_once_with(
        "Henk discarded a Pam relay message: it was not in the relay format."
    )
    rig.assert_isolated()


async def test_published_reaction_is_held_and_its_verified_ack_ends_the_presence_period(rig):
    reply, target = await rig.send_reply()
    await rig.react(target)
    await rig.drain()
    (reaction,) = rig.reactions()
    assert rig.presence.held_count == 1

    rig.clock.elapsed = 61
    assert await rig.membership.check() == "allowed"
    async with running(rig.presence.run()), rig.subscribe() as stream:
        await until(lambda: rig.group() == [reply.text, NOT_ANSWERING])
        assert rig.presence.in_period
        await stream.feed(build_envelope(OUTBOX, KEY, ts=rig.ts, kind="ack", ref=reaction.id))
        assert not rig.presence.in_period
        assert rig.presence.held_count == 0 and rig.presence.last_life == 61
        assert rig.presence.unanswered == 0
    rig.assert_isolated()


@pytest.mark.parametrize("settlement", ["returned", "failed", "cancelled", "paused", "open-period"])
async def test_verified_reaction_ack_while_the_inbox_post_is_in_flight(rig, settlement):
    reply, target = await rig.send_reply()
    await rig.presence.on_text(reply.id, reply.ts)
    if settlement == "open-period":
        rig.presence.published(str(uuid4()), kind="reaction")
        rig.clock.elapsed = 61
        async with running(rig.presence.run()):
            await until(lambda: rig.group() == [reply.text, NOT_ANSWERING])
            assert rig.presence.in_period

    prior_group, prior_notices = rig.group(), rig.records("notice")
    prior_life, prior_unanswered = rig.presence.last_life, rig.presence.unanswered
    prior_held_count = rig.presence.held_count
    prior_request_count = len(rig.requests)
    started, release = asyncio.Event(), asyncio.Event()

    async def hold_post(request, payload):
        assert payload["kind"] == "reaction"
        started.set()
        await release.wait()
        if settlement in ("failed", "paused"):
            raise httpx.ConnectError("scripted refusal", request=request)

    rig.on_post = hold_post
    async with (
        rig.subscribe() as stream,
        running(rig.inbound.run(rig.queue)) as worker,
        asyncio.timeout(2),
    ):
        await rig.react(target)
        await started.wait()
        reaction = rig.verified(rig.requests[-1][1])
        rig.clock.elapsed += 3
        ack_at = rig.clock.elapsed
        await stream.feed(build_envelope(OUTBOX, KEY, ts=rig.ts, kind="ack", ref=reaction.id))
        assert rig.records("in") == [] and not release.is_set()
        life_at_ack = rig.presence.last_life
        period_at_ack = rig.presence.in_period

        if settlement == "cancelled":
            worker.cancel()
            with pytest.raises(asyncio.CancelledError):
                await worker
        else:
            if settlement == "paused":
                assert await rig.roster(SHARED_ROSTER) == "paused"
            release.set()
            await rig.queue.join()

    assert rig.records("in") == [reaction_record("published", reply.id, reaction.id)]
    assert len(rig.requests) == prior_request_count + 1
    if settlement == "paused":
        assert await rig.roster(ROSTER) == "allowed"
    rig.clock.elapsed += 61
    async with running(rig.presence.run()):
        await asyncio.sleep(0)
        assert rig.group() == prior_group
        assert rig.records("notice") == prior_notices
        assert not rig.presence.in_period

    assert not period_at_ack
    assert life_at_ack == rig.presence.last_life == ack_at != prior_life
    assert rig.presence.unanswered == prior_unanswered
    assert rig.presence.held_count == prior_held_count
    rig.assert_isolated()
