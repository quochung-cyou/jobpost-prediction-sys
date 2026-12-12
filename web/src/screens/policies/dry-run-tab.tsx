import * as React from "react"
import { ArrowRight, CircleAlert, FlaskConical } from "lucide-react"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { Skeleton } from "@/components/ui/skeleton"
import { Spinner } from "@/components/ui/spinner"
import { EmptyState } from "@/components/app/empty-state"
import { Pill } from "@/components/app/pills"
import { ProgressLine, StatusWord } from "@/components/app/progress-line"
import { SectionChip, SectionList } from "@/components/app/section-chip"
import { VerdictBadge } from "@/components/app/verdict-badge"
import { PolicyAdminNote } from "@/components/shell/publish-gate"
import { api, describeError, type Json } from "@/lib/api"
import { mayWritePolicies } from "@/lib/auth"
import { bySectionId, clock, count, fixed, LABEL_TEXT, percent, plural, relTime, usd } from "@/lib/format"
import { sectionTitles } from "@/lib/policy"
import { caseHref } from "@/lib/router"
import { cn } from "@/lib/utils"
import { SAMPLE_TEXT, sampleText, shortHash, startDryRun } from "./logic"
import { usePoll } from "./use-poll"

const SAMPLE_NOTE: Record<string, string> = {
  dev_val: "gold labels: quality and deltas",
  recent: "no gold labels: changes only",
}
const BASELINE_TEXT: Record<string, string> = {
  rerun: "re-run on the same sample",
  stored: "its stored labels",
}

const running = (r: Json) => r && (r.status === "running" || r.status === "queued")

function Band({ title, caption, children, className }: { title: string; caption?: React.ReactNode; children: React.ReactNode; className?: string }) {
  return (
    <section aria-label={title} className={cn("grid gap-2", className)}>
      <div className="flex flex-wrap items-baseline justify-between gap-x-3">
        <h3 className="text-sm font-semibold">{title}</h3>
        {caption ? <p className="text-xs text-muted-foreground">{caption}</p> : null}
      </div>
      {children}
    </section>
  )
}

function Tile({ label, value, sub, tone }: { label: string; value: React.ReactNode; sub?: React.ReactNode; tone?: "danger" }) {
  return (
    <div data-slot="tile" className="grid content-start gap-1 px-4 py-3">
      <dt className="text-xs text-muted-foreground">{label}</dt>
      <dd className={cn("text-xl leading-tight font-semibold tracking-tight tnum", tone === "danger" && "text-danger")}>{value}</dd>
      {sub ? <dd className="text-xs text-muted-foreground">{sub}</dd> : null}
    </div>
  )
}

function Delta({ a, b, digits = 3, pct = false }: { a: number | null | undefined; b: number | null | undefined; digits?: number; pct?: boolean }) {
  if (a === null || a === undefined || b === null || b === undefined) return <span className="text-muted-foreground">–</span>
  const d = b - a
  const text = pct ? `${d > 0 ? "+" : d < 0 ? "−" : "±"}${Math.abs(d * 100).toFixed(1)} pt` : `${d > 0 ? "+" : d < 0 ? "−" : "±"}${Math.abs(d).toFixed(digits)}`
  return <span className={cn("tnum", d > 0 ? "text-ok" : d < 0 ? "text-danger" : "text-muted-foreground")}>{text}</span>
}

function Interval({ c }: { c: Json }) {
  if (!c) return <span className="text-muted-foreground">–</span>
  return (
    <span className="tnum text-muted-foreground" title={typeof c.p_b_better === "number" ? `P(new better) ${fixed(c.p_b_better, 2)}` : undefined}>
      [{fixed(c.ci_low, 3)}, {fixed(c.ci_high, 3)}]
    </span>
  )
}

