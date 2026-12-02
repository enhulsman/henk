"""Signal adapter over signal-cli-rest-api (json-rpc mode).

This is the ONLY module that may know Signal specifics: the bridge wire format,
Henk's account number, and signal-cli-rest-api endpoints. Everything above it
speaks the channel-neutral contract in ``henk.channel.base``.

The transport is injected as a ``SignalBridge`` so the adapter's conversion,
backoff, and splitting logic are testable without a live bridge or a websocket
library. The default bridge (``SignalCliRestBridge``) is deployment wiring and
lazily imports its websocket dependency.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from contextlib import aclosing, nullcontext
from typing import TYPE_CHECKING, AsyncIterator, Awaitable, Callable, Protocol, TypeVar

from henk.channel.base import (
    DEFAULT_SAFE_LENGTH,
    ApprovalPrompt,
    InboundMessage,
    InboundReaction,
    NotRelayable,
    PromptOutcome,
    PromptSent,
    RelayMembershipChanged,
    RelayMessage,
    RelayReaction,
    SendOutcome,
    split_message,
)
from henk.relay.envelope import inbox_text_fits
from henk.relay.membership import RelayMembership, RelaySendBlocked

if TYPE_CHECKING:
    from henk.config import RelayConfig

logger = logging.getLogger("henk.channel.signal")

_T = TypeVar("_T")
_MAX_SIGNAL_TIMESTAMP = 2**63 - 1
_MAX_TIMESTAMP_DIGITS = len(str(_MAX_SIGNAL_TIMESTAMP))

#: The adapter's standing owner-facing notice for a reply that was cut off. Only
#: correct for the reply path — a proactive send's notice is its caller's, since
#: the adapter cannot know what was being sent (design D2).
REPLY_FAILURE_NOTICE = "[⚠ part of this reply could not be delivered]"

#: How often the working indicator's start is re-asserted, in seconds, measured
#: from each start's ISSUE time (owner-acknowledgement design D4). A property of
#: Signal's clients, not a Henk policy knob: they expire a typing indicator about
#: 15 s after the last start. At 7 s, one lost refresh leaves at most 2 × 7 = 14 s
#: between the last successful start and the next one issued, still under the
#: expiry; at 8 s the same loss would leave 16 s and the indicator would drop.
#: The config loader caps `signal.acknowledge_timeout_seconds` at this value,
#: which is what keeps that arithmetic true when a refresh hangs.
TYPING_REFRESH_SECONDS = 7.0

# --- Approval prompt rendering (approval-reactions D5) -------------------------
#
# The bridge's styled text mode (`TextstyleParser`, bridge 0.101; see the change's
# notes/bridge-facts.md): `**bold**`, `*italic*`, `~strike~`, `||spoiler||` and
# `` `monospace` ``. A single backslash immediately before a styling character is
# swallowed and makes that character literal; any other backslash is literal; a
# backslash cannot itself be escaped. Everything below follows from those rules.

#: The approval prompt's footer, the owner's sentence verbatim.
PROMPT_FOOTER = (
    "React \U0001F44D to approve or \U0001F44E to deny, or reply yes / no. "
    "Any other message cancels it."
)
PROMPT_HEADER = "Approval needed"
#: Shown in place of the argument lines for an action that takes none.
NO_ARGUMENTS_LINE = "(no arguments)"
#: Every character the styled parser treats as a marker.
STYLE_CHARACTERS = "*`|~"
#: Placed before a styling character to make it literal. ONE backslash in the
#: decoded string: "two backslashes" in the bridge's doc is the JSON source form.
#: One constant, so the live crafted-value check (task 7.2) can correct it in one
#: place.
STYLE_ESCAPE = "\\"
#: The visible stand-in for every backslash in styled content. A content backslash
#: cannot be shown as itself: before a styling character the parser swallows it,
#: and a value ending in one would escape its own closing backtick.
BACKSLASH_STAND_IN = "\N{REVERSE SOLIDUS OPERATOR}"
#: Around every value in the unstyled form, and stripped from every value in both
#: forms so none can close its own quoting.
UNSTYLED_DELIMITERS = ("<<<", ">>>")


class SignalBridgeError(Exception):
    """Raised by a bridge when signal-cli-rest-api is unreachable or errors."""


class SignalBridge(Protocol):
    """Minimal transport contract the adapter depends on."""

    def receive(self) -> AsyncIterator[dict]:
        """Yield raw signal-cli-rest-api envelopes. May raise SignalBridgeError."""
        ...

    async def send(
        self,
        recipient: str,
        text: str,
        *,
        styled: bool = False,
        edit_timestamp: int | None = None,
    ) -> int | None:
        """Send one message. May raise SignalBridgeError.

        ``styled`` selects the bridge's styled text mode, ``edit_timestamp`` makes
        the send an edit of the message sent at that timestamp, and the return
        value is the response's sent timestamp as an int (``None`` when the bridge
        reported none). The adapter's minting still tolerates a decimal string.
        """
        ...

    async def send_group(self, group_id: str, text: str) -> int | None:
        """Send one plain message to the group an envelope names ``group_id``.

        The bridge owns the translation to its own send form. Same errors and
        return value as ``send``.
        """
        ...

    async def list_groups(self) -> object:
        """Return the bridge's decoded list of the account's groups, members
        expanded where the bridge can. May raise SignalBridgeError, whose text
        carries nothing of the response."""
        ...

    async def send_receipt(self, recipient: str, timestamp: int) -> None:
        """Send a ``read`` receipt for the message sent at ``timestamp``.

        May raise SignalBridgeError. Single attempt, unbounded here: the bound is
        applied by cancellation outside this module (owner-acknowledgement D6).
        """
        ...

    async def start_typing(self, recipient: str) -> None:
        """Start (or re-assert) the typing indicator. May raise SignalBridgeError."""
        ...

    async def stop_typing(self, recipient: str) -> None:
        """Stop the typing indicator. May raise SignalBridgeError."""
        ...


class SignalAdapter:
    """Adapts a ``SignalBridge`` to the channel-neutral ``ChannelAdapter``."""

    def __init__(
        self,
        bridge: SignalBridge,
        *,
        account: str,
        owner: str,
        safe_length: int = DEFAULT_SAFE_LENGTH,
        backoff_base: float = 1.0,
        max_backoff: float = 30.0,
        max_send_attempts: int = 3,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        styled_prompts: bool = False,
        relay: RelayConfig | None = None,
    ) -> None:
        self._bridge = bridge
        #: Prompts and their edits in styled text (approval-reactions D5). Fixed for
        #: the adapter's life, which is what makes an edit render in the mode its
        #: prompt was sent in: configuration loads at start, and a pending approval
        #: does not survive a restart.
        self._styled_prompts = styled_prompts
        self._account = account
        self._owner = owner
        self._relay = relay
        self._relay_probe: tuple[RelayConfig, RelayMembership] | None = None
        self._relay_membership: RelayMembership | None = None
        self._safe_length = safe_length
        self._backoff_base = backoff_base
        self._max_backoff = max_backoff
        self._max_send_attempts = max_send_attempts
        self._sleep = sleep
        #: Serializes outbound send sequences (reminder-delivery design D6). Chunks
        #: of concurrent senders could interleave before this existed — harmless
        #: while the only cross-task sender emitted a single-chunk notice, and a real
        #: defect the moment the reminder scheduler became a second multi-chunk
        #: sender.
        #:
        #: **Instance state, and that is load-bearing wiring.** A second
        #: `SignalAdapter` over the same bridge would satisfy every serialization
        #: test while serializing nothing, so the scheduler must be handed the SAME
        #: adapter the agent core holds (asserted where the runtime is wired).
        #:
        #: Deliberately unbounded: no hold timer and no chunk cap. Both were designed
        #: and rejected in channel-integrity D5 — a bounded hold's `failed` outcome
        #: is unreachable, and a chunk cap discards owner-requested content on the
        #: healthy path. The measured cost of waiting is ~1.1 s per chunk at the
        #: worst observed send over 29 days on the deployed host.
        #:
        #: Approval prompts and their edits take the same lock (approval-reactions
        #: D2): an edit is a send, and must not land inside another message's chunks.
        self._send_lock = asyncio.Lock()

    async def messages(self) -> AsyncIterator[
        InboundMessage | InboundReaction | RelayMessage | RelayReaction
        | NotRelayable | RelayMembershipChanged
    ]:
        """Yield inbound items, reconnecting with backoff on transport errors.

        A transport failure never propagates: it is logged, the adapter backs
        off, and the receive loop restarts. The agent process stays alive.

        A membership update arrives only on this stream, so one sent while the
        stream is down can be missed. Every exit therefore revokes the relay's
        cached roster, and so does reopening the stream: no group send rides
        on a roster read before or during the gap.
        """
        attempt = 0
        while True:
            try:
                stream = self._bridge.receive()
                async with aclosing(stream) if hasattr(stream, "aclose") else nullcontext(stream):
                    async for envelope in stream:
                        message = self._convert(envelope)
                        if message is not None:
                            yield message
            except SignalBridgeError as exc:
                # Grow the backoff per consecutive error. We deliberately do NOT
                # reset on every yielded envelope: a bridge that flaps (one
                # message, then drops, repeatedly) would otherwise hot-reconnect
                # at the base delay forever instead of backing off.
                delay = min(
                    self._backoff_base * (2**attempt), self._max_backoff
                )
                attempt += 1
                # A websocket close reason can echo a relay frame or its group.
                relay_configured = self._relay is not None or self._relay_probe is not None
                detail = "bridge error" if relay_configured else exc
                logger.warning(
                    "signal bridge receive failed (%s); backing off %.1fs", detail, delay
                )
                self._revoke_relay_roster()
                await self._sleep(delay)
            else:
                # The receive stream ended cleanly; reset backoff, brief pause.
                attempt = 0
                self._revoke_relay_roster()
                await self._sleep(self._backoff_base)
            self._revoke_relay_roster()

    def _revoke_relay_roster(self) -> None:
        """Make the next relay group send wait for a newly read roster."""
        probe = self._relay_probe
        membership = self._relay_membership if probe is None else probe[1]
        if membership is not None:
            membership.invalidate()

    async def send(self, text: str) -> SendOutcome:
        """Reply path: the adapter's own standing notice describes a failure."""
        outcome, _ = await self._send_serialized(
            lambda: self._send_message(text, failure_notice=REPLY_FAILURE_NOTICE)
        )
        return outcome

    async def send_proactive(
        self, text: str, *, failure_notice: str | None = None
    ) -> SendOutcome:
        """Agent-initiated path: the caller owns the owner-facing notice."""
        outcome, _ = await self._send_serialized(
            lambda: self._send_message(text, failure_notice=failure_notice)
        )
        return outcome

    async def read_relay_members(
        self, relay: RelayConfig | None = None,
    ) -> frozenset[str] | None:
        """Return the configured group's verified, normalized identities.

        Startup can supply the relay configuration before enabling conversion.
        ``None`` means unverified: no relay, a failed read, a group the bridge
        does not list exactly once under the configured id, or a member list in
        a shape this does not know. Each member reads as the identity it is
        configured under (the bridge may list a number where the configuration
        holds a UUID), so the caller compares like with like; anyone else keeps
        the identity the bridge gave and makes the roster differ. Built from the
        bridge's source; owner probe 7.5 confirms it on rp5.
        """
        if relay is None:
            relay = self._relay
        if relay is None:
            return None
        try:
            groups = await self._bridge.list_groups()
        except SignalBridgeError:
            # No detail: a bridge error can echo the account or a group.
            logger.warning("relay member read failed")
            return None
        return _relay_roster(groups, relay.group_id, {*relay.members, self._account})

    def prepare_relay(self, relay: RelayConfig, membership: RelayMembership) -> None:
        """Watch for roster updates before starting the startup read."""
        self._relay_probe = (relay, membership)

    def attach_relay_membership(self, membership: RelayMembership) -> None:
        """Bind the membership shared by the relay workers before starting them."""
        self._relay_membership = membership

    def activate_relay(self, relay: RelayConfig, membership: RelayMembership) -> None:
        """Enable the checked relay on the adapter already receiving owner DMs."""
        if not membership.startup_passed:
            raise ValueError("Pam relay startup check did not pass")
        self.attach_relay_membership(membership)
        self._relay = relay
        self._relay_probe = None

    async def send_relay(
        self, text: str, *, check_first_send: Callable[[], None] | None = None,
    ) -> tuple[SendOutcome, str | None]:
        """Send to the configured relay group without a failure notice.

        If split, the reference names the last successfully sent chunk, when
        the bridge provides its timestamp. With no relay, no send is attempted.
        RelaySendBlocked lets callers recheck membership after releasing the lock.
        """
        relay = self._relay
        if relay is None or not isinstance(relay.group_id, str) or not relay.group_id.strip():
            return SendOutcome.FAILED, None
        membership = self._relay_membership
        pause_count = membership.pause_count if membership is not None else None
        try:
            outcome, timestamp = await self._send_serialized(
                lambda: self._send_message(
                    text, failure_notice=None, to_relay=True,
                    check_first_send=check_first_send, relay_pause_count=pause_count,
                )
            )
        except UnicodeEncodeError:
            logger.warning("relay send rejected invalid UTF-8")
            return SendOutcome.FAILED, None
        try:
            return outcome, _mint_sent_ref(timestamp)
        except ValueError:
            return outcome, None

    async def _send_serialized(self, sequence: Callable[[], Awaitable[_T]]) -> _T:
        """Run one whole send sequence under the send mutex (design D3).

        The mutex is taken **here**, around the whole sequence, and nowhere else.
        In the wrappers instead it would leave the notice outside the critical
        section — so a waiting sender's chunks could land between a truncated
        message and the banner explaining it — and in both places it would
        deadlock. Approval prompts and their edits are sequences too
        (approval-reactions D2), and come through here like replies.
        """
        async with self._send_lock:
            return await sequence()

    async def _send_message(
        self, text: str, *, failure_notice: str | None, to_relay: bool = False,
        check_first_send: Callable[[], None] | None = None,
        relay_pause_count: int | None = None,
    ) -> tuple[SendOutcome, int | None]:
        """The shared message sequence returns the outcome and last sent timestamp.

        Shared rather than one wrapper calling the other: re-entering the other
        operation would deadlock outright once a send mutex exists, and the notice
        must be emitted from inside the same sequence as the chunks it describes.
        Called only through :meth:`_send_serialized`, which holds the mutex.
        """
        chunks = split_message(text, self._safe_length)
        if not chunks:
            # No chunk was attempted, so nothing was delivered — and no notice:
            # a banner claiming a delivery failure here would be false.
            return SendOutcome.FAILED, None
        last_timestamp = None
        for index, chunk in enumerate(chunks):
            try:
                delivered, timestamp = await self._send_with_retry(
                    chunk, to_relay=to_relay, relay_pause_count=relay_pause_count,
                    check_first_send=check_first_send if index == 0 else None,
                )
            except RelaySendBlocked:
                if not index:
                    raise
                # A caller cannot safely resend a part whose first chunks arrived.
                return SendOutcome.PARTIAL, last_timestamp
            if not delivered:
                # A chunk failed permanently. Do NOT silently truncate: stop
                # (later chunks would arrive out of order) and tell the owner the
                # message was cut off, if this path has a notice to give.
                remaining = len(chunks) - index
                logger.error(
                    "send failed on chunk %d/%d; %d chunk(s) undelivered",
                    index + 1,
                    len(chunks),
                    remaining,
                )
                if failure_notice is not None:
                    # A single attempt, never the retry budget: a bridge that
                    # just refused three attempts will not take a fourth, and the
                    # notice's own failure is not worth more of the caller's
                    # latency. Its outcome is deliberately discarded — the notice
                    # never alters what this send reports. It is sent while the
                    # lock is still held, which is what "within the same
                    # serialized sequence" means.
                    await self._send_with_retry(failure_notice, attempts=1)
                # The condition is "not delivered, having attempted a chunk" —
                # not "partial". A wholly-failed single-chunk send is the most
                # common failure shape, and a partial-only condition would drop
                # the notice exactly there.
                outcome = SendOutcome.PARTIAL if index else SendOutcome.FAILED
                return outcome, last_timestamp
            last_timestamp = timestamp
        return SendOutcome.DELIVERED, last_timestamp

    async def _send_with_retry(
        self,
        text: str,
        *,
        attempts: int | None = None,
        styled: bool = False,
        to_relay: bool = False,
        check_first_send: Callable[[], None] | None = None,
        relay_pause_count: int | None = None,
    ) -> tuple[bool, int | None]:
        """Send one message with backoff: ``(delivered, the bridge's timestamp)``.

        Never styled unless asked: only approval prompts are (D5). The styled flag
        is passed only when set, so the request for every other send is exactly
        what it was before styling existed.
        """
        budget = self._max_send_attempts if attempts is None else attempts
        # A flag, never a recipient: the only two destinations this adapter can
        # name are the owner and the configured relay group. A relay send's bridge
        # error is not logged in detail, because it can echo the text.
        recipient = self._relay.group_id if to_relay else self._owner
        extra = {"styled": True} if styled else {}
        attempt = 0
        while True:
            if check_first_send is not None:
                check_first_send()
            if to_relay:
                membership = self._relay_membership
                if membership is None or not membership.startup_passed:
                    return False, None
                if membership.pause_count != relay_pause_count or not membership.can_send():
                    raise RelaySendBlocked
            try:
                if to_relay:
                    returned = await self._bridge.send_group(recipient, text)
                else:
                    returned = await self._bridge.send(recipient, text, **extra)
                return True, returned
            except SignalBridgeError as exc:
                detail = "bridge error" if to_relay else exc
                attempt += 1
                if attempt >= budget:
                    logger.error("giving up sending after %d attempts: %s", attempt, detail)
                    return False, None
                delay = min(
                    self._backoff_base * (2 ** (attempt - 1)), self._max_backoff
                )
                logger.warning("signal send failed (%s); retry in %.1fs", detail, delay)
                await self._sleep(delay)

    # --- Approval prompts (approval-reactions D2, D5) ---------------------------

    async def send_prompt(self, prompt: ApprovalPrompt) -> PromptSent:
        """Send one approval prompt to the owner, never split (D2).

        The size bound is measured on the text that would actually go out, after
        escaping, in UTF-8 bytes like every chunk: escaping can more than double a
        value, so measuring the unescaped form would admit a prompt that does not
        fit. An oversized prompt sends nothing and reports ``too_large``. The send
        itself is a reply-path send: under the lock, with the reply retry budget,
        and no failure notice (the gate reports a failed prompt to the model).
        """
        styled = self._styled_prompts
        text = render_prompt(prompt, styled=styled)
        if len(text.encode("utf-8")) > self._safe_length:
            logger.warning("approval prompt does not fit one message; not sent")
            return PromptSent(SendOutcome.FAILED, None, too_large=True)
        delivered, returned = await self._send_serialized(
            lambda: self._send_with_retry(text, styled=styled)
        )
        if not delivered:
            return PromptSent(SendOutcome.FAILED, None)
        # A delivered prompt without a usable timestamp still works by keyword;
        # only reactions to it and its edit are lost (D2).
        return PromptSent(SendOutcome.DELIVERED, _mint_sent_ref(returned))

    async def edit_prompt(self, ref: str, outcome: PromptOutcome) -> bool:
        """Edit the prompt ``ref`` names into its outcome line (D2).

        One attempt, under the send lock, in the mode prompts are sent in, to the
        owner only. A reference this module did not mint makes no request. A
        bridge error is reported as ``False``, never raised.
        """
        timestamp = _parse_channel_ref(ref)
        if timestamp is None:
            return False
        styled = self._styled_prompts
        text = render_outcome(outcome, styled=styled)
        extra = {"styled": True} if styled else {}

        async def edit() -> bool:
            try:
                await self._bridge.send(
                    self._owner, text, edit_timestamp=timestamp, **extra
                )
            except SignalBridgeError as exc:
                logger.warning("approval prompt edit failed: %s", exc)
                return False
            return True

        return await self._send_serialized(edit)

    # --- Owner acknowledgement (owner-acknowledgement D1, D2, D6, D7) -----------
    #
    # Single attempts, always addressed to `self._owner`: no operation takes a
    # recipient or a sender, so there is no input a receipt could be re-aimed
    # with. None of them takes `_send_lock` (D7): an acknowledgement carries no
    # content, and queueing a receipt behind a multi-chunk reply would stall the
    # receive loop whenever Henk is talking. None bounds itself either: the
    # whole-request bound is applied by cancellation in the channel-neutral
    # caller, outside this module, and so is the log line, since only the caller
    # knows the once-per-turn scope. A bridge error is reported as `False`.

    async def acknowledge(self, channel_ref: str | None) -> bool:
        """Send the owner a read receipt for the message ``channel_ref`` names."""
        timestamp = _parse_channel_ref(channel_ref)
        if timestamp is None:
            return False
        return await self._to_owner(self._bridge.send_receipt, timestamp)

    async def start_working(self) -> bool:
        """Start, or re-assert, the owner's typing indicator."""
        return await self._to_owner(self._bridge.start_typing)

    async def stop_working(self) -> bool:
        """Stop the owner's typing indicator."""
        return await self._to_owner(self._bridge.stop_typing)

    async def _to_owner(self, operation, *args) -> bool:
        try:
            await operation(self._owner, *args)
        except SignalBridgeError:
            return False
        return True

    def _convert(
        self, envelope: dict
    ) -> (
        InboundMessage | InboundReaction | RelayMessage | RelayReaction
        | NotRelayable | RelayMembershipChanged | None
    ):
        """Convert a signal-cli-rest-api envelope to a channel-neutral item.

        With a relay configured, check the group before ordinary inbound
        conversion. A malformed item must leave the receive loop running.
        """
        env = envelope.get("envelope", envelope)
        probe = self._relay_probe
        relay = self._relay if probe is None else probe[0]
        if relay is None or not isinstance(env, dict):
            return self._convert_inbound(env)

        group_id = relay.group_id
        data = env.get("dataMessage")
        edit = env.get("editMessage")
        edited_data = edit.get("dataMessage") if isinstance(edit, dict) else None
        sync = env.get("syncMessage")
        sent = sync.get("sentMessage") if isinstance(sync, dict) else None
        names_relay = any(_names_group(message, group_id) for message in (data, edited_data, sent))
        if probe is not None and not names_relay:
            return self._convert_inbound(env)

        try:
            # One envelope carries one message shape; JSON null counts as absent.
            # Two shapes of which any names the relay group is malformed, so a
            # relay-group text can never ride along with a direct message.
            if names_relay and sum(shape is not None for shape in (data, edit, sync)) > 1:
                raise ValueError("conflicting relay message shapes")

            if data is None:
                data = edited_data
            if isinstance(data, dict):
                group = _group_info(data)
                if group.get("groupId") == group_id:
                    relay_item = self._convert_relay(
                        env, data, group, updates_only=probe is not None,
                    )
                    if probe is None:
                        if relay_item is not None:
                            return relay_item
                        return self._convert_inbound(env)
                    if isinstance(relay_item, RelayMembershipChanged):
                        # Invalidate here so a snapshot already in flight cannot verify.
                        probe[1].invalidate()
                    else:
                        _relay_timestamp(env, data)
                    return None
            elif isinstance(sent, dict) and _group_info(sent).get("groupId") == group_id:
                if probe is not None:
                    _relay_sender(env)
                    _relay_timestamp(env, sent)
                    return None
                logger.info("dropped relay group sync copy")
        except Exception:  # noqa: BLE001 - drop just this item without logging its content
            logger.warning("dropped malformed Signal envelope")
            return None
        return self._convert_inbound(env)

    def _convert_relay(
        self, env: dict, data: dict, group: dict, *, updates_only: bool,
    ) -> RelayMessage | RelayReaction | NotRelayable | RelayMembershipChanged | None:
        """Convert a message in the configured group if the relay claims it."""
        sender = _relay_sender(env)
        update_type = group.get("type")
        if isinstance(update_type, str) and update_type == "UPDATE":
            return RelayMembershipChanged()
        reaction = data.get("reaction")
        # Checked before the probe-phase return so it gets the fixed warning.
        if reaction is not None and not isinstance(reaction, dict):
            raise ValueError("invalid reaction")
        if updates_only or not sender or sender != self._owner:
            return None
        if env.get("editMessage") is not None:
            return NotRelayable()
        if reaction is not None:
            return self._convert_relay_reaction(env, data, reaction)

        body = data.get("message")
        attachments = data.get("attachments")
        if (
            (attachments is not None and not isinstance(attachments, list))
            or attachments
            or data.get("sticker") is not None
            or data.get("remoteDelete") is not None
            or not isinstance(body, str)
            or not inbox_text_fits(body)
        ):
            return NotRelayable()
        timestamp = _relay_timestamp(env, data)
        return RelayMessage(body, timestamp, _mint_channel_ref(timestamp))

    def _convert_relay_reaction(
        self, env: dict, data: dict, reaction: dict
    ) -> RelayReaction | None:
        author = reaction.get("targetAuthorNumber")
        emoji = reaction.get("emoji")
        if (
            reaction.get("isRemove") is not False
            or not isinstance(author, str)
            or author != self._account
            or not isinstance(emoji, str)
            or not emoji
        ):
            return None
        target_ref = _mint_sent_ref(reaction.get("targetSentTimestamp"))
        timestamp = _relay_timestamp(env, data)
        if target_ref is None or not timestamp:
            return None
        return RelayReaction(emoji, timestamp, target_ref)

    def _convert_inbound(self, env: dict) -> InboundMessage | InboundReaction | None:
        data = env.get("dataMessage")
        if not isinstance(data, dict):
            return None
        reaction = data.get("reaction")
        if isinstance(reaction, dict):
            return self._convert_reaction(env, data, reaction)
        body = data.get("message")
        if not body:
            return None
        # DEPLOY-VERIFY (task 1.5/5.3): which identity Signal actually reports for
        # the owner (UUID vs E.164 number) must be confirmed against a real
        # envelope and matched to config `owner.id`, or the allowlist silently
        # drops every owner message. We prefer the stable UUID; do NOT loosen the
        # match to "either field" — that widens the allowlist. Set owner.id to
        # whatever this field emits, verified by the owner-accept smoke test.
        # With owner acknowledgement on, this is diagnosable from the phone: an
        # owner message that shows delivered but never READ means the allowlist
        # dropped it silently, or the receipt failed, which is logged
        # (owner-acknowledgement task 12.5).
        sender = env.get("sourceUuid") or env.get("source") or ""
        raw_ts = data.get("timestamp") or env.get("timestamp") or 0
        timestamp = float(raw_ts) / 1000.0 if raw_ts else 0.0
        is_group = "groupInfo" in data and data.get("groupInfo") is not None
        return InboundMessage(
            sender=sender,
            text=body,
            timestamp=timestamp,
            is_group=is_group,
            channel_ref=_mint_channel_ref(raw_ts),
        )

    def _convert_reaction(
        self, env: dict, data: dict, reaction: dict
    ) -> InboundReaction:
        """A reaction envelope as a neutral reaction (approval-reactions D3).

        The sender is read exactly as for a message, so the allowlist matches
        both the same way. The target reference is minted only when
        ``targetAuthorNumber`` is Henk's own configured account: no loosening to
        "either field", for the same reason as the sender match. Which field the
        bridge fills is a deploy-verify item (task 1.2, 7.1), and an unverified
        match must default to ignoring reactions, never to accepting them.
        """
        sender = env.get("sourceUuid") or env.get("source") or ""
        target_ref = None
        if reaction.get("targetAuthorNumber") == self._account:
            target_ref = _mint_sent_ref(reaction.get("targetSentTimestamp"))
        emoji = reaction.get("emoji")
        return InboundReaction(
            sender=sender,
            emoji=emoji if isinstance(emoji, str) else "",
            target_ref=target_ref,
            removed=reaction.get("isRemove") is True,
            is_group=data.get("groupInfo") is not None,
        )


