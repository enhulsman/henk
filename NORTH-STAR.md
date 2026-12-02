# Henk — North Star

**Settled 2026-08-07.** This document records what Henk is *for*. It supersedes the
2026-07-20 "proactive event-to-dialogue agent" framing and the 2026-08-02 "homelab
hub" refinement. Specs in `openspec/specs/` remain the binding record of behaviour;
this document is the *why* above them — spec Purposes should be filled from it, and
a spec requirement that contradicts it gets amended deliberately, never silently.

## The statement

> **Henk is a personal assistant with homelab hands — the place where small
> operational and personal work goes to get handled.** He remembers what he's told,
> captures thoughts into a durable inbox, answers "what's the state of X / anything
> waiting on me?" across the homelab and the owner's working sessions, and when
> something breaks he investigates with real depth and — for pre-authorized
> actions — fixes it himself, reaching the owner only when a decision genuinely
> needs them. Incident triage is one *input* to Henk; it is not his identity. He is
> simultaneously the reference implementation for agent patterns that transfer to
> the owner's work-side agents (memory, permission circles, approvals with
> receipts), kept generic by the client-data wall.

## The attention contract

The owner's attention is the scarcest resource in the system, and the failure mode
to design against is Henk becoming another notification stream that gets "marked as
read". Therefore:

- **Every Henk message must either genuinely need the owner, or be something the
  owner asked for.** Owner-scheduled sends (reminders) are fine; system-scheduled
  digests, heartbeats, and "all is well" messages remain banned. Messages in the
  Pam relay group are Pam's, not Henk's, and follow Pam's rules. Henk says only
  three fixed lines there: that Pam is not answering, that an item was not passed,
  or that a message was lost.
- **Mundane-and-fixable gets fixed, not flagged.** Autonomy (standing-authorized
  actions) is first an *anti-noise* measure: every verb granted standing
  authorization is one message class that stops existing.
- **Informational-but-not-actionable goes to the record** (audit log, handoff
  topic), never to the owner's inbox. The existing cap/suppression machinery
  already embodies this; it generalizes to all future message classes.

## The permission model (the transferable artifact)

Two axes, both default-deny, both enumerated:

**Action axis — authorization tier is a property of the *named action*, not the
action class.** There is no generic "restart a service"; there is
`restart_container:<name>`, each individually enumerated and individually tiered:

| Tier | Meaning | Examples (owner-sorted 2026-08-07) |
|---|---|---|
| **Standing** | Henk acts without asking; a receipt is always written | restart named (non-critical) container, wake the workstation (WoL), append to the capture inbox, add a todo |
| **Per-instance** | Inline owner approval, single-use, argument-bound, fail-closed | restart a named systemd service, create a Taiga ticket, any modify (with pre-authorized allowlists as a middle path) |
| **Never** (= unregistered) | Not in the registry; default-deny hook refuses it | raw shell, SSH, deletes (unless deliberately promoted to per-instance), everything unenumerated |

