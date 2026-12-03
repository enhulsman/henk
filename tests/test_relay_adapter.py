"""Signal conversion and relay sends (pam-group-relay tasks 2.5 and 2.6)."""

from __future__ import annotations

import asyncio
import copy
import logging
from contextlib import aclosing

import httpx
import pytest

from henk.channel import base
from henk.channel.allowlist import AllowlistFilter
from henk.channel.signal import SignalAdapter, SignalBridgeError, SignalCliRestBridge, _mint_sent_ref
from henk.config import RelayConfig
from henk.relay.membership import RelayMembership
from tests.conftest import FakeBridge

GROUP_ID = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
OWNER = "00000000-0000-4000-8000-000000000000"
ACCOUNT = "+31600000000"
EXTRA_MEMBER = "extra-member-placeholder"
STRANGER = "stranger-placeholder"
MESSAGE_TS = 1761830500123
TARGET_TS = 1761830400123
TEXT = "relay text canary"
EMOJI = "\U0001f44d\U0001f3fd"
SIGNAL_LOGGER = "henk.channel.signal"


def relay_adapter(bridge, *, owner=OWNER, account=ACCOUNT, members=None, **options):
    relay = RelayConfig("pam", GROUP_ID, (owner,) if members is None else members)
    return SignalAdapter(bridge, owner=owner, account=account, relay=relay, **options)


async def verify_relay(adapter, **options):
    async def read():
        return frozenset({OWNER, ACCOUNT})

    async def alert(_line):
        pytest.fail("the scripted roster should match")

    membership = RelayMembership((OWNER,), account=ACCOUNT, read=read, alert=alert, **options)
    adapter.attach_relay_membership(membership)
    assert await membership.startup()
    return membership


def group_text(text=TEXT, *, sender=OWNER, group_id=GROUP_ID):
    return {
        "envelope": {
            "sourceUuid": sender,
            "timestamp": MESSAGE_TS + 70,
            "dataMessage": {
                "message": text,
                "timestamp": MESSAGE_TS,
                "groupInfo": {"groupId": group_id},
            },
        },
    }


def group_reaction(*, sender=OWNER, target_author=ACCOUNT, removed=False):
    raw = group_text(None, sender=sender)
    raw["envelope"]["dataMessage"]["reaction"] = {
        "emoji": EMOJI,
        "isRemove": removed,
        "targetAuthorNumber": target_author,
        "targetSentTimestamp": TARGET_TS,
    }
    return raw


def assert_relay_type(item, name):
    # Resolve the new types at assertion time so this tests-first file collects.
    expected = getattr(base, name, None)
    assert expected is not None, f"channel.base is missing {name}"
    assert isinstance(item, expected)
    assert not isinstance(item, (base.InboundMessage, base.InboundReaction))


async def first_item(adapter):
    async with aclosing(adapter.messages()) as messages:
        return await asyncio.wait_for(anext(messages), 2)


def assert_dropped(item, owner=OWNER):
    # Existing group traffic can still be converted before the allowlist drops it.
    # None also represents an item that conversion discarded outright.
    if item is not None:
        assert isinstance(item, (base.InboundMessage, base.InboundReaction))
        assert AllowlistFilter(owner).allows(item) is False


def assert_malformed_drop(item, caplog, *canaries):
    assert item is None
    assert [(record.name, record.getMessage()) for record in caplog.records] == [
        (SIGNAL_LOGGER, "dropped malformed Signal envelope"),
    ]
    for record in caplog.records:
        for canary in canaries:
            assert canary not in record.getMessage()
            assert canary not in repr(record.__dict__)


async def test_owner_group_text_yields_a_relay_message_only():
    bridge = FakeBridge([group_text()], hold_open=True)
    adapter = relay_adapter(bridge)
    item = await first_item(adapter)
    assert_relay_type(item, "RelayMessage")
    assert item.text == TEXT
    assert item.timestamp == MESSAGE_TS
    assert item.channel_ref
    assert TEXT not in repr(item)
    assert bridge.ack_attempts == []

    assert await adapter.acknowledge(item.channel_ref) is True
    assert bridge.receipts == [(OWNER, MESSAGE_TS)]
    assert bridge.sends == []


@pytest.mark.parametrize("sender", [STRANGER, EXTRA_MEMBER], ids=["stranger", "extra-member"])
def test_non_owner_text_in_the_relay_group_is_dropped(sender, caplog):
    bridge = FakeBridge()
    adapter = relay_adapter(bridge, members=(OWNER, EXTRA_MEMBER))
    raw = group_text(sender=sender)
    raw["envelope"]["source"] = OWNER  # The matching fallback must not override sourceUuid.
    with caplog.at_level(logging.INFO):
        assert_dropped(adapter._convert(raw))
    assert bridge.send_attempts == []
    assert any(sender in record.getMessage() for record in caplog.records)
    assert TEXT not in caplog.text


