import { useTopics } from "@/hooks/use-store"
import { describeError } from "@/lib/api"
import { count, duration, LABEL_TEXT, LABELS, percent, relTime, usd } from "@/lib/format"
import { state } from "@/lib/store"
import { cn } from "@/lib/utils"

function Row({ k, v, sub, title, mark }: { k: string; v: React.ReactNode; sub?: React.ReactNode; title?: string; mark?: string }) {
  return (
    <div title={title} className="flex items-baseline justify-between gap-2 py-[3px]">
      <dt className="flex min-w-0 items-center gap-1.5 truncate text-sidebar-muted-foreground">
        {mark ? <span aria-hidden="true" className={cn("size-1.5 shrink-0 rounded-[2px]", mark)} /> : null}
        {k}
      </dt>
      <dd className="shrink-0 text-right font-mono text-sidebar-foreground tnum">
        {v}
        {sub ? <span className="text-sidebar-muted-foreground">{sub}</span> : null}
      </dd>
    </div>
  )
}

const MARK: Record<string, string> = { VIOLATING: "bg-violating-solid", ALLOWED: "bg-allowed", NEEDS_REVIEW: "border border-dashed border-review" }

export function StatsLedger() {
  useTopics("stats")
  const s = state.stats
  if (!s) {
    return (
      <p data-slot="ledger" className="px-2 text-xs text-sidebar-muted-foreground">
        {state.statsError ? `Statistics unavailable: ${describeError(state.statsError)}` : "Loading statistics…"}
      </p>
    )
  }
  const by = s.by_label || {}
  const per1k = typeof s.cost_per_1k_usd === "number" ? s.cost_per_1k_usd : null
  const q = s.queue || {}
  return (
    <div data-slot="ledger" role="region" aria-label="Labeling statistics" className="px-2 text-xs">
      <dl className="divide-y divide-sidebar-border/70">
        <div className="pb-1.5">
          {LABELS.map((l) => (
            <Row key={l} k={LABEL_TEXT[l]} v={count(by[l] ?? 0)} mark={MARK[l]} title={`${LABEL_TEXT[l]}: labels in the store`} />
          ))}
        </div>
        <div className="py-1.5">
          <Row k="Review rate" v={percent(s.review_rate, 1)} title="Share of current labels the agent sent to NEEDS_REVIEW" />
          <Row k="Analyst reviews" v={count(s.reviewed ?? 0)} title="Labels an analyst confirmed or overturned" />
          <Row k="Overturned" v={percent(s.overturn_rate, 0)} title="Share of the analyst reviews that changed the label" />
        </div>
        <div className="py-1.5">
          <Row k="Queue" v={count(q.live ?? 0)} sub=" live" title="Postings waiting on the live lane" />
          <Row k="" v={count(q.backfill ?? 0)} sub=" backfill" title="Re-label work waiting on the backfill lane" />
          {q.failed ? <Row k="" v={count(q.failed)} sub=" failed" title="Items that failed after retries" /> : null}
        </div>
        <div className="pt-1.5">
          <Row
            k="Cost / 1k"
            v={per1k === null ? "–" : usd(per1k)}
            title={`Model spend per 1,000 labels written in the last 24 h, re-labels included (${usd(s.cost_usd_24h)} total)`}
          />
          <Row
            k="Latency"
            v={duration(s.latency_ms?.p50)}
            sub={` · ${duration(s.latency_ms?.p95)}`}
            title={`Submit to label on the live lane, last 24 h: p50 ${duration(s.latency_ms?.p50)}, p95 ${duration(s.latency_ms?.p95)}${typeof s.within_60s_share === "number" ? ` (${percent(s.within_60s_share, 1)} within 60 s)` : ""}`}
          />
          <p className="pt-0.5 text-right text-[11px] text-sidebar-muted-foreground">p50 · p95</p>
        </div>
      </dl>
      {state.statsError ? <p className="pt-1 text-[11px] text-warn">stale, {relTime(state.statsAt)}</p> : null}
    </div>
  )
}
