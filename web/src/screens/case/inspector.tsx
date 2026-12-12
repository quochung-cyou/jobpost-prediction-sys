import * as React from "react"
import { Check, CircleAlert, RotateCcw, TriangleAlert } from "lucide-react"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { EntityText } from "@/components/app/field-text"
import { Keys } from "@/components/app/kbd-hint"
import { ConfidenceMeter, DeciderBadge, RiskMeter } from "@/components/app/meters"
import { Pill } from "@/components/app/pills"
import { SectionChip, SectionList, sectionTone } from "@/components/app/section-chip"
import { VerdictBadge } from "@/components/app/verdict-badge"
import { describeError, type Json } from "@/lib/api"
import { absTime, bySectionId, count, duration, FIELD_TEXT, fixed, LABEL_TEXT, plural, relTime, shortDate, usd } from "@/lib/format"
import { sectionTitles } from "@/lib/policy"
import { cn } from "@/lib/utils"
import { decidingStep, injectionFlag, routeSteps, sectionOf, type CaseModel, type Quote } from "./case-model"
import { labelStory, modelsOf, offsets, stepInfo, stepStory } from "./route-explain"
import { HEADING } from "./posting-pane"

export type InspectorTab = "label" | "route" | "history"

const BLOCK = "grid gap-3"

function Notice({
  tone,
  icon: Icon = CircleAlert,
  title,
  children,
  ...rest
}: { tone: "danger" | "warn"; icon?: typeof CircleAlert; title: string; children?: React.ReactNode } & React.ComponentProps<"section">) {
  return (
    <section
      {...rest}
      className={cn("grid gap-1.5 rounded-lg border px-3 py-2.5 text-sm", tone === "danger" ? "border-danger/30 bg-danger-soft" : "border-warn/30 bg-warn-soft")}
    >
      <h3 className={cn("flex items-center gap-1.5 font-semibold", tone === "danger" ? "text-danger" : "text-warn")}>
        <Icon className="size-4 shrink-0" aria-hidden="true" />
        {title}
      </h3>
      {children}
    </section>
  )
}

function where(q: Quote): string {
  return `${FIELD_TEXT[q.field] || q.field || "no field"} · ${q.start}–${q.end}`
}

function why(q: Quote): string {
  if (q.problem === "no_field") return `The posting has no text field "${q.field}", so there is nothing to place it in.`
  if (q.problem === "out_of_range") return `Offsets ${q.start}–${q.end} fall outside the ${FIELD_TEXT[q.field] || q.field} text.`
  return "The text at these offsets differs from the quote, so it is not highlighted."
}

function QuoteItem({ q, active, onFind }: { q: Quote; active: boolean; onFind: (idx: number) => void }) {
  return (
    <li data-quote={q.idx} data-active={active || undefined} data-placed={q.placed ? "true" : "false"}>
      <button
        type="button"
        disabled={!q.placed}
        onClick={() => onFind(q.idx)}
        title={q.placed ? "Show it in the posting" : undefined}
        className={cn(
          "grid w-full gap-0.5 rounded-md px-2.5 py-1.5 text-left transition-colors focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none",
          q.placed ? "hover:bg-muted" : "cursor-default",
          active && "bg-brand-soft shadow-[inset_2px_0_0_var(--brand)] hover:bg-brand-soft",
        )}
      >
        <span className="text-[13px] leading-snug">
          “<EntityText text={q.quote} />”
        </span>
        <span className="font-mono text-[11px] text-muted-foreground tnum">{where(q)}</span>
        {!q.placed ? (
          <span data-slot="mismatch" className="text-xs font-medium text-warn">
            {why(q)}
          </span>
        ) : null}
      </button>
    </li>
  )
}

