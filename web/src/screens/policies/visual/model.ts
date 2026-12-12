import type { Json } from "@/lib/api"
import { compilePythonRegex } from "@/lib/policy"
import { dumpPolicy } from "@/lib/yaml"

export type Alone = "VIOLATING" | "NEEDS_REVIEW"

export interface FieldHintValue {
  field: string
  empty?: boolean | null
  equals?: boolean | string | null
}

export interface SectionValue {
  id: string
  title: string
  text: string
  alone: Alone
  hints: string[]
  field_hints: FieldHintValue[]
}

export interface PolicyValue {
  title: string
  changelog: string
  decision: string
  sections: SectionValue[]
  edge_cases: string[]
}

export function valueOf(policy: Json): PolicyValue {
  return {
    title: policy.title ?? "",
    changelog: policy.changelog ?? "",
    decision: policy.decision ?? "",
    sections: (policy.sections || []).map((s: Json) => ({
      id: s.id ?? "",
      title: s.title ?? "",
      text: s.text ?? "",
      alone: s.alone === "NEEDS_REVIEW" ? "NEEDS_REVIEW" : "VIOLATING",
      hints: [...(s.hints || [])],
      field_hints: (s.field_hints || []).map((f: Json) => ({ field: f.field, empty: f.empty ?? null, equals: f.equals ?? null })),
    })),
    edge_cases: [...(policy.edge_cases || [])],
  }
}

export const sameValue = (a: PolicyValue, b: PolicyValue): boolean => JSON.stringify(a) === JSON.stringify(b)

