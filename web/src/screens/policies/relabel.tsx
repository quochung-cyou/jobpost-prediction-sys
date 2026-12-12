import * as React from "react"
import { CirclePause, RotateCw } from "lucide-react"
import { Button } from "@/components/ui/button"
import { Checkbox } from "@/components/ui/checkbox"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { RadioGroup, RadioGroupItem } from "@/components/ui/radio-group"
import { Skeleton } from "@/components/ui/skeleton"
import { Spinner } from "@/components/ui/spinner"
import { ConfirmDialog } from "@/components/app/confirm-dialog"
import { EmptyState } from "@/components/app/empty-state"
import { ProgressLine, StatusWord } from "@/components/app/progress-line"
import { SectionList } from "@/components/app/section-chip"
import { VerdictBadge } from "@/components/app/verdict-badge"
import { PolicyAdminNote } from "@/components/shell/publish-gate"
import { api, describeError, type Json } from "@/lib/api"
import { mayWritePolicies } from "@/lib/auth"
import { conflictText } from "@/lib/conflicts"
import { absTime, count, plural, relTime } from "@/lib/format"
import { isFinished } from "@/lib/jobs"
import { caseHref } from "@/lib/router"
import { refreshStats } from "@/lib/stats"
import { toast } from "@/lib/toast"
import { cn } from "@/lib/utils"
import { daysValid, DEFAULT_OPTIONS, pauseReason, policyHref, relabelSpec, UNFINISHED_RELABEL, type RelabelOptions } from "./logic"
import { usePoll } from "./use-poll"

export function OptionsFields({
  value,
  onChange,
  version,
  global,
  allowNone = true,
  idPrefix,
}: {
  value: RelabelOptions
  onChange: (o: RelabelOptions) => void
  version: string
  global: boolean
  allowNone?: boolean
  idPrefix: string
}) {
  const set = (patch: Partial<RelabelOptions>) => onChange({ ...value, ...patch })
  const off = value.mode === "none"
  return (
    <fieldset className="grid gap-4">
      <legend className="sr-only">Re-label</legend>
      <RadioGroup value={value.mode} onValueChange={(m) => set({ mode: m as RelabelOptions["mode"] })} className="grid gap-2.5" aria-label="What to re-label">
        <label htmlFor={`${idPrefix}-affected`} className="flex items-start gap-2.5 text-sm">
          <RadioGroupItem id={`${idPrefix}-affected`} value="affected" className="mt-0.5" />
          <span className="grid gap-0.5">
            <span className="font-medium">Labels the change can affect</span>
            <span className="text-xs text-muted-foreground">
              {global
                ? "This change is global, so it can move any label: the API re-labels every label in the window either way."
                : "Not ALLOWED, citing a changed section, or hit by a changed section's tier-0 hints."}
            </span>
          </span>
        </label>
        <label htmlFor={`${idPrefix}-all`} className="flex items-start gap-2.5 text-sm">
          <RadioGroupItem id={`${idPrefix}-all`} value="all" className="mt-0.5" />
          <span className="grid gap-0.5">
            <span className="font-medium">Every label in the window</span>
            <span className="text-xs text-muted-foreground">The safest and the most expensive.</span>
          </span>
        </label>
        {allowNone ? (
          <label htmlFor={`${idPrefix}-none`} className="flex items-start gap-2.5 text-sm">
            <RadioGroupItem id={`${idPrefix}-none`} value="none" className="mt-0.5" />
            <span className="grid gap-0.5">
              <span className="font-medium">No re-label</span>
              <span className="text-xs text-muted-foreground">Current labels stay as they are until a re-label is started by hand.</span>
            </span>
          </label>
        ) : null}
      </RadioGroup>
      <div className={cn("flex flex-wrap items-end gap-x-6 gap-y-3", off && "opacity-50")}>
        <div className="grid gap-1.5">
          <Label htmlFor={`${idPrefix}-days`} className="text-xs">
            Window: labels from the last
          </Label>
          <div className="flex items-center gap-2">
            <Input
              id={`${idPrefix}-days`}
              inputMode="numeric"
              disabled={off}
              value={value.days}
              onChange={(e) => set({ days: e.target.value })}
              aria-invalid={!daysValid(value) || undefined}
              aria-describedby={`${idPrefix}-days-note`}
              className="h-8 w-24 font-mono"
            />
            <span className="text-sm text-muted-foreground">days</span>
          </div>
          <span id={`${idPrefix}-days-note`} className={cn("text-xs", daysValid(value) ? "text-muted-foreground" : "text-danger")}>
            1 to 3,650
          </span>
        </div>
        <label htmlFor={`${idPrefix}-force`} className="flex items-start gap-2 pb-5 text-sm">
          <Checkbox id={`${idPrefix}-force`} checked={value.force} disabled={off} onCheckedChange={(c) => set({ force: c === true })} className="mt-0.5" />
          <span>
            Force: also labels already under <span className="font-mono">{version}</span>
          </span>
        </label>
      </div>
    </fieldset>
  )
}