function SectionGroup({
  id,
  cited,
  model,
  policy,
  active,
  onFind,
}: {
  id: string
  cited: boolean
  model: CaseModel
  policy: Json
  active: number | null
  onFind: (idx: number) => void
}) {
  const s = sectionOf(policy, id)
  const quotes = model.quotes.filter((q) => q.section === id)
  const meta = model.fieldHints.filter((h) => h.section === id)
  const tone = sectionTone(id)
  return (
    <div data-sec={id} className={cn("grid gap-2 border-l-2 pl-3", tone.border)}>
      <div className="flex flex-wrap items-center gap-2">
        <SectionChip id={id} />
        <span className="text-sm font-medium">{s ? s.title : "Not in this policy version"}</span>
        {!cited ? (
          <Pill tone="muted" title="A quote names this section, but the label does not cite it">
            not cited
          </Pill>
        ) : null}
        {s?.alone === "NEEDS_REVIEW" ? (
          <Pill tone="muted" title="On its own this section yields NEEDS_REVIEW, not VIOLATING">
            review alone
          </Pill>
        ) : null}
      </div>
      {s ? (
        <blockquote data-slot="policy-text" className="text-[13px] leading-relaxed text-muted-foreground">
          {s.text} <cite className="font-mono text-[11px] not-italic">{policy.version}</cite>
        </blockquote>
      ) : null}
      {quotes.length ? (
        <ol className="-mx-2.5 grid gap-0.5">
          {quotes.map((q) => (
            <QuoteItem key={q.idx} q={q} active={active === q.idx} onFind={onFind} />
          ))}
        </ol>
      ) : (
        <p className="text-xs text-muted-foreground italic">
          {meta.length ? `No quote: cited on the posting's particulars (${meta.map((h) => h.detail).join("; ")}).` : "No quote was given for this section."}
        </p>
      )}
    </div>
  )
}

