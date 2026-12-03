"""Verify the relay's configured destinations and deployment footprint locally."""

from __future__ import annotations

import asyncio
import socket
import subprocess
from collections import Counter
from pathlib import Path

import httpx
import pytest
import yaml

from tests.test_config_relay import GROUP_ID, KEY_HEX, OWNER
from tests.test_relay_isolation import (
    BRIDGE,
    BROKER,
    DIRECT,
    GROUP_SEND_ID,
    INBOUND,
    NOTIFY,
    OUTBOUND,
    LocalRelay,
    assert_absent,
    now_ms,
    relay_local,
)
from tests.test_relay_wiring import STARTUP_ALERT, TOKEN, eventually, signal

WRONG_TOPIC = f"{BROKER}/wrong-topic"
REDIRECT = "http://redirect-stub.invalid/relay"
GUARDED = "canary-blocked-by-relay-guard"
GUARD_ALERT = (
    "Henk paused Pam's messages to Signal: Pam tried to send more than 1 within "
    "10 minutes. Restart Henk to resume."
)
PAUSE_ALERT = (
    "Henk paused the Pam relay: the Pam group has members that are not configured, or is "
    "missing one. It resumes by itself when the members match the configuration."
)


def assert_broker_requests(rig, expected):
    requests = [request for request in rig.requests
                if (request.url.scheme, request.url.host, request.url.port)
                != ("http", httpx.URL(BRIDGE).host, None)]
    assert Counter((request.method, str(request.url)) for request in requests) == expected
    for request in requests:
        assert request.headers["authorization"] == f"Bearer {TOKEN}"
        assert_absent((request.url, request.headers, request.content),
                      (KEY_HEX, GROUP_ID), "broker request")
        if request.url.path != "/pam-inbox":
            assert_absent(request.content, (INBOUND, OUTBOUND, GUARDED), "non-inbox body")


async def test_authenticated_outbox_cannot_choose_destination_even_during_failures(relay_local):
    rig = relay_local
    rig.build(settings={"guard_max_envelopes": 1})
    faults = []

    def respond(request):
        path = request.url.path
        if path in ("/pam-outbox/json", "/pam-inbox") and path not in faults:
            faults.append(path)
            location = REDIRECT if path == "/pam-outbox/json" else WRONG_TOPIC
            return httpx.Response(307, headers={"Location": location}, content=OUTBOUND.encode())
        if path == f"/{NOTIFY}":
            return httpx.Response(307, headers={"Location": REDIRECT}, content=GUARDED.encode())
        return rig.response(request)

    rig.respond = respond
    async with rig.running():
        rig.feed(signal(INBOUND, group=GROUP_ID, timestamp=now_ms()))
        _, ntfy_id = rig.outbox(
            OUTBOUND, group="g1", group_id="g1", groupId="g1",
            number=OWNER, recipient=OWNER, recipients=[OWNER, "g1"],
        )
        await rig.checkpointed(ntfy_id)
        await eventually(lambda: any(item.text == INBOUND for item in rig.inbox()))
        _, blocked_id = rig.outbox(GUARDED)
        await rig.checkpointed(blocked_id)
        assert [(send["recipients"], send["message"]) for send in rig.sends()] == [
            ([GROUP_SEND_ID], OUTBOUND),
        ]

    assert faults == ["/pam-outbox/json", "/pam-inbox"]
    assert_broker_requests(rig, {
        ("GET", f"{BROKER}/pam-outbox/json?since={int(rig.outbox_clock) - 300}"): 2,
        ("POST", f"{BROKER}/pam-inbox"): 3,  # inbound failure, retry, outbox ack
        ("POST", f"{BROKER}/{NOTIFY}"): 1,
    })
    [alert] = rig.at(f"/{NOTIFY}")
    assert alert.content.decode() == GUARD_ALERT
    rig.assert_isolated(INBOUND, OUTBOUND, GUARDED, KEY_HEX, GROUP_ID)


