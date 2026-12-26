#!/usr/bin/env bash
# cred_gate.sh — fail-closed gate that blocks RETIRED / ROTATED credential literals
# from entering a commit, a push, a published tree, or a working tree.
#
# WHY (CRED-H3 / hardening item H7): the fleet class scanners
# (~/.git-hooks/secret-patterns.txt, .secret-patterns.txt) match *shapes* of
# secret (nsec1…, sk-…, 64-hex) but not the literal VALUES that are already known
# leaked and rotated. A retired vault password, the published nsecs (bech32 + hex)
# and the published API keys can therefore be re-committed and re-published with
# no scanner firing. This gate matches exact literals only => no false positives.
#
# NEEDLE TABLE (do not edit by hand):
#   ~/.git-hooks/cred-needles.txt   ("id<TAB>literal", mode 600)
#   source of truth: ~/secrets/cred-scan-rules.json  (CRED-H2/H6 maintain it)
#   refresh:         python3 ~/.git-hooks/build-cred-needles.py
# The table is deliberately read at RUN time instead of the JSON, so this gate
# keeps working if the JSON is rotated, moved, or temporarily absent. If the
# table is missing/short/sha-mismatched the gate FAILS CLOSED (exit 2).
#
# EXEMPTION POLICY (t_9388d148, 2026-09-19; repo dimension + added-line symmetry
# added 2026-09-23, t_3f2c9f1d):
#   ~/.git-hooks/cred-exempt.txt
#       "<repo-glob> TAB <rule-id> TAB <path-glob> TAB <owner-card> TAB <why>"
# Some files exist to CARRY a retired literal: a purge script that must sign the
# delete requests for the fixture keys it is cleaning up, a test-fixture table, a
# spec's refund key. Such a file can never become clean, so a tip-tree scan
# (`git push`, the nightly scan, the ngit publish guard) blocks every later,
# unrelated push on that branch. The exemption table is the *narrow* answer:
#   * it exempts ONE rule id in ONE path IN ONE REPO — never a path, never a rule,
#     never a repo fleet-wide (a row's first field is a repo selector; `*` is the
#     explicit, written-out opt-in to the old fleet-global behaviour);
#   * it NEVER protects an ADDED line, in ANY mode: a commit/push that introduces
#     the literal is refused even inside an exempt path — at commit time
#     (--staged) as well as at push time (--range);
#   * it is visible: suppressed hits are counted and reported, and `--no-exempt`
#     (or CRED_GATE_NO_EXEMPT=1) re-audits the same artifact with the policy off.
# Removing the entry, not the file, is how a policy is withdrawn.
# A 4-field row (no repo selector) is the LEGACY form: it still loads, but as
# fleet-global, and it is WARNED about on every run so the migration is visible.
#
# REPO SELECTOR — matched against every identity key of the repository the scan is
# running in: "owner/name" for each configured remote that has a host, the
# unqualified "name" of the same, and the top-level directory basename. So
# `market` covers every owner/remote spelling of a repo named market, and
# `PlebeianApp/market` is how you scope to one owner. `*` = any repo (fleet-wide).
#
# USAGE
#   cred_gate.sh --staged                staged blobs + staged ADDED lines (pre-commit)
#   cred_gate.sh --range A..B            added lines in a range    (pre-push)
#   cred_gate.sh --tree REF              whole tree at REF         (pre-push, publish)
#   cred_gate.sh --path DIR              files on disk             (nightly scan)
#   cred_gate.sh --text FILE             one file's bytes          (publish script)
#   options: --repo DIR   run git in DIR (default cwd)
#            --quiet      no "clean" line on success
#            --report     advisory: report hits but exit 0
#            --no-exempt  ignore cred-exempt.txt (audit the raw gate)
#            --exempt-file FILE   override the exemption table path
#
# NOTE --staged is TWO passes over one staged set: every staged blob (the
# pre-existing content, where the policy applies) and the ADDED lines of the
# staged diff (where it does not). The added-line pass is what makes commit time
# and push time agree; without it a literal added inside an exempt path passed
# pre-commit and was refused only at pre-push (t_3f2c9f1d finding 2).
#
# EXIT  0 clean · 1 literal found · 2 gate unusable (fail closed)
# This script NEVER prints a matched literal; findings carry the rule id, the
# literal length and a sha256/12 fingerprint instead.
set -uo pipefail

SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
NEEDLE_FILE="${CRED_GATE_NEEDLES:-$SELF_DIR/cred-needles.txt}"
EXEMPT_FILE="${CRED_GATE_EXEMPT:-$SELF_DIR/cred-exempt.txt}"
MAX_HITS="${CRED_GATE_MAX_HITS:-40}"

MODE=""; ARG=""; REPO="$PWD"; QUIET=0; REPORT=0; NO_EXEMPT="${CRED_GATE_NO_EXEMPT:-0}"
EXCL_ARGS=()
# Files that legitimately CONTAIN the needle set must never be reported as leaks.
EXCL_ARGS+=("--exclude=cred-needles.txt" "--exclude=cred-scan-rules.json" "--exclude=cred-needles-extra.txt" "--exclude=cred-exempt.txt")
while [ $# -gt 0 ]; do
    case "$1" in
        --staged) MODE="staged" ;;
        --range)  MODE="range"; ARG="${2:-}"; shift ;;
        --tree)   MODE="tree";  ARG="${2:-}"; shift ;;
        --path)   MODE="path";  ARG="${2:-}"; shift ;;
        --text)   MODE="text";  ARG="${2:-}"; shift ;;
        --repo)   REPO="${2:-}"; shift ;;
        --exclude) EXCL_ARGS+=("--exclude=${2:-}"); shift ;;
        --exempt-file) EXEMPT_FILE="${2:-}"; shift ;;
        --no-exempt) NO_EXEMPT=1 ;;
        --quiet)  QUIET=1 ;;
        --report) REPORT=1 ;;
        -h|--help) sed -n '2,67p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "cred_gate.sh: unknown argument: $1" >&2; exit 2 ;;
    esac
    shift
done
# space-separated extra excludes, e.g. CRED_GATE_EXCLUDES="*.log evidence/"
if [ -n "${CRED_GATE_EXCLUDES:-}" ]; then
    for _p in $CRED_GATE_EXCLUDES; do EXCL_ARGS+=("--exclude=$_p"); done
fi

need_arg() { [ -n "$ARG" ] || { echo "cred_gate.sh: $MODE requires an argument" >&2; exit 2; }; }
case "$MODE" in
    "")       echo "cred_gate.sh: need one of --staged|--range|--tree|--path|--text" >&2; exit 2 ;;
    range|tree|path|text) need_arg ;;
esac

fail_closed() {
    {
        echo "CRED-GATE FAIL-CLOSED: $*"
        echo "  The retired-credential gate could not run, so this operation is refused."
        echo "  Repair : python3 $SELF_DIR/build-cred-needles.py --install   (a bare run only writes a candidate)"
        echo "  Table  : $NEEDLE_FILE"
        echo "  Override for a deliberate, audited exception: git <cmd> --no-verify"
    } >&2
    exit 2
}
info() { [ "$QUIET" = 1 ] || echo "$*"; }
warn() { echo "cred-gate: WARNING: $*" >&2; }

