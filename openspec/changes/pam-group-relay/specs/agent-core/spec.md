## MODIFIED Requirements

### Requirement: Inbound message becomes an agent turn
The agent core SHALL run each inbound owner direct message as a turn of a Claude Agent SDK session and deliver the agent's final text response back through the channel adapter. Intermediate tool activity SHALL NOT be sent as separate chat messages in v1. A message relayed to Pam (agent-relay spec) is not an inbound owner direct message: it SHALL NOT become a turn, start or touch a session, or appear in any turn's content.

For owner agent turns, the application SHALL use the ending precedence in the incident-triage requirement "An incomplete triage is reported, never silent". When an error signal outranks a refusal, the application SHALL discard the agent's reply text, send the generic error reply, and record the outcome as `error`. A refusal without an error SHALL retain the model's reply text; an empty reply without an error or refusal SHALL send no message.

#### Scenario: Simple question answered
- **WHEN** the owner sends "is everything up?"
- **THEN** the agent runs a turn (invoking read-only tools as needed) and the owner receives a single reply message with the answer

#### Scenario: Agent turn fails
- **WHEN** the Agent SDK call fails (API error, credit pool exhausted, timeout)
- **THEN** the owner receives a short error message stating the failure honestly, and the process remains alive for the next message

#### Scenario: A relay-group message starts no turn
- **WHEN** the owner sends a text message in the configured relay group, with or without an agent session open
- **THEN** no session is created or resumed, no turn is queued, and no model tokens are spent

#### Scenario: An owner-turn error outranks a refusal
- **WHEN** an owner agent turn reports both a refusal and a result-level error
- **THEN** the owner receives the generic error reply instead of the model's text, and the recorded outcome is `error`

### Requirement: Serial processing per conversation
The agent core SHALL process messages from the same conversation one at a time, in arrival order. Messages arriving while a turn is running SHALL be queued, not dropped and not run concurrently. While an approval gate is pending, inbound owner direct messages SHALL be classified by the gate (approval/denial keyword or unrelated) before normal queueing, per the approval-gate spec. Relay messages SHALL never enter the conversation queue, and SHALL never be classified by the gate.

#### Scenario: Rapid consecutive messages
- **WHEN** the owner sends a second message while the first turn is still running
- **THEN** the second message runs as the next turn after the first completes, and both receive replies in order

#### Scenario: Relay traffic does not enter the queue
- **WHEN** the owner sends a message in the configured relay group while an owner turn is running
- **THEN** the message is relayed without waiting for the turn, the queue is unchanged, and the running turn's reply arrives as it would have without it

### Requirement: Owner commands are dispatched app-side
The agent core SHALL recognize the owner command set — `/new`, `/remember`, `/forget`, `/memories`, `/capture`, `/inbox`, `/inbox all`, `/inbox done <id>`, `/remind <when> <text>`, `/reminders`, `/reminders cancel <id>`, and `/reminders reinstate <id>` — at the start of owner-turn processing and handle each without starting an agent turn, replying immediately over the channel (command effects are specified in the memory-store, capture-inbox, and reminders capabilities; `/new` keeps its existing behavior). Owner text matching no recognized command SHALL be processed as a normal agent turn exactly as before. Commands are recognized only in owner direct messages: command text sent in the configured relay group SHALL be relayed to Pam as plain text and never dispatched as a Henk command. Commands arriving while an approval is pending SHALL be classified by the gate first, per the existing approval-gate rules: as unrelated messages they fail the pending action closed and are then handled as commands, not swallowed.

#### Scenario: Command needs no agent session
- **WHEN** the owner sends `/memories` while no agent session is active
- **THEN** the reply is sent without any agent session being created or model tokens spent

#### Scenario: Reminder command needs no agent session
- **WHEN** the owner sends `/remind +2h call the plumber`
- **THEN** the reminder is scheduled and confirmed without any agent session being created or model tokens spent

#### Scenario: Non-command text unaffected
- **WHEN** the owner sends "what's in my inbox?"
- **THEN** it runs as a normal agent turn

#### Scenario: Command during pending approval fails the action closed
- **WHEN** the owner sends `/inbox` while an approval prompt is pending
- **THEN** the pending action resolves as cancelled per the approval-gate rules, and the `/inbox` command is then handled normally

#### Scenario: A command in the relay group is plain text for Pam
- **WHEN** the owner sends `/new` or `/remember x` in the configured relay group
- **THEN** Henk's session is not reset, no memory is stored, no command reply is sent, and the text is relayed to Pam unchanged
