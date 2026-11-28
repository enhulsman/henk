# Relay contract v1

The wire contract between Henk (on rp5) and Pam (on the owner's workstation) for the Pam
relay. Henk carries the owner's text from one Signal group to Pam and Pam's text back into
that group. This document is the single canonical statement of everything on the wire.

- Henk's `agent-relay` spec and Pam's `signal-chat` spec each say "SHALL implement relay
  contract v1" and add only their own behaviour.
- Where they and this document disagree, this document wins, and the spec is fixed.

Contract version: **v1**. v1 is a draft until the fixture's SHA-256 is recorded below.
From that moment any change to a rule below is a new version, with a new fixture and a
changelog line.

## Transport

- **Broker:** the self-hosted ntfy instance on the vps. Both sides reach it over the tailnet
  at `http://vps:2586`, so relay text never crosses Cloudflare. The owner's other ntfy
  pushes still use the public hostname and are not part of this contract.
- **Access:** both topics are deny-all. Anonymous access is refused.
- **Message format:** each relay message is one ntfy message whose body is one envelope.
- **Server retention:** the cache keeps messages for 72 hours (`cache-duration: 72h`,
  recorded in the homelab docs, `services/monitoring.md`, ntfy section). The cache file is
  excluded from backups.

### Topics and grants

| Topic | Henk (his existing ntfy user) | Pam (ntfy user `pam-relay`) | Anyone else |
|---|---|---|---|
| `pam-inbox` | write only | read only | nothing |
| `pam-outbox` | read only | write only | nothing |

Pam's existing push token stays push-only and holds no grant on either topic.

### Who publishes what

| Topic | Publisher | Kinds | Meaning |
|---|---|---|---|
| `pam-inbox` | Henk | `text` | one owner message from the relay group |
| `pam-inbox` | Henk | `ack` | Henk has sent every part of Pam's outbox text `ref` to Signal |
| `pam-inbox` | Henk | `reaction` | the owner put an emoji on Pam's message `ref` in the relay group |
| `pam-outbox` | Pam | `text` | one part of Pam's message for the relay group |
| `pam-outbox` | Pam | `ack` | Pam has durably accepted Henk's inbox text or reaction `ref` |

## Envelope

The body of every relay message is one JSON object:
- encoded as UTF-8 without ASCII escaping (Python: `json.dumps(obj, ensure_ascii=False)`);
- at most **3000 bytes** as published.

It has exactly these fields:

| Field | JSON type | Rule |
|---|---|---|
| `v` | integer | `1` |
| `id` | string | a version-4 UUID in canonical lowercase 36-character form; fresh per message |
| `ts` | integer | Unix time in milliseconds on the publisher's clock (Henk's inbox `text`: the Signal message's timestamp; his inbox `reaction`: the reaction's own Signal timestamp) |
| `kind` | string | `"text"`, `"ack"` or `"reaction"` |
| `text` | string | the message text (`text`); `""` (`ack`); the emoji (`reaction`) |
| `ref` | string | `""` (`text`); the `id` being acknowledged (`ack`); the outbox `id` of the message reacted to (`reaction`) |
| `part` | array of two integers | `[i, n]` |
| `mac` | string | 64 lowercase hexadecimal characters (see MAC) |

Typing rules:
- `v`, `ts`, `i` and `n` are JSON integers. A boolean, a float (including `1.0`) or a string
  in their place makes the envelope malformed.
- A missing field, a field of the wrong type, or a value outside its rule makes the envelope
  malformed.
- Unknown extra fields are ignored: they are never acted on and the MAC does not cover them.

Per kind:
- **`text`**
  - `text` is non-empty and at most **1800 bytes** of UTF-8, on **both topics**. On
    `pam-outbox` the cap is per part: every outbox part is at most 1800 bytes, because Henk
    sends each part as one Signal message under his 2000-byte send budget. Pam splits a longer
    reply into up to 4 parts of at most 1800 bytes each.
  - `ref` is `""`.
  - `part` is `[i, n]` with `1 <= i <= n <= 4`.
  - On `pam-inbox`, `part` is always `[1, 1]`: Henk never splits; any other `part` there is
    malformed.
  - On `pam-outbox`, the parts of one message share one `id`. Each part has its own
    envelope, `ts` and `mac`.
