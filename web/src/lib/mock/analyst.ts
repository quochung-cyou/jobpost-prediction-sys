import { ApiError, type Json } from "../api"
import type { MockServer } from "./server"

const LABELS = ["VIOLATING", "ALLOWED", "NEEDS_REVIEW"]
const SECTION_MATCH = ["any", "all"]
const SORTS = ["newest", "oldest", "recently_labeled", "confidence_asc", "confidence_desc", "risk_desc", "risk_asc", "review_first"]
const STABLE_SORTS = ["newest", "oldest"]
const FILTER_KEYS = ["label", "q", "section", "section_match"]
const FACETS: Record<string, string[]> = { label: ["label"], section: ["section", "section_match"] }
const MAX_Q = 200
const MAX_NOTE = 4000
const MAX_HASH = 64

interface Filter {
  label?: string[]
  section?: string[]
  section_match: string
  q?: string
}

const pyList = (xs: Json[]): string => `[${xs.map((x) => `'${x}'`).join(", ")}]`
const invalid = (loc: Json[], msg: string, type = "value_error"): ApiError => new ApiError(422, [{ loc, msg, type }])
const conflict = (status: number, code: string, message: string, info: Json = {}): ApiError => new ApiError(status, { code, message, ...info })
const words = (s: Json): string => String(s).toLowerCase().replace(/[^\p{L}\p{N}]+/gu, " ")
const byCode = (a: string, b: string): number => (a < b ? -1 : a > b ? 1 : 0)

function fingerprint(value: Json): string {
  let h = 0x811c9dc5
  for (const ch of JSON.stringify(value)) h = Math.imul(h ^ (ch.codePointAt(0) as number), 16777619) >>> 0
  return h.toString(16).padStart(8, "0")
}

export class Analyst {
  s: MockServer

  constructor(server: MockServer) {
    this.s = server
  }

  row(jobId: string): Json {
    return this.s.labels.find((r) => r.job_id === jobId) || null
  }

  posting(jobId: string): Json {
    const p = this.s.postings[jobId]
    if (!p) throw new ApiError(404, `posting '${jobId}' not found`)
    return p
  }

  normalize(raw: Json): Record<string, string[]> {
    const out: Record<string, string[]> = {}
    for (const [key, value] of Object.entries<Json>(raw || {})) {
      let vals = (Array.isArray(value) ? value : [value]).filter((v) => v !== null && v !== undefined).map(String)
      if (key === "label" || key === "section") vals = vals.flatMap((v) => v.split(","))
      vals = vals.map((v) => v.trim()).filter(Boolean)
      if (vals.length) (out[key] ||= []).push(...vals)
    }
    return out
  }

  parse(raw: Json, extra: string[]): [Filter, Record<string, string[]>] {
    const data = this.normalize(raw)
    const errors: Json[] = []
    const err = (key: string, msg: string, type = "value_error") => errors.push({ loc: ["query", key], msg, type })
    for (const key of Object.keys(data).sort()) {
      if (FILTER_KEYS.includes(key) || extra.includes(key)) continue
      err(key, `unknown parameter '${key}'; filters are ${pyList(FILTER_KEYS)}${extra.length ? `, plus ${pyList([...extra].sort())}` : ""}`, "extra_forbidden")
    }
    const single = (key: string): string | undefined => {
      const vals = data[key] || []
      if (vals.length > 1) err(key, `${key} takes one value, got ${vals.length}`, "too_long")
      return vals[0]
    }
    const f: Filter = { section_match: "any" }
    const labels = [...new Set(data.label || [])]
    const badLabels = labels.filter((v) => !LABELS.includes(v))
    if (badLabels.length) err("label", `label must be one of ${pyList(LABELS)}; got ${pyList(badLabels)}`, "enum")
    if (labels.length) f.label = labels.filter((v) => LABELS.includes(v))
    const sections = [...new Set(data.section || [])]
    if (sections.length) {
      const known = new Set(Object.values<Json>(this.s.policies).flatMap((p) => p.sections.map((s: Json) => s.id)))
      const unknown = sections.filter((s) => !known.has(s))
      if (unknown.length) err("section", `unknown sections ${pyList(unknown)}: no stored policy version has them`)
      f.section = sections
    }
    const match = single("section_match")
    if (match !== undefined && !SECTION_MATCH.includes(match)) err("section_match", `section_match must be one of ${pyList(SECTION_MATCH)}`, "enum")
    else if (match) f.section_match = match
    const q = single("q")
    if (q !== undefined && q.length > MAX_Q) err("q", `q is at most ${MAX_Q} characters`, "too_long")
    else if (q) f.q = q
    if (errors.length) throw new ApiError(422, errors)
    return [f, Object.fromEntries(extra.filter((k) => data[k]).map((k) => [k, data[k]]))]
  }

