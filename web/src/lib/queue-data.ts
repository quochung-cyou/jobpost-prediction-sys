import { api, type Json } from "./api"
import { state, emit, filtersKey, apiFilter, type Filters, type QueueGroup } from "./store"

const PAGE = 50
const REVIEW = "NEEDS_REVIEW"
const TITLES: Record<string, string> = { review: "Needs review", rest: "Violating and allowed" }
export const FACETS = ["label", "section"]

interface Stream {
  key: string
  query: Record<string, string>
  split?: boolean
  cursor: string | null
  done: boolean
}

let streams: Stream[] = []
let generation = 0
let facetGeneration = 0

function streamsFor(f: Filters): Omit<Stream, "cursor" | "done">[] {
  const base: Record<string, string> = { ...apiFilter(f), sort: f.sort || "newest" }
  if (f.review_first !== "1" || f.label) return [{ key: "all", query: base }]
  if (base.sort === "newest") return [{ key: "split", query: { ...base, sort: "review_first" }, split: true }]
  return [
    { key: "review", query: { ...base, label: REVIEW } },
    { key: "rest", query: { ...base, label: "VIOLATING,ALLOWED" } },
  ]
}

export function isLoadedForCurrentFilters(): boolean {
  return state.queue.loadedFor === filtersKey() && !state.queue.error
}

export async function reload({ keepSelection = false }: { keepSelection?: boolean } = {}): Promise<void> {
  const q = state.queue
  const prevId = keepSelection ? q.rows[q.selected]?.job_id : null
  const my = ++generation
  streams = streamsFor(state.filters).map((s) => ({ ...s, cursor: null, done: false }))
  Object.assign(q, { rows: [], groups: [], selected: 0, loading: true, error: null, exhausted: false, loadedFor: filtersKey() })
  emit("queue")
  loadFacets()
  await loadMore(my)
  if (prevId) {
    const i = q.rows.findIndex((r) => r.job_id === prevId)
    if (i >= 0) {
      q.selected = i
      emit("queue")
    }
  }
}

export async function loadFacets(): Promise<void> {
  const my = ++facetGeneration
  const key = filtersKey()
  try {
    const res = await api.facets({ ...apiFilter(), facets: FACETS.join(",") })
    if (my !== facetGeneration) return
    state.facets = res
    state.facetsFor = key
  } catch (e) {
    if (my !== facetGeneration) return
    state.facets = null
    state.facetsFor = null
    state.facetsError = e
  }
  emit("facets")
}

function group(key: string): QueueGroup {
  const q = state.queue
  let g = q.groups.find((x) => x.key === key)
  if (!g) {
    g = { key, title: TITLES[key] || null, start: q.rows.length, count: 0, done: false }
    q.groups.push(g)
  }
  return g
}

function append(g: QueueGroup, items: Json[], done: boolean): void {
  g.count += items.length
  state.queue.rows.push(...items)
  g.done = done
}

function appendSplit(items: Json[], streamDone: boolean): void {
  const review = group("review")
  let i = 0
  if (!review.done) {
    while (i < items.length && items[i].label === REVIEW) i++
    append(review, items.slice(0, i), i < items.length || streamDone)
  }
  if (i < items.length || streamDone) append(group("rest"), items.slice(i), streamDone)
}

export async function loadMore(my: number = generation): Promise<void> {
  const q = state.queue
  const s = streams.find((x) => !x.done)
  if (!s) {
    q.exhausted = true
    q.loading = false
    emit("queue")
    return
  }
  q.loading = true
  emit("queue")
  try {
    const res = await api.labels({ ...s.query, limit: PAGE, cursor: s.cursor || undefined })
    if (my !== generation) return
    const items = res.items || []
    s.cursor = res.next_cursor || null
    s.done = !s.cursor
    if (s.split) appendSplit(items, s.done)
    else append(group(s.key), items, s.done)
    q.error = null
  } catch (e) {
    if (my !== generation) return
    q.error = e
  } finally {
    if (my === generation) {
      q.loading = false
      q.exhausted = streams.every((x) => x.done)
      emit("queue")
    }
  }
  if (my === generation && !q.error && !q.exhausted && s.done && q.rows.length < PAGE) await loadMore(my)
}

export function updateRow(jobId: string, patch: Json): void {
  const row = state.queue.rows.find((r) => r.job_id === jobId)
  if (row) Object.assign(row, patch)
  emit("queue-row", jobId)
}

export function neighbour(jobId: string, step: number): Json {
  const rows = state.queue.rows
  const i = rows.findIndex((r) => r.job_id === jobId)
  if (i < 0) return null
  return rows[i + step] || null
}

export function positionOf(jobId: string): { index: number; total: number; more: boolean } | null {
  const i = state.queue.rows.findIndex((r) => r.job_id === jobId)
  return i < 0 ? null : { index: i, total: state.queue.rows.length, more: !state.queue.exhausted }
}