def test_owner_text_in_another_group_is_dropped(caplog):
    adapter = relay_adapter(FakeBridge())
    with caplog.at_level(logging.WARNING, logger="henk.channel.allowlist"):
        assert_dropped(adapter._convert(group_text(group_id="g1")))
    assert any("dropped group message" in record.getMessage() for record in caplog.records)
    assert TEXT not in caplog.text


@pytest.mark.parametrize("sync_copy", [False, True], ids=["own-send", "sync-copy"])
def test_henks_own_group_sends_are_not_relayed(sync_copy, caplog):
    adapter = relay_adapter(FakeBridge())
    raw = group_text(sender=ACCOUNT)
    if sync_copy:
        env = raw["envelope"]
        env["syncMessage"] = {"sentMessage": env.pop("dataMessage")}
    with caplog.at_level(logging.INFO):
        assert_dropped(adapter._convert(raw))
    assert any("drop" in record.getMessage().lower() for record in caplog.records)
    assert TEXT not in caplog.text


@pytest.mark.parametrize(
    "group_info",
    [GROUP_ID, [], None, {"groupId": [GROUP_ID]}],
    ids=["string", "list", "null", "non-string-id"],
)
async def test_malformed_group_data_is_dropped_and_the_next_dm_is_answered(group_info, caplog):
    malformed = group_text()
    malformed["envelope"]["dataMessage"]["groupInfo"] = group_info
    direct = group_text("direct question")
    del direct["envelope"]["dataMessage"]["groupInfo"]
    bridge = FakeBridge([malformed, direct], hold_open=True)
    adapter = relay_adapter(bridge)

    with caplog.at_level(logging.DEBUG, logger=SIGNAL_LOGGER):
        item = await first_item(adapter)
    assert isinstance(item, base.InboundMessage)
    assert item.is_group is False
    assert item.text == "direct question"
    assert AllowlistFilter(OWNER).allows(item)
    assert await adapter.send("direct answer") is base.SendOutcome.DELIVERED
    assert bridge.sends == [(OWNER, "direct answer")]
    assert any(record.name == SIGNAL_LOGGER for record in caplog.records)
    assert TEXT not in caplog.text


@pytest.mark.parametrize(
    "sender", [OWNER, EXTRA_MEMBER, STRANGER], ids=["owner", "member", "stranger"]
)
def test_group_update_becomes_a_content_free_membership_notice(sender):
    # Whoever changed the group, the roster has to be checked again: an update by
    # someone outside the configured members is the case that matters most.
    adapter = relay_adapter(FakeBridge(), members=(OWNER, EXTRA_MEMBER))
    raw = group_text(None, sender=sender)
    raw["envelope"]["dataMessage"]["groupInfo"]["type"] = "UPDATE"
    item = adapter._convert(raw)
    assert_relay_type(item, "RelayMembershipChanged")
    assert item == base.RelayMembershipChanged()


@pytest.mark.parametrize("group_id", ["g1", GROUP_ID], ids=["other-group", "relay-id"])
def test_unconfigured_adapter_still_drops_every_group(group_id, caplog):
    bridge = FakeBridge()
    adapter = SignalAdapter(bridge, owner=OWNER, account=ACCOUNT)
    with caplog.at_level(logging.WARNING, logger="henk.channel.allowlist"):
        assert_dropped(adapter._convert(group_text(group_id=group_id)))
    assert any("dropped group message" in record.getMessage() for record in caplog.records)
    assert bridge.send_attempts == []


async def test_relay_send_reaches_only_the_configured_group():
    bridge = FakeBridge()
    adapter = relay_adapter(bridge)
    await verify_relay(adapter)
    outcome, _ = await adapter.send_relay(TEXT)
    assert outcome is base.SendOutcome.DELIVERED
    assert bridge.sends == [(GROUP_ID, TEXT)]


async def test_owner_group_reaction_carries_emoji_timestamp_and_target_reference():
    bridge = FakeBridge()
    bridge.send_results = [TARGET_TS]
    adapter = relay_adapter(bridge)
    prompt = await adapter.send_prompt(base.ApprovalPrompt("Approve a test", "test", ()))
    item = adapter._convert(group_reaction())
    assert_relay_type(item, "RelayReaction")
    assert item.emoji == EMOJI
    assert item.timestamp == MESSAGE_TS
    assert prompt.ref is not None
    assert item.target_ref == prompt.ref
    assert EMOJI not in repr(item)