# ------------------------------------------------------------- repo identity
# A repo-scoped exemption row names the repository by any of its identity keys:
#   owner/name  — for every configured remote that has a host
#   name        — the same, unqualified (so an owner rename cannot silently
#                 disable a policy, and fork/upstream remote sets all match)
#   <basename>  — the top-level directory of the checkout being scanned
# Matching is a glob with the same semantics as the path glob ('*' inside one
# segment, '?' one char). `*` is NOT passed through this function: it is handled
# by the caller as the explicit fleet-wide opt-in.
repo_keys() {   # $1 = directory to ask git about
    local d="${1:-.}" u h top
    {
        git -C "$d" config --get-regexp '^remote\..*\.(url|pushurl)$' 2>/dev/null | awk '{print $2}'
    } | while IFS= read -r u; do
        u="${u%%\?*}"
        u="${u%/}"; u="${u%.git}"
        [ -n "$u" ] || continue
        case "$u" in
            *://*|*@*)
                case "$u" in
                    *://*) h="${u#*://}"; u="${h#*/}" ;;
                    *)     h="${u#*@}";  u="${h#*:}" ;;
                esac
                u="${u#/}"; u="${u%/}"
                [ -n "$u" ] || continue
                printf '%s\n' "$u"
                printf '%s\n' "${u##*/}"
                ;;
            *) printf '%s\n' "${u##*/}" ;;    # a bare path (local remote) -> name only
        esac
    done
    top="$(git -C "$d" rev-parse --show-toplevel 2>/dev/null || true)"
    [ -n "$top" ] && printf '%s\n' "${top##*/}"
    return 0
}
REPO_KEYS="$(repo_keys "$REPO" | awk 'NF' | sort -u)"
[ -n "$REPO_KEYS" ] || REPO_KEYS="-"

# --------------------------------------------------------------- needle table
[ -r "$NEEDLE_FILE" ] || fail_closed "needle table missing or unreadable: $NEEDLE_FILE"

EXPECTED_COUNT="$(sed -n 's/^# count=\([0-9][0-9]*\).*/\1/p' "$NEEDLE_FILE" | head -1)"
EXPECTED_SHA="$(sed -n 's/^# sha256=\([0-9a-f][0-9a-f]*\).*/\1/p' "$NEEDLE_FILE" | head -1)"
[ -n "$EXPECTED_COUNT" ] || fail_closed "needle table has no '# count=' header (truncated or hand-edited?)"

DATA="$(grep -v '^[[:space:]]*#' "$NEEDLE_FILE" | grep . || true)"
ACTUAL_COUNT="$(printf '%s\n' "$DATA" | grep -c . || true)"
[ "$ACTUAL_COUNT" = "$EXPECTED_COUNT" ] || \
    fail_closed "needle table integrity: header count=$EXPECTED_COUNT but $ACTUAL_COUNT data lines"
[ "$ACTUAL_COUNT" -gt 0 ] || fail_closed "needle table has zero literals"

if [ -n "$EXPECTED_SHA" ]; then
    ACTUAL_SHA="$(printf '%s\n' "$DATA" | LC_ALL=C sort | sha256sum | cut -d' ' -f1)"
    [ "$ACTUAL_SHA" = "$EXPECTED_SHA" ] || \
        fail_closed "needle table integrity: sha256 mismatch (modified or corrupted)"
fi
printf '%s\n' "$DATA" | awk -F'\t' 'NF<2 || $1=="" || $2=="" {print; exit}' | grep -q . && \
    fail_closed "needle table has a malformed line (expected id<TAB>literal)"

# literal-only view for fast presence tests (mode 600, removed on exit)
LIT_FILE="$(mktemp "${TMPDIR:-/tmp}/cred-gate-needles.XXXXXX")" || fail_closed "mktemp failed"
chmod 600 "$LIT_FILE"
printf '%s\n' "$DATA" | awk -F'\t' '{print $2}' > "$LIT_FILE"
SCOPED="$(mktemp "${TMPDIR:-/tmp}/cred-gate-scoped.XXXXXX")" || fail_closed "mktemp failed"
trap 'rm -f "$LIT_FILE" "$SCOPED"' EXIT
FINDINGS="$(mktemp "${TMPDIR:-/tmp}/cred-gate-findings.XXXXXX")" || fail_closed "mktemp failed"
trap 'rm -f "$LIT_FILE" "$SCOPED" "$FINDINGS"' EXIT

