## ADDED Requirements

### Requirement: Henk's model never sees relayed text
Text relayed between the owner's relay group and Pam, in either direction, SHALL NOT reach any of these:
- any agent prompt or turn content;
- the memory store or its recall block;
- the capture inbox or the reminders store;
- the handoff archive or its digest;
- any triage recording or replay output;
- any audit record or any persisted file;
- any log line at any level the process emits;
- the message or `repr` of any exception or object the relay raises or logs.

The relay SHALL hold relayed text only in process memory, and only for as long as it takes
to publish or send it. `RelayMessage.text` SHALL be excluded from the type's `repr`.

The emoji of a relayed reaction is relayed text under every rule of this requirement, and
`RelayReaction.emoji` SHALL be excluded from the type's `repr`.

The `websockets`, `httpx` and `httpcore` loggers SHALL be pinned to WARNING whatever
`HENK_LOG_LEVEL` says, so that no transport library logs a request or response body.

No code path SHALL hand a relay message, or its text, to the agent core, the approval gate
or the owner-command dispatcher. This is the headline requirement of this capability: every
other requirement here is subordinate to it.

#### Scenario: A canary string is absent from every store and log
- **WHEN** the relay is enabled, `HENK_LOG_LEVEL` is DEBUG, the owner sends the text "canary-7f3a" in the relay group, and Pam answers with an outbox text containing "canary-9c1e", and both are relayed through the real HTTP and websocket client classes against local stubs while all log output is captured
- **THEN** neither canary appears in any of these: the audit log, the store database, the triage recording or replay directories, any other file on the audit volume, any agent-turn content, any SDK session, or the captured log output

#### Scenario: A relay failure does not leak the text through an exception
- **WHEN** publishing a relayed message fails with a transport error and the failure is logged
- **THEN** the logged line and the exception's message contain neither the text nor the relay group identifier

#### Scenario: The relay message's repr hides the text
- **WHEN** `repr()` is taken of a relay message carrying "canary-7f3a"
- **THEN** the result does not contain "canary-7f3a"

#### Scenario: A relayed reaction's emoji is absent from every store and log
- **WHEN** the relay is enabled, `HENK_LOG_LEVEL` is DEBUG, and the owner puts a thumbs-up on one of Pam's messages in the relay group while all log output is captured
- **THEN** the emoji appears in no audit record, no persisted file, no agent-turn content and no captured log line, and `repr()` of the relay reaction does not contain it

#### Scenario: No session is touched by relay traffic
- **WHEN** relay traffic flows in both directions while an owner agent session is open
- **THEN** the session receives no input, its audit record lists no relay content, and no model tokens are spent on relay traffic

### Requirement: The relay implements relay contract v1
Henk's relay SHALL implement relay contract v1 as written in `docs/relay-contract.md`. That
covers:
- topics and grants;
- the envelope fields and their JSON types;
- the key format;
- the direction-bound MAC over `v|topic|id|ts|kind|ref|part|text`;
- the checks on receipt and their discard causes;
- acknowledgement in both directions;
- the `reaction` kind and its rules;
- part rules and size limits;
- outbound timing;
- rate bounds.

Where the spec and the contract differ, the contract wins and the spec is corrected. Henk's
tests SHALL verify his implementation against the known-answer fixture
`tests/fixtures/relay_vector_v1.json`. The fixture's SHA-256 SHALL be recorded in the
contract document when it is created.

For each discard cause (bad MAC, clock, malformed), Henk SHALL publish one fixed line to his
existing notify topic on the first discard of that cause in a day, carrying no envelope
content:
- bad MAC: `Henk discarded a Pam relay message: the two keys differ or a message was altered.`
- clock: `Henk discarded a Pam relay message: it was dated in the future or too old; check the clocks on rp5 and the workstation.`
- malformed: `Henk discarded a Pam relay message: it was not in the relay format.`

Later discards of the same cause that day SHALL be counted in the log only. A discarded
envelope SHALL never produce an audit record.

#### Scenario: The shared test vector holds
- **WHEN** Henk computes the MAC for each vector in `tests/fixtures/relay_vector_v1.json` with the fixture's key and topic
- **THEN** each result equals the vector's expected value, and each canonical string equals the fixture's

#### Scenario: An envelope moved to the other topic fails
- **WHEN** an authentic inbox envelope that Henk published is re-posted on `pam-outbox`
- **THEN** Henk discards it as a bad MAC and sends nothing to Signal

#### Scenario: A boolean in an integer field is malformed
- **WHEN** an otherwise valid outbox envelope arrives with `v` set to `true`, or with `ts` as a float
- **THEN** it is discarded as malformed and nothing is sent

#### Scenario: The first discard of a cause raises one line a day
- **WHEN** two outbox envelopes with bad MACs arrive on the same day
- **THEN** exactly one bad-MAC line is published to Henk's notify topic, the log counts both, and no relay record is written for either

#### Scenario: An outbound text over the part limit is malformed
- **WHEN** an outbox `text` arrives with `part` `[5, 5]` or with a text longer than 1800 bytes
- **THEN** it is discarded as malformed and nothing is sent