  canonical(f: Filter): Json {
    const out: Json = {}
    if (f.label?.length) out.label = [...f.label].sort(byCode)
    if (f.q) out.q = f.q
    if (f.section?.length) {
      out.section = [...f.section].sort(byCode)
      if (f.section_match !== "any") out.section_match = f.section_match
    }
    return out
  }

  matches(r: Json, f: Filter, skip: string[] = []): boolean {
    if (f.label && !skip.includes("label") && !f.label.includes(r.label)) return false
    if (f.section && !skip.includes("section")) {
      const has = (s: string) => r.policy_sections.includes(s)
      const all = f.section_match === "all" && !skip.includes("section_match")
      if (all ? !f.section.every(has) : !f.section.some(has)) return false
    }
    if (f.q) {
      const p = this.s.postings[r.job_id]?.posting || {}
      const qs = f.q.toLowerCase().split(/\s+/).filter(Boolean)
      const hay = ` ${words([p.title, p.company_profile, p.description].join(" "))}`
      const exactId = qs.length === 1 && qs[0] === String(r.job_id).toLowerCase()
      if (!exactId && !qs.every((w) => hay.includes(` ${words(w).trim()}`))) return false
    }
    return true
  }

  sortRows(rows: Json[], sort: string): Json[] {
    const tie = (x: Json, y: Json): number => y.received_at.localeCompare(x.received_at) || y.job_id.localeCompare(x.job_id, "en", { numeric: true })
    const by = ({
      newest: (x: Json, y: Json) => y.received_at.localeCompare(x.received_at) || tie(x, y),
      oldest: (x: Json, y: Json) => x.received_at.localeCompare(y.received_at) || -tie(x, y),
      recently_labeled: (x: Json, y: Json) => y.labeled_at.localeCompare(x.labeled_at) || tie(x, y),
      confidence_asc: (x: Json, y: Json) => x.confidence - y.confidence || -tie(x, y),
      confidence_desc: (x: Json, y: Json) => y.confidence - x.confidence || tie(x, y),
      risk_desc: (x: Json, y: Json) => (y.risk_score ?? -1) - (x.risk_score ?? -1) || tie(x, y),
      risk_asc: (x: Json, y: Json) => (x.risk_score ?? -1) - (y.risk_score ?? -1) || -tie(x, y),
      review_first: (x: Json, y: Json) => Number(y.label === "NEEDS_REVIEW") - Number(x.label === "NEEDS_REVIEW") || y.received_at.localeCompare(x.received_at) || tie(x, y),
    } as Record<string, (x: Json, y: Json) => number>)[sort]
    return rows.slice().sort(by)
  }

  list(q: Json): Json {
    const [f, extra] = this.parse(q, ["sort", "limit", "cursor"])
    const one = (key: string): string | undefined => {
      const vals = extra[key] || []
      if (vals.length > 1) throw invalid(["query", key], `${key} takes one value`)
      return vals[0]
    }
    const sort = one("sort") || "newest"
    if (!SORTS.includes(sort)) throw invalid(["query", "sort"], `sort must be one of ${pyList(SORTS)}`, "enum")
    const rawLimit = one("limit") || "50"
    if (!/^\d+$/.test(rawLimit) || Number(rawLimit) < 1 || Number(rawLimit) > 200) {
      throw invalid(["query", "limit"], "limit must be an integer from 1 to 200", "int_parsing")
    }
    const limit = Number(rawLimit)
    const key = fingerprint([sort, this.canonical(f)])
    const cursor = one("cursor")
    let start = 0
    if (cursor) {
      const m = /^k\.(\d+)\.([0-9a-f]+)$/.exec(cursor)
      if (!m) throw invalid(["query", "cursor"], "invalid cursor")
      if (m[2] !== key) throw invalid(["query", "cursor"], "this cursor belongs to a different sort or filter; start again without a cursor")
      start = Number(m[1])
    }
    const rows = this.sortRows(this.s.labels.filter((r) => this.matches(r, f)), sort)
    const next = start + limit < rows.length ? `k.${start + limit}.${key}` : null
    return { items: rows.slice(start, start + limit), next_cursor: next, sort, stable: STABLE_SORTS.includes(sort) }
  }

