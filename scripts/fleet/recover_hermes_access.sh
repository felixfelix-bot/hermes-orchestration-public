#!/usr/bin/env bash
# recover_hermes_access.sh — physical-console recovery for fleet SSH access.
#
# Restores the fleet/operator PUBLIC keys into the target account's
# ~/.ssh/authorized_keys, repairs StrictModes permissions, and writes a
# structured diagnostic report next to this script (or --report-dir).
#
# Public keys only: this script refuses any file that contains private key
# material, refuses invalid key records (validated with ssh-keygen), and never
# follows a symlinked home / ~/.ssh / authorized_keys. All mutating filesystem
# operations run on O_NOFOLLOW directory file descriptors opened component by
# component, so an account cannot win a check-then-use race against root.
#
# Usage (from a mounted USB stick, as root):
#   sudo ./recover_hermes_access.sh --account fleet \
#       --keys ./authorized_keys.hermes [--dry-run] [--report-dir DIR]
#
# Idempotent and append-only: existing authorized_keys entries (including ones
# with valid sshd options) are preserved byte-for-byte; only keys whose
# normalized "type + blob" is missing are appended. A timestamped backup is
# taken before any change. --dry-run creates and modifies nothing.
set -euo pipefail

ACCOUNT=""
KEYS=""
DRY_RUN=0
REPORT_DIR=""
HOME_OVERRIDE=""

usage() {
  cat >&2 <<'EOF'
Usage: sudo ./recover_hermes_access.sh --account ACCOUNT [--keys FILE]
                                       [--dry-run] [--report-dir DIR]

  --account ACCOUNT   local account whose ~/.ssh/authorized_keys is repaired
                      (default: $SUDO_USER or the current user)
  --keys FILE         public-key bundle (default: ./authorized_keys.hermes
                      next to this script)
  --dry-run           print what would change without creating/modifying anything
  --report-dir DIR    where the diagnostic report is written (default:
                      ./recovery-reports next to this script)
  --home DIR          override the account home (testing only)
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --account) ACCOUNT="${2:-}"; shift 2 ;;
    --keys) KEYS="${2:-}"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    --report-dir) REPORT_DIR="${2:-}"; shift 2 ;;
    --home) HOME_OVERRIDE="${2:-}"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "recover_hermes_access: unknown argument: $1" >&2; usage; exit 2 ;;
  esac
done

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
[ -n "$KEYS" ] || KEYS="$SCRIPT_DIR/authorized_keys.hermes"
[ -n "$ACCOUNT" ] || ACCOUNT="${SUDO_USER:-$(id -un)}"
[ -n "$REPORT_DIR" ] || REPORT_DIR="$SCRIPT_DIR/recovery-reports"

for tool in python3 ssh-keygen; do
  if ! command -v "$tool" >/dev/null 2>&1; then
    echo "recover_hermes_access: $tool is required" >&2
    exit 2
  fi
done

AS_ROOT=0
[ "$(id -u)" -eq 0 ] && AS_ROOT=1
if [ -z "$HOME_OVERRIDE" ] && [ "$AS_ROOT" -ne 1 ]; then
  echo "recover_hermes_access: must run as root (use sudo)" >&2
  exit 2
fi

# validate_bundle_key LINE -> prints "TYPE BLOB" and exits 0 only for a strict
# OpenSSH public key record: the key TYPE must be the first field (no options
# in the kit bundle), the base64 blob must embed the declared type, and
# ssh-keygen must accept the complete blob layout for that key type.
validate_bundle_key() {
  local line="$1" id
  if ! id="$(python3 - "$line" <<'PY'
import base64, struct, sys

types = {
    "ssh-ed25519", "ssh-rsa", "ssh-dss",
    "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521",
    "operator@example.com", "operator@example.com",
}
fields = sys.argv[1].strip().split()
if len(fields) < 2 or fields[0] not in types:
    sys.exit(1)
key_type, blob = fields[0], fields[1]
try:
    raw = base64.b64decode(blob, validate=True)
except Exception:
    sys.exit(1)
if len(raw) < 4:
    sys.exit(1)
n = struct.unpack(">I", raw[:4])[0]
if n != len(key_type) or raw[4:4 + n].decode("ascii", "replace") != key_type:
    sys.exit(1)
print(key_type, blob)
PY
)"; then
    return 1
  fi
  if ! printf '%s\n' "$line" | ssh-keygen -lf - >/dev/null 2>&1; then
    return 1
  fi
  printf '%s\n' "$id"
}