@pytest.mark.parametrize(
    "options",
    [{"removed": True}, {"target_author": OWNER}, {"sender": EXTRA_MEMBER}, {"sender": STRANGER}],
    ids=["removed", "owners-own-message", "extra-member", "stranger"],
)
def test_other_group_reactions_are_dropped(options, caplog):
    bridge = FakeBridge()
    adapter = relay_adapter(bridge, members=(OWNER, EXTRA_MEMBER))
    with caplog.at_level(logging.INFO):
        assert_dropped(adapter._convert(group_reaction(**options)))
    assert bridge.send_attempts == []
    assert EMOJI not in caplog.text


@pytest.mark.parametrize("timestamp", [TARGET_TS, str(TARGET_TS), None], ids=["int", "string", "absent"])
async def test_relay_send_reference_matches_prompt_reference_for_the_same_timestamp(timestamp):
    bridge = FakeBridge()
    bridge.send_results = [TARGET_TS, timestamp]
    adapter = relay_adapter(bridge)
    await verify_relay(adapter)
    prompt = await adapter.send_prompt(base.ApprovalPrompt("Approve a test", "test", ()))

    outcome, ref = await adapter.send_relay(TEXT)

    assert outcome is base.SendOutcome.DELIVERED
    assert prompt.ref is not None
    if timestamp is None:
        assert ref is None
    else:
        assert ref == prompt.ref


async def test_failed_relay_send_retries_without_sending_a_failure_notice():
    bridge = FakeBridge()
    bridge.send_faults = [SignalBridgeError("bridge refused")] * 3

    async def no_delay(_):
        pass

    adapter = relay_adapter(bridge, sleep=no_delay)
    await verify_relay(adapter)
    outcome, ref = await adapter.send_relay(TEXT)
    assert outcome is base.SendOutcome.FAILED
    assert ref is None
    assert [(call["recipient"], call["text"]) for call in bridge.send_attempts] == [
        (GROUP_ID, TEXT)
    ] * 3
    assert bridge.sends == []


async def test_relay_send_waits_for_the_entire_direct_reply():
    reply_started = asyncio.Event()
    release_reply = asyncio.Event()

    class HoldingBridge(FakeBridge):
        async def send(self, recipient, text, **kwargs):
            sent = await super().send(recipient, text, **kwargs)
            if (recipient, text) == (OWNER, "aaaa"):
                reply_started.set()
                await release_reply.wait()
            return sent

    bridge = HoldingBridge()
    adapter = relay_adapter(bridge, safe_length=4)
    await verify_relay(adapter)
    reply = asyncio.create_task(adapter.send("aaaabbbb"))
    relay = None
    try:
        await asyncio.wait_for(reply_started.wait(), 2)
        relay = asyncio.create_task(adapter.send_relay("ccccdddd"))
        await asyncio.sleep(0)
        assert bridge.sends == [(OWNER, "aaaa")]
        assert not relay.done()
        release_reply.set()
        direct_outcome, (relay_outcome, _) = await asyncio.wait_for(
            asyncio.gather(reply, relay), 2
        )
        assert direct_outcome is relay_outcome is base.SendOutcome.DELIVERED
        assert bridge.sends == [
            (OWNER, "aaaa"),
            (OWNER, "bbbb"),
            (GROUP_ID, "cccc"),
            (GROUP_ID, "dddd"),
        ]
    finally:
        tasks = [reply] if relay is None else [reply, relay]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def assert_not_relayable(raw):
    adapter = relay_adapter(FakeBridge())
    item = adapter._convert(raw)
    assert_relay_type(item, "NotRelayable")
    assert item == base.NotRelayable()


def test_photo_with_a_caption_is_not_relayable():
    raw = group_text()
    raw["envelope"]["dataMessage"]["attachments"] = [{"contentType": "image/jpeg"}]
    assert_not_relayable(raw)


def test_long_text_attachment_with_a_short_body_is_not_relayable():
    raw = group_text()
    raw["envelope"]["dataMessage"]["attachments"] = [{"contentType": "text/x-signal-plain"}]
    assert_not_relayable(raw)


def test_edit_message_is_not_relayable():
    raw = group_text()
    env = raw["envelope"]
    env["editMessage"] = {
        "targetSentTimestamp": TARGET_TS,
        "dataMessage": env.pop("dataMessage"),
    }
    assert_not_relayable(raw)


