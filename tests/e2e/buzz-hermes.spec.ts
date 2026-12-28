import { test, expect } from '@playwright/test'
import { execFileSync } from 'node:child_process'

// E2E for the Buzz <-> Hermes operator channel.
//
// Env (all optional except when noted):
//   RELAY            default wss://relay.orangesync.tech
//   GROUP            operator group id (default hermes-ops)
//   NAK              path to nak (default ~/.local/bin/nak)
//   AGENT_PUBKEYS    comma-separated hex pubkeys that may reply
//   OPERATOR_NSEC    operator secret; when set, the reply round-trip test runs
//
// Run: npx playwright test --config tests/e2e/playwright.config.ts

const RELAY = process.env.RELAY || 'wss://relay.orangesync.tech'
const GROUP = process.env.GROUP || '1389391e-6721-4a3f-9e44-2bbd2f26ddf0'
const NAK = process.env.NAK || `${process.env.HOME}/.local/bin/nak`
const AGENT_PUBKEYS = (
  process.env.AGENT_PUBKEYS ||
  '5b354127b8a4af8e1d916dc9a8e459ac9cf87f1ecd9328fe69a6ba89e7740f84,' +
  '4ae5fe8e137daa8a3b669cb1dcd4fc54fea7b13c57d311c9a01dd672dca27a6f'
).split(',')

function nak(args: string[], input?: string): string {
  return execFileSync(NAK, args, { input, encoding: 'utf8', timeout: 60_000 })
}

test.describe('Buzz <-> Hermes operator channel', () => {
  test('operator group exists on the relay', () => {
    const raw = nak(['req', '-k', '39000', '-l', '200', RELAY])
    expect(raw).toContain(GROUP)
  })

  test('agent identity advertises a display name (kind 0)', () => {
    const filter = JSON.stringify({ kinds: [0], authors: AGENT_PUBKEYS })
    const raw = nak(['req', RELAY], filter + '\n')
    const events = raw
      .split('\n')
      .filter((l) => l.trim().startsWith('{'))
      .map((l) => JSON.parse(l))
    const named = events.some((e) => {
      try {
        return !!JSON.parse(e.content || '{}').name
      } catch {
        return false
      }
    })
    expect(named).toBeTruthy()
  })

  test('operator message tagging the agent gets a reply', () => {
    test.skip(!process.env.OPERATOR_NSEC, 'set OPERATOR_NSEC to run the round-trip')
    const since = Math.floor(Date.now() / 1000) - 2
    const tag = AGENT_PUBKEYS[0]
    nak([
      'event', '-k', '9',
      '-c', `E2E ping ${new Date().toISOString()}`,
      '-t', `h=${GROUP}`, '-t', `p=${tag}`,
      '--auth', '--sec', process.env.OPERATOR_NSEC as string, RELAY,
    ])

    // Poll for a kind-9 reply from an agent pubkey created after `since`.
    const deadline = Date.now() + 90_000
    let reply = ''
    while (Date.now() < deadline && !reply) {
      const filter = JSON.stringify({ kinds: [9], '#h': [GROUP], since, limit: 50 })
      const raw = nak(['req', '--auth', '--sec', process.env.OPERATOR_NSEC as string, RELAY],
        filter + '\n')
      for (const line of raw.split('\n')) {
        if (!line.trim().startsWith('{')) continue
        const ev = JSON.parse(line)
        if (AGENT_PUBKEYS.includes(ev.pubkey) && (ev.content || '').trim()) {
          reply = ev.content
          break
        }
      }
    }
    expect(reply, 'agent reply within 90s').not.toEqual('')
  })
})