### Requirement: The relay is configured explicitly and is off by default
The relay SHALL be configured as a list, `signal.relays`, whose entries each have:
- `name`: the relay's name, which is also the `relay` field of its audit records;
- `group_id`: the Signal group the relay serves;
- `members`: the identities allowed in that group besides Henk's own account, in the form
  the bridge reports members in. When omitted, it SHALL default to the owner identity alone.
  When given, it SHALL contain the owner identity;
- optional timing values: `ack_timeout_seconds` (default 60), `silence_minutes` (default 7),
  `guard_max_envelopes` (default 30) and `guard_window_minutes` (default 10).

In this version Henk SHALL accept at most one entry, and its `name` SHALL be `pam`. More than
one entry, another name, a missing `group_id` or an unknown key SHALL refuse startup with an
error that says what is wrong and echoes no identifier. The list shape exists so that a
second relayed group is a configuration and specification change later, not a schema change.

The relay SHALL be enabled exactly when `signal.relays` holds one entry. With the key absent
or the list empty, all of these hold:
- no relay component is constructed;
- no relay topic is contacted;
- inbound handling is identical, bit for bit, to the behaviour before this change, so every
  group message and group reaction is dropped.

When the relay is enabled, configuration loading SHALL fail with an explicit error, without
echoing any secret value, in either case:
- `PAM_RELAY_HMAC_KEY` does not meet the contract's key format;
- any relay timing value is not a positive number.

The relay key SHALL be removed from the process environment once the runtime is built, as the
calendar key is.

At startup with the relay enabled, Henk SHALL read the configured group from the bridge.
When the bridge does not know the group:
- the relay stays off;
- Henk publishes one fixed line to his notify topic:
  `Henk did not start the Pam relay: the configured Pam group is not known to Signal on rp5. Check group_id under signal.relays.`
- the direct path starts normally.

When the group is known but the relay's saved state on rp5 (the record of replies already
sent, or the outbox position) cannot be read, written or confirmed at startup:
- the relay stays off, and nothing restarts it until Henk is restarted;
- Henk publishes one fixed line to his notify topic, once, naming no path and no content:
  `Henk did not start the Pam relay: its saved state on rp5 could not be read or written. Details are in Henk's log.`
- the direct path starts normally.

The relay group identifier, its members, the topic names and the destination of every relay
send SHALL come from configuration and code only, never from any message, model output or
envelope field.

#### Scenario: Feature unset means today's behaviour
- **WHEN** `signal.relays` is absent or empty and the owner sends a text message in any group
- **THEN** it is dropped and logged exactly as before this change, no relay topic is contacted, and no relay record is written

#### Scenario: A missing or malformed key refuses startup
- **WHEN** `signal.relays` holds one entry and `PAM_RELAY_HMAC_KEY` is absent, 63 or 65 characters long, or contains a non-hexadecimal character
- **THEN** startup fails with an error naming the variable and not echoing its value

#### Scenario: A key with a trailing newline is accepted
- **WHEN** `PAM_RELAY_HMAC_KEY` is 64 hexadecimal characters followed by a newline, in upper case
- **THEN** startup succeeds and the key decodes to the same 32 bytes as its lower-case form

#### Scenario: An unknown group keeps the relay off and says so
- **WHEN** the relay is enabled and the bridge does not list the configured group
- **THEN** no relay task starts, exactly one startup line is published to the notify topic, and an owner direct message is answered normally

#### Scenario: Unusable saved state keeps the relay off and says so
- **WHEN** the relay is enabled, the group check passes, and the record of sent replies cannot be read or the outbox position cannot be written or confirmed
- **THEN** no relay task starts, exactly one saved-state line is published to the notify topic, and an owner direct message is answered normally

#### Scenario: Two relay entries refuse startup
- **WHEN** `signal.relays` holds two entries
- **THEN** startup fails with an error saying that this version relays one group only, naming no group identifier or member

#### Scenario: Members default to the owner alone
- **WHEN** the one `signal.relays` entry has no `members` key
- **THEN** the allowed members are the owner identity alone, and a configured `members` list without the owner identity refuses startup

#### Scenario: No message can choose the destination
- **WHEN** an outbox envelope carries any extra field naming a group, a number or a recipient
- **THEN** the field is ignored, and the text, if otherwise valid, is sent only to the configured relay group

### Requirement: The routing decision comes first
For every inbound envelope, the decision whether it is a relay message SHALL be the first
thing done with it. It comes before:
- the owner allowlist's owner path;
- the approval gate and the agent core;
- the owner-command dispatcher;
- acknowledgement, audit, memory and replay.

A relay message is an envelope that meets all three conditions:
- it is a group text message;
- its group identifier equals the configured `group_id` exactly;
- its sender equals the configured owner identity exactly.

A relay reaction is an envelope that meets all four conditions:
- it is a reaction that sets an emoji, not one that removes it;
- its group identifier equals the configured `group_id` exactly;
- its sender equals the configured owner identity exactly;
- the author of the message it targets is Henk's own account.