const nextPoll = (r: Json): number | null => (isFinished(r) ? null : r?.status === "paused" ? 5000 : 1500)

function Facts({ r }: { r: Json }) {
  const items: React.ReactNode[] = []
  items.push(`${count(r.changed ?? 0)} changed`)
  if (r.failed) items.push(<span className="text-danger">{count(r.failed)} failed</span>)
  if (r.skipped) items.push(`${count(r.skipped)} skipped`)
  if (r.chunks) items.push(`chunks of ${count(r.chunk_size)}: ${count(r.chunks_passed ?? 0)} of ${count(r.chunks)} passed the breaker`)
  items.push(`scope ${r.scope}${r.since_days ? `, last ${count(r.since_days)} days` : ""}${r.force ? ", forced" : ""}`)
  return (
    <p className="flex flex-wrap gap-x-3 gap-y-1 text-xs text-muted-foreground">
      {items.map((x, i) => (
        <span key={i} className="whitespace-nowrap">
          {x}
        </span>
      ))}
    </p>
  )
}

function Changes({ r }: { r: Json }) {
  const moved = Object.entries(r.transitions || {}).filter(([k]) => k.split("->")[0] !== k.split("->")[1]) as [string, number][]
  const sample: Json[] = r.sample_changes || []
  if (!moved.length && !sample.length) return null
  return (
    <div className="grid gap-2 border-t pt-3">
      <p className="text-xs font-medium text-muted-foreground">Changes so far</p>
      {moved.length ? (
        <p className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs">
          {moved.map(([k, v]) => {
            const [a, b] = k.split("->")
            return (
              <span key={k} className="inline-flex items-center gap-1">
                <VerdictBadge label={a} size="sm" /> → <VerdictBadge label={b} size="sm" /> <span className="font-mono tnum">{count(v)}</span>
              </span>
            )
          })}
        </p>
      ) : null}
      {sample.length ? (
        <ul className="grid gap-1 text-xs" aria-label="Latest changes">
          {sample.slice(0, 5).map((c) => (
            <li key={c.job_id} className="flex flex-wrap items-center gap-x-2 gap-y-1">
              <a href={caseHref(c.job_id)} className="min-w-0 truncate font-medium hover:underline">
                {(c.title || "").trim() || `#${c.job_id}`}
              </a>
              <span className="font-mono text-muted-foreground">#{c.job_id}</span>
              <VerdictBadge label={c.old_label} size="sm" className="opacity-70" /> → <VerdictBadge label={c.new_label} size="sm" />
              <SectionList ids={c.new_sections} />
            </li>
          ))}
        </ul>
      ) : null}
    </div>
  )
}