def _names_group(message: object, group_id: str) -> bool:
    """Look up a group id in bridge JSON without validating other fields."""
    if type(message) is not dict:
        return False
    group = message.get("groupInfo")
    if type(group) is not dict:
        return False
    ident = group.get("groupId")
    return type(ident) is str and ident == group_id


def _relay_sender(env: dict) -> str:
    # JSON null counts as absent. Other non-string senders are malformed.
    sender = env.get("sourceUuid")
    if sender is None or sender == "":
        sender = env.get("source")
        if sender is None:
            sender = ""
    if not isinstance(sender, str):
        raise ValueError("invalid relay sender")
    return sender


def _relay_roster(groups: object, group_id: str, configured: set[str]) -> frozenset[str] | None:
    """The members of the one listed group whose ``internal_id`` is ``group_id``.

    ``internal_id`` is the form an envelope's ``groupInfo.groupId`` carries, so a
    configuration holding the bridge's send form finds no group and stays off.
    A member is a string, or an object with ``number`` and ``uuid`` (the expanded
    list). Pending invites and requests are not members: they cannot read the
    group, and joining arrives as a group update that forces a new read.
    Anything else is unverified, and so is an identifier listed twice: two
    entries must never fold into one configured identity.
    """
    if not isinstance(groups, list):
        return None
    listed = [
        entry for entry in groups
        if isinstance(entry, dict) and entry.get("internal_id") == group_id
    ]
    if len(listed) != 1 or not isinstance(listed[0].get("members"), list):
        return None
    roster: set[str] = set()
    seen: set[str] = set()
    for member in listed[0]["members"]:
        if isinstance(member, str):
            identifiers = [member]
        elif isinstance(member, dict):
            identifiers = [member.get("uuid"), member.get("number")]
        else:
            return None
        if any(value is not None and not isinstance(value, str) for value in identifiers):
            return None
        identifiers = [value for value in identifiers if value]
        if not identifiers or seen.intersection(identifiers):
            return None
        seen.update(identifiers)
        roster.add(next((value for value in identifiers if value in configured), identifiers[0]))
    return frozenset(roster)


