"""Dispatcher tests for relay routing and bounded admission."""

import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, Mock

import pytest

from henk.agent.commands import OwnerCommands
from henk.app import App, Dispatcher, MatchedRelayReaction, RelayQueue
from henk.audit import AuditLog, RelayReceipts, read_audit_records
from henk.channel.allowlist import AllowlistFilter
from henk.channel.base import (
    NotRelayable,
    RelayMembershipChanged,
    RelayMessage,
    RelayReaction,
)
from tests.conftest import FakeBridge
from tests.test_app import OWNER, ScriptedSession, _cancel, _msg, _until, _wire
from tests.test_relay_adapter import OWNER as SIGNAL_OWNER
from tests.test_relay_adapter import group_text, relay_adapter
from tests.test_relay_inbound import BASE_URL, LOST
from tests.test_relay_inbound import rig as rig

BOUND = 2.0
QUEUE_LIMIT = 20
GROUP_TEXT = "relay text canary"
SIGNAL_REF = "1700000000001"
OUTBOX_ID = "00000000-0000-4000-8000-000000000001"
THUMBS_UP = "\U0001F44D"


def _message(text=GROUP_TEXT):
    return RelayMessage(text=text, timestamp=1700000000001, channel_ref=SIGNAL_REF)


def _reaction(target_ref=SIGNAL_REF):
    return RelayReaction(emoji=THUMBS_UP, timestamp=1700000000002, target_ref=target_ref)


class FakeRelay:
    def __init__(self, receipts):
        self.receipts = receipts
        self.membership_changed = Mock()
        self.not_relayable = Mock()
        self.lookup_reaction = Mock(side_effect=self._lookup)

    @staticmethod
    def _lookup(reaction, **_lookup_context):
        if reaction.target_ref == SIGNAL_REF:
            return MatchedRelayReaction(reaction, OUTBOX_ID)
        return "missed"


@pytest.fixture
def wire(tmp_path):
    def build(*, relay_enabled=True, relay_worker=None):
        channel, gate, factory, core, _, tool = _wire()
        commands = core._commands = Mock(wraps=OwnerCommands())
        allowlist = AllowlistFilter(OWNER)
        allowlist.allows = Mock(wraps=allowlist.allows)
        gate.has_pending = Mock(wraps=gate.has_pending)
        gate.deliver = Mock(wraps=gate.deliver)
        gate.deliver_reaction = Mock(wraps=gate.deliver_reaction)
        core.submit = AsyncMock(wraps=core.submit)
        acknowledgement = SimpleNamespace(receipt=AsyncMock())
        audit_path = tmp_path / "audit.jsonl"
        relay = relay_worker if relay_worker is not None else FakeRelay(
            RelayReceipts(AuditLog(audit_path, clock=lambda: 1.0))
        )
        relay_options = {"relay": relay} if relay_enabled else {}
        dispatcher = Dispatcher(
            allowlist, gate, core, acknowledgement=acknowledgement, **relay_options
        )
        return SimpleNamespace(
            dispatcher=dispatcher, core=core, gate=gate, channel=channel, factory=factory,
            tool=tool, allowlist=allowlist, acknowledgement=acknowledgement, relay=relay,
            audit_path=audit_path, commands=commands,
        )

    return build


def _assert_dm_path_untouched(w):
    w.allowlist.allows.assert_not_called()
    w.core.submit.assert_not_called()
    w.gate.has_pending.assert_not_called()
    w.gate.deliver.assert_not_called()
    w.gate.deliver_reaction.assert_not_called()
    w.acknowledgement.receipt.assert_not_called()


