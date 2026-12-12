export type Route =
  | { name: "queue"; params: URLSearchParams; query: string }
  | { name: "case"; jobId: string; params: URLSearchParams; query: string }
  | { name: "policies"; version: string | null; tab: string | null; params: URLSearchParams; query: string }
  | { name: "health"; params: URLSearchParams; query: string }

export type RouteName = Route["name"]

type Handler = (route: Route, prev: Route | null) => void

const handlers: Handler[] = []
let current: Route | null = null

export function parseHash(hash: string = location.hash): Route {
  const raw = hash.replace(/^#\/?/, "")
  const [path, query = ""] = raw.split("?")
  const parts = path.split("/").filter(Boolean).map(decodeURIComponent)
  const params = new URLSearchParams(query)
  if (parts[0] === "case" && parts[1]) return { name: "case", jobId: parts[1], params, query }
  if (parts[0] === "policies") return { name: "policies", version: parts[1] || null, tab: parts[2] || null, params, query }
  if (parts[0] === "health") return { name: "health", params, query }
  return { name: "queue", params, query }
}

export function onRoute(fn: Handler): () => void {
  handlers.push(fn)
  return () => {
    const i = handlers.indexOf(fn)
    if (i >= 0) handlers.splice(i, 1)
  }
}

export function navigate(hash: string, { replace = false }: { replace?: boolean } = {}): void {
  if (replace) {
    history.replaceState(null, "", hash)
    dispatch()
  } else if (location.hash === hash) {
    dispatch()
  } else {
    location.hash = hash
  }
}

export function currentRoute(): Route | null {
  return current
}

let guard: ((next: Route, prev: Route | null) => boolean) | null = null
let lastHash = typeof location === "undefined" ? "" : location.hash

export function setRouteGuard(fn: ((next: Route, prev: Route | null) => boolean) | null): void {
  guard = fn
}

function dispatch(): void {
  const prev = current
  const next = parseHash()
  if (guard && prev && !guard(next, prev)) {
    history.replaceState(null, "", lastHash)
    return
  }
  lastHash = location.hash
  current = next
  for (const fn of [...handlers]) fn(current, prev)
}

let started = false

export function startRouter(): void {
  if (started) return
  started = true
  window.addEventListener("hashchange", dispatch)
  dispatch()
}

export function caseHref(jobId: string, review?: string): string {
  return `#/case/${encodeURIComponent(jobId)}${review ? `?review=${review}` : ""}`
}
