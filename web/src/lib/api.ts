import { accessToken, authMode, renew, signIn, startAuth, type AuthConfig } from "./auth"

// eslint-disable-next-line @typescript-eslint/no-explicit-any
export type Json = any

export class ApiError extends Error {
  status: number
  detail: Json
  body: Json

  constructor(status: number, detail: Json, body?: Json) {
    super(typeof detail === "string" ? detail : `HTTP ${status}`)
    this.status = status
    this.detail = detail
    this.body = body
  }
}

export type Mode = "live" | "mock"

interface MockServer {
  handle(method: string, path: string, opts?: { query?: Record<string, unknown>; body?: unknown; actor?: string }): Promise<Json>
  meta: Json
}

let mode: Mode | null = null
let mockServer: MockServer | null = null
let health: Json = null

export function getMode(): Mode | null {
  return mode
}
export function getHealth(): Json {
  return health
}
export function getSample(): Json {
  return mode === "mock" ? mockServer?.meta ?? null : null
}

export function sampleNote(): string {
  const m = getSample()
  if (!m) return ""
  if (m.kind !== "recorded") return `Curated test data (${m.source || "hand-written"}).`
  const when = m.captured_at ? ` on ${String(m.captured_at).slice(0, 10)} at ${String(m.captured_at).slice(11, 16)} UTC` : ""
  const reviews = m.reviews ? `${m.reviews} reviews, made by the capture script` : "no analyst reviews"
  return `Recorded from the running stack in replay mode${when}: the API's own answers, every label from recorded model calls; ${reviews}.`
}

export function sampleAdded(): string[] {
  const m = getSample()
  return m?.kind === "recorded" && Array.isArray(m.added) ? m.added.map(String) : []
}

const ACTOR_KEY = "docket.actor"
let memoryActor = ""
export const ACTOR_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$/

export function getActor(): string {
  try {
    return sessionStorage.getItem(ACTOR_KEY) || memoryActor
  } catch {
    return memoryActor
  }
}

export function setActor(name: string): void {
  memoryActor = ACTOR_RE.test(name || "") ? name : ""
  try {
    if (memoryActor) sessionStorage.setItem(ACTOR_KEY, memoryActor)
    else sessionStorage.removeItem(ACTOR_KEY)
  } catch {
  }
}

export async function connect(): Promise<Mode> {
  const params = new URLSearchParams(location.search)
  if (params.get("mock") !== "1") {
    try {
      const res = await fetch("healthz", { signal: AbortSignal.timeout(2500), headers: { Accept: "application/json" } })
      const body = await res.json().catch(() => null)
      if (body && typeof body === "object" && "status" in body) {
        health = body
        mode = "live"
        await startAuth(await authConfig())
        return mode
      }
    } catch (e) {
      if (mode === "live") throw e
    }
  }
  const mod = await import("./mock/server")
  mockServer = await mod.createServer()
  health = await mockServer.handle("GET", "healthz")
  mode = "mock"
  return mode
}

async function authConfig(): Promise<AuthConfig | null> {
  const res = await fetch("v1/auth/config", { signal: AbortSignal.timeout(5000), headers: { Accept: "application/json" } })
  if (res.status === 404) return null
  if (!res.ok) throw new ApiError(res.status, `GET v1/auth/config answered HTTP ${res.status}`)
  return res.json()
}

type Query = Record<string, unknown>

async function send(method: string, url: URL, body: unknown): Promise<Response> {
  const headers: Record<string, string> = { Accept: "application/json" }
  if (body !== undefined) headers["Content-Type"] = "application/json"
  const token = await accessToken()
  if (token) headers.Authorization = `Bearer ${token}`
  try {
    return await fetch(url, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) })
  } catch (e) {
    throw new ApiError(0, `The API is unreachable (${(e as Error).message}).`)
  }
}