export function RelabelCard({ id, initial, onChange }: { id: number; initial?: Json; onChange?: (r: Json) => void }) {
  const { data, error, reload } = usePoll(() => api.getRelabel(id), nextPoll, [id])
  const [local, setLocal] = React.useState<Json>(null)
  const r: Json = local || data || initial
  const [dryRun, setDryRun] = React.useState<Json>(null)
  const [busy, setBusy] = React.useState(false)
  const [actionError, setActionError] = React.useState("")
  const [aborting, setAborting] = React.useState(false)
  React.useEffect(() => setLocal(null), [data])
  const onChangeRef = React.useRef(onChange)
  onChangeRef.current = onChange
  React.useEffect(() => {
    if (r) onChangeRef.current?.(r)
  }, [r?.status]) // eslint-disable-line react-hooks/exhaustive-deps

  const paused = r?.status === "paused"
  React.useEffect(() => {
    if (!paused || !r?.policy_version) return
    let live = true
    api.listDryRuns(r.policy_version).then(
      (runs: Json[]) => live && setDryRun(runs.find((x) => x.status === "done") || null),
      () => null,
    )
    return () => {
      live = false
    }
  }, [paused, r?.policy_version])

  if (!r) {
    return error ? (
      <p className="text-sm text-danger">Re-label #{id}: {describeError(error)}</p>
    ) : (
      <Skeleton className="h-28 w-full" />
    )
  }

  const status: string = r.status
  const write = mayWritePolicies()
  const selecting = status === "selecting" && !r.selection_done
  const finishedItems = (r.done || 0) + (r.failed || 0)
  const resume = async () => {
    setBusy(true)
    setActionError("")
    try {
      const res = await api.resumeRelabel(id, {})
      setLocal(res)
      toast(`Re-label #${id} resumed from chunk ${res.resume?.from_chunk ?? (r.breaker?.detail?.chunk ?? 0) + 1}.`, { timeout: 3000 })
      refreshStats()
      reload()
    } catch (e) {
      setActionError(conflictText(e))
    } finally {
      setBusy(false)
    }
  }

  return (
    <article
      data-relabel={String(r.id ?? id)}
      data-status={status}
      aria-label={`Re-label #${r.id ?? id}`}
      className={cn("grid gap-3 rounded-lg border bg-card px-4 py-3", paused && "border-warn/40")}
    >
      <header className="flex flex-wrap items-center gap-x-3 gap-y-1">
        <h3 className="font-mono text-sm font-semibold">Re-label #{r.id ?? id}</h3>
        <StatusWord status={status} className="rounded-full border px-2 py-0.5" />
        <span className="text-xs text-muted-foreground">
          under{" "}
          <a href={policyHref(r.policy_version)} className="font-mono text-foreground hover:underline">
            {r.policy_version}
          </a>
          {r.previous_version ? (
            <>
              , replacing <span className="font-mono">{r.previous_version}</span>
            </>
          ) : null}
          {" · "}
          {r.trigger === "publish" ? "started by the publish" : r.trigger === "manual" ? "started by hand" : r.trigger}
          {r.created_by ? ` of ${r.created_by}` : ""}, {relTime(r.started_at)}
        </span>
      </header>
      {selecting ? (
        <p className="flex items-center gap-2 text-sm text-muted-foreground">
          <Spinner className="size-3.5" /> Choosing the postings to re-label{r.selected ? `: ${count(r.selected)} so far` : "…"}
        </p>
      ) : (
        <ProgressLine
          done={finishedItems}
          total={r.selected || 0}
          text={`${count(r.done || 0)} done${r.failed ? ` · ${count(r.failed)} failed` : ""} · ${count(Math.max(0, (r.selected || 0) - finishedItems))} to go of ${count(r.selected || 0)}`}
        />
      )}
      <Facts r={r} />
      {paused ? (
        <div data-slot="pause" role="status" className="grid gap-2.5 rounded-md border border-warn/30 bg-warn-soft px-3 py-2.5">
          <p className="flex items-start gap-2 text-[13px] text-warn">
            <CirclePause aria-hidden="true" className="mt-0.5 size-4 shrink-0" />
            <span>
              <b className="font-semibold">{pauseReason(r, dryRun)}</b>{" "}
              <span className="text-foreground">
                No chunk is released until someone decides. Resume accepts this chunk and goes on from the next; abort stops the run for good, and the
                labels it has not reached keep their {r.previous_version || "earlier"} labels.
              </span>
            </span>
          </p>
          <div className="flex flex-wrap items-center gap-2">
            {write ? (
              <>
                <Button type="button" size="sm" onClick={resume} disabled={busy}>
                  {busy ? <Spinner className="size-3.5" /> : <RotateCw aria-hidden="true" />}
                  Resume
                </Button>
                <Button type="button" size="sm" variant="outline" onClick={() => setAborting(true)} disabled={busy}>
                  Abort…
                </Button>
              </>
            ) : (
              <PolicyAdminNote who={false}>A policy admin resumes or aborts it.</PolicyAdminNote>
            )}
            {r.breaker?.paused_at ? <span className="text-xs text-muted-foreground">paused {absTime(r.breaker.paused_at)}</span> : null}
          </div>
          {actionError ? (
            <p role="alert" className="text-sm text-danger">
              {actionError}
            </p>
          ) : null}
        </div>
      ) : null}
      {write && !paused && UNFINISHED_RELABEL.includes(status) ? (
        <div className="flex flex-wrap items-center gap-2">
          <Button type="button" size="xs" variant="ghost" onClick={() => setAborting(true)}>
            Abort…
          </Button>
        </div>
      ) : null}
      {!paused && (r.resumed_by || r.aborted_by || r.breaker?.trips) ? (
        <p className="text-xs text-muted-foreground" data-slot="history">
          {(() => {
            const s = [
              r.breaker?.trips ? `paused by the breaker ${r.breaker.trips === 1 ? "once" : `${r.breaker.trips} times`}` : null,
              r.resumed_by && status !== "paused" ? `resumed by ${r.resumed_by}` : null,
              r.aborted_by ? `aborted by ${r.aborted_by}${r.finished_at ? ` ${relTime(r.finished_at)}` : ""}` : null,
            ]
              .filter(Boolean)
              .join(", ")
            return s ? `${s[0].toUpperCase()}${s.slice(1)}.` : null
          })()}
        </p>
      ) : null}
      {status === "superseded" ? <p className="text-xs text-muted-foreground">Superseded by a later publish {relTime(r.finished_at)}.</p> : null}
      <Changes r={r} />
      <ConfirmDialog
        open={aborting}
        onOpenChange={setAborting}
        id={`abort-${r.id ?? id}`}
        destructive
        title={`Abort re-label #${r.id ?? id}?`}
        description={
          <>
            The {plural(Math.max(0, (r.selected || 0) - finishedItems), "posting")} it has not reached keep their current labels; the {count(r.done || 0)}{" "}
            it re-labeled stay under {r.policy_version}. A run cannot be resumed once aborted; start a new one from the active version.
          </>
        }
        confirmLabel="Abort the re-label"
        onConfirm={async () => {
          try {
            const res = await api.abortRelabel(id, {})
            setLocal(res.relabel || { ...r, status: "aborted" })
            setAborting(false)
            toast(`Re-label #${id} aborted.`, { timeout: 3000 })
            refreshStats()
            reload()
          } catch (e) {
            throw new Error(conflictText(e))
          }
        }}
      />
    </article>
  )
}

