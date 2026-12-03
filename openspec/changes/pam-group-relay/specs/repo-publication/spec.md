## MODIFIED Requirements

### Requirement: Publication hygiene is enforced automatically
The repository SHALL enforce its publication-safety rules through an automated pre-commit
gate rather than author discipline. The gate SHALL be version-controlled inside the
repository (not only in a local `.git/hooks/` directory) so that it survives a fresh clone,
and SHALL run two independent layers: a secret scanner over the staged content, and
repo-specific pattern checks for the shapes the scanner has no rule for — tailnet addresses
in the carrier-grade NAT range Tailscale allocates from, non-allowlisted domains,
service-token-shaped strings, phone numbers other than the documented test
placeholders, and Signal group identifiers other than the documented placeholder group
identifier on any line that names a group identifier. The gate SHALL also load an optional untracked local check file when
present, so operator-specific rules can be enforced without being published, and SHALL
report its absence rather than passing over it silently.

The gate SHALL examine only lines being **added**, so that removing an offending value is
never itself blocked. A deliberate bypass SHALL remain possible for false positives.

#### Scenario: A tailnet address is caught before it is published
- **WHEN** a commit is staged whose added lines contain an address in the tailnet range
- **THEN** the commit is blocked and the offending line is reported

#### Scenario: A sanctioned placeholder does not block
- **WHEN** a commit is staged containing a documented test placeholder phone number
- **THEN** the commit proceeds

#### Scenario: Removing an offending value is not blocked
- **WHEN** a commit is staged that only deletes a line containing an offending value
- **THEN** the commit proceeds

#### Scenario: A real group identifier is caught before it is published
- **WHEN** a commit is staged whose added lines set a group identifier to any value other than the documented placeholder
- **THEN** the commit is blocked and the offending line is reported

#### Scenario: The placeholder group identifier does not block
- **WHEN** a commit is staged whose added lines set a group identifier to the documented placeholder
- **THEN** the commit proceeds