def test_remote_delete_is_not_relayable_even_with_a_body():
    raw = group_text()
    raw["envelope"]["dataMessage"]["remoteDelete"] = {"timestamp": TARGET_TS}
    assert_not_relayable(raw)


def test_sticker_is_not_relayable_even_with_a_body():
    raw = group_text()
    raw["envelope"]["dataMessage"]["sticker"] = {"stickerId": 1}
    assert_not_relayable(raw)


def test_bodiless_message_is_not_relayable():
    assert_not_relayable(group_text(None))


def test_1900_utf8_bytes_without_an_attachment_are_not_relayable():
    text = "\U0001f411" * 475
    assert len(text.encode("utf-8")) == 1900
    assert_not_relayable(group_text(text))


def test_reaction_to_the_owners_own_message_does_not_yield_a_not_relayable_notice(caplog):
    bridge = FakeBridge()
    adapter = relay_adapter(bridge)
    raw = group_reaction(target_author=OWNER)
    with caplog.at_level(logging.INFO):
        assert_dropped(adapter._convert(raw))
    assert bridge.send_attempts == []
    assert any("drop" in record.getMessage().lower() and "reaction" in record.getMessage().lower()
               for record in caplog.records)
    assert EMOJI not in caplog.text


def test_quoting_reply_relays_only_its_own_text():
    raw = group_text("and this one?")
    raw["envelope"]["dataMessage"]["quote"] = {
        "id": TARGET_TS,
        "authorNumber": ACCOUNT,
        "text": "quoted text canary",
    }
    adapter = relay_adapter(FakeBridge())
    item = adapter._convert(raw)
    assert_relay_type(item, "RelayMessage")
    assert item.text == "and this one?"


def _data(**changes):
    def apply(raw):
        raw["envelope"]["dataMessage"].update(changes)
        return raw

    return apply


def _as_edit(raw):
    env = raw["envelope"]
    env["editMessage"] = {
        "targetSentTimestamp": TARGET_TS,
        "dataMessage": env.pop("dataMessage"),
    }
    return raw


#: Every kind of item that is a not-relayable notice when the owner sends it in the
#: relay group, keyed by the name used in the test ids.
NOT_PLAIN_TEXT = {
    "photo": _data(attachments=[{"contentType": "image/jpeg"}]),
    "long-text": _data(attachments=[{"contentType": "text/x-signal-plain"}]),
    "edit": _as_edit,
    "remote-delete": _data(remoteDelete={"timestamp": TARGET_TS}),
    "sticker": _data(sticker={"stickerId": 1}),
    "bodiless": _data(message=None),
    "too-long": _data(message="\U0001f411" * 475),
}


@pytest.mark.parametrize(
    "sender", [STRANGER, EXTRA_MEMBER, ACCOUNT], ids=["stranger", "extra-member", "henk"]
)
@pytest.mark.parametrize("kind", NOT_PLAIN_TEXT)
def test_a_non_owner_item_in_the_relay_group_yields_no_notice(kind, sender, caplog):
    # A not-relayable notice carries no sender, so conversion is the only place that
    # can keep anyone but the owner from making Henk speak in the group.
    raw = NOT_PLAIN_TEXT[kind](group_text(sender=sender))
    adapter = relay_adapter(FakeBridge(), members=(OWNER, EXTRA_MEMBER))
    with caplog.at_level(logging.INFO):
        assert_dropped(adapter._convert(raw))
    assert TEXT not in caplog.text


@pytest.mark.parametrize("where", ["other-group", "direct"])
@pytest.mark.parametrize("kind", [*NOT_PLAIN_TEXT, "plain-text"])
def test_owner_items_outside_the_relay_group_convert_as_without_a_relay(kind, where):
    # The relay branch is for the configured group alone: an owner photo, edit or
    # text in another group or in the direct conversation converts exactly as it
    # does with no relay configured.
    raw = group_text(group_id="g1")
    if where == "direct":
        del raw["envelope"]["dataMessage"]["groupInfo"]
    if kind in NOT_PLAIN_TEXT:
        raw = NOT_PLAIN_TEXT[kind](raw)
    unconfigured = SignalAdapter(FakeBridge(), owner=OWNER, account=ACCOUNT)
    expected = unconfigured._convert(copy.deepcopy(raw))
    assert expected is None or isinstance(expected, base.InboundMessage)

    assert relay_adapter(FakeBridge())._convert(raw) == expected