@pytest.mark.parametrize(
    "item", [_message(), _message("yes"), _reaction()],
    ids=["plain-text", "approval-keyword", "thumbs-up"],
)
async def test_group_item_leaves_pending_approval_for_a_later_direct_yes(wire, item):
    w = wire()
    turn = asyncio.create_task(w.core.process("mutate"))
    try:
        await asyncio.wait_for(_until(w.gate.has_pending), BOUND)
        w.gate.has_pending.reset_mock()
        before = list(w.channel.sent)
        await asyncio.wait_for(w.dispatcher.on_inbound(item), BOUND)

        queued = w.dispatcher.relay_queue.get_nowait()
        if isinstance(item, RelayReaction):
            assert (queued.reaction, queued.ref) == (item, OUTBOX_ID)
        else:
            assert queued is item
        _assert_dm_path_untouched(w)
        assert w.gate.has_pending()
        assert not turn.done()
        assert w.tool.calls == []
        assert w.channel.sent == before
        assert w.core._queue.empty()

        await w.dispatcher.on_inbound(_msg("yes"))
        await asyncio.wait_for(turn, BOUND)
        assert w.tool.calls == [{"x": 1}]
        assert w.channel.sent[-1] == "did mutate"
    finally:
        await _cancel(turn)
        await w.core.aclose()


@pytest.mark.parametrize("text", ["/new", "/remember x"])
async def test_group_command_is_queued_verbatim_without_touching_the_session(wire, text):
    w = wire()
    await w.core.process("open a session")
    session = w.core._session
    try:
        assert session is not None
        before = list(w.channel.sent)
        w.commands.reset_mock()
        item = _message(text)
        await asyncio.wait_for(w.dispatcher.on_inbound(item), BOUND)
        assert w.dispatcher.relay_queue.get_nowait() is item
        _assert_dm_path_untouched(w)
        assert w.core._session is session
        w.commands.handle.assert_not_called()
        assert w.channel.sent == before
    finally:
        await w.core.aclose()


@pytest.mark.parametrize("text", ["yes", "/new"], ids=["approval-keyword", "new-command"])
async def test_group_keyword_and_command_are_published_verbatim(wire, rig, text):
    w = wire(relay_worker=rig.worker)
    rig.queue = w.dispatcher.relay_queue
    turn = asyncio.create_task(w.core.process("mutate"))
    try:
        await asyncio.wait_for(_until(w.gate.has_pending), BOUND)
        w.gate.has_pending.reset_mock()
        session = w.core._session
        assert session is not None
        before = list(w.channel.sent)

        await asyncio.wait_for(w.dispatcher.on_inbound(rig.message(text)), BOUND)
        await rig.drain()

        ((_, request),) = rig.ntfy.requests
        (body,) = rig.ntfy.published
        assert str(request.url) == f"{BASE_URL}/pam-inbox"
        envelope = json.loads(body)
        assert (envelope["kind"], envelope["text"]) == ("text", text)
        _assert_dm_path_untouched(w)
        assert w.gate.has_pending()
        assert not turn.done()
        assert w.core._session is session
        assert w.tool.calls == []
        assert w.channel.sent == before
    finally:
        await _cancel(turn)
        await w.core.aclose()


@pytest.mark.parametrize("item", [_message(), _reaction()], ids=["text", "matched-reaction"])
async def test_successful_relay_admission_is_isolated_and_content_free(wire, caplog, item):
    w = wire()
    with caplog.at_level(logging.DEBUG):
        await asyncio.wait_for(w.dispatcher.on_inbound(item), BOUND)

    queued = w.dispatcher.relay_queue.get_nowait()
    if isinstance(item, RelayReaction):
        assert (queued.reaction, queued.ref) == (item, OUTBOX_ID)
    else:
        assert queued is item
    _assert_dm_path_untouched(w)
    assert GROUP_TEXT not in caplog.text
    assert THUMBS_UP not in caplog.text


@pytest.mark.parametrize("session_open", [False, True], ids=["cold", "warm"])
async def test_relay_text_starts_no_turn_or_session(wire, monkeypatch, session_open):
    w = wire()
    model = AsyncMock(return_value="test reply")
    monkeypatch.setattr(ScriptedSession, "run_turn", model)
    if session_open:
        await w.core.process("open a session")
        model.reset_mock()
    session = w.core._session
    try:
        item = _message()
        await asyncio.wait_for(w.dispatcher.on_inbound(item), BOUND)
        assert w.dispatcher.relay_queue.get_nowait() is item
        _assert_dm_path_untouched(w)
        assert w.core._queue.empty()
        assert w.core._session is session
        assert w.factory.created == int(session_open)
        model.assert_not_called()
    finally:
        await w.core.aclose()


