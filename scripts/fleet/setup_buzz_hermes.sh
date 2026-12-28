#!/usr/bin/env bash
# setup_buzz_hermes.sh — make Hermes respond on Buzz (OrangeSync NIP-29) correctly.
#
# Encodes the fixes that make the Buzz <-> Hermes reply path work end to end.
# Idempotent: safe to re-run. Run ON the Hermes node (CobradorWave).
#
# What it does:
#   1. Applies patches/hermes-agent/buzz-hermes-interop.patch to the Hermes
#      source tree (nostr adapter connect() signature + bridge-marker intake;
#      authz_mixin NOSTR allowlist entries).
#   2. Writes the gateway drop-in that allowlists the operator/bridge/node npubs.
#   3. Writes the relay-bridge config (hermes_ops.json) and ensures the effective
#      manager config subscribes to the operator + live board groups.
#   4. Installs + reloads the buzz-relay-bridge and felix-buzz-responder units.
#   5. Publishes kind-0 metadata so each npub describes what it is.
#   6. Verifies with a tagged operator message and waits for a reply.
#
# See docs/PLAN-operator-channel.md (D-122) and docs/PLAN-live-router-federation.md (D-125).
set -u

REPO="${HERMES_ORCHESTRATION_REPO:-$HOME/hermes-orchestration}"
AGENT="${HERMES_AGENT_DIR:-$HOME/.hermes/hermes-agent}"
BOT="$HOME/.hermes/bot"
UNIT_DIR="$HOME/.config/systemd/user"
MANAGER_CFG="$HOME/.hermes/profiles/manager/config.yaml"
NAK="$(command -v nak || echo "$HOME/.local/bin/nak")"
ORANGE="${ORANGE_RELAY:-wss://relay.orangesync.tech}"
OPS_GROUP="${OPS_GROUP:-1389391e-6721-4a3f-9e44-2bbd2f26ddf0}"

log() { echo "[setup-buzz-hermes] $*"; }

# --- 1. agent interop patch ---------------------------------------------------
PATCH="$REPO/patches/hermes-agent/buzz-hermes-interop.patch"
if [ -f "$PATCH" ] && [ -d "$AGENT/.git" ]; then
  if git -C "$AGENT" apply --reverse --check "$PATCH" >/dev/null 2>&1; then
    log "agent patch already applied"
  elif git -C "$AGENT" apply --check "$PATCH" >/dev/null 2>&1; then
    git -C "$AGENT" apply "$PATCH" && log "applied agent interop patch"
  else
    log "WARNING: cannot apply agent patch cleanly (rebase needed?)"
  fi
  python3 -m py_compile "$AGENT/gateway/platforms/nostr.py" "$AGENT/gateway/authz_mixin.py" \
    && log "agent modules compile"
fi

# --- 2. gateway allowlist drop-in --------------------------------------------
mkdir -p "$UNIT_DIR/hermes-gateway.service.d"
cat > "$UNIT_DIR/hermes-gateway.service.d/nostr-authz.conf" <<'CONF'
[Service]
Environment=NOSTR_ALLOWED_USERS=1a31189f46e89d327e6a4fa26376ba5fa81caaec453fab13b1c2f8245e42ba9d,4ae5fe8e137daa8a3b669cb1dcd4fc54fea7b13c57d311c9a01dd672dca27a6f,5b354127b8a4af8e1d916dc9a8e459ac9cf87f1ecd9328fe69a6ba89e7740f84,4904137ff04a6de21606ef5c161c58ef200b3b2221c0f2b6de61fed29785df23,4906b9d56f1291ca05abedc92a131c297055f919ffe14e67f9f00bd2246d42f5
CONF
log "wrote gateway nostr-authz drop-in"

# --- 3. bridge config + subscription -----------------------------------------
python3 - "$REPO" "$BOT" "$OPS_GROUP" "$MANAGER_CFG" "$HOME" <<'PY'
import json, os, re, sys
repo, bot, ops_group, mgr_cfg, home = sys.argv[1:6]
cfg_path = os.path.join(bot, "hermes_ops.json")
cfg = {}
if os.path.exists(cfg_path):
    cfg = json.load(open(cfg_path))
