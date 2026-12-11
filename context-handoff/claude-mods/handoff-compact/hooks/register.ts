import type { Register } from 'claude-code'

const PENDING = { plugin: 'handoff-compact', key: 'pending' } as const
const COMPACTING = { plugin: 'handoff-compact', key: 'compacting' } as const
// Handoffs this session itself created with Write: only those may later be Edited into a pending one.
const WRITTEN = { plugin: 'handoff-compact', key: 'written' } as const
// The handoff the session.compact hook has already placed into the context.
const ANSWERED = { plugin: 'handoff-compact', key: 'answered' } as const

// Tools that can write a handoff file. Same idea as is_handoff_write() in
// context-handoff.py.
const WRITE_TOOLS = ['Write', 'Edit', 'MultiEdit']

// compact() rejects while a turn runs, and turn.complete fires at the very
// end of a turn: retry shortly instead of failing on the first attempt.
const RETRY_MS = 500
const MAX_ATTEMPTS = 20
// How long to wait for the context to shrink after the compaction was asked for
// (the /compact command may only be queued when its call returns).
const SHRINK_POLL_MS = 500
const SHRINK_POLLS = 120
// A reload mid-attempt kills the timers; after this long the record no longer blocks a new attempt.
const STALE_MS = 120_000
// The continuation prompt is tried this many times in all (a refusal by a hook is not retried).
const SUBMIT_TRIES = 2
// A tail of messages after the handoff write bigger than this is summarized, not kept as is.
const TAIL_MAX_CHARS = 150_000

const compactInstructions = (path: string) =>
  `Основной источник контекста — handoff «${path}»: он написан прямо перед сжатием. ` +
  'Саммари делай коротким и сосредоточься на том, что происходило после записи handoff\'а; ' +
  'всё, что уже описано в handoff\'е, пересказывать не нужно.'

// First line of the context that replaces the summary; tools/handoff-stats.py keys on it.
export const HANDOFF_MARKER = (path: string) =>
  `[handoff-compact] Контекст заменён handoff'ом ${path} вместо саммари.`
const LAST_USER_HEADING = 'Последнее сообщение пользователя до сжатия:'
const LAST_USER_MAX = 2000

type Row = {
  role: string
  text: string
  toolResults?: readonly { text?: string }[]
  toolUses?: readonly { tool: string; input: Record<string, unknown> }[]
}

// How the mod's own continue prompt reads: its fixed opening, bare or in the engine's plugin-message frame.
const CONTINUE_OPENING = 'Это автоматическое сообщение мода handoff-compact'
const PLUGIN_FRAME = 'The handoff-compact plugin sent a message:'

// The last message the person really wrote: not a tool result, not this mod's continue prompt or
// handoff context, not a slash-command wrapper. '' when there is none.
export const lastPersonMessage = (messages: readonly Row[]): string => {
  for (let i = messages.length - 1; i >= 0; i--) {
    const m = messages[i]
    if (m === undefined) continue
    const text = (m.text ?? '').trim()
    if (m.role !== 'user' || text === '' || (m.toolResults?.length ?? 0) > 0) continue
    if (text.startsWith(CONTINUE_OPENING) || text.startsWith(PLUGIN_FRAME) || text.startsWith('[handoff-compact]')) continue
    if (text.startsWith('<command-name>') || text.startsWith('<local-command-stdout>')) continue
    return text.length > LAST_USER_MAX ? text.slice(0, LAST_USER_MAX) + '…' : text
  }
  return ''
}

export const handoffContext = (path: string, handoff: string, last: string): string =>
  HANDOFF_MARKER(path) + '\n\n' + handoff + (last === '' ? '' : `\n\n${LAST_USER_HEADING}\n${last}`)

// Index of the last assistant message that writes `path` with a handoff-writing tool; -1 when none.
export const lastHandoffWrite = (messages: readonly Row[], path: string): number => {
  for (let i = messages.length - 1; i >= 0; i--) {
    const m = messages[i]
    if (m?.role === 'assistant' && (m.toolUses ?? []).some(t => WRITE_TOOLS.includes(t.tool) && t.input?.file_path === path)) return i
  }
  return -1
}

