import { ApiError, type Json } from "../api"
import { parse, locate, YamlError, dumpPolicy, type Parsed } from "../yaml"
import { render, diff, validate, contentHash, isGlobalChange } from "../policy"
import { Analyst } from "./analyst"
import { Governance } from "./governance"

const FILES = ["labels", "postings", "policies", "policy_versions", "stats", "health", "drift", "relabel", "dry_runs", "meta"]
const LATENCY_MS = 90
const DRY_RUN_SAMPLES = ["dev_val", "recent", "relabel"]
const BASELINES = ["rerun", "stored"]
const DRY_RUN_LIST_KEYS = ["id", "policy_version", "baseline_version", "baseline", "sample", "limit", "total", "done", "failed", "status",
  "created_at", "finished_at"]

export async function createServer(): Promise<MockServer> {
  const base = new URL("mock/", document.baseURI)
  const data: Record<string, Json> = {}
  await Promise.all(
    FILES.map(async (name) => {
      const res = await fetch(new URL(`${name}.json`, base))
      if (!res.ok) throw new Error(`mock fixture ${name}.json missing (${res.status})`)
      data[name] = await res.json()
    }),
  )
  return new MockServer(data)
}

const clone = <T>(x: T): T => (x === undefined ? undefined : structuredClone(x)) as T
const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms))
const policyError = (status: number, message: string, detail?: Json) => new ApiError(status, detail || [{ loc: [], msg: message, type: "policy_error" }], { detail, message })

export type Route = [string, RegExp, (m: string[], q: Json, b: Json) => Json]

export class MockServer {
  labels: Json[]
  postings: Record<string, Json>
  policies: Record<string, Json>
  summaries: Json[]
  postingFields: Set<string>
  baseStats: Json
  baseHealth: Json
  driftReport: Json
  meta: Json
  dryRuns = new Map<number, Json>()
  dryRunItems: Record<string, Record<string, Json>>
  nextReview = 900
  actor = ""
  analyst: Analyst
  governance: Governance
  routes: Route[]

  constructor(data: Record<string, Json>) {
    this.labels = data.labels.items
    this.postings = data.postings
    this.policies = data.policy_versions
    this.summaries = data.policies
    this.postingFields = new Set(Object.keys((Object.values(data.postings)[0] as Json)?.posting || {}))
    this.baseStats = data.stats
    this.baseHealth = data.health
    this.driftReport = data.drift
    this.meta = data.meta
    for (const run of data.dry_runs.runs) this.dryRuns.set(Number(run.id), run)
    this.dryRunItems = data.dry_runs.items
    this.analyst = new Analyst(this)
    this.governance = new Governance(this, data.relabel)
    const a = this.analyst
    const g = this.governance
    this.routes = [
      ["GET", /^healthz$/, () => this.health()],
      ["GET", /^v1\/health$/, () => this.healthDetails()],
      ["GET", /^v1\/stats$/, () => this.stats()],
      ["GET", /^v1\/drift$/, () => this.drift()],
      ["GET", /^v1\/labels$/, (_m, q) => a.list(q)],
      ["GET", /^v1\/labels:facets$/, (_m, q) => a.facets(q)],
      ["POST", /^v1\/labels\/([^/:]+)\/review$/, (m, _q, b) => a.review(m[1], b)],
      ["GET", /^v1\/postings\/([^/:]+)$/, (m) => a.posting(m[1])],
      ["GET", /^v1\/policies$/, () => this.summaries],
      ["POST", /^v1\/policies$/, (_m, _q, b) => this.createPolicy(b)],
      ["GET", /^v1\/policies\/active$/, () => this.activePolicy()],
      ["GET", /^v1\/policies\/([^/]+)\/diff$/, (m, q) => this.diff(m[1], q.against)],
      ["POST", /^v1\/policies\/([^/]+)\/validate$/, (m, _q, b) => this.validatePolicy(m[1], b)],
      ["POST", /^v1\/policies\/([^/]+)\/dry-run$/, (m, _q, b) => this.dryRun(m[1], b)],
      ["GET", /^v1\/policies\/([^/]+)\/gate$/, (m, q) => g.gate(m[1], q)],
      ["POST", /^v1\/policies\/([^/]+)\/publish$/, (m, _q, b) => g.publish(m[1], b)],
      ["GET", /^v1\/policies\/([^/]+)$/, (m) => this.getPolicy(m[1])],
      ["PUT", /^v1\/policies\/([^/]+)$/, (m, _q, b) => this.updatePolicy(m[1], b)],
      ["GET", /^v1\/dry-runs$/, (_m, q) => this.listDryRuns(q)],
      ["GET", /^v1\/dry-runs\/([^/]+)\/items\/([^/]+)$/, (m) => this.dryRunItem(m[1], m[2])],
      ["GET", /^v1\/dry-runs\/([^/]+)$/, (m) => this.getDryRun(m[1])],
      ["GET", /^v1\/relabel$/, () => g.list()],
      ["POST", /^v1\/relabel$/, (_m, _q, b) => g.manual(b)],
      ["GET", /^v1\/relabel\/([^/:]+)$/, (m) => g.status(m[1])],
      ["POST", /^v1\/relabel\/(\d+):resume$/, (m) => g.resume(m[1])],
      ["POST", /^v1\/relabel\/(\d+):abort$/, (m) => g.abort(m[1])],
    ]
  }

