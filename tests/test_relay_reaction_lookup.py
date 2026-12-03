"""Match group reactions to the parts Henk sent before bounded admission."""

import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from henk.app import Dispatcher, RelayQueue
from henk.channel.base import NotRelayable, RelayReaction, SendOutcome
from tests.test_relay_inbound import rig as inbound
from tests.test_relay_outbound import rig as outbound

REF = "opaque-sent-reference"
EMOJI = "👍🏽"
LONG_EMOJI = "👍" * 16 + "!"
LIMIT = 20
BOUND = 2


@pytest.fixture
def wire(outbound, inbound):
    def build():
        sender = outbound.sender
        relay = SimpleNamespace(
            lookup_reaction=lambda *args, **kwargs: sender.lookup_reaction(*args, **kwargs),
            receipts=inbound.worker.receipts,
            membership_changed=Mock(),
            not_relayable=inbound.worker.not_relayable,
        )
        owner = SimpleNamespace(
            allowlist=Mock(), gate=Mock(), core=Mock(submit=AsyncMock()),
            ack=Mock(receipt=AsyncMock()),
        )
        dispatcher = Dispatcher(
            owner.allowlist, owner.gate, owner.core, acknowledgement=owner.ack,
            relay=relay,
        )
        dispatcher.relay_queue = inbound.queue = RelayQueue(
            maxsize=LIMIT, clock=outbound.clock.monotonic,
        )
        return dispatcher, owner

    return build


@pytest.fixture
def route(wire):
    return wire()


def reaction(ref=REF, *, emoji=EMOJI, ts=1):
    return RelayReaction(emoji=emoji, timestamp=ts, target_ref=ref)


def assert_isolated(owner, caplog):
    assert owner.allowlist.mock_calls == []
    assert owner.gate.mock_calls == []
    assert owner.core.mock_calls == []
    assert owner.ack.mock_calls == []
    assert EMOJI not in caplog.text
    assert LONG_EMOJI not in caplog.text


def drops(caplog):
    return [
        record for record in caplog.records
        if "dropped" in record.getMessage() and "reaction" in record.getMessage()
    ]


def assert_no_loss(inbound):
    assert inbound.records("in") == []
    assert inbound.records("notice") == []
    assert inbound.channel.lines == []


def assert_match(queue, item, ident):
    queued = queue.get_nowait()
    assert (queued.reaction, queued.ref) == (item, ident)
    queue.task_done()


@asynccontextmanager
async def sending(outbound, monkeypatch, *, result=(SendOutcome.DELIVERED, REF)):
    entered, release = asyncio.Event(), asyncio.Event()

    async def send(text, *, check_first_send):
        if check_first_send is not None:
            check_first_send()
        entered.set()
        await release.wait()
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(outbound.channel, "send_relay", send)
    reply = outbound.envelope()
    task = asyncio.create_task(outbound.sender.accept("frame", reply))
    try:
        await asyncio.wait_for(entered.wait(), BOUND)
        yield reply, task, release
    finally:
        if not task.done():
            task.cancel()
        with suppress(asyncio.CancelledError):
            await task


@pytest.mark.parametrize("partial", [False, True], ids=["complete", "partial"])
@pytest.mark.parametrize("restart", [False, True], ids=["live", "reopened"])
async def test_all_returned_part_refs_name_the_reply(outbound, wire, partial, restart):
    first = outbound.envelope("first", part=(1, 3))
    parts = [first, *(outbound.envelope(str(i), part=(i, 3), earlier=first) for i in (2, 3))]
    refs = ["opaque-first", "opaque-second", "opaque-third"]
    for part, ref in zip(parts, refs, strict=True):
        outbound.channel.results[part.text] = SendOutcome.DELIVERED, ref
    if partial:
        outbound.channel.results[parts[1].text] = SendOutcome.PARTIAL, refs[1]
        outbound.channel.results[parts[2].text] = SendOutcome.FAILED, None

    for index, part in enumerate(parts):
        results = await outbound.sender.accept(f"part-{index}", part)
    (result,) = results
    assert result.outcome == ("partial" if partial else "sent")
    assert result.ack_published is not partial

    if restart:
        outbound.restart()
    dispatcher, _ = wire()
    for ref in refs[:2] if partial else refs:
        item = reaction(ref)
        await dispatcher.on_inbound(item)
        assert_match(dispatcher.relay_queue, item, first.id)
    assert dispatcher.relay_queue.empty()


