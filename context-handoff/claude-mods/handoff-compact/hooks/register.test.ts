import { expect, mock, test } from 'claude-code/testing'
import { continuePrompt, handoffContext, isHandoffPath, lastHandoffWrite, lastPersonMessage, localDate, tailChars } from './register'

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
  files?: Record<string, string> // what $.fs.read finds; anything else rejects
}

// Stands for the engine beneath the plugin and records what the mod asked of it.
const world = (on: any, opts: World = {}) => {
  const seen = { writes: {} as Record<string, string>, compacts: [] as any[], submitCalls: 0, submits: [] as any[], logs: [] as string[] }
  let failures = opts.compactFailures ?? 0
  let submitFailures = opts.submitFailures ?? 0
  let compacted = false
  const ctl = { tokens: undefined as number | undefined } // a reading to force, whatever happened before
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
        ...((ctl.tokens ?? (compacted ? opts.afterTokens : (opts.tokens ?? 250000))) === undefined
          ? {}
          : { tokens: ctl.tokens ?? (compacted ? opts.afterTokens : (opts.tokens ?? 250000)) }),
      },
    },
  }))
  const core = async (e: any) => {
    if (failures-- > 0) throw new Error('a turn is running')
    seen.compacts.push(e)
    if (opts.compactMs) await clock.sleep(opts.compactMs)
    if (opts.skip) return { skip: opts.skip }
    compacted = true
    return { messages: [{ role: 'user', text: 'summary', toolUses: [] }] }
  }
  on('session.compact', (_: any, e: any) => core(e))
  // The mod runs /compact as a command (its own $.session.compact would skip its own hook): the
  // test cannot raise session.compact from here, so this stands for core's summarizer, as if the
  // engine had found no handoff to place. What the hook itself answers is tested by calling
  // $.session.compact from the test below.
  on('command.run', async (_: any, e: any) => {
    await core({ instructions: e.args })
    return { text: '' }
  })
  on('prompt.submit', (_: any, e: any) => {
    seen.submitCalls++
    if (submitFailures-- > 0) throw new Error('queue is full')
    seen.submits.push(e)
    return opts.submitDrop ? { drop: opts.submitDrop } : { text: e.text }
  })
  on('fs.read', (_: any, e: any) => {
    if (opts.files && e.path in opts.files) return { value: opts.files[e.path] }
    throw new Error('ENOENT')
  })
  on('fs.write', (_: any, e: any) => {
    seen.writes[e.path] = e.text
    return { value: undefined }
  })
  on('env.get', (_: any, e: any) => ({ value: e.name === 'HOME' ? '/home/u' : undefined }))
  on('session.id', () => ({ value: 'sess1' }))
  on('ui.toast', () => ({ value: undefined }))
  on('ui.log', (_: any, e: any) => {
    seen.logs.push(e.text)
    return { value: undefined }
  })
  return { seen, clock, ctl }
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

test('Edit of a handoff this session wrote earlier counts again', async ($, on) => {
  const { seen, clock, ctl } = world(on)
  await write($)
  await end($)
  await clock.advance(600)
  expect(seen.compacts.length).toBe(1)
  ctl.tokens = 250000 // the context has grown again
  await write($, HANDOFF, 'Edit')
  await end($)
  await clock.advance(600)
  expect(seen.compacts.length).toBe(2)
})

test('MultiEdit of a handoff this session wrote earlier counts again', async ($, on) => {
  const { seen, clock, ctl } = world(on)
  const f = '/home/u/handoffs/2026-10-24-auto-handoff-0930.md'
  await write($, f)
  await end($)
  await clock.advance(600)
  ctl.tokens = 250000
  await write($, f, 'MultiEdit')
  await end($)
  await clock.advance(600)
  expect(seen.compacts.length).toBe(2)
})

