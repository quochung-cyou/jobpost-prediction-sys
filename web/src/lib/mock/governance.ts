import { ApiError, type Json } from "../api"
import { compilePythonRegex, diff, isGlobalChange } from "../policy"
import type { MockServer } from "./server"

const SELECTING_MS = 900
const UNFINISHED = ["selecting", "running", "paused"]
const SCOPES = ["affected", "all"]
const SUMMARY_KEYS = ["id", "policy_version", "scope", "selected", "done", "changed", "failed", "status", "trigger", "created_by", "started_at",
  "finished_at", "selection_done", "previous_version"]

const nowIso = (): string => new Date().toISOString().replace(/\.\d+Z$/, "Z")
const missingItem = (code: string, message: string, extra: Json = {}): Json => ({ code, message, ...extra })

function refuse(status: number, code: string, message: string, extra: Json = {}): ApiError {
  const detail = { code, message, ...extra }
  return new ApiError(status, detail, { detail })
}

const TEXT_FIELDS = ["title", "company_profile", "description", "requirements", "benefits"]

function matchCopy(text: string): string {
  if (/^[\x00-\x7f]*$/.test(text)) return text
  return Array.from(text, (ch) => (/[\uD800-\uDFFF]/.test(ch) ? "\uFFFD" : ch.normalize("NFKC").toLowerCase())).join("")
}

function hintsFire(policy: Json, sections: Set<string>, posting: Json): boolean {
  if (!posting) return false
  return policy.sections.some((s: Json) => sections.has(s.id) && (
    (s.hints || []).some((pat: string) => TEXT_FIELDS.some((f) => typeof posting[f] === "string" && posting[f] && compilePythonRegex(pat).test(matchCopy(posting[f]))))
    || (s.field_hints || []).some((fh: Json) => {
      const value = posting[fh.field]
      if (value === null || value === undefined) return false
      if (fh.empty !== null && fh.empty !== undefined && (String(value ?? "").trim() === "") !== fh.empty) return false
      if (fh.equals !== null && fh.equals !== undefined && value !== fh.equals) return false
      return (fh.empty !== null && fh.empty !== undefined) || (fh.equals !== null && fh.equals !== undefined)
    })))
}

export class Governance {
  s: MockServer
  relabels = new Map<number, Json>()
  nextRelabel = 43
  chunkSize: number
  errorMaxShare: number

  constructor(server: MockServer, seeded: Json) {
    this.s = server
    this.chunkSize = seeded?.chunk_size || 1000
    this.errorMaxShare = seeded?.breaker?.error_max_share ?? 0.01
    if (seeded?.id) {
      this.relabels.set(Number(seeded.id), { ...structuredClone(seeded), _t0: Date.now(), _done0: seeded.done, _rate: 0.15, _changes: null })
    }
  }

  problems(run: Json): Json[] {
    const ref = { dry_run_id: run.id }
    const out: Json[] = []
    if (run.status !== "done") {
      out.push(missingItem("dry_run_unfinished", `the dry run is ${run.status} (${run.done + (run.failed || 0)} of ${run.total})`, { ...ref, status: run.status }))
    }
    const errors = run.item_errors || { items_with_errors: 0, failed: run.failed || 0 }
    if (errors.items_with_errors || errors.failed) {
      out.push(missingItem("dry_run_errors", `${errors.items_with_errors} items carry errors and ${errors.failed} failed; publish needs zero in every tier`,
        { ...ref, item_errors: errors }))
    }
    return out
  }

  evidence(row: Json): [Json, Json[]] {
    const runs = [...this.s.dryRuns.keys()].sort((a, b) => b - a).map((id) => this.s.getDryRun(id))
      .filter((r) => r.policy_version === row.version && r.policy_hash === row.content_hash)
    const clean = runs.find((r) => !this.problems(r).length)
    if (clean) return [clean, []]
    if (runs.length) return [runs[0], this.problems(runs[0])]
    return [null, [missingItem("dry_run", "no dry run of this content yet: start one (POST /v1/policies/{version}/dry-run)")]]
  }

  gate(version: string, q: Json = {}): Json {
    const row = this.s.getPolicy(version)
    const listed = this.s.summaries.find((s) => s.version === version) || {}
    const [run, missing] = this.evidence(row)
    const summary = run ? {
      dry_run_id: run.id, sample: run.sample, status: run.status, total: run.total, done: run.done, failed: run.failed,
      population: run.population ?? null, relabel_spec: run.relabel_spec ?? null, baseline_version: run.baseline_version,
      created_by: run.created_by ?? null, created_at: run.created_at, finished_at: run.finished_at, item_errors: run.item_errors ?? null,
      cost_usd: run.cost_usd,
    } : null
    const relabel = q.relabel === "none" ? null : { since_days: Number(q.since_days ?? 30), scope: q.scope ?? "affected", force: q.force === true || q.force === "true" }
    return {
      version, status: row.status, content_hash: row.content_hash, authors: listed.authors ?? (listed.created_by ? [listed.created_by] : []),
      updated_by: listed.updated_by ?? null, active_version: this.s.activeVersion() ?? null, relabel,
      rule: "a finished dry run of exactly this content, with no failed items and no item errors",
      dry_run: summary, missing, ready: row.status !== "published" && !missing.length,
    }
  }

