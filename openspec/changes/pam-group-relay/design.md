## Context

Henk runs on rp5 with a dedicated Signal number behind signal-cli-rest-api (json-rpc mode,
websocket receive, no published port).

Current state of the code:
- Today every group message and group reaction is dropped in `AllowlistFilter.allows`
  (`henk/channel/allowlist.py:31-33`), after `SignalAdapter._convert` has reduced the group to
  a boolean (`henk/channel/signal.py:432`). Nothing text-bearing is written before that
  decision.
- `messages()` catches only `SignalBridgeError` around `_convert` (`signal.py:186-189`), so an
  exception in conversion would end the receive loop.
- Every send goes through one adapter instance and one lock (`signal.py:156-175`). The bridge's
  `send` already takes a free recipient string (`signal.py:676-708`), while the adapter always
  passes the owner.

Pam is a separate agent on the owner's WSL workstation, handling his work mail and calendar.
The owner wants her reachable through the same Signal number:
- the 1:1 chat stays Henk;
- one group containing only the owner and the number is Pam.

Henk already reaches the vps ntfy instance over his existing `tag:henk` egress (vps:2586) for
`henk-events`, `henk-handoffs` and the notify topic. A probe from the workstation showed that
`http://vps:2586/v1/health` answers over the tailnet, so Pam does not need the Cloudflare
hostname for relay traffic.

The wire format is not restated here. It is **relay contract v1**, `docs/relay-contract.md`,
which is canonical for both repositories. This design covers Henk's behaviour around it.

Constraints carried in:
- **NORTH-STAR principles:** zero inbound to Henk (3), no recipient parameter on any send (4),
  receipts always (5).
- **The attention contract.**
- **A publication-safe repository.**
- **The data standard** the Anamata owners set for (potential) client data, relayed by the
  owner on 2026-11-26: fine "as long as we manage it well and know where the (potential)
  client data lives and can reasonably delete it".

## Goals / Non-Goals

**Goals:**
- The owner's plain text in one configured group reaches Pam, and Pam's text reaches that group,
  with Henk's model, memory, stores, records and logs never seeing it.
- The owner is told whenever something he sent is not passed or is lost, and whenever Pam is
  not answering. Nothing is dropped without a word, except a reaction that is not on one of
  Pam's recent messages.
- The owner's emoji on one of Pam's messages reaches Pam, so that Pam can take a thumbs-up
  as an answer. Henk carries it and never reads meaning into it.
- One routing decision, made first, with a key no one but the owner can satisfy, and
  robust against malformed input.
- No new port, listener, volume, mount or ACL grant. One new secret.
- Every place relayed text lives is known and has a deletion story.
- Off by default; unset config is today's behaviour exactly.

**Non-Goals:**
- Deciding anything about Pam's approvals. Pam's own change `signal-approvals` (Pam
  repository) lets the owner OK one of Pam's actions with a thumbs-up on her confirmation
  message. Henk's part is only to carry the text and the reaction; his own approval gate
  stays out of the group.
- Attachments, edits, quoted content and typing indicators in the group. Reactions other
  than the owner's on Pam's messages, and removing a reaction.
- Pam on rp5.
- A configured member other than the owner talking to Pam. It needs a sender field in the
  contract so Pam knows who is speaking (D9).
- More than one relayed group. The configuration is already a list (D12).
- Encryption of relay bodies (see D3).
- Pam's side beyond the contract. Pam's change owns her listener state machine, her turn
  handling, her deadlines, quiet hours and her own lines.

## Decisions

### D1. Transport: two deny-all ntfy topics, and why a fixed destination matters

`pam-inbox` (Henk writes, Pam reads) and `pam-outbox` (Pam writes, Henk reads) are deny-all
topics on the vps, reached over the tailnet by both sides. Grants are in the contract.
- **Henk** keeps one ntfy user. His existing single `NTFY_TOKEN` gains the two grants, as it
  did for events and handoffs, because secure-deployment's "a single ntfy credential scoped
  per-topic" reads cleaner extended than split.
- **Pam** uses her own ntfy user `pam-relay`.

Henk publishes inbox envelopes with a POST and holds one outbound streaming subscription to the
outbox, built like event intake. This is principle 3's publisher-push pattern in both
directions: neither side listens, and nothing dials into rp5 or the workstation.

**The security argument.** Pam reads untrusted mail, so she must be assumed compromisable. In
this design Pam's reach is the configured members only, fixed on a host she does not run on.
A fully compromised Pam can still reach only them:
- every outbound text goes through Henk's `send_relay`, which takes no recipient;
- its destination is fixed in configuration on rp5;
- Henk checks that the group holds exactly the configured members and Henk (D9). By default
  the configured members are the owner alone.

The relay cannot be used to message anyone else. This holds only while the membership holds,
which is why D9 exists. Adding a member widens Pam's reach to that person, which is why it
takes an edit on rp5 and a restart rather than anything Pam or a message can do.

Alternatives considered:
- **A second Signal number for Pam**, with her own bridge on the workstation.
  - For: Henk is unchanged, and relay traffic never touches rp5 or the vps.
  - Against: it is not more isolated in the sense that matters. A compromised Pam holding
    her own Signal account could message anyone. It also needs a second SIM and a second
    signal-cli to keep registered.
  - Rejected by the owner's preference for one number.
- **Pam as a linked device on Henk's number.**
  - For: this is the only option that takes rp5 and the vps out of the data path entirely.
  - Against: it moves Henk's identity keys, and an unrestricted outbound messaging channel,
    into the agent that reads untrusted mail.
  - Rejected for that reason.