  who(): string {
    return this.actor || "offline"
  }

  now(): string {
    return new Date().toISOString().replace(/\.\d+Z$/, "Z")
  }

  async handle(method: string, path: string, { query = {}, body, actor = "" }: { query?: Json; body?: Json; actor?: string } = {}): Promise<Json> {
    await sleep(LATENCY_MS)
    this.actor = actor
    const clean = path.replace(/^\/+/, "")
    for (const [verb, re, fn] of this.routes) {
      const m = re.exec(clean)
      if (m && verb === method) {
        const decoded = m.map((x) => (typeof x === "string" ? decodeURIComponent(x) : x))
        return clone(await fn(decoded, query || {}, clone(body)))
      }
    }
    throw new ApiError(404, `no route for ${method} ${clean}`)
  }

  health(): Json {
    return { status: "ok", reason: null }
  }

  healthDetails(): Json {
    const q = this.stats().queue
    return { ...this.baseHealth, queue_depth: q.live + q.backfill, active_policy: this.activeVersion() ?? null }
  }

  drift(): Json {
    if (!this.driftReport) throw new ApiError(404, "this data has no drift report")
    return this.driftReport
  }

  stats(): Json {
    const s = structuredClone(this.baseStats)
    const reviewed = this.labels.filter((r) => r.review_status !== "unreviewed")
    s.reviewed = reviewed.length
    s.overturn_rate = reviewed.length ? Math.round((reviewed.filter((r) => r.review_status === "overturned").length / reviewed.length) * 1e4) / 1e4 : 0
    const backfill = this.governance.queueDepth()
    s.queue = { ...s.queue, backfill, detail: { ...s.queue.detail, backfill: { ...s.queue.detail?.backfill, queued: backfill } } }
    return s
  }

  activeVersion(): Json {
    return this.summaries.find((s) => s.status === "published")?.version
  }

  activePolicy(): Json {
    const v = this.activeVersion()
    if (!v) throw new ApiError(404, "no published policy")
    return this.getPolicy(v)
  }

  getPolicy(version: Json): Json {
    const p = this.policies[version]
    if (!p) throw policyError(404, `policy ${version} not found`)
    return p
  }

  async createPolicy(body: Json): Promise<Json> {
    const parent = this.getPolicy(body?.parent_version || this.activeVersion())
    const n = Math.max(...Object.keys(this.policies).map((v) => Number(/\d+/.exec(v)?.[0] || 0))) + 1
    const version = body?.version || `v${n}`
    if (this.policies[version]) throw policyError(409, `policy ${version} already exists`)
    const { rendered: _rendered, yaml, content_hash: _contentHash, updated_at: _updatedAt, archived_at: _archivedAt, ...fields } = parent
    const draft = { ...structuredClone(fields), version, parent_version: parent.version, status: "draft", created_at: this.now().slice(0, 10), published_at: null, changelog: "" }
    await this.store(draft, yaml ? retag(yaml, draft) : null)
    return this.policies[version]
  }

  async updatePolicy(version: Json, body: Json): Promise<Json> {
    const current = this.getPolicy(version)
    if (current.status !== "draft") throw policyError(409, `policy ${version} is ${current.status}; only drafts can be edited`)
    const meta = { version, status: "draft", parent_version: current.parent_version, created_at: current.created_at, published_at: null }
    const { policy, yamlText } = this.checkBody(body, meta)
    await this.store(policy, yamlText ? retag(yamlText, policy) : null)
    return this.policies[version]
  }

