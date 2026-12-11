import type { Register } from 'claude-code'

const PENDING = { plugin: 'handoff-compact', key: 'pending' } as const
const COMPACTING = { plugin: 'handoff-compact', key: 'compacting' } as const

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

const compactInstructions = (path: string) =>
  `Основной источник контекста — handoff «${path}»: он написан прямо перед сжатием. ` +
  'Саммари делай коротким и сосредоточься на том, что происходило после записи handoff\'а; ' +
  'всё, что уже описано в handoff\'е, пересказывать не нужно.'

export const continuePrompt = (path: string) =>
  `Это автоматическое сообщение мода handoff-compact, а не ответ пользователя и не его согласие. ` +
  `Контекст сжат после handoff'а \`${path}\`. Если текст handoff'а уже есть в твоём контексте — используй его, ` +
  'иначе прочитай файл. Продолжай с раздела «следующие шаги». Ничего, что требует подтверждения пользователя ' +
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

// $.session.compact is refused outright in `claude -p` / SDK sessions.
export const isHeadlessRefusal = (err: unknown): boolean => /headless/i.test(String(err))

// Who started a turn is read from the prompt's origin: the person's own prompt (a terminal, the
// Remote Control bridge, an SDK host, a channel) versus engine continuations, task notifications
// and this mod's own prompts. turn.start cannot tell them apart (its `text` is empty only for some).
const PERSON = ['composer', 'bridge', 'sdk', 'channel']

export const register: Register = (on, options) => {
  const minTokens = Number(options.minTokens ?? 100000)
  const autoContinue = options.autoContinue !== false
  // Bumped when the person submits a prompt: an attempt scheduled before it is stale.
  let generation = 0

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
        await $.state.set(PENDING, fp)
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

      const compact = async (): Promise<boolean> => {
        try {
          const result = await $.session.compact({ instructions: compactInstructions(path) })
          if (result.skip !== undefined) {
            $.ui.log(`handoff-compact: compaction skipped: ${result.skip}`, { to: 'debug' })
            return false
          }
        } catch (err) {
          // `claude -p` / SDK hosts (BB) refuse $.session.compact: compaction there only
          // runs as the /compact command. (prompt.submit refuses a text starting with '/'.)
          if (!isHeadlessRefusal(err)) throw err
          await $.command.run({ command: 'compact', args: compactInstructions(path) })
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