**Data axis — circles with explicit allowlist membership.** Client data is handled
only where the owner knows it lives and can reasonably delete it (the Anamata
owners' standard, 2026-11-26). It never enters Henk's model, memory, stores or
records; it crosses his process only in transit on the Pam relay, whose data
locations are listed in the homelab docs (Applications → Henk → Pam relay). The
owner's own data (personal *and* own-work metadata: session status, todos, calendar)
is shareable with Henk by explicit allowlist, store by store. Credentials of any
kind are structurally off-limits. An empty allowlist always surfaces nothing.

**The theorem connecting the axes:** how much data an agent may see scales with how
constrained its output reach is. Henk's external outputs are structurally
owner-only (Signal to the owner, in the 1:1 chat and in one configured group
checked to hold only its configured members and Henk's number; deny-all ntfy
topics) — the lethal-trifecta comms leg stays cut — which is *why* his data
circles can widen safely. The Pam relay carries the owner's own group text, and
his reactions on Pam's messages, to Pam and Pam's text back to that group only.
It is not an output of Henk's model: no turn, tool or store touches it.

## Architecture principles

1. **The closed toolset is the security boundary.** Every capability is a named,
   owner-reviewed, registry-classified tool. Henk never authors or registers his
   own tools/skills; capability grows by **Henk proposes, owner disposes** —
   drafted specs through the normal review workflow. Operational knowledge, by
   contrast, accretes freely — as *memory*, not code.
2. **Continuity by rebuild, not by long-lived sessions.** Durable memory +
   conversation replay make session loss cheap (rp5 restarts are routine). Memory
   is a capped, type-namespaced store of short facts; writes are explicit
   (owner command or agent tool-call — auditable), with ambient learning as a
   pruned growth path.
3. **Publisher-push over deny-all topics; zero inbound, ever.** New data sources
   (e.g. workstation session status) publish to a topic Henk reads; filtering
   happens *at the publisher*, where the trust lives. No new listener, port, or
   inbound grant.
4. **Ambient context comes from process environment and configuration, never from
   model-supplied arguments.** No tool accepts a recipient, topic, or identity
   parameter.
5. **Receipts always.** Every action — especially standing-authorized ones —
   writes an append-only audit record including who/what authorized it. An agent
   that acts without asking must be *more* accountable, not less.

## What Henk is not

- Not a pager, digest bot, or dashboard — see the attention contract.
- Not the sole delivery path for any critical alert (he cools down, caps, and can
  be down).
- Not a self-extending framework, and never a host for third-party skill
  marketplaces.
- Not a holder of client data — Pam's relay traffic crosses his process in transit
  only, never his model, memory, stores or records — nor of credentials beyond his
  own scoped tokens.

## Roadmap (direction, not commitment — each item is its own OpenSpec change)

| # | Change | Core contents |
|---|---|---|
| 1 | Memory & capture | Memory store + recall; capture inbox (first mutating tool, standing tier); approval gate → three-tier model; approval decisions threaded into audit records |
| 2 | Reminders | Owner-scheduled delivery; natural-language time parsing; amends the no-timers clause to "owner-scheduled yes, system-scheduled no" |
| 3 | Read depth | Named, allowlisted Gatus/Prometheus queries; homelab-docs corpus tool |
| 4 | Session awareness | Workstation-side publisher → deny-all sessions topic; publisher-side filtering |
| 4b | Session titles (follow-up to 4) | Opt-in, per-root publication of model-generated session titles and branch names — **deferred out of session-awareness v1 by owner decision 2026-09-02**, so v1 renders no transcript-derived free text at all. Its prerequisite, same-turn refusal, **landed 2026-09-27** (`same-turn-taint`): a tool declaring `raises_taint` taints the turn when the gate authorizes it, before it runs, and the session for its lifetime, so later `store_memory` / `capture` / reminder writes are refused `out-of-scope`. Obligations it hands this change: mark `sessions_read` as a taint source only when built with titles rendering on; add system-prompt wording for tool-raised taint (today's names only incidents); live-check that `can_use_tool` fires for a read-only `mcp__henk__` tool before any taint source ships; re-check scope after a per-instance approval if one is registered. The preserved opt-in design lives in the archived session-awareness `design.md` under *Deferred: session titles* |
| 5 | Runbook actions | The standing/per-instance verb registry made real (curated action API, never raw shell) |
| 6 | Maintenance calendar | Owner-approved 2026-10-30; direction revised the same day from an iCal publisher to direct access. Henk knows the planned homelab maintenance (monthly patch round, weekend image prune, the Dawarich evening) and can put his own items on it. Source: the shared **Agents** Google calendar (the former Pam calendar, repurposed and renamed 2026-10-30; mirrored client meetings removed), read and written through the Google Calendar API with the **`henk` service account** in the owner's existing `pam-claude` GCP project (Pam already writes through her own account there), **shared only this calendar** (unshare = revoked; no OAuth on the owner's account; the key is Henk's own scoped credential). This is a named exception to principle 3: one outbound API, still zero inbound; publisher-push stays the rule for everything else. Tools: `calendar_upcoming` (read-only; next 14 days; titles and times only, never descriptions; only events whose title starts with `Homelab`, so Pam's items stay in her lane) and `calendar_create_event` (mutating, **per-instance**: the owner sees title and time verbatim in the approval prompt, receipt in the audit log; always `Homelab`-prefixed). Update and delete are not registered. Uses: during a window hold Gatus/Grafana noise and say "patch round in progress"; answer "what homelab work is planned?" from the calendar. Pam writes to the same calendar behind her own approval prompt, so every title either agent reads was owner-reviewed at write time. Open owner decisions for the proposal: grace after an event's end time; what holding noise does (drop, delay, summarise after); whether Henk may propose events unprompted. Prerequisite met 2026-10-30: egress from the henk netns to googleapis.com verified (HTTP 200). |
| 7 | Pam relay | One configured Signal group relayed to Pam on the workstation over two deny-all ntfy topics under relay contract v1 (authenticated, direction-bound); plain text and the owner's reactions on Pam's messages only; membership-checked; Henk's model never sees it |

Hygiene carried by whichever change touches each spec: fill placeholder spec
Purposes from this document; reconcile the known spec-vs-deployed divergences.

Design question open for change 1: the capture inbox's home — Henk-native store
vs. a small personal-inbox service with an API/MCP face that other sources
(vault todos) also push into. Direct writes into the notes vault are off the
table (sync-corruption risk, established 2026-07-21).
