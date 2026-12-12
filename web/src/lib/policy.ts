import type { Json } from "./api"
import { YamlDate } from "./yaml"

export interface FieldHint {
  field: string
  empty: boolean | null
  equals: Json
}

export interface Section {
  id: string
  title: string
  text: string
  alone: string
  hints: string[]
  field_hints: FieldHint[]
}

export interface Policy {
  policy_id?: string
  version: string
  parent_version?: string | null
  title: string
  status?: string
  created_at?: string | null
  published_at?: string | null
  changelog?: string
  decision: string
  sections: Section[]
  edge_cases?: string[]
  [key: string]: Json
}

export interface PolicyDiff {
  old: string
  new: string
  added: string[]
  removed: string[]
  changed: string[]
  decision_changed: boolean
  edge_cases_changed: boolean
}

export interface PydanticError {
  type: string
  loc: Array<string | number>
  msg: string
  input: Json
}

export interface WordOp {
  op: "same" | "add" | "del"
  text: string
}

export function sectionMap(policy: Json): Record<string, Json> {
  const m: Record<string, Json> = {}
  for (const s of policy?.sections || []) m[s.id] = s
  return m
}

export function sectionTitles(policy: Json): Record<string, string> {
  const m: Record<string, string> = {}
  for (const s of policy?.sections || []) m[s.id] = s.title
  return m
}

export function render(p: Json): string {
  const lines: string[] = [`${p.title.toUpperCase()}, ${p.version}`, "", p.decision.trim(), ""]
  for (const s of p.sections) lines.push(`${s.id} ${s.title}`, s.text.trim(), "")
  if (p.edge_cases?.length) {
    lines.push("Edge cases")
    for (const e of p.edge_cases) lines.push(`- ${e.trim()}`)
  }
  return lines.join("\n").trim() + "\n"
}

function sectionDump(s: Json): string {
  return JSON.stringify({
    id: s.id, title: s.title, text: s.text, alone: s.alone || "VIOLATING", hints: s.hints || [],
    field_hints: (s.field_hints || []).map((f: Json) => ({ field: f.field, empty: f.empty ?? null, equals: f.equals ?? null })),
  })
}

export function diff(oldP: Json, newP: Json): PolicyDiff {
  const o = sectionMap(oldP)
  const n = sectionMap(newP)
  const strip = (xs: Json) => (xs || []).map((e: string) => e.trim())
  return {
    old: oldP.version,
    new: newP.version,
    added: Object.keys(n).filter((id) => !(id in o)),
    removed: Object.keys(o).filter((id) => !(id in n)),
    changed: Object.keys(n).filter((id) => id in o && sectionDump(n[id]) !== sectionDump(o[id])),
    decision_changed: oldP.decision.trim() !== newP.decision.trim(),
    edge_cases_changed: JSON.stringify(strip(oldP.edge_cases)) !== JSON.stringify(strip(newP.edge_cases)),
  }
}

export function isGlobalChange(d: Json): boolean {
  return Boolean(d && (d.decision_changed || d.edge_cases_changed || (d.removed && d.removed.length)))
}

export function wordDiff(a: string | null | undefined, b: string | null | undefined): WordOp[] {
  const ta = (a || "").split(/(\s+)/).filter((t) => t !== "")
  const tb = (b || "").split(/(\s+)/).filter((t) => t !== "")
  const n = ta.length
  const m = tb.length
  if (n * m > 400000) return [{ op: "del", text: a as string }, { op: "add", text: b as string }]
  const dp = Array.from({ length: n + 1 }, () => new Uint16Array(m + 1))
  for (let i = n - 1; i >= 0; i--) {
    for (let j = m - 1; j >= 0; j--) dp[i][j] = ta[i] === tb[j] ? dp[i + 1][j + 1] + 1 : Math.max(dp[i + 1][j], dp[i][j + 1])
  }
  const out: WordOp[] = []
  const push = (op: WordOp["op"], text: string) => {
    const last = out[out.length - 1]
    if (last && last.op === op) last.text += text
    else out.push({ op, text })
  }
  let i = 0
  let j = 0
  while (i < n && j < m) {
    if (ta[i] === tb[j]) {
      push("same", ta[i])
      i++
      j++
    } else if (dp[i + 1][j] >= dp[i][j + 1]) {
      push("del", ta[i])
      i++
    } else {
      push("add", tb[j])
      j++
    }
  }
  while (i < n) push("del", ta[i++])
  while (j < m) push("add", tb[j++])
  return out
}

const STATUSES = ["draft", "published", "archived"]
const ALONE = ["VIOLATING", "NEEDS_REVIEW"]

function err(type: string, loc: Array<string | number>, msg: string, input?: Json): PydanticError {
  return { type, loc, msg, input: input === undefined ? null : input }
}

function str(
  v: Json,
  loc: Array<string | number>,
  errors: PydanticError[],
  { required = true, nullable = false }: { required?: boolean; nullable?: boolean } = {},
): Json {
  if (v === undefined) {
    if (required) errors.push(err("missing", loc, "Field required"))
    return undefined
  }
  if (v === null && nullable) return null
  if (typeof v !== "string") {
    errors.push(err("string_type", loc, "Input should be a valid string", v instanceof YamlDate ? v.text : v))
    return undefined
  }
  return v
}