async def test_ref_is_available_at_the_first_write_and_while_ack_is_held(
    outbound, route, monkeypatch, caplog,
):
    dispatcher, owner = route
    ack_started, release_ack = asyncio.Event(), asyncio.Event()
    client_post = outbound.client.post

    async def blocked_post(*args, **kwargs):
        ack_started.set()
        await release_ack.wait()
        return await client_post(*args, **kwargs)

    monkeypatch.setattr(outbound.client, "post", blocked_post)
    write_seen = outbound.sender._write_seen
    at_write = reaction(ts=2)
    during_ack = reaction(ts=3)
    before_write = []

    def first_write(state):
        assert not outbound.seen_path.exists()
        assert not ack_started.is_set()
        dispatcher._dispatch_relay(at_write)
        item = dispatcher.relay_queue.get_nowait()
        before_write.append(item)
        dispatcher.relay_queue.task_done()
        write_seen(state)

    monkeypatch.setattr(outbound.sender, "_write_seen", first_write)
    outbound.channel.results["reply"] = SendOutcome.DELIVERED, REF
    reply = outbound.envelope("reply")
    task = asyncio.create_task(outbound.sender.accept("frame", reply))
    try:
        await asyncio.wait_for(ack_started.wait(), BOUND)
        assert [(item.reaction, item.ref) for item in before_write] == [(at_write, reply.id)]
        assert not task.done()
        await dispatcher.on_inbound(during_ack)
        assert_match(dispatcher.relay_queue, during_ack, reply.id)
    finally:
        release_ack.set()
        (result,) = await asyncio.wait_for(task, BOUND)
    assert result.ack_published
    assert_isolated(owner, caplog)


@pytest.mark.parametrize("bad_emoji", [False, True], ids=["no-sent-ref", "65-byte-emoji"])
async def test_unusable_reaction_has_no_admission_receipt_or_notice(
    outbound, inbound, route, caplog, bad_emoji,
):
    dispatcher, owner = route
    reply = outbound.envelope()
    outbound.channel.results[reply.text] = SendOutcome.DELIVERED, REF if bad_emoji else None
    await outbound.sender.accept("frame", reply)
    queue = dispatcher.relay_queue
    queue.put_nowait = Mock(wraps=queue.put_nowait)

    assert len(LONG_EMOJI.encode("utf-8")) == 65
    await dispatcher.on_inbound(reaction(emoji=LONG_EMOJI if bad_emoji else EMOJI))

    queue.put_nowait.assert_not_called()
    assert_no_loss(inbound)
    assert_isolated(owner, caplog)


@pytest.mark.parametrize("restart", [False, True], ids=["live", "reopened"])
async def test_expiry_counts_from_each_parts_send_age(outbound, inbound, wire, restart, monkeypatch):
    first = outbound.envelope("first", part=(1, 2))
    second = outbound.envelope("second", part=(2, 2), earlier=first)
    send = outbound.channel.send_relay

    async def separate_part_times(text, **kwargs):
        if text == second.text:
            outbound.clock.elapsed += 73 * 3600
        return await send(text, **kwargs)

    monkeypatch.setattr(outbound.channel, "send_relay", separate_part_times)
    outbound.channel.results = {
        first.text: (SendOutcome.DELIVERED, REF),
        second.text: (SendOutcome.DELIVERED, "just-sent"),
    }
    assert await outbound.sender.accept("first", first) == ()
    await outbound.sender.accept("second", second)
    if restart:
        outbound.restart()
    dispatcher, _ = wire()
    queue = dispatcher.relay_queue
    queue.put_nowait = Mock(wraps=queue.put_nowait)

    await dispatcher.on_inbound(reaction())
    queue.put_nowait.assert_not_called()
    assert_no_loss(inbound)
    current = reaction("just-sent")
    await dispatcher.on_inbound(current)
    assert_match(queue, current, first.id)


