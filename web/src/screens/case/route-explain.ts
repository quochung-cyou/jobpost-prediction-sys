import type { Json } from "@/lib/api"

export interface StepInfo {
  title: string
  kind: "rules" | "cpu" | "llm" | "rule"
  what: string
  engine: string
  when: string
  decides: string
}

export const ROUTING = { t1Confidence: 0.75, t2Confidence: 0.5, riskHigh: 0.3, riskLow: 0.02 }

export function modelName(id: string | null | undefined): string {
  if (!id) return "the model"
  const m = /([a-z]+)-(\d+)-(\d+)/.exec(id.replace(/^claude-/, ""))
  if (!m) return id
  return `${m[1][0].toUpperCase()}${m[1].slice(1)} ${m[2]}.${m[3]}`
}

export function stepInfo(step: string, models: { tier1: string; tier2: string }): StepInfo {
  switch (step) {
    case "detector":
      return {
        title: "Injection check",
        kind: "rules",
        what: "Looks for text written to steer the labeling model: instructions to the AI, fake system or role tags, claims of pre-approval, hidden Unicode and mixed-alphabet look-alike words.",
        engine: "Pattern rules (labeler/security/injection.py), no model, under 5 ms",
        when: "First, in the orchestrator, as soon as the posting is taken from the label-requests queue",
        decides: "Never labels. A flag sends the posting to tier 2 and stops it from being auto-allowed.",
      }
    case "tier0":
      return {
        title: "Tier 0 · fraud risk",
        kind: "cpu",
        what: "Scores how likely the posting is to be fraud, and lists which policy hints (phrases and field checks) match it.",
        engine: "CPU models in the orchestrator: TF-IDF text model + LightGBM on the posting's fields, stacked into one calibrated risk (P(fraud) at the 4.84% production base rate), plus the policy's hint patterns",
        when: "Right after the injection check, in a few milliseconds",
        decides: `Routes only: the risk is compared with ${ROUTING.riskLow} and ${ROUTING.riskHigh} later. In the served setup it never labels a posting by itself.`,
      }
    case "tier1":
      return {
        title: `Tier 1 · ${modelName(models.tier1)}`,
        kind: "llm",
        what: "Reads every field of the posting against the policy and answers which sections apply, each with exact quotes, a label and a confidence.",
        engine: `${modelName(models.tier1)} on Bedrock, low effort, one structured-output call (at most one repair turn); every posting gets this call`,
        when: "After tier 0: the orchestrator puts a job on model-calls.tier1 and a tier-1 worker makes the call",
        decides: "Proposes a label. The policy's decision rule (next step) has the final word on it.",
      }
    case "tier1-repair":
      return {
        title: "Tier 1 · repair turn",
        kind: "llm",
        what: "One follow-up turn when a quote the model gave is not found word for word in the posting: it is asked to fix or drop it.",
        engine: `${modelName(models.tier1)}, same conversation`,
        when: "Immediately after the tier-1 answer, only when a quote failed",
        decides: "Fixes the evidence; an unverified quote is dropped and cannot support a section.",
      }
    case "reconcile":
      return {
        title: "Decision rule",
        kind: "rule",
        what: "Applies the policy's combination rule to the sections the model backed with verified quotes, and compares the result with the model's own label.",
        engine: "Deterministic code (labeler/agent/reconcile.py), no model",
        when: "After each model answer (tier 1, and tier 2 if it ran)",
        decides: "The label from the policy. If the model's label disagrees with it, the posting goes to review.",
      }
    case "escalate":
      return {
        title: "Escalation",
        kind: "rule",
        what: "Decides whether the tier-1 answer is trusted or the posting goes to the stronger model.",
        engine: "Fixed routing rules (labeler/pipeline.py Routing)",
        when: "After the tier-1 decision rule",
        decides: "Sends the posting to tier 2. Without a trigger, the tier-1 label is final.",
      }
    case "tier2":
      return {
        title: `Tier 2 · ${modelName(models.tier2)}`,
        kind: "llm",
        what: "A stronger model re-reads the posting with tools (look up similar labeled postings, search fields) and the reason it was escalated.",
        engine: `${modelName(models.tier2)} on Bedrock, low effort, up to 4 tool calls, with precedents (similar postings and their reviewed labels)`,
        when: "Only for escalated postings: the orchestrator puts a job on model-calls.tier2 and a tier-2 worker runs it",
        decides: `Its label goes through the decision rule again; below confidence ${ROUTING.t2Confidence} it becomes Needs review.`,
      }
    case "decision":
      return {
        title: "Final label",
        kind: "rule",
        what: "The label that is stored and published as a label event, with the safety holds applied.",
        engine: "Deterministic code (labeler/pipeline.py)",
        when: "Last; written to PostgreSQL in the same transaction as its outbox event",
        decides: "The posting's label. Needs review puts it in the analyst queue.",
      }
    default:
      return { title: step, kind: "rule", what: step, engine: "", when: "", decides: "" }
  }
}