- **A router process** that owns the bridge and dispatches 1:1 traffic to Henk and the group to
  Pam.
  - For: Henk's channel code stays DM-only.
  - Against: a new trusted component that sees every Henk DM, and it still needs this ntfy
    leg because Pam is on the workstation.
  - Rejected.
- **A direct tailnet call** between the workstation and rp5. One side must listen, which
  breaks zero-inbound for Henk or opens a listener on the workstation. Rejected.
- **Pam on rp5 with a shared spool volume.** Out of scope.
- **Reusing existing Henk topics.** Rejected: it mixes grants and readers.

**Kept for now, not for good** (owner, 2026-11-26). ntfy stays the transport in this
version. It is to be revisited when a better option appears:
- a direct tailnet link between the workstation and rp5, if one can be had without Henk
  listening;
- Pam moving to rp5, where the hop disappears and the hand-over becomes local.

Nothing in the contract depends on ntfy beyond the two topic names: the envelope, the MAC,
the acks and the timing rules would carry over to another transport.

### D2. Routing in the Signal adapter, into separate types, behind guards

`SignalAdapter._convert` already sees `dataMessage.groupInfo`. With the relay configured, an
envelope from the configured group whose sender (`sourceUuid or source`, the field the
allowlist uses) equals `owner.id` becomes one of three neutral items:
- `RelayMessage(text, timestamp, channel_ref)` for relayable plain text. `text` is declared
  `repr=False`.
- `NotRelayable()`, carrying no content, for an owner item that is not relayable text:
  - any attachment, Signal's long-text attachment (`text/x-signal-plain`) included;
  - a body over 1800 bytes;
  - `editMessage`;
  - `remoteDelete`;
  - a sticker;
  - a bodiless message.
- `RelayMembershipChanged()`, carrying no content, for a group-update envelope of the
  configured group, from any sender.

A fourth item covers reactions (D14):
- `RelayReaction(emoji, timestamp, target_ref)` for a reaction from the owner in the
  configured group that sets an emoji on a message whose author is Henk's own account.
  `emoji` is declared `repr=False`.

