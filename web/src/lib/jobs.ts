import type { Json } from "./api"

const POLL_MS = 1500
const FINISHED = new Set(["done", "aborted", "cancelled", "superseded", "failed"])

export function isFinished(status: Json): boolean {
  return FINISHED.has(status?.status)
}

export function poll(
  get: () => Promise<Json>,
  onUpdate: (status: Json, error: unknown) => void,
  { alive = () => true, interval = POLL_MS }: { alive?: () => boolean; interval?: number } = {},
): () => void {
  let stopped = false
  let timer: ReturnType<typeof setTimeout> | undefined
  const tick = async () => {
    if (stopped || !alive()) return
    let st: Json = null
    try {
      st = await get()
    } catch (e) {
      if (!stopped && alive()) onUpdate(null, e)
    }
    if (stopped || !alive()) return
    if (st) onUpdate(st, null)
    if (!st || !isFinished(st)) timer = setTimeout(tick, interval)
  }
  tick()
  return () => {
    stopped = true
    clearTimeout(timer)
  }
}
