## 0. Sequencing (tests and implementation may start now)

- [ ] 0.1 Note for 10.3 and 10.5: `approval-reactions` must be archived before the re-diff (10.3) and before this change is archived (10.5). Its live checks 7.1-7.4 must be done first, or the owner must decide to archive without them. It MODIFIES four requirements that this change MODIFIES again:
  - `channel-adapter`: "Owner-only allowlist", "Swappable channel-adapter contract", "Outbound sends are serialized";
  - `approval-gate`: "Inline approval over the channel".

  This change's MODIFIED blocks are written against the approval-reactions text. Nothing else waits on it.

## 1. Owner decisions (before building the parts they shape)

- [x] 1.1 Owner OKs the three group lines verbatim:
  - `Pam is not answering right now. Your messages wait up to 72 hours.`
  - `Not passed to Pam: I only pass plain text up to about 1,800 characters. Send it again as text, in shorter pieces.`
  - `One message could not be passed to Pam and is lost. Send it again later.`
- [x] 1.2 Owner OKs the ntfy texts verbatim: the guard alert, the membership alert, the startup alert and the three discard lines (proposal decision 2).
- [x] 1.3 Owner OKs the numbers: 60 s ack timeout, 7-minute sign of life, guard at 30 parts in 10 minutes. The line limits are once per 60 s (not passed) and once per 10 minutes (lost).
- [x] 1.4 Owner picks the membership-mismatch behaviour against the configured `members` (pick: pause both ways, alert, resume by itself).
- [x] 1.4a Owner picks who may talk to Pam (pick: the owner alone; a configured extra member reads only, and their text is dropped without a line in the group).
- [x] 1.5 Owner decides on the metadata-only `relay` audit record (pick: yes). If no, the audit-log delta is dropped and a principle-5 exception joins the wording tasks.
- [x] 1.6 Owner OKs the inbound hold: 20 messages, 10 minutes, then the lost line.
- [x] 1.7 Owner picks the disappearing-messages timer on the group (pick: 4 weeks).
- [x] 1.8 Owner OKs the reworded rule sentences in `design.md` ("Rule and document wording").
- [x] 1.9 Owner OKs the reaction rule (proposal decision 9): his emoji on one of Pam's messages of the last 72 hours goes to Pam; removals and every other reaction are ignored without a line; a reaction that cannot be handed on gets the lost line.

## 2. Contract artefacts and tests first

- [ ] 2.1 Create `tests/fixtures/relay_vector_v1.json` in the shape given in `docs/relay-contract.md` ("Known-answer vector"):
  - a throwaway test key that is never deployed;
  - one outbox `text` vector, `part` `[1,2]`, with a `|` and a non-ASCII character in the text;
  - one inbox `ack` vector;
  - one inbox `reaction` vector whose `text` is a thumbs-up with a skin-tone modifier;
  - canonical strings and MACs computed by a reference implementation written for this task.

  Paste the fixture's SHA-256 into the contract document's "Fixture SHA-256" line and hand the file and hash to the Pam author. The contract forbids changing the fixture without a new version.
- [ ] 2.2 `tests/test_relay_contract.py` (agent-relay "The relay implements relay contract v1"):
  - the shared test vector holds;
  - an envelope moved to the other topic fails as a bad MAC;
  - a boolean in an integer field is malformed (`v: true`, `ts` as float, `i` as `1.0`);
  - an outbound text over the part limit is malformed (`[5,5]`, `i > n`, text over 1800 bytes, envelope over 3000 bytes);
  - unknown extra fields are ignored and not covered by the MAC;
  - an uppercase `mac` is a bad MAC;
  - stale (over 72 h) and future (over 300 s) `ts` are discarded as clock;
  - the first discard of a cause raises one line a day: a second same-cause discard that day only counts, a new day raises again, and no discard writes a record.