Everything else converts exactly as today and is dropped by the allowlist as today. That
includes every other reaction (a removed one, one on the owner's own message, anyone
else's), other senders, Henk's own account and sync copies.

**Guards.** The relay branch checks `isinstance` on `groupInfo` and every nested field it
reads, and is wrapped so that any exception drops that one item with a text-free log line
while the receive loop continues. The existing `messages()` loop catches only
`SignalBridgeError`, so without this a malformed `groupInfo` would take down the direct path.

**A 1,900-byte body is never relayed**, even with no attachment marker. A truncated body
therefore cannot pass as complete, whatever the bridge's attachment switch strips from the
envelope (task 7.4 probes Signal's long-text behaviour live).

**Dispatch.** The `Dispatcher` routes all four types to the relay as its first branch.
Messages and matched reactions go through a bounded queue with `put_nowait`; a full queue
records `lost` and never blocks the loop. Two things do not take the queue:
- a membership-changed notice marks the last member read as stale at once (D9), so a full
  queue cannot hide it;
- a reaction is looked up before admission (D14), so one that names no Pam message never
  takes a place or counts as lost.
None of the types has a path to `core.submit`, `gate.deliver` or `gate.deliver_reaction`.

**Why separate types**, not a flag on `InboundMessage`: approval-reactions D3 made the same
choice for reactions. A flag that slipped past one check would put work text in a turn,
while a wrong type fails loudly.

The group id stays inside `signal.py` and configuration.

### D3. Relay contract v1 is canonical

Everything on the wire lives in `docs/relay-contract.md`:
- the envelope and its JSON types;
- the key format;
- the MAC over `v|topic|id|ts|kind|ref|part|text`, with the topic inserted by each side, so
  the MAC binds direction;
- the checks on receipt;
- acknowledgement both ways;
- part and size limits;
- outbound timing with its arithmetic;
- rate bounds;
- the known-answer fixture `tests/fixtures/relay_vector_v1.json`.

Pam's repository carries a byte-identical copy of the fixture and a test against its SHA-256,
recorded in the contract. Drift between the repositories is therefore a failing test.
The agent-relay spec says "SHALL implement relay contract v1" and adds only Henk's behaviour.

Why authenticate and bind direction: the vps can delay or drop relay traffic but cannot
forge it. It also cannot turn a captured Pam reply into an owner instruction, or an owner
text into a Pam message. That matters now: Pam's `signal-approvals` change acts on the
owner's thumbs-up, so a forged or turned-around envelope would be an approval.

Alternatives:
- **No MAC.** Anyone with vps root could write into the owner's Pam group under Henk's number.
- **Asymmetric signatures.** Each side would need only the other's public key, but it adds a
  crypto dependency on both sides.
- **Body encryption** (a later change). The vps would hold ciphertext only, which shrinks the
  data-location table to the two endpoints. The cost is a crypto dependency on both sides,
  key rotation that must stay in step, and losing the ability to read the cache when
  debugging.

**Discards.** The first discard of each cause per day (bad MAC, clock, malformed) publishes
one fixed line to Henk's notify topic. Later ones that day are counted in the log only. On
deny-all topics a bad MAC almost always means a key mismatch, so the first one is worth
saying. No `ping` kind is added: the deploy check, the startup group check and the discard
lines cover what it would prove.

### D4. Inbound: one envelope, plain text only, short hold, announced loss

- **One envelope per message, no splitting.** An owner text is relayed as one inbox `text`
  envelope (`part` `[1,1]`, `ts` = the Signal timestamp, serialized with
  `ensure_ascii=False`). The text must be at most 1800 bytes and the envelope at most
  3000 bytes. Anything else is `NotRelayable`.
- **Short hold.** A failed publish is retried with backoff, in order. At most 20 items wait
  (messages and relayed reactions together), for at most 10 minutes. After that the item is
  lost.
- **Announced loss.** A message is lost when it waits too long, finds the queue full, or the
  process stops while it waits. Each loss gets a `relay` record `lost` and the lost line, at
  most once per 10 minutes. A hard kill while a message waits is the one unannounced loss;
  the owner sees a message that never turns read.

| Situation | Record | Owner sees |
|---|---|---|
| Published | `published` | read tick when Pam acks (a relayed reaction shows no tick) |
| Not relayable (attachment, too long, edit, delete, sticker, bodiless) | `not_relayed` | not-passed line (at most once per 60 s) |
| Waited more than 10 minutes, queue full, or graceful stop | `lost` | lost line (at most once per 10 minutes) |
| Hard kill while waiting | none | a message that never turns read |

Alternatives:
- **A disk queue.** It survives restarts, but puts work text at rest on a backed-up volume.
- **The earlier 72-hour, 50-message memory hold.** It kept work text in memory for days, was
  lost on any restart anyway, and made "messages wait up to 72 hours" untrue for exactly the
  messages it held.
- **Inbound splitting.** It created a reassembly seam with Pam and false offline signals, and
  Signal sends long text as an attachment anyway.

### D5. Read receipt and the not-answering line

**Read receipt.** The relay keeps each relayed message's channel reference in memory (at most
500, expiring at 72 h or restart). It calls the existing bounded
`OwnerAcknowledgement.receipt` when an authenticated `ack` naming that message arrives. No
typing indicator is ever shown for relay traffic.

**When the period starts.** The not-answering period starts, and the line
`Pam is not answering right now. Your messages wait up to 72 hours.` is sent once, when
either holds:
- **No ack in time:** no ack naming a relayed message arrives within `ack_timeout_seconds`
  (60).
- **No sign of life:** Henk holds an acked-and-unanswered message, and 7 minutes pass since
  Pam's latest sign of life. A sign of life is an ack naming a held message, or any
  authenticated outbox `text`, whatever its outcome.

The count of acked-and-unanswered messages goes up by one per ack naming a held message and
down by one, never below zero, per new outbox `text` id. An ack whose `ts` is earlier than
the `ts` of an outbox text already received does not count up. Pam acks before she starts a
turn, so that ack belongs to a message whose answer is already in; ntfy does not guarantee
the order of two publishes within one second, and `/new` is answered that fast. Without
this rule an answer that overtook its ack would leave the count at one for good, and Henk
would call Pam silent 7 minutes later. The rule can only disarm, never send a false line. Pam runs one turn at a time with a
300-second turn limit, and every finished turn produces an outbox text. Measuring from the
latest sign of life, not from each message's own ack, keeps a queue of messages behind one
long turn from looking like silence.

**Imprecision accepted.** A Pam message that is not an answer (a nudge) also counts down.
That can only shorten the time the 7-minute rule is armed, never send a false line.

**Reactions.** A relayed reaction is held by its envelope id under the same bounds. No ack
for it within 60 seconds starts the period like an unacknowledged message, because the
thumbs-up may be an approval the owner is waiting on. Its ack ends a period and counts as a
sign of life, but sends no read receipt (Signal shows none for a reaction) and does not
count as an unanswered message, because Pam need not answer a reaction.

**When the period ends.** Only an authenticated ack whose `ref` names a relayed message or
reaction Henk still holds ends it. A re-ack or an unknown `ref` changes nothing, so a crash-looping Pam
that keeps re-acking old ids cannot hide that she is not answering.

The line makes no claim about the cause. Pam's own "I was away" line after a long absence is
her rule and does not affect Henk's.

### D6. Three fixed lines, and the attention contract

Henk's own unprompted messages to the owner stay the two classes, event triage and
owner-scheduled reminders. In the Pam group Henk sends exactly three fixed constants, with no
model:

| Line | When | At most |
|---|---|---|
| `Pam is not answering right now. Your messages wait up to 72 hours.` | D5 | once per not-answering period |
| `Not passed to Pam: I only pass plain text up to about 1,800 characters. Send it again as text, in shorter pieces.` | D4, not relayable | once per 60 s |
| `One message could not be passed to Pam and is lost. Send it again later.` | D4, lost | once per 10 minutes |

While the relay is paused for a membership mismatch (D9), nothing is sent to the group. Each
line gets a `relay` record with direction `notice`.

Henk's own sends never return to Pam, for two reasons:
- the routing key requires the sender to be the owner;
- a sync copy of Henk's send is not a `dataMessage`.

### D7. Outbound: collect parts, check freshness at send time, ack after sending

The outbox subscriber reuses the intake design:
- `since=<cursor>` resume;
- a replay-everything fallback on a rejected cursor;
- the liveness watchdog;
- relay frames never pass through the intake recorder.

For each authenticated `text` id:
1. **Collect parts.** Collect them, deduplicated per (`id`, `part`). Once all `n` (at most 4)
   are present, send in `part` order. Otherwise, 5 seconds after the first part arrived, send
   the parts present, in order, record `partial`, and close the id. A later part for a closed
   id is `late` and not sent.
2. **Check freshness.** Before the first part goes to Signal, apply the contract's send-time
   stale limit: a `ts` more than 4 minutes old means `stale`, not sent. One rule covers
   normal running, a lost or rejected cursor (no backlog replay at odd hours), and anything
   held for membership.
3. **Send.** Each part goes through `send_relay` under the one send lock. A part is at most
   1800 bytes, so it is one Signal message.
4. **Persist the seen entry.** When sending ends (all parts sent, or the id closed as
   partial, stale, paused or failed), write the id's seen entry before anything else. It
   holds ids only, is pruned at 72 h, and keeps the sent reference `send_relay` returned for
   every part that was sent, a partial send included (D14).
5. **Ack.** Once every part is sent and the seen entry is on disk, publish an inbox `ack`
   naming the id. There is no ack for partial, stale, late, paused or failed texts, so Pam's
   8-minute deadline catches them: a nudge goes out by her ntfy fallback, and a chat reply
   becomes one ntfy status line without the reply text (contract, "Outbound timing").
6. **Record and cursor.** Write the `relay` record (it says whether the ack was published),
   then persist the cursor.

A duplicate of an id that was already fully sent is not sent again, is recorded `duplicate`,
and **is acked again**. The seen entry is written before the ack, so a crash between the two
never leaves Pam believing a delivered reply was lost: the replayed text is a duplicate and
is acked then. A crash between a send and its seen record can send
that part once more, which is the channel's at-least-once contract.

**Timing.** The contract writes out why 4 and 8 minutes fit Henk's real send timeout (10 s
per phase) and attempt count (3, with 1 s and 2 s backoff): 98 s of margin on the nominal
worst case. It also says what happens past it: the reply arrives twice, loudly, never lost
silently.