async def test_relay_text_is_admitted_while_owner_turn_and_core_queue_are_busy(wire, monkeypatch):
    w = wire()
    started = asyncio.Event()
    release = asyncio.Event()

    async def run_turn(_session, text):
        if text == "running":
            started.set()
            await release.wait()
        return f"reply:{text}"

    monkeypatch.setattr(ScriptedSession, "run_turn", run_turn)
    worker = asyncio.create_task(w.core.run())
    try:
        await w.dispatcher.on_inbound(_msg("running"))
        await asyncio.wait_for(started.wait(), BOUND)
        await w.dispatcher.on_inbound(_msg("waiting"))
        assert w.core._queue.qsize() == 1
        item = _message()
        await asyncio.wait_for(w.dispatcher.on_inbound(item), BOUND)
        assert w.dispatcher.relay_queue.get_nowait() is item
        assert w.core._queue.qsize() == 1
        assert w.channel.sent == []
        release.set()
        await asyncio.wait_for(w.core._queue.join(), BOUND)
        assert w.channel.sent == ["reply:running", "reply:waiting"]
    finally:
        await _cancel(worker)
        await w.core.aclose()


async def _fill(w):
    queue = w.dispatcher.relay_queue
    assert queue.maxsize == QUEUE_LIMIT
    for index in range(QUEUE_LIMIT):
        await asyncio.wait_for(w.dispatcher.on_inbound(_message(str(index))), BOUND)
    assert queue.full()
    return queue


async def test_full_relay_queue_records_loss_and_receive_loop_answers_next_dm(wire, caplog):
    w = wire()
    queue = await _fill(w)
    queue.put_nowait = Mock(wraps=queue.put_nowait)
    queue.put = AsyncMock(wraps=queue.put)
    overflow = _message("é " + GROUP_TEXT)

    async def messages():
        yield overflow
        yield _msg("still there?")
        await _until(lambda: bool(w.channel.sent))

    w.channel.messages = messages
    with caplog.at_level(logging.INFO, logger="henk.app"):
        await asyncio.wait_for(App(w.channel, w.dispatcher, w.core).run(), BOUND)

    queue.put_nowait.assert_called_once_with(overflow)
    queue.put.assert_not_called()
    assert [queue.get_nowait().text for _ in range(QUEUE_LIMIT)] == [
        str(index) for index in range(QUEUE_LIMIT)
    ]
    assert w.channel.sent == ["echo:still there?"]
    w.core.submit.assert_awaited_once_with("still there?")
    assert read_audit_records(w.audit_path) == [{
        "schema_version": 7, "record_type": "relay", "relay": "pam", "at": 1.0,
        "direction": "in", "outcome": "lost", "kind": "text",
        "byte_length": len(overflow.text.encode("utf-8")),
    }]
    assert any("lost" in record.getMessage().lower() for record in caplog.records)
    assert GROUP_TEXT not in caplog.text


async def test_in_flight_publish_counts_toward_limit_and_receive_loop_answers_dm(wire, rig):
    w = wire(relay_worker=rig.worker)
    queue = rig.queue = w.dispatcher.relay_queue
    rig.ntfy.hold = True
    overflow = rig.message("é over the limit")
    queued_texts = [f"waiting {i}" for i in range(QUEUE_LIMIT - 1)]

    async def messages():
        yield overflow
        yield _msg("still there?")
        await _until(lambda: bool(w.channel.sent))

    w.channel.messages = messages
    async with rig.running():
        async with asyncio.timeout(BOUND):
            await w.dispatcher.on_inbound(rig.message("held"))
            await rig.ntfy.started.wait()
            for text in queued_texts:
                await w.dispatcher.on_inbound(rig.message(text))
            assert queue.qsize() == QUEUE_LIMIT - 1
            assert rig.records("in") == []

            await App(w.channel, w.dispatcher, w.core).run()
            assert w.channel.sent == ["echo:still there?"]
            (loss,) = rig.records("in")
            assert (loss["outcome"], loss["kind"], loss["byte_length"]) == (
                "lost", "text", len(overflow.text.encode("utf-8")),
            )
            assert rig.channel.lines == [LOST]
            assert len(rig.ntfy.requests) == 1
            assert rig.ntfy.published == []

            # Complete only the head, leaving the next POST held and the other
            # texts still waiting when we try to use the freed slot.
            release_head = rig.ntfy.release
            rig.ntfy.release = asyncio.Event()
            release_head.set()
            await _until(lambda: len(rig.ntfy.requests) == 2)
            assert [r["outcome"] for r in rig.records("in")] == ["lost", "published"]
            await w.dispatcher.on_inbound(rig.message("admitted after publish"))
            assert queue.qsize() == QUEUE_LIMIT - 1
            rig.ntfy.release.set()
            await queue.join()

    assert [json.loads(body)["text"] for body in rig.ntfy.published] == [
        "held", *queued_texts, "admitted after publish",
    ]
    assert [r["outcome"] for r in rig.records("in")] == ["lost"] + ["published"] * (QUEUE_LIMIT + 1)
    assert rig.channel.lines == [LOST]