def _group_send_recipient(group_id: str) -> str:
    """The bridge's send form of a group id: the only place that knows it.

    signal-cli-rest-api addresses a group in ``/v2/send`` as ``group.`` plus the
    base64 of the id that envelopes and the group list's ``internal_id`` carry;
    an id without the prefix is taken for a username. Read from the bridge's
    source; owner probe 7.3 confirms it on rp5.
    """
    return "group." + base64.b64encode(group_id.encode()).decode("ascii")


def _group_info(data: dict) -> dict:
    if "groupInfo" not in data:
        return {}
    group = data["groupInfo"]
    if not isinstance(group, dict) or not isinstance(group.get("groupId"), str):
        raise ValueError("invalid group information")
    return group


def _relay_timestamp(env: dict, data: dict) -> int:
    timestamp = data.get("timestamp")
    if timestamp is None or (type(timestamp) is int and timestamp == 0):
        timestamp = env.get("timestamp")
    if timestamp is None:
        return 0
    if type(timestamp) is not int or not 0 <= timestamp <= _MAX_SIGNAL_TIMESTAMP:
        raise ValueError("invalid relay timestamp")
    return timestamp


def _mint_channel_ref(raw_ts: object) -> str | None:
    """The message's positive signed 64-bit Signal timestamp as a decimal string.

    The bridge reports milliseconds as a JSON integer. Values outside this range,
    including absent or zero timestamps, cannot mint a receipt reference (design D2).
    """
    if type(raw_ts) is not int or not 0 < raw_ts <= _MAX_SIGNAL_TIMESTAMP:
        return None
    return str(raw_ts)


