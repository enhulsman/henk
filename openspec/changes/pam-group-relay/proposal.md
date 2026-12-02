## Summary for the owner

### Decisions that are yours

Each decision comes with my pick. The build follows the pick unless you say otherwise.

**1. Henk's three lines in the Pam group.** Henk sends these himself, with no model
involved, and they are the only things he ever says there. Pick: these texts.
- When Pam has not picked up a message within the timeout, or has gone quiet in the middle
  of a conversation, once until she is back:

  `Pam is not answering right now. Your messages wait up to 72 hours.`
- When you send something Henk cannot pass on (a photo or file, a long text, an edit, a
  delete, a sticker), at most once per minute:

  `Not passed to Pam: I only pass plain text up to about 1,800 characters. Send it again as text, in shorter pieces.`
- When a message could not be handed to the vps within 10 minutes, at most once per
  10 minutes:

  `One message could not be passed to Pam and is lost. Send it again later.`

**2. Henk's alerts on his ntfy topic.** These never go to Signal, and none of them carries
message text. Pick: these texts.
- The runaway guard (the numbers follow the config):

  `Henk paused Pam's messages to Signal: Pam tried to send more than <max> within <window> minutes. Restart Henk to resume.`
- A group member nobody configured, or a configured one missing:

  `Henk paused the Pam relay: the Pam group has members that are not configured, or is missing one. It resumes by itself when the members match the configuration.`
- A configured group that Signal on rp5 does not know, at startup:

  `Henk did not start the Pam relay: the configured Pam group is not known to Signal on rp5. Check group_id under signal.relays.`
- Saved relay state on rp5 that cannot be read or written, at startup:

  `Henk did not start the Pam relay: its saved state on rp5 could not be read or written. Details are in Henk's log.`
- The first discarded relay message of each kind on a day. Later ones that day go to the log
  only.
  - `Henk discarded a Pam relay message: the two keys differ or a message was altered.`
  - `Henk discarded a Pam relay message: it was dated in the future or too old; check the clocks on rp5 and the workstation.`
  - `Henk discarded a Pam relay message: it was not in the relay format.`

**3. The numbers.** All are config values. Pick: these numbers.
- The not-answering line follows **60 seconds** without Pam's pickup. It also follows
  **7 minutes** without any sign of life while Pam has picked up a message and not answered
  it. 7 minutes is her 5-minute turn limit plus margin.
- Henk sends at most **30 of Pam's message parts within 10 minutes**. A 31st is not sent and
  trips the runaway guard. Pam keeps herself to 12 parts per 10 minutes, so this only catches
  a fault.