def test_a_group_update_for_another_group_is_no_membership_notice():
    raw = group_text(None, group_id="g1")
    raw["envelope"]["dataMessage"]["groupInfo"]["type"] = "UPDATE"
    assert relay_adapter(FakeBridge())._convert(raw) is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param('"' * 1800, "NotRelayable", id="quotes"),
        pytest.param("a" * 1800, "RelayMessage", id="text-cap"),
        pytest.param("a" * 1801, "NotRelayable", id="over-text-cap"),
        pytest.param("🐑" * 425, "RelayMessage", id="1700-utf8-bytes"),
    ],
)
def test_relay_text_must_fit_its_inbox_envelope(text, expected):
    item = relay_adapter(FakeBridge())._convert(group_text(text))
    assert_relay_type(item, expected)


@pytest.mark.parametrize("text", ["a" * 1800, "🐑" * 425], ids=["text-cap", "emoji"])
def test_accepted_relay_text_arrives_whole(text):
    item = relay_adapter(FakeBridge())._convert(group_text(text))
    assert_relay_type(item, "RelayMessage")
    assert item.text == text


@pytest.mark.parametrize("relay_shape", ["dataMessage", "editMessage"])
@pytest.mark.parametrize("same_text", [True, False], ids=["same-text", "different-texts"])
def test_conflicting_relay_message_shapes_are_dropped(relay_shape, same_text, caplog):
    direct_text = f"{TEXT} {EMOJI}"
    edit_text = direct_text if same_text else "distinct edit text canary"
    raw = group_text(direct_text)
    env = raw["envelope"]
    data = env["dataMessage"]
    edit_data = {**data, "message": edit_text}
    direct_data = data if relay_shape == "editMessage" else edit_data
    del direct_data["groupInfo"]
    env["editMessage"] = {"targetSentTimestamp": TARGET_TS, "dataMessage": edit_data}

    unconfigured = SignalAdapter(FakeBridge(), owner=OWNER, account=ACCOUNT)
    assert unconfigured._convert(copy.deepcopy(raw)) == base.InboundMessage(
        sender=OWNER,
        text=direct_text,
        timestamp=MESSAGE_TS / 1000.0,
        is_group=relay_shape == "dataMessage",
        channel_ref=str(MESSAGE_TS),
    )

    with caplog.at_level(logging.DEBUG):
        item = relay_adapter(FakeBridge())._convert(raw)
    assert_malformed_drop(item, caplog, TEXT, edit_text, EMOJI, GROUP_ID)


@pytest.mark.parametrize("sender_field", ["sourceUuid", "source"])
@pytest.mark.parametrize(
    "sender",
    [
        pytest.param({"text": TEXT, "emoji": EMOJI, "group": GROUP_ID}, id="object"),
        pytest.param([TEXT, EMOJI, GROUP_ID], id="list"),
    ],
)
@pytest.mark.parametrize("kind", ["text", "photo", "reaction"])
def test_malformed_relay_group_sender_is_dropped_before_the_allowlist(
    sender_field, sender, kind, caplog
):
    raw = group_reaction() if kind == "reaction" else group_text()
    env = raw["envelope"]
    if kind == "photo":
        env["dataMessage"]["attachments"] = [{"contentType": "image/jpeg"}]
    if sender_field == "source":
        del env["sourceUuid"]
    env[sender_field] = sender
    adapter = relay_adapter(FakeBridge())

    with caplog.at_level(logging.DEBUG):
        item = adapter._convert(raw)
        assert_dropped(item)

    for record in caplog.records:
        for canary in (TEXT, EMOJI, GROUP_ID):
            assert canary not in record.getMessage()
            assert canary not in repr(record.__dict__)
    assert item is None
    assert [(record.name, record.getMessage()) for record in caplog.records] == [
        (SIGNAL_LOGGER, "dropped malformed Signal envelope"),
    ]


@pytest.mark.parametrize("sender", [False, 0, [], {}], ids=["false", "zero", "list", "object"])
def test_falsy_malformed_source_uuid_cannot_fall_back_to_owner(sender, caplog):
    raw = group_text()
    raw["envelope"].update(sourceUuid=sender, source=OWNER)

    with caplog.at_level(logging.DEBUG):
        item = relay_adapter(FakeBridge())._convert(raw)
    assert_malformed_drop(item, caplog, TEXT, GROUP_ID)