async function request(method: string, path: string, { query, body }: { query?: Query; body?: unknown } = {}): Promise<Json> {
  if (mode === "mock" && mockServer) return mockServer.handle(method, path, { query, body, actor: getActor() })
  const url = new URL(path, document.baseURI)
  for (const [k, v] of Object.entries(query || {})) {
    if (v === null || v === undefined || v === "") continue
    if (Array.isArray(v)) v.forEach((x) => url.searchParams.append(k, String(x)))
    else url.searchParams.set(k, String(v))
  }
  let res = await send(method, url, body)
  if (res.status === 401 && authMode() === "oidc") {
    if (await renew()) res = await send(method, url, body)
    if (res.status === 401) void signIn()
  }
  let data: Json = null
  const text = await res.text()
  if (text) {
    try {
      data = JSON.parse(text)
    } catch {
      data = text
    }
  }
  if (!res.ok) {
    const detail = data && typeof data === "object" && "detail" in data ? data.detail : data || res.statusText
    throw new ApiError(res.status, detail, data)
  }
  return data
}

const enc = encodeURIComponent
type B = Json

export const api = {
  health: () => request("GET", "healthz"),
  healthDetails: () => request("GET", "v1/health"),
  stats: () => request("GET", "v1/stats"),
  drift: (query?: Query) => request("GET", "v1/drift", { query }),

  labels: (query: Query) => request("GET", "v1/labels", { query }),
  facets: (query: Query) => request("GET", "v1/labels:facets", { query }),
  posting: (jobId: string) => request("GET", `v1/postings/${enc(jobId)}`),
  review: (jobId: string, body: B) => request("POST", `v1/labels/${enc(jobId)}/review`, { body }),

  policies: () => request("GET", "v1/policies"),
  activePolicy: () => request("GET", "v1/policies/active"),
  policy: (version: string) => request("GET", `v1/policies/${enc(version)}`),
  createPolicy: (body: B) => request("POST", "v1/policies", { body }),
  updatePolicy: (version: string, body: B) => request("PUT", `v1/policies/${enc(version)}`, { body }),
  validatePolicy: (version: string, body: B) => request("POST", `v1/policies/${enc(version)}/validate`, { body }),
  diff: (version: string, against?: string | null) => request("GET", `v1/policies/${enc(version)}/diff`, { query: { against } }),
  dryRun: (version: string, body: B) => request("POST", `v1/policies/${enc(version)}/dry-run`, { body }),
  listDryRuns: (policyVersion?: string) => request("GET", "v1/dry-runs", { query: { policy_version: policyVersion } }),
  getDryRun: (id: string | number) => request("GET", `v1/dry-runs/${enc(String(id))}`),
  dryRunItem: (id: string | number, jobId: string) => request("GET", `v1/dry-runs/${enc(String(id))}/items/${enc(jobId)}`),
  policyGate: (version: string, query?: Query) => request("GET", `v1/policies/${enc(version)}/gate`, { query }),
  publish: (version: string, body: B) => request("POST", `v1/policies/${enc(version)}/publish`, { body }),

  relabel: (body: B) => request("POST", "v1/relabel", { body }),
  listRelabels: () => request("GET", "v1/relabel"),
  getRelabel: (id: string | number) => request("GET", `v1/relabel/${enc(String(id))}`),
  abortRelabel: (id: string | number, body: B = {}) => request("POST", `v1/relabel/${enc(String(id))}:abort`, { body }),
  resumeRelabel: (id: string | number, body: B = {}) => request("POST", `v1/relabel/${enc(String(id))}:resume`, { body }),
}

export type Api = typeof api

export function errorCode(e: unknown): string | null {
  return e instanceof ApiError && e.detail && typeof e.detail === "object" && !Array.isArray(e.detail) ? e.detail.code || null : null
}

export function describeError(e: unknown): string {
  if (!(e instanceof ApiError)) return (e as Error)?.message || String(e)
  if (e.status === 0) return e.message
  if (e.status === 401) return "Your sign-in has run out; taking you to the sign-in page."
  if (e.status === 403) return typeof e.detail === "string" && e.detail ? `Not allowed for your role: ${e.detail}.` : e.detail?.message || "Your role may not do this."
  if (Array.isArray(e.detail)) return e.detail.map((d: Json) => d.msg || JSON.stringify(d)).join("; ")
  if (e.detail && typeof e.detail === "object") return e.detail.message || e.detail.code || `HTTP ${e.status}`
  if (e.status === 404) return typeof e.detail === "string" && e.detail ? e.detail : "Not found."
  return typeof e.detail === "string" ? e.detail : `HTTP ${e.status}`
}
