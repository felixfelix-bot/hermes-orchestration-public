# ADR-0001: Public reference boundary

- **Status:** Accepted
- **Date:** 2026-12-27

## Context

Hermes has a private operational repository and a public reference repository.
The public repository must demonstrate reusable architecture without becoming a
source of sensitive operational information or deployment authority.

## Decision

Publish only a deliberately reviewed allowlist through a fresh-history export.
The following categories remain private by default and must not be added to this
repository without a new explicit security review:

1. All `state/` material, including generated state, caches, databases, logs,
   sessions, telemetry, and scanner reports.
2. Real inventories, hostnames, addresses, network topology, and production
   service endpoints.
3. Provider/account configuration, credentials, API tokens, secret references,
   OpenBao data, SOPS ciphertext, age keys, and secret-management metadata tied
   to a live fleet.
4. Real quota, pricing, spend, capacity, model availability, lane health, and
   routing observations.
5. Operational plans, incident reports, private historical artifacts, and
   schedules or job definitions that reveal personal work patterns or service
   identities.
6. Personal identifiers, private paths, email addresses, Nostr identifiers, and
   any material that can correlate this reference implementation to live hosts.

Public examples must use fabricated `example.invalid` endpoints, documentation
addresses, and placeholder environment variables.

## Consequences

The public repository is useful for study, testing, and adaptation, but it is
not a deploy-ready copy of the live fleet. Publication uses a fresh root commit
so no private Git history is inherited. Every export is checked by the
allowlist gate and independent secret/identifier scanners.