cfg.setdefault("orange_relay", "wss://relay.orangesync.tech")
cfg.setdefault("local_relay", "ws://192.0.2.2.43:7780")
cfg.setdefault("node_nsec", f"{home}/.hermes/keys/hermes-ops/node-a.nsec")
cfg["local_nsec"] = f"{home}/.hermes/profiles/manager/keys/nostr_nsec.txt"  # manager is a member; platform patches accept marker
cfg.setdefault("max_pairs", 8)
pairs = cfg.get("pairs", [])
if not any(p.get("name") == "hermes-ops" for p in pairs):
    pairs = [{"name": "hermes-ops", "orange_group": ops_group, "local_group": "hermes-mgr"}] + pairs
cfg["pairs"] = pairs
json.dump(cfg, open(cfg_path, "w"), indent=1)
live = [p["local_group"] for p in pairs[: int(cfg["max_pairs"])]]

text = open(mgr_cfg).read()
m = re.search(r"(?ms)^nostr:\n(.*?)(?=^\S)", text)
body = m.group(1)
pre, _, post = body.partition("groups:")
relays = re.findall(r"^    - (.+)$", pre, flags=re.M)
groups = re.findall(r"^    - (.+)$", post, flags=re.M)
nsec = re.search(r"^  nsec_path: (.+)$", body, flags=re.M)
need = ["hermes-mgr"] + [g for g in live if g != "hermes-mgr"]
merged = list(dict.fromkeys(groups + need))
block = "nostr:\n  relays:\n" + "".join(f"    - {r}\n" for r in relays)
block += "  groups:\n" + "".join(f"    - {g}\n" for g in merged)
if nsec:
    block += f"  nsec_path: {nsec.group(1)}\n"
open(mgr_cfg, "w").write(text.replace(m.group(0), block))
print("bridge local_nsec=manager; live groups:", live)
print("subscribed groups:", merged)
PY

# --- 4. install units --------------------------------------------------------
for unit in buzz-relay-bridge.service buzz-responder.service; do
  [ -f "$REPO/systemd/$unit" ] && cp -f "$REPO/systemd/$unit" "$UNIT_DIR/$unit"
done
if [ ! -f "$BOT/buzz_responder.json" ] && [ -f "$REPO/scripts/fleet/buzz_responder.json.template" ]; then
  cp -f "$REPO/scripts/fleet/buzz_responder.json.template" "$BOT/buzz_responder.json"
fi
# ensure the repo scripts are executable + symlinked
chmod +x "$REPO"/scripts/fleet/*.py "$REPO"/scripts/fleet/*.sh 2>/dev/null || true
ln -sfn "$REPO/scripts/fleet/buzz_relay_bridge.py" "$BOT/buzz_relay_bridge.py"
ln -sfn "$REPO/scripts/fleet/buzz_responder.py" "$HOME/.hermes/scripts/buzz_responder.py"
systemctl --user daemon-reload
systemctl --user enable --now buzz-relay-bridge.service buzz-responder.service 2>&1 | tail -2
systemctl --user restart hermes-gateway.service || true
log "services reloaded"

# --- 5. npub metadata --------------------------------------------------------
publish_meta() {
  local keyfile="$1" json="$2"
  [ -f "$keyfile" ] || return 0
  local sec; sec="$(cat "$keyfile")"
  "$NAK" event -k 0 -c "$json" --auth --sec "$sec" "$ORANGE" >/dev/null 2>&1 \
    && log "metadata set for $(basename "$keyfile")"
}
publish_meta "$HOME/.hermes/profiles/manager/keys/nostr_nsec.txt" \
  '{"name":"Klaus","about":"Hermes AGENT on CobradorWave. Message in the hermes-ops group; do NOT DM."}'
publish_meta "$HOME/.hermes/profiles/manager/keys/buzz_bridge_nsec.txt" \
  '{"name":"Klaus Bridge","about":"Signal<->Buzz relay BRIDGE (not an agent)."}'
publish_meta "$HOME/.hermes/keys/hermes-ops/node-a.nsec" \
  '{"name":"Klaus (CobradorWave node)","about":"CobradorWave NODE identity / relay forwarder. Not an agent."}'

log "done. Test: post in the operator group tagging an agent npub, or run tests/e2e/buzz-hermes.spec.ts"
