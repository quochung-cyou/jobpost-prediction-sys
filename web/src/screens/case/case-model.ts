import type { Json } from "@/lib/api"
import { segmentField, type EvidenceSpan, type HintSpan } from "@/lib/highlight"
import { bySectionId } from "@/lib/format"

export const META_FIELDS = [
  "location",
  "department",
  "salary_range",
  "employment_type",
  "required_experience",
  "required_education",
  "industry",
  "function",
  "telecommuting",
  "has_company_logo",
  "has_questions",
] as const
export const TEXT_FIELDS = ["company_profile", "description", "requirements", "benefits"] as const
export const FIELD_ORDER: string[] = ["title", ...META_FIELDS, ...TEXT_FIELDS]

export interface Quote extends EvidenceSpan {
  field: string
  placed: boolean
  problem: "no_field" | "out_of_range" | "differs" | null
  found: string | null
}

export interface Hint extends HintSpan {
  field: string
}

export interface FieldHint {
  section: string
  field: string
  detail: string
}

export interface CaseModel {
  jobId: string
  detail: Json
  posting: Json
  result: Json | null
  quotes: Quote[]
  order: number[]
  hints: Hint[]
  fieldHints: FieldHint[]
  sections: string[]
}

const cps = (s: string) => Array.from(s)

export function buildModel(jobId: string, detail: Json): CaseModel {
  const posting: Json = detail?.posting || {}
  const result: Json | null = detail?.result || null
  const spans: Json[] = Array.isArray(result?.evidence_spans) ? result.evidence_spans : []
  const signals: Json[] = Array.isArray(result?.signals) ? result.signals : []

  const quotes: Quote[] = spans.map((s, idx) => ({
    idx,
    field: String(s.field ?? ""),
    start: Number(s.start),
    end: Number(s.end),
    quote: String(s.quote ?? ""),
    section: s.section || null,
    placed: false,
    problem: null,
    found: null,
  }))
  const hints: Hint[] = signals
    .filter((s) => s.kind === "pattern" && Number.isInteger(s.start) && s.start >= 0)
    .map((s, idx) => ({ idx, field: String(s.field), start: s.start, end: s.end, detail: s.detail ?? null, section: s.section || null }))
  const fieldHints: FieldHint[] = signals
    .filter((s) => s.kind === "field")
    .map((s) => ({ section: String(s.section || ""), field: String(s.field || ""), detail: String(s.detail || "") }))

  for (const field of new Set(quotes.map((q) => q.field))) {
    const value = posting[field]
    const mine = quotes.filter((q) => q.field === field)
    if (typeof value !== "string" || !FIELD_ORDER.includes(field)) {
      for (const q of mine) q.problem = "no_field"
      continue
    }
    const { placed } = segmentField(value, { evidence: mine })
    const n = cps(value).length
    for (const q of mine) {
      if (placed.includes(q.idx)) {
        q.placed = true
        continue
      }
      const inRange = Number.isInteger(q.start) && Number.isInteger(q.end) && q.start >= 0 && q.end <= n && q.start < q.end
      q.problem = inRange ? "differs" : "out_of_range"
      q.found = inRange ? cps(value).slice(q.start, q.end).join("") : null
    }
  }

  const order = quotes
    .filter((q) => q.placed)
    .sort((a, b) => FIELD_ORDER.indexOf(a.field) - FIELD_ORDER.indexOf(b.field) || a.start - b.start || a.idx - b.idx)
    .map((q) => q.idx)

  const cited: string[] = Array.isArray(result?.policy_sections) ? [...result.policy_sections] : []
  const extra = [...new Set(quotes.map((q) => q.section).filter((s): s is string => Boolean(s) && !cited.includes(s as string)))].sort(bySectionId)

  return { jobId, detail, posting, result, quotes, order, hints, fieldHints, sections: [...cited, ...extra] }
}

export function fieldSpans(m: CaseModel, field: string): { evidence: Quote[]; hints: Hint[] } {
  return { evidence: m.quotes.filter((q) => q.field === field), hints: m.hints.filter((h) => h.field === field) }
}

export function companyOf(posting: Json): string {
  const first = String(posting?.company_profile || "").split("\n")[0].trim()
  return first.length > 80 ? `${first.slice(0, 79)}…` : first
}

export function sectionOf(policy: Json, id: string | null | undefined): Json | null {
  return (policy?.sections || []).find((s: Json) => s.id === id) || null
}

export function decidingStep(steps: { step: string }[], decidedBy: string | null | undefined): number {
  const raw = decidedBy || ""
  const names = steps.map((s) => s.step)
  if (names.includes(raw)) return names.indexOf(raw)
  return names.lastIndexOf(raw.split(":")[0])
}

export function routeSteps(result: Json): { steps: Json[]; recorded: boolean } {
  if (Array.isArray(result?.route_steps) && result.route_steps.length) return { steps: result.route_steps, recorded: true }
  const names: Json[] = Array.isArray(result?.route) ? result.route : []
  return { steps: names.map((s) => (typeof s === "string" ? { step: s } : s)), recorded: false }
}

export function injectionFlag(flag: string): { field: string | null; what: string; raw: string } {
  const RULES: Record<string, string> = {
    instruction_phrase: "instructions addressed to the labeling system",
    authority_claim: "a claim that the posting is already approved by the platform",
    role_tag: "chat-role markup (system, assistant, instruction tags)",
    boundary_escape: "text that pretends the posting has ended",
    homoglyph: "words mixing alphabets to slip past filters",
    hidden_unicode: "invisible Unicode characters",
  }
  if (flag === "model_reported") return { field: null, what: "the agent reported an attempt to steer its answer", raw: flag }
  const rule = /^([a-z_]+):([a-z_]+)$/.exec(flag)
  if (rule) return { field: rule[2], what: RULES[rule[1]] || rule[1].replace(/_/g, " "), raw: flag }
  const said = /^([a-z_]+):\s+(.+)$/s.exec(flag)
  if (said && FIELD_ORDER.includes(said[1])) return { field: said[1], what: said[2], raw: flag }
  return { field: null, what: flag, raw: flag }
}
