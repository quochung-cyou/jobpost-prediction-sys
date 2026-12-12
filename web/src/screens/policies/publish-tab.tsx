import * as React from "react"
import { CircleCheck, CircleDashed, FlaskConical, Send } from "lucide-react"
import { Button } from "@/components/ui/button"
import { Skeleton } from "@/components/ui/skeleton"
import { ConfirmDialog } from "@/components/app/confirm-dialog"
import { ProgressLine } from "@/components/app/progress-line"
import { api, errorCode, type Json } from "@/lib/api"
import { conflictText } from "@/lib/conflicts"
import { clock, count, plural } from "@/lib/format"
import { navigate } from "@/lib/router"
import { refreshStats } from "@/lib/stats"
import { invalidatePolicy, loadPolicies } from "@/lib/store"
import { toast } from "@/lib/toast"
import { cn } from "@/lib/utils"
import {
  daysValid,
  DEFAULT_OPTIONS,
  policyHref,
  refusalText,
  relabelSpec,
  SAMPLE_TEXT,
  sampleText,
  shortHash,
  startDryRun,
  UNFINISHED_RELABEL,
  type RelabelOptions,
} from "./logic"
import { OptionsFields } from "./relabel"
import { usePoll } from "./use-poll"

const QUICK_RUN = { sample: "dev_val", limit: 200, baseline: "rerun" }

function Gate({ gate, version, onRun, running }: { gate: Json; version: string; onRun: () => void; running: Json }) {
  const ready = Boolean(gate?.ready)
  const run = gate?.dry_run
  const live = running || (run && (run.status === "running" || run.status === "queued") ? run : null)
  return (
    <section
      data-slot="gate"
      data-ready={ready ? "true" : "false"}
      aria-label="Before publishing"
      className={cn("grid gap-3 rounded-lg border px-4 py-3", ready ? "border-ok/30" : "")}
    >
      <header className="flex flex-wrap items-center gap-x-3 gap-y-1">
        <h3 className="text-sm font-semibold">Before publishing</h3>
        <span data-slot="gate-ready" className={cn("inline-flex items-center gap-1.5 text-xs font-medium", ready ? "text-ok" : "text-muted-foreground")}>
          {ready ? <CircleCheck aria-hidden="true" className="size-3.5" /> : <CircleDashed aria-hidden="true" className="size-3.5" />}
          {ready ? "Ready to publish" : "Not ready to publish"}
        </span>
      </header>
      <p className="text-[13px]">
        One rule: a <b className="font-semibold">clean dry run of exactly this content</b>, run on content hash{" "}
        <span className="font-mono text-xs">{shortHash(gate?.content_hash)}</span>, finished, and with no failed items.
      </p>
      {ready && run ? (
        <p data-slot="gate-evidence" className="flex items-start gap-2 text-[13px]">
          <CircleCheck aria-hidden="true" className="mt-0.5 size-4 shrink-0 text-ok" />
          <span>
            Met by{" "}
            <a href={policyHref(version, "dryrun")} className="font-medium underline-offset-2 hover:underline">
              dry run #{run.dry_run_id}
            </a>
            : {sampleText(run.sample)}, {plural(run.total ?? 0, "posting")}, {count(run.failed || 0)} failed, against{" "}
            <span className="font-mono">{run.baseline_version}</span>
            {run.finished_at ? `, finished ${clock(run.finished_at)}` : ""}.
          </span>
        </p>
      ) : live ? (
        <div className="grid gap-1.5" data-slot="gate-running">
          <p className="text-[13px] text-muted-foreground">Dry run #{live.dry_run_id ?? live.id} is labeling the sample under both versions…</p>
          <ProgressLine done={(live.done || 0) + (live.failed || 0)} total={live.total || 0} />
        </div>
      ) : (
        <div className="grid gap-3">
          <ul data-slot="gate-missing" className="grid gap-1">
            {(gate?.missing || []).map((m: Json, i: number) => (
              <li key={i} data-code={m.code} className="flex items-start gap-2 text-[13px]">
                <CircleDashed aria-hidden="true" className="mt-0.5 size-4 shrink-0 text-muted-foreground" />
                <span>{m.message}</span>
              </li>
            ))}
          </ul>
          <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
            <Button type="button" size="sm" onClick={onRun}>
              <FlaskConical aria-hidden="true" />
              Run the dry run
            </Button>
            <span className="text-xs text-muted-foreground">
              {SAMPLE_TEXT.dev_val}, up to {QUICK_RUN.limit} postings, against the active version re-run.{" "}
              <a href={policyHref(version, "dryrun")} className="underline-offset-2 hover:underline">
                Other samples on the Dry run tab
              </a>
            </span>
          </div>
        </div>
      )}
    </section>
  )
}

