## MODIFIED Requirements

### Requirement: Inline approval over the channel
When the agent attempts to invoke a mutating tool whose authorization tier is `per-instance`, the gate SHALL suspend the invocation and send the owner an approval prompt over the channel adapter stating the resolved action: the tool's owner-facing label, its tool name, and each argument, with every model-chosen argument value whitespace-collapsed (so it occupies exactly one line), truncated to a bounded length, and handed to the adapter as a separate field — never interpolated raw into prompt text — so that the adapter renders it visibly bounded and argument content cannot impersonate prompt structure or instructions. Every argument key SHALL be one of the tool's declared parameter names; an invocation carrying any undeclared key SHALL resolve as `cancelled` without a prompt, so a model-chosen key can never reach the prompt. Each cancel the gate causes itself SHALL carry its own model-facing reason and receipt `detail`, never the unrelated-message reason: an undeclared key returns that the named argument (whitespace-collapsed and bounded before it is echoed) is not a parameter of the tool and that nothing was asked or executed, with detail `undeclared argument`; an oversized prompt returns that the action is too large to show in one approval prompt and nothing was executed, with detail `prompt too large`; a prompt whose delivery the channel could not confirm returns that delivery of the approval prompt could not be confirmed and the action was not executed, with no detail. Authorization SHALL never be derived from argument content. The prompt SHALL never be split across messages; a prompt that cannot be sent as one message SHALL resolve as `cancelled` without being split. The owner responds in either of two ways, both only in the direct conversation with Henk: (a) a typed approval keyword (`yes` / `approve`) or denial keyword (`no` / `deny`), matched exactly and case-insensitively; or (b) a reaction on the pending prompt message itself, where 👍 approves and 👎 denies, in any skin tone. A reaction SHALL count only when it is from the owner, targets the prompt message of the approval that is pending at that moment, and is not a reaction removal; every other reaction (another emoji, another target message, a removal, or any reaction while no approval is pending) SHALL be ignored without resolving, cancelling, or otherwise affecting the pending approval, and SHALL never become an agent turn. Internally, the gate SHALL bind the pending approval to that single invocation and its arguments via a one-time reference; the owner never types the reference. At most one approval SHALL be pending per conversation at any time — an invariant the gate itself enforces (see "Gate concurrency is fail-closed"), not one derived from turn serialization, since a single assistant message may carry multiple tool invocations.

#### Scenario: Owner approves
- **WHEN** the gate sends an approval prompt and the owner replies with an approval keyword
- **THEN** the tool executes exactly once with the arguments shown in the prompt, and the result flows back into the agent turn

#### Scenario: Owner approves by reaction
- **WHEN** the gate sends an approval prompt and the owner reacts 👍 (with or without a skin-tone modifier) on that prompt message
- **THEN** the tool executes exactly once with the arguments shown in the prompt, and the result flows back into the agent turn

#### Scenario: Owner denies
- **WHEN** the owner replies with a denial keyword
- **THEN** the invocation is cancelled, the agent turn continues with a "denied by owner" tool result, and the tool is not executed

#### Scenario: Owner denies by reaction
- **WHEN** the owner reacts 👎 on the pending prompt message
- **THEN** the invocation is not executed, the agent turn continues with a "denied by owner" tool result, and the receipt records outcome `denied`

#### Scenario: Other reactions are ignored
- **WHEN** an approval is pending and the owner reacts with any emoji other than 👍 or 👎 on the prompt, or reacts 👍 or 👎 on any other message (an earlier prompt included), or removes a reaction
- **THEN** the approval stays pending and unresolved, nothing is executed, no turn is queued, and a later keyword or valid reaction still resolves it

#### Scenario: A reaction with nothing pending does nothing
- **WHEN** the owner reacts 👍 on a prompt whose approval has already been decided, timed out, or was never pending
- **THEN** no tool executes, no approval resolves, and no agent turn is queued

#### Scenario: Taking back a reaction after execution
- **WHEN** the owner removes a 👍 reaction after the approved action has executed
- **THEN** nothing happens: the action is not reversed, no message is sent, and no turn is queued

#### Scenario: Reactions from anyone but the owner
- **WHEN** a non-owner identity reacts 👍 on the pending prompt message
- **THEN** the reaction is dropped by the owner-only allowlist and the approval stays pending

#### Scenario: Unrelated message during pending approval
- **WHEN** the owner sends a direct message that matches no approval or denial keyword while a gate is pending (e.g., "what's on my board?")
- **THEN** the gate resolves as cancelled (fail closed), the suspended turn resumes with a "cancelled" result and its reply states that the pending action was cancelled, and the owner's message is then processed as a normal new turn in order — it is not swallowed

#### Scenario: A relay-group message leaves a pending approval untouched
- **WHEN** an approval is pending and the owner sends any text message in the configured relay group (agent-relay spec)
- **THEN** the approval stays pending and unresolved, no tool result is produced, the message is relayed to Pam, and a later keyword or valid reaction in the direct conversation still resolves the approval

#### Scenario: An approval keyword in the relay group approves nothing
- **WHEN** an approval is pending and the owner sends `yes` in the configured relay group
- **THEN** nothing is approved or executed, the approval stays pending, and `yes` is relayed to Pam as plain text

#### Scenario: Single pending approval per conversation
- **WHEN** an approval prompt is pending in a conversation
- **THEN** no second approval prompt can become outstanding in that conversation until the first is resolved; messages Pam sends through the relay are never approval prompts of this gate and do not count

#### Scenario: Approval is single-use and argument-bound
- **WHEN** an invocation has been approved and executed
- **THEN** that approval cannot authorize any further invocation, including an identical one, and a second 👍 on the same prompt authorizes nothing; a new invocation requires a new prompt

#### Scenario: Argument content cannot impersonate the prompt
- **WHEN** a per-instance tool is invoked with an argument value crafted to resemble approval-prompt text, instructions, delimiters or styling markup, or containing line breaks
- **THEN** the value reaches the adapter as one bounded single-line field inside the argument section, it does not alter the prompt's structure, its styling or the keyword and reaction matching

#### Scenario: An undeclared argument key fails closed
- **WHEN** a per-instance tool is invoked with an argument key that is not one of its declared parameters (for example a key containing a line break)
- **THEN** no prompt is sent, the invocation resolves as `cancelled` without executing, the tool result names the undeclared argument and says nothing was asked or executed (not that an unrelated message arrived), and its receipt records outcome `cancelled` with detail `undeclared argument`

#### Scenario: A prompt too large for one message fails closed
- **WHEN** the rendered prompt for an invocation would not fit in a single channel message
- **THEN** no prompt is sent, the invocation resolves as `cancelled` without executing, the tool result says the action is too large to show in one approval prompt, and its receipt records outcome `cancelled` with detail `prompt too large`