async def test_held_reaction_admitted_on_return_with_its_original_arrival(
    outbound, inbound, route, monkeypatch, caplog,
):
    dispatcher, owner = route
    queue = dispatcher.relay_queue
    queue.put_nowait = Mock(wraps=queue.put_nowait)
    caplog.set_level(logging.DEBUG)
    write_seen = outbound.sender._write_seen
    wait_at_write = []

    def check_before_write(state):
        assert not outbound.seen_path.exists()
        assert outbound.requests == []
        wait_at_write.append(queue.qsize())
        write_seen(state)

    monkeypatch.setattr(outbound.sender, "_write_seen", check_before_write)
    async with sending(outbound, monkeypatch) as (reply, task, release):
        outbound.clock.elapsed = 1
        item = reaction()
        await dispatcher.on_inbound(item)
        queue.put_nowait.assert_not_called()
        assert drops(caplog) == []
        assert_no_loss(inbound)
        outbound.clock.elapsed = 3
        release.set()
        await asyncio.wait_for(task, BOUND)

    assert wait_at_write == [1]
    queue.put_nowait.assert_called_once()
    queued, waited = await asyncio.wait_for(queue.get_waited(), BOUND)
    assert (queued.reaction, queued.ref, waited) == (item, reply.id, 2)
    queue.task_done()
    assert drops(caplog) == []
    assert_no_loss(inbound)
    assert_isolated(owner, caplog)


@pytest.mark.parametrize("settlement", ["no-send", "unmatched", "failure", "cancelled"])
async def test_misses_never_try_full_queue_and_held_misses_settle_once(
    outbound, inbound, route, monkeypatch, caplog, settlement,
):
    dispatcher, owner = route
    queue = dispatcher.relay_queue
    for _ in range(LIMIT):
        queue.put_nowait(inbound.message())
    assert queue.full()
    queue.put_nowait = Mock(wraps=queue.put_nowait)
    caplog.set_level(logging.DEBUG)
    target = reaction("unknown")

    if settlement == "no-send":
        await dispatcher.on_inbound(target)
    else:
        result = RuntimeError("simulated send failure") if settlement == "failure" else (
            SendOutcome.DELIVERED, REF
        )
        async with sending(outbound, monkeypatch, result=result) as (_, task, release):
            await dispatcher.on_inbound(target)
            assert drops(caplog) == []
            if settlement == "cancelled":
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                release.set()
                await asyncio.wait_for(task, BOUND)

    assert len(drops(caplog)) == 1
    queue.put_nowait.assert_not_called()
    assert_no_loss(inbound)
    async with sending(
        outbound, monkeypatch, result=(SendOutcome.DELIVERED, target.target_ref),
    ) as (_, task, release):
        release.set()
        await asyncio.wait_for(task, BOUND)
    assert len(drops(caplog)) == 1
    queue.put_nowait.assert_not_called()
    assert_no_loss(inbound)
    assert_isolated(owner, caplog)


@pytest.mark.parametrize("target", [0, 1], ids=["oldest-evicted", "second-retained"])
async def test_unknown_target_hold_drops_oldest_at_twenty(
    outbound, inbound, route, monkeypatch, caplog, target,
):
    dispatcher, owner = route
    queue = dispatcher.relay_queue
    queue.put_nowait = Mock(wraps=queue.put_nowait)
    items = [reaction(f"candidate-{i}", ts=i + 1) for i in range(LIMIT + 1)]
    async with sending(
        outbound, monkeypatch, result=(SendOutcome.DELIVERED, items[target].target_ref),
    ) as (reply, task, release):
        for item in items:
            await dispatcher.on_inbound(item)
        queue.put_nowait.assert_not_called()
        assert_no_loss(inbound)
        release.set()
        await asyncio.wait_for(task, BOUND)

    if target == 0:
        queue.put_nowait.assert_not_called()
    else:
        queue.put_nowait.assert_called_once()
        assert_match(queue, items[target], reply.id)
    assert_no_loss(inbound)
    assert_isolated(owner, caplog)


