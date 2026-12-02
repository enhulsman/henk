"""The member read and the group send form (pam-group-relay tasks 5.4, 7.3 and 7.5).

Built ahead of the owner's live probes, from the bridge's source: the group list
(``GET /v1/groups/<account>?expand=true``) names each group by ``internal_id``, the
form an envelope's ``groupInfo.groupId`` carries, and lists members either as
strings (a number, or a UUID when the number is unknown) or, expanded, as objects
with ``number`` and ``uuid``. A send needs the other id form, ``group.`` plus the
base64 of the internal id. Probes 7.3 and 7.5 confirm both on rp5.
"""

from __future__ import annotations

import base64
import logging

import httpx
import pytest

from henk.channel import base
from henk.channel.signal import SignalAdapter, SignalBridgeError, SignalCliRestBridge
from henk.config import RelayConfig
from henk.relay.membership import RelayMembership
from tests.conftest import FakeBridge
from tests.test_relay_adapter import (
    ACCOUNT,
    EXTRA_MEMBER,
    GROUP_ID,
    OWNER,
    SIGNAL_LOGGER,
    TEXT,
    relay_adapter,
    verify_relay,
)

OWNER_NUMBER = "+31611111111"
ACCOUNT_UUID = "00000000-0000-4000-8000-000000000001"
STRANGER_UUID = "00000000-0000-4000-8000-000000000002"
OTHER_GROUP = "BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB="
SEND_ID = "group." + base64.b64encode(GROUP_ID.encode()).decode()
CANARY = "group-name-canary"

OWNER_ENTRY = {"number": OWNER_NUMBER, "uuid": OWNER}
ACCOUNT_ENTRY = {"number": ACCOUNT, "uuid": ACCOUNT_UUID}
STRANGER_ENTRY = {"number": "", "uuid": STRANGER_UUID}


def group(members, *, internal_id=GROUP_ID, **extra):
    return {
        "name": CANARY,
        "id": "group." + base64.b64encode(internal_id.encode()).decode(),
        "internal_id": internal_id,
        "members": members,
        "pending_invites": [],
        "pending_requests": [],
        "admins": [],
        **extra,
    }


def bridge_listing(*groups):
    bridge = FakeBridge()
    bridge.groups = list(groups)
    return bridge


def real_bridge(monkeypatch, respond):
    bridge = SignalCliRestBridge(
        "http://signal.invalid", ACCOUNT, send_timeout=5, open_timeout=5,
        relay_configured=True,
    )
    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(
        bridge, "_build_client", lambda: httpx.AsyncClient(transport=transport, timeout=5)
    )
    return bridge


# --- The read: which identities the configured group has --------------------------


@pytest.mark.parametrize(
    "members",
    [
        pytest.param([OWNER_ENTRY, ACCOUNT_ENTRY], id="expanded-objects"),
        pytest.param([ACCOUNT_ENTRY, OWNER_ENTRY], id="any-order"),
        pytest.param([OWNER, ACCOUNT], id="plain-strings"),
        pytest.param([{"uuid": OWNER}, {"number": ACCOUNT}], id="one-identifier-each"),
        pytest.param([{"number": None, "uuid": OWNER}, ACCOUNT_ENTRY], id="null-number"),
    ],
)
async def test_the_configured_group_reads_as_the_configured_identities(members):
    bridge = bridge_listing(group(["someone-else"], internal_id=OTHER_GROUP), group(members))
    adapter = relay_adapter(bridge)

    assert await adapter.read_relay_members() == frozenset({OWNER, ACCOUNT})
    assert bridge.group_reads == 1


async def test_an_owner_configured_by_number_matches_the_listed_number():
    bridge = bridge_listing(group([OWNER_ENTRY, ACCOUNT_ENTRY]))
    adapter = relay_adapter(bridge, owner=OWNER_NUMBER)

    assert await adapter.read_relay_members() == frozenset({OWNER_NUMBER, ACCOUNT})


async def test_startup_supplies_the_relay_before_the_adapter_holds_one():
    bridge = bridge_listing(group([OWNER_ENTRY, ACCOUNT_ENTRY]))
    adapter = SignalAdapter(bridge, owner=OWNER, account=ACCOUNT)

    assert await adapter.read_relay_members() is None
    assert bridge.group_reads == 0
    relay = RelayConfig("pam", GROUP_ID, (OWNER,))
    assert await adapter.read_relay_members(relay) == frozenset({OWNER, ACCOUNT})