### D8. Runaway guard

The guard counts outbox `text` envelopes (parts) actually sent to Signal, the same unit as
Pam's own bound. Stale, duplicate, paused and late envelopes never count, so a replayed
backlog cannot trip it. The count is checked before each part. The part that would be the
31st within 10 minutes is not sent, and:
- sending stops;
- skipped texts are recorded `paused` and the cursor advances, so a restart does not replay
  the flood;
- one alert names the limit and the window.

The pause lasts until restart. Pam's own bound (12 `text` envelopes per 10 minutes, at most
4 parts per message) makes this a backstop.

### D9. Membership check

Henk reads the group's members from the bridge at these times:
- before the relay starts;
- before an outbound send, when the last successful read is 5 minutes old or more;
- on any `RelayMembershipChanged`;
- every 5 minutes while paused.

**Configured, not hard-coded.** The allowed members are configuration: the entry's `members`
list (default: the owner alone) plus Henk's own account. The owner may later share the group
with someone else, for example if he uses Pam for personal things; adding that person is one
line in `members` in rp5's `config.yaml` and a restart. The check guards against a member
nobody configured; it is not a block on sharing.

**Who may talk to Pam.** In v1 only the owner. A configured extra member reads the group, and
their text is dropped with a text-free log line and no line in the group. Letting another
member talk to Pam is a later change: Pam then has to know who is speaking, which needs a
sender field in the contract. Alternative considered: relay every configured member's text
now, unlabelled. Rejected, because Pam would act on another person's words as the owner's.

**The change notice does not queue.** `RelayMembershipChanged` marks the last read as stale
at once, outside the bounded inbound queue. During an ntfy outage that queue can be full,
and a notice dropped there would let Henk keep sending on a roster up to 5 minutes old. The
pause state is also checked at every publish attempt, so items that were already waiting
when the relay pauses are recorded `paused`, not published late.

**Mismatch.** Unless the members equal the configured set plus Henk's account, the relay
pauses in both directions:
- inbound relay messages and reactions are recorded `paused` and not published;
- outbox texts are recorded `paused`, not sent and not acked;
- nothing goes to the group;
- one fixed alert goes to the notify topic.

It resumes by itself at the first read that shows the configured members again.

**Failed read.** A failed read is "unknown": outbound is held and retried, never sent on an
unverified membership. Held text falls under the stale rule, so after 4 minutes it is
`stale`, and Pam's deadline handles it (nudge by ntfy; a chat reply as a text-free status
line).

**The read, built ahead of the probe.** Henk asks the bridge for its groups
(`GET /v1/groups/<account>?expand=true`) and takes the one entry whose `internal_id` equals
the configured `group_id`. A member is a string or, expanded, an object with `number` and
`uuid`; each member reads as the identity it is configured under, so a listed number matches
an owner configured by UUID. Pending invites and requests are not members. No entry, two
entries, an unknown shape or an identifier listed twice is "unknown". For a send the bridge
wants `group.` plus the base64 of that id; one function derives it. All of this is read from
the bridge's source (its latest version; the compose file pins none) and was built on
2 Dec before the live probes, which confirm it on rp5: task 7.5 for the list, task 7.3 for
the send form. The owner should also set the group to "only admins can add members" and
keep the group link off.

### D10. Startup check and provisioning order

**Startup check.** At startup with the relay enabled, the configured group must be known to
the bridge; this is the same read as D9. If it is not, the relay stays off, one alert is
published, and the direct path starts normally. This catches a wrong id form (`id` against
`internal_id`), mangled padding in the hand-edited `config.yaml`, and a recreated group.

**Deploy order** (tasks group 8):
1. topics and grants;
2. the key on both hosts;
3. Pam's listener enabled;
4. Henk's `signal.relays` entry set **last**, so the first owner message is answered.

