# Contributing

Thanks for improving the Hermes reference implementation.

## Safety boundary

Never add real operational material to this repository. In particular, do not
commit inventories, `.env` files, state snapshots, credentials, secret
references, account or provider configuration, telemetry, personal identifiers,
or production endpoints. Use the placeholder values in `examples/`.

See [the public-boundary ADR](docs/ADR-0001-public-reference-boundary.md) and
[the export policy](docs/PUBLIC-EXPORT-POLICY.md).

## Local checks

```bash
python3 -m pytest -q tests/test_public_reference.py
python3 scripts/publish/public_boundary_check.py .
ansible-playbook -i examples/localhost-demo/inventory.ini \
  playbook-example-localhost.yml --check
```

The boundary check is intentionally runnable from this public checkout. The
allowlist exporter itself runs against the private source repository, where its
export policy configuration is deliberately retained. Every release additionally
runs gitleaks, TruffleHog, git-secrets, and a manual identifier scan on the
emitted tree.

## Contributions

1. Start from `main` and make a focused branch.
2. Add or update offline tests for behavior changes.
3. Keep examples generic and runnable without accounts or a live fleet.
4. Open a pull request describing test evidence and any public-boundary impact.

Do not change an export allowlist or scrub rule merely to silence a scanner;
remove or redact unsafe material, or explain a narrowly-scoped fixture
exclusion with a test.
