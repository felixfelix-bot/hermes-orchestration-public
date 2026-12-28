"""Contract tests for the SOLIX C1000 collector/ContextVM role + service."""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ROLE = ROOT / "roles/98-solix-c1000"


def test_role_files_and_playbook_exist():
    for rel in (
        "defaults/main.yml",
        "tasks/main.yml",
        "templates/solix-collector.service.j2",
        "templates/cvm-solix.service.j2",
        "templates/50-solix-collector.nft.j2",
    ):
        assert (ROLE / rel).is_file(), rel
    playbook = (ROOT / "playbook-solix-c1000.yml").read_text()
    assert "gather_facts: false" in playbook
    assert "Compression=yes" in playbook
    assert "ansible_env.HOME" not in (ROLE / "defaults/main.yml").read_text()
    tasks = (ROLE / "tasks/main.yml").read_text()
    for needle in (
        "inventory_hostname == 'node-f'",
        "solix-collector.service",
        "cvm-solix.service",
        "50-solix-collector.nft",
        "solix_c1000_metrics_port",
        "scope: user",
        "solix_c1000_scrape_source",
    ):
        assert needle in tasks, needle
    defaults = (ROLE / "defaults/main.yml").read_text()
    assert "solix_c1000_metrics_port: 9106" in defaults
    assert "solix_c1000_control_port: 9107" in defaults
    assert "solix_c1000_health_port: 9108" in defaults
    assert "7C:E9:13:93:7F:8C" in defaults
    assert "fd00:db8::1" in defaults
    unit = (ROLE / "templates/solix-collector.service.j2").read_text()
    assert "solix_collector.py" in unit and "SOLIX_METRICS_PORT" in unit
    cvm_unit = (ROLE / "templates/cvm-solix.service.j2").read_text()
    assert "cvm-solix.js" in cvm_unit and "SOLIX_OPENBAO_ENV" in cvm_unit
    assert (ROOT / "services/cvm-solix/dist-server.js").is_file()


def test_contextvm_service_is_openbao_gated_for_every_control_tool():
    src = (ROOT / "services/cvm-solix/src/server.ts").read_text()
    for tool in (
        "solix_status",
        "solix_output_set",
        "solix_light_set",
        "solix_display_set",
        "solix_display_brightness_set",
        "solix_display_timeout_set",
        "solix_refresh",
    ):
        assert f'name: "{tool}"' in src, tool
    assert "requireOpenBaoPermission" in src
    assert "solix-control" in src
    assert "solix-contextvm" in src
    assert "controller_npubs" in src
    assert "auth/approle/login" in src
    assert '["token", "revoke", "-self"]' in src
    # Every control tool handler must call the gate before controlCall.
    for tool in (
        "solix_output_set",
        "solix_light_set",
        "solix_display_set",
        "solix_display_brightness_set",
        "solix_display_timeout_set",
        "solix_refresh",
    ):
        idx = src.index(f'name: "{tool}"')
        tail = src[idx : idx + 1600]
        assert "requireOpenBaoPermission(ctx.caller)" in tail, tool
    # solix_status is read-only and must not call the control gate.
    idx = src.index('name: "solix_status"')
    tail = src[idx : idx + 500]
    assert "requireOpenBaoPermission" not in tail


def test_control_ui_supports_nip07_and_nip46():
    ui = ROOT / "services/cvm-solix/ui"
    assert (ui / "index.html").is_file()
    assert (ui / "app.ts").is_file()
    assert (ui / "app.js").is_file() and (ui / "app.js").stat().st_size > 10_000
    src = (ui / "app.ts").read_text()
    assert "window as any).nostr" in src
    assert "parseBunkerInput" in src and "BunkerSigner" in src
    assert "nip44Decrypt" in src
    assert "kind: 1059" in src and "kind: 25910" in src
    assert "e710c202c18ed21976be1d4695dc68ce49f99be5691fa0ebe84c361fa528e4f7" in src
    for tool in (
        "solix_status",
        "solix_output_set",
        "solix_light_set",
        "solix_display_set",
        "solix_display_brightness_set",
        "solix_display_timeout_set",
        "solix_refresh",
    ):
        assert tool in src, tool