async def test_malformed_relay_group_item_does_not_stop_app_from_answering_dm(rig):
    malformed = group_text()
    malformed["envelope"]["dataMessage"]["groupInfo"] = []
    direct = group_text("direct question")
    del direct["envelope"]["dataMessage"]["groupInfo"]
    bridge = FakeBridge([malformed, direct], hold_open=True)
    adapter = relay_adapter(bridge)
    _, gate, _, core, _, _ = _wire()
    core._channel = adapter
    dispatcher = Dispatcher(AllowlistFilter(SIGNAL_OWNER), gate, core, relay=rig.worker)
    app = asyncio.create_task(App(adapter, dispatcher, core).run())
    try:
        await asyncio.wait_for(_until(lambda: bool(bridge.sends)), BOUND)
        assert bridge.sends == [(SIGNAL_OWNER, "echo:direct question")]
        assert dispatcher.relay_queue.empty()
        assert rig.records("in") == []
    finally:
        await _cancel(app)


async def test_membership_change_reaches_relay_immediately_with_queue_full(wire):
    w = wire()
    queue = await _fill(w)
    queue.put_nowait = Mock(wraps=queue.put_nowait)
    item = RelayMembershipChanged()
    await asyncio.wait_for(w.dispatcher.on_inbound(item), BOUND)
    w.relay.membership_changed.assert_called_once_with(item)
    queue.put_nowait.assert_not_called()
    assert queue.full()
    assert read_audit_records(w.audit_path) == []
    _assert_dm_path_untouched(w)


async def test_unrelayable_item_reaches_relay_without_using_dm_path(wire):
    w = wire()
    item = NotRelayable()
    await asyncio.wait_for(w.dispatcher.on_inbound(item), BOUND)
    w.relay.not_relayable.assert_called_once_with(item)
    _assert_dm_path_untouched(w)


async def test_reaction_lookup_precedes_admission_and_only_matches_can_be_lost(wire, caplog):
    w = wire()
    queue = w.dispatcher.relay_queue
    original_put = queue.put_nowait

    def put_after_lookup(item, *, arrived_at=None):
        w.relay.lookup_reaction.assert_called_with(
            item.reaction, arrived_at=ANY, admit=w.dispatcher.admit_relay,
        )
        original_put(item, arrived_at=arrived_at)

    match = _reaction()
    miss = _reaction("held-by-nobody")
    with caplog.at_level(logging.INFO, logger="henk.app"):
        await asyncio.wait_for(w.dispatcher.on_inbound(miss), BOUND)
        assert queue.empty()
        assert read_audit_records(w.audit_path) == []
        assert any("reaction" in record.getMessage().lower() for record in caplog.records)
        caplog.clear()

        queue.put_nowait = Mock(side_effect=put_after_lookup)
        await asyncio.wait_for(w.dispatcher.on_inbound(match), BOUND)
        queue.put_nowait.assert_called_once()
        queued = queue.get_nowait()
        assert (queued.reaction, queued.ref) == (match, OUTBOX_ID)
        queue.task_done()

        queue.put_nowait = original_put
        await _fill(w)
        queue.put_nowait = Mock(side_effect=put_after_lookup)
        await asyncio.wait_for(w.dispatcher.on_inbound(miss), BOUND)
        queue.put_nowait.assert_not_called()
        assert read_audit_records(w.audit_path) == []
        assert any("reaction" in record.getMessage().lower() for record in caplog.records)
        await asyncio.wait_for(w.dispatcher.on_inbound(match), BOUND)
        queue.put_nowait.assert_called_once()

    assert queue.full()
    assert w.relay.lookup_reaction.call_count == 4
    assert read_audit_records(w.audit_path) == [{
        "schema_version": 7, "record_type": "relay", "relay": "pam", "at": 1.0,
        "direction": "in", "outcome": "lost", "kind": "reaction", "ref": OUTBOX_ID,
    }]
    assert THUMBS_UP not in caplog.text
    _assert_dm_path_untouched(w)