export function headerOf(yaml: string | null | undefined): string {
  const m = /^(?:[ \t]*(?:#[^\n]*)?\n)*/.exec(yaml || "")
  const head = m ? m[0] : ""
  return head.trim() ? head.replace(/\n*$/, "\n") : ""
}

export function yamlOf(policy: Json, value: PolicyValue): string {
  const fieldHint = (f: FieldHintValue) => {
    const out: Json = { field: f.field }
    if (f.empty !== null && f.empty !== undefined) out.empty = f.empty
    else if (f.equals !== null && f.equals !== undefined) out.equals = f.equals
    return out
  }
  const full: Json = {
    policy_id: policy.policy_id,
    version: policy.version,
    parent_version: policy.parent_version ?? null,
    title: value.title,
    status: policy.status ?? "draft",
    created_at: policy.created_at ?? null,
    published_at: policy.published_at ?? null,
    changelog: value.changelog,
    decision: value.decision,
    sections: value.sections.map((s) => {
      const out: Json = { id: s.id, title: s.title, text: s.text, alone: s.alone, hints: s.hints }
      if (s.field_hints.length) out.field_hints = s.field_hints.map(fieldHint)
      return out
    }),
    edge_cases: value.edge_cases,
  }
  return headerOf(policy.yaml) + dumpPolicy(full)
}

export type HintForm =
  | { kind: "phrases"; phrases: string[]; whole: boolean }
  | { kind: "near"; first: string[]; second: string[]; within: number }
  | { kind: "pattern"; pattern: string }

const META = /[\\^$.|?*+()[\]{}]/g
const escapePhrase = (p: string): string => p.trim().replace(META, "\\$&").replace(/\s+/g, "\\s+")

function phrasePattern(p: string): string {
  const m = /^(.*\S)\(s\)$/.exec(p.trim())
  return m ? `${escapePhrase(m[1])}s?` : escapePhrase(p)
}

function phraseOf(fragment: string): string | null {
  let s = fragment
  let plural = false
  if (/[^\\]s\?$/.test(s)) {
    s = s.slice(0, -2)
    plural = true
  }
  let out = ""
  for (let i = 0; i < s.length; i++) {
    const c = s[i]
    if (c === "\\") {
      const n = s[i + 1]
      if (n === "s" && s[i + 2] === "+") {
        out += " "
        i += 2
      } else if (n !== undefined && /[\\^$.|?*+()[\]{}\-/'"#&]/.test(n)) {
        out += n
        i += 1
      } else return null
    } else if (/[\^$.|?*+()[\]{}]/.test(c)) return null
    else if (/\s/.test(c)) out += " "
    else out += c
  }
  if (!out.trim() || out !== out.trim()) return null
  return plural ? `${out}(s)` : out
}

function splitAlternatives(body: string): string[] | null {
  const out: string[] = []
  let depth = 0
  let inClass = false
  let cur = ""
  for (let i = 0; i < body.length; i++) {
    const c = body[i]
    if (c === "\\") {
      cur += c + (body[i + 1] ?? "")
      i++
      continue
    }
    if (inClass) {
      if (c === "]") inClass = false
    } else if (c === "[") inClass = true
    else if (c === "(") depth++
    else if (c === ")") depth--
    else if (c === "|" && depth === 0) {
      out.push(cur)
      cur = ""
      continue
    }
    cur += c
  }
  out.push(cur)
  return depth === 0 && !inClass ? out : null
}

function phraseList(group: string): string[] | null {
  const alts = splitAlternatives(group)
  if (!alts) return null
  const phrases = alts.map(phraseOf)
  return phrases.every((p) => p !== null) ? (phrases as string[]) : null
}

function boundedGroup(s: string): { body: string; rest: string } | null {
  if (!s.startsWith("\\b")) return null
  if (s[2] === "(") {
    let depth = 0
    for (let i = 2; i < s.length; i++) {
      const c = s[i]
      if (c === "\\") {
        i++
        continue
      }
      if (c === "(") depth++
      else if (c === ")" && --depth === 0) {
        if (!s.startsWith("\\b", i + 1)) return null
        return { body: s.slice(3, i).replace(/^\?:/, ""), rest: s.slice(i + 3) }
      }
    }
    return null
  }
  return null
}

const NEAR = "[^.!?\\n]{0,"

export function hintForm(pattern: string): HintForm {
  const f = guessForm(pattern)
  return f.kind !== "pattern" && hintPattern(f) !== pattern ? { kind: "pattern", pattern } : f
}

function guessForm(pattern: string): HintForm {
  const whole = boundedGroup(pattern)
  if (whole && whole.rest === "") {
    const phrases = phraseList(whole.body)
    if (phrases) return { kind: "phrases", phrases, whole: true }
  }
  if (whole && whole.rest.startsWith(NEAR)) {
    const m = /^\[\^\.!\?\\n\]\{0,(\d+)\}(.*)$/.exec(whole.rest)
    const second = m ? boundedGroup(m[2]) : null
    if (m && second && second.rest === "") {
      const a = phraseList(whole.body)
      const b = phraseList(second.body)
      if (a && b) return { kind: "near", first: a, second: b, within: Number(m[1]) }
    }
  }
  if (!pattern.startsWith("\\b") && pattern.startsWith("(") && pattern.endsWith(")")) {
    const inner = pattern.slice(1, -1).replace(/^\?:/, "")
    const phrases = splitAlternatives(inner) ? phraseList(inner) : null
    if (phrases) return { kind: "phrases", phrases, whole: false }
  }
  return { kind: "pattern", pattern }
}

const group = (phrases: string[]) => `(${phrases.filter((p) => p.trim()).map(phrasePattern).join("|")})`

export function hintPattern(form: HintForm): string {
  if (form.kind === "pattern") return form.pattern
  if (form.kind === "phrases") {
    const g = group(form.phrases)
    return form.whole ? `\\b${g}\\b` : g
  }
  return `\\b${group(form.first)}\\b${NEAR}${Math.max(1, Math.round(form.within))}}\\b${group(form.second)}\\b`
}

export function formReady(form: HintForm): boolean {
  if (form.kind === "pattern") return form.pattern.trim() !== ""
  if (form.kind === "phrases") return form.phrases.some((p) => p.trim())
  return form.first.some((p) => p.trim()) && form.second.some((p) => p.trim())
}

export function hintSummary(pattern: string): string {
  const f = hintForm(pattern)
  const list = (xs: string[]) => (xs.length > 4 ? `${xs.slice(0, 4).map((x) => `"${x}"`).join(", ")} +${xs.length - 4}` : xs.map((x) => `"${x}"`).join(", "))
  if (f.kind === "phrases") return `Any of ${list(f.phrases)}`
  if (f.kind === "near") return `${list(f.first)} then ${list(f.second)} within ${f.within} characters`
  return "Pattern"
}

export interface Match {
  start: number
  end: number
  hint: number
}

export function matchesIn(text: string, hints: string[]): { matches: Match[]; errors: Record<number, string> } {
  const matches: Match[] = []
  const errors: Record<number, string> = {}
  hints.forEach((h, i) => {
    if (!h.trim()) return
    let re: RegExp
    try {
      re = new RegExp(compilePythonRegex(h).source, "giu")
    } catch (e) {
      errors[i] = (e as Error).message.replace(/^Invalid regular expression: /, "")
      return
    }
    for (const m of text.matchAll(re)) {
      if (!m[0]) continue
      matches.push({ start: m.index!, end: m.index! + m[0].length, hint: i })
      if (matches.length > 2000) break
    }
  })
  matches.sort((a, b) => a.start - b.start || b.end - a.end)
  return { matches, errors }
}

export const TEXT_FIELDS = [
  "title", "company_profile", "description", "requirements", "benefits", "location", "department",
  "salary_range", "employment_type", "required_experience", "required_education", "industry", "function",
] as const
export const BOOL_FIELDS = ["telecommuting", "has_company_logo", "has_questions"] as const

export const FIELD_LABEL: Record<string, string> = {
  title: "Job title",
  company_profile: "Company profile",
  description: "Description",
  requirements: "Requirements",
  benefits: "Benefits",
  location: "Location",
  department: "Department",
  salary_range: "Salary range",
  employment_type: "Employment type",
  required_experience: "Required experience",
  required_education: "Required education",
  industry: "Industry",
  function: "Job function",
  telecommuting: "Remote job",
  has_company_logo: "Has a company logo",
  has_questions: "Has screening questions",
}

export const isBoolField = (f: string): boolean => (BOOL_FIELDS as readonly string[]).includes(f)

export type Condition = "empty" | "filled" | "equals" | "yes" | "no"

export const CONDITION_LABEL: Record<Condition, string> = {
  empty: "is empty",
  filled: "is filled in",
  equals: "is exactly",
  yes: "is yes",
  no: "is no",
}

export function conditionsFor(field: string): Condition[] {
  return isBoolField(field) ? ["yes", "no"] : ["empty", "filled", "equals"]
}

export function conditionOf(f: FieldHintValue): Condition {
  if (f.empty === true) return "empty"
  if (f.empty === false) return "filled"
  if (f.equals === true) return "yes"
  if (f.equals === false) return "no"
  return "equals"
}

export function withCondition(f: FieldHintValue, c: Condition, text?: string): FieldHintValue {
  switch (c) {
    case "empty":
      return { field: f.field, empty: true, equals: null }
    case "filled":
      return { field: f.field, empty: false, equals: null }
    case "yes":
      return { field: f.field, empty: null, equals: true }
    case "no":
      return { field: f.field, empty: null, equals: false }
    case "equals":
      return { field: f.field, empty: null, equals: text ?? (typeof f.equals === "string" ? f.equals : "") }
  }
}

export function withField(f: FieldHintValue, field: string): FieldHintValue {
  const c = conditionOf(f)
  return withCondition({ ...f, field }, conditionsFor(field).includes(c) ? c : conditionsFor(field)[0])
}

export function fieldCheckFires(posting: Json, f: FieldHintValue): boolean | null {
  const value = posting?.[f.field]
  if (value === null || value === undefined) return null
  if (f.empty !== null && f.empty !== undefined) return !String(value || "").trim() === f.empty
  if (typeof f.equals === "boolean") return Boolean(value) === f.equals
  if (typeof f.equals === "string") return String(value || "").trim().toLowerCase() === f.equals.trim().toLowerCase()
  return false
}

export function fieldCheckText(f: FieldHintValue): string {
  const c = conditionOf(f)
  return `${FIELD_LABEL[f.field] ?? f.field} ${CONDITION_LABEL[c]}${c === "equals" ? ` "${f.equals ?? ""}"` : ""}`
}

export function nextSectionId(sections: SectionValue[]): string {
  const n = Math.max(0, ...sections.map((s) => Number(/(\d+)/.exec(s.id)?.[1] || 0)))
  return `§${n + 1}`
}

export function emptySection(sections: SectionValue[]): SectionValue {
  return { id: nextSectionId(sections), title: "", text: "", alone: "NEEDS_REVIEW", hints: [], field_hints: [] }
}

export function labelFor(sections: SectionValue[], applied: Set<string>): "ALLOWED" | "VIOLATING" | "NEEDS_REVIEW" {
  const hit = sections.filter((s) => applied.has(s.id))
  if (!hit.length) return "ALLOWED"
  if (hit.some((s) => s.alone === "VIOLATING") || hit.length >= 2) return "VIOLATING"
  return "NEEDS_REVIEW"
}

export interface FieldProblem {
  loc: Array<string | number>
  message: string
}

export type StepKey = "basics" | "sections" | "decision" | "edge" | "review"

export function stepOfLoc(loc: Array<string | number>): StepKey {
  const top = loc[0]
  if (top === "title" || top === "changelog") return "basics"
  if (top === "sections") return "sections"
  if (top === "decision") return "decision"
  if (top === "edge_cases") return "edge"
  return "review"
}

export const locKey = (loc: Array<string | number>): string => loc.join(".")

export function problemsAt(problems: FieldProblem[], ...prefix: Array<string | number>): FieldProblem[] {
  const p = locKey(prefix)
  return problems.filter((x) => {
    const k = locKey(x.loc)
    return k === p || k.startsWith(`${p}.`)
  })
}

export function hintIndexOf(p: FieldProblem): number | null {
  if (typeof p.loc[3] === "number" && p.loc[2] === "hints") return p.loc[3] as number
  const m = /\bhint (\d+):/.exec(p.message)
  return m ? Number(m[1]) : null
}

export function plainMessage(msg: string): string {
  return msg.replace(/^Value error, /, "").replace(/^hint \d+: /, "")
}