// Text, tool results and tool-call inputs (a Write of a big file sits in the input).
export const tailChars = (messages: readonly Row[]): number =>
  messages.reduce(
    (n, m) =>
      n +
      (m.text ?? '').length +
      (m.toolResults ?? []).reduce((k, r) => k + (r.text ?? '').length, 0) +
      (m.toolUses ?? []).reduce((k, t) => k + JSON.stringify(t.input ?? {}).length, 0),
    0,
  )

// Heads a tail handed to the summarizer so that its transcript starts with a user message.
const TAIL_STUB = { role: 'user' as const, text: "Продолжение после записи handoff'а:", toolUses: [] }

const AFTER_HANDOFF_INSTRUCTIONS =
  'Выше в контексте уже есть handoff. Саммари должно описать только то, что происходило после его записи; ' +
  'пересказывать содержимое handoff\'а не нужно.'

// Tells context-handoff.py (SessionStart) that the handoff is already in the compacted context, so it
// does not inject it again. Best effort: the hook also looks for the marker in the transcript.
const markPlaced = async ($: any) => {
  try {
    const dir =
      (await $.env.get('CLAUDE_HANDOFF_STATE_DIR')) ?? `${(await $.env.get('HOME')) ?? ''}/.claude/hooks/state/handoff`
    await $.fs.write(`${dir}/${await $.session.id()}.placed`, '1')
  } catch (err) {
    $.ui.log(`handoff-compact: could not write the placed flag: ${String(err)}`, { to: 'debug' })
  }
}

export const continuePrompt = (path: string) =>
  `Это автоматическое сообщение мода handoff-compact, а не ответ пользователя и не его согласие. ` +
  `Контекст сжат после handoff'а \`${path}\`. Текст handoff'а уже в твоём контексте — используй его; ` +
  'если его там нет — прочитай файл. Продолжай с раздела «следующие шаги». Ничего, что требует подтверждения пользователя ' +
  '(merge, deploy, удаление, push), не делай без его явного ответа. ' +
  'Если перед сжатием ты ждал ответа пользователя — только повтори вопрос и остановись.'

// `today` is the local date, YYYY-MM-DD. Like is_handoff_write() in context-handoff.py: an .md file
// in a /handoffs/ folder whose name carries today's date (old handoffs and specs do not count).
export const isHandoffPath = (fp: unknown, today: string): fp is string => {
  if (typeof fp !== 'string' || !fp.toLowerCase().endsWith('.md')) return false
  const base = fp.slice(fp.lastIndexOf('/') + 1)
  return fp.includes('/handoffs/') && base.includes(today)
}