def _mint_sent_ref(raw: object) -> str | None:
    """The reference to a message Henk sent: its sent timestamp, as a decimal string.

    The ONE function that mints both a prompt's reference (from the ``/v2/send``
    response) and a reaction's target reference (from ``targetSentTimestamp``), so
    the gate's equality check cannot fail on form (approval-reactions D2). Both
    are reduced to the same integer by :func:`_sent_timestamp` first.
    """
    value = _sent_timestamp(raw)
    return None if value is None else str(value)


def _sent_timestamp(raw: object) -> int | None:
    """A sent timestamp as a positive int, whatever JSON type carried it.

    The bridge reports a send response's timestamp as a JSON string and a
    reaction's target as an integer. Both forms must represent a positive
    64-bit Signal timestamp.
    """
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if 0 < raw <= _MAX_SIGNAL_TIMESTAMP else None
    if isinstance(raw, str):
        return _parse_channel_ref(raw)
    return None


def _parse_channel_ref(channel_ref: object) -> int | None:
    """The timestamp a reference minted by ``_mint_channel_ref`` names, else ``None``.

    Stricter than ``int()`` on purpose: only the exact form this module mints is
    interpreted, so a reference that ``int()`` would merely tolerate (whitespace,
    a sign, underscores, non-ASCII digits, leading zeros) is refused without a
    bridge request rather than sent as a receipt for some other message.
    """
    if (
        not isinstance(channel_ref, str)
        or len(channel_ref) > _MAX_TIMESTAMP_DIGITS
        or not channel_ref.isascii()
        or not channel_ref.isdigit()
    ):
        return None
    value = int(channel_ref)
    if not 0 < value <= _MAX_SIGNAL_TIMESTAMP or str(value) != channel_ref:
        return None
    return value