- [ ] 2.3 Config and startup tests (agent-relay "The relay is configured explicitly and is off by default"):
  - feature unset means today's behaviour (`signal.relays` absent, and empty): the same envelopes give the same dispatcher calls and log lines as pre-change fixtures, and no relay topic is contacted;
  - two relay entries refuse startup, and so do a name other than `pam`, a missing `group_id` and an unknown key; the error names no identifier;
  - members default to the owner alone, and a `members` list without the owner refuses startup;
  - a missing or malformed key refuses startup (absent, 63 or 65 characters, non-hex; not echoed);
  - a key with a trailing newline, in upper case, is accepted and equals its lower-case form;
  - an unknown group keeps the relay off and says so: one startup line, and the direct path answers;
  - no message can choose the destination;
  - the key is removed from `os.environ` after the runtime is built;
  - the sample config ships the placeholder group id;
  - non-positive timing values are refused.
- [ ] 2.4 `tests/test_relay_isolation.py` (agent-relay "Henk's model never sees relayed text"; channel-adapter "A relay message never reaches the agent core"):
  - a canary string is absent from every store and log: `HENK_LOG_LEVEL=DEBUG`, the real httpx and websockets client classes against local stubs, the canary in and out, absent from the audit log, store file, every file under the audit directory, every turn, every SDK session factory call and the captured logs;
  - a relay failure does not leak the text through an exception;
  - the relay message's repr hides the text;
  - an emoji canary (a rare emoji relayed as a reaction) is absent from the same places, and from `repr()` of the relay reaction;
  - a sent-reference canary (a distinctive sent timestamp on a relay send, then reacted to) is present in the seen record and absent from the audit log, every other file under the audit directory, every relay envelope, every turn and every outbound message;
  - no session is touched by relay traffic;
  - the `websockets`, `httpx` and `httpcore` loggers sit at WARNING under `HENK_LOG_LEVEL=DEBUG`.
- [ ] 2.5 Routing and adapter tests (agent-relay "The routing decision comes first"; channel-adapter "Owner-only allowlist", "Signal transport via signal-cli-rest-api"):
  - owner group text is relayed, and a relay-group message becomes a relay message;
  - a stranger in the relay group is dropped;
  - a configured extra member's text is not relayed: nothing published, nothing sent to the group, a log line with the sender and without the text;
  - the owner in another group is dropped;
  - Henk's own sends in the group are never relayed back;
  - malformed group data cannot stop the direct path: `groupInfo` as a string, a list or null, followed by an answered direct message;
  - a group update for the relay group becomes a membership notice;
  - a relay send reaches only the configured group;
  - relay unconfigured means every group is dropped;
  - an owner reaction on a Henk-sent message in the relay group becomes a relay reaction, with the emoji, the timestamp and a target reference; a removed reaction, a reaction on the owner's own message and anyone else's reaction do not;
  - `send_relay` returns a sent reference minted by the same function as a prompt reference, and none when the bridge reports no timestamp.
- [ ] 2.6 Not-relayable tests (agent-relay "Only plain text is relayed, and what is not relayed is said"; channel-adapter "An owner attachment in the relay group becomes a not-relayable notice"). One test per envelope kind, inspecting the keys named in 4.2:
  - a photo gets the not-passed line, and so do a long-text attachment, an `editMessage`, a `remoteDelete`, a sticker and a bodiless message;
  - a 1,900-byte text is not relayed;
  - two refused items in one minute give one line;
  - a reaction never gets the not-passed line;
  - a quoting reply relays its own text;
  - an envelope with `ensure_ascii` off fits where escaping would not (an emoji-heavy 1,700-byte text).