function LabelTab({
  model,
  policy,
  policyError,
  active,
  onFind,
  onFindHint,
  onGoToField,
}: {
  model: CaseModel
  policy: Json
  policyError: unknown
  active: number | null
  onFind: (idx: number) => void
  onFindHint: (idx: number) => void
  onGoToField: (field: string) => void
}) {
  const r = model.result
  if (!r) {
    return (
      <p className="text-sm text-muted-foreground">
        {model.detail.status === "failed"
          ? "Labeling failed for this posting, so there is no label to inspect."
          : model.detail.status === "labeled"
            ? "The posting changed after its last label; the label of the current text is on its way."
            : "Not labeled yet. The label, its evidence and its route appear here once a worker has labeled the posting."}
      </p>
    )
  }
  const flags: string[] = r.injection_flags || []
  const errors: string[] = r.errors || []
  const unplaced = model.quotes.filter((q) => !q.placed)
  const loose = model.quotes.filter((q) => !q.section)
  const cited: string[] = r.policy_sections || []
  const placedCount = model.order.length
  const bySec = new Map<string, { patterns: typeof model.hints; fields: typeof model.fieldHints }>()
  for (const h of model.hints) {
    const k = h.section || "–"
    if (!bySec.has(k)) bySec.set(k, { patterns: [], fields: [] })
    bySec.get(k)!.patterns.push(h)
  }
  for (const h of model.fieldHints) {
    const k = h.section || "–"
    if (!bySec.has(k)) bySec.set(k, { patterns: [], fields: [] })
    bySec.get(k)!.fields.push(h)
  }
  return (
    <div className="grid gap-6">
      {flags.length ? (
        <Notice tone="danger" icon={TriangleAlert} title="Prompt injection in the posting" data-notice="injection" aria-label="Prompt injection in the posting">
          <p className="text-[13px] leading-relaxed">
            The posting contains text aimed at the labeling system. The agent reads posting text as data, but check this label against the posting yourself.
          </p>
          <ul data-slot="injection-flags" className="grid gap-1">
            {flags.map((f, i) => {
              const { field, what, raw } = injectionFlag(f)
              return (
                <li key={i} title={raw} className="flex gap-1.5 text-[13px] leading-snug">
                  <span aria-hidden="true" className="text-danger">
                    •
                  </span>
                  <span>
                    {field ? (
                      <button
                        type="button"
                        onClick={() => onGoToField(field)}
                        className="font-medium underline decoration-danger/40 underline-offset-2 hover:decoration-danger"
                        title={`Go to ${FIELD_TEXT[field] || field} in the posting`}
                      >
                        {FIELD_TEXT[field] || field}
                      </button>
                    ) : (
                      <span className="font-medium">Agent</span>
                    )}
                    : <EntityText text={what} />
                  </span>
                </li>
              )
            })}
          </ul>
        </Notice>
      ) : null}
      {errors.length ? (
        <Notice tone="warn" title="Labeling problems" data-notice="errors">
          <ul className="grid gap-0.5 text-[13px] leading-snug">
            {errors.map((e, i) => (
              <li key={i}>{e}</li>
            ))}
          </ul>
        </Notice>
      ) : null}
      {unplaced.length ? (
        <Notice tone="warn" title={`${plural(unplaced.length, "quote")} not highlighted`} data-notice="mismatch">
          <p className="text-[13px] leading-relaxed">
            The text at the offsets the agent gave does not equal its quote, so {unplaced.length === 1 ? "it is" : "they are"} not drawn on the posting. Read
            the field yourself before relying on {unplaced.length === 1 ? "it" : "them"}.
          </p>
          <ul className="grid gap-1.5">
            {unplaced.map((q) => (
              <li key={q.idx} data-mismatch={q.idx} className="grid gap-0.5 text-[13px]">
                <span>
                  “<EntityText text={q.quote} />”
                </span>
                <span className="font-mono text-[11px] text-muted-foreground">{where(q)}</span>
                {q.found !== null ? (
                  <span className="text-xs">
                    The text there reads “<EntityText text={q.found.length > 120 ? `${q.found.slice(0, 119)}…` : q.found} />”.
                  </span>
                ) : (
                  <span className="text-xs">{why(q)}</span>
                )}
              </li>
            ))}
          </ul>
        </Notice>
      ) : null}
      {policyError ? (
        <Notice tone="warn" title={`Policy ${r.policy_version} did not load`}>
          <p className="text-[13px]">{describeError(policyError)} The section texts are missing below; reload the case to try again.</p>
        </Notice>
      ) : null}

      <section aria-labelledby="ins-rationale" className={BLOCK}>
        <h3 id="ins-rationale" className={HEADING}>
          Rationale
        </h3>
        <p data-slot="rationale" className="text-sm leading-relaxed">
          {r.rationale || <span className="text-muted-foreground italic">No rationale given.</span>}
        </p>
      </section>

      <section aria-labelledby="ins-evidence" className={BLOCK}>
        <h3 id="ins-evidence" className={HEADING}>
          Evidence
          <span className="font-mono font-normal tracking-normal normal-case tnum">{plural(model.quotes.length, "quote")}</span>
          {placedCount ? <Keys keys={["n", "N"]} className="ml-auto tracking-normal normal-case" /> : null}
        </h3>
        {model.sections.length ? (
          <div className="grid gap-5">
            {model.sections.map((id) => (
              <SectionGroup key={id} id={id} cited={cited.includes(id)} model={model} policy={policy} active={active} onFind={onFind} />
            ))}
          </div>
        ) : (
          <p className="text-sm text-muted-foreground">{r.label === "ALLOWED" ? "No section applies, so there is no evidence to cite." : "No sections cited."}</p>
        )}
        {loose.length ? (
          <div className="grid gap-2 border-l-2 border-s0 pl-3">
            <span className="text-sm font-medium">Evidence without a section</span>
            <ol className="-mx-2.5 grid gap-0.5">
              {loose.map((q) => (
                <QuoteItem key={q.idx} q={q} active={active === q.idx} onFind={onFind} />
              ))}
            </ol>
          </div>
        ) : null}
      </section>

      <section aria-labelledby="ins-hints" className={BLOCK}>
        <h3 id="ins-hints" className={HEADING}>
          Tier-0 hints
          <Keys keys={["h"]} className="ml-auto tracking-normal normal-case" />
        </h3>
        <p className="text-xs leading-relaxed text-muted-foreground">
          Pattern and metadata matches from the pre-filter. They routed this posting and the agent saw them as possibly wrong; they are not evidence, so the
          posting draws them as a dotted underline.
        </p>
        <div className="flex items-center gap-2 text-xs">
          <span className="text-muted-foreground">Tier-0 risk</span>
          <RiskMeter value={r.risk_score} />
        </div>
        {bySec.size ? (
          <ul className="grid gap-2">
            {[...bySec.entries()]
              .sort(([a], [b]) => bySectionId(a, b))
              .map(([sid, { patterns, fields }]) => (
                <li key={sid} className="flex items-start gap-2">
                  {sid === "–" ? <span className="text-muted-foreground">–</span> : <SectionChip id={sid} />}
                  <span className="flex min-w-0 flex-wrap gap-x-1 gap-y-0.5 text-[13px] leading-5">
                    {patterns.map((h) => (
                      <button
                        key={`p${h.idx}`}
                        type="button"
                        data-hint-ref={h.idx}
                        onClick={() => onFindHint(h.idx)}
                        title={`${FIELD_TEXT[h.field] || h.field} ${h.start}–${h.end}: show it in the posting`}
                        className="rounded-sm px-0.5 text-left underline decoration-hint-line decoration-dotted underline-offset-4 hover:bg-muted"
                      >
                        “<EntityText text={String(h.detail ?? "")} />”
                      </button>
                    ))}
                    {fields.map((h, i) => (
                      <span key={`f${i}`} className="text-muted-foreground">
                        {h.detail}
                      </span>
                    ))}
                  </span>
                </li>
              ))}
          </ul>
        ) : (
          <p className="text-sm text-muted-foreground">No hints fired.</p>
        )}
      </section>
    </div>
  )
}