# ---- validate the public-key bundle (never carry private keys) -------------
if [ ! -f "$KEYS" ]; then
  echo "recover_hermes_access: keys file not found: $KEYS" >&2
  exit 3
fi
if grep -q "PRIVATE KEY" "$KEYS"; then
  echo "recover_hermes_access: refusing: $KEYS contains a private key; the USB kit must hold public keys only" >&2
  exit 3
fi
KEY_LINES=()
KEY_IDS=()
while IFS= read -r line; do
  line="${line%$'\r'}"
  if ! key_id="$(validate_bundle_key "$line")"; then
    echo "recover_hermes_access: refusing: invalid public key record in $KEYS: ${line:0:48}..." >&2
    exit 3
  fi
  KEY_LINES+=("$key_id")
  KEY_IDS+=("$key_id")
done < <(grep -Ev '^[[:space:]]*(#|$)' "$KEYS" || true)
if [ "${#KEY_LINES[@]}" -eq 0 ]; then
  echo "recover_hermes_access: refusing: no public keys in $KEYS" >&2
  exit 3
fi

# ---- resolve the account home and ids --------------------------------------
ACCOUNT_UID=""
ACCOUNT_GID=""
if [ -n "$HOME_OVERRIDE" ]; then
  ACCOUNT_HOME="$HOME_OVERRIDE"
  ACCOUNT_UID="$(id -u "$ACCOUNT" 2>/dev/null || true)"
  ACCOUNT_GID="$(id -g "$ACCOUNT" 2>/dev/null || true)"
else
  passwd_line="$(getent passwd "$ACCOUNT" || true)"
  ACCOUNT_HOME="$(cut -d: -f6 <<<"$passwd_line")"
  ACCOUNT_UID="$(cut -d: -f3 <<<"$passwd_line")"
  ACCOUNT_GID="$(cut -d: -f4 <<<"$passwd_line")"
  if [ -z "$ACCOUNT_HOME" ]; then
    echo "recover_hermes_access: unknown account: $ACCOUNT" >&2
    exit 3
  fi
fi

# ---- home preflight BEFORE the report is written ---------------------------
# Component-wise O_DIRECTORY|O_NOFOLLOW walk from "/" and an openability check,
# so a missing, symlinked, non-directory or inaccessible home is refused
# (rc 3) with no report/mutation side effect.
IFS= read -r -d '' HOME_PREFLIGHT_PY <<'PY' || true
import errno, os, stat, sys

path = sys.argv[1]
uid_s = sys.argv[2] if len(sys.argv) > 2 else ""
if not path.startswith("/"):
    print(f"recover_hermes_access: refusing: home path must be absolute: {path}", file=sys.stderr)
    sys.exit(3)
fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
try:
    for part in [p for p in path.split("/") if p and p != "."]:
        if part == "..":
            print(f"recover_hermes_access: refusing: '..' in home path: {path}", file=sys.stderr)
            sys.exit(3)
        try:
            nfd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                msg = f"path component is a symlink or not a directory: {part}"
            elif exc.errno == errno.ENOENT:
                msg = f"home dir does not exist: {path}"
            elif exc.errno == errno.EACCES:
                msg = f"cannot open home directory {path}: permission denied"
            else:
                msg = f"cannot open home directory {path}: {exc}"
            print(f"recover_hermes_access: refusing: {msg}", file=sys.stderr)
            sys.exit(3)
        os.close(fd)
        fd = nfd

    # Non-root preflight: the account euid must own the home and be able to
    # create/modify .ssh; root can repair/override everything.
    euid = os.geteuid()
    if euid != 0:
        hst = os.fstat(fd)
        expected = int(uid_s) if uid_s else euid
        if hst.st_uid != expected:
            print(
                f"recover_hermes_access: refusing: home dir {path} is owned by uid "
                f"{hst.st_uid}, expected {expected}; run as root",
                file=sys.stderr,
            )
            sys.exit(3)
        try:
            sst = os.stat(".ssh", dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            sst = None
        if sst is None:
            if not (stat.S_IMODE(hst.st_mode) & stat.S_IWUSR):
                print(
                    f"recover_hermes_access: refusing: home dir {path} is not writable "
                    "by the account; cannot create .ssh",
                    file=sys.stderr,
                )
                sys.exit(3)
        else:
            if stat.S_ISLNK(sst.st_mode) or not stat.S_ISDIR(sst.st_mode):
                print(
                    f"recover_hermes_access: refusing: .ssh is a symlink or not a directory",
                    file=sys.stderr,
                )
                sys.exit(3)
            if sst.st_uid != expected:
                print(
                    f"recover_hermes_access: refusing: .ssh is owned by uid {sst.st_uid} "
                    "(StrictModes allows root, but non-root cannot chmod it); run as root",
                    file=sys.stderr,
                )
                sys.exit(3)
finally:
    try:
        os.close(fd)
    except OSError:
        pass
PY
set +e
python3 -c "$HOME_PREFLIGHT_PY" "$ACCOUNT_HOME" "$ACCOUNT_UID"
HOME_PREFLIGHT_RC=$?
set -e
if [ "$HOME_PREFLIGHT_RC" -ne 0 ]; then
  exit "$HOME_PREFLIGHT_RC"
fi

# ---- diagnostic report (structured, read-only, no journal/secret content) ---
collect_report() {
  echo "host: $(hostname -f 2>/dev/null || hostname)"
  echo "date: $(date -Is)"
  echo "account: $ACCOUNT  home: $ACCOUNT_HOME"
  echo "== uname =="; uname -a 2>&1 || true
  echo "== uptime =="; uptime 2>&1 || true
  echo "== disks =="; lsblk -o NAME,SIZE,FSTYPE,TRAN 2>/dev/null | grep -v '^loop' || true
  echo "== addresses =="; ip -br addr 2>/dev/null || true
  echo "== failed user units (names only) =="
  local uid
  uid="$(id -u "$ACCOUNT" 2>/dev/null || true)"
  if [ "$AS_ROOT" -eq 1 ] && [ -n "$uid" ] && command -v systemctl >/dev/null 2>&1; then
    XDG_RUNTIME_DIR="/run/user/$uid" systemctl --user --machine="$ACCOUNT@.host" \
      list-units --failed --no-legend --plain --no-pager 2>&1 | awk '{print $1, $3, $4}' | head -30 || true
  fi
  echo "== hermes/fleet user units (names only) =="
  if [ "$AS_ROOT" -eq 1 ] && [ -n "$uid" ] && command -v systemctl >/dev/null 2>&1; then
    XDG_RUNTIME_DIR="/run/user/$uid" systemctl --user --machine="$ACCOUNT@.host" \
      list-units --all --no-legend --plain --no-pager 2>&1 \
      | grep -iE 'hermes|fleet|litestream' | awk '{print $1, $3, $4}' | head -30 || true
  fi
  echo "== permissions before repair =="
  stat -c '%a %U:%G %n' "$ACCOUNT_HOME" "$ACCOUNT_HOME/.ssh" "$ACCOUNT_HOME/.ssh/authorized_keys" 2>&1 || true
  echo "== key bundle =="
  echo "bundle keys: ${#KEY_LINES[@]}"
}

# Report writer: opens the report dir without following a final symlink and
# creates a non-predictable, exclusive file (O_CREAT|O_EXCL|O_NOFOLLOW).
IFS= read -r -d '' REPORT_PY <<'PY' || true
import errno, os, re, secrets, sys, time

report_dir, host = sys.argv[1], sys.argv[2]
# hostname is untrusted input for the filename: keep it to a single safe component
host = re.sub(r'[^A-Za-z0-9_.-]', '_', host) or "host"
if not os.path.isabs(report_dir):
    report_dir = os.path.join(os.getcwd(), report_dir)

def fail(msg):
    print(f"recover_hermes_access: {msg}", file=sys.stderr)
    sys.exit(4)

# Walk the report path component by component from "/" with
# O_DIRECTORY|O_NOFOLLOW, creating missing components with mkdirat on the
# already-verified parent fd. A symlink in ANY component is refused.
fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
try:
    for part in [p for p in report_dir.split("/") if p and p != "."]:
        if part == "..":
            fail(f"refusing '..' in report dir: {report_dir}")
        try:
            nfd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
        except FileNotFoundError:
            try:
                os.mkdir(part, 0o755, dir_fd=fd)
            except FileExistsError:
                pass
            try:
                nfd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    fail(f"refusing report dir {report_dir}: component '{part}' is a symlink or not a directory")
                raise
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                fail(f"refusing report dir {report_dir}: component '{part}' is a symlink or not a directory")
            raise
        os.close(fd)
        fd = nfd
except OSError as exc:
    try:
        os.close(fd)
    except OSError:
        pass
    fail(f"cannot create report dir {report_dir}: {exc}")

name = None
try:
    out_fd = None
    for _ in range(10):
        name = f"recovery-report-{host}-{time.strftime('%Y%m%dT%H%M%S')}-{secrets.token_hex(4)}.txt"
        try:
            out_fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=fd)
            break
        except FileExistsError:
            continue
    if out_fd is None:
        fail("cannot create report file")
    data = sys.stdin.buffer.read()
    view = memoryview(data)
    while view:
        view = view[os.write(out_fd, view):]
    os.fsync(out_fd)
    os.close(out_fd)
