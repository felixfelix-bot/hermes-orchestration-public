# Provider-adapter guidance

A public adapter is an interface contract, not an account configuration. Keep
provider-specific credentials, commercial terms, endpoint allowlists, and live
model availability in a private deployment repository.

## Minimal contract

An adapter should accept a base URL, a model identifier, a credential *variable
name*, request metadata, and a timeout. It should report structured errors and
must never log the credential value. The sample lane in
[`examples/localhost-demo`](../examples/localhost-demo/) is disabled and points
at `example.invalid` for this reason.

## Safe implementation rules

- Read credentials from an environment variable or an external secret delivery
  mechanism; do not commit a value or a secret path tied to a real fleet.
- Require an explicit `enabled: true` before making a network request.
- Preserve the requested model/lane identity. Do not silently substitute a
  different provider or model when an adapter is unavailable.
- Keep retries bounded and return enough non-sensitive context for callers to
  make an explicit fallback decision.
- Test adapters with a localhost stub or recorded synthetic responses.

## What belongs elsewhere

Production endpoint lists, account identifiers, model entitlement/capacity,
pricing, quotas, live health observations, and provider credentials are private
operational data under [ADR-0001](ADR-0001-public-reference-boundary.md).