function Facts({ rows }: { rows: [string, React.ReactNode, React.ReactNode?][] }) {
  return (
    <dl className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-4 gap-y-1.5 text-[13px]">
      {rows.map(([k, v, sub]) => (
        <React.Fragment key={k}>
          <dt className="text-muted-foreground">{k}</dt>
          <dd className="min-w-0">
            <span className="font-mono tnum">{v}</span>
            {sub ? <span className="ml-2 text-xs text-muted-foreground">{sub}</span> : null}
          </dd>
        </React.Fragment>
      ))}
    </dl>
  )
}

function Hash({ value }: { value: string | null | undefined }) {
  if (!value) return <span className="text-muted-foreground">–</span>
  return (
    <span title={value} className="font-mono">
      {value.slice(0, 12)}
    </span>
  )
}

const KIND_TEXT: Record<string, string> = { rules: "rules", cpu: "CPU model", llm: "language model", rule: "fixed rule" }

function RouteTab({ model }: { model: CaseModel }) {
  const r = model.result
  if (!r) return <p className="text-sm text-muted-foreground">No route yet: the posting has no current label.</p>
  const { steps, recorded } = routeSteps(r)
  const decided = decidingStep(steps, r.decided_by)
  const t: Json = model.detail.timing || {}
  const gold = model.detail.gold
  const models = modelsOf(r)
  const at = offsets(steps)
  const story = recorded ? labelStory(r, steps) : []
  return (
    <div className="grid gap-6">
      {story.length ? (
        <section aria-labelledby="ins-story" data-slot="label-story" className={BLOCK}>
          <h3 id="ins-story" className={HEADING}>
            How this label was reached
          </h3>
          <ol className="grid list-decimal gap-1 pl-4 text-[13px] leading-snug marker:text-muted-foreground">
            {story.map((line, i) => (
              <li key={i}>{line}</li>
            ))}
          </ol>
        </section>
      ) : null}
      <section aria-labelledby="ins-path" className={BLOCK}>
        <h3 id="ins-path" className={HEADING}>
          Steps
          <span className="font-mono font-normal tracking-normal normal-case">{plural(steps.length, "step")}</span>
        </h3>
        <ol data-slot="route" className="grid">
          {steps.map((s: Json, i: number) => {
            const on = i === decided
            const info = stepInfo(s.step, models)
            return (
              <li key={i} data-step={s.step} data-decided={on || undefined} className="relative grid grid-cols-[1rem_minmax(0,1fr)_auto] gap-x-3 pb-3 last:pb-0">
                {i < steps.length - 1 ? <span aria-hidden="true" className="absolute top-4 bottom-0 left-[7px] w-px bg-border" /> : null}
                <span
                  aria-hidden="true"
                  className={cn(
                    "mt-1 size-[15px] rounded-full border-2",
                    on ? "border-brand bg-brand" : info.kind === "llm" ? "border-foreground/60 bg-background" : "border-muted-foreground/50 bg-background",
                  )}
                />
                <div className="grid min-w-0 gap-0.5">
                  <span className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-0.5">
                    <span className="text-[13px] font-medium">{info.title}</span>
                    <span className="rounded bg-muted px-1 text-[10px] text-muted-foreground">{KIND_TEXT[info.kind]}</span>
                    {on ? (
                      <Pill tone="strong" className="h-[18px] bg-brand px-1.5 text-brand-foreground" title="This step decided the label">
                        decided
                      </Pill>
                    ) : null}
                  </span>
                  <span data-slot="step-story" className="text-[13px] leading-snug">
                    {recorded ? stepStory(s, r, i, steps) : s.outcome}
                  </span>
                  {s.outcome ? (
                    <span className="font-mono text-[11px] text-muted-foreground">{String(s.outcome).startsWith(`${s.step}:`) ? s.outcome : `${s.step}: ${s.outcome}`}</span>
                  ) : null}
                  <details data-slot="step-info" className="group mt-0.5 text-xs">
                    <summary className="w-fit cursor-pointer text-muted-foreground select-none hover:text-foreground">What is this step?</summary>
                    <dl className="mt-1.5 grid grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-1 rounded-md border bg-muted/30 p-2 leading-snug">
                      <dt className="text-muted-foreground">What</dt>
                      <dd>{info.what}</dd>
                      <dt className="text-muted-foreground">Runs on</dt>
                      <dd>{info.engine}</dd>
                      <dt className="text-muted-foreground">When</dt>
                      <dd>{info.when}</dd>
                      <dt className="text-muted-foreground">Decides</dt>
                      <dd>{info.decides}</dd>
                    </dl>
                  </details>
                </div>
                <span className="grid justify-items-end gap-0.5 font-mono text-xs tnum">
                  <span>{s.cost_usd !== undefined ? usd(s.cost_usd) : ""}</span>
                  <span className="text-muted-foreground">{s.latency_ms !== undefined ? duration(s.latency_ms) : ""}</span>
                  {recorded ? (
                    <span className="text-[10px] text-muted-foreground" title="when the step started, from the start of labeling">
                      at +{duration(at[i])}
                    </span>
                  ) : null}
                </span>
              </li>
            )
          })}
        </ol>
        {!recorded && steps.length ? (
          <p className="text-xs text-muted-foreground">
            No per-step cost or time for this label: it was written before the engine recorded its steps. The totals are below.
          </p>
        ) : null}
        {recorded ? (
          <p className="text-xs text-muted-foreground">
            Steps run one after another for this posting; “at” is when each started. A model step's time includes waiting for the worker and the call.
          </p>
        ) : null}
      </section>

      <section aria-labelledby="ins-totals" className={BLOCK}>
        <h3 id="ins-totals" className={HEADING}>
          Totals
        </h3>
        <Facts
          rows={[
            ["Model cost", usd(r.cost_usd)],
            ["Engine time", duration(r.latency_ms)],
            ...(t.e2e_ms !== undefined && t.e2e_ms !== null
              ? ([["Submit to label", duration(t.e2e_ms), t.queue_wait_ms !== undefined && t.queue_wait_ms !== null ? `${duration(t.queue_wait_ms)} waiting in the queue` : null]] as [string, React.ReactNode, React.ReactNode?][])
              : []),
            ["Tokens", `${count(r.input_tokens)} in · ${count(r.output_tokens)} out`, r.cache_read_tokens ? `${count(r.cache_read_tokens)} cached` : null],
            ...(r.lane || t.lane ? ([["Lane", r.lane || t.lane, r.origin || null]] as [string, React.ReactNode, React.ReactNode?][]) : []),
          ]}
        />
      </section>

      <section aria-labelledby="ins-versions" className={BLOCK}>
        <h3 id="ins-versions" className={HEADING}>
          Versions
        </h3>
        <Facts
          rows={[
            [
              "Policy",
              <a key="p" href={`#/policies/${encodeURIComponent(r.policy_version)}`} className="hover:underline">
                {r.policy_version}
              </a>,
              r.policy_hash ? <Hash value={r.policy_hash} /> : null,
            ],
            ["Engine", <Hash key="e" value={r.engine_hash} />],
            ["Decided by", <DeciderBadge key="d" decidedBy={r.decided_by} />],
            ["Content", <Hash key="c" value={model.detail.content_hash} />, r.content_hash && r.content_hash !== model.detail.content_hash ? "the label is of other content" : null],
            ["Label", r.label_id !== undefined ? `#${r.label_id}` : "–", r.labeled_at ? absTime(r.labeled_at) : null],
          ]}
        />
      </section>

      {gold !== null && gold !== undefined ? (
        <section aria-labelledby="ins-gold" className={BLOCK}>
          <h3 id="ins-gold" className={HEADING}>
            Dataset
          </h3>
          <Facts rows={[["EMSCAD label", gold ? "fraudulent" : "legitimate", "for evaluation only; the agent never sees it"]]} />
        </section>
      ) : null}
    </div>
  )
}

