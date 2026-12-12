import { ApiError, api, describeError, type Json } from "@/lib/api"
import { conflictText } from "@/lib/conflicts"
import { count, percent } from "@/lib/format"
import { navigate } from "@/lib/router"
import { invalidatePolicy, loadPolicies } from "@/lib/store"
import { errorToast, toast } from "@/lib/toast"
import { locate, parse, type Parsed } from "@/lib/yaml"

export type TabKey = "edit" | "text" | "diff" | "dryrun" | "publish" | "relabel"

export const TAB_TEXT: Record<TabKey, string> = {
  edit: "Edit",
  text: "Rendered",
  diff: "Diff",
  dryrun: "Dry run",
  publish: "Publish",
  relabel: "Re-label",
}

export function tabsFor(status: string | null | undefined): TabKey[] {
  if (status === "draft") return ["edit", "diff", "dryrun", "publish", "text"]
  if (status === "published") return ["text", "diff", "relabel"]
  return ["text", "diff", "dryrun", "publish", "relabel"]
}

export function defaultTab(status: string | null | undefined): TabKey {
  return status === "draft" ? "edit" : "text"
}

export function stepOf(status: string | null | undefined, tab: TabKey): number | null {
  if (status !== "draft") return null
  const i = (["edit", "diff", "dryrun", "publish"] as TabKey[]).indexOf(tab)
  return i >= 0 ? i + 1 : null
}

export function policyHref(version?: string | null, tab?: TabKey | null): string {
  if (!version) return "#/policies"
  return `#/policies/${encodeURIComponent(version)}${tab ? `/${tab}` : ""}`
}

export const shortHash = (h: string | null | undefined): string => (h ? String(h).slice(0, 16) : "–")

export interface Problem {
  line: number | null
  message: string
  loc: Array<string | number>
}

function duplicateIdLine(parsed: Parsed): number | null {
  const seen = new Set<string>()
  const sections = parsed.value?.sections
  if (!Array.isArray(sections)) return null
  for (let i = 0; i < sections.length; i++) {
    const id = sections[i]?.id
    if (typeof id !== "string") continue
    if (seen.has(id)) return parsed.lines.get(JSON.stringify(["sections", i, "id"])) || parsed.lines.get(JSON.stringify(["sections", i])) || null
    seen.add(id)
  }
  return null
}

export function problemsFrom(e: unknown, text: string): Problem[] {
  if (!(e instanceof ApiError)) return [{ line: null, message: describeError(e), loc: [] }]
  const detail: Json[] = Array.isArray(e.detail)
    ? e.detail
    : [{ loc: [], msg: typeof e.detail === "string" ? e.detail : describeError(e) }]
  let parsed: Parsed | null = null
  try {
    parsed = parse(text)
  } catch {
    parsed = null
  }
  return detail
    .map((d: Json) => {
      const msg = String(d.msg ?? d.message ?? JSON.stringify(d))
      let line: number | null = Number.isInteger(d.line) && d.line > 0 ? d.line : null
      if (!line) {
        const marks = [...msg.matchAll(/line (\d+)/g)]
        if (marks.length) line = Number(marks[marks.length - 1][1])
      }
      if (!line && parsed) line = locate(parsed, d.loc || [])
      if (!line && parsed && /duplicate section ids/.test(msg)) line = duplicateIdLine(parsed)
      return { line, message: msg.replace(/\s+/g, " ").trim(), loc: (d.loc || []).filter((x: Json) => x !== "body") }
    })
    .sort((a: Problem, b: Problem) => (a.line ?? Infinity) - (b.line ?? Infinity))
}

export function locText(loc: Array<string | number>): string {
  return loc
    .filter((x) => x !== "yaml" && x !== "policy")
    .map((x, i) => (typeof x === "number" ? `[${x}]` : i ? `.${x}` : String(x)))
    .join("")
}

export async function newDraft(parent: string): Promise<void> {
  try {
    const p = await api.createPolicy({ parent_version: parent })
    invalidatePolicy(p.version)
    await loadPolicies()
    toast(`Draft ${p.version} created from ${parent}.`, { timeout: 3000 })
    navigate(policyHref(p.version, "edit"))
  } catch (e) {
    errorToast(`Could not create a draft: ${describeError(e)}`)
  }
}

export const SAMPLE_TEXT: Record<string, string> = {
  dev_val: "Development validation set",
  recent: "Recent postings",
}

export function sampleText(sample: string): string {
  return SAMPLE_TEXT[sample] ?? (sample === "relabel" ? "Re-label sample" : sample)
}

export async function startDryRun(version: string, body: { sample: string; limit: number; baseline: string }): Promise<number> {
  const res = await api.dryRun(version, body)
  if (typeof res?.note === "string" && res.note) toast(res.note, { timeout: 6000 })
  return res.dry_run_id
}

export function refusalText(e: unknown): string {
  const d = (e as Json)?.detail
  const missing: Json[] = d && typeof d === "object" && !Array.isArray(d) ? d.missing || [] : []
  const head = conflictText(e)
  const end = (s: string) => s.replace(/\.?$/, ".")
  return missing.length ? `${end(head)} ${missing.map((m) => end(String(m.message || m.code))).join(" ")}` : head
}

export const UNFINISHED_RELABEL = ["selecting", "running", "paused"]

export interface RelabelOptions {
  mode: "affected" | "all" | "none"
  days: string
  force: boolean
}

export const DEFAULT_OPTIONS: RelabelOptions = { mode: "affected", days: "30", force: false }

export function daysValid(o: RelabelOptions): boolean {
  const n = Number(o.days)
  return o.mode === "none" || (Number.isInteger(n) && n >= 1 && n <= 3650)
}

export function relabelSpec(o: RelabelOptions): Json {
  return o.mode === "none" ? null : { since_days: Number(o.days), scope: o.mode, force: o.force }
}

export function breakerAllows(share: number, n: number): number {
  return Math.floor(share * n + 1e-9)
}

export function pauseReason(r: Json, dryRun?: Json): string {
  const b = r?.breaker || {}
  const d = b.detail || {}
  if (b.paused_reason && b.paused_reason !== "breaker") return `Paused: ${b.paused_reason}.`
  const chunk = d.chunk ?? b.from_chunk
  const where = chunk ? ` at chunk ${count(chunk)}${r.chunks ? ` of ${count(r.chunks)}` : ""}` : ""
  const n = d.n ?? null
  if (d.item_errors === undefined || d.item_errors === null || !n) return `Paused${where} by the item-error breaker.`
  const why: string[] = []
  if (typeof b.error_max_share === "number") why.push(`the breaker allows ${count(breakerAllows(b.error_max_share, n))}, ${percent(b.error_max_share)} of a chunk`)
  if (dryRun && typeof dryRun.total === "number") why.push(`the dry run had ${count(dryRun.failed || 0)} of ${count(dryRun.total)}`)
  return `Paused${where}: item errors ${count(d.item_errors)} of ${count(n)}${why.length ? ` (${why.join("; ")})` : ""}.`
}