  spec(raw: Json, loc: Json[]): Json {
    const since = Number(raw?.since_days ?? 30)
    const scope = raw?.scope ?? "affected"
    const errors: Json[] = []
    if (!(since > 0)) errors.push({ loc: [...loc, "since_days"], msg: "Input should be greater than 0", type: "greater_than" })
    else if (since > 3650) errors.push({ loc: [...loc, "since_days"], msg: "Input should be less than or equal to 3650", type: "less_than_equal" })
    if (!SCOPES.includes(scope)) errors.push({ loc: [...loc, "scope"], msg: "Input should be 'affected' or 'all'", type: "literal_error" })
    if (errors.length) throw new ApiError(422, errors)
    return { since_days: since, scope, force: raw?.force === true }
  }

  publish(version: string, body: Json): Json {
    const b = body && typeof body === "object" ? body : {}
    const spec = "relabel" in b && b.relabel === null ? null : this.spec(b.relabel || {}, ["body", "relabel"])
    const row = this.s.getPolicy(version)
    if (row.status === "published") throw refuse(409, "already_published", `policy ${version} is already published`)
    const [evidence, missing] = this.evidence(row)
    if (missing.length) throw refuse(409, "dry_run_required", `publishing ${version} needs a clean dry run of its current content`, { missing })
    const { stamp, previous } = this.s.publishVersion(version)
    const superseded: number[] = []
    for (const [id, r] of this.relabels) {
      this.advance(r)
      if (UNFINISHED.includes(r.status)) {
        Object.assign(r, { status: "superseded", finished_at: stamp })
        superseded.push(id)
      }
    }
    const job = spec ? this.start(spec, "publish", previous, evidence) : null
    return {
      version, published_at: stamp, previous_version: previous, relabel_job_id: job?.id ?? null, relabel_status: job ? "selecting" : null,
      selected: 0, scope: spec?.scope ?? null, superseded_relabels: superseded,
    }
  }

  selection(version: string, spec: Json): Json {
    const p = this.s.getPolicy(version)
    const reasons: Record<string, number> = { label: 0, cited: 0, hint: 0, hint_new: 0, global_change: 0, scope_all: 0, failed: 0, in_flight: 0 }
    const byVersion: Record<string, number> = {}
    const reasonOf: Record<string, string> = {}
    let scope = spec.scope
    for (const r of this.s.labels) {
      byVersion[r.policy_version] = (byVersion[r.policy_version] || 0) + 1
      if (r.policy_version === version && !spec.force) continue
      const d = diff(this.s.getPolicy(r.policy_version), p)
      const touched = new Set([...d.added, ...d.changed])
      const take = (reason: string) => { reasons[reason]++; reasonOf[r.job_id] = reason }
      if (scope === "all") take("scope_all")
      else if (isGlobalChange(d)) { take("global_change"); scope = "mixed" }
      else if (r.effective_label !== "ALLOWED") take("label")
      else if (r.policy_sections.some((s: Json) => touched.has(s))) take("cited")
      else if ((this.s.postings[r.job_id]?.result?.signals || []).some((x: Json) => touched.has(x.section))) take("hint")
      else if (touched.size && hintsFire(p, touched, this.s.postings[r.job_id]?.posting)) take("hint_new")
    }
    if (scope === "mixed" && reasons.label + reasons.cited + reasons.hint === 0) scope = "all"
    const ids = Object.keys(reasonOf)
    return { ids, reasonOf, selected: ids.length, reasons, scope, window_total: this.s.labels.length, by_version: byVersion }
  }

  start(spec: Json, trigger: string, previous: string | null, run: Json | null): Json {
    const version = this.s.activeVersion()
    const sel = this.selection(version, spec)
    const changes = (run?.changed || []).filter((c: Json) => c.job_id in sel.reasonOf).map((c: Json) => ({ ...c, reason: sel.reasonOf[c.job_id] }))
    const id = this.nextRelabel++
    const t = Date.now()
    const job = {
      id, relabel_job_id: id, policy_version: version, previous_version: previous, scope: sel.scope, scope_requested: spec.scope,
      since_days: spec.since_days, force: spec.force, selected: sel.selected, done: 0, changed: 0, failed: 0, skipped: 0, status: "selecting",
      trigger, created_by: this.s.who(), started_at: nowIso(), finished_at: null,
      selection: { window_total: sel.window_total, reasons: sel.reasons, by_version: sel.by_version }, transitions: {}, sample_changes: [],
      aborted_by: null, resumed_by: null, selection_done: true, chunk_size: this.chunkSize, chunks: Math.max(1, Math.ceil(sel.selected / this.chunkSize)),
      chunks_passed: 0, breaker: { error_max_share: this.errorMaxShare, trips: 0, from_chunk: 1, paused_at: null, paused_reason: null, detail: null },
      _selectUntil: t + SELECTING_MS, _t0: t + SELECTING_MS, _done0: 0, _rate: Math.max(1, sel.selected / 12), _changes: changes,
    }
    this.relabels.set(id, job)
    return job
  }

