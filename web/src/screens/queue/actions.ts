import { clearedFilters, filtersKey, filtersToQuery, state, emit, type Filters } from "@/lib/store"
import { loadMore, reload } from "@/lib/queue-data"
import { confirmWithUndo, isPending } from "@/lib/decide"
import { caseHref, currentRoute, navigate } from "@/lib/router"

export const searchBox: { el: HTMLInputElement | null } = { el: null }

export function applyRouteFilters(filters: Filters): boolean {
  const changed = filtersKey(filters) !== filtersKey(state.filters)
  state.filters = { ...filters }
  return changed
}

export function queueHash(f: Filters = state.filters): string {
  const qs = filtersToQuery(f)
  return `#/queue${qs ? `?${qs}` : ""}`
}

export function setFilter(patch: Partial<Filters>): void {
  state.filters = { ...state.filters, ...patch } as Filters
  if (currentRoute()?.name !== "queue") {
    navigate(queueHash())
    return
  }
  history.replaceState(null, "", queueHash())
  state.queue.scrollY = 0
  emit("queue")
  reload()
}

export function clearFilters(): void {
  setFilter(clearedFilters())
}

export function select(index: number, { scroll = true }: { scroll?: boolean } = {}): void {
  const q = state.queue
  if (!q.rows.length) return
  const i = Math.max(0, Math.min(q.rows.length - 1, index))
  q.selected = i
  emit("queue-row")
  if (scroll) {
    requestAnimationFrame(() => document.querySelector(`tr[data-index="${i}"]`)?.scrollIntoView({ block: "nearest" }))
  }
  if (i >= q.rows.length - 5 && !q.loading && !q.exhausted) loadMore()
}

export function openSelected(): void {
  const row = state.queue.rows[state.queue.selected]
  if (row) navigate(caseHref(row.job_id))
}

export function decideSelected(decision: string): void {
  const row = state.queue.rows[state.queue.selected]
  if (!row || isPending(row.job_id)) return
  if (decision === row.label) confirmWithUndo(row)
  else navigate(caseHref(row.job_id, decision))
}
