# Multi-Project Workflow

## Room Routing

| Room | Matrix ID | Kanban Board | Scope |
|------|-----------|--------------|-------|
| Hermes — Market | `!yKsESflMecOfqmcRMU:matrix.org` | `plebeian` | PlebeianApp/market: PRs, NDK->applesauce, e2e/CI, Franchovy reviews |
| Hermes — TollGate/IoT | `!QGvPkyEWAWJYJULoNL:matrix.org` | `tollgate` | TollGate modules, ESP32, RP2040, balloon, MeshCore, physical-router |
| Hermes — Admin | `!tqDBISJGiLOHClRJMB:matrix.org` | `admin` | Hermes agent mgmt, zai_proxy, gateway, hermes-orchestration, monitoring |
| Main (this room) | `!cqgmiHeQtATPAJwJZg:matrix.org` | — | General/meta: status checks, quick questions |

## Starting a New Topic

1. Navigate to the appropriate room for your topic
2. Start a new thread (reply to create a thread)
3. The manager will check the kanban board for existing CTX cards

## Resuming a Previous Topic

1. In the appropriate room, ask "What's the status of X?"
2. The manager will:
   - Run `hermes kanban --board <area> ls` to find CTX cards
   - Read the relevant CTX card to recover state
   - Confirm: "Picking up where we left off: <summary>. Next: <next step>"

## Closing Out a Topic

1. After work is complete, the manager updates the CTX card with:
   - Last action + timestamp
   - Next steps (numbered)
   - Key decisions
   - File paths
2. The CTX card serves as the durable record for future recovery

## Context Isolation Rules

- Each room/thread is a SEPARATE conversation context
- Context does NOT bleed between rooms
- The manager NEVER assumes it remembers what was happening — always checks the CTX card
- If a message arrives in the wrong room, the manager suggests the correct one