  facets(q: Json): Json {
    const [f, extra] = this.parse(q, ["facets"])
    const asked = (extra.facets || []).flatMap((v) => v.split(",")).map((x) => x.trim()).filter(Boolean)
    const names = asked.length ? asked : Object.keys(FACETS)
    const bad = names.filter((n) => !FACETS[n])
    if (bad.length) throw invalid(["query", "facets"], `unknown facets ${pyList(bad)}; facets are ${pyList(Object.keys(FACETS))}`, "enum")
    const out: Json = {}
    for (const name of names) {
      const counts: Record<string, number> = {}
      for (const r of this.s.labels) {
        if (!this.matches(r, f, FACETS[name])) continue
        for (const k of name === "section" ? r.policy_sections : [r.label]) counts[k] = (counts[k] || 0) + 1
      }
      out[name] = Object.fromEntries(Object.entries(counts).sort(([k1, n1], [k2, n2]) => n2 - n1 || byCode(k1, k2)))
    }
    return { total: this.s.labels.filter((r) => this.matches(r, f)).length, facets: out, filter: this.canonical(f) }
  }

  review(jobId: string, body: Json): Json {
    const b = body && typeof body === "object" ? body : {}
    const errors: Json[] = []
    const push = (field: string, msg: string, type: string) => errors.push({ loc: ["body", field], msg, type })
    if (b.decision === undefined) push("decision", "Field required", "missing")
    else if (!LABELS.includes(b.decision)) push("decision", "Input should be 'VIOLATING', 'ALLOWED' or 'NEEDS_REVIEW'", "enum")
    if (b.sections !== undefined && !(Array.isArray(b.sections) && b.sections.every((s: Json) => typeof s === "string"))) {
      push("sections", "Input should be a valid list of strings", "list_type")
    }
    if (b.note !== undefined && typeof b.note !== "string") push("note", "Input should be a valid string", "string_type")
    else if ((b.note || "").length > MAX_NOTE) push("note", `String should have at most ${MAX_NOTE} characters`, "string_too_long")
    if (b.label_id === undefined) push("label_id", "Field required", "missing")
    else if (!Number.isInteger(b.label_id)) push("label_id", "Input should be a valid integer", "int_type")
    if (b.content_hash === undefined) push("content_hash", "Field required", "missing")
    else if (typeof b.content_hash !== "string") push("content_hash", "Input should be a valid string", "string_type")
    else if (!b.content_hash.length) push("content_hash", "String should have at least 1 character", "string_too_short")
    else if (b.content_hash.length > MAX_HASH) push("content_hash", `String should have at most ${MAX_HASH} characters`, "string_too_long")
    if (errors.length) throw new ApiError(422, errors)
    const decision: string = b.decision
    const sections: string[] = b.sections || []
    const note: string = b.note || ""
    if (decision === "VIOLATING" && !sections.length) throw invalid(["body", "sections"], "a VIOLATING decision must cite a section")
    const p = this.s.postings[jobId]
    if (!p?.result) throw conflict(404, "not_found", `no label for posting '${jobId}'`, { job_id: jobId })
    const res = p.result
    if (b.label_id !== res.label_id) {
      throw conflict(409, "label_moved", `the label you reviewed (${b.label_id}) is no longer current; reload the posting (current label ${res.label_id})`,
        { job_id: jobId, reviewed_label_id: b.label_id, current_label_id: res.label_id, current_model_label: res.label, labeled_at: res.labeled_at })
    }
    if (b.content_hash !== p.content_hash) {
      throw conflict(409, "content_changed", "the posting was edited after you opened it; reload it",
        { job_id: jobId, reviewed_content_hash: b.content_hash, current_content_hash: p.content_hash })
    }
    const known = this.s.policies[res.policy_version]?.sections.map((s: Json) => s.id) || []
    const unknown = sections.filter((s) => !known.includes(s))
    if (unknown.length) throw invalid(["body", "sections"], `unknown sections ${pyList(unknown)} for policy ${res.policy_version}`)
    const overturn = decision !== res.label
    if (overturn && !note.trim()) throw invalid(["body", "note"], `overturning the ${res.label} label needs a note: say why the decision is ${decision}`)
    const review = {
      id: ++this.s.nextReview, job_id: jobId, label_id: res.label_id, model_label: res.label, decision, sections, note,
      outcome: overturn ? "overturned" : "confirmed", reviewer: this.s.who(), created_at: this.s.now(),
    }
    p.review = review
    p.reviews = [review, ...(p.reviews || [])]
    p.final_label = decision
    const row = this.row(jobId)
    if (row) {
      Object.assign(row, { review_status: review.outcome, effective_label: decision, effective_sections: [...new Set(sections)], last_reviewed_at: review.created_at })
    }
    return review
  }
}