export const localDate = (ms: number): string => {
  const d = new Date(ms)
  const p = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`
}

// Who started a turn is read from the prompt's origin: the person's own prompt (a terminal, the
// Remote Control bridge, an SDK host, a channel) versus engine continuations, task notifications
// and this mod's own prompts. turn.start cannot tell them apart (its `text` is empty only for some).
const PERSON = ['composer', 'bridge', 'sdk', 'channel']

export const register: Register = (on, options) => {
  const minTokens = Number(options.minTokens ?? 230000)
  const autoContinue = options.autoContinue !== false
  // Bumped when the person submits a prompt: an attempt scheduled before it is stale.
  let generation = 0

  // Instead of core's summarizer (a re-read of the whole context for a ~5k summary that repeats the
  // handoff), the context becomes the handoff itself plus the person's last message, followed by
  // whatever happened from the handoff write onward. An answer without next(e) means core's
  // summarizer does not run.
  on('session.compact', async ($, e, next) => {
    if (e.agentId !== undefined) return next(e)
    const now = await $.clock.now()
    const { value: busy } = await $.state.get(COMPACTING)
    const { value: pending = '' } = await $.state.get(PENDING)
    const path = busy !== undefined && busy.path !== '' && now - busy.since < STALE_MS ? busy.path : pending
    if (path === '') return next(e)
    if (e.trigger === 'precompute') return { skip: 'a handoff is pending: its text replaces the summary' }
    let handoff = ''
    try {
      handoff = String(await $.fs.read(path)).trim()
    } catch (err) {
      $.ui.log(`handoff-compact: cannot read ${path}: ${String(err)}`, { to: 'debug' })
    }
    if (handoff === '') return next({ ...e, instructions: compactInstructions(path) })

    const at = lastHandoffWrite(e.messages, path)
    const lead = handoffContext(path, handoff, lastPersonMessage(at >= 0 ? e.messages.slice(0, at) : e.messages))
    const handoffMsg = { role: 'user' as const, text: lead, toolUses: [] }
    const placed = async () => {
      await $.state.set(ANSWERED, path)
      await markPlaced($)
      $.ui.log(`handoff-compact: context replaced by ${path} (${handoff.length} chars)`, { to: 'debug' })
    }

    if (at >= 0) {
      const tail = e.messages.slice(at) // inclusive: its tool results are never orphaned
      if (tailChars(tail) <= TAIL_MAX_CHARS) {
        await placed()
        return { messages: [handoffMsg, ...tail] }
      }
      const r = await next({ ...e, messages: [TAIL_STUB, ...tail], instructions: AFTER_HANDOFF_INSTRUCTIONS })
      if (r.messages === undefined) return r
      await placed()
      return { ...r, messages: [handoffMsg, ...r.messages] }
    }
    // The write is not among the messages: summarize as before, but keep the handoff in the context.
    const r = await next({ ...e, instructions: compactInstructions(path) })
    if (r.messages === undefined) return r
    await placed()
    return { ...r, messages: [handoffMsg, ...r.messages] }
  })

  on('prompt.submit', ($, e, next) => {
    if (!e.isMeta && PERSON.includes(String((e.origin as { kind?: string } | undefined)?.kind))) generation++
    return next(e)
  })

  // Remember a handoff written by the main agent. The call has already run when
  // next() resolves, so a failed or refused write is not remembered.
  on('tool.call', async ($, e, next) => {
    const ran = await next(e)
    try {
      const fp = (e as { file_path?: unknown }).file_path
      if (
        e.agentId === undefined &&
        WRITE_TOOLS.includes(String(e.tool)) &&
        ran.deny === undefined &&
        ran.isError !== true &&
        isHandoffPath(fp, localDate(await $.clock.now()))
      ) {
        const { value: written = [] } = await $.state.get(WRITTEN)
        if (e.tool === 'Write' && !written.includes(fp)) await $.state.set(WRITTEN, [...written, fp])
        // Edit/MultiEdit only continue a handoff this session itself created: an old file of another session must not take over the context.
        if (e.tool === 'Write' || written.includes(fp)) {
          await $.state.set(ANSWERED, '')
          await $.state.set(PENDING, fp)
        }
      }
    } catch (err) {
      $.ui.log(`handoff-compact: could not note the handoff write: ${String(err)}`, { to: 'debug' })
    }
    return ran
  }).catch(($, e, next) => next(e)) // an observer: if it fails, the tool call goes on as it was

  on('turn.complete', async ($, e, next) => {
    const ended = await next(e)
    try {
      if (e.agentId !== undefined) return ended // subagent turns never count
      const { value: path = '' } = await $.state.get(PENDING)
      if (path === '') return ended
      if (e.reason !== 'answer') {
        await $.state.set(PENDING, '') // interrupted or failed: drop it
        return ended
      }
      const now = await $.clock.now()
      const { value: busy } = await $.state.get(COMPACTING)
      if (busy !== undefined && busy.path === path && now - busy.since < STALE_MS) return ended // already on it

      const before = (await $.session.usage()).context.tokens
      if (before === undefined || before < minTokens) {
        await $.state.set(PENDING, '') // too early in the session: a handoff there must not compact it
        return ended
      }
      await $.state.set(COMPACTING, { path, since: now })

      const mine = generation
      let compacted = false // once true, a retry never compacts again
      const release = () => $.state.set(COMPACTING, { path: '', since: 0 })

      // A plugin's own `$.session.compact` runs through every hook but this plugin's, so the
      // session.compact hook below would never see it. The /compact command is raised by the
      // engine itself and reaches all hooks, ours included; `$.session.compact` stays as the
      // fallback when the command cannot be run (it answers a veto as `skip`).
      const compact = async (): Promise<boolean> => {
        try {
          await $.command.run({ command: 'compact', args: compactInstructions(path) })
        } catch (err) {
          $.ui.log(`handoff-compact: /compact command failed (${String(err)}); trying $.session.compact`, { to: 'debug' })
          const result = await $.session.compact({ instructions: compactInstructions(path) })
          if (result.skip !== undefined) {
            $.ui.log(`handoff-compact: compaction skipped: ${result.skip}`, { to: 'debug' })
            return false
          }
        }
        return true
      }

      // The context must really have shrunk: right after a compaction the window has no
      // reading yet (tokens undefined) until the next response; one that is still at least
      // as big as before means nothing happened.
      const hasShrunk = async (): Promise<boolean> => {
        for (let i = 0; i < SHRINK_POLLS; i++) {
          const after = (await $.session.usage()).context.tokens
          if (after === undefined || after < before) return true
          await $.clock.sleep(SHRINK_POLL_MS)
        }
        return false
      }

      const giveUp = async (why: string) => {
        $.ui.log(`handoff-compact: ${why}`)
        await release()
      }

      const proceed = async (left: number): Promise<void> => {
        try {
          if (!compacted) {
            if (generation !== mine) {
              // The person got in first: nothing was compacted, the handoff stays pending
              // for the next end of a main turn.
              $.ui.log('handoff-compact: a new prompt arrived before compaction; will retry later', { to: 'debug' })
              await release()
              return
            }
            const { value: answered = '' } = await $.state.get(ANSWERED)
            if (answered === path) {
              // The session.compact hook already placed this handoff (e.g. the person's own /compact
              // in the 500 ms window): compacting again would only shrink it twice.
              $.ui.log('handoff-compact: already compacted with this handoff', { to: 'debug' })
              await $.state.set(PENDING, '')
              compacted = true
              left = SUBMIT_TRIES
            } else {
              if (!(await compact())) {
                await $.state.set(PENDING, '') // vetoed: do not ask again for this handoff
                await release()
                return
              }
              if (!(await hasShrunk())) {
                await $.state.set(PENDING, '')
                await giveUp('the context did not shrink after compaction; no continue prompt sent')
                return
              }
              compacted = true
              await $.state.set(PENDING, '')
              try {
                $.ui.toast('handoff-compact: контекст сжат после handoff')
              } catch {
                // a missing surface must not matter
              }
              left = SUBMIT_TRIES
            }
          }
          if (!autoContinue) {
            await release()
            return
          }
          if (generation !== mine) {
            $.ui.log('handoff-compact: the person sent a prompt meanwhile; no continue prompt', { to: 'debug' })
            await release()
            return
          }
          const sent = await $.prompt.submit({ text: continuePrompt(path) })
          if (sent.drop !== undefined) {
            $.ui.log(`handoff-compact: the continue prompt was dropped: ${sent.drop}`)
          }
          await release()
        } catch (err) {
          if (left > 1) {
            $.clock.after(RETRY_MS, () => void proceed(left - 1))
          } else {
            try {
              await giveUp(`gave up ${compacted ? 'sending the continue prompt' : 'compacting'}: ${String(err)}`)
            } catch {
              // nothing more to do: the session goes on
            }
          }
        }
      }
      $.clock.after(RETRY_MS, () => void proceed(MAX_ATTEMPTS))
    } catch (err) {
      try {
        $.ui.log(`handoff-compact: turn.complete failed: ${String(err)}`, { to: 'debug' })
      } catch {
        // nothing more to do: the session goes on
      }
    }
    return ended
  })
}