Whether a relay reaction is published is then decided by the relay alone (see "The owner's
reaction on a Pam message is relayed").

Every other envelope from any group SHALL be dropped exactly as before this change, Henk's
own account and sync copies of Henk's sends included.

In this version only the owner talks to Pam. A configured member other than the owner can
read the relay group, but anything that member sends there SHALL be dropped: nothing is
relayed, nothing is said in the group, and the log line names the sender and carries no
text. Letting another member talk to Pam is a later change, because Pam then has to know who
is speaking, which needs a sender field in the relay contract.

The relay branch of conversion SHALL check the type of `groupInfo` and of every nested field
it reads. Any exception inside that branch SHALL drop that one item with a log line that
carries no text, and the receive loop SHALL continue.

A relay message:
- SHALL never cancel, answer or otherwise affect a pending Henk approval;
- SHALL never become a turn;
- SHALL never be dispatched as an owner command: `/new`, `/remember` and every other command
  text in the relay group is plain text for Pam.

A relay reaction SHALL likewise never reach Henk's approval gate, never approve, deny or
cancel a pending Henk approval, and never become a turn.

#### Scenario: Owner group text is relayed
- **WHEN** the owner sends "what is on my calendar tomorrow?" in the relay group
- **THEN** exactly one inbox `text` envelope carrying that text is published to `pam-inbox`, and nothing reaches the agent core or the approval gate

#### Scenario: A configured extra member's text is not relayed
- **WHEN** the configured `members` are the owner and one other person, and that person sends text in the relay group
- **THEN** nothing is published to `pam-inbox`, nothing is sent to the group, and the drop is logged with the sender and without the text

#### Scenario: A stranger in the relay group is dropped
- **WHEN** a sender other than the owner sends text in the relay group
- **THEN** nothing is published, nothing is sent, and the drop is logged with the sender and without the text

#### Scenario: The owner in another group is dropped
- **WHEN** the owner sends text in a group other than the configured relay group
- **THEN** nothing is published and the drop is logged exactly as before this change

#### Scenario: Henk's own sends in the group are never relayed back
- **WHEN** the bridge reports an envelope in the relay group whose sender is Henk's own account, or a sync copy of a message Henk sent there
- **THEN** nothing is published to `pam-inbox`, no relay record is written, and the drop is logged without any text

#### Scenario: Malformed group data cannot stop the direct path
- **WHEN** an envelope arrives whose `groupInfo` is a string, a list or null, followed by an owner direct message
- **THEN** the first item is dropped with a text-free log line, the receive loop continues, and the direct message is answered

#### Scenario: A pending Henk approval survives a relay message
- **WHEN** a Henk approval prompt is pending in the direct conversation and the owner sends any text in the relay group
- **THEN** the approval stays pending, and a later `yes` in the direct conversation approves it

#### Scenario: An approval keyword in the relay group does not approve
- **WHEN** a Henk approval prompt is pending and the owner sends `yes` in the relay group
- **THEN** nothing is approved or executed, the approval stays pending, and `yes` is published to Pam as plain text

#### Scenario: A thumbs-up in the relay group approves nothing of Henk's
- **WHEN** a Henk approval prompt is pending in the direct conversation and the owner puts a thumbs-up on one of Pam's messages in the relay group
- **THEN** nothing is approved or executed, the Henk approval stays pending, and the reaction is published to Pam

#### Scenario: A command in the relay group is text for Pam
- **WHEN** the owner sends `/new` in the relay group while a Henk session is open
- **THEN** the Henk session is not reset, no command reply is sent, and `/new` is published to Pam as plain text

### Requirement: Only plain text is relayed, and what is not relayed is said
The relay SHALL relay an owner message from the relay group only when all of these hold:
- it is plain text;
- it has no attachment of any kind;
- its text is at most 1800 bytes of UTF-8;
- its inbox envelope encodes to at most 3000 bytes with ASCII escaping off.

Henk SHALL NOT split inbound text.

The following owner items in the relay group SHALL NOT be relayed:
- a message with any attachment, with or without a caption, including Signal's long-text
  attachment;
- a longer text, even when it carries no attachment marker, so that a truncated body can
  never pass as complete;
- an edit;
- a deletion;
- a sticker;
- a message with no text body.

For each such item Henk SHALL write a `relay` record with outcome `not_relayed` and SHALL
send this fixed line to the relay group, at most once per 60 seconds:

`Not passed to Pam: I only pass plain text up to about 1,800 characters. Send it again as text, in shorter pieces.`

A reaction in the relay group never gets the not-passed line. It is either relayed or
dropped without a word (see "The owner's reaction on a Pam message is relayed").
A text message that quotes an earlier message SHALL be relayed as its own text only; the
quoted content SHALL NOT be relayed.

#### Scenario: A photo gets the not-passed line
- **WHEN** the owner sends a photo with a caption in the relay group
- **THEN** nothing is published, the exact not-passed line is sent to the group, and a `relay` record with outcome `not_relayed` exists without the caption

#### Scenario: A 1,900-byte text is not relayed
- **WHEN** the owner sends a plain text of 1,900 bytes with no attachment in the relay group
- **THEN** nothing is published, and the not-passed line is sent

#### Scenario: Two refused items in one minute give one line
- **WHEN** the owner sends a sticker and, 20 seconds later, edits a message in the relay group
- **THEN** exactly one not-passed line is sent

#### Scenario: A reaction never gets the not-passed line
- **WHEN** the owner reacts to his own message in the relay group
- **THEN** nothing is published, nothing reaches the approval gate, no line is sent to the group, and one log line names a dropped reaction without the emoji

#### Scenario: A quoting reply relays its own text
- **WHEN** the owner replies to an earlier message in the relay group with the text "and this one?"
- **THEN** one inbox envelope carrying exactly "and this one?" is published, and the quoted content is not

### Requirement: The owner's reaction on a Pam message is relayed
Henk SHALL keep, for every part of an outbox text he sends to the relay group (a `partial`
send included), the sent reference the adapter returned for it, next to that text's outbox
`id`:
- **In memory at once.** The reference SHALL be findable the moment the relay send returns,
  before the ack is published and before anything is persisted, so that a reaction given
  seconds after Pam's message arrives is matched.
- **Persisted with the seen record** (see "Outbound relaying delivers Pam's text once, in
  order, and fresh"), so that it survives a restart. The seen record SHALL be loaded before
  the receive loop starts.
- **References and ids only**, kept for 72 hours.

A part for which the adapter returned no reference has none: a reaction on it cannot be
matched and is dropped like any other unknown target.

When a relay reaction arrives whose target reference equals a held sent reference, Henk
SHALL publish one inbox `reaction` envelope with:
- a fresh `id`;
- `ts` equal to the reaction's Signal timestamp;
- `text` equal to the emoji, unchanged;
- `ref` equal to the outbox `id` of the message reacted to;
- `part` `[1, 1]`.

A reaction on any part of a multi-part message names that message's one outbox `id`.

A relayed reaction SHALL go through the same bounded queue, retry and limits as a relayed
message (at most 20 items waiting, messages and reactions together, at most 10 minutes). A
lost reaction SHALL be recorded `lost` and announced by the same lost line, whose wording
does not change.

The lookup comes first, before the bounded queue and before the membership pause check:
only a reaction that names a held sent reference takes a place in the queue, or can be
recorded `paused` or `lost`.

The owner can react before the bridge has answered Henk's own send. A relay reaction that
names no held reference while a relay send is in flight SHALL therefore be looked up once
more when that send returns, and dropped only then. At most 20 such reactions wait, the
oldest dropped first.

Every other reaction in the relay group SHALL be dropped with a log line that carries no
emoji, with no group line and no `relay` record, whether or not the relay is paused:
- a reaction that is being removed;
- a reaction on one of Henk's three fixed lines;
- a reaction on the owner's own message, or on any message whose sent reference Henk does
  not hold, one sent more than 72 hours ago included;
- a reaction whose emoji is longer than 64 bytes of UTF-8;
- a reaction from anyone but the owner.

Henk SHALL NOT interpret the emoji: what a reaction means is Pam's rule. Henk SHALL send no
read receipt for a reaction.

#### Scenario: A thumbs-up on Pam's message is relayed
- **WHEN** Henk has sent Pam's outbox text X to the relay group as one Signal message, and the owner puts a thumbs-up on that message
- **THEN** exactly one inbox `reaction` envelope is published with `ref` equal to X's `id`, `text` equal to the thumbs-up and `part` `[1, 1]`, and a `relay` record with direction `in`, kind `reaction` and outcome `published` exists without the emoji

#### Scenario: A reaction on a later part names the message
- **WHEN** Henk has sent Pam's three-part outbox text X, and the owner reacts to the third Signal message
- **THEN** the published `reaction` envelope's `ref` is X's `id`

#### Scenario: The mapping survives a restart
- **WHEN** Henk sends Pam's outbox text X, restarts, and the owner then reacts to that message
- **THEN** one `reaction` envelope with `ref` equal to X's `id` is published

#### Scenario: A reaction given before the ack is matched
- **WHEN** Henk has sent Pam's one-part outbox text X to Signal, his inbox ack for X is still being published, and the owner puts a thumbs-up on that message
- **THEN** one `reaction` envelope with `ref` equal to X's `id` is published

#### Scenario: A reaction that beats the send response is matched
- **WHEN** the bridge's response to the relay send of Pam's outbox text X is delayed by 3 seconds, and the owner's thumbs-up on that message arrives after 1 second
- **THEN** once the send returns, one `reaction` envelope with `ref` equal to X's `id` is published

#### Scenario: An unmatched reaction takes no place in a full queue
- **WHEN** 20 items are waiting and the owner reacts to his own message in the relay group
- **THEN** nothing is recorded `lost`, and no lost line is sent

#### Scenario: A part without a sent reference cannot be reacted to
- **WHEN** the adapter returned no sent reference for Pam's message, and the owner reacts to it
- **THEN** nothing is published and no line is sent to the group

#### Scenario: An over-long emoji is silent
- **WHEN** a relay reaction arrives whose emoji is 65 bytes of UTF-8, on a message whose sent reference Henk holds
- **THEN** nothing is published, no line is sent to the group, and no `relay` record is written

#### Scenario: A removed reaction is silent
- **WHEN** the owner removes a reaction he put on one of Pam's messages
- **THEN** nothing is published, no line is sent to the group, and no `relay` record is written

#### Scenario: A reaction on Henk's own line is silent
- **WHEN** the owner reacts to Henk's not-answering line in the relay group
- **THEN** nothing is published and no line is sent to the group

#### Scenario: A reaction on an old message is silent
- **WHEN** the owner reacts to a Pam message Henk sent 73 hours ago
- **THEN** nothing is published and no line is sent to the group

#### Scenario: A reaction that cannot be handed on is lost aloud
- **WHEN** ntfy stays unreachable for more than 10 minutes after the owner put a thumbs-up on one of Pam's messages
- **THEN** the reaction is recorded `lost`, the exact lost line is sent to the group once, and the reaction is never published

### Requirement: The bridge does not keep attachments
The Signal bridge SHALL be configured not to download or store attachments, so that no file
from the relay group (or any other conversation) is written to the bridge's state volume,
which is in rp5's backup set. Henk relays no attachments and processes none. This SHALL be
verified on the deployed bridge.

#### Scenario: An attachment leaves no file on the bridge volume
- **WHEN** the owner sends a photo in the relay group on the deployed stack
- **THEN** no new file appears in the bridge's attachment directory or anywhere else on its state volume

### Requirement: Inbound relaying is bounded and a loss is announced
For each relay message Henk SHALL publish one inbox `text` envelope with a fresh `id`, `ts`
equal to the Signal message timestamp, and `part` `[1, 1]`.

The receive loop SHALL hand the message to the publisher through a bounded queue with a
non-blocking put, so a slow or failing publish never delays handling of the next inbound
envelope.

When a publish fails, Henk SHALL retry with backoff, in order. At most 20 items (messages
and relayed reactions together) SHALL be waiting at any time, and an item SHALL wait at most
10 minutes. A message is **lost** when
any of these happens:
- the queue is full when it arrives;
- it waits longer than 10 minutes;
- the process stops while it waits.

For every loss Henk SHALL write a `relay` record with outcome `lost` and a text-free log
line. He SHALL also send this fixed line to the relay group, at most once per 10 minutes:

`One message could not be passed to Pam and is lost. Send it again later.`

A hard kill while a message waits is the one unannounced loss. It shows to the owner as a
message that never turns read.

#### Scenario: ntfy unreachable briefly, then back
- **WHEN** ntfy is unreachable as the owner sends a relay message and becomes reachable three minutes later
- **THEN** the message is published once ntfy is back, a `relay` record with outcome `published` exists, and no lost line is sent

#### Scenario: A message waits too long
- **WHEN** ntfy stays unreachable for more than 10 minutes after a relay message arrives
- **THEN** that message is recorded `lost`, the exact lost line is sent to the group once, and the message is never published

#### Scenario: A full queue does not block the receive loop
- **WHEN** 20 relay messages are already waiting and the owner sends another one, followed by a direct message to Henk
- **THEN** the new relay message is recorded `lost` without blocking, and the direct message is answered

#### Scenario: Many losses give one line per ten minutes
- **WHEN** three relay messages are lost within five minutes
- **THEN** exactly one lost line is sent to the group

### Requirement: The read receipt means Pam has the message
Henk SHALL send the owner one read receipt for a relayed message when Pam's authenticated
`ack` for it arrives, and only then.

The rules:
- **Which ack counts:** an `ack` whose `ref` names a relayed message whose channel reference
  Henk still holds.
- **How the receipt is sent:** through the same bounded acknowledgement path as any receipt.
- **Holding the reference:** in memory only, from relaying until the ack arrives, 72 hours
  pass, or the process stops. At most 500 are held, the oldest dropped first.
- **Any other ack:** an `ack` whose `ref` names nothing held (a re-ack, a replay, an unknown
  id) SHALL change nothing.
- **Reactions:** an `ack` naming a relayed reaction SHALL send no read receipt. Henk holds a
  relayed reaction's envelope `id` under the same bounds, only so that its ack can end a
  not-answering period.

#### Scenario: Ack arrives, receipt follows
- **WHEN** the owner sends a relay message and Pam's ack for its id arrives 3 seconds later
- **THEN** exactly one read receipt for that message is sent to the owner at that moment, and none was sent when it arrived

#### Scenario: A repeated ack is a no-op
- **WHEN** Pam's ack for a relayed message arrives a second time, after the first was handled
- **THEN** no second read receipt is sent and nothing else changes

#### Scenario: An ack for a reaction sends no receipt
- **WHEN** Pam's ack naming a relayed reaction arrives
- **THEN** no read receipt is sent, and a not-answering period, if one is running, ends

#### Scenario: An ack for an unknown id changes nothing
- **WHEN** an authenticated ack arrives whose `ref` names no held message, during a not-answering period
- **THEN** no receipt is sent, and the not-answering period continues

### Requirement: Henk says once that Pam is not answering
Henk SHALL send one fixed not-answering line per not-answering period. A period starts, and
the line is sent once, when either holds:
- **No ack in time:** no ack naming a relayed message or relayed reaction has arrived within
  the entry's `ack_timeout_seconds` (default 60) of relaying it.
- **No sign of life:** Henk holds at least one relayed message that Pam has acked and not yet
  answered, and more than the entry's `silence_minutes` (default 7) minutes have passed since Pam's latest sign of life. A sign of
  life is:
  - an authenticated `ack` naming a held message or a held reaction; or
  - any authenticated outbox `text`, whatever its outcome (sent, stale, paused, late).

Henk counts acked-and-unanswered messages: one up for each ack that names a held message,
one down (never below zero) for each new outbox `text` id. An ack that names a held reaction
does not count up, because Pam need not answer a reaction. An ack whose `ts` is earlier than
the `ts` of an outbox `text` Henk has already received does not count up either: Pam
publishes an ack before she starts the turn, so an answer that overtook its ack on the way
is already in. Both `ts` values are Pam's clock. Pam runs one turn at a time and
every finished turn produces an outbox text, so the 7 minutes are measured from the latest
sign of life, never from each message's own ack.

The line is:

`Pam is not answering right now. Your messages wait up to 72 hours.`

Only an authenticated `ack` whose `ref` names a relayed message or relayed reaction Henk
still holds SHALL end the period. Each line SHALL be receipted as a `relay` record with direction `notice`.

A line that falls due while Henk may not send to the group (the relay is paused for a
membership mismatch, or the member list is not verified) SHALL NOT be sent then. The period
has begun all the same. The line SHALL be sent once, at the first moment sending to the
group is allowed again, unless an authenticated `ack` naming a held message or held reaction
has ended the period by then.

**Lost answer:** when Signal's answer to the line is lost, Henk cannot tell whether the
line arrived; he MAY send it again in the same period, which matches the channel's
at-least-once contract.

#### Scenario: No ack, one line
- **WHEN** the owner sends a relay message and no ack for it arrives within 60 seconds
- **THEN** the exact not-answering line is sent to the relay group once, and a `relay` record with direction `notice` exists

#### Scenario: An unacknowledged reaction starts the period too
- **WHEN** the owner puts a thumbs-up on one of Pam's messages, the reaction is published, and no ack for it arrives within 60 seconds
- **THEN** the exact not-answering line is sent to the relay group once

#### Scenario: An acked reaction does not arm the silence rule
- **WHEN** Pam acks a relayed reaction and then sends nothing for 8 minutes, and Henk holds no acked-and-unanswered message
- **THEN** no not-answering line is sent

#### Scenario: An answer that overtakes its ack arms nothing
- **WHEN** Pam's outbox text arrives, and within the same second her ack for the message it answers arrives after it, with an earlier `ts`
- **THEN** the count of acked-and-unanswered messages stays zero, and no not-answering line is sent 8 minutes later

#### Scenario: A second unacknowledged message sends no second line
- **WHEN** the not-answering period has begun and the owner sends another relay message that is not acknowledged within 60 seconds
- **THEN** no second not-answering line is sent

#### Scenario: A known-ref ack ends the period
- **WHEN** an ack naming a held message arrives during a not-answering period, and later a new relay message goes unacknowledged for 60 seconds
- **THEN** one new not-answering line is sent

#### Scenario: Acked but silent for seven minutes
- **WHEN** Pam acks a relayed message and then sends no ack and no outbox text for 7 minutes and 1 second
- **THEN** the not-answering line is sent once

#### Scenario: A busy Pam is not called silent
- **WHEN** the owner sends three relay messages in a row, Pam acks all three at once, and answers one every 4 minutes
- **THEN** no not-answering line is sent, because each answer is a fresh sign of life

#### Scenario: A line due during a pause is said at the resume
- **WHEN** a relayed message goes unacknowledged for 60 seconds while the relay is paused for a membership mismatch, and the relay later resumes with still no ack for it
- **THEN** nothing is sent to the group during the pause, and the exact not-answering line is sent once at the resume

#### Scenario: An ack during the pause cancels the waiting line
- **WHEN** a not-answering line is waiting for a paused relay to resume, and an ack naming the held message arrives before the resume
- **THEN** no not-answering line is sent at the resume

### Requirement: Henk speaks in the relay group only in three fixed lines
Henk's own unprompted messages to the owner SHALL remain exactly two classes: event triage
and owner-scheduled reminders. Messages in the relay group are Pam's, governed by Pam's rules.

Henk himself SHALL send exactly three things there, each a fixed constant with no model
involved:
- the not-answering line;
- the not-passed line, at most once per 60 seconds;
- the lost line, at most once per 10 minutes.

While the relay is paused for a membership mismatch, nothing at all SHALL be sent to the
group.

#### Scenario: Henk sends nothing else to the group
- **WHEN** the relay runs over a recorded day of traffic in both directions, failures, refusals and losses included
- **THEN** every message Henk sent to the relay group is either an outbox text or one of the three fixed lines

### Requirement: Outbound relaying delivers Pam's text once, in order, and fresh
Henk SHALL hold one outbound streaming subscription to `pam-outbox`. It is resumed from a
persisted cursor and guarded by the same liveness and rejected-cursor rules as event intake.
The intake recorder SHALL NOT see relay frames.

For each authenticated `text` id, Henk SHALL:
1. collect its parts, deduplicated per (`id`, `part`);
2. once all `n` parts are present, send them in `part` order; otherwise, 5 seconds after the
   first part arrived, send the parts present, in order, record the gap as `partial`, and
   close the id;
3. before the first part goes to Signal, check the envelope `ts` against the contract's
   send-time stale limit (4 minutes) and record a stale text as `stale`, not sent;
4. send each part to the configured relay group through the adapter's relay send, under the
   one send serialization;
5. once every part of the id has been sent, persist its seen entry, and only then publish
   an inbox `ack` naming the id.

Further rules:
- **Late parts:** a part for a closed id is recorded `late` and not sent.
- **No ack** for a partial, stale, late, paused or failed text.
- **Duplicates:** a duplicate of an id Henk has already fully sent is not sent again, is
  recorded `duplicate`, and is acked again.
- **Persistence:** Henk persists a text's seen entry when its sending ends (all parts sent,
  or the id closed as partial, stale, paused or failed), before any ack for it is published.
  He persists the cursor after the `relay` record is written. Neither file holds text, and
  the seen record keeps entries for 72 hours. The seen entry of a text also holds the sent
  reference of every part that was sent, a `partial` send included, so that an owner
  reaction can be matched to it.
- **Crash:** a crash between a send and its seen record MAY send that one part again, which
  matches the channel's at-least-once contract.

#### Scenario: Pam's reply reaches the group and is acked
- **WHEN** an authenticated one-part outbox `text` arrives with a fresh `ts`
- **THEN** its text is sent to the configured relay group, one inbox `ack` naming its id is published, and a `relay` record with direction `out` and outcome `sent` exists

#### Scenario: Parts are sent in part order
- **WHEN** parts 2 and then 1 of a two-part outbox text arrive within one second
- **THEN** part 1 is sent before part 2, and one ack is published after both

#### Scenario: A missing part closes the id after five seconds
- **WHEN** parts 1 and 3 of a three-part outbox text arrive and part 2 does not arrive within 5 seconds
- **THEN** parts 1 and 3 are sent in order, the id is recorded `partial`, no ack is published, and a part 2 arriving later is recorded `late` and not sent

#### Scenario: A stale reply is not sent
- **WHEN** an authenticated outbox `text` whose `ts` is 5 minutes old reaches the moment of sending, after a restart with a backlog
- **THEN** it is not sent, it is recorded `stale`, and no ack is published

#### Scenario: A duplicate of a fully sent id is acked again
- **WHEN** the same authenticated outbox text arrives again after it was fully sent and acked
- **THEN** it is not sent again, it is recorded `duplicate`, and a second ack naming it is published

#### Scenario: A crash before the ack does not resend
- **WHEN** Henk has sent every part of an outbox text and persisted its seen entry, stops before the ack is published, restarts, and ntfy delivers the text again
- **THEN** nothing is sent to Signal again, the text is recorded `duplicate`, and one ack naming it is published

#### Scenario: Restart resumes from the cursor without resending
- **WHEN** Henk has sent three outbox texts, restarts, and ntfy replays from the persisted cursor or, after rejecting it, replays everything retained
- **THEN** none of the three is sent again, and a fresh text published while Henk was down is sent once if it is within the stale limit

### Requirement: The relay group's membership is checked
Henk SHALL read the relay group's members from the bridge at these times:
- before the relay starts;
- before an outbound send, unless the last successful read is less than 5 minutes old;
- on any group-update envelope for the relay group;
- every 5 minutes while the relay is paused.

**The change notice.** A membership-changed notice SHALL NOT pass through the bounded
inbound queue. It SHALL mark the last successful read as stale at once, so that a full
queue can never hide a membership change and no outbound part is sent before a fresh read
has succeeded. The pause state SHALL be checked again at every publish attempt of a waiting
item: an item still waiting when the relay pauses is recorded `paused` and not published.

**A gap in the receive stream.** A change notice arrives only on Henk's receive stream from
the bridge. Whenever that stream ends, with an error or cleanly, and again when it is
reopened, the last successful read SHALL be marked stale in the same way, so that no
outbound part is sent on a member list read before or during the gap.

**Mismatch.** The group's members SHALL equal the configured `members` plus Henk's own
account. This guards against a member nobody configured; it does not block sharing, because
adding a person is one line in `members` on rp5 and a restart. Unless the members match,
Henk SHALL:
- pause the relay in both directions. Inbound relay messages and relay reactions are
  recorded `paused` and not published. Outbox texts are consumed, recorded `paused`, not sent and not acked. Nothing is
  sent to the group;
- publish one fixed line to his notify topic:
  `Henk paused the Pam relay: the Pam group has members that are not configured, or is missing one. It resumes by itself when the members match the configuration.`

The relay SHALL resume by itself at the first read that shows the configured members again.

**Failed read.** A member-list read that fails SHALL count as unknown. Outbound text is then
held and the read retried. Nothing is ever sent on an unverified membership, and held text
falls under the send-time stale limit.

#### Scenario: An unconfigured member pauses the relay
- **WHEN** `members` is omitted (the owner alone), a second person is added to the relay group, and a group-update envelope arrives
- **THEN** the relay pauses in both directions, exactly one membership line is published to the notify topic, and the next outbox text is recorded `paused`, not sent and not acked

#### Scenario: A receive-stream gap forces a fresh member read
- **WHEN** the members were read less than 5 minutes ago and Henk's receive stream from the bridge ends, by an error or cleanly
- **THEN** the next outbox text is not sent before a fresh member read, and a read made during the gap is not used once the stream is reopened

#### Scenario: A membership change is seen with a full queue
- **WHEN** 20 relay messages are waiting during an ntfy outage, a second person is added to the relay group, and a group-update envelope arrives
- **THEN** the next outbox text is not sent before a fresh member read, that read pauses the relay, and the waiting messages are recorded `paused` and never published

#### Scenario: A reaction during a pause is not published
- **WHEN** the relay is paused for a membership mismatch and the owner puts a thumbs-up on one of Pam's messages
- **THEN** the reaction is recorded `paused` and not published, and nothing is sent to the group

#### Scenario: A reaction on Henk's own line during a pause leaves no record
- **WHEN** the relay is paused for a membership mismatch and the owner reacts to one of Henk's fixed lines
- **THEN** nothing is published and no `relay` record is written

#### Scenario: A configured extra member does not pause the relay
- **WHEN** the same second person is listed in `members` and Henk has restarted
- **THEN** the membership check passes, no membership line is published, and Pam's next fresh reply is sent to the group and acked

#### Scenario: The relay resumes by itself
- **WHEN** the unconfigured member is removed while the relay is paused
- **THEN** within 5 minutes the relay resumes, and the next fresh outbox text is sent and acked

#### Scenario: An unreadable member list holds outbound until stale
- **WHEN** the member-list read fails for 5 minutes while an outbox text waits
- **THEN** the text is never sent, it is recorded `stale` once the stale limit passes, and no ack is published

### Requirement: A runaway guard stops a flood from Pam
Henk SHALL send at most the entry's `guard_max_envelopes` (default 30) outbox `text`
envelopes (parts) to Signal within its `guard_window_minutes` (default 10). He SHALL check
the count before each part: a part that would exceed it is not sent and trips the guard.
Only parts actually sent count; stale, duplicate,
paused and late envelopes never count.

When the guard trips, Henk SHALL:
- send no further outbox text;
- keep consuming the outbox, recording each skipped text as `paused` and advancing the cursor,
  so that a restart does not replay the flood;
- publish exactly one fixed alert to his existing notify topic, stating the limit and the
  window and carrying no relayed text and no group identifier:
  `Henk paused Pam's messages to Signal: Pam tried to send more than <max> within <window> minutes. Restart Henk to resume.`

The pause SHALL last until the process restarts. Inbound relaying, acknowledgements, read
receipts and Henk's fixed lines SHALL continue while paused.

Pam bounds herself to at most 4 parts per message and 12 `text` envelopes per 10 minutes
(relay contract v1), the same unit the guard counts, so the guard is a backstop that trips
only when Pam misbehaves.

#### Scenario: The guard trips
- **WHEN** 31 fresh authenticated outbox `text` envelopes arrive within 10 minutes
- **THEN** the first 30 are sent, the 31st and every later one are recorded `paused` and not sent, and exactly one alert naming the limit and the window is published, with no relayed text in it

#### Scenario: Replayed and stale texts do not trip the guard
- **WHEN** a lost cursor replays 50 outbox `text` envelopes that are all duplicates or stale
- **THEN** none of them counts toward the guard, and the guard does not trip

#### Scenario: A restart after a trip does not replay the flood
- **WHEN** the guard has tripped and Henk is restarted
- **THEN** no text recorded `paused` is sent, and fresh texts after the restart are relayed normally

### Requirement: The relay never blocks or changes the direct path
The relay SHALL never block or change Henk's direct path. A relay failure of any kind SHALL
NOT stop, delay beyond the non-blocking hand-off, or change the handling of any of these:
- the owner's direct messages;
- event intake;
- reminders;
- approvals.

Relay failures include ntfy being unreachable, Pam staying silent, a rejected cursor, a
tripped guard, a membership pause and a failed relay send.

#### Scenario: Direct conversation works while ntfy is down
- **WHEN** ntfy is unreachable and the owner sends a direct message to Henk
- **THEN** Henk answers it as he would with the relay disabled

### Requirement: Replay never relays
The replay entry point SHALL construct no relay component, publish to no relay topic and
subscribe to none. Its null channel SHALL refuse and count a relay send exactly as it refuses
every other send.

#### Scenario: Replay refuses a relay send
- **WHEN** a replay's channel is asked to send a relay message
- **THEN** nothing is sent, the refusal is counted, and no relay topic is contacted
