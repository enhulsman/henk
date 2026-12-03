"""Exercise relay isolation at the running app's transport and storage boundaries."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import time
import traceback
from contextlib import aclosing, asynccontextmanager
from copy import deepcopy
from dataclasses import fields
from inspect import signature
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest

from henk import __main__, runtime
from henk.agent.turns import OwnerTurn
from henk.audit import AuditLog
from henk.channel.base import RelayMessage, RelayReaction
from henk.channel.signal import SignalBridgeError
from henk.config import Config
from henk.relay.envelope import build_envelope, parse_envelope, serialize_envelope
from tests.test_config import _minimal_raw
from tests.test_config_relay import GROUP_ID, KEY_ENV, KEY_HEX, OWNER, _relay
from tests.test_relay_wiring import ACCOUNT, TOKEN, eventually, signal

BROKER = "http://vps:2586"
BRIDGE = "http://signal-stub.invalid"
NOTIFY = "fixed-notify"
KEY = bytes.fromhex(KEY_HEX)
#: The group as the bridge is addressed in a send: its own form of ``GROUP_ID``.
GROUP_SEND_ID = "group." + base64.b64encode(GROUP_ID.encode()).decode()
INBOUND = "canary-7f3a"
OUTBOUND = "canary-9c1e"
EMOJI = "🪼"
SENT_REF = "1732468013579"
DIRECT = "ordinary owner message"
DIRECT_REPLY = "ordinary owner answer"
DISCARD_ALERTS = {
    "bad MAC": "Henk discarded a Pam relay message: the two keys differ or a message was altered.",
    "clock": (
        "Henk discarded a Pam relay message: it was dated in the future or too old; "
        "check the clocks on rp5 and the workstation."
    ),
    "malformed": "Henk discarded a Pam relay message: it was not in the relay format.",
}


class OutboxStream(httpx.AsyncByteStream):
    def __init__(self, frames):
        self.frames = frames

    async def __aiter__(self):
        while True:
            yield json.dumps(await self.frames.get()).encode() + b"\n"


class WebSocketPeer(asyncio.Transport):
    """In-memory link to a server protocol, with a real client handshake and frames."""

    def __init__(self, client, server, ready):
        self.client = client
        self.server = server
        self.ready = ready
        self.loop = asyncio.get_running_loop()
        self.closing = False

    def set_write_buffer_limits(self, high=None, low=None):
        pass

    def is_closing(self):
        return self.closing

    def can_write_eof(self):
        return False

    def close(self):
        if not self.closing:
            self.closing = True
            self.loop.call_soon(self.client.connection_lost, None)

    abort = close

    def write(self, data):
        from websockets.http11 import Request

        self.server.receive_data(data)
        for event in self.server.events_received():
            if isinstance(event, Request):
                self.server.send_response(self.server.accept(event))
                self.ready.put_nowait(self)
        self.flush()

    def flush(self):
        for data in self.server.data_to_send():
            if data:
                self.loop.call_soon(self.client.data_received, data)
            else:
                self.close()


class LocalRelay:
    def __init__(self, tmp_path, monkeypatch, caplog):
        import websockets
        from websockets.server import ServerProtocol

        self.root = tmp_path / "audit"
        self.root.mkdir()
        self.outbox_clock = time.time()
        self.requests = []
        self.ws_urls = []
        self.ws_ready = asyncio.Queue()
        self.frames = asyncio.Queue()
        self.audit_attempts = []
        self.turns = []
        self.factory_calls = []
        self.turn_started = asyncio.Event()
        self.release_turn = asyncio.Event()
        self.release_turn.set()
        self.respond = self.response
        self.logs = caplog
        self.monkeypatch = monkeypatch

        # Run real WebSocket I/O above asyncio's connection boundary. The
        # server protocol exchanges frames in memory and opens no sockets.
        connect = websockets.connect

        def local_connect(url, **kwargs):
            self.ws_urls.append(url)
            assert url == f"ws://signal-stub.invalid/v1/receive/{ACCOUNT}"
            return connect(url, **kwargs)

        async def create_connection(factory, host, port, **kwargs):
            assert (host, port) == ("signal-stub.invalid", 80)
            client = factory()
            peer = WebSocketPeer(client, ServerProtocol(), self.ws_ready)
            client.connection_made(peer)
            return peer, client

        self.ws_connect = create_connection
        monkeypatch.setattr(websockets, "connect", local_connect)
        for name in ("http_proxy", "https_proxy", "all_proxy", "ws_proxy", "wss_proxy"):
            monkeypatch.delenv(name, raising=False)
            monkeypatch.delenv(name.upper(), raising=False)
        monkeypatch.setenv("NO_PROXY", "*")
        monkeypatch.setenv("no_proxy", "*")

        # Each production HTTP consumer uses an actual AsyncClient, including
        # response/status handling, streaming, and the redirect policy.
        client_class = httpx.AsyncClient

        def local_client(*args, **kwargs):
            return client_class(*args, transport=httpx.MockTransport(self.handle_http), **kwargs)

        monkeypatch.setattr(httpx, "AsyncClient", local_client)

        subscriber_init = runtime.OutboxSubscriber.__init__

        def init_subscriber(subscriber, *args, **kwargs):
            kwargs.setdefault("clock", lambda: self.outbox_clock)
            subscriber_init(subscriber, *args, **kwargs)

        monkeypatch.setattr(runtime.OutboxSubscriber, "__init__", init_subscriber)

        async def read_members(adapter, settings=None):
            return frozenset({OWNER, ACCOUNT})

        monkeypatch.setattr(runtime.SignalAdapter, "read_relay_members", read_members)
        write = AuditLog.write

        def observe_write(writer, record):
            self.audit_attempts.append((writer._path, deepcopy(record)))
            return write(writer, record)

        monkeypatch.setattr(AuditLog, "write", observe_write)

        def create(factory, *args, **kwargs):
            self.factory_calls.append((factory.profile, args, kwargs, KEY_ENV in os.environ))
            rig = self

            class Session:
                async def run_turn(self, text):
                    rig.turns.append(text)
                    rig.turn_started.set()
                    await rig.release_turn.wait()
                    return DIRECT_REPLY

                async def close(self):
                    pass

            return Session()

        monkeypatch.setattr(runtime.SdkSessionFactory, "create", create)

        # Exercise main's logging setup before starting the real async runtime.
        # Preserve pytest's handlers and restore every level when the test ends.
        monkeypatch.setenv("HENK_LOG_LEVEL", "DEBUG")
        caplog.set_level(logging.DEBUG)
        for name in ("websockets", "httpx", "httpcore"):
            monkeypatch.setattr(logging.getLogger(name), "level", logging.DEBUG)

    def build(self, *, enabled=True, settings=None):
        raw = _minimal_raw(OWNER)
        raw["signal"]["bridge_url"] = BRIDGE
        raw["signal"]["relays"] = [_relay(**(settings or {}))] if enabled else []
        raw["endpoints"]["ntfy"] = {"base_url": BROKER, "topic": NOTIFY}
        raw["audit"] = {"path": str(self.root / "audit.jsonl")}
        raw["store"] = {"path": str(self.root / "store.db")}
        self.config = Config.from_dict(raw, env={KEY_ENV: KEY_HEX, "NTFY_TOKEN": TOKEN})
        self.monkeypatch.setenv(KEY_ENV, KEY_HEX)
        with self.monkeypatch.context() as patch:
            patch.setattr(Config, "load", lambda path: self.config)
            # Capture the coroutine passed to asyncio.run() in the synchronous
            # entry point. The test then runs its components on pytest's loop.
            patch.setattr(__main__, "_amain", runtime.build_runtime)
            instances = []
            patch.setattr(__main__.asyncio, "run", instances.append)
            self.logging_setup = Mock(wraps=logging.basicConfig)
            patch.setattr(logging, "basicConfig", self.logging_setup)
            __main__.main()
        [self.app, self.client] = instances[0]
        self.core = self.app._dispatcher._core

    async def handle_http(self, request):
        self.requests.append(request)
        return self.respond(request)

    def response(self, request):
        if request.url.path == "/pam-outbox/json":
            return httpx.Response(200, stream=OutboxStream(self.frames))
        if request.url.path == "/v2/send":
            payload = json.loads(request.content)
            timestamp = SENT_REF if payload["recipients"] == [GROUP_SEND_ID] else "1700000000999"
            return httpx.Response(201, json=[{"timestamp": timestamp}])
        return httpx.Response(200)

    @asynccontextmanager
    async def running(self, *, relay=True):
        loop = asyncio.get_running_loop()
        with self.monkeypatch.context() as patch:
            patch.setattr(loop, "create_connection", self.ws_connect)
            async with self.client:
                task = asyncio.create_task(self.app.run())
                try:
                    self.peer = await asyncio.wait_for(self.ws_ready.get(), 4)
                    if relay:
                        await eventually(lambda: self.at("/pam-outbox/json"))
                    yield
                finally:
                    self.release_turn.set()
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await asyncio.wait_for(task, 4)

    def feed(self, frame):
        self.peer.server.send_text(json.dumps(frame, ensure_ascii=False).encode())
        self.peer.flush()

    def close_signal_with(self, reason):
        self.peer.server.send_close(1011, reason)
        self.peer.flush()

    def queue_outbox(self, body):
        ntfy_id = str(uuid4())
        self.frames.put_nowait({
            "id": ntfy_id, "event": "message", "topic": "pam-outbox", "message": body,
        })
        return ntfy_id

    def outbox(self, text, **extras):
        envelope = build_envelope("pam-outbox", KEY, ts=now_ms(), kind="text", text=text)
        body = json.loads(serialize_envelope(envelope))
        return envelope.id, self.queue_outbox(json.dumps({**body, **extras}))

    def at(self, path):
        return [request for request in self.requests if request.url.path == path]

    def inbox(self):
        return [parse_envelope("pam-inbox", KEY, request.content, now_ms=now_ms())
                for request in self.at("/pam-inbox")]

    def sends(self):
        return [json.loads(request.content) for request in self.at("/v2/send")]

    async def checkpointed(self, ntfy_id):
        path = self.root / "pam-outbox-offset"
        await eventually(lambda: path.exists() and path.read_text().strip() == ntfy_id)

    def files(self):
        return {path.relative_to(self.root): path.read_bytes()
                for path in self.root.rglob("*") if path.is_file()}

    def assert_isolated(self, *canaries, except_file=None):
        files = self.files()
        for path, body in files.items():
            if str(path) != except_file:
                assert_absent(body, canaries, str(path))
        for path in (self.config.audit.triage_recordings_dir, self.config.audit.triage_replays_dir):
            for artifact in path.rglob("*"):
                if artifact.is_file():
                    assert_absent(artifact.read_bytes(), canaries, artifact.name)
        assert_absent(self.audit_attempts, canaries, "audit writer arguments")
        assert_absent(self.turns, canaries, "model turns")
        assert_absent(self.factory_calls, canaries, "SDK factory calls")
        assert_absent(self.logs.text, canaries, "formatted logs")
        for record in self.logs.records:
            assert_absent(vars(record), canaries, f"{record.name} record arguments")
            if record.exc_info:
                assert_safe_exception(record.exc_info[1], canaries)


@pytest.fixture
def relay_local(tmp_path, monkeypatch, caplog):
    return LocalRelay(tmp_path, monkeypatch, caplog)


def now_ms():
    return int(time.time() * 1000)


def assert_absent(value, canaries, location):
    data = value if isinstance(value, bytes) else repr(value).encode()
    for canary in canaries:
        escaped = json.dumps(canary)[1:-1].encode()
        assert canary.encode() not in data, location
        assert escaped.lower() not in data.lower(), location


def assert_safe_exception(error, canaries):
    inspected = set()
    pending = [error]
    while pending:
        error = pending.pop()
        if error is None or error in inspected:
            continue
        inspected.add(error)
        assert_absent((str(error), repr(error), error.args), canaries, "exception")
        assert_absent("".join(traceback.format_exception(error)), canaries, "traceback")
        pending.extend((error.__cause__, error.__context__))
        if isinstance(error, BaseExceptionGroup):
            pending.extend(error.exceptions)


def assert_sent(rig, recipient, text):
    assert any(send["recipients"] == [recipient] and send["message"] == text
               for send in rig.sends())


async def test_relay_canaries_and_emoji_use_only_their_transports(relay_local):
    rig = relay_local
    rig.build()
    async with rig.running():
        rig.feed(signal(INBOUND, group=GROUP_ID, timestamp=now_ms()))
        await eventually(lambda: len(rig.inbox()) == 1)
        [inbound] = rig.inbox()
        assert (inbound.kind, inbound.text) == ("text", INBOUND)
        outbox_id, ntfy_id = rig.outbox(OUTBOUND)
        await rig.checkpointed(ntfy_id)
        assert_sent(rig, GROUP_SEND_ID, OUTBOUND)
        assert any((item.kind, item.ref) == ("ack", outbox_id) for item in rig.inbox())

        reaction = signal("", group=GROUP_ID, timestamp=now_ms(), reaction_to=int(SENT_REF))
        reaction["envelope"]["dataMessage"]["reaction"]["emoji"] = EMOJI
        rig.feed(reaction)
        await eventually(lambda: any(item.kind == "reaction" for item in rig.inbox()))
        [item] = [item for item in rig.inbox() if item.kind == "reaction"]
        assert (item.text, item.ref) == (EMOJI, outbox_id)

        rig.feed(signal(DIRECT))
        await eventually(lambda: any(send["recipients"] == [OWNER] for send in rig.sends()))
        assert_sent(rig, OWNER, DIRECT_REPLY)
        await asyncio.wait_for(rig.core._queue.join(), 4)
    assert rig.config.triage_recording.enabled
    assert (rig.root / "store.db").stat().st_size > 0
    assert (rig.root / "audit.jsonl").stat().st_size > 0
    assert len(rig.factory_calls) == len(rig.turns) == 1
    assert not rig.factory_calls[0][-1]
    rig.assert_isolated(INBOUND, OUTBOUND, EMOJI)

    seen = rig.root / "pam-relay-seen.json"
    assert json.loads(seen.read_text())[outbox_id]["sent_refs"] == {"1": SENT_REF}
    rig.assert_isolated(SENT_REF, except_file=seen.name)
    # Requests include envelopes and Signal sends. The bridge response and the
    # owner reaction input are excluded because they introduce the reference.
    assert_absent([request.content for request in rig.requests], (SENT_REF,), "requests")


@pytest.mark.parametrize(("item", "content"), [
    (RelayMessage(text=INBOUND, timestamp=1700000000001, channel_ref=None), INBOUND),
    (RelayReaction(emoji=EMOJI, timestamp=1700000000001, target_ref=SENT_REF), EMOJI),
])
def test_relay_repr_hides_content(item, content):
    assert_absent(repr(item), (content,), type(item).__name__)


@pytest.mark.parametrize("cause", ["malformed", "bad MAC", "clock"])
async def test_outbox_discard_never_attempts_audit(relay_local, caplog, cause):
    rig = relay_local
    rig.build()
    ts = now_ms() + 310_000 if cause == "clock" else now_ms()
    body = json.loads(serialize_envelope(build_envelope(
        "pam-outbox", KEY, ts=ts, kind="text", text=OUTBOUND,
    )))
    if cause == "malformed":
        body["v"] = True
    if cause == "bad MAC":
        body["mac"] = "0" * 64
    async with rig.running():
        ntfy_id = rig.queue_outbox(json.dumps(body))
        await rig.checkpointed(ntfy_id)
        assert f"Pam relay discard ({cause})" in caplog.messages
        assert [(request.method, str(request.url)) for request in rig.requests] == [
            ("GET", f"{BROKER}/pam-outbox/json?since={int(rig.outbox_clock) - 300}"),
            ("POST", f"{BROKER}/{NOTIFY}"),
        ]
        [alert] = rig.at(f"/{NOTIFY}")
        assert alert.content.decode() == DISCARD_ALERTS[cause]
        assert alert.headers["authorization"] == f"Bearer {TOKEN}"
        assert rig.audit_attempts == rig.sends() == rig.inbox() == []
    assert rig.audit_attempts == []
    rig.assert_isolated(OUTBOUND, body["mac"], GROUP_ID)


@pytest.mark.parametrize("failure", ["http-transport", "http-response", "websocket-close"])
async def test_relay_transport_failure_diagnostics_are_safe(relay_local, caplog, failure):
    rig = relay_local
    rig.build()
    detail = f"{INBOUND} {GROUP_ID}"
    failures = []

    def respond(request):
        if request.url.path == "/pam-inbox" and not failures and failure != "websocket-close":
            failures.append(request)
            if failure == "http-transport":
                raise httpx.ReadError(detail, request=request)
            return httpx.Response(503, content=detail.encode())
        return rig.response(request)

    rig.respond = respond
    async with rig.running():
        rig.feed(signal(INBOUND, group=GROUP_ID, timestamp=now_ms()))
        await eventually(lambda: rig.at("/pam-inbox"))
        if failure == "websocket-close":
            rig.close_signal_with(detail)
            await eventually(lambda: any("signal bridge receive failed" in line for line in caplog.messages))
        else:
            await eventually(lambda: any("inbound Pam relay publish failed" in line
                                         for line in caplog.messages))
            await eventually(lambda: len(rig.inbox()) == 2)
            [attempt] = failures
            assert INBOUND.encode() in attempt.content
    rig.assert_isolated(INBOUND, GROUP_ID)


@pytest.mark.parametrize("state", ["startup-probe", "unverified", "active", "unconfigured"])
async def test_signal_receive_close_diagnostics_at_bridge_boundary(
    relay_local, monkeypatch, caplog, state,
):
    rig = relay_local
    probe_started = asyncio.Event()
    release_probe = asyncio.Event()
    if state != "startup-probe":
        release_probe.set()

    async def read_members(adapter, settings):
        probe_started.set()
        await release_probe.wait()
        if state == "unverified":
            return None
        return frozenset({OWNER, ACCOUNT})

    monkeypatch.setattr(runtime.SignalAdapter, "read_relay_members", read_members)
    rig.build(enabled=state != "unconfigured")
    bridge = rig.app._adapter._bridge
    receive = bridge.receive
    failures = []

    async def observe_bridge_failure():
        try:
            async with aclosing(receive()) as stream:
                async for frame in stream:
                    yield frame
        except SignalBridgeError as error:
            failures.append(error)
            raise

    monkeypatch.setattr(bridge, "receive", observe_bridge_failure)
    reason = f"{INBOUND} {GROUP_ID}"
    async with rig.running(relay=state == "active"):
        if state == "startup-probe":
            await asyncio.wait_for(probe_started.wait(), 4)
            assert not release_probe.is_set()
        elif state == "unverified":
            await eventually(lambda: rig.at(f"/{NOTIFY}"))
        assert (rig.app._adapter._relay is not None) == (state == "active")

        rig.close_signal_with(reason)
        await eventually(lambda: failures)

    [failure] = failures
    [warning] = [
        record for record in caplog.records
        if record.name == "henk.channel.signal"
        and record.getMessage().startswith("signal bridge receive failed")
    ]
    if state == "unconfigured":
        close_detail = (
            f"received 1011 (internal error) {reason}; then sent 1011 (internal error) {reason}"
        )
        expected = f"receive websocket failed: {close_detail}"
        assert str(failure) == expected
        assert repr(failure) == f"SignalBridgeError({expected!r})"
        assert str(failure.__cause__) == close_detail
        assert warning.getMessage() == f"signal bridge receive failed ({expected}); backing off 1.0s"
    else:
        canaries = (INBOUND, GROUP_ID)
        assert_absent(caplog.text, canaries, "formatted receive-failure logs")
        for record in caplog.records:
            assert_absent(record.args, canaries, "receive-failure log arguments")
        assert_safe_exception(failure, canaries)
        assert str(failure) == "receive websocket failed"
        assert warning.getMessage() == "signal bridge receive failed (bridge error); backing off 1.0s"


@pytest.mark.parametrize("state", ["cold", "open", "busy"])
async def test_relay_bypasses_owner_turn_queue_gate_and_commands(relay_local, monkeypatch, state):
    rig = relay_local
    rig.build()
    assert [field.name for field in fields(OwnerTurn)] == ["text"]
    assert list(signature(rig.core.submit).parameters) == ["text"]

    gate = rig.app._dispatcher._gate
    spies = []
    for obj, names in (
        (gate, ("has_pending", "deliver", "deliver_reaction", "authorize", "enter_turn", "exit_turn")),
        (rig.core, ("submit", "_handle_command")),
        (rig.core._queue, ("put_nowait",)),
    ):
        for name in names:
            spy = Mock(wraps=getattr(obj, name))
            monkeypatch.setattr(obj, name, spy)
            spies.append(spy)

    async with rig.running():
        if state == "busy":
            rig.release_turn.clear()
        if state != "cold":
            rig.feed(signal(DIRECT))
            await asyncio.wait_for(rig.turn_started.wait(), 4)
        if state == "open":
            await asyncio.wait_for(rig.core._queue.join(), 4)
        session = rig.core._session
        assert (session is None) == (state == "cold")
        assert (not rig.release_turn.is_set()) == (state == "busy")
        before = [spy.mock_calls[:] for spy in spies], rig.factory_calls[:], rig.turns[:]
        owner_audit = None if state == "cold" else rig.core._acc.turn_count

        outbox_id, ntfy_id = rig.outbox(OUTBOUND)
        await rig.checkpointed(ntfy_id)
        assert_sent(rig, GROUP_SEND_ID, OUTBOUND)
        rig.feed(signal(INBOUND, group=GROUP_ID, timestamp=now_ms()))
        rig.feed(signal("", group=GROUP_ID, timestamp=now_ms(), reaction_to=int(SENT_REF)))
        await eventually(lambda: len(rig.inbox()) == 3)
        assert any((item.kind, item.text) == ("text", INBOUND) for item in rig.inbox())
        assert any((item.kind, item.ref) == ("reaction", outbox_id) for item in rig.inbox())
        assert ([spy.mock_calls[:] for spy in spies], rig.factory_calls, rig.turns) == before
        assert rig.core._queue.empty()
        assert rig.core._session is session
        assert (None if state == "cold" else rig.core._acc.turn_count) == owner_audit

        rig.release_turn.set()
        if state == "cold":
            rig.feed(signal(DIRECT))
        await eventually(lambda: any(send["recipients"] == [OWNER] for send in rig.sends()))
        await asyncio.wait_for(rig.core._queue.join(), 4)
        assert_sent(rig, OWNER, DIRECT_REPLY)
    assert len(rig.factory_calls) == len(rig.turns) == 1
    assert DIRECT in rig.turns[0]
    rig.core.submit.assert_called_once_with(DIRECT)
    rig.assert_isolated(INBOUND, OUTBOUND)


def test_entrypoint_pins_transport_loggers_under_debug(relay_local):
    relay_local.build()
    assert relay_local.logging_setup.call_args.kwargs["level"] == "DEBUG"
    for name in ("websockets", "httpx", "httpcore"):
        assert logging.getLogger(name).getEffectiveLevel() == logging.WARNING

    # The runtime has never been scheduled, but still owns a real client.
    asyncio.run(relay_local.client.aclose())


def assert_sqlite_reference_absent(root, reference):
    import sqlite3
    from contextlib import closing

    def identifier(name):
        return '"' + name.replace('"', '""') + '"'

    expected_integer = int(reference)
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        with path.open("rb") as source:
            if source.read(16) != b"SQLite format 3\x00":
                continue
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            for table, in db.execute("SELECT name FROM sqlite_schema WHERE type = 'table'"):
                columns = [name for name, in db.execute(
                    "SELECT name FROM pragma_table_xinfo(?)", (table,),
                )]
                projection = ", ".join(identifier(column) for column in columns)
                for row in db.execute(f"SELECT {projection} FROM {identifier(table)}"):
                    for column, value in zip(columns, row, strict=True):
                        location = f"SQLite {path.name}:{table}.{column}"
                        if type(value) is int:
                            assert value != expected_integer, location
                        assert_absent(value, (reference,), location)


async def test_relay_sent_reference_absent_from_logical_sqlite_values(relay_local):
    rig = relay_local
    rig.build()
    async with rig.running():
        _, ntfy_id = rig.outbox(OUTBOUND)
        await rig.checkpointed(ntfy_id)
        assert_sent(rig, GROUP_SEND_ID, OUTBOUND)
        rig.feed(signal("", group=GROUP_ID, timestamp=now_ms(), reaction_to=int(SENT_REF)))
        await eventually(lambda: any(item.kind == "reaction" for item in rig.inbox()))
        rig.feed(signal(DIRECT))
        await eventually(lambda: rig.turns)
        await asyncio.wait_for(rig.core._queue.join(), 4)
    assert_sqlite_reference_absent(rig.root, SENT_REF)


@pytest.mark.parametrize("column_type", ["INTEGER", "TEXT"])
def test_logical_sqlite_scan_detects_sent_reference(tmp_path, column_type):
    import sqlite3
    from contextlib import closing

    nested = tmp_path / "subdir"
    nested.mkdir()
    path = nested / "scratch"
    value = int(SENT_REF) if column_type == "INTEGER" else SENT_REF
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('CREATE TABLE clean (value INTEGER)')
        db.execute(f'CREATE TABLE "sample data" (other TEXT, "sent value" {column_type})')
        db.execute('INSERT INTO "sample data" VALUES (?, ?)', ("ordinary", value))
    if column_type == "INTEGER":
        assert_absent(path.read_bytes(), (SENT_REF,), "raw database bytes")
    with pytest.raises(AssertionError, match=r"SQLite scratch:sample data.sent value"):
        assert_sqlite_reference_absent(tmp_path, SENT_REF)


def _set_relay_test_proxies(monkeypatch):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(name.lower(), raising=False)
        monkeypatch.setenv(name, "http://proxy.invalid:3128")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)


def _observe_real_clients(monkeypatch):
    clients = []
    init = httpx.AsyncClient.__init__

    def observe_init(client, *args, **kwargs):
        init(client, *args, **kwargs)
        clients.append(client)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", observe_init)
    return clients


def _proxy_test_runtime(tmp_path, enabled):
    raw = _minimal_raw(OWNER)
    raw["signal"]["relays"] = [_relay()] if enabled else []
    raw["endpoints"]["ntfy"] = {"base_url": BROKER, "topic": NOTIFY}
    raw["audit"] = {"path": str(tmp_path / "audit.jsonl")}
    raw["store"] = {"path": str(tmp_path / "store.db")}
    raw["events"] = {"enabled": False}
    return runtime.build_runtime(Config.from_dict(raw, env={KEY_ENV: KEY_HEX}))


@pytest.mark.parametrize("exit_path", ["active", "unknown-group", "cancelled-probe", "seed-failed"])
async def test_runtime_relay_clients_bypass_proxies_and_close(tmp_path, monkeypatch, caplog, exit_path):
    from tests.test_relay_wiring import LocalSignal

    _set_relay_test_proxies(monkeypatch)
    clients = _observe_real_clients(monkeypatch)
    selected_clients = []
    select_transport = httpx.AsyncClient._transport_for_url
    probe_started = asyncio.Event()
    frames = asyncio.Queue()

    def observe_selection(client, url):
        selected_clients.append((url.path, client))
        return select_transport(client, url)

    async def local_response(transport, request):
        if request.url.path == "/pam-outbox/json":
            return httpx.Response(200, stream=OutboxStream(frames))
        if request.url.path == "/henk-events/json":
            return httpx.Response(200, text='{"event":"open"}\n')
        assert request.url.path == "/fixed-notify"
        return httpx.Response(200)

    async def roster(adapter, *args):
        probe_started.set()
        if exit_path == "cancelled-probe":
            await asyncio.Future()
        if exit_path == "unknown-group":
            return None
        return frozenset({OWNER, ACCOUNT})

    monkeypatch.setattr(httpx.AsyncClient, "_transport_for_url", observe_selection)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", local_response)
    monkeypatch.setattr(runtime, "SignalCliRestBridge", lambda *args, **kwargs: LocalSignal())
    monkeypatch.setattr(runtime.SignalAdapter, "read_relay_members", roster)
    if exit_path == "seed-failed":
        (tmp_path / "pam-outbox-offset").touch()

    app, shared = _proxy_test_runtime(tmp_path, enabled=True)
    inbox = httpx.URL(f"{BROKER}/pam-inbox")
    outbox = httpx.URL(f"{BROKER}/pam-outbox/json")
    async with shared:
        task = asyncio.create_task(app.run())
        try:
            await asyncio.wait_for(probe_started.wait(), 4)
            assert select_transport(shared, inbox) is not shared._transport
            if exit_path == "active":
                await eventually(lambda: any(path == outbox.path for path, _ in selected_clients))
                assert len(clients) == 3
                relay = app._dispatcher._relay
                publisher = relay._inbound._client
                assert relay._outbound._client is publisher
                assert publisher is not shared
                assert select_transport(publisher, inbox) is publisher._transport
                [(path, subscriber)] = [
                    entry for entry in selected_clients if entry[0] == outbox.path
                ]
                assert select_transport(subscriber, outbox) is subscriber._transport

                normal = runtime.NtfyEventStream(BROKER, "henk-events")
                assert [frame async for frame in normal.subscribe(None)] == [{"event": "open"}]
                path, normal_client = selected_clients[-1]
                assert path == "/henk-events/json"
                assert select_transport(normal_client, httpx.URL(f"{BROKER}{path}")) is not (
                    normal_client._transport
                )
            elif exit_path == "unknown-group":
                await eventually(lambda: any(path == "/fixed-notify" for path, _ in selected_clients))
                assert len(clients) == 2
                await eventually(lambda: clients[1].is_closed)
            elif exit_path == "seed-failed":
                await eventually(lambda: "OutboxCheckpointError" in caplog.text)
                assert len(clients) == 2 and clients[1].is_closed
            else:
                assert len(clients) == 2 and not clients[1].is_closed
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 4)
        assert all(client.is_closed for client in clients[1:])
        assert not shared.is_closed


async def test_runtime_without_relay_builds_only_the_shared_tool_client(tmp_path, monkeypatch):
    from tests.test_relay_wiring import LocalSignal

    _set_relay_test_proxies(monkeypatch)
    clients = _observe_real_clients(monkeypatch)
    bridge = LocalSignal()
    monkeypatch.setattr(runtime, "SignalCliRestBridge", lambda *args, **kwargs: bridge)
    app, shared = _proxy_test_runtime(tmp_path, enabled=False)
    async with shared:
        task = asyncio.create_task(app.run())
        try:
            await asyncio.sleep(0)
            assert app._relay is None
            assert clients == [shared]
            url = httpx.URL(f"{BROKER}/pam-inbox")
            assert shared._transport_for_url(url) is not shared._transport
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 4)
    assert clients == [shared]


async def test_relay_startup_alert_uses_the_relay_client_and_bypasses_proxies(
    tmp_path, monkeypatch,
):
    from tests.test_relay_wiring import STARTUP_ALERT, LocalSignal

    _set_relay_test_proxies(monkeypatch)
    clients = _observe_real_clients(monkeypatch)
    select_transport = httpx.AsyncClient._transport_for_url
    send = httpx.AsyncClient.send
    notify = httpx.URL(f"{BROKER}/{NOTIFY}")
    selected = []
    sent = []
    carried = []
    alert_started = asyncio.Event()
    release_alert = asyncio.Event()

    def observe_selection(client, url):
        selected.append((url.path, client))
        return select_transport(client, url)

    async def observe_send(client, request, **kwargs):
        sent.append((request.url.path, client))
        return await send(client, request, **kwargs)

    async def local_response(transport, request):
        assert request.url.path == "/fixed-notify"
        carried.append((transport, request))
        alert_started.set()
        await release_alert.wait()
        return httpx.Response(200)

    async def unknown_group(adapter, *args):
        return None

    monkeypatch.setattr(httpx.AsyncClient, "_transport_for_url", observe_selection)
    monkeypatch.setattr(httpx.AsyncClient, "send", observe_send)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", local_response)
    monkeypatch.setattr(runtime, "SignalCliRestBridge", lambda *args, **kwargs: LocalSignal())
    monkeypatch.setattr(runtime.SignalAdapter, "read_relay_members", unknown_group)

    raw = _minimal_raw(OWNER)
    raw["signal"]["relays"] = [_relay()]
    raw["endpoints"]["ntfy"] = {"base_url": BROKER, "topic": NOTIFY}
    raw["audit"] = {"path": str(tmp_path / "audit.jsonl")}
    raw["store"] = {"path": str(tmp_path / "store.db")}
    raw["events"] = {"enabled": False}
    app, shared = runtime.build_runtime(
        Config.from_dict(raw, env={KEY_ENV: KEY_HEX, "NTFY_TOKEN": TOKEN}),
    )
    async with shared:
        task = asyncio.create_task(app.run())
        try:
            await asyncio.wait_for(alert_started.wait(), 4)
            assert len(clients) == 2
            relay_client = clients[1]
            assert relay_client is not shared
            [(transport, request)] = carried
            assert (str(request.url), request.content.decode(), request.headers["authorization"]) == (
                str(notify), STARTUP_ALERT, f"Bearer {TOKEN}",
            )
            assert sent == [("/fixed-notify", relay_client)]
            assert [client for path, client in selected if path == notify.path] == [relay_client]
            assert transport is relay_client._transport
            assert select_transport(relay_client, notify) is relay_client._transport
            # The alert is still pending: the relay's client must stay open for it.
            await asyncio.sleep(0.05)
            assert not relay_client.is_closed
            release_alert.set()
            await eventually(lambda: relay_client.is_closed)
            # Control: the shared tool client still selects the proxy for this URL.
            assert select_transport(shared, notify) is not shared._transport
        finally:
            release_alert.set()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 4)
        assert not shared.is_closed
    assert len(carried) == 1