def _strip_delimiters(value: str) -> str:
    """Remove every delimiter sequence, repeating until none is left.

    One pass is not enough: removing ``>>>`` from ``a<<>>><b`` assembles a fresh
    ``<<<``. Each pass shortens the text, so this terminates.
    """
    open_delim, close_delim = UNSTYLED_DELIMITERS
    while open_delim in value or close_delim in value:
        value = value.replace(open_delim, "").replace(close_delim, "")
    return value


def _escape_styled(text: str) -> str:
    """``text`` made literal for the styled parser.

    Every backslash first becomes the stand-in (it cannot be escaped, and left in
    place one could escape the marker after it), then every styling character
    gets one escape in front.
    """
    text = text.replace("\\", BACKSLASH_STAND_IN)
    for char in STYLE_CHARACTERS:
        text = text.replace(char, STYLE_ESCAPE + char)
    return text


def _value(value: str, *, styled: bool) -> str:
    """One argument value, visibly bounded: monospace when styled, else delimited."""
    value = _strip_delimiters(value)
    if styled:
        return f"`{_escape_styled(value)}`"
    open_delim, close_delim = UNSTYLED_DELIMITERS
    return f"{open_delim}{value}{close_delim}"


def _text(content: str, *, styled: bool) -> str:
    """Code-fixed content (a label, a key, a tool name, a verb) in either mode."""
    return _escape_styled(content) if styled else content