function Metrics({ run, oldV, newV }: { run: Json; oldV: string; newV: string }) {
  const a = run.metrics_old || {}
  const b = run.metrics_new || {}
  const c = run.comparison || {}
  const gold = (b.n_gold ?? a.n_gold ?? 0) > 0
  const rows: { name: string; k: string; m?: "flagged" | "strict"; ci?: Json }[] = [
    { name: "Sent to review", k: "review_rate" },
    ...(gold
      ? [
          { name: "Flagged precision", k: "precision", m: "flagged" as const },
          { name: "Flagged recall", k: "recall", m: "flagged" as const },
          { name: "Flagged F1", k: "f1", m: "flagged" as const, ci: c.delta_f1_flagged },
          { name: "Strict precision", k: "precision", m: "strict" as const },
          { name: "Strict recall", k: "recall", m: "strict" as const },
          { name: "Strict F1", k: "f1", m: "strict" as const, ci: c.delta_f1_strict },
        ]
      : []),
  ]
  const get = (m: Json, r: (typeof rows)[number]) => (r.m ? m[r.m]?.[r.k] : m[r.k])
  return (
    <div className="overflow-hidden rounded-lg border">
      <table className="w-full text-sm" aria-label="Quality under both versions">
        <thead>
          <tr className="border-b text-left text-xs text-muted-foreground">
            <th scope="col" className="h-8 px-4 font-medium">On {count(a.n ?? run.total)} postings</th>
            <th scope="col" className="h-8 px-4 text-right font-medium"><span className="font-mono">{oldV}</span> active</th>
            <th scope="col" className="h-8 px-4 text-right font-medium"><span className="font-mono">{newV}</span></th>
            <th scope="col" className="h-8 px-4 text-right font-medium">Change</th>
            <th scope="col" className="h-8 px-4 text-right font-medium">95% interval of the change</th>
          </tr>
        </thead>
        <tbody className="font-mono text-xs">
          {rows.map((r) => {
            const x = get(a, r)
            const y = get(b, r)
            const isRate = r.k === "review_rate"
            return (
              <tr key={r.name} className="border-b last:border-0">
                <th scope="row" className="px-4 py-2 text-left font-sans text-[13px] font-normal">{r.name}</th>
                <td className="px-4 py-2 text-right tnum">{isRate ? percent(x, 1) : fixed(x, 3)}</td>
                <td className="px-4 py-2 text-right tnum">{isRate ? percent(y, 1) : fixed(y, 3)}</td>
                <td className="px-4 py-2 text-right">{isRate ? <Delta a={x} b={y} pct /> : <Delta a={x} b={y} />}</td>
                <td className="px-4 py-2 text-right">{r.ci ? <Interval c={r.ci} /> : <span className="text-muted-foreground">–</span>}</td>
              </tr>
            )
          })}
        </tbody>
      </table>
      {!gold ? <p className="border-t px-4 py-2 text-xs text-muted-foreground">This sample has no gold labels, so only the label changes are measured.</p> : null}
    </div>
  )
}

function Moves({ transitions }: { transitions: Record<string, number> }) {
  const moves = Object.entries(transitions || {}).filter(([k]) => k.split("->")[0] !== k.split("->")[1])
  if (!moves.length) return <p className="text-sm text-muted-foreground">No label moved; only cited sections changed.</p>
  return (
    <ul className="flex flex-wrap gap-x-6 gap-y-2" data-slot="label-moves">
      {moves.map(([k, v]) => {
        const [from, to] = k.split("->")
        return (
          <li key={k} className="flex items-center gap-1.5 text-sm">
            <VerdictBadge label={from} size="sm" />
            <ArrowRight aria-label="to" className="size-3.5 text-muted-foreground" />
            <VerdictBadge label={to} size="sm" />
            <span className="ml-1 font-mono tnum">{count(v)}</span>
          </li>
        )
      })}
    </ul>
  )
}