function Statement({ version, active, opts, global, unfinished }: { version: string; active: string | null; opts: RelabelOptions; global: boolean; unfinished: Json[] }) {
  const items: React.ReactNode[] = []
  items.push(
    <>
      <b className="font-semibold">{version} becomes the active policy</b>: every new posting is labeled under it from the moment it is published.
    </>,
  )
  if (active && active !== version) items.push(<>{active}, active now, is archived; its labels stay until they are re-labeled.</>)
  if (unfinished.length) {
    items.push(
      <>
        {unfinished.length === 1 ? "The unfinished re-label" : `${unfinished.length} unfinished re-labels`}{" "}
        {unfinished.map((r) => `#${r.id} (${r.status})`).join(", ")} {unfinished.length === 1 ? "is" : "are"} superseded and stop{unfinished.length === 1 ? "s" : ""}.
      </>,
    )
  }
  if (opts.mode === "none") {
    items.push(<>No re-label: current labels keep their version until a re-label is started by hand on the Re-label tab.</>)
  } else {
    const days = daysValid(opts) ? `the last ${count(Number(opts.days))} days` : "the window"
    const what =
      opts.mode === "all" || global
        ? `every label from ${days}`
        : `the labels from ${days} the change can affect (not ALLOWED, citing a changed section, or hit by its hints)`
    items.push(
      <>
        A re-label starts under {version}: {what}
        {opts.force ? `, including those already under ${version},` : ""} is labeled again
        {global && opts.mode === "affected" ? ", because a global change can move any label" : ""}.
      </>,
    )
    items.push(
      <>
        It runs on the backfill lane in chunks, the first one alone, behind a breaker on item errors: when too many items of a chunk fail, the run pauses
        until someone resumes or aborts it. Live postings keep their lane.
      </>,
    )
  }
  return (
    <section aria-label="What publishing does" className="grid gap-2">
      <h3 className="text-sm font-semibold">What publishing {version} does</h3>
      <ol data-slot="statement" className="grid list-decimal gap-1.5 pl-5 text-[13px] marker:text-muted-foreground">
        {items.map((x, i) => (
          <li key={i} className="pl-1">
            {x}
          </li>
        ))}
      </ol>
    </section>
  )
}

