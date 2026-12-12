import { api } from "./api"
import { state, emit } from "./store"

const POLL_MS = 15000
let timer: ReturnType<typeof setTimeout> | undefined
let started = false

export async function refreshStats(): Promise<void> {
  clearTimeout(timer)
  try {
    state.stats = await api.stats()
    state.statsAt = new Date().toISOString()
    state.statsError = null
  } catch (e) {
    state.statsError = e
  }
  emit("stats")
  if (!document.hidden) timer = setTimeout(refreshStats, POLL_MS)
}

export function startStats(): void {
  if (started) return
  started = true
  refreshStats()
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) refreshStats()
  })
}