finally:
    os.close(fd)
print(os.path.join(report_dir, name))
PY

if [ "$DRY_RUN" -eq 1 ]; then
  echo "[dry-run] would write diagnostic report under $REPORT_DIR"
else
  set +e
  REPORT_FILE="$(collect_report | python3 -c "$REPORT_PY" "$REPORT_DIR" "$(hostname -s 2>/dev/null || hostname)")"
  REPORT_RC=$?
  set -e
  if [ "$REPORT_RC" -ne 0 ]; then
    echo "recover_hermes_access: failed to write diagnostic report" >&2
    exit 4
  fi
  echo "diagnostic report: $REPORT_FILE"
fi

# ---- race-safe mutation via component-wise O_NOFOLLOW directory fds ----------
# Bundle keys arrive on stdin (no temporary files, even in dry-run). The Python
# helper opens the home path component by component from "/" with
# O_DIRECTORY|O_NOFOLLOW, opens ~/.ssh and authorized_keys the same way, and
# performs every chmod/chown/read/append/backup on the descriptors themselves.
# Existing authorized_keys lines are only considered "present" when they are
# structurally valid sshd records (plain key, or known options + key + valid
# blob); appends use an O_APPEND descriptor and never truncate the file.
IFS= read -r -d '' MUTATE_PY <<'PY' || true
import base64, datetime, errno, os, re, stat, struct, sys, time

home, mode, uid_s, gid_s = sys.argv[1:5]
dry = mode == "dry-run"
uid = int(uid_s) if uid_s else None
gid = int(gid_s) if gid_s else None
chown = uid is not None and gid is not None and os.geteuid() == 0

TYPES = {
    "ssh-ed25519", "ssh-rsa", "ssh-dss",
    "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521",
    "operator@example.com", "operator@example.com",
}
# sshd authorized_keys option names, split by syntax: valued options require
# a non-empty double-quoted argument (`name="value"`), flag options take none.
VALUED_OPTIONS = {
    "command", "environment", "expiry-time", "from",
    "permitlisten", "permitopen", "principals", "tunnel",
}
FLAG_OPTIONS = {
    "agent-forwarding", "cert-authority", "no-agent-forwarding",
    "no-port-forwarding", "no-pty", "no-touch-required", "no-user-rc",
    "no-X11-forwarding", "port-forwarding", "pty", "restrict",
    "user-rc", "verify-required", "X11-forwarding",
}
OPT_RE = r'[A-Za-z0-9-]+(?:="(?:[^"\\]|\\.)*")?'
OPTIONS_RE = re.compile(rf'^{OPT_RE}(?:,{OPT_RE})*$')


HOST_RE = r'(?:\*|\[[0-9A-Fa-f:]+\]|[A-Za-z0-9.-]+)'
PORT_RE = r'(?:\d+|\*)'


def valued_option_valid(name, raw):
    """Validate the unquoted payload of a valued sshd authorized_keys option."""
    if not raw:
        return False
    if name == "command":
        return True
    if name == "from":
        parts = raw.split(",")
        return all(re.fullmatch(r'!?[A-Za-z0-9_.:*/?\[\]-]+', p) for p in parts)
    if name == "environment":
        return re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*=.+', raw) is not None
    if name == "expiry-time":
        # sshd timespec: YYYYMMDD[HHMM[SS]] with optional trailing Z (UTC).
        s = raw[:-1] if raw.endswith("Z") else raw
        fmts = {8: "%Y%m%d", 12: "%Y%m%d%H%M", 14: "%Y%m%d%H%M%S"}
        if len(s) not in fmts or not re.fullmatch(r'\d+', s):
            return False
        try:
            datetime.datetime.strptime(s, fmts[len(s)])
        except ValueError:
            return False
        return True
    if name == "principals":
        return all(re.fullmatch(r'[A-Za-z0-9_.@-]+', p) for p in raw.split(","))
    if name == "tunnel":
        return re.fullmatch(r'\d+|any', raw) is not None
    if name == "permitopen":
        return all(
            re.fullmatch(rf'{HOST_RE}:{PORT_RE}', p) is not None for p in raw.split(",")
        )
    if name == "permitlisten":
        return all(
            re.fullmatch(rf'(?:{HOST_RE}:)?{PORT_RE}', p) is not None
            for p in raw.split(",")
        )
    return False