- [ ] 2.6a Reaction tests (agent-relay "The owner's reaction on a Pam message is relayed"; contract "`reaction`"):
  - a thumbs-up on Pam's message is relayed: one inbox `reaction` envelope, `ref` the outbox id, `text` the emoji, `part` `[1,1]`, `ts` the reaction's Signal timestamp;
  - a reaction on a later part names the message;
  - the mapping survives a restart (seen record reloaded from disk, before the receive loop starts);
  - a reaction given before the ack is matched (the ack publish held open by a slow stub);
  - a part without a sent reference cannot be reacted to, and a partial send's parts can;
  - a reaction on Henk's own line during a membership pause leaves no record;
  - a removed reaction, a reaction on one of Henk's fixed lines, on an old message (73 hours) and one with an emoji over 64 bytes are silent: nothing published, no line, no record;
  - a reaction that cannot be handed on within 10 minutes is recorded `lost` and gets the lost line;
  - a reaction during a membership pause is recorded `paused` and not published;
  - a reaction that beats the send response is matched once the send returns; with no send in flight an unknown target is dropped at once;
  - an unmatched reaction takes no place in a full queue and never gets the lost line;
  - an outbox `reaction` envelope is discarded as malformed.
- [ ] 2.7 Gate and core tests (approval-gate, agent-core deltas; agent-relay routing):
  - a pending Henk approval survives a relay message, and a relay-group message leaves a pending approval untouched;
  - an approval keyword in the relay group does not approve;
  - a thumbs-up in the relay group approves nothing of Henk's, and is published to Pam;
  - a command in the relay group is text for Pam, plain text with no reset;
  - a relay-group message starts no turn;
  - relay traffic does not enter the queue.
- [ ] 2.8 Inbound tests (agent-relay "Inbound relaying is bounded and a loss is announced"):
  - ntfy unreachable briefly, then back;
  - a message waits too long;
  - a full queue does not block the receive loop (`put_nowait`, `lost` recorded, direct message answered);
  - many losses give one line per ten minutes;
  - a graceful stop records waiting messages `lost`;
  - exactly one inbox envelope per message, with `part` `[1,1]` and `ts` equal to the Signal timestamp.
- [ ] 2.9 Receipt and not-answering tests (agent-relay "The read receipt means Pam has the message", "Henk says once that Pam is not answering"; channel-adapter "A relayed message is marked read when Pam has it", "A relayed message never shows typing"):
  - ack arrives, receipt follows;
  - a repeated ack is a no-op;
  - an ack for an unknown id changes nothing, even during a period;
  - no ack, one line;
  - a second unacknowledged message sends no second line;
  - a known-ref ack ends the period;
  - acked but silent for seven minutes;
  - a busy Pam is not called silent;
  - an answer that overtakes its ack arms nothing (both arrival orders);
  - an unacknowledged reaction starts the period too; an ack for a reaction sends no receipt, ends a period and does not arm the silence rule;
  - at most 500 references are held, oldest dropped;
  - no typing request is ever made for relay traffic.
- [ ] 2.10 Three-line test (agent-relay "Henk speaks in the relay group only in three fixed lines"): Henk sends nothing else to the group over a recorded day of traffic, and nothing at all is sent while membership-paused.
- [ ] 2.11 Outbound tests (agent-relay "Outbound relaying delivers Pam's text once, in order, and fresh"; channel-adapter "A relay send does not interleave with a reply"):
  - Pam's reply reaches the group and is acked;
  - parts are sent in part order;
  - a missing part closes the id after five seconds, with a later part recorded `late`;
  - a stale reply is not sent;
  - a duplicate of a fully sent id is acked again;
  - the seen entry is on disk before the ack is published, and a crash before the ack does not resend: the replayed text is a duplicate and is acked;
  - a restart resumes from the cursor without resending, both from the persisted cursor and after a rejected one;
  - relay frames never reach the intake recorder;
  - a relay send does not interleave with a reply (real adapter lock, slow transport double).
- [ ] 2.12 Membership tests (agent-relay "The relay group's membership is checked"):
  - an unconfigured member pauses the relay: default `members`, a second person added, a group-update envelope; one alert, next outbox text `paused`;
  - a configured extra member does not pause the relay: the same person listed in `members`, no alert, Pam's next fresh reply sent and acked;
  - a configured member who is missing from the group also pauses the relay;
  - the relay resumes by itself;
  - an unreadable member list holds outbound until stale;
  - while paused, inbound is recorded `paused` and not published;
  - a membership change is seen with a full queue: the notice bypasses the queue, the next outbound part waits for a fresh read, and items already waiting are recorded `paused`.
