"""Signal conversion and relay sends (pam-group-relay tasks 2.5 and 2.6)."""

from __future__ import annotations

import asyncio
import copy
import logging
from contextlib import aclosing

import pytest

from henk.channel import base
from henk.channel.allowlist import AllowlistFilter
from henk.channel.signal import SignalAdapter, SignalBridgeError
from henk.config import RelayConfig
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


def group_text(text=TEXT, *, sender=OWNER, group_id=GROUP_ID):
    return {
        "envelope": {
            "sourceUuid": sender,
            "timestamp": MESSAGE_TS,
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