const LABEL: Record<string, string> = { ALLOWED: "Allowed", VIOLATING: "Violating", NEEDS_REVIEW: "Needs review" }
export const labelText = (l: string | null | undefined): string => (l ? (LABEL[l] ?? l) : "–")

export const REASONS: Record<string, string> = {
  low_confidence: `tier 1's confidence was below ${ROUTING.t1Confidence}`,
  label_disagreement: "tier 1's own label disagreed with the policy rule applied to its verified quotes",
  unverified_evidence: "a section tier 1 marked as applying had no quote found word for word in the posting",
  injection_flag: "the injection check flagged the posting",
  injection_reported: "tier 1 reported a possible attempt to steer it",
  risk_disagreement: `tier 0's risk strongly disagreed with tier 1's label (Allowed at risk ≥ ${ROUTING.riskHigh}, or Violating at risk ≤ ${ROUTING.riskLow})`,
  refusal: "tier 1 declined to answer",
  malformed: "tier 1's answer could not be used",
  tier1_unavailable: "tier 1 was unavailable",
  deadline: "tier 1 ran out of time",
  review_low_risk: `tier 1 sent it to review although tier 0's risk is low (below ${ROUTING.riskLow}); tier 2 may clear it`,
  audit: "a routine second review",
  truncated: "a field was longer than the part tier 1 reads",
  over_budget: "the request was too large to send",
}

function fields(s: string): Record<string, string> {
  const out: Record<string, string> = {}
  for (const m of s.matchAll(/(\w+)=([^,:]+)/g)) out[m[1]] = m[2]
  return out
}

function routeOf(result: Json): Record<string, string[]> {
  const out: Record<string, string[]> = {}
  for (const r of (result?.route || []) as string[]) {
    if (typeof r !== "string") continue
    const k = r.split(":")[0]
    ;(out[k] ||= []).push(r)
  }
  return out
}

export function modelsOf(result: Json): { tier1: string; tier2: string } {
  const route = routeOf(result)
  const id = (k: string, fallback: string) => (route[k]?.[0]?.split(":")[1] ?? fallback)
  return { tier1: id("tier1", "claude-haiku-5-5"), tier2: id("tier2", "claude-opus-5-5") }
}

interface Reconciled {
  rule: string | null
  sections: string[]
  unclear: string[]
  model: string | null
  final: string | null
}

export function parseReconcile(outcome: string): Reconciled {
  const rule = /^rule: (ALLOWED|VIOLATING|NEEDS_REVIEW)/.exec(outcome)?.[1] ?? null
  const from = /from sections ([^;]+)/.exec(outcome)?.[1]
  const unclear = /unclear ([^;]+)/.exec(outcome)?.[1]
  const said = /model said (\w+) -> (\w+)/.exec(outcome)
  const split = (x?: string) => (x ? x.split(",").map((s) => s.trim()).filter(Boolean) : [])
  return { rule, sections: split(from), unclear: split(unclear), model: said?.[1] ?? null, final: said?.[2] ?? rule }
}

const list = (xs: string[]) => (xs.length <= 1 ? xs.join("") : `${xs.slice(0, -1).join(", ")} and ${xs[xs.length - 1]}`)