export function compilePythonRegex(pattern: string): RegExp {
  const js = pattern.replace(/\(\?P</g, "(?<").replace(/\(\?P=(\w+)\)/g, "\\k<$1>")
  return new RegExp(js, "iu")
}

export function validate(raw: Json): { errors: PydanticError[]; policy: Json } {
  const errors: PydanticError[] = []
  if (raw === null || typeof raw !== "object" || Array.isArray(raw)) {
    return { errors: [err("model_type", [], "Input should be a valid dictionary or instance of Policy", raw)], policy: null }
  }
  const p: Json = {
    policy_id: str(raw.policy_id, ["policy_id"], errors),
    version: str(raw.version, ["version"], errors),
    parent_version: str(raw.parent_version ?? null, ["parent_version"], errors, { nullable: true }),
    title: str(raw.title, ["title"], errors),
    status: raw.status ?? "draft",
    created_at: str(raw.created_at ?? null, ["created_at"], errors, { nullable: true }),
    published_at: str(raw.published_at ?? null, ["published_at"], errors, { nullable: true }),
    changelog: raw.changelog === undefined ? "" : str(raw.changelog, ["changelog"], errors),
    decision: str(raw.decision, ["decision"], errors),
    sections: [],
    edge_cases: [],
  }
  if (!STATUSES.includes(p.status)) {
    errors.push(err("literal_error", ["status"], "Input should be 'draft', 'published' or 'archived'", p.status))
  }
  if (raw.sections === undefined) errors.push(err("missing", ["sections"], "Field required"))
  else if (!Array.isArray(raw.sections)) errors.push(err("list_type", ["sections"], "Input should be a valid list", raw.sections))
  else {
    raw.sections.forEach((s: Json, i: number) => {
      const loc = ["sections", i]
      if (s === null || typeof s !== "object" || Array.isArray(s)) {
        errors.push(err("model_type", loc, "Input should be a valid dictionary or instance of Section", s))
        return
      }
      const sec: Json = {
        id: str(s.id, [...loc, "id"], errors),
        title: str(s.title, [...loc, "title"], errors),
        text: str(s.text, [...loc, "text"], errors),
        alone: s.alone ?? "VIOLATING",
        hints: [],
        field_hints: [],
      }
      if (!ALONE.includes(sec.alone)) errors.push(err("literal_error", [...loc, "alone"], "Input should be 'VIOLATING' or 'NEEDS_REVIEW'", sec.alone))
      if (s.hints !== undefined && s.hints !== null) {
        if (!Array.isArray(s.hints)) errors.push(err("list_type", [...loc, "hints"], "Input should be a valid list", s.hints))
        else {
          s.hints.forEach((pat: Json, k: number) => {
            if (typeof pat !== "string") {
              errors.push(err("string_type", [...loc, "hints", k], "Input should be a valid string", pat))
              return
            }
            try {
              compilePythonRegex(pat)
              sec.hints.push(pat)
            } catch (e) {
              errors.push(err("value_error", [...loc, "hints", k], `Value error, invalid regex ${JSON.stringify(pat)}: ${(e as Error).message.replace(/^Invalid regular expression: /, "")}`, pat))
            }
          })
        }
      }
      if (s.field_hints !== undefined && s.field_hints !== null) {
        if (!Array.isArray(s.field_hints)) errors.push(err("list_type", [...loc, "field_hints"], "Input should be a valid list", s.field_hints))
        else
          s.field_hints.forEach((fh: Json, k: number) => {
            const floc = [...loc, "field_hints", k]
            if (fh === null || typeof fh !== "object" || Array.isArray(fh)) {
              errors.push(err("model_type", floc, "Input should be a valid dictionary or instance of FieldHint", fh))
              return
            }
            const field = str(fh.field, [...floc, "field"], errors)
            if (fh.empty !== undefined && fh.empty !== null && typeof fh.empty !== "boolean") errors.push(err("bool_type", [...floc, "empty"], "Input should be a valid boolean", fh.empty))
            sec.field_hints.push({ field, empty: fh.empty ?? null, equals: fh.equals ?? null })
          })
      }
      p.sections.push(sec)
    })
    const ids = p.sections.map((s: Json) => s.id)
    if (new Set(ids).size !== ids.length) {
      errors.push(err("value_error", [], `Value error, duplicate section ids in ${p.version}: [${ids.map((x: Json) => `'${x}'`).join(", ")}]`))
    }
  }
  if (raw.edge_cases !== undefined && raw.edge_cases !== null) {
    if (!Array.isArray(raw.edge_cases)) errors.push(err("list_type", ["edge_cases"], "Input should be a valid list", raw.edge_cases))
    else
      raw.edge_cases.forEach((e: Json, k: number) => {
        const v = str(e, ["edge_cases", k], errors)
        if (v !== undefined) p.edge_cases.push(v)
      })
  }
  return { errors, policy: errors.length ? null : p }
}

function pyJson(v: Json): string {
  if (v === null || v === undefined) return "null"
  if (typeof v === "boolean") return v ? "true" : "false"
  if (typeof v === "number") return String(v)
  if (typeof v === "string") return JSON.stringify(v).replace(/[\u0080-\uffff]/g, (c) => `\\u${c.charCodeAt(0).toString(16).padStart(4, "0")}`)
  if (Array.isArray(v)) return `[${v.map(pyJson).join(", ")}]`
  return `{${Object.keys(v).sort().map((k) => `${pyJson(k)}: ${pyJson(v[k])}`).join(", ")}}`
}

export async function contentHash(p: Json): Promise<string> {
  const payload = {
    decision: p.decision,
    sections: p.sections.map((s: Json) => JSON.parse(sectionDump(s))),
    edge_cases: p.edge_cases || [],
  }
  const bytes = new TextEncoder().encode(pyJson(payload))
  if (globalThis.crypto?.subtle) {
    const buf = await crypto.subtle.digest("SHA-256", bytes)
    return Array.from(new Uint8Array(buf)).map((b) => b.toString(16).padStart(2, "0")).join("").slice(0, 16)
  }
  let x = 0x811c9dc5
  for (const b of bytes) x = Math.imul(x ^ b, 0x01000193) >>> 0
  return `fnv-${x.toString(16)}`
}
