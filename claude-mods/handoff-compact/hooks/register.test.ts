import { expect, mock, test } from 'claude-code/testing'
import { continuePrompt, isHandoffPath, isHeadlessRefusal, localDate } from './register'

// 2026-10-24 12:00 UTC is the 24th in every timezone from UTC-12 to UTC+11.
const NOW = Date.UTC(2026, 9, 24, 12)
const HANDOFF = '/repo/docs/superpowers/handoffs/2026-10-24-x.md'

type World = {
  tokens?: number
  afterTokens?: number // the reading right after a compaction; none = no reading yet (a real compaction)
  skip?: string
  compactFailures?: number
  compactMs?: number // how long the compaction takes
  toolError?: boolean
  submitDrop?: string
  submitFailures?: number
}

// Stands for the engine beneath the plugin and records what the mod asked of it.
const world = (on: any, opts: World = {}) => {
  const seen = { compacts: [] as any[], submitCalls: 0, submits: [] as any[], logs: [] as string[] }
  let failures = opts.compactFailures ?? 0
  let submitFailures = opts.submitFailures ?? 0
  let compacted = false
  const clock = mock.clock(on, { now: NOW })
  on('tool.call', () => (opts.toolError ? { result: {}, isError: true } : { result: {} }))
  on('turn.start', (_: any, e: any) => ({ turnId: e.turnId }))
  on('turn.complete', () => ({ text: '' }))
  on('session.usage', () => ({
    value: {
      startedAt: 0,
      rateLimits: [],
      context: {
        window: 1000000,
        ...((compacted ? opts.afterTokens : (opts.tokens ?? 200000)) === undefined
          ? {}
          : { tokens: compacted ? opts.afterTokens : (opts.tokens ?? 200000) }),
      },
    },
  }))
  on('session.compact', async (_: any, e: any) => {
    if (failures-- > 0) throw new Error('a turn is running')
    seen.compacts.push(e)
    if (opts.compactMs) await clock.sleep(opts.compactMs)
    if (opts.skip) return { skip: opts.skip }
    compacted = true
    return { messages: [{ role: 'user', text: 'summary', toolUses: [] }] }
  })
  on('prompt.submit', (_: any, e: any) => {
    seen.submitCalls++
    if (submitFailures-- > 0) throw new Error('queue is full')
    seen.submits.push(e)
    return opts.submitDrop ? { drop: opts.submitDrop } : { text: e.text }
  })
  on('ui.toast', () => ({ value: undefined }))
  on('ui.log', (_: any, e: any) => {
    seen.logs.push(e.text)
    return { value: undefined }
  })
  return { seen, clock }
}

const end = ($: any, agentId?: string, reason = 'answer') =>
  $.turn.complete({ answer: '', durationMs: 1, isAborted: false, turnId: 't', reason, ...(agentId ? { agentId } : {}) })
const write = ($: any, file_path = HANDOFF, tool = 'Write', extra: object = {}) =>
  $.tool.call({ tool, file_path, content: 'x', ...extra })
const continues = (seen: { submits: any[] }) => seen.submits.filter(e => String(e.text).includes('handoff-compact'))
const prompt = ($: any, kind: string) => $.prompt.submit({ text: 'hi', origin: { kind } } as any)

// ---- what counts as a handoff write ----

test('a handoff write then the end of the turn at high usage: compacts, then sends the continue prompt', async ($, on) => {
  const { seen, clock } = world(on)
  await write($)
  await end($)
  await clock.advance(600)
  expect(seen.compacts.length).toBe(1)
  expect(seen.compacts[0].instructions).toContain(HANDOFF)
  expect(seen.submits.length).toBe(1)
  expect(seen.submits[0].text).toContain(HANDOFF)
  expect(seen.submits[0].text).toContain('следующие шаги')
})

test('Edit of today\'s handoff counts too', async ($, on) => {
  const { seen, clock } = world(on)
  await write($, HANDOFF, 'Edit')
  await end($)
  await clock.advance(600)
  expect(seen.compacts.length).toBe(1)
})

test('MultiEdit of today\'s handoff under ~/handoffs/ counts too', async ($, on) => {
  const { seen, clock } = world(on)
  await write($, '/home/u/handoffs/2026-10-24-auto-handoff-0930.md', 'MultiEdit')
  await end($)
  await clock.advance(600)
  expect(seen.compacts.length).toBe(1)
})

test('an old handoff is ignored', async ($, on) => {
  const { seen, clock } = world(on)
  await write($, '/repo/docs/superpowers/handoffs/2026-10-23-x.md')
  await end($)
  await clock.advance(5000)
  expect(seen.compacts.length).toBe(0)
})

