#!/usr/bin/env bash
# install_opencode_fleet_alias.sh — install the T14/user-shell OpenCode launcher.
#
# Installs ~/.local/bin/opencode-fleet (wrapper around
# ~/.hermes/scripts/opencode_fleet.py) and a managed shell block in
# ~/.bashrc and ~/.zshrc. With --shadow-opencode it also aliases `opencode` to
# `opencode-fleet`, so interactive `opencode` on the operator laptop always
# selects a fresh fleet node instead of touching the local home directory.
set -euo pipefail

SHADOW=0
if [ "${1:-}" = "--shadow-opencode" ]; then SHADOW=1; fi
HOME_DIR="${HOME:?HOME is not set}"
BIN_DIR="$HOME_DIR/.local/bin"
SCRIPTS_DIR="$HOME_DIR/.hermes/scripts"
LAUNCHER="$SCRIPTS_DIR/opencode_fleet.py"
mkdir -p "$BIN_DIR"

cat > "$BIN_DIR/opencode-fleet" <<EOF
#!/usr/bin/env bash
exec /usr/bin/python3 "$LAUNCHER" "\$@"
EOF
chmod 0755 "$BIN_DIR/opencode-fleet"

BLOCK=$(cat <<EOF
# >>> hermes opencode-fleet >>>
opencode-fleet() { "$BIN_DIR/opencode-fleet" "\$@"; }
alias ocf='opencode-fleet'
EOF
)
if [ "$SHADOW" = "1" ]; then
  BLOCK="${BLOCK}"$'\n'"alias opencode='opencode-fleet'"
fi
BLOCK="${BLOCK}"$'\n'"# <<< hermes opencode-fleet <<<"

apply_block() {
  local rc="$1"
  [ -e "$rc" ] || : > "$rc"
  /usr/bin/python3 - "$rc" "$BLOCK" <<'PY'
import sys
from pathlib import Path
path = Path(sys.argv[1])
block = sys.argv[2]
text = path.read_text(encoding="utf-8") if path.exists() else ""
start = "# >>> hermes opencode-fleet >>>"
end = "# <<< hermes opencode-fleet <<<"
if start in text and end in text:
    before, rest = text.split(start, 1)
    _, after = rest.split(end, 1)
    new = before + block + after
else:
    sep = "" if (not text or text.endswith("\n")) else "\n"
    new = text + sep + "\n" + block + "\n"
path.write_text(new, encoding="utf-8")
PY
}

apply_block "$HOME_DIR/.bashrc"
apply_block "$HOME_DIR/.zshrc"
echo "installed $BIN_DIR/opencode-fleet (shadow_opencode=$SHADOW)"