- **`ack`**
  - `text` is `""`, `part` is `[1, 1]`, and `ref` is the `id` of the `text` or `reaction`
    being acknowledged.
- **`reaction`**
  - Only on `pam-inbox`. A `reaction` on `pam-outbox` is malformed: Pam never reacts.
  - `text` is the emoji exactly as Signal reports it, non-empty and at most **64 bytes** of
    UTF-8. A skin-tone or joined emoji is one emoji and fits. Henk passes the bytes on
    unchanged. Clients differ in whether they add a variation selector (U+FE0F) or a
    skin-tone modifier, so a receiver that gives an emoji a meaning must normalise before it
    compares.
  - `ref` is the outbox `id` of the Pam message the owner reacted to, in the same canonical
    UUID form as `id`. A reaction on any part of a multi-part message names the message.
  - `part` is `[1, 1]`.
  - Henk publishes one only when the owner **sets** an emoji on a message Henk sent for Pam
    within the last 72 hours. Removing a reaction, and a reaction on anything else in the
    group, is never published.
  - **A reaction is not proof that the whole message arrived.** Henk also relays a reaction
    on a message of which only some parts reached the group (a partial send, which he never
    acks). A receiver that reads consent into a reaction must therefore use a one-part
    message, which cannot be partial, or a message Henk has acked.
  - **Meaning is checked after the MAC.** The MAC is verified over the bytes as received.
    Any normalising of the emoji happens only afterwards.
  - **An envelope is one event, not a state.** Each `reaction` envelope says that the owner
    set that emoji on `ref` at `ts`. Several envelopes may name the same `ref`: the owner
    changed the emoji, or set it again. A removal is never reported, so a receiver cannot
    know which emoji, if any, is on the message now. A reaction applies to `ref` and to
    nothing else.

## Key

- **Format:** one shared key, exactly **64 hexadecimal characters**, either case. Surrounding
  whitespace (a trailing newline included) is trimmed before checking.
- **Decoding:** it decodes to the 32 bytes used as the HMAC key.
- **Bad key:** anything else (too short, too long, non-hexadecimal) refuses startup on either
  side, without echoing the value.
