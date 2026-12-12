import { api, type Json } from "./api"

export type Topic = "queue" | "queue-row" | "facets" | "policies" | "actor" | "stats" | "route" | "reviewed" | "mode" | "ui"

type Listener = (payload?: unknown) => void
const listeners = new Map<Topic, Set<Listener>>()

export function on(topic: Topic, fn: Listener): () => void {
  if (!listeners.has(topic)) listeners.set(topic, new Set())
  listeners.get(topic)!.add(fn)
  return () => {
    listeners.get(topic)?.delete(fn)
  }
}

export function emit(topic: Topic, payload?: unknown): void {
  for (const fn of [...(listeners.get(topic) || [])]) fn(payload)
}

export const DEFAULT_FILTERS = Object.freeze({
  label: "",
  section: "",
  section_match: "any",
  q: "",
  sort: "newest",
  review_first: "1",
})

export type FilterKey = keyof typeof DEFAULT_FILTERS
export type Filters = Record<FilterKey, string>

export const FILTER_KEYS = (Object.keys(DEFAULT_FILTERS) as FilterKey[]).filter((k) => !["sort", "review_first", "section_match"].includes(k))

export function apiFilter(f: Filters = state.filters): Record<string, string> {
  const out: Record<string, string> = {}
  for (const k of FILTER_KEYS) {
    const v = f[k]
    if (v !== "" && v !== undefined && v !== null) out[k] = v
  }
  if (out.section && f.section_match === "all") out.section_match = "all"
  return out
}

export interface QueueGroup {
  key: string
  title: string | null
  start: number
  count: number
  done: boolean
}

export interface AppState {
  filters: Filters
  queue: {
    rows: Json[]
    groups: QueueGroup[]
    selected: number
    loading: boolean
    error: unknown
    exhausted: boolean
    loadedFor: string | null
    scrollY: number
  }
  facets: Json
  facetsFor: string | null
  facetsError: unknown
  stats: Json
  statsAt: string | null
  statsError: unknown
  policies: Json[] | null
  activeVersion: string | null
}

export const state: AppState = {
  filters: { ...DEFAULT_FILTERS },
  queue: {
    rows: [],
    groups: [],
    selected: 0,
    loading: false,
    error: null,
    exhausted: false,
    loadedFor: null,
    scrollY: 0,
  },
  facets: null,
  facetsFor: null,
  facetsError: null,
  stats: null,
  statsAt: null,
  statsError: null,
  policies: null,
  activeVersion: null,
}

const policyCache = new Map<string, Promise<Json>>()

export async function getPolicy(version: string | null | undefined): Promise<Json> {
  if (!version) return null
  if (!policyCache.has(version)) {
    policyCache.set(
      version,
      api.policy(version).catch((e: unknown) => {
        policyCache.delete(version)
        throw e
      }),
    )
  }
  return policyCache.get(version)
}

export function invalidatePolicy(version?: string | null): void {
  if (version) policyCache.delete(version)
  else policyCache.clear()
}

export async function loadPolicies(): Promise<Json[]> {
  state.policies = await api.policies()
  state.activeVersion = state.policies?.find((p: Json) => p.status === "published")?.version || null
  emit("policies", state.policies)
  return state.policies as Json[]
}

export function filtersKey(f: Filters = state.filters): string {
  return JSON.stringify((Object.keys(DEFAULT_FILTERS) as FilterKey[]).map((k) => f[k] ?? ""))
}

export function filtersToQuery(f: Filters = state.filters): string {
  const q = new URLSearchParams()
  for (const [k, def] of Object.entries(DEFAULT_FILTERS) as [FilterKey, string][]) {
    if ((f[k] ?? "") !== def) q.set(k, f[k])
  }
  return q.toString()
}

export function filtersFromQuery(search: string): Filters {
  const q = new URLSearchParams(search)
  const f: Filters = { ...DEFAULT_FILTERS }
  for (const k of Object.keys(DEFAULT_FILTERS) as FilterKey[]) if (q.has(k)) f[k] = q.get(k) as string
  return f
}

export function activeFilterCount(f: Filters = state.filters): number {
  return FILTER_KEYS.filter((k) => (f[k] ?? "") !== "").length
}

export function clearedFilters(f: Filters = state.filters): Filters {
  return { ...DEFAULT_FILTERS, sort: f.sort, review_first: f.review_first }
}