def option_item_valid(item):
    if "=" in item:
        name, quoted = item.split("=", 1)
        if name not in VALUED_OPTIONS:
            return False
        if len(quoted) < 3 or quoted[0] != '"' or quoted[-1] != '"':
            return False
        return valued_option_valid(name, quoted[1:-1])
    return item in FLAG_OPTIONS


def refuse(msg):
    print("recover_hermes_access: refusing: " + msg, file=sys.stderr)
    sys.exit(3)


def check_create_capability(dir_fd, label):
    """Verify creation rights in dir_fd before any mode/ownership mutation.

    Root can bypass DAC mode bits, so os.access()/mode checks are not enough:
    read-only filesystems, immutable directories, and root-squashed NFS can
    still deny creation.  Probe with a unique file and remove it immediately.
    """
    name = f".recover-hermes-write-probe.{os.getpid()}.{time.time_ns()}"
    try:
        fd = os.open(
            name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600,
            dir_fd=dir_fd,
        )
    except OSError as exc:
        refuse(f"{label} is not writable/creatable: {exc}")
    try:
        os.close(fd)
        os.unlink(name, dir_fd=dir_fd)
    except OSError as exc:
        refuse(f"cannot clean up {label} write probe: {exc}")


def write_all_or_refuse(fd, data, label):
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
    except OSError as exc:
        refuse(f"{label}: {exc}")