@pytest.mark.parametrize("send_kind", ["relay", "prompt"])
@pytest.mark.parametrize("body_kind", ["long-timestamp", "nested-array"])
async def test_successful_bridge_send_with_garbage_timestamp_stays_delivered(
    send_kind, body_kind, monkeypatch
):
    requests = []

    def respond(request):
        requests.append(request)
        if body_kind == "nested-array":
            return httpx.Response(200, content="[" * 10_000 + "0" + "]" * 10_000)
        return httpx.Response(200, json=[{"timestamp": "9" * 5000}])

    bridge = SignalCliRestBridge(
        "http://signal.invalid", ACCOUNT, send_timeout=5, open_timeout=5
    )
    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(
        bridge, "_build_client", lambda: httpx.AsyncClient(transport=transport, timeout=5)
    )
    adapter = relay_adapter(bridge)

    if send_kind == "relay":
        await verify_relay(adapter)
        assert await adapter.send_relay(TEXT) == (base.SendOutcome.DELIVERED, None)
    else:
        prompt = await adapter.send_prompt(base.ApprovalPrompt("Approve a test", "test", ()))
        assert prompt == base.PromptSent(base.SendOutcome.DELIVERED, None)
    assert [(request.method, request.url.path) for request in requests] == [("POST", "/v2/send")]


def test_garbage_bridge_timestamp_cannot_mint_a_reference():
    assert _mint_sent_ref("9" * 5000) is None


async def test_acknowledge_refuses_a_garbage_timestamp_without_a_request():
    bridge = FakeBridge()
    assert await relay_adapter(bridge).acknowledge("9" * 5000) is False
    assert bridge.ack_attempts == []


@pytest.mark.parametrize("group_id", [None, "g1"], ids=["direct", "other-group"])
@pytest.mark.parametrize("field", ["message", "envelope"])
@pytest.mark.parametrize("bad_timestamp", ["not-a-timestamp", GROUP_ID, TEXT], ids=[
    "invalid", "group-id", "text",
])
def test_relay_configuration_preserves_malformed_dm_timestamp_behavior(
    group_id, field, bad_timestamp
):
    raw = group_text("direct question", group_id=group_id)
    env = raw["envelope"]
    data = env["dataMessage"]
    if group_id is None:
        del data["groupInfo"]
    if field == "envelope":
        del data["timestamp"]
        env["timestamp"] = bad_timestamp
    else:
        data["timestamp"] = bad_timestamp
    unconfigured = SignalAdapter(FakeBridge(), owner=OWNER, account=ACCOUNT)
    with pytest.raises(ValueError) as expected:
        unconfigured._convert(copy.deepcopy(raw))
    with pytest.raises(type(expected.value)) as caught:
        relay_adapter(FakeBridge())._convert(raw)
    assert type(caught.value) is type(expected.value)
    assert str(caught.value) == str(expected.value)


@pytest.mark.parametrize("kind", ["non-owner-text", "removed-owner-reaction"])
@pytest.mark.parametrize("field", ["message", "envelope"])
@pytest.mark.parametrize("bad_timestamp", [GROUP_ID, TEXT], ids=["group-id", "text"])
def test_unclaimed_relay_group_conversion_errors_are_dropped(
    kind, field, bad_timestamp, caplog, monkeypatch
):
    is_reaction = kind == "removed-owner-reaction"
    raw = group_reaction(removed=True) if is_reaction else group_text(sender=STRANGER)
    adapter = relay_adapter(FakeBridge())
    well_formed = adapter._convert(copy.deepcopy(raw))
    assert isinstance(well_formed, base.InboundReaction if is_reaction else base.InboundMessage)
    assert well_formed.is_group is True
    assert AllowlistFilter(OWNER).allows(well_formed) is False
    caplog.clear()

    env = raw["envelope"]
    data = env["dataMessage"]
    if field == "envelope":
        del data["timestamp"]
        env["timestamp"] = bad_timestamp
    else:
        data["timestamp"] = bad_timestamp
    reaction_attempts = []
    if is_reaction:
        # Ordinary reactions ignore these timestamps. Inject the same conversion
        # failure as for text at the ordinary reaction boundary.
        def read_reaction_timestamp(env, data, reaction):
            timestamp = data.get("timestamp") or env["timestamp"]
            reaction_attempts.append(timestamp)
            float(timestamp)
            pytest.fail("expected an invalid timestamp")

        monkeypatch.setattr(adapter, "_convert_reaction", read_reaction_timestamp)

    with caplog.at_level(logging.DEBUG):
        item = adapter._convert(raw)
    assert_malformed_drop(item, caplog, GROUP_ID, TEXT, EMOJI)
    if is_reaction:
        assert reaction_attempts == [bad_timestamp]


