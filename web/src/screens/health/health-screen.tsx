import * as React from "react"
import { CircleAlert } from "lucide-react"
import { Button } from "@/components/ui/button"
import { Skeleton } from "@/components/ui/skeleton"
import { EmptyState } from "@/components/app/empty-state"
import { Page, PageHeader } from "@/components/app/page-header"
import { VerdictBadge } from "@/components/app/verdict-badge"
import { useTopics } from "@/hooks/use-store"
import { api, describeError, getHealth, getMode, sampleAdded, sampleNote, type Json } from "@/lib/api"
import { count, duration, LABEL_TEXT, LABELS, percent, relTime, usd } from "@/lib/format"
import { refreshStats } from "@/lib/stats"
import { state } from "@/lib/store"
import { cn } from "@/lib/utils"

const STATUS_TEXT: Record<string, string> = {
  ok: "Labeling normally",
  degraded: "Degraded",
  down: "Down",
}

const FILL: Record<string, string> = {
  VIOLATING: "bg-violating-solid",
  ALLOWED: "bg-allowed",
  NEEDS_REVIEW: "bg-review-soft border border-dashed border-review",
}

function useHealthDetails(): { h: Json; error: unknown } {
  const [h, setH] = React.useState<Json>(null)
  const [error, setError] = React.useState<unknown>(null)
  useTopics("stats")
  const at = state.statsAt
  React.useEffect(() => {
    let live = true
    api.healthDetails().then(
      (x: Json) => live && (setH(x), setError(null)),
      (e: unknown) => live && setError(e),
    )
    return () => {
      live = false
    }
  }, [at])
  return { h, error }
}

function Tile({ label, value, sub, title, className }: { label: string; value: React.ReactNode; sub?: React.ReactNode; title?: string; className?: string }) {
  return (
    <div title={title} data-slot="tile" className={cn("grid content-start gap-1 px-4 py-3.5", className)}>
      <dt className="text-xs text-muted-foreground">{label}</dt>
      <dd className="text-2xl leading-tight font-semibold tracking-tight">{value}</dd>
      {sub ? <dd className="text-xs text-muted-foreground">{sub}</dd> : null}
    </div>
  )
}

function Band({ title, caption, children }: { title: string; caption?: string; children: React.ReactNode }) {
  return (
    <section aria-label={title} className="grid gap-2">
      <div className="flex items-baseline justify-between gap-3">
        <h2 className="text-sm font-semibold">{title}</h2>
        {caption ? <p className="text-xs text-muted-foreground">{caption}</p> : null}
      </div>
      {children}
    </section>
  )
}

function LabelMix({ by }: { by: Record<string, number> }) {
  const total = LABELS.reduce((a, l) => a + (by[l] ?? 0), 0)
  return (
    <div className="grid gap-3 px-4 py-3.5" data-slot="label-mix">
      <div className="flex h-2.5 gap-0.5" role="img" aria-label={LABELS.map((l) => `${LABEL_TEXT[l]} ${count(by[l] ?? 0)}`).join(", ")}>
        {total
          ? LABELS.filter((l) => by[l]).map((l) => (
              <span
                key={l}
                title={`${LABEL_TEXT[l]}: ${count(by[l])} (${percent(by[l] / total, 0)})`}
                className={cn("h-full rounded-[3px] first:rounded-l-[4px] last:rounded-r-[4px]", FILL[l])}
                style={{ width: `${(by[l] / total) * 100}%` }}
              />
            ))
          : <span className="h-full w-full rounded-[4px] bg-muted" />}
      </div>
      <ul className="flex flex-wrap gap-x-6 gap-y-2">
        {LABELS.map((l) => (
          <li key={l} className="flex items-center gap-2 text-sm">
            <VerdictBadge label={l} size="sm" />
            <span className="font-mono tnum">{count(by[l] ?? 0)}</span>
            <span className="text-xs text-muted-foreground">{total ? percent((by[l] ?? 0) / total, 0) : "–"}</span>
          </li>
        ))}
      </ul>
    </div>
  )
}

function Workers({ workers }: { workers: Json[] }) {
  if (!workers.length) return <p className="px-4 py-3.5 text-sm text-muted-foreground">No worker has reported in the last 30 seconds.</p>
  return (
    <table className="w-full text-sm" aria-label="Workers">
      <thead>
        <tr className="border-b text-left text-xs text-muted-foreground">
          <th scope="col" className="h-8 px-4 font-medium">Worker</th>
          <th scope="col" className="h-8 px-4 font-medium">Engine</th>
          <th scope="col" className="h-8 px-4 font-medium">Status</th>
          <th scope="col" className="h-8 px-4 text-right font-medium">In flight</th>
          <th scope="col" className="h-8 px-4 text-right font-medium">Last seen</th>
        </tr>
      </thead>
      <tbody>
        {workers.map((w) => (
          <tr key={w.worker_id} className="border-b last:border-0">
            <td className="px-4 py-2 font-mono text-xs">{w.worker_id}</td>
            <td className="px-4 py-2 text-xs text-muted-foreground">{w.engine}</td>
            <td className={cn("px-4 py-2 text-xs font-medium", w.engine_status === "ok" ? "text-ok" : w.engine_status === "error" ? "text-danger" : "text-warn")} title={w.engine_error || undefined}>
              {w.engine_status}
            </td>
            <td className="px-4 py-2 text-right font-mono text-xs tnum">{count(w.in_flight ?? 0)}</td>
            <td className="px-4 py-2 text-right font-mono text-xs text-muted-foreground tnum">{w.last_seen_s ?? "–"} s ago</td>
          </tr>
        ))}
      </tbody>
    </table>
  )
}

