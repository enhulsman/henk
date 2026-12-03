## MODIFIED Requirements

### Requirement: Schema is versioned
Every audit record SHALL carry a `schema_version` field. Any structural change to any
record type SHALL increment the version and commit a corresponding JSON Schema document.
Every prior version's document SHALL remain committed, so historical records validate
against the version they declare. The current version is 7.

Version 7 adds one record type, `relay` (one per owner item and outbox text the Pam relay
handles, and one per fixed line Henk sends in the relay group; agent-relay spec). It
SHALL NOT rename, retype, or change the meaning of any version-6 field or record type. A
reader of version-6 records therefore reads version-7 records correctly, and cadence
rehydration, which reads only event-triage session records, reconstructs the same state
from a log mixing both versions as from its version-6 projection.

Version 6 adds three record types: `calendar` (one per calendar write), `hold` (one per
event held during a maintenance window) and `hold-release` (one per released window). It
SHALL NOT rename, retype, or change the meaning of any version-5 field or record type. A
reader of version-5 records therefore reads version-6 records correctly, and cadence
rehydration, which reads only event-triage session records, reconstructs the same state
from a log mixing both versions as from its version-5 projection.

Version 5 added four optional, nullable fields to the session record: `profile` (`chat` or
`event`), `effort`, `recording_id`, and `prior_handoff_ids`. It documents the session
`outcome` values `completed`, `error`, `refused` and `no-reply`. It permits a non-null
`memory_hash` on event-triage records. Version 5 SHALL NOT rename, retype, or change the
meaning of any version-4 field. A reader of version-4 records therefore reads version-5
records correctly: cadence rehydration reconstructs the same state from a log mixing both
versions as from its version-4 projection.

Version 4 added the `reminder` record type (one per lifecycle transition) and the
`scheduler` value for `initiated_by`. Its `reminder` record defines the **complete**
transition enumeration for the capability, including the transitions only the
reminder-delivery half writes, so that shipping delivery required no further version
increment. A schema document is a validation contract, not an inventory of what the
current build emits.

Version 3 added:
- the `authorization` record type (mutation receipts, including owner-command entries
  with `initiated_by`);
- the authorization-entry shape in session records' `approvals`;
- the `executed` flag on `tool_calls` entries;
- the session record's `memory_hash` field.

#### Scenario: Version present
- **WHEN** any audit record is inspected
- **THEN** it contains a `schema_version` field identifying its schema

#### Scenario: New records declare the new version
- **WHEN** a record is written after this change
- **THEN** its `schema_version` identifies version 7, and it validates against that version's published schema document

#### Scenario: Old records remain valid
- **WHEN** a record written under a previous schema version is validated against that version's committed schema document
- **THEN** validation passes

#### Scenario: Delivery transitions validate before delivery exists
- **WHEN** a `reminder` record carrying a delivery-half transition is validated against version 4's document
- **THEN** validation passes

#### Scenario: A mixed-version log rehydrates identically
- **WHEN** cadence state is rehydrated from a log containing version-4 and version-5 event-triage records
- **THEN** the cooldown, recurrence and cap state equal the state rehydrated from the same log with every version-5-only field removed

#### Scenario: Hold records do not disturb rehydration
- **WHEN** cadence state is rehydrated from a log containing `hold` and `hold-release` records beside event-triage records
- **THEN** the state equals the state rehydrated from the same log with those records removed

#### Scenario: Relay records do not disturb rehydration
- **WHEN** cadence state is rehydrated from a log containing `relay` records beside event-triage records
- **THEN** the state equals the state rehydrated from the same log with the `relay` records removed

## ADDED Requirements

### Requirement: Relay records carry metadata, never content
The application SHALL append one `relay` record for each of these events (agent-relay spec):
- every owner item from the relay group that is relayed, lost, paused or not relayed;
- every outbox text Henk handles;
- every fixed line Henk sends in the relay group.

Each record SHALL carry exactly these fields:
- `schema_version` and `record_type` (`relay`);
- `relay`, the relay's name, with the value `pam`;
- the time it was written;
- `direction`: `in` for owner to Pam, `out` for Pam to owner, `notice` for a fixed Henk line;
- for `in` and `out`, the relay envelope id when one exists;
- for `in` only, the kind of item: `text` or `reaction`, and for a reaction the outbox
  envelope id it names. A `not_relayed` record carries no kind;
- for `out` only, the envelope `ts` (Pam's clock) and the number of parts sent out of `n`;
- for `notice` only, which line was sent (`not_answering`, `not_passed` or `lost`);
- the UTF-8 byte length of the relayed text, where there is one (a reaction's record
  carries none);
- for `out`, whether an inbox ack was published;
- an `outcome` drawn from a closed enumeration: `published`, `lost`, `not_relayed`,
  `paused`, `sent`, `partial`, `failed`, `duplicate`, `stale` and `late` for `in` and `out`,
  and `sent` or `failed` for `notice`.

An inbound record SHALL carry no `ts`: the Signal timestamp is the channel reference, and the
record's own write time is its time.

A `relay` record SHALL NOT contain any of these:
- the relayed text or any substring of it;
- a relayed reaction's emoji;
- the relay group identifier;
- any Signal message reference or Signal timestamp;
- any value taken from an envelope that failed authentication.

Envelopes that fail authentication SHALL be counted in the log and SHALL NOT produce a
record. Each record SHALL be written when its outcome is known, without waiting for any
session to close. A failed write SHALL be loud but non-blocking, like every other audit write.

#### Scenario: A relayed message is receipted without its text or timestamp
- **WHEN** the owner sends the text "canary-7f3a" in the relay group and it is published to Pam
- **THEN** one `relay` record with `relay` `pam`, direction `in` and outcome `published` exists, its byte length is 11, it has no `ts` field, and no field of it contains "canary-7f3a", the group identifier, the Signal timestamp or the Signal message reference

#### Scenario: A relayed reaction is receipted without its emoji
- **WHEN** the owner puts a thumbs-up on Pam's message with outbox id X and the reaction is published to Pam
- **THEN** one `relay` record with direction `in`, kind `reaction`, the reaction's envelope id, the named outbox id X and outcome `published` exists, and no field of it contains the emoji, a byte length, the Signal timestamp or any Signal message reference

#### Scenario: An outbound message is receipted at its send outcome
- **WHEN** Pam's two-part outbox text is sent to the relay group and acked
- **THEN** one `relay` record with direction `out`, the envelope id, the envelope `ts`, two of two parts sent, ack published, and outcome `sent` exists

#### Scenario: A fixed line is receipted
- **WHEN** Henk sends the not-passed line in the relay group
- **THEN** one `relay` record with direction `notice`, line `not_passed` and outcome `sent` exists

#### Scenario: A forged envelope leaves no record
- **WHEN** an outbox envelope with a bad authentication code arrives
- **THEN** no `relay` record is written for it, and the discarded-envelope count in the log increases by one