# ------------------------------------------------------- exemption policy table
# EXEMPT_RE: "<rule-id> TAB <path regex> TAB <owner-card>".  A glob that would
# match every path is refused, because that is a fleet-wide policy change and
# must not arrive by accident in this file. Absent/unreadable table = no
# exemptions (the safe direction: nothing is silently permitted).
#
# REPO DIMENSION (t_3f2c9f1d finding 1). A row's first field is a repo selector,
# matched against every identity key of the repo being scanned (see repo_keys).
# A row that does not apply to THIS repo is skipped — that is the whole point:
# an exemption written for one repo's carrier file must not exempt the same path
# name in another repo. Rows skipped this way are counted and reported, so a typo
# in a repo name cannot silently disable a policy (it can only make the gate
# stricter, and it says so).
#
# ADDED-LINE SYMMETRY (t_3f2c9f1d finding 2). The scoped stream carries a 4th
# field, the added flag: 1 = the line is INTRODUCED by this commit/diff. The
# policy never protects an added line in any mode, so the cheapest refusal point
# (commit time) enforces exactly what pre-push enforces.
EXEMPT_RE=""
EXEMPT_N=0
EXEMPT_APPLIED=0
if [ "$MODE" = "range" ]; then
    # An added line that carries a retired literal is refused even inside an
    # exempt path: the policy protects pre-existing carriers, never new content.
    info "cred-gate: --range mode — exemption policy deliberately not consulted"
elif [ "$NO_EXEMPT" = 1 ]; then
    info "cred-gate: exemption policy DISABLED for this run (--no-exempt)"
