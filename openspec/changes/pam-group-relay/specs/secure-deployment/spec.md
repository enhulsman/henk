## MODIFIED Requirements

### Requirement: Scoped secrets only
All secrets SHALL live in a mode-600 `.env` file (or Docker secrets) on rp5 and be limited to: the Anthropic credential, the Tailscale auth key, and per-service scoped tokens (a single ntfy credential scoped per-topic to publish on the notify topic, subscribe on the events topic, publish on the handoffs topic, subscribe on the sessions topic, publish only on the relay inbox topic `pam-inbox`, and subscribe only on the relay outbox topic `pam-outbox`; the relay authentication key `PAM_RELAY_HMAC_KEY`, shared only with the owner's workstation and never present on the vps; the obsidian-todo-api read token; a Taiga MCP token if applicable; the `henk` Google service-account key, shared with exactly one calendar and used only with the `calendar.events` scope). The stack SHALL NOT contain SSH keys, broad or admin API tokens, any OAuth credential for the owner's own Google account, or any work/Anamata credentials, and the agent SHALL NOT be able to read secrets other than through its process environment. The workstation session publisher's ntfy credential SHALL NOT be present in the stack in any form, and neither SHALL Pam's ntfy credential or any of Pam's own credentials (mail, calendar or model access): Pam's side of the relay holds its own ntfy user, `pam-relay`, whose grants mirror Henk's on the two relay topics (read `pam-inbox`, write `pam-outbox`); Henk's two relay grants sit on his existing ntfy user and single credential; no other principal holds any grant on either topic.

#### Scenario: Secret inventory is minimal
- **WHEN** the deployed stack's environment and volumes are audited
- **THEN** only the enumerated scoped secrets are present, and no `~/.ssh`, admin token, or work credential exists anywhere in the stack

#### Scenario: ntfy credential is topic-scoped
- **WHEN** Henk's ntfy credential is used against any topic outside its per-topic grants (or for an ungranted operation on a granted topic)
- **THEN** ntfy denies the request

#### Scenario: Henk cannot write the sessions topic
- **WHEN** Henk's ntfy credential is used to publish to the sessions topic
- **THEN** ntfy denies the request, because the grant is read-only

#### Scenario: The publisher credential is not in the stack
- **WHEN** the deployed stack's environment, volumes, and image are audited after this change
- **THEN** the publisher's write-only token appears nowhere in the stack

#### Scenario: The calendar key is the only new secret
- **WHEN** the deployed stack's environment is audited with the calendar enabled
- **THEN** the only secret added by the calendar is `GOOGLE_CALENDAR_SA_KEY_B64` in `.env`, and the agent process's own environment no longer contains it once the runtime is built

#### Scenario: Henk's relay grants are one-way per topic
- **WHEN** Henk's ntfy credential is used to subscribe to `pam-inbox` or to publish to `pam-outbox`
- **THEN** ntfy denies the request

#### Scenario: Pam's credential is not in the stack
- **WHEN** the deployed stack's environment, volumes and image are audited with the relay configured
- **THEN** no credential of Pam's appears anywhere in the stack, and the only secret the relay adds is `PAM_RELAY_HMAC_KEY` in `.env`

#### Scenario: The relay key never reaches the vps
- **WHEN** the vps's ntfy configuration, environment and files are audited
- **THEN** the relay authentication key is not present

## ADDED Requirements

### Requirement: The Pam relay adds no network surface
The relay SHALL introduce no new published port, no listening socket, no inbound ACL grant,
no new Tailscale ACL egress grant, and no new volume or mount. It SHALL ride the existing
`tag:henk` egress grant to vps:2586 already used by event intake and the handoff publisher:
Henk publishes to `pam-inbox` and holds an outbound subscription to `pam-outbox`. The
zero-inbound posture of `tag:henk` SHALL remain intact. The relay's outbox cursor and its
record of seen envelope ids, which also holds the sent reference of each Pam message for
72 hours, SHALL be files on the existing backed-up audit volume and SHALL hold no message
text. Henk's relay requests SHALL go only to the configured ntfy base URL on
vps:2586 over the tailnet, so relay text does not cross Cloudflare on Henk's side. The relay SHALL hold relayed text only in process memory.

#### Scenario: The relay leaves the ACL unchanged
- **WHEN** the Tailscale ACL policy is compared before and after enabling the relay
- **THEN** `tag:henk`'s grants are identical

#### Scenario: Nothing dials in with the relay enabled
- **WHEN** any tailnet device attempts to open a connection to the `tag:henk` node with the relay enabled
- **THEN** the ACL denies it

#### Scenario: Relay state on disk holds no text
- **WHEN** a canary string has been relayed in both directions and the audit volume's files are searched
- **THEN** the canary appears in no file, and the only relay files are the outbox cursor and the seen-id record

#### Scenario: The relay adds no listening socket
- **WHEN** the running container's listening sockets are inspected with the relay enabled
- **THEN** they are unchanged from before this change