- **Location:** the key exists only on rp5 (Henk's `.env`, `PAM_RELAY_HMAC_KEY`) and on the
  workstation (Pam's config). It is never on the vps.

### Rotation

v1 has no key id, so rotation is a stop-both procedure:

1. Remove Henk's `signal.relays` entry and restart Henk.
2. Stop Pam's listener.
3. Place the new key on both hosts.
4. Start Pam's listener, then restore the `signal.relays` entry and restart Henk.

Envelopes cached under the old key are then discarded as bad MACs on both sides. That loss
is expected and stated in both runbooks.

## MAC

`mac` is the lowercase hexadecimal HMAC-SHA256, under the 32-byte key, of the UTF-8 encoding
of this canonical string:

```
v|topic|id|ts|kind|ref|part|text
```

- The fields are joined by `|` in exactly this order.
- `v` and `ts` are written in decimal, without sign or leading zeros.
- `topic` is the literal name of the topic: the one the envelope is published on (publisher)
  or read from (receiver), either `pam-inbox` or `pam-outbox`. **It is not an envelope
  field**: each side inserts it. An authentic envelope copied to the other topic therefore
  fails verification. The MAC binds direction.
- `part` is written `i,n` (for example `1,1`), with no brackets or spaces.
- `text` is last, so a `|` inside it is unambiguous. `id` and `ref` cannot contain `|`.
- Receivers compare in constant time. A `mac` that is not 64 lowercase hexadecimal
  characters, or that does not match, is a bad MAC.

## Checks on receipt

Each receiver applies these checks in order and discards the envelope at the first failure:

1. Body at most 3000 bytes and a valid JSON object in which no member name occurs twice;
   all fields present with the JSON types of the field table; and every value within the
   rules that do not depend on the topic: the field table, the typing rules, and the
   per-kind rules of `text` and `ack`. Two things are left to later steps: of `mac` this
   step checks only that it is a string (its spelling and its value are step 2), and the
   value rules of a `reaction` are step 4. Otherwise: cause **malformed**.
2. MAC as above, with the topic it was read from. Otherwise: cause **bad MAC**.
3. `ts` not older than 72 hours and not more than 300 seconds in the future on the
   receiver's clock. Otherwise: cause **clock**.
4. The kind is allowed on that topic for that receiver (see "Who publishes what"), an
   inbox `text` has `part` `[1,1]`, and a `reaction` meets its per-kind rules above.
   Otherwise: cause **malformed**.

An envelope that fails more than one check is reported under the first step it fails. Both
sides test these cases:
- an outbox `text` with `part` `[5,5]` and a wrong `mac` is **malformed** (step 1);
- a `reaction` whose emoji is over 64 bytes, with a wrong `mac`, is a **bad MAC** (step 2);
- a `reaction` read from `pam-outbox` with a valid `mac` and a `ts` older than 72 hours is
  **clock** (step 3).
- an otherwise valid envelope whose `mac` is in upper case is a **bad MAC** (step 2);
- an object with two `v` members, `true` then `1`, and a wrong `mac` is **malformed**
  (step 1).

What happens to a discard:
- Nothing from a discarded envelope is acted on, acknowledged or written to any record.
- The first discard of each cause per day raises one ntfy line on the receiver's own status
  topic. The line names the cause and carries no envelope content:
  - bad MAC: the two keys differ or a message was altered;
  - clock: a message was dated in the future or too old, so check the clocks;
  - malformed.
- Later discards of the same cause that day are counted in the log only.

## Acknowledgement

**An ack is never acknowledged.**

### Pam acknowledges Henk's inbox `text` and `reaction`

One rule covers both kinds; "item" below means an inbox `text` or `reaction`.

- **When Pam acks:** once she has durably accepted the item, and before any model work.
- **An ack Pam cannot publish in time is given up.** If the ack is still unpublished when
  the model work starts, Pam never sends it: not after her answer, and not for a later
  duplicate of that `id`. Henk's no-ack rule then applies. Henk counts on an ack never
  following the answer to its message.
- **Duplicates:**
  - a duplicate of an `id` that is queued or running is neither queued again nor acked
    again. One exception: an item Pam accepted but never tried to ack (she stopped between
    the two) gets that first ack when it is delivered again, before its model work;
  - a duplicate of an `id` that is done or failed is acked again, unless its ack was given
    up.
- **What Henk does with the ack:**
  - an authenticated `ack` whose `ref` names an inbox `text` Henk still holds: Henk marks the
    owner's message read and ends his not-answering period;
  - an authenticated `ack` whose `ref` names an inbox `reaction` Henk still holds: Henk ends
    his not-answering period. There is no read mark, because Signal shows none for a reaction;
  - any other `ack` (a re-ack, an unknown `ref`) changes nothing.
- **A reaction Pam cannot place:** a `reaction` whose `ref` names no outbox message Pam
  knows is acked like any other and then ignored.
- **How long Pam remembers ids:** Pam keeps every accepted inbox `id`, of both kinds, for at
  least 72 hours plus 300 seconds, the whole window in which the clock check still accepts
  it. An envelope replayed inside that window is then a duplicate and is never acted on
  twice. Henk needs no matching rule for outbox texts: his send-time stale limit already
  stops a replayed text.

### Henk acknowledges Pam's outbox `text`

- **When Henk acks:** only after **all `n` parts** of that `id` have been sent to Signal.
- **No ack** for a partial send, a stale text, a paused text, a late part or a failed send.
- **Duplicates:** a duplicate of an `id` Henk has already fully sent is not sent again but
  **is acked again**. A crash between Henk's seen record and his ack therefore cannot leave
  Pam believing a delivered reply was undelivered.
- **What Pam does with the ack:** an `ack` whose `ref` names one of her pending outbox ids
  clears that id. Before she clears it, Pam may write to disk that this `id` was acked, and
  when (its time and its place in her arrival order), for a later decision of her own (an approval waits for the ack of its action). Any
  other `ack` is ignored. An ack is never acknowledged back, never queued as an item and
  never a turn, and nothing of it is stored beyond that record.

## Outbound timing

| Rule | Owner | Value |
|---|---|---|
| Part wait | Henk | Henk collects the parts of one `id`. He sends them in `part` order once all `n` are present. Otherwise, 5 seconds after the first part arrived, he sends the parts he has, in order, and closes the `id` (recorded partial, not acked). A part for a closed `id` is recorded late and not sent. |
| Send-time stale limit | Henk | Henk does not begin sending a `text` whose `ts` is more than **4 minutes (240 s)** old at the moment its first part would go to Signal. It is recorded stale, not sent, not acked. |
| Undelivered deadline | Pam | An outbox `text` with no ack **8 minutes (480 s)** after Pam published it is undelivered. What Pam does then depends on what it was (see below). |

When an outbox `text` is undelivered:
- **A nudge** (a message Pam started herself, not an answer to the owner): Pam sends it by her
  ntfy fallback instead. This is the only case in which relay text goes out by ntfy.
- **A chat reply** (an answer to an owner message): Pam does **not** send the reply text by
  ntfy. She raises one ntfy status line saying a reply could not be delivered, without the
  reply text.

**Constraint:** Pam's deadline must be at least Henk's stale limit, plus Henk's worst-case
send time for 4 parts, plus his ack publish, plus a margin.

### Arithmetic

The figures come from the Henk code at the time of writing:
- `signal.send_timeout_seconds` is `10.0` (`config.yaml`; the `SignalConfig` default in
  `henk/config.py`). httpx applies it to each transport phase.
- Each Signal send makes at most **3 attempts** (`max_send_attempts=3`, `SignalAdapter` in
  `henk/channel/signal.py`; not configurable).
- Between attempts the adapter waits **1 s, then 2 s** (`backoff_base=1.0`, doubled per
  failure).
- A part of at most 1800 bytes is one Signal message under the 2000-byte `safe_length`, so
  each part is one send sequence.
- The ack is one ntfy POST under `endpoints.ntfy.timeout_seconds`, which is `10`.

Calculation:

- Per part, nominal worst case (each failed attempt cut off by the 10 s read bound):
  3 × 10 s + 1 s + 2 s = **33 s**.
- Four parts: 4 × 33 s = **132 s**.
- Ack publish: **10 s**.
- The stale limit is measured when the first part would start. The 5 s part wait and any hold
  (for example a membership check) are therefore already inside the 240 s.
- Total from Pam's publish to Henk's ack, nominal worst case: 240 s + 132 s + 10 s =
  **382 s**.
- Pam's deadline is 480 s, which leaves a margin of **98 s**.

Not covered by that margin, and accepted:
- **Waiting behind another Henk send.** The send serialization has no hold timer by design.
  The measured healthy cost is about 1.1 s per chunk.
- **The per-phase timeout is not a request total.** A failing attempt can in principle spend
  connect + write + read + pool = 40 s. That gives 4 × (3 × 40 s + 3 s) = 492 s for four
  parts.

In these cases Henk's ack can reach Pam after her deadline:
- For a nudge, Pam has already sent it by ntfy, so the owner may get it twice (in the group
  and by ntfy). For a chat reply, the owner gets Pam's "could not be delivered" status line
  and then the reply in the group anyway.
- Pam ignores the late ack, because its `ref` no longer names a pending id.
- The failure is loud, never silent.

A clock more than 4 minutes off on either host makes every outbound text stale. That is
loud as well: Pam's nudge fallback or undelivered status line, and the clock discard line.

## Rate bounds

Both bounds count the same unit: outbox **`text` envelopes**, that is, parts. A four-part
message counts as 4.

- **Pam** publishes at most **4 parts per message** and at most **12 `text` envelopes per
  rolling 10 minutes**.
- **Henk's guard** is a backstop above that. Henk sends at most **30** `text` envelopes to
  Signal within any **10 minutes**. When a further one comes up for sending inside that
  window, Henk:
  - does not send it, and stops sending outbox text;
  - raises one ntfy alert stating the limit and the window;
  - stays paused until he is restarted.

  Only envelopes Henk actually sent count; stale, duplicate, paused and late envelopes never
  count.

## Ordering

- Parts of one `id` are put in `part` order by Henk (see Part wait).
- The relative order of two different `id`s published within the same second is not
  guaranteed and is accepted.

## Known-answer vector

- **Fixture:** `tests/fixtures/relay_vector_v1.json` in the Henk repository.
- **Pam's copy:** Pam's repository carries a byte-identical copy, and a test asserts that the
  copy's SHA-256 equals the value recorded below.
- **When it is created:** with the Henk tests (pam-group-relay task 2.5), from a throwaway
  test key that is never deployed.
- **Coverage:** the text includes a `|` and a non-ASCII character, so the canonical string
  and the UTF-8 encoding are both exercised. The `reaction` vector carries a thumbs-up with a
  skin-tone modifier, so a multi-code-point emoji is exercised as well.

The fixture's shape:

```json
{
  "contract": "relay-v1",
  "key_hex": "<64 hex characters, test key only>",
  "vectors": [
    {
      "topic": "pam-outbox",
      "envelope": {"v": 1, "id": "<uuid4>", "ts": 0, "kind": "text", "text": "<text with | and a non-ASCII character>", "ref": "", "part": [1, 2]},
      "canonical": "<the exact canonical string>",
      "mac": "<64 lowercase hex>"
    },
    {
      "topic": "pam-inbox",
      "envelope": {"v": 1, "id": "<uuid4>", "ts": 0, "kind": "ack", "text": "", "ref": "<uuid4>", "part": [1, 1]},
      "canonical": "<the exact canonical string>",
      "mac": "<64 lowercase hex>"
    },
    {
      "topic": "pam-inbox",
      "envelope": {"v": 1, "id": "<uuid4>", "ts": 0, "kind": "reaction", "text": "<thumbs-up with a skin-tone modifier>", "ref": "<uuid4>", "part": [1, 1]},
      "canonical": "<the exact canonical string>",
      "mac": "<64 lowercase hex>"
    }
  ]
}
```

(`ts` is any fixed integer. The `envelope` objects carry no `mac`: the expected value is
`mac` beside them.)

Fixture SHA-256: `bd83c328f43a5c05dc3b80d7b878f9c444f7f30c0160e562964405ae25a047c4`
(recorded 2026-11-28). It is never edited afterwards without a new contract version.

## Changelog

- v1 (2026-11-28): first version, fixed when the fixture's SHA-256 was recorded.
- v1 clarified, 2026-11-28, the night the fixture was recorded and before any second
  implementation existed or anything was published: step 1 of the checks on receipt
  refuses a repeated member name and leaves the spelling of `mac` to step 2 and the value
  rules of a `reaction` to step 4; two more two-failure cases are named. The fixture and
  its SHA-256 are unchanged, so this stays v1.
- v1 draft, 2026-11-28, before the fixture was recorded: the checks on receipt say which
  value rules step 1 and step 4 each cover, and name three cases that fail two checks.
- v1 draft, 2026-11-26, before any implementation or fixture existed: adds the kind
  `reaction` on `pam-inbox` (the owner's emoji on one of Pam's messages), its ack, the
  id-retention rule and a third fixture vector. Henk's `agent-relay` spec and Pam's
  `signal-chat` spec are amended alongside, and neither side is enabled before both accept
  the three-vector fixture.