function BySection({ changed, titles }: { changed: Json[]; titles: Record<string, string> }) {
  const rows = React.useMemo(() => {
    const by = new Map<string, { gained: number; lost: number; moves: Map<string, number> }>()
    for (const c of changed) {
      const a = new Set<string>(c.old_sections || [])
      const b = new Set<string>(c.new_sections || [])
      for (const s of new Set([...a, ...b])) {
        const gained = b.has(s) && !a.has(s)
        const lost = a.has(s) && !b.has(s)
        const moved = c.old_label !== c.new_label && (b.has(s) || lost)
        if (!gained && !lost && !moved) continue
        if (!by.has(s)) by.set(s, { gained: 0, lost: 0, moves: new Map() })
        const r = by.get(s)!
        if (gained) r.gained++
        if (lost) r.lost++
        if (moved) {
          const k = `${c.old_label}->${c.new_label}`
          r.moves.set(k, (r.moves.get(k) || 0) + 1)
        }
      }
    }
    return [...by.entries()].sort(([x], [y]) => bySectionId(x, y))
  }, [changed])
  if (!rows.length) return <p className="text-sm text-muted-foreground">No section is cited differently.</p>
  return (
    <div className="overflow-hidden rounded-lg border">
      <table className="w-full text-sm" aria-label="Label shifts by section" data-slot="by-section">
        <thead>
          <tr className="border-b text-left text-xs text-muted-foreground">
            <th scope="col" className="h-8 px-4 font-medium">Section</th>
            <th scope="col" className="h-8 px-4 text-right font-medium">Now cited</th>
            <th scope="col" className="h-8 px-4 text-right font-medium">No longer cited</th>
            <th scope="col" className="h-8 px-4 font-medium">Label moves among them</th>
          </tr>
        </thead>
        <tbody>
          {rows.map(([s, r]) => (
            <tr key={s} data-section-row={s} className="border-b last:border-0">
              <td className="px-4 py-2">
                <span className="flex items-center gap-2">
                  <SectionChip id={s} />
                  <span className="truncate text-[13px]">{titles[s] || ""}</span>
                </span>
              </td>
              <td className="px-4 py-2 text-right font-mono text-xs tnum">{r.gained ? `+${count(r.gained)}` : "–"}</td>
              <td className="px-4 py-2 text-right font-mono text-xs tnum">{r.lost ? `−${count(r.lost)}` : "–"}</td>
              <td className="px-4 py-2 text-xs">
                {r.moves.size ? (
                  <span className="flex flex-wrap gap-x-4 gap-y-1">
                    {[...r.moves.entries()].map(([k, v]) => {
                      const [from, to] = k.split("->")
                      return (
                        <span key={k} className="whitespace-nowrap">
                          {LABEL_TEXT[from] || from} → {LABEL_TEXT[to] || to} <span className="font-mono tnum">{count(v)}</span>
                        </span>
                      )
                    })}
                  </span>
                ) : (
                  <span className="text-muted-foreground">sections only</span>
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

function Changed({ run, titles }: { run: Json; titles: Record<string, string> }) {
  const items: Json[] = run.changed || []
  if (!items.length) return <p className="text-sm text-muted-foreground">No posting changes label or sections.</p>
  const more = (run.changed_total ?? items.length) - items.length
  return (
    <div className="overflow-hidden rounded-lg border">
      <table className="w-full text-sm" aria-label="Changed postings" data-slot="changed">
        <thead>
          <tr className="border-b text-left text-xs text-muted-foreground">
            <th scope="col" className="h-8 px-4 font-medium">Posting</th>
            <th scope="col" className="h-8 px-4 font-medium">Label</th>
            <th scope="col" className="h-8 px-4 font-medium">Sections</th>
            <th scope="col" className="h-8 px-4 font-medium">Gold</th>
          </tr>
        </thead>
        <tbody>
          {items.map((c) => (
            <tr key={c.job_id} data-job={c.job_id} className="border-b last:border-0 hover:bg-muted/40">
              <td className="px-4 py-2">
                <a href={caseHref(c.job_id)} className="grid rounded-sm outline-offset-2 hover:underline">
                  <span className="truncate text-[13px] font-medium">{(c.title || "").trim() || "(no title)"}</span>
                  <span className="font-mono text-xs text-muted-foreground">#{c.job_id}</span>
                </a>
              </td>
              <td className="px-4 py-2">
                <span className="flex items-center gap-1.5">
                  <VerdictBadge label={c.old_label} size="sm" className={c.old_label !== c.new_label ? "opacity-70" : undefined} />
                  <ArrowRight aria-label="to" className="size-3.5 text-muted-foreground" />
                  <VerdictBadge label={c.new_label} size="sm" />
                </span>
              </td>
              <td className="px-4 py-2">
                <span className="flex flex-wrap items-center gap-1.5">
                  <SectionList ids={c.old_sections} titles={titles} />
                  <ArrowRight aria-label="to" className="size-3.5 text-muted-foreground" />
                  <SectionList ids={c.new_sections} titles={titles} />
                </span>
              </td>
              <td className="px-4 py-2 text-xs">
                {c.gold === 1 ? "fraudulent" : c.gold === 0 ? "legitimate" : <span className="text-muted-foreground">–</span>}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      {more > 0 ? <p className="border-t px-4 py-2 text-xs text-muted-foreground">and {plural(more, "more posting")} not listed</p> : null}
    </div>
  )
}

export function DryRunResult({ run, policy }: { run: Json; policy: Json }) {
  const titles = React.useMemo(() => sectionTitles(policy), [policy])
  const exact = run.policy_hash && run.policy_hash === policy.content_hash
  const base = run.baseline_version || "active"
  const head = (
    <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
      <h3 className="text-sm font-semibold">Dry run #{run.id ?? run.dry_run_id}</h3>
      <StatusWord status={run.status} />
      {exact ? (
        <Pill tone="ok" title={`content hash ${run.policy_hash}`}>this content</Pill>
      ) : run.policy_hash ? (
        <Pill tone="warn" title={`content hash ${run.policy_hash}; the draft is now ${policy.content_hash}`}>older content</Pill>
      ) : null}
      <span className="text-xs text-muted-foreground">
        {sampleText(run.sample)}, {plural(run.total ?? 0, "posting")} · against <span className="font-mono">{base}</span>{" "}
        {BASELINE_TEXT[run.baseline] || run.baseline} · started {relTime(run.created_at)}
        {run.finished_at ? ` · finished ${clock(run.finished_at)}` : ""}
      </span>
    </div>
  )
  if (running(run)) {
    return (
      <div data-slot="dry-run" data-status={run.status} className="grid gap-3 rounded-lg border px-4 py-3">
        {head}
        <ProgressLine done={(run.done || 0) + (run.failed || 0)} total={run.total || 0} text={`${count((run.done || 0) + (run.failed || 0))} of ${count(run.total)} labeled twice`} />
      </div>
    )
  }
  if (run.status !== "done") {
    return (
      <div data-slot="dry-run" data-status={run.status} className="grid gap-2 rounded-lg border px-4 py-3">
        {head}
        <p className="text-sm text-danger">{run.error || `The dry run ${run.status}.`}</p>
      </div>
    )
  }
  const changedTotal = run.changed_total ?? (run.changed || []).length
  const a = run.metrics_old || {}
  const b = run.metrics_new || {}
  return (
    <div data-slot="dry-run" data-status="done" className="grid gap-6">
      {head}
      <dl className="grid grid-cols-2 divide-x divide-y rounded-lg border md:grid-cols-4 md:divide-y-0">
        <Tile label="Labels changed" value={`${count(changedTotal)} of ${count(run.total)}`} sub={`${percent(run.total ? changedTotal / run.total : 0, 0)} of the sample moves label or sections`} />
        <Tile label="Sent to review" value={percent(b.review_rate, 1)} sub={<>was {percent(a.review_rate, 1)} under <span className="font-mono">{base}</span></>} />
        <Tile
          label="Item errors"
          value={count(run.failed || 0)}
          tone={run.failed ? "danger" : undefined}
          sub={run.failed ? "failed on either side; publishing needs none" : `none of ${count(run.total)}, on either side`}
        />
        <Tile label="Cost" value={usd(run.cost_usd)} sub={`both versions, ${usd(run.total ? (run.cost_usd || 0) / run.total : 0)} a posting`} />
      </dl>
      <Band title="Label moves" caption={`${base} → ${run.policy_version}`}>
        <Moves transitions={run.comparison?.transitions || {}} />
      </Band>
      <Band title="Quality on the gold labels" caption="flagged counts NEEDS_REVIEW as caught; strict counts only VIOLATING">
        <Metrics run={run} oldV={base} newV={run.policy_version} />
      </Band>
      <Band title="Label shifts by section" caption="among the changed postings">
        <BySection changed={run.changed || []} titles={titles} />
      </Band>
      <Band title="Changed postings" caption={`${plural(changedTotal, "posting")}; each opens its case`}>
        <Changed run={run} titles={titles} />
      </Band>
    </div>
  )
}

function RunForm({ version, active, onStarted, busy }: { version: string; active: string | null; onStarted: (id: number) => void; busy: boolean }) {
  const [sample, setSample] = React.useState("dev_val")
  const [limit, setLimit] = React.useState("200")
  const [baseline, setBaseline] = React.useState("rerun")
  const [error, setError] = React.useState("")
  const [starting, setStarting] = React.useState(false)
  const n = Number(limit)
  const valid = Number.isInteger(n) && n >= 1
  return (
    <form
      aria-label="Start a dry run"
      className="flex flex-wrap items-end gap-x-4 gap-y-3 rounded-lg border bg-muted/30 px-4 py-3"
      onSubmit={async (e) => {
        e.preventDefault()
        if (!valid || starting) return
        setStarting(true)
        setError("")
        try {
          onStarted(await startDryRun(version, { sample, limit: n, baseline }))
        } catch (ex) {
          setError(describeError(ex))
        } finally {
          setStarting(false)
        }
      }}
    >
      <div className="grid gap-1.5">
        <Label htmlFor="dry-sample" className="text-xs">
          Sample <span className="font-normal text-muted-foreground">({SAMPLE_NOTE[sample]})</span>
        </Label>
        <Select value={sample} onValueChange={setSample}>
          <SelectTrigger id="dry-sample" size="sm" className="w-60">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            {Object.entries(SAMPLE_TEXT).map(([k, v]) => (
              <SelectItem key={k} value={k}>
                {v}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </div>
      <div className="grid gap-1.5">
        <Label htmlFor="dry-limit" className="text-xs">Postings, at most</Label>
        <Input id="dry-limit" inputMode="numeric" value={limit} onChange={(e) => setLimit(e.target.value)} aria-invalid={!valid || undefined} className="h-8 w-24 font-mono" />
      </div>
      <div className="grid gap-1.5">
        <Label htmlFor="dry-baseline" className="text-xs">
          Compare with {active ? <span className="font-mono">{active}</span> : "the active version"}
        </Label>
        <Select value={baseline} onValueChange={setBaseline}>
          <SelectTrigger id="dry-baseline" size="sm" className="w-60">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="rerun">Re-run on the same sample</SelectItem>
            <SelectItem value="stored">Its stored labels</SelectItem>
          </SelectContent>
        </Select>
      </div>
      <Button type="submit" size="sm" disabled={!valid || starting || busy}>
        {starting ? <Spinner className="size-3.5" /> : <FlaskConical aria-hidden="true" />}
        Run the dry run
      </Button>
      {busy ? <p className="text-xs text-muted-foreground">A dry run of this version is running.</p> : null}
      {error ? (
        <p role="alert" className="basis-full text-sm text-danger">
          {error}
        </p>
      ) : null}
    </form>
  )
}

export function DryRunTab({ policy, activeVersion }: { policy: Json; activeVersion: string | null }) {
  const version: string = policy.version
  const runs = usePoll(() => api.listDryRuns(version) as Promise<Json[]>, (list) => (list.some(running) ? 2000 : null), [version])
  const [picked, setPicked] = React.useState<number | null>(null)
  const list = runs.data || []
  const selected = picked ?? (list[0]?.id ?? null)
  const detail = usePoll(
    selected === null ? null : () => api.getDryRun(selected),
    (r) => (running(r) ? 600 : null),
    [selected],
  )
  const run = detail.data && (detail.data.id ?? detail.data.dry_run_id) === selected ? detail.data : null
  React.useEffect(() => {
    if (run && !running(run)) runs.reload()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [run?.status])

  let body: React.ReactNode
  if (runs.error && !runs.data) {
    body = (
      <div className="rounded-lg border">
        <EmptyState icon={CircleAlert} tone="error" title="The dry runs did not load" description={describeError(runs.error)} />
      </div>
    )
  } else if (!runs.data) {
    body = <Skeleton className="h-48 w-full" />
  } else if (selected === null) {
    body = (
      <div className="rounded-lg border border-dashed">
        <EmptyState
          icon={FlaskConical}
          title={`No dry run of ${version} yet`}
          description={`A dry run labels a sample under ${version} and under ${activeVersion || "the active version"} and shows what changes. Nothing is written; publishing needs one of exactly this content.`}
        />
      </div>
    )
  } else if (!run) {
    body = detail.error ? (
      <p className="text-sm text-danger">{describeError(detail.error)}</p>
    ) : (
      <Skeleton className="h-48 w-full" />
    )
  } else {
    body = <DryRunResult run={run} policy={policy} />
  }

  return (
    <section data-tab="dryrun" aria-label="Dry run" aria-busy={!runs.data && !runs.error} className="grid gap-5">
      {mayWritePolicies() ? (
        <RunForm
          version={version}
          active={activeVersion}
          busy={list.some(running)}
          onStarted={(id) => {
            setPicked(id)
            runs.reload()
          }}
        />
      ) : (
        <PolicyAdminNote who={false}>A policy admin starts the dry runs of {version}.</PolicyAdminNote>
      )}
      <div className="grid gap-5 xl:grid-cols-[1fr_15rem]">
        <div className="min-w-0">{body}</div>
        {list.length ? (
          <nav aria-label="Dry runs of this version" className="grid content-start gap-1">
            <p className="px-2 text-xs font-medium text-muted-foreground">Runs of {version}</p>
            {list.map((r) => {
              const id = r.id ?? r.dry_run_id
              return (
                <button
                  key={id}
                  type="button"
                  aria-current={id === selected ? "true" : undefined}
                  onClick={() => setPicked(id)}
                  className={cn(
                    "grid gap-0.5 rounded-md px-2 py-1.5 text-left text-xs hover:bg-muted",
                    id === selected && "bg-brand-soft text-foreground",
                  )}
                >
                  <span className="flex items-center gap-2">
                    <span className="font-mono font-medium">#{id}</span>
                    <StatusWord status={r.status} />
                    <span className="ml-auto text-muted-foreground">{relTime(r.created_at)}</span>
                  </span>
                  <span className="text-muted-foreground">
                    {sampleText(r.sample)}, {count(r.total)}
                    {r.failed ? `, ${count(r.failed)} failed` : ""}
                  </span>
                </button>
              )
            })}
            <p className="px-2 pt-1 text-[11px] text-muted-foreground">
              Content now <span className="font-mono">{shortHash(policy.content_hash)}</span>
            </p>
          </nav>
        ) : null}
      </div>
    </section>
  )
}