export function stepStory(s: Json, result: Json, index: number, steps: Json[]): string {
  const outcome: string = s.outcome || ""
  const route = routeOf(result)
  switch (s.step) {
    case "detector":
      return outcome === "clean" ? "Nothing in the text tries to steer the model." : `Flagged: ${outcome.replace(/^flagged: /, "")}.`
    case "tier0": {
      const f = fields(route.tier0?.[0] || "")
      const risk = f.risk ?? /risk ([\d.]+)/.exec(outcome)?.[1]
      const hints = f.signals ?? /(\d+) hints?/.exec(outcome)?.[1]
      const r = risk !== undefined ? Number(risk) : null
      const band = r === null ? "" : r < ROUTING.riskLow ? " (low)" : r >= ROUTING.riskHigh ? " (high)" : " (middle)"
      return `Fraud risk ${r === null ? "–" : `${(r * 100).toFixed(1)}%`}${band}; ${hints ?? 0} policy hint${hints === "1" ? "" : "s"} matched.`
    }
    case "tier1":
    case "tier2": {
      const f = fields(route[s.step]?.[0] || "")
      const m = /^(ALLOWED|VIOLATING|NEEDS_REVIEW)\s+([\d.]+)/.exec(outcome)
      const model = f.model ?? m?.[1]
      const conf = f.conf ?? m?.[2]
      return `Answered ${labelText(model)} with confidence ${conf ?? "–"}${(route[s.step]?.[0] || "").endsWith(":repaired") ? ", after fixing a quote" : ""}.`
    }
    case "tier1-repair":
      return outcome.replace(/^repair: /, "").replace(/NEEDS_REVIEW|ALLOWED|VIOLATING/, (l) => labelText(l)) + "."
    case "reconcile": {
      const r = parseReconcile(outcome)
      const parts: string[] = []
      parts.push(r.sections.length ? `With quotes for ${list(r.sections)}, the policy gives ${labelText(r.rule)}.` : `No section has a verified quote, so the policy gives ${labelText(r.rule)}.`)
      if (r.unclear.length) parts.push(`${list(r.unclear)} ${r.unclear.length === 1 ? "was" : "were"} unclear (named without a usable quote).`)
      if (r.model && r.model !== r.rule) parts.push(`The model said ${labelText(r.model)}; they disagree, so it is ${labelText(r.final)}.`)
      else parts.push("The model's own label agrees.")
      const prev = steps.slice(0, index).reverse().find((x: Json) => x.step === "tier1" || x.step === "tier2")
      return `${prev ? `After ${prev.step === "tier1" ? "tier 1" : "tier 2"}: ` : ""}${parts.join(" ")}`
    }
    case "escalate": {
      const codes = (route.escalate?.[0] || "").replace(/^escalate:/, "").split(",").filter(Boolean)
      return codes.length ? `Sent to tier 2 because ${codes.map((c) => REASONS[c] ?? c.replace(/_/g, " ")).join("; and ")}.` : outcome
    }
    case "decision": {
      const held = /\(held: ([^)]+)\)/.exec(outcome)?.[1]
      const label = /^(\w+)/.exec(outcome)?.[1]
      if (held === "high risk, nothing quotable") {
        return `${labelText(label)}: the model found nothing to quote, but tier 0's risk is high (≥ ${ROUTING.riskHigh}), so an Allowed is held for an analyst instead.`
      }
      return held ? `${labelText(label)} (held: ${held}).` : `${labelText(label)}.`
    }
    default:
      return outcome
  }
}

export function offsets(steps: Json[]): number[] {
  let t = 0
  return steps.map((s) => {
    const at = t
    t += Number(s.latency_ms) || 0
    return at
  })
}

export function labelStory(result: Json, steps: Json[]): string[] {
  const out: string[] = []
  const has = (k: string) => steps.some((s) => s.step === k)
  const t0 = steps.find((s) => s.step === "tier0")
  const det = steps.find((s) => s.step === "detector")
  const models = modelsOf(result)
  if (det) out.push(det.outcome === "clean" ? "The injection check found nothing." : "The injection check flagged the posting, so it could not be allowed without a second model.")
  if (t0) out.push(`Tier 0 scored it: ${stepStory(t0, result, steps.indexOf(t0), steps).replace(/\.$/, "")}. Tier 0 only routes; it does not label.`)
  const recs = steps.map((s, i) => ({ s, i })).filter((x) => x.s.step === "reconcile")
  if (has("tier1")) {
    const r1 = recs[0] ? parseReconcile(recs[0].s.outcome || "") : null
    out.push(`${modelName(models.tier1)} read the posting${r1 ? ` and the policy rule gave ${labelText(r1.final)}` : ""}.`)
  }
  if (has("escalate")) {
    const e = steps.find((s) => s.step === "escalate")!
    out.push(stepStory(e, result, steps.indexOf(e), steps))
    const r2 = recs[1] ? parseReconcile(recs[1].s.outcome || "") : null
    out.push(`${modelName(models.tier2)} re-read it${r2 ? ` and the policy rule gave ${labelText(r2.final)}` : ""}.`)
  } else if (has("tier1")) {
    out.push("No escalation trigger fired, so the tier-1 result stood.")
  }
  const d = steps.find((s) => s.step === "decision")
  if (d) out.push(`Final label: ${stepStory(d, result, steps.indexOf(d), steps)}`)
  return out
}