test('a spec about handoffs is ignored, though it carries today\'s date', async ($, on) => {
  const { seen, clock } = world(on)
  await write($, '/repo/docs/superpowers/specs/2026-10-24-handoff-compact-design.md')
  await end($)
  await clock.advance(5000)
  expect(seen.compacts.length).toBe(0)
})

test('a file that is not a handoff is ignored', async ($, on) => {
  const { seen, clock } = world(on)
  await write($, '/repo/docs/plan.md')
  await write($, '/repo/handoffs/2026-10-24-x.txt')
  await $.tool.call({ tool: 'Read', file_path: HANDOFF })
  await end($)
  await clock.advance(5000)
  expect(seen.compacts.length).toBe(0)
})

test('a failed write is not a handoff', async ($, on) => {
  const { seen, clock } = world(on, { toolError: true })
  await write($)
  await end($)
  await clock.advance(5000)
  expect(seen.compacts.length).toBe(0)
})

test('a handoff written by a subagent is ignored', async ($, on) => {
  const { seen, clock } = world(on)
  await write($, HANDOFF, 'Write', { agentId: 'a1' })
  await end($)
  await clock.advance(5000)
  expect(seen.compacts.length).toBe(0)
})

test('the end of a subagent turn neither compacts nor uses up the pending handoff', async ($, on) => {
  const { seen, clock } = world(on)
  await write($)
  await end($, 'a1')
  await clock.advance(5000)
  expect(seen.compacts.length).toBe(0)
  await end($)
  await clock.advance(600)
  expect(seen.compacts.length).toBe(1)
})

test('an interrupted turn does not compact', async ($, on) => {
  const { seen, clock } = world(on)
  await write($)
  await end($, undefined, 'aborted')
  await clock.advance(5000)
  expect(seen.compacts.length).toBe(0)
})

// ---- size gate ----

test('below minTokens (default 100000) nothing happens', async ($, on) => {
  const { seen, clock } = world(on, { tokens: 90000 })
  await write($)
  await end($)
  await clock.advance(5000)
  expect(seen.compacts.length).toBe(0)
  expect(seen.submits.length).toBe(0)
})

test('minTokens comes from userConfig', { options: { minTokens: 50000 } }, async ($, on) => {
  const { seen, clock } = world(on, { tokens: 90000 })
  await write($)
  await end($)
  await clock.advance(600)
  expect(seen.compacts.length).toBe(1)
})

// ---- compaction and continuation are separate ----

test('a skipped compaction sends no continue prompt and is not asked again', async ($, on) => {
  const { seen, clock } = world(on, { skip: 'vetoed' })
  await write($)
  await end($)
  await clock.advance(600)
  await end($)
  await clock.advance(5000)
  expect(seen.compacts.length).toBe(1)
  expect(seen.submits.length).toBe(0)
})

test('autoContinue off: compacts but sends nothing', { options: { autoContinue: false } }, async ($, on) => {
  const { seen, clock } = world(on)
  await write($)
  await end($)
  await clock.advance(600)
  expect(seen.compacts.length).toBe(1)
  expect(seen.submits.length).toBe(0)
})

test('a compaction refused while the turn still runs is retried', async ($, on) => {
  const { seen, clock } = world(on, { compactFailures: 2 })
  await write($)
  await end($)
  await clock.advance(5000)
  expect(seen.compacts.length).toBe(1)
  expect(seen.submits.length).toBe(1)
})

test('it gives up after a bounded number of attempts and the session goes on', async ($, on) => {
  const { seen, clock } = world(on, { compactFailures: 1000 })
  await write($)
  await end($)
  await clock.advance(60000)
  expect(seen.compacts.length).toBe(0)
  expect(seen.submits.length).toBe(0)
})

test('when the continue prompt fails to send, it is retried once and never compacts again', async ($, on) => {
  const { seen, clock } = world(on, { submitFailures: 1000 })
  await write($)
  await end($)
  await clock.advance(60000)
  expect(seen.compacts.length).toBe(1)
  expect(seen.submitCalls).toBe(2)
  await end($) // the handoff is no longer pending
  await clock.advance(5000)
  expect(seen.compacts.length).toBe(1)
})

test('one failed try of the continue prompt, then it goes through', async ($, on) => {
  const { seen, clock } = world(on, { submitFailures: 1 })
  await write($)
  await end($)
  await clock.advance(5000)
  expect(seen.compacts.length).toBe(1)
  expect(seen.submits.length).toBe(1)
})

test('a continue prompt dropped by a hook is logged, not retried', async ($, on) => {
  const { seen, clock } = world(on, { submitDrop: 'blocked by policy' })
  await write($)
  await end($)
  await clock.advance(5000)
  expect(seen.submitCalls).toBe(1)
  expect(seen.logs.some(l => l.includes('dropped') && l.includes('blocked by policy'))).toBe(true)
})