@pytest.mark.parametrize(("roster", "alert", "runs_relay"), [
    (None, STARTUP_ALERT, False),
    (frozenset({OWNER}), PAUSE_ALERT, True),
], ids=["unknown-group", "membership-paused"])
async def test_membership_alerts_cannot_follow_redirects(
    relay_local, monkeypatch, roster, alert, runs_relay,
):
    rig = relay_local

    async def read_members(adapter, settings=None):
        return roster

    monkeypatch.setattr("henk.channel.signal.SignalAdapter.read_relay_members", read_members)
    rig.build()

    def respond(request):
        if request.url.path == f"/{NOTIFY}":
            return httpx.Response(307, headers={"Location": WRONG_TOPIC}, content=INBOUND.encode())
        return rig.response(request)

    rig.respond = respond
    async with rig.running(relay=runs_relay):
        await eventually(lambda: rig.at(f"/{NOTIFY}"))
    expected = {("POST", f"{BROKER}/{NOTIFY}"): 1}
    if runs_relay:
        expected["GET", f"{BROKER}/pam-outbox/json?since={int(rig.outbox_clock) - 300}"] = 1
    assert_broker_requests(rig, expected)
    [notice] = rig.at(f"/{NOTIFY}")
    assert notice.content.decode() == alert
    rig.assert_isolated(INBOUND, KEY_HEX, GROUP_ID)


async def test_relay_adds_only_two_text_free_audit_volume_files_and_no_listener(
    tmp_path, monkeypatch, caplog,
):
    bind_and_listen = []

    def watch(operation):
        def observe(sock, *args, **kwargs):
            bind_and_listen.append((operation.__name__, args))
            return operation(sock, *args, **kwargs)

        return observe

    monkeypatch.setattr(socket.socket, "bind", watch(socket.socket.bind))
    monkeypatch.setattr(socket.socket, "listen", watch(socket.socket.listen))

    file_sets = []
    for enabled in (False, True):
        with monkeypatch.context() as patch:
            root = tmp_path / ("enabled" if enabled else "disabled")
            root.mkdir()
            rig = LocalRelay(root, patch, caplog)
            rig.build(enabled=enabled)
            async with rig.running(relay=enabled):
                if enabled:
                    rig.feed(signal(INBOUND, group=GROUP_ID, timestamp=now_ms()))
                    _, ntfy_id = rig.outbox(OUTBOUND)
                    await rig.checkpointed(ntfy_id)
                    await eventually(lambda: any(item.text == INBOUND for item in rig.inbox()))
                    assert any(send["message"] == OUTBOUND for send in rig.sends())
                rig.feed(signal(DIRECT))
                await eventually(lambda: rig.turns)
                await asyncio.wait_for(rig.core._queue.join(), 4)
            # The local HTTP and WebSocket stubs run in memory and need no
            # listeners of their own. The real WebSocket handshake did happen.
            assert len(rig.ws_urls) == 1
            assert bind_and_listen == []
            rig.assert_isolated(INBOUND, OUTBOUND)
            file_sets.append({path.as_posix() for path in rig.files()})

    disabled, enabled = file_sets
    assert {"audit.jsonl", "store.db"} <= disabled
    assert enabled == disabled | {"pam-outbox-offset", "pam-relay-seen.json"}


def test_compose_adds_no_ports_volumes_or_mounts():
    repo = Path(__file__).resolve().parents[1]
    main = yaml.safe_load(subprocess.check_output(
        ["git", "show", "main:docker-compose.yml"], cwd=repo,
    ))
    current = yaml.safe_load((repo / "docker-compose.yml").read_text())
    assert current.get("volumes") == main.get("volumes")
    assert set(current["services"]) == set(main["services"])
    for name, service in current["services"].items():
        for key in ("ports", "expose", "volumes", "volumes_from", "tmpfs"):
            assert service.get(key, []) == main["services"][name].get(key, []), (name, key)
    assert "henk_audit:/data/audit" in current["services"]["henk"]["volumes"]


def test_the_bridge_is_told_not_to_download_attachments():
    """Design D13. The switch only acts in json-rpc mode and only when exactly ``true``."""
    repo = Path(__file__).resolve().parents[1]
    compose = yaml.safe_load((repo / "docker-compose.yml").read_text())
    environment = compose["services"]["signal-cli-rest-api"]["environment"]
    assert "MODE=json-rpc" in environment
    assert "JSON_RPC_IGNORE_ATTACHMENTS=true" in environment
