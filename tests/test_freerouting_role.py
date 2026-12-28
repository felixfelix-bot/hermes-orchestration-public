#!/usr/bin/env python3
"""Contract tests for the freerouting half of roles/81-kicad-headless.

WHY THESE EXIST. freerouting was hand-downloaded into a user home and used to route
the flight board; nothing in the repo provisioned it, so a rebuilt node silently lacks
the router and the next operator re-downloads an unpinned build.

Role 81 already installed it. An earlier attempt of mine put this in a separate role
90-freerouting, which was wrong twice over: role 81 already owned the install, and two
roles writing /usr/local/bin/freerouting means whichever converges last silently wins.
One owner. These tests pin the defects found by RUNNING the role on node-f, not by reading it.

Run:  PYTHONPATH=/usr/lib/python3/dist-packages pytest tests/test_freerouting_role.py
"""
from pathlib import Path

import yaml

ROLE = Path(__file__).resolve().parent.parent / "roles" / "81-kicad-headless"
TASKS = ROLE / "tasks" / "freerouting.yml"
DEFAULTS = ROLE / "defaults" / "main.yml"
MAIN = ROLE / "tasks" / "main.yml"


def _load_defaults():
    return yaml.safe_load(DEFAULTS.read_text())


def _task_text():
    return TASKS.read_text()


# ---- pinning --------------------------------------------------------------- #


def test_version_is_pinned_exactly():
    text = DEFAULTS.read_text()
    assert 'freerouting_version: "2.5.0"' in text
    # A floating ref would let two converges of the same commit produce different boards.
    for banned in ("latest", "master", "main", "HEAD", "dev"):
        assert f'freerouting_version: "{banned}"' not in text


def test_jar_is_pinned_by_sha256():
    d = _load_defaults()
    sha = d["freerouting_jar_sha256"]
    assert len(sha) == 64 and all(c in "0123456789abcdef" for c in sha), sha
    # The checksum must actually be wired into the download, not merely declared.
    assert "sha256:{{ freerouting_jar_sha256 }}" in _task_text()


def test_install_root_is_not_a_user_home():
    # A root-owned tool invoked from /usr/local/bin must not live under /home/<user>:
    # it breaks for any other account and vanishes when that home is re-owned.
    root = _load_defaults()["freerouting_root"]
    assert not root.startswith("/home/"), f"toolchain binary under a user home: {root}"
    assert root.startswith("/opt/"), root


def test_download_forces_reverification():
    # force: false means a pin bump or a corrected sha256 never re-downloads. The stale
    # file then fails the version read-back forever with no self-heal. get_url still
    # skips the transfer when the checksum already matches, so true stays idempotent.
    #
    # Assert on the TASK PARAMETER, not on the file text: the comment above necessarily
    # says "with force: false ..." to explain the defect, so a substring check fails on
    # the fix it is meant to protect. That exact mistake was already made once in this
    # session with the analytics flag.
    d = yaml.safe_load(_task_text())
    dl = [t for t in d if t.get("name", "").startswith("Download the pinned")]
    assert len(dl) == 1, [t.get("name") for t in d]
    force = dl[0]["ansible.builtin.get_url"].get("force")
    assert force is True, f"download must re-verify against the pin, got force={force!r}"


# ---- check-mode safety ----------------------------------------------------- #


def test_download_is_skipped_in_check_mode():
    # Under --check the install root is only simulated, so get_url aborts with
    # "Destination ... does not exist". deploy.sh runs --check before apply and aborts
    # on failure, so an unguarded download makes the role permanently unappliable.
    d = yaml.safe_load(_task_text())
    dl = [t for t in d if t.get("name", "").startswith("Download the pinned")]
    assert len(dl) == 1, [t.get("name") for t in d]
    assert "not ansible_check_mode" in str(dl[0].get("when", ""))


def test_readback_is_guarded_against_a_host_with_no_wrapper():
    # The read-back carries check_mode: false, so it runs for real even under --check.
    # Unguarded it fails on a not-yet-provisioned host -- and because deploy.sh pre-flights
    # with --check, the role can then never be applied at all.
    d = yaml.safe_load(_task_text())
    rb = [t for t in d if t.get("name", "").startswith("Read back")]
    assert len(rb) == 1
    when = str(rb[0].get("when", ""))
    assert "not ansible_check_mode" in when, when
    assert "freerouting_wrapper.stat.exists" in when, when


# ---- the wrapper ----------------------------------------------------------- #


def _wrapper_body():
    d = yaml.safe_load(_task_text())
    w = [t for t in d if t.get("name") == "Install the freerouting wrapper"]
    assert len(w) == 1
    return w[0]["ansible.builtin.copy"]["content"]


def _wrapper_args():
    """The lines that build the command line, not the comments around them."""
    return " ".join(
        ln.strip() for ln in _wrapper_body().splitlines()
        if ln.strip().startswith(("exec ", "JAR="))
    )


def test_wrapper_runs_headless_and_disables_the_gui():
    body = _wrapper_body()
    assert "-Djava.awt.headless=true" in body
    # Without this the JVM build warns "Couldn't get screen resolution" and can block in
    # GUI init where there is no X server.
    assert "--gui.enabled=false" in body


def test_wrapper_does_not_pass_an_invented_analytics_flag():
    # Measured on node-f against 2.5.0: there is no analytics.enabled property. Passing it
    # produced "WARN Unknown settings property" while the tracking call still fired and
    # failed HTTP 403 -- invalid AND ineffective, so it implied a suppression that was
    # not happening. Assert on the ARGUMENTS, not the file: the comment above necessarily
    # names the flag to explain why it is gone.
    assert "analytics.enabled" not in _wrapper_args()


def test_wrapper_fails_loudly_when_the_jar_is_missing():
    body = _wrapper_body()
    # A wrapper that execs java on a nonexistent path reads as a broken tool rather than
    # a missing install, and gives the next operator nothing to act on.
    assert "[ ! -f" in body
    assert "exit 127" in body
    assert "set -eu" in body


def test_wrapper_and_download_agree_on_the_jar_path():
    body = _wrapper_body()
    assert "{{ freerouting_root }}/freerouting-{{ freerouting_version }}.jar" in body
    assert (
        "{{ freerouting_root }}/freerouting-{{ freerouting_version }}.jar"
        in _task_text()
    )


# ---- wiring ---------------------------------------------------------------- #


def test_role_includes_the_freerouting_tasks():
    assert "include_tasks: freerouting.yml" in MAIN.read_text()


def test_no_second_role_owns_the_same_binary():
    # The defect this file's docstring records: a duplicate role 90-freerouting wrote the
    # same /usr/local/bin/freerouting with different content, so whichever converged last
    # won. One role must own the toolchain.
    owners = []
    for candidate in ROLE.parent.iterdir():
        if not candidate.is_dir():
            continue
        for f in candidate.rglob("*.yml"):
            try:
                text = f.read_text()
            except (OSError, UnicodeDecodeError):
                continue
            if "/usr/local/bin/freerouting" in text and "dest:" in text:
                owners.append(candidate.name)
    assert owners == ["81-kicad-headless"], owners


def test_the_readback_matches_the_string_the_jar_actually_emits():
    text = _task_text()
    # The jar prints "Freerouting v2.5.0". The native CLI prints "Freerouting CLI v...".
    # An earlier probe grepped for the CLI form and matched nothing while reporting ok.
    assert 'grep -oE "Freerouting v[0-9.]+"' in text