export function RelabelTab({ version, isActive }: { version: string; isActive: boolean }) {
  const list = usePoll(() => api.listRelabels() as Promise<Json[]>, () => null, [version])
  const [extra, setExtra] = React.useState<number[]>([])
  const [opts, setOpts] = React.useState<RelabelOptions>({ ...DEFAULT_OPTIONS })
  const [starting, setStarting] = React.useState(false)
  const [error, setError] = React.useState("")
  const mine = (list.data || []).filter((r) => r.policy_version === version).map((r) => r.id as number)
  const ids = [...new Set([...extra, ...mine])].sort((a, b) => b - a)
  const write = mayWritePolicies()

  const form = !isActive ? null : !write ? (
    <PolicyAdminNote who={false}>A policy admin starts the re-labels under {version}.</PolicyAdminNote>
  ) : (
        <form
          aria-label="Start a re-label"
          className="grid gap-4 rounded-lg border bg-muted/30 px-4 py-3"
          onSubmit={async (e) => {
            e.preventDefault()
            if (!daysValid(opts) || starting) return
            setStarting(true)
            setError("")
            try {
              const res = await api.relabel({ policy_version: version, ...relabelSpec(opts) })
              setExtra((x) => [res.relabel_job_id, ...x])
              toast(`Re-label #${res.relabel_job_id} started under ${version}.`, { timeout: 3000 })
              refreshStats()
            } catch (ex) {
              setError(conflictText(ex))
            } finally {
              setStarting(false)
            }
          }}
        >
          <div>
            <h3 className="text-sm font-semibold">{ids.length ? "Start another re-label" : "Start a re-label"} under {version}</h3>
            <p className="text-xs text-muted-foreground">Labels written under an earlier version, chosen as below, are labeled again on the backfill lane.</p>
          </div>
          <OptionsFields value={opts} onChange={setOpts} version={version} global={false} allowNone={false} idPrefix="manual" />
          <div>
            <Button type="submit" size="sm" disabled={!daysValid(opts) || starting}>
              {starting ? <Spinner className="size-3.5" /> : null}
              Start the re-label
            </Button>
          </div>
          {error ? (
            <p role="alert" className="text-sm text-danger">
              {error}
            </p>
          ) : null}
        </form>
      )

  return (
    <section data-tab="relabel" aria-label="Re-labels" aria-busy={!list.data && !list.error} className="grid gap-5">
      {!list.data && !list.error ? (
        <Skeleton className="h-28 w-full" />
      ) : list.error && !list.data ? (
        <p className="text-sm text-danger">{describeError(list.error)}</p>
      ) : ids.length ? (
        <div className="grid gap-3">
          {ids.map((id) => (
            <RelabelCard key={id} id={id} />
          ))}
        </div>
      ) : (
        <div className="rounded-lg border border-dashed">
          <EmptyState
            title={`No re-label under ${version}`}
            description={isActive ? `Publishing starts one unless it was published without${write ? "; start one below" : ""}.` : "Re-labels run under the published version."}
          />
        </div>
      )}
      {form}
    </section>
  )
}