function ReviewItem({ review, current, policy }: { review: Json; current: Json | null; policy: Json }) {
  const overturned = review.outcome === "overturned"
  const earlier = current && review.label_id !== undefined && review.label_id !== current.label_id
  return (
    <li data-review={review.id} className="grid gap-1.5 rounded-lg border px-3 py-2.5">
      <div className="flex flex-wrap items-center gap-2 text-sm">
        <span className={cn("inline-flex items-center gap-1 font-medium", overturned ? "text-violating" : "text-ok")}>
          {overturned ? <RotateCcw className="size-3.5" aria-hidden="true" /> : <Check className="size-3.5" aria-hidden="true" />}
          {overturned ? "Overturned to" : "Confirmed"}
        </span>
        <VerdictBadge label={review.decision} size="sm" />
        {review.sections?.length ? <SectionList ids={review.sections} titles={sectionTitles(policy)} /> : null}
        <span className="ml-auto text-xs text-muted-foreground" title={absTime(review.created_at)}>
          {review.reviewer} · {relTime(review.created_at)}
        </span>
      </div>
      {review.note ? <p className="text-[13px] leading-relaxed">“{review.note}”</p> : <p className="text-xs text-muted-foreground italic">No note.</p>}
      {earlier ? (
        <p className="text-xs text-muted-foreground">
          On an earlier label (#{review.label_id}{review.model_label ? `, ${LABEL_TEXT[review.model_label] || review.model_label}` : ""}), not the current one.
        </p>
      ) : null}
    </li>
  )
}

function HistoryTab({ model, policy }: { model: CaseModel; policy: Json }) {
  const { detail, result } = model
  const reviews: Json[] = detail.reviews || []
  const history: Json[] = detail.history?.length ? detail.history : result ? [{ ...result, current: true }] : []
  return (
    <div className="grid gap-6">
      <section aria-labelledby="ins-reviews" className={BLOCK}>
        <h3 id="ins-reviews" className={HEADING}>
          Analyst reviews
          <span className="font-mono font-normal tracking-normal normal-case tnum">{reviews.length}</span>
        </h3>
        {reviews.length ? (
          <ol className="grid gap-2">
            {reviews.map((rv) => (
              <ReviewItem key={rv.id} review={rv} current={result} policy={policy} />
            ))}
          </ol>
        ) : (
          <p className="text-sm text-muted-foreground">No analyst has reviewed this posting yet.</p>
        )}
      </section>

      <section aria-labelledby="ins-labels" className={BLOCK}>
        <h3 id="ins-labels" className={HEADING}>
          Labels across policy versions
          <span className="font-mono font-normal tracking-normal normal-case tnum">{history.length}</span>
        </h3>
        {history.length ? (
          <ol className="grid gap-0">
            {history.map((x, i) => {
              const older = history[i + 1]
              const added = older ? (x.policy_sections || []).filter((s: string) => !(older.policy_sections || []).includes(s)) : []
              const dropped = older ? (older.policy_sections || []).filter((s: string) => !(x.policy_sections || []).includes(s)) : []
              const isCurrent = x.current || (result && x.label_id !== undefined && x.label_id === result.label_id)
              return (
                <li key={x.label_id ?? i} data-label-id={x.label_id} className="grid gap-1.5 border-b py-2.5 first:pt-0 last:border-b-0">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="w-7 font-mono text-xs font-medium tnum">{x.policy_version}</span>
                    <VerdictBadge label={x.label} size="sm" />
                    <SectionList ids={x.policy_sections} />
                    <ConfidenceMeter value={x.confidence} />
                    <span className="ml-auto flex items-center gap-2 text-xs text-muted-foreground">
                      {isCurrent ? (
                        <Pill tone="info" className="h-[18px]">
                          current
                        </Pill>
                      ) : null}
                      <time dateTime={x.labeled_at} title={absTime(x.labeled_at)}>
                        {shortDate(x.labeled_at)}
                      </time>
                    </span>
                  </div>
                  {older ? (
                    <p data-slot="label-delta" className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-muted-foreground">
                      <span>From {older.policy_version}:</span>
                      {older.label !== x.label ? (
                        <span className="inline-flex items-center gap-1">
                          <VerdictBadge label={older.label} size="sm" /> → <VerdictBadge label={x.label} size="sm" />
                        </span>
                      ) : (
                        <span>same label</span>
                      )}
                      {added.length ? (
                        <span className="inline-flex items-center gap-1">
                          added <SectionList ids={added} />
                        </span>
                      ) : null}
                      {dropped.length ? (
                        <span className="inline-flex items-center gap-1">
                          dropped
                          {dropped.map((s: string) => (
                            <SectionChip key={s} id={s} removed />
                          ))}
                        </span>
                      ) : null}
                      {!added.length && !dropped.length && older.label === x.label ? <span>same sections</span> : null}
                    </p>
                  ) : null}
                  <details className="group text-xs">
                    <summary className="cursor-pointer text-muted-foreground select-none hover:text-foreground">Rationale and route</summary>
                    <p className="mt-1.5 text-[13px] leading-relaxed">{x.rationale || "–"}</p>
                    <p className="mt-1 font-mono text-[11px] break-words text-muted-foreground">
                      {(x.route || []).join(" → ")}
                      {x.origin ? ` · ${x.origin}` : ""}
                      {x.decided_by ? ` · ${x.decided_by}` : ""}
                      {typeof x.confidence === "number" ? ` · ${fixed(x.confidence)}` : ""}
                    </p>
                  </details>
                </li>
              )
            })}
          </ol>
        ) : (
          <p className="text-sm text-muted-foreground">No labels yet.</p>
        )}
      </section>
    </div>
  )
}

export function Inspector({
  model,
  policy,
  policyError,
  tab,
  onTab,
  active,
  onFind,
  onFindHint,
  onGoToField,
  scrollRef,
}: {
  model: CaseModel
  policy: Json
  policyError: unknown
  tab: InspectorTab
  onTab: (t: InspectorTab) => void
  active: number | null
  onFind: (idx: number) => void
  onFindHint: (idx: number) => void
  onGoToField: (field: string) => void
  scrollRef: React.RefObject<HTMLDivElement | null>
}) {
  const reviews = model.detail.reviews?.length || 0
  const content = "min-h-0 flex-1 overflow-y-auto overscroll-contain px-4 pt-4 pb-6 lg:px-5"
  return (
    <Tabs value={tab} onValueChange={(v) => onTab(v as InspectorTab)} className="flex min-h-0 flex-1 flex-col gap-0">
      <div className="border-b px-3 lg:px-4">
        <TabsList variant="line" aria-label="Inspector" className="h-11">
          <TabsTrigger value="label" className="px-2.5">
            Label
            {model.result?.injection_flags?.length ? <TriangleAlert className="text-danger" aria-label="injection flagged" /> : null}
          </TabsTrigger>
          <TabsTrigger value="route" className="px-2.5">
            Route
          </TabsTrigger>
          <TabsTrigger value="history" className="px-2.5">
            History
            {reviews ? <span className="rounded-sm bg-muted px-1 font-mono text-[11px] text-muted-foreground tnum">{reviews}</span> : null}
          </TabsTrigger>
        </TabsList>
      </div>
      <TabsContent value="label" ref={tab === "label" ? scrollRef : undefined} className={content}>
        <LabelTab model={model} policy={policy} policyError={policyError} active={active} onFind={onFind} onFindHint={onFindHint} onGoToField={onGoToField} />
      </TabsContent>
      <TabsContent value="route" ref={tab === "route" ? scrollRef : undefined} className={content}>
        <RouteTab model={model} />
      </TabsContent>
      <TabsContent value="history" ref={tab === "history" ? scrollRef : undefined} className={content}>
        <HistoryTab model={model} policy={policy} />
      </TabsContent>
    </Tabs>
  )
}