def render_prompt(prompt: ApprovalPrompt, *, styled: bool) -> str:
    """The approval prompt as the owner sees it (approval-reactions D5).

    A header line (bold when styled), the label with the tool name in brackets,
    one ``key: value`` line per argument in call order, and the footer. Every
    piece of content is escaped when styled, so nothing can change the styling;
    values arrive from the gate already on one line. An action without arguments
    says so on a line of its own.
    """
    header = f"**{PROMPT_HEADER}**" if styled else PROMPT_HEADER
    lines = [
        header,
        f"{_text(prompt.label, styled=styled)} ({_text(prompt.tool_name, styled=styled)})",
    ]
    lines += [
        f"{_text(key, styled=styled)}: {_value(value, styled=styled)}"
        for key, value in prompt.fields
    ]
    if not prompt.fields:
        # Explicit rather than an empty gap between the action and the footer.
        lines.append(NO_ARGUMENTS_LINE)
    lines.append(PROMPT_FOOTER)
    return "\n".join(lines)


def render_outcome(outcome: PromptOutcome, *, styled: bool) -> str:
    """A decided prompt as one line: the verb (bold when styled), the label, then
    each argument value in call order, comma-separated."""
    verb = _text(outcome.verb, styled=styled)
    head = f"**{verb}**" if styled else verb
    parts = [_text(outcome.prompt.label, styled=styled)]
    parts += [_value(value, styled=styled) for _, value in outcome.prompt.fields]
    return f"{head}: " + ", ".join(parts)