- [ ] 2.13 Guard tests (agent-relay "A runaway guard stops a flood from Pam"):
  - the guard trips: 31 fresh `text` envelopes (parts) in 10 minutes, the first 30 sent, the 31st not sent, the alert states the limit and the window and carries no text;
  - the guard counts parts, not ids: 8 four-part messages trip it at the 31st part;
  - replayed and stale texts do not trip the guard;
  - a restart after a trip does not replay the flood.
- [ ] 2.14 Direct path and replay tests: direct conversation works while ntfy is down, and with the guard tripped. Replay refuses a relay send.
- [ ] 2.15 Audit v7 tests (audit-log deltas):
  - a relayed message is receipted without its text or timestamp, and has no `ts` field;
  - a relayed reaction is receipted with kind `reaction` and the outbox id it names, and without its emoji or a byte length;
  - an outbound message is receipted at its send outcome;
  - a fixed line is receipted;
  - a forged envelope leaves no record;
  - relay records do not disturb rehydration;
  - new records declare version 7;
  - v6 and earlier records still validate.
- [ ] 2.16 Secure-deployment tests:
  - every request the relay can make targets the configured ntfy base URL on vps:2586 and only `pam-inbox` (publish) or `pam-outbox` (subscribe);
  - the relay adds no listening socket, and the compose file declares no new volume or mount;
  - relay state on disk holds no text.

  The grant scenarios (one-way grants, Pam's credential absent, the key never on the vps) are checked live in 8.1 and 8.2.
- [ ] 2.17 **Existing tests that change.** Extend each one; never weaken it. Each keeps its current assertions for a group that is not the configured one, and gains a relay-configured case.
  1. `tests/test_channel_adapter.py::test_group_message_ignored_and_logged`
  2. `tests/test_channel_adapter.py::test_inbound_message_converted`
  3. `tests/test_channel_adapter.py::test_no_send_operation_exposes_an_arbitrary_recipient` (`SEND_OPERATIONS` gains `send_relay: ["text"]`)
  4. `tests/test_channel_adapter.py::test_signal_wire_format_stays_encapsulated` (new neutral relay modules join `MUST_SCAN`)
  5. `tests/test_app.py::test_stranger_dropped_before_reaching_core`
  6. `tests/test_app.py::test_stranger_gets_nothing_with_acknowledgement_enabled`
  7. `tests/test_acknowledgement_guards.py::test_a_stranger_and_a_group_message_get_nothing_end_to_end`
  8. `tests/test_reaction_intake.py::test_a_group_reaction_is_flagged`
  9. `tests/test_reaction_intake.py::test_a_group_reaction_from_the_owner_is_dropped_and_logged`
  10. `tests/test_reaction_intake.py::test_a_non_owner_or_group_reaction_reaches_neither_gate_nor_core`
  11. `tests/test_reaction_intake.py::test_only_target_author_number_binds_the_target`
  12. `tests/test_replay_isolation.py::test_the_null_channel_refuses_and_counts`

  The fixtures use `groupId "g1"`, which must never equal the configured placeholder id. For 8 to 10 the relay-configured case is: the owner's reaction on a Henk-sent message in the configured group becomes a relay reaction and still reaches neither the gate nor the core.
- [ ] 2.18 **Existing tests that must pass untouched**, as proof that Henk's model never sees group text. No edits to these 16, and a diff of their bodies against `main` must be empty at review:
  1. `tests/test_acknowledgement_guards.py::test_the_owner_turn_carries_the_text_alone`
  2. `tests/test_acknowledgement_guards.py::test_the_channel_reference_is_never_audited_persisted_sent_or_put_in_a_turn`
  3. `tests/test_acknowledgement_guards.py::test_acknowledgements_are_not_messages`
  4. `tests/test_reaction_intake.py::test_the_prompt_reference_is_never_audited_persisted_or_put_in_a_turn`
  5. `tests/test_reaction_intake.py::test_a_reaction_envelope_is_never_an_inbound_message`
  6. `tests/test_reaction_intake.py::test_an_owner_reaction_with_nothing_pending_never_reaches_the_core`
  7. `tests/test_reaction_intake.py::test_a_strangers_reaction_is_dropped_and_logged`
  8. `tests/test_app.py::test_owner_message_answered_through_full_path`
  9. `tests/test_app.py::test_pending_approval_unrelated_fails_closed_then_requeues`
  10. `tests/test_app.py::test_command_during_pending_approval_fails_the_action_closed_then_runs`
  11. `tests/test_channel_adapter.py::test_unknown_sender_dropped_and_logged`
  12. `tests/test_channel_adapter.py::test_empty_sender_never_matches_owner`
  13. `tests/test_channel_adapter.py::test_empty_owner_id_refused_at_construction`
  14. `tests/test_channel_adapter.py::test_proactive_send_reaches_owner_without_inbound`
  15. `tests/test_channel_adapter.py::test_long_proactive_message_split_in_order`
  16. `tests/test_replay_isolation.py::test_the_replay_imports_no_channel_intake_or_ntfy_module`
- [ ] 2.19 Mutation-check the isolation tests: route a relay message into `core.submit`, log its text, write it into the audit record, and drop `repr=False`. Each mutation must turn 2.4 or 2.5 red. Do the same for reactions: hand a relay reaction to `gate.deliver_reaction`, log its emoji, publish a removed reaction, and publish a reaction whose target is not in the seen record. Each must turn 2.4, 2.5 or 2.6a red. Revert them afterwards.

## 3. Configuration and envelope

- [ ] 3.1 `henk/config.py`:
  - a `signal.relays` list of entries (`name`, `group_id`, `members`, and optional `ack_timeout_seconds`, `silence_minutes`, `guard_max_envelopes`, `guard_window_minutes`), validated at load: at most one entry in this version, named `pam`, `members` defaulting to the owner and required to contain the owner, unknown keys refused, errors naming no identifier;
  - `PAM_RELAY_HMAC_KEY` validated per the contract when `group_id` is set, and removed from `os.environ` in `build_runtime` and in the replay entry point (`henk/replay/__main__.py`), which starts the SDK subprocess without `build_runtime`. The key is a plain field of `Secrets`; the two tests that pin the secret set (`tests/test_config_sessions.py::test_the_secret_set_is_unchanged`, `tests/test_config_triage.py::test_secrets_from_env_is_unchanged`) gain its name.
- [ ] 3.2 `config.yaml`: `relays: []` with a commented example entry using placeholders only: `group_id` `AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=` and member `+31600000000`. `.env.example`: a `PAM_RELAY_HMAC_KEY=` line with a comment saying it is placed by `token-place` and is never on the vps.
- [ ] 3.3 `henk/relay/envelope.py`: contract v1, implemented to `docs/relay-contract.md`:
  - build, serialize (`ensure_ascii=False`), parse and type-check;
  - the canonical string with the topic;
  - HMAC with a constant-time compare;
  - the three kinds, `reaction` allowed on `pam-inbox` only;
  - the discard causes and the per-day first-discard line.
- [ ] 3.4 `henk/__main__.py`: pin the `websockets`, `httpx` and `httpcore` loggers to WARNING.

## 4. Channel layer

- [ ] 4.1 `henk/channel/base.py`:
  - `RelayMessage(text, timestamp, channel_ref)` with `text` as `field(repr=False)`;
  - `RelayReaction(emoji, timestamp, target_ref)` with `emoji` as `field(repr=False)`;
  - the content-free types `NotRelayable` and `RelayMembershipChanged`;
  - `send_relay(text)` on `ChannelAdapter`, documented as relay-only with a fixed destination, returning the outcome and a sent reference.
- [ ] 4.2 `henk/channel/signal.py`, in `_convert`:
  - a relay branch with `isinstance` guards on `groupInfo` and its fields, wrapped so any exception drops the item with a text-free log line;
  - for the configured group and the owner sender, the keys inspected are `dataMessage.message`, `dataMessage.attachments` (any entry, `text/x-signal-plain` included), `dataMessage.sticker`, `dataMessage.remoteDelete`, `editMessage`, and the update type on `groupInfo`. They yield `RelayMessage`, `NotRelayable` or `RelayMembershipChanged`;
  - a body over 1800 bytes is `NotRelayable`;
  - a `reaction` from the owner in the configured group with `isRemove` false and `targetAuthorNumber` equal to Henk's account yields `RelayReaction`, its target reference minted by `_mint_sent_ref`; every other group reaction converts as today;
  - `send_relay` sends to the configured group under `_send_lock` with the normal retry path and no failure notice.
- [ ] 4.3 `henk/app.py`: `Dispatcher.on_inbound` routes the four relay types to the relay as its first branch, through a bounded `asyncio.Queue` with `put_nowait`. A full queue records `lost`. `RelayMembershipChanged` does not take the queue: it marks the member read stale at once. A `RelayReaction` is looked up before admission. The gate, the core and acknowledgement are never called for these types.
- [ ] 4.4 `henk/replay/harness.py`: the null channel refuses and counts `send_relay`.

## 5. Relay, audit and wiring

- [ ] 5.1 `henk/relay/inbound.py`:
  - the publisher task: one envelope per message, retry with backoff, 20 messages and 10 minutes;
  - a relay reaction whose target reference is in the seen record is published as a `reaction` envelope through the same queue; any other is dropped with an emoji-free log line;
  - `published`, `lost` and `not_relayed` records;
  - the not-passed line (once per 60 s) and the lost line (once per 10 minutes);
  - `lost` at graceful shutdown.
- [ ] 5.2 `henk/relay/presence.py`:
  - the channel-reference map (500 entries, 72 h);
  - the receipt on a known-ref ack through `OwnerAcknowledgement.receipt`;
  - the acked-and-unanswered count, the latest-sign-of-life clock and the not-answering line rules (60 s, 7 minutes, ended only by a known-ref ack).
- [ ] 5.3 `henk/relay/outbound.py`:
  - the outbox subscriber, reusing the intake stream, liveness and rejected-cursor fallback, with relay frames never passed to the intake recorder;
  - part collection with the 5 s wait and per-(`id`, `part`) dedup;
  - the 4-minute send-time stale check;
  - `send_relay`, then the inbox `ack` after all parts, and a re-ack for a fully sent duplicate;
  - order: the seen entry on disk when sending ends, then the ack, then the record, then the cursor; the seen entry of a text keeps the sent reference of every part sent (references and ids only, 72 h);
  - the reference lookup: filled in memory the moment `send_relay` returns, before the write and the ack publish; loaded from the seen record before the receive loop starts; reactions with an unknown target wait (at most 20) while a relay send is in flight and are looked up again when it returns.
- [ ] 5.4 `henk/relay/membership.py`:
  - the member-list read via the bridge (endpoint per 7.5);
  - the startup group check with its alert;
  - the comparison of the actual members with the configured `members` plus Henk's own account;
  - the pause-both-ways state with its alert and self-resume;
  - unknown membership holds outbound.
- [ ] 5.5 `henk/relay/guard.py`: count outbox `text` envelopes (parts) actually sent, checked before each part. The part that would exceed the limit is not sent and trips the guard; send one alert stating the limit and the window, and keep consuming as `paused` until restart.
- [ ] 5.6 `henk/audit/`: `audit-record.v7.schema.json` with the `relay` record (`relay` name field, no inbound `ts`) and the writer. Confirm the previous image's `read_audit_records` and rehydration skip unknown record types; this backs the rollback claim.
- [ ] 5.7 `henk/runtime.py` and `henk/app.py`: wire the relay tasks only when `group_id` is set and the startup check passes, handing them the SAME adapter instance. Relay task failures are reaped like the other background tasks.
- [ ] 5.8 Run the full suite and lint as CI runs them, then `openspec validate pam-group-relay --strict`.

## 6. Publication safety

- [ ] 6.1 **Main session only** (subagents cannot commit `.githooks/*`): add to `.githooks/pre-commit` a pattern that blocks added lines naming a group id (`group_id`, `groupId`) whose value is not the placeholder, with a self-test for both cases (repo-publication delta). Member identities are phone numbers or UUIDs, which the existing patterns already catch; add a self-test with a `members` entry to prove it.
- [ ] 6.2 Owner adds the real group id and every configured member identity as exact-match rules to the untracked local-checks file.
- [ ] 6.3 Before each commit, grep the change, `docs/relay-contract.md`, `config.yaml` and the fixture for tailnet addresses, phone numbers, real UUIDs, real group ids and real member identities. Only placeholders and the throwaway test key may remain.

## 7. Probes and verification of unknowns

Run before the parts that depend on them, on scratch topics or the deployed bridge, read-only where possible.

- [ ] 7.1 **UNVERIFIED** The bridge's switch for not downloading attachments in json-rpc mode, believed to be `JSON_RPC_IGNORE_ATTACHMENTS=true`. Steps:
  - read the signal-cli-rest-api 0.101 source;
  - add the switch to `docker-compose.yml`;
  - after deploy, send a test photo and confirm that no file appears on the `henk_signal-cli-config` volume;
  - confirm that the envelope still carries the attachment metadata.
- [ ] 7.2 **UNVERIFIED** signal-cli writes no message text to its state volume. After relaying a canary, search the volume read-only for it. If it is found, the relay stays off and the design is revisited.
- [ ] 7.3 **UNVERIFIED** The bridge's group recipient form for `/v2/send`, and that its response carries one timestamp. Capture a raw reaction envelope from the group and confirm that its `targetSentTimestamp` equals that timestamp and that `targetAuthorNumber` is Henk's account (the reaction mapping rests on both). Confirm that a read receipt for a group message, addressed to the owner with the message timestamp, shows as read in the group.
- [ ] 7.4 **UNVERIFIED** Signal long text: send about 2,500 characters from the phone to the group, then capture the raw bridge envelope's body length and its attachment list (`text/x-signal-plain`). The 1800-byte rule must reject it either way.
- [ ] 7.5 **UNVERIFIED** The bridge endpoint that lists a group's members, and whether members come as numbers or as UUIDs. Map that form to `owner.id`, to the configured `members` and to Henk's account so the membership check compares like with like, and document the form `members` must use. Until then, the startup check keeps the relay off.
- [ ] 7.6 **UNVERIFIED** ntfy behaviour, probed on a scratch topic on the vps:
  - subscribe with `since=<garbage>`, `since=<well-formed unknown id>` and `since=<id older than the cache>`, recording the status and whether the result is empty or a full replay;
  - publish 5 messages within one second, read them back with `since=all` and from the second id about 10 times, and record the order.

  The design does not depend on the answers (stale rule, seen record, part order). Record them in the notes.

## 8. Deploy (needs the owner; order matters)

- [ ] 8.1 Owner runs `ntfy-provision` on the vps (it needs a real tty; use `--print-only` from the `!` prompt):
  - create topics `pam-inbox` and `pam-outbox`;
  - grant Henk's existing user write on `pam-inbox` and read on `pam-outbox`;
  - create user `pam-relay` with read on `pam-inbox` and write on `pam-outbox`.

  Verify that anonymous access, and each wrong-direction use of either token, is denied.
- [ ] 8.2 Owner generates one key (64 hex characters) and places it with `token-place` as `PAM_RELAY_HMAC_KEY` in rp5's henk `.env` and in Pam's config on the workstation. Never on argv. Confirm it is absent from the vps.
- [ ] 8.3 Deploy the image with the relay unset (README "Redeploying an existing install"), and confirm behaviour is unchanged: an owner DM answers and a group message is dropped.
- [ ] 8.4 Owner creates the Signal group with only himself and Henk's number. If the number lands as an invite, the owner accepts it through the bridge via `docker exec`, like registration. He then:
  - sets "only admins can add members";
  - keeps the group link off;
  - sets the disappearing-messages timer per 1.7;
  - reads the group id (the form that matches the envelope's `groupInfo.groupId`, per 7.5) from the bridge's group list.

  The value never goes into the repo or a chat log.
- [ ] 8.4a Gate for 8.5 and 8.6: Pam's listener accepts, acks and deduplicates `reaction` envelopes, and Pam's test against the three-vector fixture passes with the SHA-256 recorded in the contract. A listener on the two-kind draft would discard every thumbs-up, and Henk would then say Pam is not answering.
- [ ] 8.5 Owner enables Pam's listener on the workstation (Pam's change).
- [ ] 8.6 Owner adds the `signal.relays` entry (`name: pam`, the real `group_id`, `members` omitted for the owner alone) to rp5's locally modified `config.yaml` **last**, using the backup-first recipe, verifies the loader reads it, restarts Henk, and confirms there is no startup alert.
- [ ] 8.7 Live checks over Signal; record latencies in a notes file without any text:
  - the owner's text reaches Pam, turns read on her ack, and gets a reply;
  - with Pam stopped, the not-answering line appears once;
  - a photo gets the not-passed line;
  - a thumbs-up on one of Pam's messages reaches Pam (her log shows a reaction naming that message); a reaction on the owner's own message and a removed reaction reach nothing;
  - after a Henk restart, a reaction on a Pam message sent before the restart still reaches Pam;
  - `yes` in the group with a Henk approval pending leaves it pending;
  - a non-owner test account in the group pauses the relay and raises the membership alert (optional, third account); with that account then listed in `members` and Henk restarted, the relay runs and that account's text is not passed to Pam;
  - the canary is absent from the audit log, store and `docker logs henk-henk-1`;
  - the deployed tailnet ACL equals the one in the homelab docs (no new grant), and a connection from the vps to rp5 on any Henk port is refused (secure-deployment "The relay leaves the ACL unchanged", "Nothing dials in with the relay enabled").

## 9. Docs

- [ ] 9.1 Run `/docs-update` for design.md items 15-16:
  - applications.md edits plus the new "Pam relay" subsection: topics, grants, contract link, the three lines, the alerts, the data-location table, the deploy order, rollback;
  - the monitoring.md ntfy section;
  - the security.md paragraph.

  Present the diff before committing.
- [ ] 9.2 Write the key rotation procedure into the "Pam relay" subsection, following the contract's stop-both steps. State that envelopes cached under the old key are discarded.
- [ ] 9.3 Write the vps cache purge procedure for the two topics into the same subsection, after checking it against the running ntfy version.

## 10. Rule wording, re-diff, archive

- [ ] 10.1 Apply design.md items 1-14 (NORTH-STAR, AGENTS.md, README, brief) verbatim, as OK'd in 1.8.
- [ ] 10.2 Run the Codex review before the PR (`codex-companion.mjs adversarial-review --base main`, focus: relay isolation, authentication and the membership check), and act on its findings.
- [ ] 10.3 Gate 0.1 met (`approval-reactions` archived). Then diff each MODIFIED block in `specs/channel-adapter/spec.md` and `specs/approval-gate/spec.md` against the synced `openspec/specs/` text; only this change's intended edits may differ. Re-run `openspec validate pam-group-relay --strict`.
- [ ] 10.4 After archive, apply design.md item 17 (the channel-adapter Purpose sentence).
- [ ] 10.5 Gate 0.1 met. Run `openspec validate pam-group-relay --strict`, then archive on the feature branch as the last content commit (`openspec archive pam-group-relay --yes`).