**Key rotation** is the contract's stop-both procedure, and the loss of envelopes cached
under the old key is stated.

### D11. Audit schema version 7: the `relay` record

There is one record per owner item handled, per outbox text handled, and per fixed line. Each
record carries:
- the name field `relay`, which is the `signal.relays` entry's `name` (`pam` in v1), added
  while v7 is unshipped;
- `direction`;
- the envelope id;
- for `in`, the kind (`text` or `reaction`), and for a reaction the outbox id it names,
  never the emoji and no byte length;
- for `out` only, the envelope `ts` (Pam's clock) and parts sent out of `n`;
- for `notice` only, which line was sent;
- the byte length;
- for `out`, whether the ack was published;
- an outcome from a closed set.

The inbound record carries **no `ts`**: the Signal timestamp is the channel reference, which
must never be audited. The record's own write time is its time. No text, group id, Signal
reference or unauthenticated value is ever recorded.

The owner decides in the proposal whether he wants the record (decision 5).

### D12. Configuration

```yaml
signal:
  relays: []                  # absent or empty = relay off. Real values only in rp5's config.
  # Example entry, placeholders only:
  # relays:
  #   - name: pam             # v1: exactly one entry, named pam (the audit `relay` field)
  #     group_id: "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
  #     members:              # allowed besides Henk's own account; omitted = the owner alone
  #       - "+31600000000"    # form per task 7.5; must include the owner
  #     ack_timeout_seconds: 60
  #     silence_minutes: 7
  #     guard_max_envelopes: 30
  #     guard_window_minutes: 10
```

- **A list, not a single block.** A second relayed group then becomes a configuration and
  specification change, not a schema change. v1 refuses more than one entry, a name other
  than `pam`, a `members` list without the owner, and unknown keys, at load, with an error
  that names no identifier.

- **Constants, not knobs:**
  - from the contract: the topic names and all wire limits;
  - Henk's own: the hold bound (20 messages, 10 minutes), the reference bound (500), the
    part wait (5 s), the membership interval (5 minutes), and the line limits (60 s,
    10 minutes).
- **The key** follows the contract's format, comes from `.env` as `PAM_RELAY_HMAC_KEY`, is
  required when a relay entry exists, and is popped from `os.environ` after the runtime is
  built.
- **Placeholder group id:** the repository uses 32 zero bytes in base64,
  `AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=`, and member placeholders such as
  `+31600000000`. The real group id and member identities sit only in rp5's locally modified
  `config.yaml`.
- **Logger pinning:** the `websockets`, `httpx` and `httpcore` loggers are pinned to WARNING
  whatever `HENK_LOG_LEVEL` says.

### D13. Attachments and replay

- **Attachments:** the bridge is set not to download attachments. The switch is believed to
  be `JSON_RPC_IGNORE_ATTACHMENTS=true` (unverified, task 7.1). The envelope must still carry
  the attachment metadata with the switch on, or a truncated long text could not be
  recognised. D2's 1800-byte rule covers that case either way.
- **Replay:** the replay entry point builds no relay. `NullChannel` refuses and counts
  `send_relay`.

### D14. Reactions: the owner's emoji on a Pam message

**What is relayed.** The owner sets an emoji on a message in the relay group that Henk sent
for Pam. Henk publishes one inbox `reaction` envelope: `text` is the emoji, `ref` is the
outbox `id` of that message (contract, "`reaction`"). Henk does not look at which emoji it
is. What it means is Pam's rule; in Pam's `signal-approvals` change a thumbs-up on her
confirmation message is an OK.

**How Henk knows which message.** A Signal reaction names its target by author and sent
timestamp. `send_relay` returns the sent reference of each message it sends, minted by the
same function as an approval prompt's reference (`_mint_sent_ref`). A reaction whose target
reference is held maps to that outbox id; one that is not is dropped. That one lookup also
tells Pam's messages from Henk's own three lines, which are never held.

**In memory at once, on disk with the seen record.** The owner can react within a second of
Pam's message appearing, and on the approval path that is the likely moment. The reference
therefore enters the in-memory lookup when `send_relay` returns, before the ack publish
(which can take 10 seconds, or minutes in an ntfy outage) and before anything is written.
It is persisted with the seen entry, and the seen record is loaded before the receive loop
starts, so no reaction is looked up against an empty table after a restart. A crash between
the send and the write loses that one mapping: a thumbs-up on that message then does
nothing. Pam's approval lapses unanswered and the owner asks her again.

**Persisted, ids only.** The owner decided the table is persisted (2026-11-26), so a thumbs-up
given after a Henk restart still counts. It lives in the seen record that D7 already
persists: sent references and outbox ids, no text, pruned at 72 hours. The file sits on the
audit volume, which is backed up, so a pruned reference can live on in a backup; it is an
opaque number and names no person or text. This is the one place a channel reference is
written to disk, and the channel-adapter delta names it as the third bounded exception. It
never enters the audit log.

**Order of checks.** The lookup comes first, before the queue and before the membership
pause. A reaction that names no held reference takes no place in the queue and leaves no
record, paused or not.

**A reaction that beats the send response.** Signal can show Pam's message on the owner's
phone before the bridge has answered Henk's send, so a fast thumbs-up can arrive while the
reference is not yet known. A reaction with an unknown target that arrives while a relay
send is in flight waits (at most 20, oldest dropped) and is looked up once more when that
send returns. With no send in flight it is dropped at once.

**Hold and loss.** A relayed reaction takes the same queue as a message (20 items together,
10 minutes). A lost one gets the lost line, because the owner may be waiting on it. The
line keeps its wording ("One message could not be passed..."); "send it again" then means
react again.

**One event, not a state.** The contract says each envelope is one set event. Henk relays
every set, so swapping a thumbs-up for a heart publishes two envelopes naming the same
message. What Pam makes of a second one is her rule.

**Dropped without a word:**
- a removed reaction. Pam acts on a thumbs-up when it arrives, so taking it back later
  changes nothing, as with Henk's own gate;
- a reaction on the owner's own message, on Henk's fixed lines, or on a message older than
  72 hours;
- anyone else's reaction.

Alternatives:
- **Relay only a thumbs-up.** Henk would then decide what a reaction means. Rejected: that
  is Pam's rule, and the contract stays the same when Pam later gives other emoji a meaning.
- **Keep the table in memory.** Simpler, and no reference on disk. Rejected by the owner's
  decision: an OK must survive a restart.
- **Let Pam name the target by Signal timestamp.** Pam would need Signal's timestamps, which
  she never sees. The outbox id is the one name both sides already share.
- **Relay removals.** It would need a second kind or a flag, and Pam has no use for it.

## Where relayed text lives and how it is deleted

Relay text does not cross Cloudflare: Henk reaches ntfy over the tailnet, and Pam uses the
tailnet endpoint `http://vps:2586` for relay traffic. The owner's other ntfy pushes still use
the public hostname and carry no relay text.

| Place | What sits there | How long | How it is deleted |
|---|---|---|---|
| Owner's phone (Signal / Molly) | The whole group conversation, both directions | Until deleted; with the suggested 4-week disappearing-messages timer, 4 weeks | The timer, or delete in the app |
| A configured extra member's phone (only if `members` lists one) | The whole group conversation, Pam's output included, from when they joined | As on the owner's phone; the group timer applies to them too | The timer, or that person deleting it; the owner cannot delete it for them |
| Signal service | End-to-end ciphertext in transit | Seconds while rp5 is connected. Undelivered messages are queued for a limited time (inferred, about 30 days) | Automatic on delivery; Signal cannot read it |
| Bridge on rp5 (signal-cli) | Plaintext in memory while decrypting and encrypting. Attachments switched off and not saved. Message bodies believed not written to its state volume (inferred; task 7.2) | Transit | Nothing kept. The state volume (keys, group membership) is backed up and pushed to the vps, so task 7.2 confirms it holds no message text |
| Henk process on rp5 | Text in memory until published or sent: normally under a second, at most 10 minutes while waiting during an ntfy outage. The channel reference (not text) until Pam's ack, at most 72 h | Transit | Freed after publish or send; gone on restart. Never written to disk, logs, audit or any store |
| Henk audit log and relay state files on rp5 | Metadata only: ids, times, sizes, outcomes, cursor, and in the seen record the sent reference of each Pam message (D14) | Audit log: indefinite, backed up. Seen ids and sent references: pruned at 72 h, longer in backups of the audit volume | No text, so nothing to delete |
| vps ntfy cache (`pam-inbox`, `pam-outbox`) | The envelopes, text in clear | Up to 72 h (`cache-duration: 72h`, homelab docs `services/monitoring.md` ntfy section). The cache file is excluded from backups (homelab docs `operations/backup-recovery.md`) | Expires automatically. Sooner: an admin deletes the topics' rows from the vps cache database (procedure documented in the docs task, unverified) |
| Workstation (Pam) | Whatever Pam keeps | Pam's rules | Governed by Pam's change |

## Rule and document wording

These are tasks (group 10), not edits made by this change. Each entry gives the current text
verbatim, then the replacement.

1. **NORTH-STAR.md:52-53**
   - Old: "Client data lives only on client-issued machines — a physical wall that stands
     regardless of policy."
   - New: "Client data is handled only where the owner knows it lives and can reasonably
     delete it (the Anamata owners' standard, 2026-11-26). It never enters Henk's model,
     memory, stores or records; it crosses his process only in transit on the Pam relay,
     whose data locations are listed in the homelab docs (Applications → Henk → Pam relay)."
2. **NORTH-STAR.md:59-61**
   - Old: "Henk's external outputs are structurally owner-only (Signal to one identity,
     deny-all ntfy topics) — the lethal-trifecta comms leg stays cut — which is *why* his data
     circles can widen safely."
   - New: "Henk's external outputs are structurally owner-only (Signal to the owner, in the 1:1
     chat and in one configured group checked to hold only its configured members and Henk's
     number;
     deny-all ntfy topics) — the lethal-trifecta comms leg stays cut — which is *why* his data
     circles can widen safely. The Pam relay carries the owner's own group text, and his
     reactions on Pam's messages, to Pam and Pam's text back to that group only. It is not an output of Henk's model: no turn, tool or
     store touches it."
