"""Exercise production composition with local Signal, ntfy and SDK doubles."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from contextlib import aclosing, asynccontextmanager
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest

from henk import runtime
from henk.agent.session import EVENT_PROFILE
from henk.app import Dispatcher
from henk.channel.base import InboundMessage, InboundReaction, RelayMessage
from henk.config import Config
from henk.events.intake import EventStreamError
from henk.relay import outbound
from henk.relay.envelope import build_envelope, parse_envelope, serialize_envelope
from henk.relay.inbound import InboundRelay
from henk.relay.membership import RelayMembership
from henk.relay.outbound import OutboundRelay, OutboxSubscriber
from henk.relay.presence import RelayPresence
from tests.conftest import FakeBridge, TRIAGE_REPLY
from tests.test_approval_gate import SpyMutatingTool
from tests.test_config import _minimal_raw
from tests.test_config_relay import GROUP_ID, KEY_ENV, KEY_HEX, OWNER, _relay

ACCOUNT = "+1"
BASE = "http://vps:2586"
TOKEN = "test-ntfy-token"
KEY = bytes.fromhex(KEY_HEX)
STARTUP_ALERT = (
    "Henk did not start the Pam relay: the configured Pam group is not known to Signal "
    "on rp5. Check group_id under signal.relays."
)
STATE_ALERT = (
    "Henk did not start the Pam relay: its saved state on rp5 could not be read or "
    "written. Details are in Henk's log."
)
LOST = "One message could not be passed to Pam and is lost. Send it again later."
ALLOWLIST_LOG = "henk.channel.allowlist"
PRIVATE_ERROR = "private relay error detail"


async def eventually(predicate):
    async with asyncio.timeout(4):
        while not predicate():
            await asyncio.sleep(0.001)


def signal(text, *, group=None, timestamp=1700000000001, reaction_to=None):
    data = {"message": text, "timestamp": timestamp}
    if group is not None:
        data["groupInfo"] = {"groupId": group}
    if reaction_to is not None:
        del data["message"]
        data["reaction"] = {
            "emoji": "👍", "isRemove": False,
            "targetAuthorNumber": ACCOUNT, "targetSentTimestamp": reaction_to,
        }
    return {"envelope": {"source": OWNER, "dataMessage": data}}


class LocalSignal(FakeBridge):
    def __init__(self):
        super().__init__()
        self.frames = asyncio.Queue()
        self.intake_closed = asyncio.Event()
        self.notice_started = asyncio.Event()
        self.release_notice = asyncio.Event()
        self.release_notice.set()

    async def receive(self):
        try:
            while True:
                yield await self.frames.get()
        finally:
            self.intake_closed.set()

    async def send(self, recipient, text, **kwargs):
        if text == LOST:
            self.notice_started.set()
            await self.release_notice.wait()
        return await super().send(recipient, text, **kwargs)


class Rig:
    def __init__(self, tmp_path, monkeypatch):
        self.root = tmp_path
        self.outbox_offset = tmp_path / "pam-outbox-offset"
        self.outbox_clock = int(time.time()) + 0.125
        self.offset_at_subscribe = None
        self.bridge = LocalSignal()
        self.requests = []
        self.subscriptions = []
        self.closed_streams = []
        self.reads = []
        self.dispatch = []
        self.turns = []
        self.worker_starts = []
        self.probe_started = asyncio.Event()
        self.release_probe = asyncio.Event()
        self.release_probe.set()
        self.roster = frozenset({OWNER, ACCOUNT})
        self.production_reader = False
        self.streams = {topic: asyncio.Queue() for topic in ("pam-outbox", "henk-events")}
        self.outage = False
        self.hold_publish = False
        self.publish_started = asyncio.Event()
        self.release_publish = asyncio.Event()
        self.tool = SpyMutatingTool()
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.post))
        monkeypatch.setattr(
            runtime.httpx, "AsyncClient",
            lambda **kwargs: (
                type(self.client)(transport=self.client._transport, **kwargs)
                if kwargs else self.client
            ),
        )
        monkeypatch.setattr(runtime, "SignalCliRestBridge", lambda *a, **kw: self.bridge)
        monkeypatch.setattr(runtime, "NtfyEventStream", self.stream)
        monkeypatch.setattr(outbound, "NtfyEventStream", self.stream)
        monkeypatch.setenv(KEY_ENV, KEY_HEX)

        subscriber_init = OutboxSubscriber.__init__

        def init_subscriber(subscriber, *args, **kwargs):
            kwargs.setdefault("clock", lambda: self.outbox_clock)
            subscriber_init(subscriber, *args, **kwargs)

        monkeypatch.setattr(OutboxSubscriber, "__init__", init_subscriber)

        async def read(adapter, *args, **kwargs):
            if self.production_reader:
                return await UNVERIFIED_READ(adapter)
            self.reads.append(adapter)
            self.probe_started.set()
            await self.release_probe.wait()
            return self.roster

        monkeypatch.setattr(runtime.SignalAdapter, "read_relay_members", read)
        def create(factory):
            return self.create_session(factory)

        monkeypatch.setattr(runtime.SdkSessionFactory, "create", create)

        dispatch = Dispatcher.on_inbound

        async def observe_dispatch(dispatcher, item):
            self.dispatch.append(item)
            await dispatch(dispatcher, item)

        monkeypatch.setattr(Dispatcher, "on_inbound", observe_dispatch)
        for kind in (InboundRelay, RelayMembership, OutboxSubscriber, RelayPresence):
            self.observe_worker(monkeypatch, kind)

    def observe_worker(self, monkeypatch, kind):
        run = kind.run

        async def observe(worker, *args):
            self.worker_starts.append((worker, args))
            await run(worker, *args)

        monkeypatch.setattr(kind, "run", observe)

    def stream(self, base_url, topic, *, token, **kwargs):
        rig = self

        class Stream:
            async def subscribe(self, since):
                if topic == "pam-outbox" and rig.outbox_offset.exists():
                    rig.offset_at_subscribe = rig.outbox_offset.read_text()
                rig.subscriptions.append((base_url, topic, token, since))
                try:
                    if topic == "pam-outbox" and rig.outage:
                        raise EventStreamError("local transport offline")
                    while True:
                        yield await rig.streams[topic].get()
                finally:
                    rig.closed_streams.append(topic)

        return Stream()

    def first_outbox_position(self):
        expected = str(int(self.outbox_clock) - 300)
        assert self.offset_at_subscribe == expected
        return expected

    async def post(self, request):
        self.requests.append(request)
        if request.url.path == "/pam-inbox" and self.hold_publish:
            self.publish_started.set()
            await self.release_publish.wait()
        if self.outage:
            raise httpx.ConnectError("local transport offline")
        return httpx.Response(200)

    def create_session(self, factory):
        assert KEY_ENV not in os.environ
        rig = self

        class Session:
            async def run_turn(self, text):
                rig.turns.append((factory.profile, text))
                if factory.profile == EVENT_PROFILE:
                    return TRIAGE_REPLY
                if text.endswith("please mutate"):
                    decision = await factory.gate.authorize(rig.tool, {"x": 1})
                    if decision.permits:
                        await rig.tool.run(x=1)
                        return "did mutate"
                return "direct answer"

            async def close(self):
                pass

        return Session()

    def build(self, relays, *, other_workers=False):
        raw = _minimal_raw(OWNER)
        raw["endpoints"]["ntfy"] = {
            "base_url": BASE, "topic": "fixed-notify", "timeout_seconds": 3.5,
            "keepalive_interval_seconds": 30,
        }
        raw["audit"] = {"path": str(self.root / "audit.jsonl")}
        raw["store"] = {"path": str(self.root / "store.db")}
        raw["triage_recording"] = {"enabled": False}
        raw["events"] = {"enabled": other_workers, "debounce_seconds": 0.01}
        if other_workers:
            raw["owner"]["timezone"] = "Europe/Amsterdam"
            raw["reminders"] = {"enabled": True, "poll_interval_seconds": 0.01}
        if relays is not None:
            raw["signal"]["relays"] = relays
        config = Config.from_dict(raw, env={KEY_ENV: KEY_HEX, "NTFY_TOKEN": TOKEN})
        self.app, client = runtime.build_runtime(config)
        assert client is self.client
        assert self.requests == self.subscriptions == self.reads == []
        assert KEY_ENV not in os.environ
        return self

    @asynccontextmanager
    async def running(self):
        async with self.client:
            task = asyncio.create_task(self.app.run())
            try:
                yield task
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 4)

    def feed(self, *frames):
        for frame in frames:
            self.bridge.frames.put_nowait(frame)

    async def ready(self):
        await eventually(lambda: any(call[1] == "pam-outbox" for call in self.subscriptions))

    def outbox(self, *, kind="text", text="", ref=""):
        body = serialize_envelope(build_envelope(
            "pam-outbox", KEY, kind=kind, ts=int(time.time() * 1000), text=text, ref=ref,
        ))
        self.streams["pam-outbox"].put_nowait({
            "id": str(uuid4()), "event": "message", "topic": "pam-outbox", "message": body,
        })

    def inbox(self):
        return [
            parse_envelope("pam-inbox", KEY, req.content, now_ms=int(time.time() * 1000))
            for req in self.requests if req.url.path == "/pam-inbox"
        ]

    def relay_records(self):
        audit = self.root / "audit.jsonl"
        if not audit.exists():
            return []
        return [row for line in audit.read_text().splitlines()
                if (row := json.loads(line))["record_type"] == "relay"]

    def direct_result(self):
        return self.bridge.sends, self.bridge.receipts, self.bridge.typing, self.turns

    def worker(self, kind):
        [(worker, args)] = [(worker, args) for worker, args in self.worker_starts
                            if isinstance(worker, kind)]
        return worker, args


@pytest.fixture
def rig(tmp_path, monkeypatch):
    return Rig(tmp_path, monkeypatch)


@pytest.mark.parametrize("relays", [None, []], ids=["absent", "empty"])
async def test_unset_relay_matches_pre_change_dispatch_and_logs(rig, relays, caplog):
    rig.build(relays)
    rig.feed(
        signal("direct"),
        signal("other group", group="g1"),
        signal("placeholder group", group=GROUP_ID),
        signal("", group="g1", reaction_to=1700000000123),
        signal("", group=GROUP_ID, reaction_to=1700000000123),
    )
    async with rig.running():
        await eventually(lambda: len(rig.dispatch) == 5 and len(rig.bridge.typing) == 2)
    # The ordinary channel types, allowlist calls and warnings from before relay activation.
    assert [(type(m), m.sender, m.is_group) for m in rig.dispatch] == [
        (InboundMessage, OWNER, False),
        (InboundMessage, OWNER, True),
        (InboundMessage, OWNER, True),
        (InboundReaction, OWNER, True),
        (InboundReaction, OWNER, True),
    ]
    assert [r.getMessage() for r in caplog.records if r.name == ALLOWLIST_LOG] == [
        f"dropped group message from sender={OWNER}",
        f"dropped group message from sender={OWNER}",
        f"dropped group reaction from sender={OWNER}",
        f"dropped group reaction from sender={OWNER}",
    ]
    assert rig.bridge.sends == [(OWNER, "direct answer")]
    assert rig.bridge.receipts == [(OWNER, 1700000000001)]
    assert len(rig.turns) == 1
    assert rig.app._dispatcher._relay is None
    assert rig.worker_starts == rig.reads == rig.requests == rig.subscriptions == []
    assert rig.relay_records() == []


@pytest.mark.parametrize("verified_reader", [True, False], ids=["slow-unknown-group", "unverified"])
async def test_unknown_or_unverified_group_keeps_relay_off(
    rig, caplog, verified_reader,
):
    if verified_reader:
        rig.roster = None
        rig.release_probe.clear()
    else:
        rig.production_reader = True
    rig.build([_relay()])
    async with rig.running():
        if verified_reader:
            await asyncio.wait_for(rig.probe_started.wait(), 4)
        rig.feed(signal("direct"))
        await eventually(lambda: rig.bridge.sends)
        assert rig.bridge.sends == [(OWNER, "direct answer")]
        if verified_reader:
            assert rig.requests == []
            assert rig.worker_starts == rig.subscriptions == []
            assert rig.app._adapter._relay is None
            rig.release_probe.set()
        await eventually(lambda: rig.requests)
        rig.feed(
            signal("group stays off", group=GROUP_ID),
            signal("direct", timestamp=1700000000002),
        )
        await eventually(lambda: rig.bridge.sends == [(OWNER, "direct answer")] * 2)
        assert [(type(item), item.text, item.is_group) for item in rig.dispatch] == [
            (InboundMessage, "direct", False),
            (InboundMessage, "direct", False),
        ]
    [alert] = rig.requests
    assert (str(alert.url), alert.content.decode(), alert.headers["authorization"]) == (
        BASE + "/fixed-notify", STARTUP_ALERT, f"Bearer {TOKEN}",
    )
    assert rig.bridge.sends == [(OWNER, "direct answer")] * 2
    assert rig.app._dispatcher._relay is None
    assert rig.worker_starts == rig.subscriptions == rig.relay_records() == []
    assert all(STARTUP_ALERT not in record.getMessage() for record in caplog.records)


UNVERIFIED_READ = runtime.SignalAdapter.read_relay_members


def notices(rig):
    """Every ntfy request so far, as (url, body, authorization)."""
    return [
        (str(req.url), req.content.decode(), req.headers.get("authorization"))
        for req in rig.requests
    ]


STATE_NOTICE = (BASE + "/fixed-notify", STATE_ALERT, f"Bearer {TOKEN}")


@pytest.mark.parametrize("edited", [False, True], ids=["data-message", "edit-message"])
async def test_startup_group_update_revokes_snapshot_before_relay_sends(rig, monkeypatch, edited):
    rig.release_probe.clear()
    second_read_started = asyncio.Event()
    release_second_read = asyncio.Event()
    memberships = []
    invalidations = []
    startup = RelayMembership.startup
    invalidate = RelayMembership.invalidate

    async def observe_startup(membership):
        memberships.append(membership)
        return await startup(membership)

    def observe_invalidation(membership):
        invalidations.append(membership)
        invalidate(membership)

    async def read_members(adapter, settings):
        rig.reads.append(adapter)
        snapshot = rig.roster
        if len(rig.reads) == 1:
            rig.probe_started.set()
            await rig.release_probe.wait()
        else:
            second_read_started.set()
            await release_second_read.wait()
        return snapshot

    monkeypatch.setattr(RelayMembership, "startup", observe_startup)
    monkeypatch.setattr(RelayMembership, "invalidate", observe_invalidation)
    monkeypatch.setattr(runtime.SignalAdapter, "read_relay_members", read_members)
    rig.build([_relay()])
    update = signal(None, group=GROUP_ID)
    env = update["envelope"]
    data = env["dataMessage"]
    del data["message"]
    data["groupInfo"]["type"] = "UPDATE"
    if edited:
        env["editMessage"] = {"dataMessage": env.pop("dataMessage")}

    receive = rig.bridge.receive
    invalidated_on_receive = []

    async def observe_receive():
        async with aclosing(receive()) as stream:
            async for frame in stream:
                yield frame
                if frame is update:
                    invalidated_on_receive.append(invalidations[:])

    monkeypatch.setattr(rig.bridge, "receive", observe_receive)

    async with rig.running():
        await asyncio.wait_for(rig.probe_started.wait(), 4)
        [membership] = memberships
        rig.roster = frozenset({ACCOUNT})
        rig.feed(update, signal("direct"))
        await eventually(lambda: rig.bridge.sends == [(OWNER, "direct answer")])
        assert not membership.can_send()
        assert rig.requests == rig.subscriptions == []

        rig.outbox(text="reply awaiting roster verification")
        rig.release_probe.set()
        await eventually(lambda: second_read_started.is_set() or membership.startup_passed)
        assert not membership.can_send(), "the outdated roster authorized a group send"
        assert second_read_started.is_set()
        assert invalidations == [membership]
        assert invalidated_on_receive == [[membership]]
        assert len(rig.reads) == 2
        assert rig.app._adapter._relay is None
        assert all(call["recipient"] == OWNER for call in rig.bridge.send_attempts)

        release_second_read.set()
        await rig.ready()
        await eventually(lambda: rig.relay_records() and rig.requests)
        assert membership.startup_passed and membership.paused
        assert not membership.can_send()

    [alert] = rig.requests
    assert str(alert.url) == BASE + "/fixed-notify"
    assert alert.content.decode() == (
        "Henk paused the Pam relay: the Pam group has members that are not configured, or is "
        "missing one. It resumes by itself when the members match the configuration."
    )
    assert len(rig.reads) == 2
    assert [row["outcome"] for row in rig.relay_records()] == ["paused"]
    assert all(call["recipient"] == OWNER for call in rig.bridge.send_attempts)


@pytest.mark.parametrize("kind", ["other-group-update", "relay-text", "relay-reaction"])
async def test_startup_ignores_group_traffic_except_configured_update(
    rig, monkeypatch, caplog, kind,
):
    caplog.set_level(logging.DEBUG)
    rig.release_probe.clear()
    rig.build([_relay()])
    gate = rig.app._dispatcher._gate
    for name in ("has_pending", "deliver", "deliver_reaction"):
        monkeypatch.setattr(gate, name, Mock(wraps=getattr(gate, name)))
    invalidate = Mock()
    monkeypatch.setattr(RelayMembership, "invalidate", invalidate)
    canary = "startup-relay-canary"
    if kind == "other-group-update":
        frame = signal(None, group="g1")
        data = frame["envelope"]["dataMessage"]
        del data["message"]
        data["groupInfo"]["type"] = "UPDATE"
    elif kind == "relay-text":
        frame = signal(canary, group=GROUP_ID)
    else:
        frame = signal("", group=GROUP_ID, reaction_to=1700000000123)
        frame["envelope"]["dataMessage"]["reaction"]["emoji"] = canary

    async with rig.running():
        await asyncio.wait_for(rig.probe_started.wait(), 4)
        # A following DM marks that the receive loop processed the group frame.
        rig.feed(frame, signal("direct", timestamp=1700000000002))
        await eventually(lambda: rig.bridge.receipts == [(OWNER, 1700000000002)])
        await eventually(lambda: rig.bridge.sends == [(OWNER, "direct answer")])
        assert all(isinstance(item, (InboundMessage, InboundReaction)) for item in rig.dispatch)
        assert rig.app._dispatcher.relay_queue.empty()
        assert rig.app._dispatcher._relay is None
        assert rig.requests == rig.subscriptions == rig.relay_records() == []
        assert len(rig.turns) == 1 and rig.turns[0][1].endswith("direct")
        await eventually(lambda: len(rig.bridge.typing) == 2)
        assert sorted(rig.bridge.ack_attempts) == [
            ("receipt", OWNER), ("start", OWNER), ("stop", OWNER),
        ]
        gate.has_pending.assert_called_once_with()
        gate.deliver.assert_not_called()
        gate.deliver_reaction.assert_not_called()
        invalidate.assert_not_called()
        assert canary not in caplog.text
        assert all(canary not in repr(record.args) for record in caplog.records)

        rig.release_probe.set()
        await rig.ready()
        membership = rig.app._adapter._relay_membership
        assert membership.can_send()
        assert len(rig.reads) == 1
        invalidate.assert_not_called()
        assert rig.inbox() == rig.relay_records() == []


async def test_success_activates_one_pipeline_with_restored_refs_and_shared_presence(
    rig, monkeypatch,
):
    settings = _relay(
        ack_timeout_seconds=17, silence_minutes=8, guard_max_envelopes=3,
        guard_window_minutes=19,
    )
    restored_id = str(uuid4())
    sent_timestamp = int(time.time() * 1000) - 1000
    seen_path = rig.root / "pam-relay-seen.json"
    seen_path.write_text(json.dumps({
        restored_id: {
            "closed_at": time.time(), "outcome": "sent", "sent_refs": {"1": str(sent_timestamp)},
        },
    }))
    ordered = []
    init = OutboundRelay.__init__

    def load_state(sender, client, adapter, *args, **kwargs):
        assert adapter._relay is None
        assert rig.app._dispatcher._relay is None
        init(sender, client, adapter, *args, **kwargs)
        ordered.append(sender)

    monkeypatch.setattr(OutboundRelay, "__init__", load_state)
    rig.build([settings])
    async with rig.running():
        await rig.ready()
        first_timestamp = int(time.time() * 1000)
        rig.feed(
            signal("first for Pam", group=GROUP_ID, timestamp=first_timestamp),
            signal("", group=GROUP_ID, timestamp=first_timestamp + 1, reaction_to=sent_timestamp),
        )
        await eventually(lambda: len(rig.inbox()) == 2)
        first, reaction = rig.inbox()
        assert (first.kind, first.text, first.ts) == ("text", "first for Pam", first_timestamp)
        assert (reaction.kind, reaction.text, reaction.ref) == ("reaction", "👍", restored_id)
        assert rig.turns == rig.bridge.typing == rig.bridge.receipts == []
        rig.outbox(kind="ack", ref=first.id)
        await eventually(lambda: rig.bridge.receipts == [(OWNER, first_timestamp)])
        rig.outbox(text="Pam reply")
        await eventually(lambda: (GROUP_ID, "Pam reply") in rig.bridge.sends)
        await eventually(lambda: len(rig.inbox()) == 3)
        assert rig.inbox()[2].kind == "ack"
        rig.feed(signal("direct"))
        await eventually(lambda: (OWNER, "direct answer") in rig.bridge.sends)

        inbound, (queue,) = rig.worker(InboundRelay)
        subscriber, () = rig.worker(OutboxSubscriber)
        presence, () = rig.worker(RelayPresence)
        membership, () = rig.worker(RelayMembership)
        assert queue is rig.app._dispatcher.relay_queue
        assert rig.app._dispatcher._relay is not None
        assert inbound._channel is subscriber._sender._channel is presence._channel is rig.app._adapter
        assert ordered == [subscriber._sender]
        assert rig.reads == [rig.app._adapter]
        assert rig.app._core._channel is rig.app._adapter
        assert inbound._presence is presence
        assert subscriber._on_ack == presence.on_ack
        assert subscriber._on_text == presence.on_text
        assert presence.last_life is not None
        assert inbound._membership is subscriber._sender._membership is presence._membership is membership
        assert (presence._ack_timeout, presence._silence_seconds) == (17, 8 * 60)
        assert (subscriber._sender._guard._max_envelopes,
                subscriber._sender._guard._window_seconds) == (3, 19 * 60)
        assert inbound._timeout == subscriber._sender._timeout == 3.5
        assert subscriber._stream._liveness_deadline == 135
    assert rig.subscriptions == [(BASE, "pam-outbox", TOKEN, rig.first_outbox_position())]
    assert all(str(req.url) == BASE + "/pam-inbox" for req in rig.requests)
    assert all(req.headers["authorization"] == f"Bearer {TOKEN}" for req in rig.requests)
    assert rig.closed_streams == ["pam-outbox"]


@pytest.mark.parametrize("mode", ["ntfy-down", "guard-tripped"])
async def test_direct_dm_and_ack_match_disabled_mode(rig, monkeypatch, mode):
    rig.build([_relay(guard_max_envelopes=1)])
    rig.outage = mode == "ntfy-down"
    async with rig.running():
        await rig.ready()
        if mode == "guard-tripped":
            rig.outbox(text="first")
            await eventually(lambda: len(rig.inbox()) == 1)
            rig.outbox(text="guard must hold this")
            await eventually(lambda: any(req.url.path == "/fixed-notify" for req in rig.requests))
            assert rig.bridge.sends == [(GROUP_ID, "first")]
        rig.feed(signal("direct"))
        await eventually(lambda: len(rig.bridge.typing) == 2)
    sends, receipts, typing, turns = rig.direct_result()
    enabled = [send for send in sends if send[0] == OWNER], receipts, typing, turns

    monkeypatch.undo()
    disabled = Rig(rig.root / "disabled", monkeypatch).build([])
    async with disabled.running():
        disabled.feed(signal("direct"))
        await eventually(lambda: len(disabled.bridge.typing) == 2)
    assert enabled == disabled.direct_result()
    assert enabled[0] == [(OWNER, "direct answer")]
    assert enabled[1] == [(OWNER, 1700000000001)]


@pytest.mark.parametrize("failed", [False, True], ids=["blocked-publish", "worker-error"])
async def test_relay_worker_does_not_stop_approval_event_intake_or_reminders(
    rig, monkeypatch, caplog, failed,
):
    if failed:
        async def fail_publish(self, item, waited):
            rig.publish_started.set()
            raise RuntimeError(PRIVATE_ERROR)

        monkeypatch.setattr(InboundRelay, "_publish_item", fail_publish)
    else:
        rig.hold_publish = True
    rig.build([_relay()], other_workers=True)
    async with rig.running():
        await rig.ready()
        rig.feed(signal("for Pam", group=GROUP_ID))
        await asyncio.wait_for(rig.publish_started.wait(), 4)
        rig.feed(signal("please mutate"))
        await eventually(lambda: rig.app._dispatcher._gate.has_pending())
        rig.feed(signal("yes", timestamp=1700000000002))
        await eventually(lambda: (OWNER, "did mutate") in rig.bridge.sends)
        assert rig.tool.calls == [{"x": 1}]
        assert rig.bridge.receipts == [(OWNER, 1700000000001), (OWNER, 1700000000002)]

        schedule = rig.app._scheduler._reminders
        reminder = schedule.schedule("test reminder", due_at=time.time(), due_tz="Europe/Amsterdam")
        rig.streams["henk-events"].put_nowait({
            "id": "event-1", "event": "message", "topic": "henk-events",
            "title": "Test event", "message": "An event to triage",
        })
        await eventually(lambda: (OWNER, TRIAGE_REPLY) in rig.bridge.sends)
        await eventually(lambda: schedule.status_of(reminder.id) == "delivered")
        assert any("test reminder" in text for recipient, text in rig.bridge.sends if recipient == OWNER)
        assert any(profile == EVENT_PROFILE and "Test event" in text for profile, text in rig.turns)
        assert (BASE, "henk-events", TOKEN, None) in rig.subscriptions
        assert not rig.release_publish.is_set()
        if failed:
            await eventually(lambda: "RuntimeError" in caplog.text)
            assert PRIVATE_ERROR not in caplog.text
            assert all(record.exc_info is None for record in caplog.records
                       if "RuntimeError" in record.getMessage())


@pytest.mark.parametrize("error", [
    outbound.SeenStateError, outbound.OutboxCheckpointError, outbound.OutboundReceiptError,
])
async def test_outbox_terminal_error_is_reaped_and_retried_with_backoff(
    rig, monkeypatch, caplog, error,
):
    starts = []
    real_run = OutboxSubscriber.run

    async def fail_once(self):
        starts.append(time.monotonic())
        if len(starts) == 1:
            raise error(PRIVATE_ERROR)
        await real_run(self)

    monkeypatch.setattr(OutboxSubscriber, "run", fail_once)
    rig.build([_relay()])
    async with rig.running():
        await eventually(lambda: starts)
        rig.feed(signal("direct"))
        await eventually(lambda: (OWNER, "direct answer") in rig.bridge.sends)
        await rig.ready()
        rig.outbox(text="Pam reply after restart")
        await eventually(lambda: (GROUP_ID, "Pam reply after restart") in rig.bridge.sends)
    assert len(starts) == 2 and starts[1] - starts[0] >= 0.01
    assert error.__name__ in caplog.text
    assert PRIVATE_ERROR not in caplog.text
    assert all(record.exc_info is None for record in caplog.records
               if error.__name__ in record.getMessage())


async def test_shutdown_closes_live_intake_then_drains_even_without_inbound_run(
    rig, monkeypatch,
):
    worker_stopped = asyncio.Event()
    dispatch_waiting = asyncio.Event()

    async def never_started(self, queue):
        try:
            await asyncio.Future()
        finally:
            assert rig.bridge.intake_closed.is_set()
            worker_stopped.set()

    dispatch = Dispatcher.on_inbound

    async def suspend_dispatch(self, item):
        await dispatch(self, item)
        if isinstance(item, RelayMessage):
            dispatch_waiting.set()
            await asyncio.Future()

    monkeypatch.setattr(InboundRelay, "run", never_started)
    monkeypatch.setattr(Dispatcher, "on_inbound", suspend_dispatch)
    rig.build([_relay()])
    rig.bridge.release_notice.clear()
    async with rig.client:
        task = asyncio.create_task(rig.app.run())
        try:
            await rig.ready()
            rig.feed(signal("queued and lost", group=GROUP_ID))
            await asyncio.wait_for(dispatch_waiting.wait(), 4)
            task.cancel()
            await asyncio.wait_for(rig.bridge.notice_started.wait(), 4)
            assert rig.bridge.intake_closed.is_set()
            assert worker_stopped.is_set()
            assert not task.done()
            assert not rig.client.is_closed
        finally:
            rig.bridge.release_notice.set()
            if not task.cancelling():
                task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 4)
    assert rig.client.is_closed
    assert rig.closed_streams == ["pam-outbox"]
    assert rig.bridge.sends == [(GROUP_ID, LOST)]
    assert rig.app._dispatcher.relay_queue.empty()
    await asyncio.wait_for(rig.app._dispatcher.relay_queue.join(), 1)
    assert [row["outcome"] for row in rig.relay_records()] == ["lost", "sent"]


class ReplayBroker:
    def __init__(self, rig, monkeypatch):
        self.rig = rig
        self.cache = []
        self.connecting = asyncio.Event()
        self.release_connect = asyncio.Event()
        self.connected = False
        self.requested_frames = []
        self.offsets_at_post = []
        self.live = asyncio.Queue()
        monkeypatch.setattr(runtime, "NtfyEventStream", lambda *args, **kwargs: self)
        rig.client._transport.handler = self.post

    async def post(self, request):
        if request.url.path == "/pam-inbox":
            path = self.rig.outbox_offset
            self.offsets_at_post.append(path.read_text() if path.exists() else None)
        return await self.rig.post(request)

    def publish(self, ident, published_at, *, kind="text", text="", ref=""):
        body = serialize_envelope(build_envelope(
            "pam-outbox", KEY, kind=kind, ts=int(published_at * 1000), text=text, ref=ref,
        ))
        frame = {"id": ident, "event": "message", "topic": "pam-outbox", "message": body}
        self.cache.append((published_at, frame))
        if self.connected:
            self.live.put_nowait(frame)

    async def subscribe(self, since):
        self.rig.subscriptions.append((BASE, "pam-outbox", TOKEN, since))
        self.connecting.set()
        await self.release_connect.wait()
        self.connected = True
        replay = []
        if since is not None:
            if since.isdecimal():
                replay = [frame for published_at, frame in self.cache
                          if published_at >= int(since)]
            else:
                index = next(i for i, (_, frame) in enumerate(self.cache) if frame["id"] == since)
                replay = [frame for _, frame in self.cache[index + 1:]]
        for frame in replay:
            self.requested_frames.append(frame["id"])
            yield frame
        while True:
            yield await self.live.get()


async def test_first_start_replays_ack_and_reply_published_before_connect(rig, monkeypatch):
    broker = ReplayBroker(rig, monkeypatch)
    rig.build([_relay()])
    async with rig.running():
        await asyncio.wait_for(broker.connecting.wait(), 4)
        timestamp = int(rig.outbox_clock * 1000)
        rig.feed(signal("for Pam before connect", group=GROUP_ID, timestamp=timestamp))
        await eventually(lambda: len(rig.inbox()) == 1)
        presence, () = rig.worker(RelayPresence)
        await eventually(lambda: presence.held_count == 1)
        now = presence._clock()
        presence._advance(now + presence._ack_timeout)
        assert presence.in_period

        assert not broker.connected
        broker.publish("pam-ack", rig.outbox_clock, kind="ack", ref=rig.inbox()[0].id)
        broker.publish("pam-reply", rig.outbox_clock, text="reply before connect")
        broker.release_connect.set()

        await eventually(lambda: rig.bridge.receipts == [(OWNER, timestamp)])
        await eventually(lambda: len(rig.inbox()) == 2)
        assert rig.inbox()[1].kind == "ack"
        assert broker.requested_frames == ["pam-ack", "pam-reply"]
        assert presence.held_count == presence.unanswered == 0
        presence._advance(now + presence._silence_seconds + 1)
        assert not presence.in_period
        assert rig.bridge.sends == [(GROUP_ID, "reply before connect")]


async def test_first_start_position_is_on_disk_before_first_inbox_post(rig, monkeypatch):
    broker = ReplayBroker(rig, monkeypatch)
    assert not rig.outbox_offset.exists()
    rig.build([_relay()])
    async with rig.running():
        await asyncio.wait_for(broker.connecting.wait(), 4)
        rig.feed(signal("for Pam", group=GROUP_ID, timestamp=int(rig.outbox_clock * 1000)))
        await eventually(lambda: len(rig.inbox()) == 1)
        expected = str(int(rig.outbox_clock) - 300)
        assert broker.offsets_at_post == [expected]
        assert rig.outbox_offset.read_text() == expected
        assert rig.subscriptions == [(BASE, "pam-outbox", TOKEN, expected)]


async def test_relay_resumes_existing_position_without_requesting_older_frames(rig, monkeypatch):
    broker = ReplayBroker(rig, monkeypatch)
    position = str(int(rig.outbox_clock) - 1)
    rig.outbox_offset.write_text(position)
    broker.publish("older", int(position) - 1, text="before saved position")
    broker.publish("retained", int(position), text="at saved position")
    rig.build([_relay()])
    async with rig.running():
        await asyncio.wait_for(broker.connecting.wait(), 4)
        rig.feed(signal("for Pam", group=GROUP_ID, timestamp=int(rig.outbox_clock * 1000)))
        await eventually(lambda: len(rig.inbox()) == 1)
        assert rig.outbox_offset.read_text() == position
        assert broker.offsets_at_post == [position]
        assert rig.subscriptions == [(BASE, "pam-outbox", TOKEN, position)]
        broker.release_connect.set()
        await eventually(lambda: len(rig.inbox()) == 2)
        assert broker.requested_frames == ["retained"]
        assert rig.bridge.sends == [(GROUP_ID, "at saved position")]


async def test_unwritable_outbox_checkpoint_keeps_relay_off_and_dm_working(
    rig, monkeypatch, caplog,
):
    write = Path.write_text

    def deny_checkpoint(path, *args, **kwargs):
        if path.parent == rig.root and path.name in ("pam-outbox-offset", "pam-outbox-offset.tmp"):
            raise PermissionError("local checkpoint write denied")
        return write(path, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", deny_checkpoint)
    rig.build([_relay()])
    async with rig.running():
        await eventually(lambda: rig.subscriptions or "OutboxCheckpointError" in caplog.text)
        rig.feed(signal("for Pam", group=GROUP_ID), signal("direct", timestamp=1700000000002))
        await eventually(lambda: (OWNER, "direct answer") in rig.bridge.sends)
        assert not any(isinstance(item, RelayMessage) for item in rig.dispatch)
        assert rig.app._adapter._relay is None
        assert rig.app._dispatcher._relay is None
        assert rig.subscriptions == rig.inbox() == []
        assert notices(rig) == [STATE_NOTICE]
        assert "Pam relay stopped (OutboxCheckpointError)" in caplog.text
        assert not rig.outbox_offset.exists()


async def test_outbox_recovers_after_1100_failed_connections(rig, monkeypatch):
    delays = []
    workers = []
    release_broker = asyncio.Event()
    init = OutboxSubscriber.__init__
    supervise = runtime._supervise_relay

    async def record_sleep(delay):
        delays.append(delay)

    def init_with_sleep(subscriber, *args, **kwargs):
        init(subscriber, *args, sleep=record_sleep, **kwargs)

    async def track_worker(run, **kwargs):
        workers.append(asyncio.current_task())
        await supervise(run, **kwargs)

    class RecoveringBroker:
        async def subscribe(self, since):
            rig.subscriptions.append((BASE, "pam-outbox", TOKEN, since))
            if len(rig.subscriptions) <= 1100:
                raise EventStreamError("local broker offline")
            await release_broker.wait()
            while True:
                yield await rig.streams["pam-outbox"].get()

    monkeypatch.setattr(OutboxSubscriber, "__init__", init_with_sleep)
    monkeypatch.setattr(runtime, "_supervise_relay", track_worker)
    monkeypatch.setattr(runtime, "NtfyEventStream", lambda *args, **kwargs: RecoveringBroker())
    rig.build([_relay()])
    async with rig.running():
        await eventually(lambda: len(rig.subscriptions) == 1101 or any(t.done() for t in workers))
        assert delays == [1.0, 2.0, 4.0, 8.0, 16.0] + [30.0] * 1095
        assert rig.subscriptions == [
            (BASE, "pam-outbox", TOKEN, str(int(rig.outbox_clock) - 300)),
        ] * 1101
        timestamp = int(rig.outbox_clock * 1000)
        rig.feed(signal("for Pam after outage", group=GROUP_ID, timestamp=timestamp))
        await eventually(lambda: len(rig.inbox()) == 1)
        rig.outbox(kind="ack", ref=rig.inbox()[0].id)
        rig.outbox(text="reply after outage")
        release_broker.set()

        await eventually(lambda: len(rig.inbox()) == 2)
        assert rig.inbox()[1].kind == "ack"
        assert rig.bridge.receipts == [(OWNER, timestamp)]
        assert rig.bridge.sends == [(GROUP_ID, "reply after outage")]
        assert len(workers) == 4 and all(not task.done() for task in workers)


@pytest.mark.parametrize("cancel_during_delay", [False, True], ids=["restart", "cancel"])
async def test_outbox_unexpected_failure_is_retried_with_redacted_logs(
    rig, monkeypatch, caplog, cancel_during_delay,
):
    class UnexpectedOutboxError(Exception):
        pass

    fail = asyncio.Event()
    release_delay = asyncio.Event()
    delay_started = asyncio.Event()
    delay_cancelled = asyncio.Event()
    attempts = []
    delays = []
    subscriber_task = None
    run = OutboxSubscriber.run
    sleep = asyncio.sleep

    async def track_subscriber(subscriber):
        nonlocal subscriber_task
        subscriber_task = asyncio.current_task()
        attempts.append(subscriber_task)
        await run(subscriber)

    async def hold_retry(delay):
        if asyncio.current_task() is not subscriber_task:
            await sleep(delay)
            return
        delays.append(delay)
        delay_started.set()
        try:
            await release_delay.wait()
        except asyncio.CancelledError:
            delay_cancelled.set()
            raise

    class ReplayAfterFailure:
        async def subscribe(self, since):
            rig.subscriptions.append((BASE, "pam-outbox", TOKEN, since))
            if len(rig.subscriptions) == 1:
                self.frame = await rig.streams["pam-outbox"].get()
                yield self.frame
                await fail.wait()
                raise UnexpectedOutboxError(PRIVATE_ERROR)
            yield self.frame
            while True:
                yield await rig.streams["pam-outbox"].get()

    broker = ReplayAfterFailure()
    monkeypatch.setattr(runtime, "NtfyEventStream", lambda *args, **kwargs: broker)
    monkeypatch.setattr(OutboxSubscriber, "run", track_subscriber)
    monkeypatch.setattr(asyncio, "sleep", hold_retry)
    rig.build([_relay()])
    async with rig.running():
        await rig.ready()
        rig.outbox(text="first reply")
        await eventually(lambda: hasattr(broker, "frame") and
                         rig.outbox_offset.read_text() == broker.frame["id"])
        fail.set()
        await eventually(lambda: delay_started.is_set() or subscriber_task.done())
        assert delays == [1.0]
        [failure] = [record for record in caplog.records
                     if "UnexpectedOutboxError" in record.getMessage()]
        assert failure.getMessage() == "Pam relay worker failed (UnexpectedOutboxError)"
        assert failure.exc_info is None and PRIVATE_ERROR not in caplog.text
        rig.feed(signal("direct during retry"))
        await eventually(lambda: (OWNER, "direct answer") in rig.bridge.sends)
        assert len(attempts) == 1

        if not cancel_during_delay:
            rig.outbox(text="next reply")
            release_delay.set()
            await eventually(lambda: len(rig.inbox()) == 3)  # first, replay, next
            assert [text for recipient, text in rig.bridge.sends if recipient == GROUP_ID] == [
                "first reply", "next reply",
            ]
            assert rig.subscriptions == [
                (BASE, "pam-outbox", TOKEN, str(int(rig.outbox_clock) - 300)),
                (BASE, "pam-outbox", TOKEN, broker.frame["id"]),
            ]

    assert len(attempts) == (1 if cancel_during_delay else 2)
    assert delay_cancelled.is_set() == cancel_during_delay


@pytest.mark.parametrize("phase", ["pending", "failed"])
@pytest.mark.parametrize(
    "shape", ["text", "reaction", "edit", "sync", "timestamp", "sender", "conflict"],
)
async def test_inactive_relay_group_frames_never_enter_ordinary_conversion(
    rig, monkeypatch, caplog, phase, shape,
):
    caplog.set_level(logging.DEBUG)
    rig.roster = None
    if phase == "pending":
        rig.release_probe.clear()
    ordinary = runtime.SignalAdapter._convert_inbound
    calls = []

    def observe_conversion(adapter, env):
        calls.append(env)
        return ordinary(adapter, env)

    monkeypatch.setattr(runtime.SignalAdapter, "_convert_inbound", observe_conversion)
    rig.build([_relay()])

    text = "probe-text-canary"
    emoji = "probe-emoji-canary"
    sender = "probe-sender-canary"
    timestamp = 1700000012345
    frame = signal(text, group=GROUP_ID, timestamp=timestamp)
    env = frame["envelope"]
    env["source"] = sender
    data = env["dataMessage"]
    if shape == "reaction":
        reaction = signal("", group=GROUP_ID, timestamp=timestamp, reaction_to=timestamp)
        env["dataMessage"] = reaction["envelope"]["dataMessage"]
        env["dataMessage"]["reaction"]["emoji"] = emoji
    elif shape == "edit":
        env["editMessage"] = {"dataMessage": env.pop("dataMessage")}
    elif shape == "sync":
        env["syncMessage"] = {"sentMessage": env.pop("dataMessage")}
    elif shape == "timestamp":
        data["timestamp"] = "not-a-number"
    elif shape == "sender":
        env["source"] = {"malformed": sender}
    elif shape == "conflict":
        env["editMessage"] = {"dataMessage": env.pop("dataMessage")}
        env["dataMessage"] = {"message": "conflicting-direct-canary", "timestamp": timestamp}
    direct = signal("direct", timestamp=1700000000002)

    async with rig.running() as task:
        await asyncio.wait_for(rig.probe_started.wait(), 4)
        if phase == "failed":
            await eventually(lambda: len(rig.requests) == 1)
            assert rig.requests[0].url.path == "/fixed-notify"
            await eventually(lambda: not rig.app._relay._membership._alert_tasks)
        rig.requests.clear()
        caplog.clear()
        rig.feed(frame, direct)
        await eventually(lambda: task.done() or rig.bridge.sends)
        assert not task.done()
        assert rig.bridge.sends == [(OWNER, "direct answer")]
        assert calls == [direct["envelope"]]
        (item,) = rig.dispatch
        assert type(item) is InboundMessage
        assert (item.sender, item.text, item.is_group) == (OWNER, "direct", False)
        assert rig.requests == rig.subscriptions == rig.relay_records() == []
        assert rig.app._dispatcher.relay_queue.empty()

        adapter_records = [r for r in caplog.records if r.name == "henk.channel.signal"]
        expected = (
            ["dropped malformed Signal envelope"]
            if shape in {"timestamp", "sender", "conflict"} else []
        )
        assert [r.getMessage() for r in adapter_records] == expected
        for canary in (text, emoji, sender, str(timestamp), "not-a-number", "conflicting-direct-canary"):
            assert canary not in caplog.text
            assert canary not in repr(rig.dispatch)
            assert all(canary not in repr(record.args) for record in caplog.records)
        assert all(record.exc_info is None for record in adapter_records)


async def test_probe_preserves_other_group_and_direct_conversion_then_relays(rig):
    rig.release_probe.clear()
    rig.build([_relay()])
    async with rig.running():
        await asyncio.wait_for(rig.probe_started.wait(), 4)
        rig.feed(signal("other group", group="g1"), signal("direct", timestamp=1700000000002))
        await eventually(lambda: rig.bridge.sends == [(OWNER, "direct answer")])
        assert [(type(item), item.text, item.is_group) for item in rig.dispatch] == [
            (InboundMessage, "other group", True),
            (InboundMessage, "direct", False),
        ]
        rig.release_probe.set()
        await rig.ready()
        rig.feed(signal("relay now", group=GROUP_ID, timestamp=int(rig.outbox_clock * 1000)))
        await eventually(lambda: len(rig.inbox()) == 1)
        assert type(rig.dispatch[-1]) is RelayMessage
        assert rig.inbox()[0].text == "relay now"


@pytest.mark.parametrize("group", [None, "g1"])
def test_probe_preserves_other_frames_conversion_errors(rig, group):
    rig.build([_relay()])
    with pytest.raises(ValueError, match="not-a-number"):
        rig.app._adapter._convert(signal("ordinary", group=group, timestamp="not-a-number"))


async def test_first_outbox_position_replays_broker_clock_skew(rig, monkeypatch):
    broker = ReplayBroker(rig, monkeypatch)
    start_second = int(rig.outbox_clock)
    rig.build([_relay()])
    async with rig.running():
        await asyncio.wait_for(broker.connecting.wait(), 4)
        assert rig.app._adapter._relay is not None
        assert not broker.connected
        for seconds in (301, 299, 1):
            ident = f"reply-{seconds}"
            # Pam's signed timestamp is fresh. The broker's publication time
            # uses its own clock and only determines which frames are requested.
            broker.publish(ident, rig.outbox_clock, text=ident)
            _, frame = broker.cache[-1]
            broker.cache[-1] = (start_second - seconds, frame)
        position = str(start_second - 300)
        assert rig.outbox_offset.read_text() == position
        assert rig.subscriptions == [(BASE, "pam-outbox", TOKEN, position)]
        broker.release_connect.set()
        await eventually(lambda: rig.outbox_offset.read_text() == "reply-1")
        assert broker.requested_frames == ["reply-299", "reply-1"]
        assert rig.bridge.sends == [(GROUP_ID, "reply-299"), (GROUP_ID, "reply-1")]


async def test_seed_syncs_file_then_replaces_then_syncs_directory(rig, monkeypatch):
    steps = []
    fsync = os.fsync
    replace = os.replace
    temp = rig.outbox_offset.with_suffix(".tmp")

    def observe_sync(fd):
        path = Path(os.readlink(f"/proc/self/fd/{fd}"))
        if path in {temp, rig.root}:
            steps.append(("sync", path))
        fsync(fd)

    def observe_replace(source, dest):
        if dest == rig.outbox_offset:
            steps.append(("replace", source, dest))
        replace(source, dest)

    async def observe_post(request):
        if request.url.path == "/pam-inbox":
            steps.append(("post",))
        return await rig.post(request)

    rig.client._transport.handler = observe_post
    monkeypatch.setattr(os, "fsync", observe_sync)
    monkeypatch.setattr(os, "replace", observe_replace)
    rig.build([_relay()])
    async with rig.running():
        await rig.ready()
        rig.feed(signal("for Pam", group=GROUP_ID, timestamp=int(rig.outbox_clock * 1000)))
        await eventually(lambda: len(rig.inbox()) == 1)
        assert steps == [
            ("sync", temp),
            ("replace", temp, rig.outbox_offset),
            ("sync", rig.root),
            ("post",),
        ]


@pytest.mark.parametrize("target", ["file", "directory"])
async def test_seed_sync_failure_keeps_relay_off_and_dm_working(rig, monkeypatch, caplog, target):
    fsync = os.fsync
    denied = rig.outbox_offset.with_suffix(".tmp") if target == "file" else rig.root
    denied_syncs = []

    def fail_sync(fd):
        path = Path(os.readlink(f"/proc/self/fd/{fd}"))
        if path == denied:
            denied_syncs.append(path)
            raise OSError("checkpoint sync refused")
        fsync(fd)

    monkeypatch.setattr(os, "fsync", fail_sync)
    rig.build([_relay()])
    async with rig.running():
        await eventually(lambda: rig.subscriptions or "OutboxCheckpointError" in caplog.text)
        rig.feed(signal("for Pam", group=GROUP_ID), signal("direct", timestamp=1700000000002))
        await eventually(lambda: (OWNER, "direct answer") in rig.bridge.sends)
        assert denied_syncs == [denied]
        assert "Pam relay stopped (OutboxCheckpointError)" in caplog.text
        assert rig.app._adapter._relay is None
        assert rig.app._dispatcher._relay is None
        assert rig.subscriptions == []
        assert notices(rig) == [STATE_NOTICE]
        assert [type(item) for item in rig.dispatch] == [InboundMessage]


def test_ordinary_checkpoint_write_does_not_sync(tmp_path, monkeypatch):
    checkpoint = runtime.OffsetCheckpoint(tmp_path / "ordinary-offset")
    fsync = Mock(side_effect=AssertionError("ordinary checkpoint must not fsync"))
    monkeypatch.setattr(os, "fsync", fsync)
    assert checkpoint.write("latest-event")
    assert checkpoint.read() == "latest-event"
    fsync.assert_not_called()


async def test_existing_outbox_id_requests_only_following_frames(rig, monkeypatch):
    broker = ReplayBroker(rig, monkeypatch)
    rig.outbox_offset.write_text("checkpointed")
    for ident in ("older", "checkpointed", "next", "last"):
        broker.publish(ident, rig.outbox_clock, text=ident)
    rig.build([_relay()])
    async with rig.running():
        await asyncio.wait_for(broker.connecting.wait(), 4)
        assert rig.outbox_offset.read_text() == "checkpointed"
        assert rig.subscriptions == [(BASE, "pam-outbox", TOKEN, "checkpointed")]
        broker.release_connect.set()
        await eventually(lambda: rig.outbox_offset.read_text() == "last")
        assert broker.requested_frames == ["next", "last"]
        assert rig.bridge.sends == [(GROUP_ID, "next"), (GROUP_ID, "last")]


def _deny_directory_sync(monkeypatch, directory):
    fsync = os.fsync
    denied = []

    def fail_sync(fd):
        path = Path(os.readlink(f"/proc/self/fd/{fd}"))
        if path == directory:
            denied.append(path)
            raise OSError("checkpoint sync refused")
        fsync(fd)

    monkeypatch.setattr(os, "fsync", fail_sync)
    return denied


async def test_unconfirmed_existing_outbox_position_keeps_relay_off_and_dm_working(
    rig, monkeypatch, caplog,
):
    position = str(int(rig.outbox_clock) - 1)
    rig.outbox_offset.write_text(position)
    denied = _deny_directory_sync(monkeypatch, rig.root)
    rig.build([_relay()])
    async with rig.running():
        await eventually(lambda: rig.subscriptions or "OutboxCheckpointError" in caplog.text)
        rig.feed(signal("for Pam", group=GROUP_ID), signal("direct", timestamp=1700000000002))
        await eventually(lambda: (OWNER, "direct answer") in rig.bridge.sends)
        assert denied == [rig.root]
        assert "Pam relay stopped (OutboxCheckpointError)" in caplog.text
        assert [r.getMessage() for r in caplog.records if r.name == "henk.events.checkpoint"] == [
            f"checkpoint sync failed for {rig.outbox_offset}",
        ]
        assert rig.app._adapter._relay is None
        assert rig.app._dispatcher._relay is None
        assert rig.subscriptions == rig.inbox() == []
        assert notices(rig) == [STATE_NOTICE]
        assert [type(item) for item in rig.dispatch] == [InboundMessage]
        assert rig.bridge.sends == [(OWNER, "direct answer")]
    assert rig.outbox_offset.read_text() == position


async def test_existing_outbox_position_is_confirmed_before_first_inbox_post(rig, monkeypatch):
    broker = ReplayBroker(rig, monkeypatch)
    position = str(int(rig.outbox_clock) - 1)
    rig.outbox_offset.write_text(position)
    broker.publish("retained", int(position), text="at saved position")
    steps = []
    writing = []
    fsync = os.fsync
    write = runtime.OffsetCheckpoint.write
    broker_post = rig.client._transport.handler

    def observe_sync(fd):
        steps.append(("sync", Path(os.readlink(f"/proc/self/fd/{fd}")), bool(writing)))
        fsync(fd)

    def observe_write(checkpoint, offset):
        steps.append(("write", offset))
        writing.append(offset)
        try:
            return write(checkpoint, offset)
        finally:
            writing.pop()

    async def observe_post(request):
        if request.url.path == "/pam-inbox":
            steps.append(("post",))
        return await broker_post(request)

    rig.client._transport.handler = observe_post
    monkeypatch.setattr(os, "fsync", observe_sync)
    monkeypatch.setattr(runtime.OffsetCheckpoint, "write", observe_write)
    rig.build([_relay()])
    async with rig.running():
        await asyncio.wait_for(broker.connecting.wait(), 4)
        rig.feed(signal("for Pam", group=GROUP_ID, timestamp=int(rig.outbox_clock * 1000)))
        await eventually(lambda: len(rig.inbox()) == 1)
        assert steps == [("sync", rig.root, False), ("post",)]
        assert broker.offsets_at_post == [position]
        assert rig.outbox_offset.read_text() == position
        assert rig.subscriptions == [(BASE, "pam-outbox", TOKEN, position)]

        broker.release_connect.set()
        await eventually(lambda: rig.outbox_offset.read_text() == "retained")
        assert broker.requested_frames == ["retained"]
        assert rig.bridge.sends == [(GROUP_ID, "at saved position")]
    # A later ordinary checkpoint write syncs nothing.
    assert ("write", "retained") in steps
    assert not [step for step in steps if step[0] == "sync" and step[2]]


@pytest.mark.parametrize(
    "saved",
    [
        pytest.param("{not json", id="not-json"),
        pytest.param('["a list"]', id="wrong-shape"),
        pytest.param('{"not-a-uuid": {}}', id="unknown-entry"),
    ],
)
async def test_unreadable_seen_state_keeps_relay_off_with_one_fixed_alert(rig, caplog, saved):
    seen_path = rig.root / "pam-relay-seen.json"
    seen_path.write_text(saved)
    rig.build([_relay()])
    with caplog.at_level(logging.DEBUG):
        async with rig.running():
            await eventually(lambda: "Pam relay stopped" in caplog.text)
            rig.feed(signal("for Pam", group=GROUP_ID), signal("direct", timestamp=1700000000002))
            await eventually(lambda: (OWNER, "direct answer") in rig.bridge.sends)
            assert "Pam relay stopped (SeenStateError)" in caplog.text
            assert rig.app._adapter._relay is None
            assert rig.app._dispatcher._relay is None
            assert rig.worker_starts == rig.subscriptions == rig.inbox() == []
            assert [type(item) for item in rig.dispatch] == [InboundMessage]
        # One alert for the whole run, and it is the fixed line: no path, no content.
        assert notices(rig) == [STATE_NOTICE]
    assert seen_path.read_text() == saved
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert STATE_ALERT not in logged
    assert saved not in logged and str(seen_path) not in logged


async def test_a_failed_start_alert_that_ntfy_refuses_is_one_text_free_log_line(rig, caplog):
    (rig.root / "pam-relay-seen.json").write_text("{not json")
    rig.outage = True
    rig.build([_relay()])
    async with rig.running():
        await eventually(lambda: "Pam relay stopped" in caplog.text)
        rig.feed(signal("direct"))
        await eventually(lambda: (OWNER, "direct answer") in rig.bridge.sends)
        assert rig.app._adapter._relay is None
        assert rig.subscriptions == []
    # Tried once, not retried, and the relay still ends the way it did before.
    assert notices(rig) == [STATE_NOTICE]
    assert "Pam relay stopped (SeenStateError)" in caplog.text
    failed = [r.getMessage() for r in caplog.records if "alert failed" in r.getMessage()]
    assert failed == ["Pam relay start alert failed"]
    assert "local transport offline" not in caplog.text


async def test_a_start_that_succeeds_sends_no_state_alert(rig):
    rig.build([_relay()])
    async with rig.running():
        await rig.ready()
        assert rig.app._adapter._relay is not None
    assert STATE_ALERT not in [body for _url, body, _auth in notices(rig)]


async def test_a_start_that_fails_for_another_reason_does_not_blame_the_saved_state(
    rig, monkeypatch, caplog,
):
    def refuse(*_args, **_kwargs):
        raise RuntimeError(PRIVATE_ERROR)

    monkeypatch.setattr(OutboundRelay, "__init__", refuse)
    rig.build([_relay()])
    async with rig.running():
        await eventually(lambda: "Pam relay stopped (RuntimeError)" in caplog.text)
        assert rig.app._adapter._relay is None
    assert notices(rig) == []
    assert PRIVATE_ERROR not in caplog.text


async def test_restart_after_failed_seed_directory_sync_keeps_relay_off(
    tmp_path, monkeypatch, caplog,
):
    first = Rig(tmp_path, monkeypatch)
    denied = _deny_directory_sync(monkeypatch, first.root)
    first.build([_relay()])
    async with first.running():
        await eventually(lambda: first.subscriptions or "OutboxCheckpointError" in caplog.text)
        first.feed(signal("direct"))
        await eventually(lambda: (OWNER, "direct answer") in first.bridge.sends)
        assert denied == [first.root]
        assert first.app._adapter._relay is None
        assert first.subscriptions == []
        assert notices(first) == [STATE_NOTICE]
    # The rename happened before the refused directory sync: the cursor is visible.
    position = first.outbox_offset.read_text()
    assert position == str(int(first.outbox_clock) - 300)

    monkeypatch.undo()
    caplog.clear()
    second = Rig(tmp_path, monkeypatch)
    denied = _deny_directory_sync(monkeypatch, second.root)
    second.build([_relay()])
    async with second.running():
        await eventually(lambda: second.subscriptions or "OutboxCheckpointError" in caplog.text)
        second.feed(signal("for Pam", group=GROUP_ID), signal("direct", timestamp=1700000000002))
        await eventually(lambda: (OWNER, "direct answer") in second.bridge.sends)
        assert denied == [second.root]
        assert "Pam relay stopped (OutboxCheckpointError)" in caplog.text
        assert second.app._adapter._relay is None
        assert second.app._dispatcher._relay is None
        assert second.subscriptions == second.inbox() == []
        assert notices(second) == [STATE_NOTICE]
        assert [type(item) for item in second.dispatch] == [InboundMessage]
    assert second.outbox_offset.read_text() == position


@pytest.mark.parametrize("phase", ["pending", "failed"])
async def test_inactive_relay_group_list_reaction_gets_the_fixed_warning(
    rig, caplog, phase,
):
    caplog.set_level(logging.DEBUG)
    rig.roster = None
    if phase == "pending":
        rig.release_probe.clear()
    rig.build([_relay()])

    canary = "list-reaction-canary"
    frame = signal(None, group=GROUP_ID, timestamp=1700000012345)
    data = frame["envelope"]["dataMessage"]
    del data["message"]
    data["reaction"] = [canary]
    direct = signal("direct", timestamp=1700000000002)

    async with rig.running() as task:
        await asyncio.wait_for(rig.probe_started.wait(), 4)
        if phase == "failed":
            await eventually(lambda: len(rig.requests) == 1)
            assert rig.requests[0].url.path == "/fixed-notify"
            await eventually(lambda: not rig.app._relay._membership._alert_tasks)
        rig.requests.clear()
        caplog.clear()
        rig.feed(frame, direct)
        await eventually(lambda: task.done() or rig.bridge.sends)
        assert not task.done()
        assert rig.bridge.sends == [(OWNER, "direct answer")]
        (item,) = rig.dispatch
        assert type(item) is InboundMessage
        assert (item.sender, item.text, item.is_group) == (OWNER, "direct", False)
        assert rig.requests == rig.subscriptions == rig.relay_records() == []
        assert rig.app._dispatcher.relay_queue.empty()

        adapter_records = [r for r in caplog.records if r.name == "henk.channel.signal"]
        assert [r.getMessage() for r in adapter_records] == ["dropped malformed Signal envelope"]
        assert all(record.exc_info is None for record in adapter_records)
        assert canary not in caplog.text
        assert canary not in repr(rig.dispatch)
        assert all(canary not in repr(record.args) for record in caplog.records)