@pytest.mark.parametrize(
    "item", [_message(), _reaction(), NotRelayable(), RelayMembershipChanged()],
    ids=["text", "reaction", "not-relayable", "membership"],
)
async def test_relay_item_without_collaborator_is_logged_and_dropped(wire, caplog, item):
    w = wire(relay_enabled=False)
    with caplog.at_level(logging.INFO, logger="henk.app"):
        await asyncio.wait_for(w.dispatcher.on_inbound(item), BOUND)
    _assert_dm_path_untouched(w)
    assert any("relay" in record.getMessage().lower() for record in caplog.records)
    assert GROUP_TEXT not in caplog.text
    assert THUMBS_UP not in caplog.text
    assert SIGNAL_REF not in caplog.text


# --- The queue knows how long each item has waited -------------------------
# The ten-minute hold counts from arrival at Henk. The Signal timestamp cannot
# stand in for it: a message delivered late, or a phone clock that is off, would
# be declared lost with ntfy healthy.


async def test_relay_queue_reports_how_long_each_item_waited():
    now = [0.0]
    queue = RelayQueue(maxsize=2, clock=lambda: now[0])
    first, second = _message("first"), _message("second")
    queue.put_nowait(first)
    now[0] = 3.0
    queue.put_nowait(second)
    with pytest.raises(asyncio.QueueFull):
        queue.put_nowait(_message("refused"))
    now[0] = 10.0
    assert await queue.get_waited() == (first, 10.0)
    now[0] = 11.0
    # A refused put leaves no stamp behind: the second item keeps its own.
    assert await queue.get_waited() == (second, 8.0)
    queue.task_done()
    queue.task_done()

    queue.put_nowait(first)
    now[0] = 15.0
    # A plain get drops the stamp together with the item.
    assert queue.get_nowait() is first
    queue.task_done()
    queue.put_nowait(second)
    now[0] = 16.0
    assert await queue.get_waited() == (second, 1.0)
    assert queue.empty()
    queue.task_done()


async def test_relay_queue_reclaims_taken_slots_only_on_task_done():
    queue = RelayQueue(maxsize=2)
    active, waiting, next_item = (_message(text) for text in ("active", "waiting", "next"))
    queue.put_nowait(active)
    assert queue.get_nowait() is active
    queue.put_nowait(waiting)
    with pytest.raises(asyncio.QueueFull):
        queue.put_nowait(next_item)

    queue.task_done()
    queue.put_nowait(next_item)
    assert [queue.get_nowait(), queue.get_nowait()] == [waiting, next_item]
    queue.task_done()
    queue.task_done()


async def test_relay_queue_never_reports_a_negative_wait():
    now = [100.0]
    queue = RelayQueue(maxsize=1, clock=lambda: now[0])
    item = _message()
    queue.put_nowait(item)
    now[0] = 40.0
    assert await queue.get_waited() == (item, 0.0)


async def test_dispatcher_admits_relay_items_into_the_stamped_queue(wire):
    w = wire()
    item = _message()
    await asyncio.wait_for(w.dispatcher.on_inbound(item), BOUND)
    assert isinstance(w.dispatcher.relay_queue, RelayQueue)
    queued, waited = await asyncio.wait_for(w.dispatcher.relay_queue.get_waited(), BOUND)
    assert queued is item
    assert 0 <= waited < BOUND