def os_or_refuse(label, fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except OSError as exc:
        refuse(f"{label}: {exc}")


def stat_identity(st):
    return (st.st_dev, st.st_ino, stat.S_IFMT(st.st_mode), st.st_uid, st.st_gid)


def blob_id(key_type, blob):
    try:
        raw = base64.b64decode(blob, validate=True)
    except Exception:
        return None
    if len(raw) < 4:
        return None
    n = struct.unpack(">I", raw[:4])[0]
    if n != len(key_type) or raw[4:4 + n].decode("ascii", "replace") != key_type:
        return None
    return key_type + " " + blob


def parse_authorized_key(line):
    """Return normalized 'type blob' for a structurally valid sshd record."""
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    fields = line.split()
    if not fields:
        return None
    if fields[0] in TYPES:
        if len(fields) < 2:
            return None
        return blob_id(fields[0], fields[1])
    if not OPTIONS_RE.match(fields[0]) and '"' not in fields[0]:
        return None
    m = re.match(rf'^({OPT_RE}(?:,{OPT_RE})*)\s+(\S+)\s+(\S+)(?:\s+.*)?$', line)
    if not m:
        return None
    opts, key_type, blob = m.group(1), m.group(2), m.group(3)
    if key_type not in TYPES:
        return None
    items = re.findall(OPT_RE, opts)
    if not items or ",".join(items) != opts:
        return None
    for item in items:
        if not option_item_valid(item):
            return None
    return blob_id(key_type, blob)


def open_dir_nofollow(path):
    """Open an absolute directory path component-wise with O_NOFOLLOW."""
    if not path.startswith("/"):
        refuse(f"home path must be absolute: {path}")
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in [p for p in path.split("/") if p and p != "."]:
            if part == "..":
                refuse(f"refusing '..' in home path: {path}")
            try:
                nfd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    refuse(f"path component is a symlink or not a directory: {part}")
                if exc.errno == errno.ENOENT:
                    refuse(f"home dir does not exist: {path}")
                raise
            os.close(fd)
            fd = nfd
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    return fd


def read_all(fd):
    chunks, off = [], 0
    while True:
        chunk = os.pread(fd, 65536, off)
        if not chunk:
            break
        chunks.append(chunk)
        off += len(chunk)
    return b"".join(chunks)


bundle = [ln.rstrip("\n") for ln in sys.stdin.read().splitlines() if ln.strip()]
bundle_ids = [parse_authorized_key(ln) for ln in bundle]
if any(i is None for i in bundle_ids):
    refuse("internal error: unparsed bundle key")

try:
    home_fd = open_dir_nofollow(home)
except OSError as exc:
    refuse(f"cannot open home directory {home}: {exc}")
try:
    euid = os.geteuid()
    hst = os.fstat(home_fd)

    # ---- pre-flight: ALL ownership/type/access checks before any mutation ----
    # StrictModes requires home, .ssh and authorized_keys to be owned by the
    # account or root. stat(2) on the entries works without opening them, and
    # the authorized_keys open (or .ssh creatability) is also performed here,
    # so no refusal can happen after a chmod/chown/create has already landed.
    home_owner_repair = False
    if uid is not None and hst.st_uid not in (0, uid):
        if euid == 0:
            home_owner_repair = True
        else:
            refuse(
                f"home dir {home} is owned by uid {hst.st_uid}, expected {uid} or 0; "
                "run as root to repair"
            )
    home_mode_repair = bool(stat.S_IMODE(hst.st_mode) & 0o022)
    if home_mode_repair and euid != 0 and hst.st_uid != euid:
        refuse(
            f"home dir {home} needs a mode repair but is owned by uid {hst.st_uid}; "
            "run as root to repair"
        )

    sst = None
    try:
        sst = os.stat(".ssh", dir_fd=home_fd, follow_symlinks=False)
    except FileNotFoundError:
        sst = None
    except PermissionError as exc:
        refuse(f"cannot inspect .ssh: {exc}")
    ssh_owner_repair = False
    ssh_fd = None
    if sst is not None:
        if stat.S_ISLNK(sst.st_mode):
            refuse(".ssh is a symlink")
        if not stat.S_ISDIR(sst.st_mode):
            refuse(".ssh is not a directory")
        if uid is not None and sst.st_uid not in (0, uid):
            if euid == 0:
                ssh_owner_repair = True
            else:
                refuse(
                    f".ssh is owned by uid {sst.st_uid}, expected {uid} or 0; "
                    "run as root to repair"
                )
        elif euid != 0 and sst.st_uid != euid:
            refuse(
                f".ssh is owned by uid {sst.st_uid} (StrictModes allows root, but "
                "non-root cannot chmod it); run as root"
            )
        try:
            ssh_fd = os.open(
                ".ssh", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=home_fd
            )
        except PermissionError as exc:
            refuse(f"cannot open .ssh: {exc}")
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                refuse(".ssh is a symlink or not a directory")
            refuse(f"cannot open .ssh: {exc}")
        sfst = os.fstat(ssh_fd)
        if stat_identity(sfst) != stat_identity(sst):
            refuse(".ssh changed during recovery; refusing to modify it; re-run")
        sst = sfst

    if sst is None and not dry and euid != 0:
        if hst.st_uid != euid:
            refuse(
                f"home dir {home} is owned by uid {hst.st_uid}; non-root cannot "
                "create .ssh — run as root"
            )
        if not (stat.S_IMODE(hst.st_mode) & stat.S_IWUSR):
            refuse("home dir is not writable by the account; cannot create .ssh")
    if sst is None and not dry:
        check_create_capability(home_fd, f"home dir {home}")
        try:
            os.mkdir(".ssh", 0o700, dir_fd=home_fd)
        except FileExistsError:
            refuse(".ssh appeared during recovery; refusing to modify it; re-run")
        except OSError as exc:
            refuse(f"cannot create .ssh: {exc}")
        try:
            created_sst = os.stat(".ssh", dir_fd=home_fd, follow_symlinks=False)
            ssh_fd = os.open(
                ".ssh", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=home_fd
            )
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                refuse(".ssh is a symlink or not a directory")
            refuse(f"cannot open newly created .ssh: {exc}")
        sfst = os.fstat(ssh_fd)
        if stat_identity(sfst) != stat_identity(created_sst):
            refuse(".ssh changed after creation; refusing to modify it; re-run")
        if not stat.S_ISDIR(sfst.st_mode):
            refuse(".ssh is not a directory")
        try:
            entries = os.listdir(ssh_fd)
        except OSError as exc:
            refuse(f"cannot inspect newly created .ssh: {exc}")
        if entries:
            refuse(".ssh was not empty after creation; refusing to modify it; re-run")
        sst = sfst

    ak_stat = None
    if ssh_fd is not None:
        try:
            ak_stat = os.stat("authorized_keys", dir_fd=ssh_fd, follow_symlinks=False)
        except FileNotFoundError:
            ak_stat = None
        except PermissionError as exc:
            refuse(f"cannot inspect authorized_keys: {exc}")
    ak_owner_repair = False
    if ak_stat is not None:
        if stat.S_ISLNK(ak_stat.st_mode):
            refuse("authorized_keys is a symlink")
        if not stat.S_ISREG(ak_stat.st_mode):
            refuse("authorized_keys is not a regular file")
        if uid is not None and ak_stat.st_uid not in (0, uid):
            if euid == 0:
                ak_owner_repair = True
            else:
                refuse(
                    f"authorized_keys is owned by uid {ak_stat.st_uid}, expected "
                    f"{uid} or 0; run as root to repair"
                )
        elif euid != 0 and ak_stat.st_uid != euid:
            refuse(
                f"authorized_keys is owned by uid {ak_stat.st_uid} (StrictModes allows "
                "root, but non-root cannot chmod it); run as root"
            )

    if ak_stat is None and ssh_fd is not None and not dry:
        check_create_capability(ssh_fd, ".ssh")

    # Open/create authorized_keys (write access check) BEFORE mutating anything.
    ak_fd = None
    ak_flags = os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW
    ak_missing = ak_stat is None
    ak_existed = ak_stat is not None
    if ak_stat is not None:
        try:
            ak_fd = os.open("authorized_keys", ak_flags, dir_fd=ssh_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                refuse("authorized_keys is a symlink")
            if exc.errno in (errno.EISDIR, errno.ENOTDIR):
                refuse("authorized_keys is not a regular file")
            refuse(f"cannot open authorized_keys for writing: {exc}")
        ast = os.fstat(ak_fd)
        if not stat.S_ISREG(ast.st_mode):
            refuse("authorized_keys is not a regular file")
        if stat_identity(ast) != stat_identity(ak_stat):
            refuse("authorized_keys changed during recovery; refusing to modify it; re-run")
        ak_stat = ast
    elif not dry:
        if ssh_fd is None:
            refuse("cannot create authorized_keys: .ssh was not opened")
        if euid != 0:
            if sst.st_uid == euid and not (stat.S_IMODE(sst.st_mode) & 0o200):
                refuse(".ssh is not writable by the account; cannot create authorized_keys")
            if sst.st_uid not in (euid, 0):
                refuse(".ssh is not writable (foreign owner); run as root")
        check_create_capability(ssh_fd, ".ssh")
        try:
            ak_fd = os.open(
                "authorized_keys",
                ak_flags | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=ssh_fd
            )
        except FileExistsError:
            refuse("authorized_keys appeared during recovery; refusing to modify it; re-run")
        except OSError as exc:
            refuse(f"cannot create authorized_keys: {exc}")
        ast = os.fstat(ak_fd)
        if not stat.S_ISREG(ast.st_mode):
            refuse("authorized_keys is not a regular file")
        ak_stat = ast

    existing = read_all(ak_fd) if ak_fd is not None else b""

    present = set()
    for ln in existing.decode("utf-8", errors="replace").splitlines():
        kid = parse_authorized_key(ln)
        if kid:
            present.add(kid)

    # Bundle records are normalized to "TYPE BLOB" (comments are deliberately
    # dropped): no caller-supplied comment text can leak into the kit or target
    # authorized_keys.
    missing_ids = []
    for kid in bundle_ids:
        if kid in present or kid in missing_ids:
            continue
        missing_ids.append(kid)
    missing_lines = missing_ids

    # Backup creation happens before any mode/ownership mutation.  Probe .ssh
    # entry creation as root too, then create+write the backup now so ENOSPC,
    # I/O errors or permission failures leave all modes/ownership untouched.
    if missing_lines and ak_existed and ak_fd is not None and not dry:
        check_create_capability(ssh_fd, ".ssh")
        stamp = time.strftime("%Y%m%dT%H%M%S")
        n = 0
        while True:
            name = f"authorized_keys.pre-hermes-recovery.{stamp}" + (f"-{n}" if n else "")
            try:
                bak_fd = os.open(
                    name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600,
                    dir_fd=ssh_fd,
                )
                break
            except FileExistsError:
                n += 1
            except OSError as exc:
                refuse(f"cannot create authorized_keys backup: {exc}")
        try:
            write_all_or_refuse(bak_fd, existing, "cannot write authorized_keys backup")
            os_or_refuse("cannot chmod authorized_keys backup",
                         os.fchmod, bak_fd, 0o600)
            os_or_refuse("cannot fsync authorized_keys backup", os.fsync, bak_fd)
        finally:
            try:
                os.close(bak_fd)
            except OSError:
                pass
        print(f"backing up existing authorized_keys -> {name}")

    # ---- mutations start here (all refusal-capable checks passed) ----------
    if home_owner_repair:
        if dry:
            print(f"[dry-run] chown {home} to uid {uid} (owned by {hst.st_uid})")
        else:
            print(
                f"repairing home dir ownership ({home} owned by uid {hst.st_uid}, "
                f"expected {uid} or 0)"
            )
            os_or_refuse("cannot repair home dir ownership",
                         os.fchown, home_fd, uid, -1)
    if home_mode_repair:
        if dry:
            print(f"[dry-run] chmod go-w {home}")
        else:
            print(f"repairing group/world-writable home dir ({home}): removing go-w")
            os_or_refuse("cannot repair home dir mode", os.fchmod, home_fd,
                         stat.S_IMODE(hst.st_mode) & ~0o022)

    if dry and sst is None:
        print("[dry-run] create .ssh (0700)")
        for kid in bundle_ids:
            print(f"[dry-run] append key: {kid[:48]}...")
        print("[dry-run] chmod 700 .ssh; chmod 600 authorized_keys")
        print(f"keys added: {len(bundle_ids)} (already present: 0)")
        sys.exit(0)

    # sshd reads this file under the target account's credentials. Although
    # StrictModes accepts root ownership, a root-owned 0700 .ssh cannot be
    # traversed by that account. Root must therefore transfer both created and
    # pre-existing root-owned paths to the account before applying strict modes.
    # A non-root run was rejected during preflight for these cases.
    ssh_needs_account_owner = euid == 0 and uid is not None and (
        sst is None or sst.st_uid != uid
    )
    if ssh_needs_account_owner:
        if dry:
            print(f"[dry-run] chown .ssh to uid {uid}")
        else:
            print(f"setting .ssh ownership to uid {uid}")
            os_or_refuse("cannot repair .ssh ownership",
                         os.fchown, ssh_fd, uid, gid)

    if dry:
        print("[dry-run] chmod 700 .ssh")
    else:
        os_or_refuse("cannot repair .ssh mode", os.fchmod, ssh_fd, 0o700)

    ak_needs_account_owner = euid == 0 and uid is not None and ak_fd is not None and (
        ak_stat is None or ak_stat.st_uid != uid
    )
    if ak_needs_account_owner:
        if dry:
            print(f"[dry-run] chown authorized_keys to uid {uid}")
        else:
            print(f"setting authorized_keys ownership to uid {uid}")
            os_or_refuse("cannot repair authorized_keys ownership",
                         os.fchown, ak_fd, uid, gid)

    if missing_lines:
        if dry:
            for kid in missing_ids:
                print(f"[dry-run] append key: {kid[:48]}...")
        else:
            if ak_fd is None:
                refuse("internal error: authorized_keys was not opened during preflight")
            data = b""
            if existing and not existing.endswith(b"\n"):
                data += b"\n"
            data += "".join(kid + "\n" for kid in missing_lines).encode("utf-8")
            write_all_or_refuse(ak_fd, data, "cannot write authorized_keys")
            os_or_refuse("cannot fsync authorized_keys", os.fsync, ak_fd)

    if ak_fd is not None and not dry:
        os_or_refuse("cannot repair authorized_keys mode", os.fchmod, ak_fd, 0o600)
    elif dry:
        print("[dry-run] chmod 600 authorized_keys")

    print(f"keys added: {len(missing_lines)} (already present: {len(bundle_ids) - len(missing_lines)})")
finally:
    try:
        os.close(home_fd)
    except OSError:
        pass
PY

MODE="apply"
[ "$DRY_RUN" -eq 1 ] && MODE="dry-run"
set +e
printf '%s\n' "${KEY_LINES[@]}" | python3 -c "$MUTATE_PY" "$ACCOUNT_HOME" "$MODE" "$ACCOUNT_UID" "$ACCOUNT_GID"
MUTATE_RC=$?
set -e

echo "== permissions after repair =="
stat -c '%a %U:%G %n' "$ACCOUNT_HOME" "$ACCOUNT_HOME/.ssh" "$ACCOUNT_HOME/.ssh/authorized_keys" 2>&1 || true

# ---- local sshd sanity check ----------------------------------------------
if [ "$MUTATE_RC" -eq 0 ] && command -v sshd >/dev/null 2>&1 && [ "$AS_ROOT" -eq 1 ] && [ "$DRY_RUN" -eq 0 ]; then
  echo "== sshd -T (effective) =="
  sshd -T 2>/dev/null | grep -E '^(pubkeyauthentication|authorizedkeysfile|strictmodes)\b' || true
fi
if [ "$MUTATE_RC" -eq 0 ]; then
  echo "done: keys installed for $ACCOUNT; verify from the operator host:"
  echo "  ssh -o IdentitiesOnly=yes -i ~/.ssh/id_ed25519 $ACCOUNT@$(hostname -s 2>/dev/null || hostname) hostname"
fi
exit "$MUTATE_RC"
