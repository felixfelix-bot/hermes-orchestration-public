"""Tests for the public-key-only USB recovery kit (docs/runbooks/USB-RECOVERY-KIT.md).

Contract:
* the recovery script is idempotent, preserves existing authorized_keys, backs
  it up before changing it, and fixes .ssh/home StrictModes permissions;
* it rejects non-public key data and invalid/empty key bundles, and symlinked
  .ssh/authorized_keys;
* key matching is structural (type + blob), handles options-prefixed existing
  entries, and dedupes bundle duplicates;
* --dry-run changes nothing at all;
* the kit builder bundles script + README + a console Makefile + validated
  public keys + SHA256SUMS, never emits private keys, rejects invalid records,
  and replaces a stale output directory;
* `make usb-recovery-kit` builds the kit and `make usb-recovery-deploy` copies
  it to a mounted USB data partition.
"""
from __future__ import annotations

import atexit
import base64
import os
import pwd
import pathlib
import shutil
import stat
import struct
import subprocess
import tempfile

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
RECOVER = ROOT / "scripts/fleet/recover_hermes_access.sh"
BUILD = ROOT / "scripts/fleet/build_usb_recovery_kit.sh"
README = ROOT / "docs/runbooks/USB-RECOVERY-KIT.md"


_KEY_TMP = tempfile.mkdtemp(prefix="usbkit-test-keys-")
atexit.register(shutil.rmtree, _KEY_TMP, ignore_errors=True)


def _gen_key(key_type: str, name: str, comment: str) -> str:
    """Generate a real OpenSSH key pair and return its public key line."""
    path = pathlib.Path(_KEY_TMP) / f"key-{name}"
    cmd = ["ssh-keygen", "-q", "-t", key_type, "-N", "", "-f", str(path), "-C", comment]
    if key_type == "rsa":
        cmd[1:1] = ["-b", "2048"]
    subprocess.run(cmd, check=True, capture_output=True, text=True)
    return pathlib.Path(str(path) + ".pub").read_text().strip()


def _malformed_blob() -> str:
    """Type prefix matches but the key blob is structurally invalid."""
    key_type = b"ssh-ed25519"
    blob = struct.pack(">I", len(key_type)) + key_type + b"x"
    return f"ssh-ed25519 {base64.b64encode(blob).decode()} bad"


ED_KEY_1 = _gen_key("ed25519", "ed1", "operator@t14")
ED_KEY_2 = _gen_key("ed25519", "ed2", "node-f-fleet")
RSA_KEY = _gen_key("rsa", "rsa1", "operator@old")
_PRIVATE_KEY_HEAD = (
    "-----BEGIN "
    + "OPENSSH PRIVATE KEY-----"
)
_PRIVATE_KEY_FOOT = (
    "-----END "
    + "OPENSSH PRIVATE KEY-----"
)
ED_KEY_1_ID = " ".join(ED_KEY_1.split()[:2])
ED_KEY_2_ID = " ".join(ED_KEY_2.split()[:2])


def _write(path: pathlib.Path, text: str) -> pathlib.Path:
    path.write_text(text)
    return path


def _run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def test_scripts_have_valid_bash_syntax():
    for script in (RECOVER, BUILD):
        proc = _run(["bash", "-n", str(script)])
        assert proc.returncode == 0, proc.stderr


def test_refuses_private_key_material(tmp_path):
    keys = _write(
        tmp_path / "authorized_keys.hermes",
        _PRIVATE_KEY_HEAD + "\nabc\n" + _PRIVATE_KEY_FOOT + "\n",
    )
    proc = _run(
        ["bash", str(RECOVER), "--account", "u", "--home", str(tmp_path / "home"),
         "--keys", str(keys), "--report-dir", str(tmp_path / "rep")]
    )
    assert proc.returncode == 3
    assert "private key" in (proc.stdout + proc.stderr).lower()
    assert not (tmp_path / "home" / ".ssh" / "authorized_keys").exists()