elif [ -s "$EXEMPT_FILE" ]; then
    EXEMPT_RE="$(mktemp "${TMPDIR:-/tmp}/cred-gate-exempt.XXXXXX")" || fail_closed "mktemp failed"
    chmod 600 "$EXEMPT_RE"
    trap 'rm -f "$LIT_FILE" "$SCOPED" "$FINDINGS" "$EXEMPT_RE"' EXIT
    EXEMPT_KEYS_FILE="$(mktemp "${TMPDIR:-/tmp}/cred-gate-repokeys.XXXXXX")" || fail_closed "mktemp failed"
    chmod 600 "$EXEMPT_KEYS_FILE"
    trap 'rm -f "$LIT_FILE" "$SCOPED" "$FINDINGS" "$EXEMPT_RE" "$EXEMPT_KEYS_FILE"' EXIT
    printf '%s\n' "$REPO_KEYS" > "$EXEMPT_KEYS_FILE"
    LOAD_MSG="$(awk -F'\t' -v re="$EXEMPT_RE" -v tbl="$NEEDLE_FILE" -v kf="$EXEMPT_KEYS_FILE" '
        function glob2re(g,   i, c, out) {
            if (g == "" || g == "*" || g == "**" || g == "**/*" || g == "/") return ""
            out = ""
            for (i = 1; i <= length(g); i++) {
                c = substr(g, i, 1)
                if (c == "*") {
                    if (substr(g, i + 1, 1) == "*") {              # ** , **/ 
                        if (substr(g, i + 2, 1) == "/") { out = out "(.*/)?"; i += 2 }
                        else { out = out ".*"; i++ }
                    } else { out = out "[^/]*" }
                } else if (c == "?") { out = out "[^/]" }
                else if (c == "." || c == "^" || c == "$" || c == "+" || c == "(" || c == ")" \
                      || c == "{" || c == "}" || c == "[" || c == "]" || c == "|" || c == "\\") {
                    out = out "\\" c
                } else { out = out c }
            }
            return "^" out "$"
        }
        function repo_ok(r,   i) {
            for (i = 1; i <= nk; i++) if (key[i] ~ r) return 1
            return 0
        }
        BEGIN {
            while ((getline line < tbl) > 0) {
                if (line ~ /^#/) continue
                split(line, f, "\t"); if (f[1] != "") known[f[1]] = 1
            }
            close(tbl)
            nk = 0
            while ((getline k < kf) > 0) { if (k != "") key[++nk] = k }
            close(kf)
        }
        /^[[:space:]]*#/ { next }
        /^[[:space:]]*$/ { next }
        {
            if (NF < 4) { printf "cred-gate: WARNING: cred-exempt line %d needs at least 4 tab-separated fields (repo-glob, id, path-glob, owner-card, why) — ignored\n", NR > "/dev/stderr"; next }
            if (known[$2]) {                     # <repo-glob> id path owner why
                rep = $1; id = $2; g = $3; own = $4
            } else if (known[$1]) {              # legacy: id path owner why (fleet-global)
                rep = "*"; id = $1; g = $2; own = $3; legacy++
            } else {
                printf "cred-gate: WARNING: cred-exempt line %d names rule id %s which is not in the needle table — inert\n", NR, $1 > "/dev/stderr"; next
            }
            r = glob2re(g)
            if (r == "") { printf "cred-gate: WARNING: cred-exempt line %d has an empty or match-everything path glob — refused\n", NR > "/dev/stderr"; next }
            if (rep != "*") {
                rr = glob2re(rep)
                if (rr == "") { printf "cred-gate: WARNING: cred-exempt line %d has an empty or match-everything repo selector — refused (write \"*\" explicitly for fleet-wide)\n", NR > "/dev/stderr"; next }
                if (!repo_ok(rr)) { skipped++; next }
            }
            printf "%s\t%s\t%s\n", id, r, own > re
            loaded++
        }
        END {
            if (legacy > 0) printf "cred-gate: WARNING: %d cred-exempt row(s) use the LEGACY 4-field form and load as FLEET-GLOBAL — add a repo selector as the first field\n", legacy > "/dev/stderr"
            printf "cred-gate: exemption policy: %d scoped exemption(s) loaded from %s, %d row(s) not applicable to this repo\n", loaded, FILENAME, skipped
        }
    ' "$EXEMPT_FILE")"
    EXEMPT_N="$(grep -c . "$EXEMPT_RE" || true)"
    [ -n "$LOAD_MSG" ] && info "$LOAD_MSG"
fi

HITS=0
declare -A SEEN=()

emit() {   # $1=id  $2=scope-label  $3=path  $4=added(0|1)
    local id="$1" label="$2" path="$3" added="${4:-0}"
    if is_exempt "$id" "$path" "$added"; then
        EXEMPT_APPLIED=$((EXEMPT_APPLIED + 1))
        [ "$QUIET" = 1 ] && return 0
        printf 'cred-gate: exempt: id=%s path=%s (pre-existing carrier, cred-exempt.txt policy)\n' "$id" "$path"
        return 0
    fi
    HITS=1
    if [ -z "${SEEN[$id]:-}" ]; then
        SEEN[$id]=1
        local l s
        l="$(awk -F'\t' -v i="$id" '$1==i {print length($2); exit}' "$NEEDLE_FILE")"
        s="$(awk -F'\t' -v i="$id" '$1==i {print $2; exit}' "$NEEDLE_FILE" | sha256sum 2>/dev/null | cut -c1-12)"
        # t_65604182: an unusable digest must never be reported as `sha256/12=`
        # with nothing after it — the same silent-degradation class the class scan
        # had (no `sha256sum` => empty fingerprint). Say so instead. The literal is
        # still REFUSED (rc=1) either way; only the fingerprint is missing.
        case "$s" in
            [0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]) ;;
            *) s="unavailable"
               printf 'CRED-GATE: NOTE: sha256sum is unavailable or failed — the fingerprint for id=%s cannot be computed\n' "$id" ;;
        esac
        if [ "$added" = 1 ]; then
            printf 'CRED-GATE: retired credential literal ADDED — id=%s len=%s sha256/12=%s\n' "$id" "$l" "$s"
        else
            printf 'CRED-GATE: retired credential literal present — id=%s len=%s sha256/12=%s\n' "$id" "$l" "$s"
        fi
    fi
    if [ -n "$path" ]; then printf '           %s: %s\n' "$label" "$path"
    else                      printf '           %s\n' "$label"
    fi
}