test('Edit of a handoff this session did not create is ignored', async ($, on) => {
  const { seen, clock } = world(on)
  await write($, HANDOFF, 'Edit')
  await end($)
  await clock.advance(5000)
  expect(seen.compacts.length).toBe(0)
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

test('below minTokens (default 230000) nothing happens', async ($, on) => {
  const { seen, clock } = world(on, { tokens: 220000 })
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
  const { seen, clock } = world(on, { tokens: 250000, afterTokens: 250000 })
  await write($)
  await end($)
  await clock.advance(120000)
  expect(seen.compacts.length).toBe(1)
  expect(seen.submits.length).toBe(0)
  expect(seen.logs.some(l => l.includes('did not shrink'))).toBe(true)
})

test('a smaller reading after compaction counts as shrunk', async ($, on) => {
  const { seen, clock } = world(on, { tokens: 250000, afterTokens: 12000 })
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

// ---- the hook that replaces core's summarizer ----

const HANDOFF_TEXT = '# Handoff\n\nСделано: A\n\n## следующие шаги\n1. B'
const person = (text: string) => ({ role: 'user' as const, text, toolUses: [] })
const writeMsg = (handle = 'h2') => ({
  role: 'assistant' as const,
  text: 'пишу handoff',
  toolUses: [{ tool_use_id: 't1', tool: 'Write', input: { file_path: HANDOFF } }],
  handle,
})
const afterWrite = () => [
  { role: 'user' as const, text: '', toolUses: [], toolResults: [{ tool_use_id: 't1', text: 'ok', isError: false }], handle: 'h3' },
  { role: 'assistant' as const, text: 'готово', toolUses: [], handle: 'h4' },
]
const history = () => [
  { ...person('сделай X'), handle: 'h0' },
  { role: 'assistant' as const, text: 'работаю', toolUses: [], handle: 'h1' },
  writeMsg(),
  ...afterWrite(),
]
const compactInput = (extra: object = {}) => ({ trigger: 'plugin' as const, messages: history(), ...extra })

test('with a pending handoff the hook answers the handoff plus the work after its write, and never calls next', async ($, on) => {
  const { seen } = world(on, { files: { [HANDOFF]: HANDOFF_TEXT } })
  await write($)
  const r: any = await $.session.compact(compactInput() as any)
  expect(seen.compacts.length).toBe(0)
  expect(r.messages.length).toBe(4)
  expect(r.messages[0].role).toBe('user')
  expect(r.messages[0].handle).toBeUndefined()
  const t: string = r.messages[0].text
  expect(t.startsWith(`[handoff-compact] Контекст заменён handoff'ом ${HANDOFF} вместо саммари.`)).toBe(true)
  expect(t).toContain(HANDOFF_TEXT)
  expect(t).toContain('Последнее сообщение пользователя до сжатия:\nсделай X')
  // from the writing assistant message inclusive, engine messages kept with their handles
  expect(r.messages.slice(1).map((m: any) => m.handle)).toEqual(['h2', 'h3', 'h4'])
  expect(r.messages[1].role).toBe('assistant')
})

test('the person\'s message after the handoff write is not in the lead (it stays in the kept tail)', async ($, on) => {
  world(on, { files: { [HANDOFF]: HANDOFF_TEXT } })
  await write($)
  const msgs = [...history(), { ...person('а теперь Y'), handle: 'h5' }]
  const r: any = await $.session.compact(compactInput({ messages: msgs }) as any)
  expect(r.messages[0].text).toContain('сделай X')
  expect(r.messages[0].text).not.toContain('а теперь Y')
  expect(r.messages.map((m: any) => m.handle)).toEqual([undefined, 'h2', 'h3', 'h4', 'h5'])
})

test('a huge tail is summarized by core and the handoff is put in front', async ($, on) => {
  const { seen } = world(on, { files: { [HANDOFF]: HANDOFF_TEXT } })
  await write($)
  const big = history()
  big[3] = { ...big[3]!, toolResults: [{ tool_use_id: 't1', text: 'x'.repeat(160000), isError: false }] } as any
  const r: any = await $.session.compact(compactInput({ messages: big }) as any)
  expect(seen.compacts.length).toBe(1)
  expect(seen.compacts[0].messages.length).toBe(4) // a user stub, then only the tail
  expect(seen.compacts[0].messages[0].role).toBe('user')
  expect(seen.compacts[0].messages[0].text).toContain('Продолжение после записи')
  expect(seen.compacts[0].messages[1].handle).toBe('h2')
  expect(seen.compacts[0].instructions).toContain('после его записи')
  expect(r.messages.length).toBe(2)
  expect(r.messages[0].text).toContain(HANDOFF_TEXT)
  expect(r.messages[1].text).toBe('summary')
})

test('big tool-call inputs in the tail count towards its size', async ($, on) => {
  const { seen } = world(on, { files: { [HANDOFF]: HANDOFF_TEXT } })
  await write($)
  const big = history()
  big[2] = { ...big[2]!, toolUses: [{ tool_use_id: 't1', tool: 'Write', input: { file_path: HANDOFF, content: 'x'.repeat(160000) } }] } as any
  expect(tailChars(big.slice(2))).toBeGreaterThan(150000)
  await $.session.compact(compactInput({ messages: big }) as any)
  expect(seen.compacts.length).toBe(1) // went to the summarizer, not kept whole
})

test('the write is not among the messages: core summarizes, the handoff is still put in front', async ($, on) => {
  const { seen } = world(on, { files: { [HANDOFF]: HANDOFF_TEXT } })
  await write($)
  const r: any = await $.session.compact(compactInput({ messages: history().slice(0, 2) }) as any)
  expect(seen.compacts.length).toBe(1)
  expect(seen.compacts[0].instructions).toContain(HANDOFF)
  expect(r.messages.length).toBe(2)
  expect(r.messages[0].text).toContain(HANDOFF_TEXT)
})

test('a long handoff is not truncated', async ($, on) => {
  const long = 'я'.repeat(30000)
  world(on, { files: { [HANDOFF]: long } })
  await write($)
  const r: any = await $.session.compact(compactInput() as any)
  expect(r.messages[0].text).toContain(long)
})

test('answering leaves a flag file for context-handoff.py, named by the session id', async ($, on) => {
  const { seen } = world(on, { files: { [HANDOFF]: HANDOFF_TEXT } })
  await write($)
  await $.session.compact(compactInput() as any)
  const flags = Object.keys(seen.writes).filter(k => k.endsWith('/sess1.placed'))
  expect(flags).toEqual(['/home/u/.claude/hooks/state/handoff/sess1.placed'])
})

test('a compaction the hook already answered (the person\'s own /compact) is not repeated; the continue prompt still goes', async ($, on) => {
  const { seen, clock } = world(on, { files: { [HANDOFF]: HANDOFF_TEXT } })
  await write($)
  await end($)
  await $.session.compact(compactInput({ trigger: 'manual' }) as any) // lands in the 500 ms window
  await clock.advance(600)
  expect(seen.compacts.length).toBe(0)
  expect(continues(seen).length).toBe(1)
})

test('no readable handoff file: falls back to core with the old instructions', async ($, on) => {
  const { seen } = world(on, { files: {} })
  await write($)
  await $.session.compact(compactInput() as any)
  expect(seen.compacts.length).toBe(1)
  expect(seen.compacts[0].instructions).toContain(HANDOFF)
})

test('an empty handoff file falls back to core too', async ($, on) => {
  const { seen } = world(on, { files: { [HANDOFF]: '  \n' } })
  await write($)
  await $.session.compact(compactInput() as any)
  expect(seen.compacts.length).toBe(1)
})

test('no handoff pending: core compacts unchanged', async ($, on) => {
  const { seen } = world(on, { files: { [HANDOFF]: HANDOFF_TEXT } })
  const e = compactInput({ instructions: 'keep X' })
  await $.session.compact(e as any)
  expect(seen.compacts.length).toBe(1)
  expect(seen.compacts[0].instructions).toBe('keep X')
})

test('a subagent compaction passes through', async ($, on) => {
  const { seen } = world(on, { files: { [HANDOFF]: HANDOFF_TEXT } })
  await write($)
  await $.session.compact(compactInput({ agentId: 'a1' }) as any)
  expect(seen.compacts.length).toBe(1)
  expect(seen.compacts[0].instructions).toBeUndefined()
})

test('precompute is skipped only while a handoff is pending', async ($, on) => {
  const { seen } = world(on, { files: { [HANDOFF]: HANDOFF_TEXT } })
  const pre = compactInput({ trigger: 'precompute' })
  await $.session.compact(pre as any)
  expect(seen.compacts.length).toBe(1) // nothing pending: core precomputes
  await write($)
  const r: any = await $.session.compact(pre as any)
  expect(seen.compacts.length).toBe(1)
  expect(typeof r.skip).toBe('string')
})

test('an auto compaction with a pending handoff is answered by the handoff too', async ($, on) => {
  const { seen } = world(on, { files: { [HANDOFF]: HANDOFF_TEXT } })
  await write($)
  const r: any = await $.session.compact(compactInput({ trigger: 'auto' }) as any)
  expect(seen.compacts.length).toBe(0)
  expect(r.messages[0].text).toContain(HANDOFF_TEXT)
})

test('lastPersonMessage skips tool results, the continue prompt, the handoff context and command wrappers, and clips', () => {
  const rows: any[] = [
    person('настоящее'),
    { role: 'user', text: 'out', toolUses: [], toolResults: [{ tool_use_id: 'x', text: 'out', isError: false }] },
    person(continuePrompt(HANDOFF)),
    person('The handoff-compact plugin sent a message:\n' + continuePrompt(HANDOFF)),
    person(handoffContext(HANDOFF, 'H', '')),
    person('<command-name>/compact</command-name>'),
    person('<local-command-stdout>ok</local-command-stdout>'),
    { role: 'assistant', text: 'ответ', toolUses: [] },
  ]
  expect(lastPersonMessage(rows)).toBe('настоящее')
  expect(lastPersonMessage([person('я'.repeat(3000))]).length).toBeLessThanOrEqual(2001)
  expect(lastPersonMessage([])).toBe('')
  expect(handoffContext('/p', 'H', '')).toBe("[handoff-compact] Контекст заменён handoff'ом /p вместо саммари.\n\nH")
})

test('a person\'s message that merely mentions the mod is kept', () => {
  const t = 'поправь мода handoff-compact: она не сжимает'
  expect(lastPersonMessage([person(t)])).toBe(t)
})

test('lastHandoffWrite finds the last writer of the path, tailChars sums text and tool results', () => {
  const h: any[] = history()
  expect(lastHandoffWrite(h, HANDOFF)).toBe(2)
  expect(lastHandoffWrite(h, '/other.md')).toBe(-1)
  expect(tailChars(h.slice(2))).toBe('пишу handoff'.length + JSON.stringify({ file_path: HANDOFF }).length + 2 + 'готово'.length)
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