  async validatePolicy(version: Json, body: Json): Promise<Json> {
    const current = this.policies[version]
    if (!current && !/^[\w.-]+$/.test(version)) {
      throw policyError(422, `invalid version '${version}'`, [{ loc: ["version"], msg: "use letters, digits, . _ -", type: "value_error", line: null }])
    }
    const meta = current
      ? { version, status: current.status, parent_version: current.parent_version, created_at: current.created_at, published_at: current.published_at }
      : { version, status: "draft", parent_version: this.activeVersion() || null }
    const { policy } = this.checkBody(body, meta)
    return { ok: true, version, status: meta.status, exists: Boolean(current), rendered: render(policy), content_hash: await contentHash(policy), sections: policy.sections.map((s: Json) => s.id) }
  }

  checkBody(body: Json, meta: Json): { policy: Json; yamlText: string | null } {
    let raw = body?.policy
    let yamlText: string | null = null
    let parsed: Parsed | null = null
    if (typeof body?.yaml === "string") {
      yamlText = body.yaml
      try {
        parsed = parse(yamlText as string)
        raw = parsed.value
      } catch (e) {
        if (e instanceof YamlError) throw policyError(422, "invalid YAML", [{ loc: ["yaml"], msg: e.message, type: "yaml_error", line: e.line }])
        throw e
      }
    }
    if (raw && typeof raw === "object" && !Array.isArray(raw)) Object.assign(raw, meta)
    const errors = this.check(raw)
    if (errors.length) {
      const line = (loc: Json) => (parsed ? locate(parsed, loc) || 1 : null)
      throw policyError(422, "policy validation failed", errors.map(({ loc, msg, type }: Json) => ({ loc, msg, type, line: line(loc) })))
    }
    return { policy: validate(raw).policy, yamlText }
  }

  check(raw: Json): Json[] {
    const out: Json[] = []
    const sections = Array.isArray(raw?.sections) ? raw.sections : null
    if (sections && !sections.length) out.push({ loc: ["sections"], msg: "a policy needs at least one section", type: "too_short" })
    const firstAt = new Map<string, number>()
    ;(sections || []).forEach((s: Json, i: number) => {
      if (!s || typeof s !== "object" || Array.isArray(s)) return
      ;(Array.isArray(s.field_hints) ? s.field_hints : []).forEach((fh: Json, j: number) => {
        const name = fh?.field
        if (typeof name === "string" && !this.postingFields.has(name)) {
          out.push({ loc: ["sections", i, "field_hints", j, "field"], msg: `postings have no field '${name}'`, type: "unknown_field" })
        }
      })
      if (typeof s.id !== "string") return
      if (firstAt.has(s.id)) out.push({ loc: ["sections", i, "id"], msg: `duplicate section id '${s.id}' (also sections[${firstAt.get(s.id)}])`, type: "duplicate_id" })
      else firstAt.set(s.id, i)
    })
    for (const e of validate(raw).errors) {
      if (/duplicate section ids/.test(e.msg) && out.some((x) => x.type === "duplicate_id")) continue
      out.push(e.type === "value_error" && /invalid regex/.test(e.msg) ? { ...e, type: "regex_error" } : e)
    }
    return out
  }

  async store(policy: Json, yamlText: string | null = null): Promise<void> {
    const hash = await contentHash(policy)
    const stamp = this.now()
    const full = { ...policy, rendered: render(policy), yaml: yamlText ?? dumpPolicy(policy), content_hash: hash, updated_at: stamp, archived_at: null }
    this.policies[policy.version] = full
    const i = this.summaries.findIndex((s) => s.version === policy.version)
    const before = i >= 0 ? this.summaries[i] : null
    const summary = {
      version: policy.version, status: policy.status, parent_version: policy.parent_version, created_at: policy.created_at,
      published_at: policy.published_at, changelog: policy.changelog, content_hash: hash, sections: policy.sections.map((s: Json) => s.id),
      title: policy.title, updated_at: stamp, archived_at: null, created_by: before?.created_by || this.who(), updated_by: this.who(),
      authors: [...new Set([...(before?.authors || []), this.who()])],
    }
    if (i >= 0) this.summaries[i] = { ...this.summaries[i], ...summary }
    else this.summaries.unshift(summary)
  }

  publishVersion(version: string): { stamp: string; previous: string | null } {
    const p = this.getPolicy(version)
    const previous = this.activeVersion() ?? null
    const stamp = this.now()
    for (const s of this.summaries) if (s.status === "published") Object.assign(s, { status: "archived", archived_at: stamp })
    if (previous) {
      const old = this.policies[previous]
      Object.assign(old, { status: "archived", archived_at: stamp })
      old.yaml = retag(old.yaml, old)
    }
    Object.assign(p, { status: "published", published_at: stamp, archived_at: null })
    Object.assign(p, { rendered: render({ ...p }), yaml: retag(p.yaml, p) })
    Object.assign(this.summaries.find((x) => x.version === version), { status: "published", published_at: stamp, archived_at: null })
    return { stamp, previous }
  }