@pytest.mark.parametrize(("timestamp", "reference"), [
    (2**63 - 1, str(2**63 - 1)),
    (2**63, None),
], ids=["maximum", "above-maximum"])
def test_inbound_reference_range_with_no_relay(timestamp, reference):
    raw = group_text("direct question")
    data = raw["envelope"]["dataMessage"]
    del data["groupInfo"]
    data["timestamp"] = timestamp

    adapter = SignalAdapter(FakeBridge(), owner=OWNER, account=ACCOUNT)
    item = adapter._convert(raw)

    assert isinstance(item, base.InboundMessage)
    assert item.is_group is False
    assert item.channel_ref == reference


def test_removed_owner_reaction_is_a_group_reaction_dropped_without_emoji(caplog):
    adapter = relay_adapter(FakeBridge())
    with caplog.at_level(logging.DEBUG):
        item = adapter._convert(group_reaction(removed=True))
        assert isinstance(item, base.InboundReaction)
        assert item.is_group is True
        assert item.removed is True
        assert AllowlistFilter(OWNER).allows(item) is False

    assert any(
        record.name == "henk.channel.allowlist" and "dropped group reaction" in record.getMessage()
        for record in caplog.records
    )
    assert all(EMOJI not in record.getMessage() for record in caplog.records)


async def test_second_adapter_sends_only_to_its_own_configured_group():
    second_group = "BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB="
    bridge = FakeBridge()
    first = relay_adapter(bridge)
    second = SignalAdapter(
        bridge,
        owner=OWNER,
        account=ACCOUNT,
        relay=RelayConfig("pam", second_group, (OWNER,)),
    )

    await verify_relay(first)
    await verify_relay(second)
    assert (await first.send_relay("first adapter"))[0] is base.SendOutcome.DELIVERED
    assert (await second.send_relay("second adapter"))[0] is base.SendOutcome.DELIVERED
    assert [(call["recipient"], call["text"]) for call in bridge.send_attempts] == [
        (GROUP_ID, "first adapter"),
        (second_group, "second adapter"),
    ]


async def test_send_relay_without_a_relay_makes_no_bridge_request():
    bridge = FakeBridge()
    adapter = SignalAdapter(bridge, owner=OWNER, account=ACCOUNT)

    assert await adapter.send_relay(TEXT) == (base.SendOutcome.FAILED, None)
    assert bridge.send_attempts == []
    assert bridge.ack_attempts == []


async def test_partial_relay_send_returns_second_reference_and_logs_no_chunk_text(caplog):
    first, second, third = "f1r5", "s3c0", "th1d"
    bridge = FakeBridge()
    bridge.send_results = [MESSAGE_TS, TARGET_TS]
    bridge.send_faults = [None, None] + [SignalBridgeError(f"rejected {third}")] * 3
    adapter = relay_adapter(bridge, safe_length=4, sleep=lambda _: asyncio.sleep(0))
    await verify_relay(adapter)

    with caplog.at_level(logging.DEBUG):
        outcome, reference = await adapter.send_relay(first + second + third)

    assert (outcome, reference) == (base.SendOutcome.PARTIAL, str(TARGET_TS))
    assert bridge.sends == [(GROUP_ID, first), (GROUP_ID, second)]
    assert [(call["recipient"], call["text"]) for call in bridge.send_attempts] == [
        (GROUP_ID, first), (GROUP_ID, second), *([(GROUP_ID, third)] * 3),
    ]
    for record in caplog.records:
        for text in (first, second, third):
            assert text not in record.getMessage()
            assert text not in repr(record.__dict__)


async def test_direct_reply_waits_for_the_entire_relay_send():
    relay_started = asyncio.Event()
    release_relay = asyncio.Event()

    class HoldingBridge(FakeBridge):
        async def send(self, recipient, text, **kwargs):
            sent = await super().send(recipient, text, **kwargs)
            if (recipient, text) == (GROUP_ID, "aaaa"):
                relay_started.set()
                await release_relay.wait()
            return sent

    bridge = HoldingBridge()
    adapter = relay_adapter(bridge, safe_length=4)
    await verify_relay(adapter)
    relay = asyncio.create_task(adapter.send_relay("aaaabbbb"))
    reply = None
    try:
        await asyncio.wait_for(relay_started.wait(), 2)
        reply = asyncio.create_task(adapter.send("ccccdddd"))
        await asyncio.sleep(0)
        assert bridge.sends == [(GROUP_ID, "aaaa")]
        assert not reply.done()
        release_relay.set()
        (relay_outcome, _), direct_outcome = await asyncio.wait_for(
            asyncio.gather(relay, reply), 2
        )
        assert direct_outcome is relay_outcome is base.SendOutcome.DELIVERED
        assert bridge.sends == [
            (GROUP_ID, "aaaa"),
            (GROUP_ID, "bbbb"),
            (OWNER, "cccc"),
            (OWNER, "dddd"),
        ]
    finally:
        tasks = [relay] if reply is None else [relay, reply]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.parametrize("source_uuid", [None, ""], ids=["null", "empty"])
