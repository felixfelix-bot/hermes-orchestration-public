from pathlib import Path

import hashlib
import re

# SHA-256 of the retained lab router password. The literal is deliberately not
# stored in this repository.
_FORBIDDEN_PW_SHA256 = "3c27c014ba30d4a3bbd481dc558387d4cff4f9a4a266f64161d09281e4844d8b"
_PW_TOKEN = re.compile(r"[A-Za-z0-9_@#.$:/!%+=,-]{6,}")


def _contains_forbidden_password(text: str) -> bool:
    return any(
        hashlib.sha256(token.encode()).hexdigest() == _FORBIDDEN_PW_SHA256
        for token in _PW_TOKEN.findall(text)
    )

ROOT = Path(__file__).resolve().parents[1]


def test_e750_recovery_docs_and_script_are_present():
    doc = (ROOT / "docs/E750-RECOVERY.md").read_text()
    for needle in ("0x9f060000", "fw_setenv", "bootcmd", "Bad Magic Number",
                   "mtd1", "e750-boot-fix", "25.12.5", "78d24f6d",
                   "fw_env.config"):
        assert needle in doc, needle

    script = (ROOT / "scripts/fleet/e750_boot_fix.sh").read_text()
    for needle in ("/dev/mtd1", "fw_setenv bootcmd",
                   "cp.b 0x9f060000 0x81000000 0x400000", "E750_NO_REBOOT",
                   "backing up"):
        assert needle in script, needle
    assert (ROOT / "scripts/fleet/e750_boot_fix.sh").stat().st_mode & 0o111


def test_e750_mode_a_is_secret_free_and_uses_openbao():
    script = (ROOT / "scripts/fleet/e750_mode_a_apply.sh").read_text()
    for needle in ("secret/fleet/mt6000-sta", "E750_STA_SSID",
                   "E750_STA_SECRET_FIELD", "192.0.2.8.1/24",
                   "firewall", "network.wwan", "wireless.sta",
                   "e750-sta.key", "rm -f /tmp/e750-sta.key",
                   "hermes-lan", "hermes_lan_psk", "TollGate-E750",
                   "E750_STA_CHANNEL", "fw_env.config"):
        assert needle in script, needle
    assert not _contains_forbidden_password(script)
    assert "E750_STA_SECRET" in script
    assert (ROOT / "scripts/fleet/e750_mode_a_apply.sh").stat().st_mode & 0o111

    doc = (ROOT / "docs/E750-WIFI-STA-GATEWAY.md").read_text()
    for needle in ("192.0.2.8.1/24", "StarGate", "fleet_psk",
                   "lan1", "e750-mode-a", "e750-boot-fix", "25.12.5"):
        assert needle in doc, needle
    assert not _contains_forbidden_password(doc)


def test_e750_ssh_lockdown_uses_a_dedicated_key():
    pub = ROOT / "files/e750/t14-e750-ed25519.pub"
    assert pub.is_file()
    assert "t14-e750-2026" in pub.read_text()

    script = (ROOT / "scripts/fleet/e750_ssh_lockdown.sh").read_text()
    for needle in ("/etc/dropbear/authorized_keys", "/root/.ssh/authorized_keys",
                   "PasswordAuth", "RootPasswordAuth", "hermes_e750_ed25519",
                   "does not match"):
        assert needle in script, needle

    makefile = (ROOT / "Makefile").read_text()
    for target in ("e750-boot-fix:", "e750-mode-a:", "e750-ssh-lockdown:"):
        assert target in makefile, target


def test_e750_flash_25_12_5_is_verified_and_serial_friendly():
    script = (ROOT / "scripts/fleet/e750_flash_25_12_5.sh").read_text()
    for needle in (
        "78d24f6da5da1785d57cdfe7e98976cd53651d61e5d460919e6219a9e4ae3a16",
        "sysupgrade -n",
        "fw_env.config",
        "cat > /tmp/e750-25.12.5.bin",
        "0x9f060000",
        "E750_NO_FLASH",
    ):
        assert needle in script, needle
    assert (ROOT / "scripts/fleet/e750_flash_25_12_5.sh").stat().st_mode & 0o111
    assert "e750-flash-25-12-5:" in (ROOT / "Makefile").read_text()
