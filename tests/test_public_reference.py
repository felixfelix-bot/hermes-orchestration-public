"""Offline checks for files intentionally shipped in the public reference."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_public_guidance_and_examples_exist() -> None:
    required = (
        "SECURITY.md",
        "CONTRIBUTING.md",
        "docs/ADR-0001-public-reference-boundary.md",
        "docs/PUBLIC-EXPORT-POLICY.md",
        "docs/PUBLIC-ARCHITECTURE.md",
        "docs/LOCALHOST-QUICKSTART.md",
        "docs/PROVIDER-ADAPTERS.md",
        "docs/GENERIC-OPERATIONS.md",
        "examples/localhost-demo/inventory.ini",
        "examples/localhost-demo/group_vars/all.yml",
        "examples/localhost-demo/openbao.env.example",
        "playbook-example-localhost.yml",
    )
    for rel in required:
        assert (ROOT / rel).is_file(), rel


def test_examples_use_only_placeholder_values() -> None:
    text = "\n".join(
        (ROOT / rel).read_text()
        for rel in (
            "examples/localhost-demo/group_vars/all.yml",
            "examples/localhost-demo/openbao.env.example",
            "examples/localhost-demo/inventory.ini",
        )
    )
    assert "example.invalid" in text
    assert "ansible_connection=local" in text
    assert "REPLACE_WITH_PRIVATE_DELIVERY" in text


def test_public_ci_scans_tree_and_all_history_without_action_license() -> None:
    workflow = (ROOT / ".github/workflows/public-ci.yml").read_text()
    assert "fetch-depth: 0" in workflow
    assert "gitleaks_8.30.1_linux_x64.tar.gz" in workflow
    assert "551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb" in workflow
    assert "sha256sum --check --strict" in workflow
    assert "set -euo pipefail" in workflow
    assert "gitleaks dir . --redact" in workflow
    assert 'gitleaks git . --log-opts="--all" --redact' in workflow
    assert "gitleaks-action" not in workflow
    for bypass in ("continue-on-error", "--exit-code", "--baseline-path", "|| true"):
        assert bypass not in workflow
