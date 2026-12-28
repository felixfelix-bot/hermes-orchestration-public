# Public export policy

## Purpose

This repository is emitted from a private source repository by an allowlist
exporter. It is not a bidirectional mirror.

## Process

1. Export only approved paths from a clean source revision.
2. Sanitize text identifiers such as usernames, internal host labels, private
   paths, addresses, email addresses, and credential-shaped strings.
3. Fail closed on the export's identifier gate.
4. Create a new Git repository with one root commit; never publish private
   source history.
5. Scan the emitted tree and its fresh history with gitleaks, TruffleHog,
   git-secrets, and a manual identifier-pattern pass.
6. Publish only after review of scanner evidence.

## Allowlisting

The source export configuration is the authority for included paths. New public
content must be explicitly added there and reviewed for the boundary in
[ADR-0001](ADR-0001-public-reference-boundary.md).

## Prohibited shortcuts

Do not publish encrypted secret material, private source history, raw state,
or scanner suppressions that conceal a real secret. A false positive must be
removed, safely redacted, or excluded with a narrowly documented reason.