@pytest.mark.parametrize(
    ("members", "unconfigured"),
    [
        pytest.param([OWNER_ENTRY, ACCOUNT_ENTRY, STRANGER_ENTRY], STRANGER_UUID, id="hidden-number"),
        pytest.param([OWNER, ACCOUNT, EXTRA_MEMBER], EXTRA_MEMBER, id="plain-string"),
        pytest.param(
            [OWNER_ENTRY, ACCOUNT_ENTRY, {"number": EXTRA_MEMBER, "uuid": STRANGER_UUID}],
            STRANGER_UUID, id="both-identifiers",
        ),
    ],
)
async def test_a_member_nobody_configured_stays_in_the_roster_and_pauses_the_relay(
    members, unconfigured,
):
    bridge = bridge_listing(group(members))
    adapter = relay_adapter(bridge)
    alerts = []

    async def alert(line):
        alerts.append(line)

    assert await adapter.read_relay_members() == frozenset({OWNER, ACCOUNT, unconfigured})

    membership = RelayMembership(
        (OWNER,), account=ACCOUNT, read=adapter.read_relay_members, alert=alert,
    )
    adapter.attach_relay_membership(membership)
    assert await membership.startup() is True
    assert membership.paused and not membership.can_send()


async def test_a_missing_member_reads_as_a_smaller_roster():
    adapter = relay_adapter(bridge_listing(group([OWNER_ENTRY])))

    assert await adapter.read_relay_members() == frozenset({OWNER})


async def test_a_pending_invite_is_not_a_member():
    bridge = bridge_listing(
        group([OWNER_ENTRY, ACCOUNT_ENTRY], pending_invites=[STRANGER_ENTRY])
    )

    assert await relay_adapter(bridge).read_relay_members() == frozenset({OWNER, ACCOUNT})


async def test_the_production_read_lets_a_matching_group_start_and_send():
    bridge = bridge_listing(group([OWNER_ENTRY, ACCOUNT_ENTRY]))
    adapter = relay_adapter(bridge)

    async def alert(_line):
        pytest.fail("a matching roster raises no alert")

    membership = RelayMembership(
        (OWNER,), account=ACCOUNT, read=adapter.read_relay_members, alert=alert,
    )
    adapter.attach_relay_membership(membership)

    assert await membership.startup() is True
    assert membership.can_send()
    outcome, _ = await adapter.send_relay(TEXT)
    assert outcome is base.SendOutcome.DELIVERED


@pytest.mark.parametrize(
    "groups",
    [
        pytest.param([], id="no-groups"),
        pytest.param([group([OWNER_ENTRY, ACCOUNT_ENTRY], internal_id=OTHER_GROUP)], id="other-group"),
        pytest.param(
            [{**group([OWNER_ENTRY, ACCOUNT_ENTRY], internal_id=OTHER_GROUP), "id": GROUP_ID}],
            id="send-form-in-config",
        ),
        pytest.param(
            [group([OWNER_ENTRY, ACCOUNT_ENTRY]), group([OWNER_ENTRY, ACCOUNT_ENTRY])],
            id="listed-twice",
        ),
        pytest.param({"internal_id": GROUP_ID, "members": [OWNER, ACCOUNT]}, id="not-a-list"),
        pytest.param(None, id="null"),
        pytest.param([[GROUP_ID]], id="entry-not-an-object"),
        pytest.param([group(None)], id="members-null"),
        pytest.param([group({"0": OWNER})], id="members-not-a-list"),
        pytest.param([group([OWNER, ACCOUNT, ""])], id="empty-string-member"),
        pytest.param([group([OWNER, ACCOUNT, 42])], id="number-typed-member"),
        pytest.param([group([OWNER_ENTRY, ACCOUNT_ENTRY, {}])], id="member-without-identity"),
        pytest.param(
            [group([OWNER_ENTRY, ACCOUNT_ENTRY, {"number": "", "uuid": None}])],
            id="member-with-empty-identity",
        ),
        pytest.param(
            [group([OWNER_ENTRY, ACCOUNT_ENTRY, {"number": 31600000000, "uuid": STRANGER_UUID}])],
            id="member-with-typed-number",
        ),
        pytest.param([group([OWNER_ENTRY, ACCOUNT_ENTRY, OWNER_ENTRY])], id="same-member-twice"),
        pytest.param(
            [group([OWNER_ENTRY, ACCOUNT_ENTRY, {"number": OWNER_NUMBER, "uuid": STRANGER_UUID}])],
            id="two-members-one-identity",
        ),
    ],
)
async def test_an_unknown_or_unreadable_group_is_unverified_and_says_nothing(groups, caplog):
    caplog.set_level(logging.DEBUG)
    bridge = FakeBridge()
    bridge.groups = groups
    adapter = relay_adapter(bridge, members=(OWNER, OWNER_NUMBER))

    assert await adapter.read_relay_members() is None

    for private in (CANARY, GROUP_ID, OTHER_GROUP, OWNER, OWNER_NUMBER, ACCOUNT, STRANGER_UUID):
        assert private not in caplog.text
        assert all(private not in repr(record.args) for record in caplog.records)