# is_exempt ID PATH [ADDED] -> 0 when cred-exempt.txt pairs this rule id with this
# path IN THIS REPO. An ADDED line is never exempt, in any mode: the policy
# protects pre-existing carriers, never newly introduced content.
is_exempt() {
    [ "${3:-0}" = 1 ] && return 1
    [ -z "$EXEMPT_RE" ] && return 1
    [ -n "${2:-}" ] || return 1
    awk -F'\t' -v id="$1" -v p="$2" '$1==id && p ~ $2 { f=1 } END { exit(f ? 0 : 1) }' "$EXEMPT_RE"
}

# scan a "<label>\t<path>\t<added>\t<line>" stream against the needle table
scan_scoped() {
    [ -s "$SCOPED" ] || return 0
    awk -F'\t' '
        NR==FNR { if ($1 !~ /^#/ && NF>=2) id[$2]=$1; next }
        { for (l in id) if (index($0, l) > 0) { print id[l] "\t" $1 "\t" $2 "\t" $3; break } }
    ' "$NEEDLE_FILE" "$SCOPED" | sort -u | head -"$MAX_HITS" > "$FINDINGS"
    # read via redirection so emit() runs in THIS shell (HITS/SEEN persist)
    while IFS=$'\t' read -r rid label path added; do
        [ -n "$rid" ] && emit "$rid" "$label" "$path" "${added:-0}"
    done < "$FINDINGS"
}

# wrap a file's lines as "<label>\t<path>\t<added>\t<line>" (grep -F first => cheap)
scope_file() {  # $1=file  $2=label  $3=repo-relative path  [$4=added(0|1)]
    [ -f "$1" ] || return 0
    grep -qF -f "$LIT_FILE" "$1" 2>/dev/null || return 0
    local p="${3:-$1}" a="${4:-0}"
    p="${p#./}"
    awk -v lb="$2" -v pp="$p" -v ad="$a" -F'\t' '{print lb "\t" pp "\t" ad "\t" $0}' "$1" >> "$SCOPED"
}

# wrap the ADDED lines of a diff as the same stream, with added=1
scope_added_lines() {  # $1=diff text file  $2=label
    [ -s "$1" ] || return 0
    awk -v lb="$2" '
        /^\+\+\+ /{ f = substr($0, 7); sub(/^b\//, "", f); sub(/\t.*$/, "", f); next }
        /^\+/     { print lb "\t" f "\t1\t" substr($0, 2) }
    ' "$1" >> "$SCOPED"
}

# --------------------------------------------------------------------- modes
cd "$REPO" 2>/dev/null || fail_closed "cannot cd into repo dir: $REPO"

case "$MODE" in
staged)
    STAGED="$(git diff --cached --name-only --diff-filter=ACM 2>/dev/null || true)"
    if [ -z "$STAGED" ]; then info "cred-gate: clean (nothing staged, $ACTUAL_COUNT literals)"; exit 0; fi
    BLOB="$(mktemp "${TMPDIR:-/tmp}/cred-gate-blob.XXXXXX")"
    while IFS= read -r f; do
        [ -n "$f" ] || continue
        git cat-file blob ":$f" > "$BLOB" 2>/dev/null || continue
        scope_file "$BLOB" "staged blob" "$f" 0
    done <<< "$STAGED"
    rm -f "$BLOB"
    # PASS 2 — the ADDED lines of the staged diff, where the policy does NOT apply.
    # This is the commit-time half of the symmetry finding: without it a literal
    # added inside an exempt path passed pre-commit and was refused only at
    # pre-push, so the cheapest refusal point was waived (t_3f2c9f1d finding 2).
    DIFF0="$(mktemp "${TMPDIR:-/tmp}/cred-gate-diff.XXXXXX")"
    git diff --cached -U0 --no-color --diff-filter=ACM -- > "$DIFF0" 2>/dev/null || true
    scope_added_lines "$DIFF0" "staged ADDED line"
    rm -f "$DIFF0"
    ;;
range)
    # NOTE: exemptions are deliberately NOT consulted here — an added line that
    # carries a retired literal is refused even inside an exempt path.
    if [ -z "$(git rev-list "$ARG" 2>/dev/null)" ]; then
        info "cred-gate: clean (empty range $ARG, $ACTUAL_COUNT literals)"; exit 0
    fi
    git log -p --no-color "$ARG" 2>/dev/null \
        | awk '/^\+\+\+ /{f=substr($0,7); sub(/^b\//,"",f)} /^\+/ {print "added line in " f "\t" f "\t1\t" substr($0,2)}' \
        | grep -F -f "$LIT_FILE" >> "$SCOPED" 2>/dev/null
    ;;
tree)
    [ -n "$ARG" ] || fail_closed "--tree needs a ref"
    git cat-file -e "${ARG}^{commit}" 2>/dev/null || fail_closed "--tree ref is not a commit: $ARG"
    # NOTE: `git grep -l <rev>` prefixes every path with "<rev>:" — strip it
    # exactly (a blind s/^.*:// would mangle paths that contain a colon).
    while IFS= read -r line; do
        [ -n "$line" ] || continue
        case "$line" in
            "$ARG":*) f="${line#"$ARG":}" ;;
            *)        f="$line" ;;
        esac
        [ -n "$f" ] || continue
        T="$(mktemp "${TMPDIR:-/tmp}/cred-gate-tree.XXXXXX")"
        git show "$ARG:$f" > "$T" 2>/dev/null && scope_file "$T" "committed file at $ARG" "$f"
        rm -f "$T"
    done < <(git grep -l -F -f "$LIT_FILE" "$ARG" -- 2>/dev/null || true)
    ;;
