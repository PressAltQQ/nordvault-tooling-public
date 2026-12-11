// What this mod keeps with $.state (survives a hot reload of the module).
export type HandoffCompactInFlight = {
  // Handoff whose compaction is being attempted; '' when none.
  path: string
  // $.clock.now() when the attempt began; a reload mid-attempt leaves it behind, so a
  // record older than the mod's stale limit no longer blocks a new attempt.
  since: number
}

declare module 'claude-code' {
  interface PluginState {
    'handoff-compact': {
      // Path of a handoff the main agent wrote today and that has not been compacted yet
      // ('' when none). Cleared only once the compaction has really happened.
      pending: string
      // The attempt in flight, so two turn ends never start two compactions.
      compacting: HandoffCompactInFlight
      // Handoff paths this session created with Write; only these may become pending through Edit/MultiEdit.
      written: string[]
      // Handoff the session.compact hook has already placed into the context ('' when none); a second
      // compaction for the same path is not started.
      answered: string
    }
  }
}
