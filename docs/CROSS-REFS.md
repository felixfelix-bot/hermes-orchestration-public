# CROSS-REFS — dependencies & shared state

> How this system relates to its neighbors. Read before touching shared resources.

## Depends on `~/openrouter-automation`
Reuses (do NOT rebuild here):
| Asset | Where | Used for |
|---|---|---|
| Cashu wallet | role `03-cashu-wallet`, `src/ora/cashu` | funding JMP numbers (Cashu→Boltz→on-chain) |
| Nostr identity + notify | role `02-nostr-identity`, `src/ora/nostr`, `scripts/send-notification.sh` (`nak gift-wrap`) | Nostr-DM fallback escalation; publishing identity model |
| z.ai subscription automation | role `08-zai`, `systemd/zai-recharge.*` | the z.ai Max plan watcher |
| KeePass secrets | role `01-keepass`, `~/secrets/openrouter.kdbx` | central secret store (signal-cli, nsec, SHC key, gitworkshop token) |
| Ansible style | whole repo | the `NN-name` pattern we mirror — see `~/tooling-docs/ansible-patterns.md` |

## Depends on `~/tooling-docs`
The central tooling KB, propagated to every profile (skill + MEMORY + AGENTS pointer + symlink).
See [~/tooling-docs/PROPAGATION.md](../../tooling-docs/PROPAGATION.md). `00-bootstrap` symlinks it into each profile.

## Depends on opencode
- Worker harness #1: `opencode run '<plan>'` (non-interactive). Config: `~/.config/opencode/opencode.jsonc`.
- **History DB** `~/.local/share/opencode/opencode.db` (SQLite): `session.directory`, `message`, `part`, token/cost fields. Used by `22-priority-gc` (activity score), `80-synergy-prana` (topics), `70-retrospective` (usage), B3 prompt-mining (5259 prompts). **Treat as valuable history, never a cache.**

## Depends on Pi (`/usr/local/bin/pi`, v0.67.68)
- Worker harness #2 (token-cheap, dynamic languages). Driven via `pi --print`.
- `grill-me` extension (community, `pi install`) used as cross-harness brainstorming partner.

## External services
| Service | Use | Decision / status |
|---|---|---|
| z.ai API (glm-5.2 + web tools: Search-Prime/Web-Reader/Zread) | default LLM + research | `ZAI_API_KEY` in `~/.hermes/.env`; quota monitored by `zai-watch` |
| PPQ gateway (`api.ppq.ai`) | **emergency fallback only** (z.ai down/rate-limited) | opencode provider `ppq` |
| JMP.chat (Cheogram/XMPP) | non-KYC numbers for Signal | funded via Cashu→Boltz |
| signal-cli | Hermes native Signal backend | 🔴 not installed yet |
| gitworkshop.dev + relay.ngit.dev (NIP-34) | git host + Nostr git | auth token needed (KeePass) |
| Sovereign Hybrid Compute | QEMU worker sandbox (#7) | API key needed (KeePass); stubbed |
| PRana (NIP-34 issue directory) | crowdsourced tasks | surfaced by NIP-34 repo issues + complexity tags |

## Data files we own (`~/.hermes/bot/`)
`priorities.yaml` · `zai_state.json` · `usage.csv` · `last_run/<job>.ts` · `npubs.env`.

## Provides — Tollgate / OrangeSync VPS estate (`*.orangesync.tech`)
The live host/service inventory (which host runs what, domains, ports, data
paths, and how to consume each service) lives in
[../docs/INFRASTRUCTURE.md](INFRASTRUCTURE.md) and the skill
`devops/tollgate-infrastructure`. Check it before deploying a new service (avoid
duplication) or choosing a host (**AVX2 needed → vps2; otherwise vps3**).