  advance(r: Json): void {
    const t = Date.now()
    if (r.status === "selecting" && t >= r._selectUntil) r.status = "running"
    if (r.status !== "running") return
    const todo = r.selected - r.failed
    r.done = Math.min(todo, Math.max(r.done, Math.floor(r._done0 + ((t - r._t0) / 1000) * r._rate)))
    if (r._changes) {
      const made = r._changes.slice(0, todo ? Math.round((r._changes.length * r.done) / todo) : 0)
      const transitions: Record<string, number> = {}
      for (const c of made) transitions[`${c.old_label}->${c.new_label}`] = (transitions[`${c.old_label}->${c.new_label}`] || 0) + 1
      r.changed = made.length
      r.transitions = transitions
      r.sample_changes = made.slice(-50).reverse().map((c: Json) => ({
        job_id: c.job_id, title: this.s.postings[c.job_id]?.posting?.title || "", reason: c.reason, old_label: c.old_label, new_label: c.new_label,
        old_sections: c.old_sections, new_sections: c.new_sections,
      }))
    }
    if (r.done >= todo) Object.assign(r, { status: "done", finished_at: r.finished_at || nowIso() })
  }

  job(id: Json): Json {
    const r = this.relabels.get(Number(id))
    if (!r) throw new ApiError(404, `relabel job ${id} not found`)
    this.advance(r)
    return r
  }

  status(id: Json): Json {
    const r = this.job(id)
    const { _selectUntil, _t0, _done0, _rate, _changes, ...out } = r
    const selecting = r.status === "selecting"
    const finished = r.done + r.failed
    const passed = r.status === "done" ? r.chunks : r.status === "paused" ? r.breaker.from_chunk - 1
      : Math.min(r.chunks, Math.max(r.breaker.from_chunk - 1, Math.floor(finished / r.chunk_size)))
    return { ...structuredClone(out), selected: selecting ? 0 : r.selected, selection_done: !selecting, chunks: selecting ? 0 : r.chunks, chunks_passed: selecting ? 0 : passed }
  }

  list(): Json[] {
    return [...this.relabels.keys()].sort((a, b) => b - a).map((id) => {
      const s = this.status(id)
      return { ...Object.fromEntries(SUMMARY_KEYS.map((k) => [k, s[k] ?? null])), trips: s.breaker.trips, paused_reason: s.breaker.paused_reason }
    })
  }

  manual(body: Json): Json {
    const active = this.s.activeVersion()
    if (!active) throw refuse(409, "no_active_policy", "no published policy")
    if (body?.policy_version && body.policy_version !== active) {
      throw refuse(409, "not_active", `re-labels run under the published policy (${active}); publish ${body.policy_version} first`)
    }
    const spec = this.spec(body || {}, ["body"])
    const job = this.start(spec, "manual", null, null)
    return { relabel_job_id: job.id, status: "selecting", selected: 0, scope: spec.scope, policy_version: active }
  }

  resume(id: Json): Json {
    const r = this.job(id)
    if (r.status !== "paused") throw refuse(409, "relabel_state", `re-label ${id} is ${r.status}, not paused`)
    const from = (r.breaker.detail?.chunk || 0) + 1
    Object.assign(r, { status: "running", resumed_by: this.s.who(), _t0: Date.now(), _done0: r.done })
    r.breaker = { ...r.breaker, from_chunk: from }
    return { ...this.status(id), resume: { requeued: 0, from_chunk: from } }
  }

  abort(id: Json): Json {
    const r = this.job(id)
    if (!UNFINISHED.includes(r.status)) throw refuse(409, "relabel_state", `re-label ${id} is ${r.status}; only an unfinished re-label can be aborted`)
    Object.assign(r, { status: "aborted", finished_at: nowIso(), aborted_by: this.s.who() })
    return { relabel_id: Number(id), status: "aborted", relabel: this.status(id) }
  }

  queueDepth(): number {
    let n = 0
    for (const id of this.relabels.keys()) {
      const r = this.job(id)
      if (r.status === "running") n += r.selected - r.done - r.failed
    }
    return n
  }
}