3. **NORTH-STAR.md:28-30**
   - Old: "Every Henk message must either genuinely need the owner, or be something the owner
     asked for. Owner-scheduled sends (reminders) are fine; system-scheduled digests,
     heartbeats, and "all is well" messages remain banned."
   - New: the same text, followed by: "Messages in the Pam relay group are Pam's, not Henk's,
     and follow Pam's rules. Henk says only three fixed lines there: that Pam is not answering,
     that an item was not passed, or that a message was lost."
4. **NORTH-STAR.md:93**
   - Old: "Not a holder of client data or of credentials beyond his own scoped tokens."
   - New: "Not a holder of client data — Pam's relay traffic crosses his process in transit
     only, never his model, memory, stores or records — nor of credentials beyond his own
     scoped tokens."
5. **NORTH-STAR.md roadmap table:** add a row.
   - `| 7 | Pam relay | One configured Signal group relayed to Pam on the workstation over two deny-all ntfy topics under relay contract v1 (authenticated, direction-bound); plain text and the owner's reactions on Pam's messages only; membership-checked; Henk's model never sees it |`
6. **AGENTS.md:56**
   - Old: "- DM-allowlisted to the owner only; unknown senders get nothing."
   - New: "- DM-allowlisted to the owner only; unknown senders get nothing. One exception: the
     owner's text in one configured Signal group, and his reactions on Pam's messages there,
     are relayed to Pam and never reach Henk's model."
