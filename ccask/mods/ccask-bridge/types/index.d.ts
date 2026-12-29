/** One inbox message, from its removal from the inbox until its reply is in the outbox. */
export type PendingMessage = {
  updateId: string
  /** The inbox file as read, to put back if the session ends before submitting it. */
  item: Record<string, unknown>
  key: string
  sessionId: string
  /** The prompt as submitted. */
  text: string
  /** When the prompt was submitted, or last had a turn ahead of it end (epoch seconds). */
  submittedAt?: number
  /** The turn the prompt started, once it has started. */
  turnId?: string
  /** That turn's final text, once it has completed. */
  answer?: string
}

export type BridgeRecord = {
  /** The main conversation's running turn. */
  turnId?: string
  title: string | null
  state: 'working' | 'idle' | 'waiting'
  stateSince: number
  tgTurnUntil: number
  pending?: PendingMessage
}

declare module 'claude-code' {
  interface PluginState {
    'ccask-bridge': { record: BridgeRecord }
  }
}
