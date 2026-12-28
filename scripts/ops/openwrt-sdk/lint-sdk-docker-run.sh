#!/usr/bin/env bash
# lint-sdk-docker-run.sh — static guard against the openwrt/sdk anonymous-VOLUME leak.
#
# Flags the two source patterns that leaked 8.895 GB on 2026-09-20
# (net4sats-mvp-v2 card t_37878e39, via the rehearsal recipe that became
# skills/devops/openwrt-feed-development/scripts/apk-feed-rehearsal.sh):
#
#   R1  `docker run -d` / `--detach` WITHOUT `--rm`
#       -> the image's declared VOLUME (/builder for openwrt/sdk:*) survives the
#          container and is never reclaimed by `docker rm -f`.
#   R2  `docker rm` WITHOUT `-v` in a file that starts containers detached
#       -> removes the container but not its anonymous volumes.
#
# Continuation lines (trailing backslash) are joined before matching, so a
# multi-line `docker run -d \` is judged as one command. Matches are only taken
# at a command position — prose in backticks/inline code and `#` comments are
# ignored, which keeps documentation and error messages from tripping the lint.
#
# Opt-outs (use only with a written reason):
#   # sdk-volume-lint: ignore        (same line, or the line before)
#   # sdk-volume-lint: ignore-file   (anywhere in the file)
#
# Usage: ./lint-sdk-docker-run.sh FILE [FILE...]     (also works on stdin: -)
# Exit: 0 clean, 1 findings, 2 usage error.
set -uo pipefail

[ $# -gt 0 ] || { sed -n '2,23p' "$0"; exit 2; }

AWK_PROG='
function prevchar(s, i,   j, c) {
  for (j = i - 1; j >= 1; j--) { c = substr(s, j, 1); if (c != " " && c != "\t") return c }
  return ""
}
function cmdpos(c) { return (c == "" || c == ";" || c == "&" || c == "|" || c == "(" || c == "'"'"'") }
function cutseg(seg,   k, c) {
  for (k = 2; k <= length(seg); k++) {
    c = substr(seg, k, 1)
    if (c == ";" || c == "'"'"'" || c == "|" || c == "&" || c == "`") return substr(seg, 1, k - 1)
  }
  return seg
}
function analyze(full, s,   t, pos, m, occ, prev, seg, cmd, hasrun, i, n) {
  t = full; sub(/^[ \t]+/, "", t)
  if (t ~ /^#/) return
  if (full ~ /sdk-volume-lint: *ignore/) return
  pos = 1
  while (1) {
    m = match(substr(full, pos), /docker[ \t]+(container[ \t]+)?(run|rm)/)
    if (m == 0) break
    occ = pos + m - 1
    prev = prevchar(full, occ)
    seg = cutseg(substr(full, occ))
    if (seg ~ /^docker[ \t]+container[ \t]+/) cmd = substr(seg, 18)
    else cmd = substr(seg, 8)
    if (cmdpos(prev)) {
      if (cmd ~ /^run/) {
        hasrun = 1
        if ((seg ~ /--detach/ || seg ~ /[ \t]-d([ \t]|$)/) && seg !~ /--rm/)
          printf "%s:%d: R1 docker run detached without --rm — declared VOLUMEs (openwrt/sdk /builder) leak on every run\n", FILE, s
      } else if (cmd ~ /^rm/) {
        if (seg !~ /--volumes/ && seg !~ /[ \t]-v([ \t]|$)/)
          { rmn++; rmline[rmn] = s; rmtext[rmn] = substr(full, occ) }
      }
    }
    pos = occ + 6
  }
  if (hasrun) sawdetached = 1
}
{
  line = $0; nr = NR
  if (line ~ /\\[ \t]*$/) { sub(/\\[ \t]*$/, " ", line); buf = buf line; if (!start) start = nr; next }
  full = buf line; buf = ""; s = (start ? start : nr); start = 0
  analyze(full, s)
}
END {
  if (buf != "") analyze(buf, (start ? start : 1))
  if (sawdetached) for (i = 1; i <= rmn; i++)
    printf "%s:%d: R2 docker rm without -v in a file that runs containers detached — anonymous volumes survive\n", FILE, rmline[i]
}
'

findings=0
tmp_awk="$(mktemp)"; printf '%s' "$AWK_PROG" > "$tmp_awk"

for f in "$@"; do
  if [ "$f" = "-" ]; then src="$(mktemp)"; cat > "$src"; display="<stdin>"
  else
    [ -f "$f" ] || { printf 'lint: no such file: %s\n' "$f" >&2; exit 2; }
    if [ ! -r "$f" ]; then printf 'lint: unreadable: %s\n' "$f" >&2; exit 2; fi
    src="$f"; display="$f"
  fi

  if grep -q 'sdk-volume-lint: *ignore-file' "$src" 2>/dev/null; then
    printf 'skip  %s (ignore-file marker)\n' "$display"
    [ "$f" = "-" ] && rm -f "$src"
    continue
  fi

  if ! out="$(awk -v FILE="$display" -f "$tmp_awk" "$src")"; then
    printf 'lint: awk failed on %s (lint bug, not a finding)\n' "$display" >&2
    rm -f "$tmp_awk" "$src"
    exit 2
  fi
  [ -n "$out" ] && printf '%s\n' "$out"
  if [ -n "$out" ]; then findings=$((findings + $(printf '%s\n' "$out" | grep -c .))); fi
  [ "$f" = "-" ] && rm -f "$src"
done
rm -f "$tmp_awk"

if [ "$findings" -gt 0 ]; then
  printf '\n%d finding(s). Safe pattern:\n  docker run -d --rm --name <ct> <image> sleep infinity\n  trap '\''docker rm -f -v <ct> >/dev/null 2>&1 || true'\'' EXIT\n  ...then assert: scripts/ops/openwrt-sdk/assert-no-dangling-sdk-volumes.sh\n' "$findings" >&2
  exit 1
fi
printf 'OK: no detached-without---rm / non--v cleanup patterns found\n'
exit 0