7. **AGENTS.md:59-60**
   - Old: "- Runs containerized with scoped tokens only — no `~/.ssh`, no broad API keys, no
     work/Anamata credentials or data, ever (Tier W)."
   - New: "- Runs containerized with scoped tokens only — no `~/.ssh`, no broad API keys, no
     work/Anamata credentials, ever; work text only as Pam-relay traffic in transit, never read
     by the model, stored, recorded or logged (Tier W)."
8. **README.md:39-41**
   - Old: "- **Owner-only.** Only the configured owner's DMs are processed; everything else
     (strangers, groups) is dropped silently and logged. Empty/unknown senders can never
     match."
   - New: "- **Owner-only.** Only the configured owner's DMs are processed; everything else
     (strangers, groups) is dropped silently and logged, except the owner's plain text in the
     one configured Pam group and his reactions on Pam's messages there, which are relayed to
     Pam unread. Empty/unknown senders can never
     match."
9. **README.md:68-69**
   - Old: "- **Scoped secrets only.** No `~/.ssh`, no broad API keys, no work/Anamata
     credentials or data (Tier W), ever."
   - New: "- **Scoped secrets only.** No `~/.ssh`, no broad API keys, no work/Anamata
     credentials, ever. Work text appears only as Pam-relay traffic in transit (Tier W)."
10. **README.md:77-78 (mermaid)**
    - Old: "`allow -- stranger/group --> drop[(drop + log)]`"
    - New: that line, plus "`adapter -- owner text in Pam group --> relay[Pam relay\nntfy pam-inbox / pam-outbox]`".
11. **README.md:99**
    - Old: "Strangers and group messages get nothing more than before: no receipt, no typing,
      no reply."
    - New: "Strangers and other group messages get nothing more than before: no receipt, no
      typing, no reply. A message in the Pam group is marked read once Pam has picked it up,
      and never shows typing."
12. **README.md:146 paragraph**
    - Add after it: "Messages in the Pam group are Pam's and fall outside these classes. Henk's
      own lines there are three fixed sentences: not answering, not passed, lost."
13. **README.md:722**
    - Old: "- [ ] **Group ignored** — a group message (even containing the owner) is dropped."
    - New: four items:
      - "- [ ] **Group ignored** — a message in any group other than the Pam group (even from
        the owner) is dropped."
      - "- [ ] **Pam group, stranger** — a non-owner's message in the Pam group is dropped."
      - "- [ ] **Pam group, owner** — the owner's text reaches Pam, turns read on her ack, gets
        a reply, and a canary string is absent from the audit log, store and `docker logs`."
      - "- [ ] **Pam group, photo** — a photo gets the not-passed line."
14. **brief (~/Coding/homelab-ai-revised.md)**
    - After line 27, add: "**REFINED 2026-11-26 (Anamata owners' standard, relayed by the
      owner):** Anamata and (potential) client data may cross personal infrastructure in
      transit when it is managed well, its locations are known and it can reasonably be
      deleted. First use: Henk's Pam relay, where work text crosses rp5 and the vps ntfy cache
      (72 h) but never Henk's model, memory or stores; locations are in the homelab docs."
    - Line 26 keeps its history with "(transit refined 2026-11-26 below)" appended.
    - Line 105
      - Old: "1. Anamata/client data? → work Anthropic account on work systems. Full stop."
      - New: "1. Anamata/client data? → processed only by a work agent on the approved Anamata
        account; it may cross personal infrastructure in transit only where it is managed,
        located and deletable (Tier W, 2026-11-26)."
    - Line 69
      - Old: "DM-allowlisted to owner only;"
      - New: "DM-allowlisted to owner only (plus one owner-only group relayed to Pam);"
15. **docs/services/applications.md**
    - Line 32
      - Old: "| Henk (Homie Henk) | Pi5 | - | - (Signal DM only) | ACTIVE |"
      - New: "| Henk (Homie Henk) | Pi5 | - | - (Signal DM; one group relayed to Pam) | ACTIVE |"
    - Lines 633-634
      - Old: "Owner-only: DM-allowlisted to the owner, closed toolset."
      - New: "Owner-only: DM-allowlisted to the owner (plus one owner-only group relayed to Pam,
        unread), closed toolset."
    - Line 710
      - Add: "; Pam's answers reach the owner in the Pam group through the same number".
    - Line 773
      - Old: "- Owner-only DM allowlist (matched on the Signal ACI UUID); strangers dropped
        silently."
      - New: "- Owner-only DM allowlist (matched on the Signal ACI UUID); strangers dropped
        silently; the owner's plain text in the configured Pam group is relayed to Pam and
        never read by Henk."
    - Line 783
      - Old: "- Containerized with scoped tokens only — no `~/.ssh`, no broad API keys, no work
        data."
      - New: "- Containerized with scoped tokens only — no `~/.ssh`, no broad API keys, no work
        credentials; work text only in transit on the Pam relay."
    - Plus a new subsection "Pam relay" under Henk, holding:
      - topics, grants, key and contract link;
      - the three lines and the ntfy alerts;
      - the data-location table above;
      - the rotation procedure;
      - the deploy order;
      - rollback.

      NORTH-STAR item 1 points at this subsection.