def test_an_absent_source_uuid_falls_back_to_source_as_ordinary_conversion_does(source_uuid):
    raw = group_text()
    raw["envelope"]["sourceUuid"] = source_uuid
    raw["envelope"]["source"] = OWNER

    assert_relay_type(relay_adapter(FakeBridge())._convert(raw), "RelayMessage")


def test_a_null_sender_in_the_relay_group_is_no_relay_item_and_no_malformed_drop(caplog):
    raw = group_text()
    raw["envelope"]["sourceUuid"] = None
    raw["envelope"]["source"] = None

    with caplog.at_level(logging.DEBUG):
        item = relay_adapter(FakeBridge())._convert(raw)

    assert isinstance(item, base.InboundMessage)
    assert item.is_group is True
    assert AllowlistFilter(OWNER).allows(item) is False
    assert all(
        record.getMessage() != "dropped malformed Signal envelope" for record in caplog.records
    )


def test_an_edit_beside_a_null_data_message_is_still_a_not_relayable_notice():
    raw = _as_edit(group_text())
    raw["envelope"]["dataMessage"] = None
    assert_not_relayable(raw)


def test_a_null_edit_member_beside_a_relay_group_text_is_still_a_relay_message():
    raw = group_text()
    raw["envelope"]["editMessage"] = None
    assert_relay_type(relay_adapter(FakeBridge())._convert(raw), "RelayMessage")


@pytest.mark.parametrize("direct_shape", ["dataMessage", "editMessage"])
def test_a_direct_message_beside_a_relay_group_sync_copy_is_dropped(direct_shape, caplog):
    raw = group_text()
    env = raw["envelope"]
    data = env.pop("dataMessage")
    env["syncMessage"] = {"sentMessage": copy.deepcopy(data)}
    del data["groupInfo"]
    if direct_shape == "dataMessage":
        env["dataMessage"] = data
    else:
        env["editMessage"] = {"targetSentTimestamp": TARGET_TS, "dataMessage": data}

    with caplog.at_level(logging.DEBUG):
        item = relay_adapter(FakeBridge())._convert(raw)
    assert_malformed_drop(item, caplog, TEXT, GROUP_ID)


def test_a_relay_group_text_beside_a_direct_sync_copy_is_dropped(caplog):
    raw = group_text()
    env = raw["envelope"]
    sent = copy.deepcopy(env["dataMessage"])
    del sent["groupInfo"]
    env["syncMessage"] = {"sentMessage": sent}

    with caplog.at_level(logging.DEBUG):
        item = relay_adapter(FakeBridge())._convert(raw)
    assert_malformed_drop(item, caplog, TEXT, GROUP_ID)


def test_three_message_shapes_with_only_the_sync_copy_in_the_relay_group_are_dropped(caplog):
    raw = group_text()
    env = raw["envelope"]
    data = env["dataMessage"]
    env["syncMessage"] = {"sentMessage": copy.deepcopy(data)}
    del data["groupInfo"]
    env["editMessage"] = {"targetSentTimestamp": TARGET_TS, "dataMessage": copy.deepcopy(data)}

    with caplog.at_level(logging.DEBUG):
        item = relay_adapter(FakeBridge())._convert(raw)
    assert_malformed_drop(item, caplog, TEXT, GROUP_ID)


def test_a_null_sync_member_beside_a_relay_group_text_is_still_a_relay_message():
    raw = group_text()
    raw["envelope"]["syncMessage"] = None

    item = relay_adapter(FakeBridge())._convert(raw)
    assert_relay_type(item, "RelayMessage")
    assert item.text == TEXT


@pytest.mark.parametrize("configured", [False, True], ids=["no-relay", "relay"])
def test_a_malformed_dm_timestamp_keeps_the_diagnostic_it_has_always_had(configured):
    raw = group_text("direct question")
    data = raw["envelope"]["dataMessage"]
    del data["groupInfo"]
    data["timestamp"] = "not-a-timestamp"
    adapter = (
        relay_adapter(FakeBridge())
        if configured
        else SignalAdapter(FakeBridge(), owner=OWNER, account=ACCOUNT)
    )

    with pytest.raises(ValueError) as caught:
        adapter._convert(raw)
    assert str(caught.value) == "could not convert string to float: 'not-a-timestamp'"