**4. Who may be in the Pam group.** This is configuration, not a fixed rule. Henk's config on
rp5 lists the allowed members; by default that is you alone (plus Henk's number). To share the
group later, you add the person's number there and restart Henk: one line. Pick: when someone
is in the group who is not configured, or a configured member is missing, Henk pauses in both
directions, alerts, and resumes by itself when the group matches the config again. That guards
against someone nobody configured; it does not block sharing. Alternative: alert only and keep
relaying. On your side, also set the group to "only admins can add members" and keep the group
link off.

**4a. Who may talk to Pam.** Pick: you alone in this version. A configured extra member can
read the group, including Pam's answers, but what they type there is not passed to Pam and
Henk says nothing about it in the group (he logs it, without the text). Alternative: pass
every configured member's text. That is a later change, because Pam then has to know who is
speaking, which needs a change to the relay contract.

**5. A relay record in Henk's audit log.** One record per message each way and one per fixed
line, holding time, direction, size and outcome, never the text. Pick: yes. Without it, "every
action leaves a receipt" (North Star principle 5) needs a written exception instead.

**6. A message that cannot reach the vps.** Henk keeps at most 20 such messages, for at most
10 minutes, in memory only. After that the message is lost and the lost line tells you. The
one silent loss is Henk being killed hard while holding one, which shows as a message that
never turns read. Pick: 20 messages, 10 minutes.

**7. A disappearing-messages timer on the Pam group.** Pick: 4 weeks, so mail-derived answers
do not stay on your phone forever. Alternative: off.

**8. The reworded rule sentences** in NORTH-STAR, AGENTS.md, README, the project brief and the
homelab docs. They are quoted old and new in `design.md` under "Rule and document wording".
Pick: the wording given there.

**9. Reactions.** Pick: an emoji you put on one of Pam's messages goes to Pam. Henk passes it
on without reading meaning into it; Pam decides what it means (in her approvals change, a
thumbs-up on her confirmation message is your OK). It works for Pam's messages of the last
72 hours. Taking a reaction back, and a reaction on anything else in the group, does nothing
and gets no line. A reaction that could not be handed on gets the same lost line as a
message. Alternative: pass only a thumbs-up.

### What changes for you

- **The group.** You make one Signal group with yourself and Henk's number in it. Whatever
  plain text you type there goes to Pam on your workstation. Henk does not read it, answer it,
  remember it or log it.
- **Sharing it later.** You can add someone: put their number in the Pam relay's `members` in
  Henk's config on rp5 and restart Henk. They then see the whole conversation, Pam's answers
  included, and it stays on their phone under the same disappearing-messages timer. Their own
  messages do not reach Pam in this version. Anyone in the group who is not in the config
  pauses the relay until they leave, and you get an ntfy alert.
- **Pam's answers.** They appear in that group, sent from Henk's number, so Signal shows them
  under Henk's profile name. That is how one number serves two agents.
- **"Read".** Your message shows read once Pam has picked it up, not when it reaches rp5. A
  message that stays "delivered" has not reached Pam.
- **The three lines you may see from Henk there:**
  - "Pam is not answering right now…" when she does not pick up or goes quiet;
  - "Not passed to Pam…" when you send something other than plain text;
  - "One message could not be passed…" when Henk could not hand it on.

  Henk says nothing else in that group.
- **What goes through.**
  - Plain text up to about 1,800 characters goes through as one message.
  - A longer text is not split: Henk tells you it was not passed, and you send it in pieces.
  - A photo, file, sticker, edit or delete gets the same line.
  - An emoji you put on one of Pam's messages goes to Pam. Taking it back, or reacting to
    your own message or to one of Henk's lines, does nothing and gets no line.
  - A reply that quotes an earlier message goes through as its own text only; Pam already
    knows her last message.
  - You see no typing indicator in that group.
- **Late replies.** If Henk is down or catching up, Pam's messages older than 4 minutes are not
  posted late into the group, so nothing arrives at an odd hour from a backlog. Pam notices
  within 8 minutes. A reply to you then becomes one ntfy line from Pam saying it could not be
  delivered, without the reply itself; a message Pam started herself (a nudge) comes by ntfy
  instead.
- **Approvals and commands.** Typing `yes` in the Pam group, or putting a thumbs-up on a
  message there, never approves anything of Henk's, and `/new` there does not reset Henk.
  Both go to Pam, who has her own rule for them (Pam's `signal-approvals` proposal).
- **Everything else is unchanged.** Your 1:1 chat with Henk works exactly as today. Any other
  group is still ignored, and so is what anyone but you types in the Pam group.

## Why

Pam handles the owner's work mail and calendar on the workstation, and he wants to reach her
from the same Signal number as Henk instead of from a second number. Henk already owns the
number and the bridge, and has a deny-all ntfy path to the vps. Publisher-push over deny-all
topics carries data between the workstation and rp5 with no inbound connection on either
side. The council reviewed the design and accepted the direction; this version closes the
mechanism gaps it found.

## What Changes

- **Routing first.** An owner text message in one configured Signal group is recognised
  before anything else happens to it and handed to a new relay. It never reaches:
  - the approval gate;
  - the agent core;
  - the command dispatcher;
  - memory, replay or the audit text.
- **One canonical wire contract.** `docs/relay-contract.md` ("Relay contract v1"), with a
  known-answer fixture shared with Pam's repository. It covers:
  - two deny-all ntfy topics on the vps over the tailnet: `pam-inbox` (Henk writes, Pam reads)
    and `pam-outbox` (Pam writes, Henk reads);
  - JSON envelopes with an HMAC-SHA256 code that also binds the topic. The key exists only on
    rp5 and the workstation, so the vps can delay or drop relay traffic but cannot forge it or
    turn it around;
  - acknowledgement in both directions: Pam acks what she received, Henk acks what he sent to
    Signal.
- **Inbound, one envelope per message, no splitting.** Plain text only, up to 1800 bytes. Other
  items get the not-passed line. A short in-memory hold (20 messages, 10 minutes) ends in the
  lost line.
- **Outbound.**
  - Pam's parts are collected and sent in order to the one configured group.
  - Duplicates are re-acked, not resent.
  - Replies older than 4 minutes are never sent late.
  - A cursor that holds no text survives restarts.
- **Reactions.** The owner's emoji on one of Pam's messages is relayed as a `reaction`
  envelope naming that message. Henk keeps, for 72 hours and across restarts, which Signal
  message belongs to which of Pam's messages: references and ids only, never text. Every
  other reaction is dropped as today.
- **Signals to the owner.**
  - A read receipt when Pam acks.
  - The not-answering line when she does not, or when she goes quiet; only an ack for a real
    message ends that state.
- **Safety checks.**
  - Membership is checked against configuration (`members`, default the owner alone): a
    member nobody configured pauses the relay both ways until the group matches again.
  - Only the owner's text is relayed; a configured extra member reads but is not relayed.
  - A startup check that the configured group exists.
  - Daily first-discard alerts.
  - A runaway guard that counts only fresh, sent messages.
- **Records and hygiene.**
  - A metadata-only `relay` audit record (schema version 7, named `pam`).
  - The bridge is set not to keep attachments.
  - The real group id never enters the repository, and the pre-commit gate learns its shape.
- **Configuration as a list.** `signal.relays` holds entries `{name, group_id, members}`. This
  version accepts exactly one, named `pam`; a second relayed group is later a configuration
  and specification change, not a schema change.
- **Off by default.** With `signal.relays` absent or empty, Henk behaves exactly as today.

## Capabilities

### New Capabilities

- `agent-relay`: Henk's side of relay contract v1. It covers:
  - model isolation;
  - routing key and robustness;
  - plain-text scope and the not-passed line;
  - the owner's reaction on a Pam message;
  - bounded inbound hold and the lost line;
  - read receipt on ack and the not-answering line;
  - the three-line rule;
  - outbound part collection, staleness and acks;
  - membership checks;
  - the runaway guard;
  - independence from the direct path;
  - replay exclusion.

### Modified Capabilities

- `channel-adapter`:
  - the allowlist gains the one relay-group exception;
  - conversion yields relay messages, relay reactions and content-free notices behind type
    guards;
  - the contract gains `send_relay` with a fixed destination, returning a sent reference;
  - serialization covers relay sends;
  - acknowledgement covers receipts on Pam's ack.
- `approval-gate`: keywords and the unrelated-message cancel apply to direct messages only.
- `agent-core`: only direct owner messages become turns, enter the queue or are dispatched as
  commands.
- `audit-log`: schema version 7 with the `relay` record type, which carries metadata and never
  content.
- `secure-deployment`: Henk's two ntfy grants and the relay key join the secret inventory, and
  Pam's credentials stay out. The relay adds no network surface.
- `repo-publication`: the pre-commit gate catches a real Signal group identifier.

## Impact

- **Code:**
  - `henk/channel/signal.py`, `base.py`, `allowlist.py`;
  - `henk/app.py`;
  - a new `henk/relay/` package (envelope, inbound publisher, acks and lines, outbox
    subscriber, membership, guard);
  - `henk/config.py`, `henk/runtime.py` and `henk/__main__.py` (logger pinning);
  - `henk/audit/` (v7);
  - `henk/replay/harness.py`;
  - `.githooks/pre-commit`;
  - the new `docs/relay-contract.md` and `tests/fixtures/relay_vector_v1.json`.
- **Dependencies:** none (HMAC, UUID and JSON are in the standard library).
- **Infrastructure:**
  - two ntfy topics and grants on the vps, plus Pam's ntfy user `pam-relay`;
  - one new secret in rp5's `.env`;
  - one bridge environment switch;
  - no new port, listener, volume, mount or ACL grant.
- **Data:**
  - relayed text sits in the vps ntfy cache for up to 72 hours (not backed up) and in Henk's
    memory in transit;
  - it does not cross Cloudflare;
  - `design.md` has the full table.
- **Transport.** ntfy is kept for now. `design.md` (D1) records when to revisit it: a direct
  tailnet link, or Pam moving to rp5, where the hop disappears.
- **Tests:** 12 existing tests change by extension and 16 stay untouched as proof of
  isolation. Both lists are in `tasks.md`.

## Left out (later changes)

- Anything about Pam's approvals beyond carrying the owner's text and reaction. That is
  Pam's own change, `signal-approvals`.
- Removing a reaction, and reactions on anything but Pam's messages.
- A configured member other than the owner talking to Pam. Pam would have to know who is
  speaking, which needs a sender field in the relay contract.
- More than one relayed group (the config is already a list).
- Attachments.
- Pam on rp5.
- Encryption of relay bodies. Listed in `design.md` as an alternative: the vps would hold
  ciphertext only, at the cost of a crypto dependency on both sides.
- Typing indicators in the Pam group.
- Relaying edits and quoted content.
- A key id for rotation without a stop.