async def test_invalid_emoji_does_not_take_a_hold_slot(outbound, inbound, route, monkeypatch):
    dispatcher, _ = route
    queue = dispatcher.relay_queue
    valid = reaction(emoji="👍" * 16)
    async with sending(outbound, monkeypatch) as (reply, task, release):
        await dispatcher.on_inbound(valid)
        for index in range(LIMIT - 1):
            await dispatcher.on_inbound(reaction(f"other-{index}"))
        await dispatcher.on_inbound(reaction(emoji=LONG_EMOJI))
        assert queue.empty()
        release.set()
        await asyncio.wait_for(task, BOUND)

    assert_match(queue, valid, reply.id)
    assert queue.empty()
    assert_no_loss(inbound)


async def test_held_match_attempts_same_admission_when_active_item_keeps_queue_full(
    outbound, inbound, route, monkeypatch, caplog,
):
    dispatcher, owner = route
    queue = dispatcher.relay_queue
    inbound.ntfy.hold = True
    caplog.set_level(logging.DEBUG)

    async with inbound.running(), asyncio.timeout(BOUND):
        await dispatcher.on_inbound(inbound.message("active"))
        await inbound.ntfy.started.wait()
        for _ in range(LIMIT - 1):
            await dispatcher.on_inbound(inbound.message("waiting"))
        assert queue.qsize() == LIMIT - 1 and queue.full()
        queue.put_nowait = Mock(wraps=queue.put_nowait)
        async with sending(outbound, monkeypatch) as (reply, task, release):
            await dispatcher.on_inbound(reaction())
            queue.put_nowait.assert_not_called()
            assert_no_loss(inbound)
            release.set()
            await task

        queue.put_nowait.assert_called_once()
        (loss,) = inbound.records("in")
        assert (loss["outcome"], loss["kind"], loss["ref"]) == ("lost", "reaction", reply.id)
        assert queue.qsize() == LIMIT - 1
        assert len(inbound.channel.lines) == 1
        (notice,) = inbound.records("notice")
        assert (notice["line"], notice["outcome"]) == ("lost", "sent")
        assert any("lost" in record.getMessage() for record in caplog.records)
        assert_isolated(owner, caplog)
        inbound.ntfy.release.set()
        await queue.join()


async def test_fixed_line_send_does_not_open_hold_or_add_a_reference(
    inbound, route, monkeypatch, caplog,
):
    dispatcher, owner = route
    started, release = asyncio.Event(), asyncio.Event()
    caplog.set_level(logging.DEBUG)

    async def send_fixed_line(_text):
        started.set()
        await release.wait()
        return SendOutcome.DELIVERED, REF

    monkeypatch.setattr(inbound.channel, "send_relay", send_fixed_line)
    queue = dispatcher.relay_queue
    queue.put_nowait = Mock(wraps=queue.put_nowait)
    async with inbound.running(), asyncio.timeout(BOUND):
        await dispatcher.on_inbound(NotRelayable())
        await started.wait()
        try:
            await dispatcher.on_inbound(reaction())
            assert len(drops(caplog)) == 1
        finally:
            release.set()

    await dispatcher.on_inbound(reaction())
    assert len(drops(caplog)) == 2
    queue.put_nowait.assert_not_called()
    assert [record["outcome"] for record in inbound.records("in")] == ["not_relayed"]
    assert_isolated(owner, caplog)


@pytest.mark.parametrize("restart", [False, True], ids=["live", "reopened"])
async def test_reaction_window_starts_before_the_delayed_bridge_response(
    outbound, inbound, wire, monkeypatch, restart,
):
    send_started = outbound.clock.elapsed
    async with sending(outbound, monkeypatch) as (reply, task, release):
        outbound.clock.elapsed = send_started + 5
        release.set()
        (result,) = await asyncio.wait_for(task, BOUND)
    assert result.outcome == "sent"
    if restart:
        outbound.restart()
    dispatcher, _ = wire()
    queue = dispatcher.relay_queue
    queue.put_nowait = Mock(wraps=queue.put_nowait)

    item = reaction()
    outbound.clock.elapsed = send_started + 72 * 3600 - 1
    await dispatcher.on_inbound(item)
    assert_match(queue, item, reply.id)
    queue.put_nowait.reset_mock()

    outbound.clock.elapsed = send_started + 72 * 3600 + 1
    await dispatcher.on_inbound(item)
    queue.put_nowait.assert_not_called()
    assert_no_loss(inbound)