async def test_a_failed_group_list_is_unverified_with_one_text_free_line(caplog):
    caplog.set_level(logging.DEBUG)
    bridge = FakeBridge()
    bridge.groups = SignalBridgeError(f"group list failed for {ACCOUNT}: {CANARY}")
    adapter = relay_adapter(bridge)

    assert await adapter.read_relay_members() is None

    records = [record for record in caplog.records if record.name == SIGNAL_LOGGER]
    assert [record.getMessage() for record in records] == ["relay member read failed"]
    assert all(record.exc_info is None for record in records)
    assert CANARY not in caplog.text and ACCOUNT not in caplog.text


async def test_an_unverified_read_keeps_the_relay_off_at_startup():
    bridge = bridge_listing(group([OWNER_ENTRY, ACCOUNT_ENTRY], internal_id=OTHER_GROUP))
    adapter = relay_adapter(bridge)
    alerts = []

    async def alert(line):
        alerts.append(line)

    membership = RelayMembership(
        (OWNER,), account=ACCOUNT, read=adapter.read_relay_members, alert=alert,
    )
    adapter.attach_relay_membership(membership)

    assert await membership.startup() is False
    assert len(alerts) == 1 and alerts[0].startswith("Henk did not start the Pam relay")
    assert await adapter.send_relay(TEXT) == (base.SendOutcome.FAILED, None)
    assert bridge.sends == []


# --- The bridge client: the group list request ------------------------------------


async def test_the_bridge_asks_for_its_own_groups_with_members_expanded(monkeypatch):
    requests = []
    listing = [group([OWNER_ENTRY, ACCOUNT_ENTRY])]

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json=listing)

    bridge = real_bridge(monkeypatch, respond)

    assert await bridge.list_groups() == listing
    [request] = requests
    assert (request.method, request.url.path) == ("GET", f"/v1/groups/{ACCOUNT}")
    assert dict(request.url.params) == {"expand": "true"}
    assert request.content == b""


@pytest.mark.parametrize(
    "response",
    [
        pytest.param(httpx.Response(500, text=CANARY), id="error-status"),
        pytest.param(httpx.Response(400, json={"error": CANARY}), id="refused"),
        pytest.param(httpx.Response(200, text="{" + CANARY), id="not-json"),
        pytest.param(httpx.ConnectError(CANARY), id="unreachable"),
    ],
)
async def test_a_failed_group_list_names_neither_account_nor_content(monkeypatch, response):
    def respond(request):
        if isinstance(response, Exception):
            raise response
        return response

    bridge = real_bridge(monkeypatch, respond)

    with pytest.raises(SignalBridgeError) as failure:
        await bridge.list_groups()

    assert str(failure.value) == "group list failed"
    assert failure.value.__cause__ is None and failure.value.__context__ is None


async def test_the_real_group_list_feeds_the_member_read(monkeypatch):
    def respond(request):
        return httpx.Response(200, json=[group([OWNER_ENTRY, ACCOUNT_ENTRY])])

    adapter = relay_adapter(real_bridge(monkeypatch, respond))

    assert await adapter.read_relay_members() == frozenset({OWNER, ACCOUNT})


# --- The send form: one place turns the configured id into the bridge's ----------


async def test_a_relay_send_reaches_the_bridge_in_its_group_send_form(monkeypatch):
    bodies = []

    def respond(request):
        import json

        bodies.append((request.method, request.url.path, json.loads(request.content)))
        return httpx.Response(200, json=[{"timestamp": "1761830400000"}])

    adapter = relay_adapter(real_bridge(monkeypatch, respond))
    await verify_relay(adapter)

    outcome, reference = await adapter.send_relay(TEXT)

    assert outcome is base.SendOutcome.DELIVERED and reference is not None
    assert bodies == [
        ("POST", "/v2/send", {"message": TEXT, "number": ACCOUNT, "recipients": [SEND_ID]})
    ]


async def test_a_direct_reply_still_goes_to_the_owner_as_configured(monkeypatch):
    bodies = []

    def respond(request):
        import json

        bodies.append(json.loads(request.content))
        return httpx.Response(200, json=[{"timestamp": "1761830400000"}])

    adapter = relay_adapter(real_bridge(monkeypatch, respond))
    await verify_relay(adapter)

    assert await adapter.send("direct answer") is base.SendOutcome.DELIVERED
    assert bodies == [{"message": "direct answer", "number": ACCOUNT, "recipients": [OWNER]}]


async def test_the_adapter_names_the_group_by_its_configured_id_and_never_as_a_person():
    class Recording(FakeBridge):
        def __init__(self):
            super().__init__()
            self.person_sends = []

        async def send(self, recipient, text, **kwargs):
            self.person_sends.append(recipient)
            return await FakeBridge.send(self, recipient, text, **kwargs)

        async def send_group(self, group_id, text):
            self.group_sends.append((group_id, text))
            return await FakeBridge.send(self, group_id, text)

    bridge = Recording()
    adapter = relay_adapter(bridge)
    await verify_relay(adapter)

    await adapter.send_relay(TEXT)
    await adapter.send("direct answer")

    assert bridge.group_sends == [(GROUP_ID, TEXT)]
    assert bridge.person_sends == [OWNER]
