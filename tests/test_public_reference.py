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