16. **docs/services/monitoring.md ntfy section:** add `pam-inbox` and `pam-outbox`, their
    grants, the `pam-relay` user and the 72 h retention note.
    **docs/network/security.md:105-112:** add a paragraph saying the relay carries work text in
    transit under the 2026-11-26 standard, rides the existing vps:2586 grant, and adds no ACL
    grant.
17. **Spec Purposes** (after archive; not deltas):
    - channel-adapter `Purpose`
      - Old: "only the configured owner identity is ever processed, nothing else gets a reply,
        a read receipt, or even a typing indicator"
      - New: "only the configured owner identity is ever processed (in the 1:1 chat, or in the
        one configured relay group, whose plain text and reactions on Pam's messages are
        relayed to Pam unread), nothing else
        gets a reply, a read receipt, or even a typing indicator"

## Risks / Trade-offs

A reply of Pam's that arrives during a membership pause can be posted just after the pause
ends, when the pause ends in the instant between the stream handing over the message and
Henk noting the pause state. It never reaches a group that fails the member check, because
that check is the last step before every post. The owner accepted this on 29 Nov 2026
instead of a further change to the send path.

- **[Pam's messages show under Henk's profile name in the group]** → Stated in the proposal.
  One number cannot have two names.
- **[The vps can delay or drop relay traffic]** → The MAC stops forgery and redirection, not
  denial. The owner sees the missing read tick and the not-answering line.
- **[signal-cli may write message text on its volume]** → Task 7.2 verifies before the relay
  is enabled. If text is found, the relay stays off.
- **[The attachment switch name, and whether attachment metadata survives it, are
  unverified]** → Task 7.1. The 1800-byte rule makes a truncated body unrelayable
  regardless.
- **[A read receipt for a group message may need a different address]** → Task 7.3. If it
  fails, the receipt is dropped from scope and the not-answering line remains.
- **[The reaction mapping rests on the bridge's send response and reaction fields]** → Task
  7.3 confirms that the send response's timestamp equals a reaction's
  `targetSentTimestamp`. If it does not, reactions are not relayed, and Pam's approvals,
  which take a thumbs-up only, cannot be given in Signal: they stay switched off and the
  owner approves in the Claude app as today.
- **[A reaction on a Pam message older than 72 hours does nothing, without a word]** →
  Accepted. Pam's approvals expire in minutes, and Pam gives no other reaction a meaning in
  this version.
- **[The member-list endpoint and its identity form are unverified]** → Task 7.5. Until it
  works, the startup check keeps the relay off.
- **[A clock more than 4 minutes off on either host makes every outbound text stale]** → Loud:
  Pam's nudge fallback or undelivered status line, plus the clock discard line.
- **[An ack can arrive after Pam's 8-minute deadline under extreme send failures]** → A
  nudge may arrive twice (group and ntfy); a chat reply arrives in the group after Pam's
  "could not be delivered" line. Never lost; the arithmetic is in the contract.
- **[A hard kill while messages wait]** → The one unannounced inbound loss; the read tick
  never appears.
- **[Relay key leak]** → The contract's stop-both rotation. The vps never holds the key.
- **[Both ends hold the one key, so each must trust the other]** → A compromised Henk could
  forge the owner's thumbs-up toward Pam, and so approve one of Pam's held actions.
  Accepted and stated: Henk is in Pam's trust boundary for approvals, as he is for every
  owner message. The vps is not: it can delay or drop, never forge. Pam's change binds a
  thumbs-up to the one confirmation message it names, which covers a delayed or replayed
  envelope.
  Taking Henk out of that boundary would need the owner's own device to sign, which Signal
  does not offer here.
- **[The group is recreated with a new id]** → The startup check keeps the relay off and
  alerts.
- **[Inbound messages while Henk is down are not buffered]** → Same as the 1:1 chat today
  (inferred). No read tick.
- **[One duplicate after a crash between send and seen-record write]** → Accepted
  at-least-once.
- **[ntfy replay order within one second is unverified]** → Part order is restored by `part`.
  Order between different ids in one second is accepted. Task 7.6 probes it.

## Migration Plan

1. Deploy the image with `signal.relays` unset. Behaviour is identical.
2. Owner-run provisioning in the D10 order:
   - topics and grants;
   - the key on rp5 and the workstation;
   - the bridge attachment switch;
   - create the group, set admin-only adds, link off, and the disappearing-messages timer;
   - read the group id;
   - enable Pam's listener;
   - add the `signal.relays` entry last and restart Henk.
3. Live checks, then `/docs-update`, validate, archive.

**Rollback.**
- Remove the `signal.relays` entry and restart. Every group is dropped again, and the topics
  and grants sit inert.
- Envelopes in flight expire from the ntfy cache within 72 h.
- Audit v7 `relay` records stay. An older image's rehydration reads only event-triage records;
  task 5.6 confirms an older reader skips them.

## Open Questions

None on the wire: relay contract v1 settles them. Henk-side numbers are owner decisions in
the proposal.