export function PublishTab({ policy, activeVersion }: { policy: Json; activeVersion: string | null }) {
  const version: string = policy.version
  const [dryRunId, setDryRunId] = React.useState<number | null>(null)
  const [runError, setRunError] = React.useState("")
  const gate = usePoll(() => api.policyGate(version), (g) => (g?.dry_run && ["running", "queued"].includes(g.dry_run.status) ? 1500 : null), [version, policy.content_hash])
  const running = usePoll(
    dryRunId === null ? null : () => api.getDryRun(dryRunId),
    (r) => (r && (r.status === "running" || r.status === "queued") ? 500 : null),
    [dryRunId],
  )
  const live = running.data && (running.data.status === "running" || running.data.status === "queued") ? running.data : null
  React.useEffect(() => {
    if (running.data && !live) {
      setDryRunId(null)
      gate.reload()
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [running.data?.status])

  const [global, setGlobal] = React.useState(false)
  React.useEffect(() => {
    if (!activeVersion || activeVersion === version) return
    let alive = true
    api.diff(version, activeVersion).then(
      (d: Json) => alive && setGlobal(Boolean(d.global_change)),
      () => null,
    )
    return () => {
      alive = false
    }
  }, [version, activeVersion, policy.content_hash])
  const relabels = usePoll(() => api.listRelabels() as Promise<Json[]>, () => null, [version])
  const unfinished = (relabels.data || []).filter((r) => UNFINISHED_RELABEL.includes(r.status))

  const [opts, setOpts] = React.useState<RelabelOptions>({ ...DEFAULT_OPTIONS })
  const [confirm, setConfirm] = React.useState(false)
  const ready = Boolean(gate.data?.ready)
  const canPublish = ready && daysValid(opts) && policy.status !== "published"

  const runDryRun = async () => {
    setRunError("")
    try {
      setDryRunId(await startDryRun(version, QUICK_RUN))
    } catch (e) {
      setRunError(conflictText(e))
    }
  }

  const publish = async () => {
    let res: Json
    try {
      res = await api.publish(version, { relabel: relabelSpec(opts) })
    } catch (e) {
      if (errorCode(e) === "dry_run_required") gate.reload()
      throw new Error(refusalText(e))
    }
    setConfirm(false)
    invalidatePolicy()
    await loadPolicies().catch(() => null)
    refreshStats()
    const parts = [`${version} published`]
    if (res.previous_version) parts.push(`${res.previous_version} archived`)
    if (res.relabel_job_id) parts.push(`re-label #${res.relabel_job_id} started`)
    toast(`${parts.join("; ")}.`, { timeout: 4000 })
    navigate(policyHref(version, res.relabel_job_id ? "relabel" : "text"))
  }

  if (!gate.data && !gate.error) return <Skeleton className="h-72 w-full" aria-busy="true" />

  return (
    <section data-tab="publish" aria-label="Publish" className="grid max-w-4xl gap-6">
      {gate.data ? (
        <Gate gate={gate.data} version={version} onRun={runDryRun} running={live} />
      ) : (
        <p role="alert" className="text-sm text-danger">
          The gate did not load: {conflictText(gate.error)}
        </p>
      )}
      {runError ? (
        <p role="alert" className="text-sm text-danger">
          {runError}
        </p>
      ) : null}
      <section aria-label="Re-label after publishing" className="grid gap-3">
        <h3 className="text-sm font-semibold">Re-label after publishing</h3>
        <OptionsFields value={opts} onChange={setOpts} version={version} global={global} idPrefix="publish" />
      </section>
      <Statement version={version} active={activeVersion} opts={opts} global={global} unfinished={unfinished} />
      <div className="flex flex-wrap items-center gap-3 border-t pt-4">
        <Button type="button" onClick={() => setConfirm(true)} disabled={!canPublish} data-action="publish">
          <Send aria-hidden="true" />
          Publish {version}…
        </Button>
        <span className="text-xs text-muted-foreground" data-slot="publish-hint">
          {!ready
            ? "Waits for a clean dry run of this content (above)."
            : !daysValid(opts)
              ? "The window must be 1 to 3,650 days."
              : "You type the version again to confirm."}
        </span>
      </div>
      <ConfirmDialog
        open={confirm}
        onOpenChange={setConfirm}
        id="publish"
        title={`Publish ${version}?`}
        description={
          <>
            {version} becomes the active policy{activeVersion && activeVersion !== version ? ` and ${activeVersion} is archived` : ""}.{" "}
            {opts.mode === "none"
              ? "No re-label starts."
              : `A re-label of ${opts.mode === "all" || global ? "every label" : "the affected labels"} from the last ${count(Number(opts.days))} days starts on the backfill lane.`}
          </>
        }
        typed={{
          label: (
            <>
              Type <span className="font-mono font-semibold">{version}</span> to publish it
            </>
          ),
          expect: version,
        }}
        confirmLabel={`Publish ${version}`}
        onConfirm={publish}
      >
        {unfinished.length ? (
          <p className="text-sm text-muted-foreground">
            Supersedes {unfinished.map((r) => `#${r.id}`).join(", ")}.
          </p>
        ) : null}
      </ConfirmDialog>
    </section>
  )
}