path)
    [ -d "$ARG" ] || fail_closed "not a directory: $ARG"
    while IFS= read -r f; do
        [ -n "$f" ] || continue
        scope_file "$f" "file on disk" "$f"
    done < <(grep -rlF -I -f "$LIT_FILE" \
                 --exclude-dir=.git --exclude-dir=node_modules --exclude-dir=.venv \
                 --exclude-dir=target --exclude-dir=__pycache__ --exclude-dir=.cache \
                 --exclude-dir=.platformio --exclude-dir=dist --exclude-dir=build \
                 "${EXCL_ARGS[@]}" \
                 -- "$ARG" 2>/dev/null || true)
    ;;
text)
    [ -f "$ARG" ] || fail_closed "not a file: $ARG"
    scope_file "$ARG" "text blob" "$ARG"
    ;;
esac

scan_scoped

if [ "$EXEMPT_APPLIED" -gt 0 ]; then
    if [ "$QUIET" = 1 ]; then
        # stay quiet on stdout, but never suppress the fact that a policy applied
        echo "cred-gate: $EXEMPT_APPLIED pre-existing hit(s) suppressed by the cred-exempt path policy ($EXEMPT_FILE); re-audit with --no-exempt" >&2
    else
        echo "cred-gate: $EXEMPT_APPLIED pre-existing hit(s) suppressed by the cred-exempt path policy (re-audit: --no-exempt)"
    fi
fi

if [ "$HITS" -eq 1 ]; then
    echo ""
    echo "CRED-GATE BLOCK: retired credential literal(s) listed above must not enter this artifact."
    echo "  These values are already published and rotated; re-publishing restarts the leak."
    echo "  Fix: replace the value with RETRIEVE_FROM_VAULT (scrub history if it was pushed)."
    echo "  Rule table: $NEEDLE_FILE   source: ~/secrets/cred-scan-rules.json"
    echo "  Policy:     $EXEMPT_FILE (one repo x one rule id x one path; never ADDED lines)"
    if [ "$REPORT" = 1 ]; then echo "  (advisory mode: exiting 0)"; exit 0; fi
    exit 1
fi

if [ "$EXEMPT_APPLIED" -gt 0 ]; then
    info "cred-gate: clean ($ACTUAL_COUNT literals checked, mode=$MODE; $EXEMPT_APPLIED pre-existing hit(s) policy-exempted)"
else
    info "cred-gate: clean ($ACTUAL_COUNT literals checked, mode=$MODE)"
fi
exit 0