test('the context did not shrink: no continue prompt, logged', async ($, on) => {
  const { seen, clock } = world(on, { tokens: 200000, afterTokens: 200000 })
  await write($)
  await end($)
  await clock.advance(120000)
  expect(seen.compacts.length).toBe(1)
  expect(seen.submits.length).toBe(0)
  expect(seen.logs.some(l => l.includes('did not shrink'))).toBe(true)
})

test('a smaller reading after compaction counts as shrunk', async ($, on) => {
  const { seen, clock } = world(on, { tokens: 200000, afterTokens: 12000 })
  await write($)
  await end($)
  await clock.advance(600)
  expect(seen.submits.length).toBe(1)
})

test('one handoff compacts once: a later turn end does nothing', async ($, on) => {
  const { seen, clock } = world(on)
  await write($)
  await end($)
  await clock.advance(600)
  await end($)
  await clock.advance(5000)
  expect(seen.compacts.length).toBe(1)
})

test('two turn ends while an attempt is in flight start one compaction', async ($, on) => {
  const { seen, clock } = world(on, { compactMs: 2000 })
  await write($)
  await end($)
  await clock.advance(600)
  await end($)
  await clock.advance(10000)
  expect(seen.compacts.length).toBe(1)
})

// ---- cancellation by the person ----

test('the person\'s prompt before compaction cancels the attempt; the handoff stays pending for the next turn end', async ($, on) => {
  const { seen, clock } = world(on)
  await write($)
  await end($)
  await prompt($, 'composer')
  await clock.advance(5000)
  expect(seen.compacts.length).toBe(0)
  await end($)
  await clock.advance(600)
  expect(seen.compacts.length).toBe(1)
  expect(continues(seen).length).toBe(1)
})

test('a prompt that is not the person\'s does not cancel: task notification, this mod\'s own, a subagent turn', async ($, on) => {
  const { seen, clock } = world(on)
  await write($)
  await end($)
  await prompt($, 'task-notification')
  await prompt($, 'plugin')
  await $.turn.start({ text: 'sub', turnId: 't3', agentId: 'a1' })
  await $.turn.start({ text: '', turnId: 't4' })
  await clock.advance(600)
  expect(seen.compacts.length).toBe(1)
  expect(continues(seen).length).toBe(1)
})

test('the person\'s prompt during compaction: compacted, but no continue prompt', async ($, on) => {
  const { seen, clock } = world(on, { compactMs: 2000 })
  await write($)
  await end($)
  await clock.advance(600) // the compaction has started and is under way
  await prompt($, 'sdk')
  await clock.advance(5000)
  expect(seen.compacts.length).toBe(1)
  expect(continues(seen).length).toBe(0)
})

// ---- pure helpers ----

test('isHandoffPath: /handoffs/ plus today\'s date in the name, .md only', () => {
  const t = '2026-10-24'
  expect(isHandoffPath('/r/docs/superpowers/handoffs/2026-10-24-a.md', t)).toBe(true)
  expect(isHandoffPath('/home/u/handoffs/x-2026-10-24.MD', t)).toBe(true)
  expect(isHandoffPath('/r/docs/superpowers/handoffs/2026-10-23-a.md', t)).toBe(false)
  expect(isHandoffPath('/r/docs/superpowers/specs/2026-10-24-handoff-x.md', t)).toBe(false)
  expect(isHandoffPath('/r/handoffs/2026-10-24-a.txt', t)).toBe(false)
  expect(isHandoffPath('/r/2026-10-24/handoffs.md', t)).toBe(false)
  expect(isHandoffPath(undefined, t)).toBe(false)
})

test('localDate is the local calendar date', () => {
  expect(localDate(NOW)).toBe('2026-10-24')
})

test('the continue prompt says it is automatic and asks for no unconfirmed risky action', () => {
  const p = continuePrompt(HANDOFF)
  expect(p).toContain('автоматическое сообщение мода handoff-compact')
  expect(p).toContain('не ответ пользователя')
  expect(p).toContain('merge, deploy, удаление, push')
  expect(p).toContain('следующие шаги')
  expect(p).toContain(HANDOFF)
})

// The flow itself (compact refused -> /compact command) cannot be driven here: a hook that
// throws beneath the plugin is reported to it as a different error. It is covered by the live
// headless run instead; this pins the text the engine really sends.
test('the engine\'s headless refusal is recognised, other failures are not', () => {
  const refusal =
    'HooksError: handoff-compact: $.session.compact: not available in a headless (-p / SDK) session yet: compaction here runs inside a turn (a /compact prompt); catch it and carry on'
  expect(isHeadlessRefusal(new Error(refusal))).toBe(true)
  expect(isHeadlessRefusal(new Error('a turn is running'))).toBe(false)
  expect(isHeadlessRefusal(undefined)).toBe(false)
})