export function HealthScreen() {
  useTopics("stats", "mode", "policies")
  const { h, error } = useHealthDetails()
  const s = state.stats
  const status: string = h?.status || getHealth()?.status || "unknown"
  const busy = !s && !state.statsError

  let body: React.ReactNode
  if (!s && state.statsError) {
    body = (
      <div className="rounded-lg border">
        <EmptyState
          icon={CircleAlert}
          tone="error"
          title="The statistics did not load"
          description={describeError(state.statsError)}
          action={
            <Button variant="outline" size="sm" onClick={() => refreshStats()}>
              Try again
            </Button>
          }
        />
      </div>
    )
  } else if (!s) {
    body = <Skeleton className="h-64 w-full" />
  } else {
    const q = s.queue || {}
    const per1k = typeof s.cost_per_1k_usd === "number" ? s.cost_per_1k_usd : null
    body = (
      <div className="grid gap-8">
        <Band title="Decisions" caption={`${count(s.labels_24h ?? 0)} labels in the last 24 h · ${count(s.postings ?? 0)} postings stored`}>
          <dl className="grid divide-y rounded-lg border md:grid-cols-[2fr_1fr_1fr_1fr] md:divide-x md:divide-y-0">
            <div className="grid content-start">
              <dt className="px-4 pt-3.5 text-xs text-muted-foreground">Current labels</dt>
              <dd>
                <LabelMix by={s.by_label || {}} />
              </dd>
            </div>
            <Tile label="Sent to review" value={percent(s.review_rate, 1)} sub="of current labels are NEEDS_REVIEW" title="Share of current labels the agent sent to NEEDS_REVIEW" />
            <Tile label="Analyst reviews" value={count(s.reviewed ?? 0)} sub="labels confirmed or overturned" />
            <Tile label="Overturned" value={percent(s.overturn_rate, 0)} sub="of analyst reviews changed the label" />
          </dl>
        </Band>
        <Band title="Work waiting" caption={typeof q.oldest_live_wait_s === "number" ? `oldest live item waiting ${duration(q.oldest_live_wait_s * 1000)}` : undefined}>
          <dl className="grid grid-cols-3 divide-x rounded-lg border">
            <Tile label="Live lane" value={count(q.live ?? 0)} sub="new postings, labeled first" />
            <Tile label="Backfill lane" value={count(q.backfill ?? 0)} sub="re-labels after a publish" />
            <Tile label="Failed" value={count(q.failed ?? 0)} sub="after every retry (dead-letter)" className={q.failed ? "[&_dd:first-of-type]:text-danger" : undefined} />
          </dl>
        </Band>
        <Band title="Cost and latency" caption="last 24 h, live lane">
          <dl className="grid grid-cols-2 divide-x rounded-lg border md:grid-cols-4">
            <Tile label="Cost per 1,000 labels" value={per1k === null ? "–" : usd(per1k)} sub={`${usd(s.cost_usd_24h)} spent, re-labels included`} />
            <Tile label="Submit to label, p50" value={duration(s.latency_ms?.p50)} sub={`p95 ${duration(s.latency_ms?.p95)}`} />
            <Tile label="Within 60 s" value={percent(s.within_60s_share, 1)} sub={`of ${count(s.latency_ms?.n ?? 0)} live labels`} />
            <Tile label="Model time, p50" value={duration(s.engine_latency_ms?.p50)} sub={`p95 ${duration(s.engine_latency_ms?.p95)}`} />
          </dl>
        </Band>
        <Band title="Workers" caption={h ? `${count((h.workers || []).length)} reporting` : undefined}>
          <div className="rounded-lg border">{h ? <Workers workers={h.workers || []} /> : <p className="px-4 py-3.5 text-sm text-muted-foreground">{error ? `Worker list unavailable: ${describeError(error)}` : "Loading…"}</p>}</div>
        </Band>
      </div>
    )
  }

  return (
    <Page data-screen="health" aria-label="Pipeline health">
      <PageHeader
        title="Pipeline health"
        description={getMode() === "mock" ? `${sampleNote()} The numbers and workers are that moment's.` : "Refreshed every 15 s while this tab is visible."}
        actions={
          <Button variant="outline" size="sm" onClick={() => refreshStats()}>
            Refresh
          </Button>
        }
      />
      <div aria-busy={busy} className="grid gap-8">
        <p role="status" data-slot="health-status" data-status={status} className="flex flex-wrap items-center gap-x-3 gap-y-1 text-sm">
          <span className={cn("inline-flex items-center gap-2 font-medium", status === "ok" ? "text-ok" : status === "down" ? "text-danger" : "text-warn")}>
            <span aria-hidden="true" className="size-2 rounded-full bg-current" />
            {STATUS_TEXT[status] || status}
          </span>
          {h?.engine ? <span className="text-muted-foreground">engine {h.engine}{h.engine_status ? `, ${h.engine_status}` : ""}</span> : null}
          {h?.active_policy || state.activeVersion ? <span className="text-muted-foreground">active policy <span className="font-mono">{h?.active_policy || state.activeVersion}</span></span> : null}
          {state.statsAt ? <span className="text-muted-foreground">updated {relTime(state.statsAt)}</span> : null}
        </p>
        {sampleAdded().length ? (
          <div data-slot="sample-added" className="grid gap-1 text-xs text-muted-foreground">
            <p className="font-medium">Sent to the recorded stack beyond its seed</p>
            <ul className="grid list-disc gap-0.5 pl-4">
              {sampleAdded().map((a) => (
                <li key={a}>{a}</li>
              ))}
            </ul>
          </div>
        ) : null}
        {body}
      </div>
    </Page>
  )
}