def test_refuses_empty_and_invalid_key_bundles(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    empty = _write(tmp_path / "empty.keys", "# only a comment\n\n")
    proc = _run(["bash", str(RECOVER), "--account", "u", "--home", str(home),
                 "--keys", str(empty), "--report-dir", str(tmp_path / "rep")])
    assert proc.returncode == 3

    bogus = _write(tmp_path / "bogus.keys", "not-a-key AAAA comment\n")
    proc = _run(["bash", str(RECOVER), "--account", "u", "--home", str(home),
                 "--keys", str(bogus), "--report-dir", str(tmp_path / "rep")])
    assert proc.returncode == 3

    # right key type but non-base64 blob
    badblob = _write(tmp_path / "badblob.keys", "ssh-ed25519 !!!notbase64!!! comment\n")
    proc = _run(["bash", str(RECOVER), "--account", "u", "--home", str(home),
                 "--keys", str(badblob), "--report-dir", str(tmp_path / "rep")])
    assert proc.returncode == 3
    # type prefix matches but the blob structure is invalid (ssh-keygen rejects)
    badstruct = _write(tmp_path / "badstruct.keys", _malformed_blob() + "\n")
    proc = _run(["bash", str(RECOVER), "--account", "u", "--home", str(home),
                 "--keys", str(badstruct), "--report-dir", str(tmp_path / "rep")])
    assert proc.returncode == 3
    # declared type does not match the blob's embedded type
    mismatch = RSA_KEY.replace("ssh-rsa ", "ssh-ed25519 ", 1)
    badtype = _write(tmp_path / "badtype.keys", mismatch + "\n")
    proc = _run(["bash", str(RECOVER), "--account", "u", "--home", str(home),
                 "--keys", str(badtype), "--report-dir", str(tmp_path / "rep")])
    assert proc.returncode == 3
    # bundle records must be strict: options-prefixed lines are not accepted
    opts = _write(tmp_path / "opts.keys", f'from="192.0.2.2.0/24" {ED_KEY_1}\n')
    proc = _run(["bash", str(RECOVER), "--account", "u", "--home", str(home),
                 "--keys", str(opts), "--report-dir", str(tmp_path / "rep")])
    assert proc.returncode == 3


def test_refuses_symlinked_ssh_dir(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    victim = tmp_path / "victim"
    victim.mkdir()
    (home / ".ssh").symlink_to(victim)
    keys = _write(tmp_path / "authorized_keys.hermes", ED_KEY_1 + "\n")
    proc = _run(["bash", str(RECOVER), "--account", "u", "--home", str(home),
                 "--keys", str(keys), "--report-dir", str(tmp_path / "rep")])
    assert proc.returncode == 3
    assert "symlink" in (proc.stdout + proc.stderr)
    assert not (victim / "authorized_keys").exists()
    assert list(victim.iterdir()) == []


def test_refuses_symlinked_authorized_keys(tmp_path):
    home = tmp_path / "home"
    ssh_dir = home / ".ssh"
    ssh_dir.mkdir(parents=True)
    victim = _write(tmp_path / "victim.txt", "do not touch\n")
    (ssh_dir / "authorized_keys").symlink_to(victim)
    keys = _write(tmp_path / "authorized_keys.hermes", ED_KEY_1 + "\n")
    proc = _run(["bash", str(RECOVER), "--account", "u", "--home", str(home),
                 "--keys", str(keys), "--report-dir", str(tmp_path / "rep")])
    assert proc.returncode == 3
    assert victim.read_text() == "do not touch\n"


def test_refuses_wrongly_owned_home_when_not_root(tmp_path):
    # home owned by the current user, but the target account is uid 0 (root):
    # StrictModes would ignore authorized_keys, and non-root cannot repair it.
    home = tmp_path / "home"
    home.mkdir()
    keys = _write(tmp_path / "authorized_keys.hermes", ED_KEY_1 + "\n")
    proc = _run(["bash", str(RECOVER), "--account", "root", "--home", str(home),
                 "--keys", str(keys), "--report-dir", str(tmp_path / "rep")])
    assert proc.returncode == 3
    assert "owned by uid" in (proc.stdout + proc.stderr)
    assert not (home / ".ssh").exists()


def _sudo_available() -> bool:
    try:
        return subprocess.run(["sudo", "-n", "true"], capture_output=True).returncode == 0
    except FileNotFoundError:
        return False


HAS_SUDO = _sudo_available()
requires_sudo = pytest.mark.skipif(
    not HAS_SUDO, reason="needs passwordless sudo to create foreign-owned test files"
)


@requires_sudo
def test_refuses_inaccessible_foreign_owned_ssh_nonroot(tmp_path):
    """Non-root run: foreign-owned 0700 .ssh is refused with rc 3 before mutation."""
    user = pwd.getpwuid(os.geteuid()).pw_name
    home = tmp_path / "home"
    ssh_dir = home / ".ssh"
    ssh_dir.mkdir(parents=True)
    keys = _write(tmp_path / "authorized_keys.hermes", ED_KEY_1 + "\n")
    uid, gid = os.getuid(), os.getgid()
    subprocess.run(["sudo", "-n", "chown", "65534:65534", str(ssh_dir)], check=True)
    try:
        proc = _run(["bash", str(RECOVER), "--account", user, "--home", str(home),
                     "--keys", str(keys), "--report-dir", str(tmp_path / "rep")])
        assert proc.returncode == 3, proc.stdout + proc.stderr
        assert ".ssh is owned by uid" in (proc.stdout + proc.stderr)
    finally:
        subprocess.run(["sudo", "-n", "chown", f"{uid}:{gid}", str(ssh_dir)], check=True)
    assert list(ssh_dir.iterdir()) == []


@requires_sudo
def test_refuses_inaccessible_foreign_owned_authorized_keys_nonroot(tmp_path):
    """Non-root run: foreign-owned 0600 authorized_keys is refused before append/backup."""
    user = pwd.getpwuid(os.geteuid()).pw_name
    home = tmp_path / "home"
    ssh_dir = home / ".ssh"
    ssh_dir.mkdir(parents=True)
    ak = _write(ssh_dir / "authorized_keys", RSA_KEY + "\n")
    ak.chmod(0o600)
    uid, gid = os.getuid(), os.getgid()
    subprocess.run(["sudo", "-n", "chown", "65534:65534", str(ak)], check=True)
    try:
        keys = _write(tmp_path / "authorized_keys.hermes", ED_KEY_1 + "\n")
        proc = _run(["bash", str(RECOVER), "--account", user, "--home", str(home),
                     "--keys", str(keys), "--report-dir", str(tmp_path / "rep")])
        assert proc.returncode == 3, proc.stdout + proc.stderr
        assert "authorized_keys is owned by uid" in (proc.stdout + proc.stderr)
    finally:
        subprocess.run(["sudo", "-n", "chown", f"{uid}:{gid}", str(ak)], check=True)
    assert ak.read_text() == RSA_KEY + "\n"  # not appended
    assert not list(ssh_dir.glob("authorized_keys.pre-hermes-recovery.*"))


def test_ownership_checks_cover_ssh_and_authorized_keys():
    """StrictModes ownership is validated/refused for .ssh and authorized_keys.

    A non-root process cannot create foreign-owned files to exercise the
    refusal end-to-end, so this pins the contract statically; the home-owner
    refusal is covered behaviourally above.
    """
    script = RECOVER.read_text()
    assert ".ssh is owned by uid" in script
    assert "authorized_keys is owned by uid" in script
    assert "os.fchown, ssh_fd, uid, gid" in script
    assert "os.fchown, ak_fd, uid, gid" in script


def test_opened_descriptors_are_revalidated_and_missing_ak_is_exclusive():
    """Preflight stat must be rechecked with fstat on the opened descriptors,
    and a missing authorized_keys must be created O_EXCL so a racing replacement
    cannot redirect root's chmod/chown/append."""
    script = RECOVER.read_text()
    assert "def stat_identity(st):" in script
    assert "stat_identity(sfst) != stat_identity(sst)" in script
    assert "stat_identity(ast) != stat_identity(ak_stat)" in script
    assert "stat_identity(sfst) != stat_identity(created_sst)" in script
    assert "os.listdir(ssh_fd)" in script
    assert ".ssh was not empty after creation" in script
    assert "ak_flags | os.O_CREAT | os.O_EXCL" in script
    assert ".ssh appeared during recovery" in script
    assert "authorized_keys appeared during recovery" in script


def test_missing_home_override_refused_before_report(tmp_path):
    keys = _write(tmp_path / "authorized_keys.hermes", ED_KEY_1 + "\n")
    rep = tmp_path / "rep"
    proc = _run(["bash", str(RECOVER), "--account", "u", "--home", str(tmp_path / "nope"),
                 "--keys", str(keys), "--report-dir", str(rep)])
    assert proc.returncode == 3
    assert not rep.exists()
    msg = proc.stdout + proc.stderr
    assert "does not exist" in msg or "not found" in msg


def test_inaccessible_home_refused_before_report(tmp_path):
    user = pwd.getpwuid(os.geteuid()).pw_name
    home = tmp_path / "home"
    home.mkdir()
    home.chmod(0o000)
    keys = _write(tmp_path / "authorized_keys.hermes", ED_KEY_1 + "\n")
    rep = tmp_path / "rep"
    try:
        proc = _run(["bash", str(RECOVER), "--account", user, "--home", str(home),
                     "--keys", str(keys), "--report-dir", str(rep)])
    finally:
        home.chmod(0o700)
    assert proc.returncode == 3
    assert "cannot open home directory" in (proc.stdout + proc.stderr)
    assert not rep.exists()
    assert not (home / ".ssh").exists()


def test_missing_ssh_refused_when_home_not_writable(tmp_path):
    user = pwd.getpwuid(os.geteuid()).pw_name
    home = tmp_path / "home"
    home.mkdir()
    home.chmod(0o500)  # no owner write; .ssh missing
    keys = _write(tmp_path / "authorized_keys.hermes", ED_KEY_1 + "\n")
    rep = tmp_path / "rep"
    try:
        proc = _run(["bash", str(RECOVER), "--account", user, "--home", str(home),
                     "--keys", str(keys), "--report-dir", str(rep)])
    finally:
        home.chmod(0o700)
    assert proc.returncode == 3
    assert "cannot create .ssh" in (proc.stdout + proc.stderr)
    assert not rep.exists()
    assert not (home / ".ssh").exists()


@requires_sudo
def test_missing_ssh_refused_when_home_root_owned_nonroot(tmp_path):
    user = pwd.getpwuid(os.geteuid()).pw_name
    home = tmp_path / "home"
    home.mkdir()
    subprocess.run(["sudo", "-n", "chown", "0:0", str(home)], check=True)
    subprocess.run(["sudo", "-n", "chmod", "0755", str(home)], check=True)
    keys = _write(tmp_path / "authorized_keys.hermes", ED_KEY_1 + "\n")
    rep = tmp_path / "rep"
    proc = _run(["bash", str(RECOVER), "--account", user, "--home", str(home),
                 "--keys", str(keys), "--report-dir", str(rep)])
    assert proc.returncode == 3, proc.stdout + proc.stderr
    assert "owned by uid 0" in (proc.stdout + proc.stderr)
    assert not rep.exists()
    assert not (home / ".ssh").exists()
    assert stat.S_IMODE(home.stat().st_mode) == 0o755


def test_unwritable_authorized_keys_refused_before_any_mutation(tmp_path):
    user = pwd.getpwuid(os.geteuid()).pw_name
    home = tmp_path / "home"
    ssh_dir = home / ".ssh"
    ssh_dir.mkdir(parents=True)
    ak = _write(ssh_dir / "authorized_keys", RSA_KEY + "\n")
    ak.chmod(0o000)
    home.chmod(0o775)
    ssh_dir.chmod(0o755)
    keys = _write(tmp_path / "authorized_keys.hermes", ED_KEY_1 + "\n")
    try:
        proc = _run(["bash", str(RECOVER), "--account", user, "--home", str(home),
                     "--keys", str(keys), "--report-dir", str(tmp_path / "rep")])
    finally:
        ak.chmod(0o600)
    assert proc.returncode == 3
    assert "cannot open authorized_keys for writing" in (proc.stdout + proc.stderr)
    # no partial mutation: home still group-writable, .ssh still 0755
    assert stat.S_IMODE(home.stat().st_mode) == 0o775
    assert stat.S_IMODE(ssh_dir.stat().st_mode) == 0o755
    assert ak.read_text() == RSA_KEY + "\n"


def test_unwritable_ssh_dir_refused_before_any_mutation(tmp_path):
    user = pwd.getpwuid(os.geteuid()).pw_name
    home = tmp_path / "home"
    ssh_dir = home / ".ssh"
    ssh_dir.mkdir(parents=True)
    home.chmod(0o775)
    ssh_dir.chmod(0o500)  # readable, not writable; authorized_keys missing
    keys = _write(tmp_path / "authorized_keys.hermes", ED_KEY_1 + "\n")
    try:
        proc = _run(["bash", str(RECOVER), "--account", user, "--home", str(home),
                     "--keys", str(keys), "--report-dir", str(tmp_path / "rep")])
    finally:
        ssh_dir.chmod(0o700)
    assert proc.returncode == 3
    assert ".ssh is not writable" in (proc.stdout + proc.stderr)
    assert stat.S_IMODE(home.stat().st_mode) == 0o775
    assert not (ssh_dir / "authorized_keys").exists()


@requires_sudo
def test_refuses_root_owned_0755_ssh_with_missing_ak_nonroot(tmp_path):
    """Non-root run: root-owned 0755 .ssh with no authorized_keys is refused
    before any mutation (non-root cannot fchmod .ssh or create the file)."""
    user = pwd.getpwuid(os.geteuid()).pw_name
    home = tmp_path / "home"
    home.mkdir()
    home.chmod(0o775)
    ssh_dir = home / ".ssh"
    ssh_dir.mkdir()
    subprocess.run(["sudo", "-n", "chown", "0:0", str(ssh_dir)], check=True)
    subprocess.run(["sudo", "-n", "chmod", "0755", str(ssh_dir)], check=True)
    keys = _write(tmp_path / "authorized_keys.hermes", ED_KEY_1 + "\n")
    proc = _run(["bash", str(RECOVER), "--account", user, "--home", str(home),
                 "--keys", str(keys), "--report-dir", str(tmp_path / "rep")])
    assert proc.returncode == 3, proc.stdout + proc.stderr
    assert ".ssh is owned by uid 0" in (proc.stdout + proc.stderr)
    assert stat.S_IMODE(home.stat().st_mode) == 0o775  # not repaired on refusal
    assert not (ssh_dir / "authorized_keys").exists()


@requires_sudo
def test_root_refuses_creation_on_readonly_home_before_modes(tmp_path):
    """Root must still probe create capability: /sys/kernel is root-owned but
    not writable, so missing .ssh must be refused rc 3 without creating it."""
    keys = _write(tmp_path / "authorized_keys.hermes", ED_KEY_1 + "\n")
    rep = tmp_path / "rep"
    proc = _run(["sudo", "-n", "bash", str(RECOVER), "--account", "root",
                 "--home", "/sys/kernel", "--keys", str(keys),
                 "--report-dir", str(rep)])
    assert proc.returncode == 3, proc.stdout + proc.stderr
    assert "not writable/creatable" in (proc.stdout + proc.stderr)
    assert not pathlib.Path("/sys/kernel/.ssh").exists()


@requires_sudo
def test_root_recovery_transfers_root_owned_key_path_to_target_account(tmp_path):
    """A root-owned 0700/0600 key path is unreadable to the account sshd uses.
    Root recovery must transfer it to the target account before retaining strict
    permissions, so public-key authentication can work after recovery."""
    user = pwd.getpwuid(os.geteuid()).pw_name
    home = tmp_path / "home"
    ssh_dir = home / ".ssh"
    ssh_dir.mkdir(parents=True)
    ak = _write(ssh_dir / "authorized_keys", RSA_KEY + "\n")
    ak.chmod(0o600)
    subprocess.run(["sudo", "-n", "chown", "-R", "0:0", str(ssh_dir)], check=True)
    keys = _write(tmp_path / "authorized_keys.hermes", ED_KEY_1 + "\n")
    try:
        proc = _run(["sudo", "-n", "bash", str(RECOVER), "--account", user, "--home", str(home),
                     "--keys", str(keys), "--report-dir", str(tmp_path / "rep")])
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert ssh_dir.stat().st_uid == os.geteuid()
        assert ak.stat().st_uid == os.geteuid()
        assert stat.S_IMODE(ssh_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(ak.stat().st_mode) == 0o600
        content = ak.read_text()
        assert ED_KEY_1_ID in content and RSA_KEY in content
    finally:
        subprocess.run(["sudo", "-n", "chown", "-R", f"{os.getuid()}:{os.getgid()}",
                        str(ssh_dir)], check=False)


def test_refuses_directory_authorized_keys(tmp_path):
    home = tmp_path / "home"
    ssh_dir = home / ".ssh"
    (ssh_dir / "authorized_keys").mkdir(parents=True)
    keys = _write(tmp_path / "authorized_keys.hermes", ED_KEY_1 + "\n")
    proc = _run(["bash", str(RECOVER), "--account", "u", "--home", str(home),
                 "--keys", str(keys), "--report-dir", str(tmp_path / "rep")])
    assert proc.returncode == 3
    assert "not a regular file" in (proc.stdout + proc.stderr)
    assert (ssh_dir / "authorized_keys").is_dir()
    assert list((ssh_dir / "authorized_keys").iterdir()) == []


def test_report_uses_safe_single_component_hostname(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    keys = _write(tmp_path / "authorized_keys.hermes", ED_KEY_1 + "\n")
    rep = tmp_path / "rep"
    # force a hostile hostname via PATH shim for `hostname -s`
    shim = tmp_path / "bin"
    shim.mkdir()
    fake = shim / "hostname"
    fake.write_text("#!/bin/sh\necho '../../evil/host'\n")
    fake.chmod(0o755)
    env = {"PATH": f"{shim}:/usr/bin:/bin"}
    proc = _run(["bash", str(RECOVER), "--account", "u", "--home", str(home),
                 "--keys", str(keys), "--report-dir", str(rep), "--dry-run"], env=env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    # non-dry to verify the file lands directly in the report dir
    proc = _run(["bash", str(RECOVER), "--account", "u", "--home", str(home),
                 "--keys", str(keys), "--report-dir", str(rep)], env=env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    reports = list(rep.iterdir())
    assert len(reports) == 1 and reports[0].is_file()
    assert "/" not in reports[0].name
    assert not (tmp_path / "evil").exists()


def test_recovers_access_idempotently_and_preserves_existing_keys(tmp_path):
    home = tmp_path / "home"
    ssh_dir = home / ".ssh"
    ssh_dir.mkdir(parents=True)
    ak = _write(ssh_dir / "authorized_keys", RSA_KEY + "\n")
    # break StrictModes the way a drift would: permissive modes
    home.chmod(0o775)
    ssh_dir.chmod(0o755)
    ak.chmod(0o644)
    keys = _write(tmp_path / "authorized_keys.hermes", ED_KEY_1 + "\n" + ED_KEY_2 + "\n")
    report_dir = tmp_path / "rep"

    proc = _run(["bash", str(RECOVER), "--account", "u", "--home", str(home),
                 "--keys", str(keys), "--report-dir", str(report_dir)])
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert stat.S_IMODE(home.stat().st_mode) & 0o022 == 0
    assert stat.S_IMODE(ssh_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(ak.stat().st_mode) == 0o600
    content = ak.read_text()
    assert RSA_KEY in content
    assert ED_KEY_1_ID in content and ED_KEY_2_ID in content
    assert "operator@t14" not in content and "node-f-fleet" not in content
    backups = list(ssh_dir.glob("authorized_keys.pre-hermes-recovery.*"))
    assert len(backups) == 1
    assert RSA_KEY in backups[0].read_text()
    reports = list(report_dir.glob("recovery-report-*.txt"))
    assert len(reports) == 1
    assert len(reports[0].stem.rsplit("-", 1)[1]) == 8  # random suffix
    report = reports[0].read_text()
    assert "authorized_keys" in report
    # no raw journal content is copied to removable media
    assert "journal" not in report.lower()

    # second run: idempotent, no duplicate keys, no new backup needed
    proc2 = _run(["bash", str(RECOVER), "--account", "u", "--home", str(home),
                  "--keys", str(keys), "--report-dir", str(report_dir)])
    assert proc2.returncode == 0
    lines = [ln for ln in ak.read_text().splitlines() if ln.strip()]
    assert len(lines) == len(set(lines)) == 3
    assert "keys added: 0" in proc2.stdout
    assert len(list(ssh_dir.glob("authorized_keys.pre-hermes-recovery.*"))) == 1


def test_matches_by_type_and_blob_and_dedupes_bundle(tmp_path):
    home = tmp_path / "home"
    ssh_dir = home / ".ssh"
    ssh_dir.mkdir(parents=True)
    ed1_id = " ".join(ED_KEY_1.split()[:2])
    # existing entry has options prefix and the same key blob -> must be recognized
    existing = f'from="192.0.2.2.0/24" {ed1_id} old-comment\n'
    ak = _write(ssh_dir / "authorized_keys", existing)
    # bundle repeats ED_KEY_1 twice (different comment) plus ED_KEY_2
    keys = _write(
        tmp_path / "authorized_keys.hermes",
        ED_KEY_1 + "\n" + ED_KEY_1.replace("operator@t14", "dup") + "\n" + ED_KEY_2 + "\n",
    )
    proc = _run(["bash", str(RECOVER), "--account", "u", "--home", str(home),
                 "--keys", str(keys), "--report-dir", str(tmp_path / "rep")])
    assert proc.returncode == 0, proc.stdout + proc.stderr
    lines = [ln for ln in ak.read_text().splitlines() if ln.strip()]
    assert len(lines) == 2
    assert lines[0] == existing.strip()  # untouched
    assert lines[1] == ED_KEY_2_ID
    assert "keys added: 1" in proc.stdout


def test_dry_run_changes_nothing(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    home.chmod(0o775)
    keys = _write(tmp_path / "authorized_keys.hermes", ED_KEY_1 + "\n")
    report_dir = tmp_path / "rep"
    tmpdir = tmp_path / "tmpdir"
    tmpdir.mkdir()
    env = {"PATH": "/usr/bin:/bin", "TMPDIR": str(tmpdir)}
    proc = _run(["bash", str(RECOVER), "--account", "u", "--home", str(home),
                 "--keys", str(keys), "--report-dir", str(report_dir), "--dry-run"], env=env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not (home / ".ssh").exists()
    assert not report_dir.exists()
    assert list(tmpdir.iterdir()) == []  # no temp files even outside the home
    assert stat.S_IMODE(home.stat().st_mode) == 0o775
    assert "dry-run" in proc.stdout


def test_refuses_symlinked_home(tmp_path):
    real_home = tmp_path / "realhome"
    real_home.mkdir()
    link = tmp_path / "homelink"
    link.symlink_to(real_home)
    keys = _write(tmp_path / "authorized_keys.hermes", ED_KEY_1 + "\n")
    proc = _run(["bash", str(RECOVER), "--account", "u", "--home", str(link),
                 "--keys", str(keys), "--report-dir", str(tmp_path / "rep")])
    assert proc.returncode == 3
    assert "symlink" in (proc.stdout + proc.stderr)
    assert not (real_home / ".ssh").exists()
    assert not (tmp_path / "rep").exists()  # no report on refused home


def test_invalid_existing_record_is_not_treated_as_present(tmp_path):
    home = tmp_path / "home"
    ssh_dir = home / ".ssh"
    ssh_dir.mkdir(parents=True)
    # sshd would reject this line (bogus options prefix), so the key is NOT present
    bogus_line = "nonsense " + ED_KEY_1 + "\n"
    ak = _write(ssh_dir / "authorized_keys", bogus_line)
    keys = _write(tmp_path / "authorized_keys.hermes", ED_KEY_1 + "\n")
    proc = _run(["bash", str(RECOVER), "--account", "u", "--home", str(home),
                 "--keys", str(keys), "--report-dir", str(tmp_path / "rep")])
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "keys added: 1" in proc.stdout
    content = ak.read_text()
    assert content.startswith(bogus_line)  # existing bytes preserved
    assert content.count(ED_KEY_1.split()[1]) == 2


def test_malformed_known_options_are_not_treated_as_present(tmp_path):
    bad_lines = [
        f"from {ED_KEY_1}",                 # valued option without a value
        f"command {ED_KEY_1}",              # valued option without a value
        f'restrict="yes" {ED_KEY_1}',       # flag option given a value
        f'from="" {ED_KEY_1}',              # empty option value
        f'from="10.0.0.0/8",bogus-opt {ED_KEY_1}',  # unknown option name
    ]
    for bad in bad_lines:
        home = tmp_path / ("home-" + str(abs(hash(bad)) % 100000))
        ssh_dir = home / ".ssh"
        ssh_dir.mkdir(parents=True)
        ak = _write(ssh_dir / "authorized_keys", bad + "\n")
        keys = _write(home / "bundle", ED_KEY_1 + "\n")
        proc = _run(["bash", str(RECOVER), "--account", "u", "--home", str(home),
                     "--keys", str(keys), "--report-dir", str(tmp_path / "rep")])
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "keys added: 1" in proc.stdout, (bad, proc.stdout)
        assert ak.read_text().startswith(bad + "\n")
    # valid valued option stays recognized as present
    home = tmp_path / "home-valid"
    ssh_dir = home / ".ssh"
    ssh_dir.mkdir(parents=True)
    valid = f'from="10.0.0.0/8",no-pty {ED_KEY_1}'
    _write(ssh_dir / "authorized_keys", valid + "\n")
    keys = _write(home / "bundle", ED_KEY_1 + "\n")
    proc = _run(["bash", str(RECOVER), "--account", "u", "--home", str(home),
                 "--keys", str(keys), "--report-dir", str(tmp_path / "rep")])
    assert proc.returncode == 0
    assert "keys added: 0" in proc.stdout


def test_invalid_valued_option_payloads_are_not_treated_as_present(tmp_path):
    bad_lines = [
        f'tunnel="not-a-number" {ED_KEY_1}',
        f'expiry-time="invalid" {ED_KEY_1}',
        f'environment="not-an-assignment" {ED_KEY_1}',
        f'permitopen="bad" {ED_KEY_1}',
        f'permitlisten="nope" {ED_KEY_1}',
        f'from="ok,bad space" {ED_KEY_1}',
        f'principals="bad name" {ED_KEY_1}',
        f'expiry-time="20271399" {ED_KEY_1}',   # invalid calendar date (month/day)
        f'expiry-time="20270101+0000" {ED_KEY_1}',  # numeric offset suffix not accepted
        f'expiry-time="20270230" {ED_KEY_1}',   # Feb 30
        f'expiry-time="202701012500" {ED_KEY_1}',  # invalid hour
        f'security-key {ED_KEY_1}',               # not an authorized_keys option
    ]
    for idx, bad in enumerate(bad_lines):
        home = tmp_path / f"home-bad-{idx}"
        ssh_dir = home / ".ssh"
        ssh_dir.mkdir(parents=True)
        ak = _write(ssh_dir / "authorized_keys", bad + "\n")
        keys = _write(home / "bundle", ED_KEY_1 + "\n")
        proc = _run(["bash", str(RECOVER), "--account", "u", "--home", str(home),
                     "--keys", str(keys), "--report-dir", str(tmp_path / "rep")])
        assert proc.returncode == 0, (bad, proc.stdout, proc.stderr)
        assert "keys added: 1" in proc.stdout, (bad, proc.stdout)
        assert ak.read_text().startswith(bad + "\n")

    good_lines = [
        f'tunnel="1" {ED_KEY_1}',
        f'tunnel="any" {ED_KEY_1}',
        f'expiry-time="20270101Z" {ED_KEY_1}',
        f'expiry-time="202701011230" {ED_KEY_1}',
        f'expiry-time="20270101123045" {ED_KEY_1}',
        f'environment="FOO=bar" {ED_KEY_1}',
        f'permitopen="host.example:22" {ED_KEY_1}',
        f'permitlisten="127.0.0.1:2222" {ED_KEY_1}',
        f'principals="alice@EXAMPLE" {ED_KEY_1}',
        f'command="/usr/bin/true" {ED_KEY_1}',
        f'from="10.0.0.0/8,!10.1.0.0/16,*.example.com" {ED_KEY_1}',
    ]
    for idx, good in enumerate(good_lines):
        home = tmp_path / f"home-good-{idx}"
        ssh_dir = home / ".ssh"
        ssh_dir.mkdir(parents=True)
        _write(ssh_dir / "authorized_keys", good + "\n")
        keys = _write(home / "bundle", ED_KEY_1 + "\n")
        proc = _run(["bash", str(RECOVER), "--account", "u", "--home", str(home),
                     "--keys", str(keys), "--report-dir", str(tmp_path / "rep")])
        assert proc.returncode == 0, (good, proc.stdout, proc.stderr)
        assert "keys added: 0" in proc.stdout, (good, proc.stdout)


def test_append_only_preserves_existing_bytes_and_inode(tmp_path):
    home = tmp_path / "home"
    ssh_dir = home / ".ssh"
    ssh_dir.mkdir(parents=True)
    original = RSA_KEY  # no trailing newline
    ak = _write(ssh_dir / "authorized_keys", original)
    inode = ak.stat().st_ino
    keys = _write(tmp_path / "authorized_keys.hermes", ED_KEY_1 + "\n")
    proc = _run(["bash", str(RECOVER), "--account", "u", "--home", str(home),
                 "--keys", str(keys), "--report-dir", str(tmp_path / "rep")])
    assert proc.returncode == 0, proc.stdout + proc.stderr
    content = ak.read_text()
    assert content.startswith(original)  # byte-for-byte prefix kept (no truncate)
    assert ak.stat().st_ino == inode
    assert ED_KEY_1_ID in content


def test_backup_made_for_preexisting_empty_authorized_keys(tmp_path):
    home = tmp_path / "home"
    ssh_dir = home / ".ssh"
    ssh_dir.mkdir(parents=True)
    ak = _write(ssh_dir / "authorized_keys", "")
    keys = _write(tmp_path / "authorized_keys.hermes", ED_KEY_1 + "\n")
    proc = _run(["bash", str(RECOVER), "--account", "u", "--home", str(home),
                 "--keys", str(keys), "--report-dir", str(tmp_path / "rep")])
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "keys added: 1" in proc.stdout
    backups = list(ssh_dir.glob("authorized_keys.pre-hermes-recovery.*"))
    assert len(backups) == 1
    assert backups[0].read_text() == ""
    assert ED_KEY_1_ID in ak.read_text()


def test_refuses_symlinked_report_dir(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    victim = tmp_path / "victim"
    victim.mkdir()
    rep_link = tmp_path / "rep"
    rep_link.symlink_to(victim)
    keys = _write(tmp_path / "authorized_keys.hermes", ED_KEY_1 + "\n")
    proc = _run(["bash", str(RECOVER), "--account", "u", "--home", str(home),
                 "--keys", str(keys), "--report-dir", str(rep_link)])
    assert proc.returncode == 4
    assert list(victim.iterdir()) == []
    # symlink in an INTERMEDIATE component must be refused too
    proc2 = _run(["bash", str(RECOVER), "--account", "u", "--home", str(home),
                  "--keys", str(keys), "--report-dir", str(rep_link / "sub" / "deeper")])
    assert proc2.returncode == 4
    assert list(victim.iterdir()) == []
    assert not (home / ".ssh").exists()  # report failure aborts before mutation


def test_report_dir_created_when_missing(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    keys = _write(tmp_path / "authorized_keys.hermes", ED_KEY_1 + "\n")
    rep = tmp_path / "a" / "b" / "reports"
    proc = _run(["bash", str(RECOVER), "--account", "u", "--home", str(home),
                 "--keys", str(keys), "--report-dir", str(rep), "--dry-run"])
    assert proc.returncode == 0
    assert not rep.exists()  # dry-run creates nothing
    proc = _run(["bash", str(RECOVER), "--account", "u", "--home", str(home),
                 "--keys", str(keys), "--report-dir", str(rep)])
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert len(list(rep.glob("recovery-report-*.txt"))) == 1


def test_report_omits_disk_labels_and_mountpoints(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    keys = _write(tmp_path / "authorized_keys.hermes", ED_KEY_1 + "\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_lsblk = bin_dir / "lsblk"
    fake_lsblk.write_text(
        "#!/bin/sh\n"
        "case \"$*\" in\n"
        "  *LABEL*|*MOUNTPOINT*) echo 'sda 10G ext4 restic_password=supersecret /secret/mount';;\n"
        "  *) echo 'sda 10G ext4 usb';;\n"
        "esac\n"
    )
    fake_lsblk.chmod(0o755)
    rep = tmp_path / "rep"
    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '/usr/bin:/bin')}"
    proc = _run(["bash", str(RECOVER), "--account", "u", "--home", str(home),
                 "--keys", str(keys), "--report-dir", str(rep)], env=env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    report = next(rep.glob("recovery-report-*.txt")).read_text()
    assert "supersecret" not in report
    assert "/secret/mount" not in report
    assert "sda 10G ext4 usb" in report


def test_builder_produces_kit_with_checksums_and_public_keys_only(tmp_path):
    k1 = _write(tmp_path / "a.keys", ED_KEY_1 + "\n# comment\n")
    k2 = _write(tmp_path / "b.keys", ED_KEY_2 + "\n" + ED_KEY_1 + " duplicate-comment\n")
    out = tmp_path / "kit"
    # stale file in an existing output dir must not survive the rebuild
    out.mkdir()
    _write(out / "stale-secret.txt", "SECRET\n")
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path),
           "KEYS_FILES": f"{k1}:{k2}", "SKIP_REMOTE_KEYS": "1"}
    proc = _run(["bash", str(BUILD), str(out)], env=env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    for name in ("Makefile", "recover_hermes_access.sh", "collect_diagnostics.sh",
                 "README-RECOVERY.md", "authorized_keys.hermes", "SHA256SUMS"):
        assert (out / name).exists(), name
    assert not (out / "stale-secret.txt").exists()
    assert sorted(p.name for p in out.iterdir()) == [
        "Makefile", "README-RECOVERY.md", "SHA256SUMS", "authorized_keys.hermes",
        "collect_diagnostics.sh", "recover_hermes_access.sh",
    ]
    assert (out / "recover_hermes_access.sh").stat().st_mode & stat.S_IXUSR
    assert (out / "collect_diagnostics.sh").stat().st_mode & stat.S_IXUSR
    bundle = (out / "authorized_keys.hermes").read_text()
    assert ED_KEY_1_ID in bundle and ED_KEY_2_ID in bundle
    assert "operator@t14" not in bundle and "node-f-fleet" not in bundle
    assert "PRIVATE KEY" not in bundle
    # deduped by key blob: 2 keys, not 3 lines
    assert len([ln for ln in bundle.splitlines() if ln.strip()]) == 2
    proc = _run(["sha256sum", "-c", "SHA256SUMS"], cwd=out)
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_builder_strips_comments_so_secrets_cannot_enter_kit(tmp_path):
    bad_comment = 'ssh-ed25519 ' + ED_KEY_1.split()[1] + ' restic_password=supersecret\n'
    k1 = _write(tmp_path / "a.keys", bad_comment)
    out = tmp_path / "kit"
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path),
           "KEYS_FILES": str(k1), "SKIP_REMOTE_KEYS": "1"}
    proc = _run(["bash", str(BUILD), str(out)], env=env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    bundle = (out / "authorized_keys.hermes").read_text()
    assert bundle == ED_KEY_1_ID + "\n"
    assert "supersecret" not in bundle and "restic_password" not in bundle


def test_builder_refuses_private_or_empty_remote_key_but_warns_on_fetch_failure(tmp_path):
    home = tmp_path / "home"
    ssh_dir = home / ".ssh"
    ssh_dir.mkdir(parents=True)
    _write(ssh_dir / "id_ed25519.pub", ED_KEY_1 + "\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_ssh = bin_dir / "ssh"
    def run_with_ssh(body):
        fake_ssh.write_text("#!/bin/sh\n" + body)
        fake_ssh.chmod(0o755)
        env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(home)}
        return _run(["bash", str(BUILD), str(tmp_path / "kit")], env=env)

    # Successful fetch of private material must refuse, not silently omit.
    proc = run_with_ssh("printf '%s\n' " + repr(_PRIVATE_KEY_HEAD) + "\n")
    assert proc.returncode == 3
    assert "private key material" in (proc.stdout + proc.stderr).lower()
    assert not (tmp_path / "kit" / "authorized_keys.hermes").exists()

    # Successful fetch with no key record must refuse (not silently omit).
    proc = run_with_ssh("printf '%s\n' '# empty'\n")
    assert proc.returncode == 3
    assert "no public key records" in (proc.stdout + proc.stderr).lower()
    assert not (tmp_path / "kit" / "authorized_keys.hermes").exists()

    # Successful fetch of invalid non-comment record is refused by validation.
    proc = run_with_ssh("printf '%s\n' 'not-a-key AAAA'\n")
    assert proc.returncode == 3
    assert not (tmp_path / "kit" / "authorized_keys.hermes").exists()

    # Actual SSH fetch failure keeps the documented warning/omit behavior.
    proc = run_with_ssh("exit 255\n")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "could not fetch node-f" in (proc.stdout + proc.stderr)
    assert ED_KEY_1_ID in (tmp_path / "kit" / "authorized_keys.hermes").read_text()


def test_kit_makefile_verify_and_recover_targets(tmp_path):
    k1 = _write(tmp_path / "a.keys", ED_KEY_1 + "\n")
    out = tmp_path / "kit"
    build_env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path),
                 "KEYS_FILES": str(k1), "SKIP_REMOTE_KEYS": "1"}
    proc = _run(["bash", str(BUILD), str(out)], env=build_env)
    assert proc.returncode == 0, proc.stdout + proc.stderr

    proc = _run(["make", "-C", str(out), "verify"], env=build_env)
    assert proc.returncode == 0, proc.stdout + proc.stderr

    proc = _run(["make", "-C", str(out), "help"], env=build_env)
    assert proc.returncode == 0
    assert "make recover ACCOUNT=" in proc.stdout
    assert "make diagnose" in proc.stdout

    proc = _run(["make", "-C", str(out), "recover"], env=build_env)
    assert proc.returncode != 0
    assert "ACCOUNT is required" in (proc.stdout + proc.stderr)

    proc = _run(["make", "-n", "-C", str(out), "recover", "ACCOUNT=fleet"],
                env=build_env)
    assert proc.returncode == 0
    text = proc.stdout + proc.stderr
    assert "sha256sum -c SHA256SUMS" in text
    assert "recover_hermes_access.sh" in text
    assert "--account" in text and "fleet" in text
    assert "--keys" in text and "authorized_keys.hermes" in text

    home = tmp_path / "home"
    home.mkdir()
    home.chmod(0o700)
    rep = tmp_path / "report"
    proc = _run(
        ["make", "-C", str(out), "dry-run", "ACCOUNT=u", "SUDO=",
         f"EXTRA_ARGS=--home {home}", f"REPORT_DIR={rep}"],
        env=build_env,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not rep.exists()


def test_kit_diagnose_target_writes_log_on_usb(tmp_path):
    k1 = _write(tmp_path / "a.keys", ED_KEY_1 + "\n")
    out = tmp_path / "kit"
    build_env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path),
                 "KEYS_FILES": str(k1), "SKIP_REMOTE_KEYS": "1"}
    proc = _run(["bash", str(BUILD), str(out)], env=build_env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    log_dir = tmp_path / "recovery-logs"
    env = dict(os.environ)
    proc = _run(["make", "-C", str(out), "diagnose", "SUDO=",
                 f"LOG_DIR={log_dir}"], env=env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    logs = list(log_dir.glob("hermes-diagnose-*.log"))
    assert len(logs) == 1, proc.stdout + proc.stderr
    text = logs[0].read_text()
    assert "Hermes fleet diagnostic log" in text
    assert "== $ fipsctl show peers ==" in text
    assert "== $ ip -br addr ==" in text
    assert "finished_utc:" in text
    assert "PRIVATE KEY" not in text
    assert stat.S_IMODE(logs[0].stat().st_mode) == 0o600
    assert "journalctl" not in (out / "collect_diagnostics.sh").read_text()
    assert str(logs[0]) in proc.stdout


def test_builder_refuses_private_key_material(tmp_path):
    bad = _write(tmp_path / "bad.keys", _PRIVATE_KEY_HEAD + "\nxx\n")
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path),
           "KEYS_FILES": str(bad), "SKIP_REMOTE_KEYS": "1"}
    proc = _run(["bash", str(BUILD), str(tmp_path / "kit")], env=env)
    assert proc.returncode == 3
    assert not (tmp_path / "kit" / "authorized_keys.hermes").exists()


def test_builder_refuses_invalid_public_key_records(tmp_path):
    for content in (
        "ssh-ed25519 this-is-not-a-blob comment\n",
        _malformed_blob() + "\n",
        f'from="192.0.2.2.0/24" {ED_KEY_1}\n',
    ):
        bad = _write(tmp_path / "bad.keys", content)
        env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path),
               "KEYS_FILES": str(bad), "SKIP_REMOTE_KEYS": "1"}
        proc = _run(["bash", str(BUILD), str(tmp_path / "kit")], env=env)
        assert proc.returncode == 3, (content, proc.stdout, proc.stderr)
        assert not (tmp_path / "kit" / "authorized_keys.hermes").exists()


def test_makefile_has_usb_recovery_targets():
    mk = (ROOT / "Makefile").read_text()
    assert "usb-recovery-kit:" in mk
    assert "build_usb_recovery_kit.sh" in mk
    assert "usb-recovery-deploy:" in mk
    assert "opencode/usb-recovery-kit" in mk
    assert "sha256sum -c SHA256SUMS" in mk


def test_readme_documents_public_key_only_and_verification():
    text = README.read_text()
    assert "sha256sum -c SHA256SUMS" in text
    assert "private" in text.lower()
    assert "fleet" in text and "fleet" in text
    assert "make diagnose" in text and "recovery-logs" in text