  diff(version: Json, against: Json): Json {
    const p = this.getPolicy(version)
    const base = against || p.parent_version || this.activeVersion()
    const d = diff(this.getPolicy(base), p)
    return { ...d, global_change: isGlobalChange(d) }
  }

  recordedRun(version: string, contentHash: string): Json {
    const active = this.activeVersion()
    const runs = [...this.dryRuns.values()].sort((a, b) => b.id - a.id)
    return runs.find((r) => r.policy_version === version && r.policy_hash === contentHash && r.status === "done" && r.baseline_version === active) || null
  }

  dryRun(version: Json, body: Json): Json {
    const b = body && typeof body === "object" ? body : {}
    const sample = b.sample ?? "dev_val"
    const baseline = b.baseline ?? "rerun"
    const limit = b.limit ?? 200
    const errors: Json[] = []
    if (!DRY_RUN_SAMPLES.includes(sample)) errors.push({ loc: ["body", "sample"], msg: "Input should be 'dev_val', 'recent' or 'relabel'", type: "literal_error" })
    if (!BASELINES.includes(baseline)) errors.push({ loc: ["body", "baseline"], msg: "Input should be 'rerun' or 'stored'", type: "literal_error" })
    if (!Number.isInteger(limit)) errors.push({ loc: ["body", "limit"], msg: "Input should be a valid integer", type: "int_type" })
    else if (limit < 1) errors.push({ loc: ["body", "limit"], msg: "Input should be greater than or equal to 1", type: "greater_than_equal" })
    if (errors.length) throw new ApiError(422, errors)
    const p = this.getPolicy(version)
    if (!this.activeVersion()) throw new ApiError(409, "no published policy to compare against")
    const run = this.recordedRun(version, p.content_hash)
    if (!run) throw new ApiError(409, { code: "offline_no_engine", message: this.noEngine(version, p.content_hash) })
    const asked = run.sample === sample && run.limit === limit && run.baseline === baseline
    const own = asked ? "" : `, on its own sample (${run.sample}, ${run.total} postings, baseline ${run.baseline}), not the form's`
    return { dry_run_id: run.id, note: `No engine runs offline: this is dry run #${run.id}, recorded on the running stack for exactly this content of ${version}${own}.` }
  }

  noEngine(version: string, contentHash: string): string {
    const head = `The offline demo has no engine, so it cannot run a dry run of ${version} as it is now (content ${contentHash.slice(0, 12)}).`
    const recorded = [...this.dryRuns.values()].filter((r) => r.status === "done")
    if (!recorded.length) return `${head} This data holds no recorded dry run.`
    const of = recorded.map((r) => `#${r.id} of ${r.policy_version} (content ${String(r.policy_hash).slice(0, 12)})`).join(", ")
    return `${head} It replays the dry runs recorded on the running stack, of that content only: ${of}. Anything else needs the live API.`
  }

  getDryRun(id: Json): Json {
    const r = this.dryRuns.get(Number(id))
    if (!r) throw new ApiError(404, `dry run ${id} not found`)
    return r
  }

  listDryRuns(q: Json): Json[] {
    return [...this.dryRuns.values()].sort((a, b) => b.id - a.id)
      .filter((r) => !q.policy_version || r.policy_version === q.policy_version)
      .map((r) => Object.fromEntries(DRY_RUN_LIST_KEYS.map((k) => [k, r[k] ?? null])))
  }

  dryRunItem(id: Json, jobId: Json): Json {
    this.getDryRun(id)
    const item = this.dryRunItems[String(Number(id))]?.[jobId]
    if (!item) throw new ApiError(404, "item not found")
    return item
  }
}

function retag(text: string, p: Json): string {
  const fields: Record<string, Json> = { version: p.version, parent_version: p.parent_version, status: p.status, created_at: p.created_at, published_at: p.published_at }
  let out = text
  for (const [k, v] of Object.entries(fields)) {
    const line = `${k}: ${v === null || v === undefined ? "null" : JSON.stringify(v)}`
    const re = new RegExp(`^${k}:.*$`, "m")
    out = re.test(out) ? out.replace(re, line) : `${out.replace(/\n*$/, "\n")}${line}\n`
  }
  return out
}
