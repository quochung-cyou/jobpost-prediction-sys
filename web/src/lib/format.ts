export type Label = "VIOLATING" | "ALLOWED" | "NEEDS_REVIEW"

export const LABELS: Label[] = ["VIOLATING", "ALLOWED", "NEEDS_REVIEW"]
export const LABEL_KEYS: Record<Label, string> = { VIOLATING: "1", ALLOWED: "2", NEEDS_REVIEW: "3" }
export const LABEL_TEXT: Record<string, string> = { VIOLATING: "Violating", ALLOWED: "Allowed", NEEDS_REVIEW: "Needs review" }
export const REVIEW_TEXT: Record<string, string> = {
  unreviewed: "Unreviewed",
  reviewed: "Reviewed",
  confirmed: "Confirmed",
  overturned: "Overturned",
}

export const FIELD_TEXT: Record<string, string> = {
  title: "Title",
  company_profile: "Company profile",
  description: "Description",
  requirements: "Requirements",
  benefits: "Benefits",
  location: "Location",
  department: "Department",
  salary_range: "Salary range",
  employment_type: "Employment type",
  required_experience: "Experience",
  required_education: "Education",
  industry: "Industry",
  function: "Function",
  telecommuting: "Telecommuting",
  has_company_logo: "Company logo",
  has_questions: "Screening questions",
}

type Num = number | null | undefined

export function fixed(x: Num, digits = 2): string {
  return x === null || x === undefined || Number.isNaN(x) ? "–" : Number(x).toFixed(digits)
}

export function percent(x: Num, digits = 0): string {
  return x === null || x === undefined ? "–" : `${(x * 100).toFixed(digits)}%`
}

export function count(n: Num): string {
  return n === null || n === undefined ? "–" : Number(n).toLocaleString("en-US")
}

export function usd(x: Num): string {
  if (x === null || x === undefined) return "–"
  if (x === 0) return "$0"
  if (x < 0.01) return `$${x.toFixed(5)}`
  if (x < 1) return `$${x.toFixed(4)}`
  return `$${x.toFixed(2)}`
}

export function duration(ms: Num): string {
  if (ms === null || ms === undefined) return "–"
  if (ms < 10) return `${ms.toFixed(1)} ms`
  if (ms < 1000) return `${Math.round(ms)} ms`
  if (ms < 60000) return `${(ms / 1000).toFixed(1)} s`
  return `${(ms / 60000).toFixed(1)} min`
}

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

export function parseTime(iso: string | null | undefined): Date | null {
  if (!iso) return null
  const d = new Date(iso.length === 10 ? `${iso}T00:00:00Z` : iso)
  return Number.isNaN(d.getTime()) ? null : d
}

const pad = (n: number) => String(n).padStart(2, "0")

export function absTime(iso: string | null | undefined): string {
  const d = parseTime(iso)
  if (!d) return "–"
  return `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())} ${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())} UTC`
}

export function shortDate(iso: string | null | undefined): string {
  const d = parseTime(iso)
  return d ? `${MONTHS[d.getUTCMonth()]} ${d.getUTCDate()}` : "–"
}

export function relTime(iso: string | null | undefined, now = Date.now()): string {
  const d = parseTime(iso)
  if (!d) return "–"
  const s = Math.round((now - d.getTime()) / 1000)
  if (s < 0) return shortDate(iso)
  if (s < 60) return "just now"
  if (s < 3600) return `${Math.floor(s / 60)} min ago`
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`
  if (s < 7 * 86400) return `${Math.floor(s / 86400)} d ago`
  return shortDate(iso)
}

export function clock(iso: string | null | undefined, now = Date.now()): string {
  const d = parseTime(iso)
  if (!d) return "–"
  const t = `${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())} UTC`
  return new Date(now).toISOString().slice(0, 10) === d.toISOString().slice(0, 10) ? t : `${shortDate(iso)} ${t}`
}

export function span(seconds: number): string {
  const s = Math.abs(seconds)
  if (s < 60) return `${Math.round(s)} s`
  if (s < 3600) return `${Math.round(s / 60)} min`
  if (s < 86400) return `${(s / 3600).toFixed(s < 36000 ? 1 : 0)} h`
  return `${(s / 86400).toFixed(1)} d`
}

export function secondsUntil(iso: string | null | undefined, now = Date.now()): number | null {
  const d = parseTime(iso)
  return d ? (d.getTime() - now) / 1000 : null
}

export function decider(decidedBy: string | null | undefined): { tier: string; model: string; raw: string } {
  const raw = decidedBy || ""
  const m = /^([^:]+?)\s*:\s*(.+)$/.exec(raw)
  if (m) {
    const t = /^tier(\d+)$/i.exec(m[1])
    return { tier: t ? `T${t[1]}` : m[1], model: m[2], raw }
  }
  return { tier: raw || "–", model: "", raw }
}

export function sectionSlot(id: string | null | undefined): number {
  if (!id) return 0
  const m = /(\d+)/.exec(id)
  if (m) return ((Number(m[1]) - 1) % 8) + 1
  let hash = 0
  for (const ch of id) hash = (hash * 31 + (ch.codePointAt(0) ?? 0)) >>> 0
  return (hash % 8) + 1
}

export function plural(n: number, one: string, many = `${one}s`): string {
  return `${n} ${n === 1 ? one : many}`
}

export function bySectionId(a: string, b: string): number {
  return a.localeCompare(b, "en", { numeric: true })
}