#: Why every phase gets the configured value in full, rather than a share of it.
#:
#: httpx applies a timeout PER PHASE, so any phase left unset falls back to
#: httpx's own 5s default — an unbounded segment in a guarantee that is supposed
#: to be explicit. That was the original defect: an untimed client gave connect,
#: write and read 5s *each*, and 5s is shorter than signal-cli's send latency
#: under load, so a message the bridge had already accepted and delivered came
#: back as a failure to retry.
#:
#: A *total* request budget was specified first and cannot be built this way.
#: httpcore applies the read and write timeouts per socket OPERATION, inside
#: `while True` loops (`_receive_response_headers` → `_receive_event` →
#: `network_stream.read`), so a response arriving in many small reads is never
#: bounded by any sum. The only mechanism that bounds a whole request is
#: cancelling it in flight, which manufactures the "may already have been
#: delivered" ambiguity ``SendOutcome`` exists to describe rather than to create.
#: So the guarantee is per-phase and stated as such.
#:
#: The value therefore lands on `read` in full, which is the phase that carries
#: signal-cli's own processing time and the one the motivating bug lives in.
#: A scalar populates all four phases, `pool` included.


class SignalCliRestBridge:
    """Concrete ``SignalBridge`` over signal-cli-rest-api in json-rpc mode.

    Deployment wiring: receive is a persistent websocket (low latency, no
    polling); send is a REST POST. Both translate transport failures into
    ``SignalBridgeError`` so the adapter's backoff loop handles them. The
    websocket dependency is imported lazily so importing this module never
    requires it (tests drive the adapter through ``FakeBridge`` instead).

    Both timeouts are required rather than defaulted: ``open_timeout`` used to
    carry a constructor default the wiring never supplied, which is how the
    receive path ended up with a number nobody chose.
    """

    def __init__(
        self,
        base_url: str,
        account: str,
        *,
        send_timeout: float,
        open_timeout: float,
        relay_configured: bool = False,
    ):
        self._base_url = base_url.rstrip("/")
        self._account = account
        self._send_timeout = send_timeout
        self._open_timeout = open_timeout
        self._relay_configured = relay_configured

    def _build_client(self):
        """The ONLY place an HTTP client is constructed, so no phase goes unbounded.

        Deliberately not ``asyncio.wait_for`` around the POST — see the note
        above on why a request total is not specified.
        """
        import httpx  # lazy

        return httpx.AsyncClient(timeout=httpx.Timeout(self._send_timeout))

    async def receive(self) -> AsyncIterator[dict]:  # pragma: no cover - deploy path
        import websockets  # lazy: only needed at runtime

        ws_url = self._base_url.replace("http", "ws", 1) + (
            f"/v1/receive/{self._account}"
        )
        try:
            async with websockets.connect(
                ws_url, open_timeout=self._open_timeout
            ) as socket:
                async for raw in socket:
                    yield json.loads(raw)
        except Exception as exc:  # noqa: BLE001 - normalise every failure
            if not self._relay_configured:
                raise SignalBridgeError(f"receive websocket failed: {exc}") from exc
        else:
            return
        # Leave the handler before raising so __context__ holds no bridge error.
        raise SignalBridgeError("receive websocket failed") from None

    async def send(
        self,
        recipient: str,
        text: str,
        *,
        styled: bool = False,
        edit_timestamp: int | None = None,
    ) -> int | None:
        """POST one message; return the response's sent timestamp as an int.

        ``text_mode`` and ``edit_timestamp`` are sent only when used, so every
        other send's request is exactly what it was. An error status is a
        ``SignalBridgeError`` (styled or not: there is no automatic fallback, D5).
        A response without a usable timestamp returns ``None`` and does NOT raise:
        the message was accepted, and raising would make the adapter retry and
        deliver it twice.
        """
        payload: dict = {
            "message": text,
            "number": self._account,
            "recipients": [recipient],
        }
        if styled:
            payload["text_mode"] = "styled"
        if edit_timestamp is not None:
            payload["edit_timestamp"] = int(edit_timestamp)
        try:
            async with self._build_client() as client:
                resp = await client.post(f"{self._base_url}/v2/send", json=payload)
                resp.raise_for_status()
        except Exception as exc:  # noqa: BLE001
            raise SignalBridgeError(f"send failed: {exc}") from exc
        return _response_timestamp(resp)

    async def send_group(self, group_id: str, text: str) -> int | None:
        """POST one plain message to a group, named as envelopes name it."""
        return await self.send(_group_send_recipient(group_id), text)

    async def list_groups(self) -> object:
        """GET the account's groups, members expanded to number and UUID.

        A bridge that predates ``expand`` ignores it and lists members as
        strings; the member read takes both. The error carries no detail: the
        request path holds the account and a response can hold names and ids.
        """
        groups: object = None
        failed = False
        try:
            async with self._build_client() as client:
                resp = await client.get(
                    f"{self._base_url}/v1/groups/{self._account}", params={"expand": "true"}
                )
                resp.raise_for_status()
                groups = resp.json()
        except Exception:  # noqa: BLE001 - normalise every failure
            failed = True
        # Raised outside the handler so __context__ holds no bridge error.
        if failed:
            raise SignalBridgeError("group list failed") from None
        return groups

    # Acknowledgement requests (owner-acknowledgement design D6/D7). Each is one
    # attempt through `_build_client`, with no retry and no bound of its own: the
    # whole-request bound is applied by cancellation in the channel-neutral
    # caller, which is safe here because these carry no content and are
    # idempotent. They never touch the adapter's send lock.

    async def send_receipt(self, recipient: str, timestamp: int) -> None:
        payload = {
            "recipient": recipient,
            "receipt_type": "read",  # never "viewed": that has media semantics
            "timestamp": timestamp,
        }
        await self._acknowledgement(
            "POST", f"/v1/receipts/{self._account}", payload, "receipt"
        )

    async def start_typing(self, recipient: str) -> None:
        await self._acknowledgement(
            "PUT",
            f"/v1/typing-indicator/{self._account}",
            {"recipient": recipient},
            "typing start",
        )

    async def stop_typing(self, recipient: str) -> None:
        # `client.request`, not `client.delete()`: httpx's delete() takes no body,
        # and the bridge reads the recipient from it.
        await self._acknowledgement(
            "DELETE",
            f"/v1/typing-indicator/{self._account}",
            {"recipient": recipient},
            "typing stop",
        )

    async def _acknowledgement(
        self, method: str, path: str, payload: dict, what: str
    ) -> None:
        try:
            async with self._build_client() as client:
                resp = await client.request(
                    method, f"{self._base_url}{path}", json=payload
                )
                resp.raise_for_status()
        except Exception as exc:  # noqa: BLE001
            raise SignalBridgeError(f"{what} failed: {exc}") from exc


def _response_timestamp(response) -> int | None:
    """The ``timestamp`` of a ``/v2/send`` response as an int, else ``None``.

    Bridge 0.101 answers ``[{"timestamp": "<decimal string>"}]``, a list with one
    object per send (seen live on rp5 2026-10-31); a bare object and an integer
    timestamp are accepted too. Henk sends to one recipient, so a list of any
    other length is ``None``, as is anything else (no body, not JSON, no key,
    not a number).
    """
    try:
        body = response.json()
    except (ValueError, RecursionError):
        return None
    if isinstance(body, list):
        if len(body) != 1:
            return None
        body = body[0]
    if not isinstance(body, dict):
        return None
    return _sent_timestamp(body.get("timestamp"))