async def test_held_admission_error_preserves_delivery_and_settles_the_next_reaction(
    outbound, inbound, route, monkeypatch, caplog,
):
    dispatcher, _ = route
    admit = dispatcher.admit_relay
    first, second = reaction(ts=1), reaction(ts=2)

    async with sending(outbound, monkeypatch) as (reply, task, release):
        def admit_after_send(match, arrived_at):
            if match.reaction == first:
                raise RuntimeError(f"{first.emoji} {first.target_ref} {reply.text} {reply.id}")
            admit(match, arrived_at)

        monkeypatch.setattr(dispatcher, "admit_relay", admit_after_send)
        await dispatcher.on_inbound(first)
        await dispatcher.on_inbound(second)
        assert dispatcher.relay_queue.empty()
        release.set()
        (result,) = await asyncio.wait_for(task, BOUND)

    assert (result.outcome, result.ack_published, result.receipt_written) == ("sent", True, True)
    assert outbound.seen()[reply.id] == {
        "outcome": "sent", "closed_at": outbound.clock.time(), "sent_refs": {"1": REF},
    }
    (ack,) = outbound.acks
    assert (ack.kind, ack.ref) == ("ack", reply.id)
    (receipt,) = outbound.audit()
    assert (receipt["outcome"], receipt["parts_sent"], receipt["ack_published"]) == ("sent", 1, True)
    assert len(outbound.guard._sent_at) == 1
    assert_match(dispatcher.relay_queue, second, reply.id)
    assert dispatcher.relay_queue.empty()
    assert_no_loss(inbound)
    (record,) = [r for r in caplog.records if r.name == "henk.relay.outbound"]
    assert "RuntimeError" in record.getMessage()
    assert record.exc_info is None
    for private in (first.emoji, first.target_ref, reply.text, reply.id):
        assert private not in caplog.text


async def test_reaction_and_its_wrappers_hide_the_emoji_and_target_reference(
    outbound, route, monkeypatch,
):
    dispatcher, _ = route
    queue = dispatcher.relay_queue
    item = reaction()
    async with sending(outbound, monkeypatch) as (reply, task, release):
        await dispatcher.on_inbound(item)
        (held,) = outbound.sender._held_reactions
        release.set()
        await asyncio.wait_for(task, BOUND)
    matched = queue.get_nowait()
    queue.task_done()
    assert (matched.reaction, matched.ref) == (item, reply.id)

    for value in (item, matched, held):
        for rendered in (repr(value), str(value)):
            assert item.emoji not in rendered
            assert item.target_ref not in rendered


async def test_reaction_window_starts_at_bridge_attempt_after_send_lock_wait(
    outbound, inbound, route, monkeypatch,
):
    dispatcher, _ = route
    queue = dispatcher.relay_queue
    admit = Mock(wraps=dispatcher.admit_relay)
    monkeypatch.setattr(dispatcher, "admit_relay", admit)

    async def send_after_lock_wait(_text, *, check_first_send):
        outbound.clock.elapsed += 30
        check_first_send()
        outbound.clock.elapsed += 5
        return SendOutcome.DELIVERED, REF

    monkeypatch.setattr(outbound.channel, "send_relay", send_after_lock_wait)
    reply = outbound.envelope()
    send_started = outbound.clock.elapsed
    (result,) = await outbound.sender.accept("frame", reply)
    assert result.outcome == "sent"

    outbound.clock.elapsed = send_started + 72 * 3600 + 10
    item = reaction(ts=outbound.clock.now_ms())
    await dispatcher.on_inbound(item)
    assert_match(queue, item, reply.id)
    admit.assert_called_once()
    admit.reset_mock()

    outbound.clock.elapsed = send_started + 30 + 72 * 3600 + 1
    await dispatcher.on_inbound(reaction(ts=outbound.clock.now_ms()))
    admit.assert_not_called()
    assert queue.empty()
    assert_no_loss(inbound)
