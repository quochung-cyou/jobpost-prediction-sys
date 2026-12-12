import * as React from "react"
import { CircleAlert, SearchX } from "lucide-react"
import { Button } from "@/components/ui/button"
import { ResizableHandle, ResizablePanel, ResizablePanelGroup } from "@/components/ui/resizable"
import { Skeleton } from "@/components/ui/skeleton"
import { EmptyState } from "@/components/app/empty-state"
import { useIsMobile } from "@/hooks/use-mobile"
import { useTopics } from "@/hooks/use-store"
import { api, ApiError, describeError, type Json } from "@/lib/api"
import { confirmWithUndo, isPending } from "@/lib/decide"
import { overlayOpen } from "@/lib/dom"
import { LABEL_KEYS, LABEL_TEXT, LABELS, type Label as LabelName } from "@/lib/format"
import { isLoadedForCurrentFilters, loadMore, neighbour, positionOf, reload } from "@/lib/queue-data"
import { caseHref, navigate } from "@/lib/router"
import { getPolicy, on, state } from "@/lib/store"
import { toast } from "@/lib/toast"
import { setScreenKeys, type KeyMap } from "@/lib/ui"
import { queueHash } from "@/screens/queue/actions"
import { useDefaultLayout } from "react-resizable-panels"
import { flash, reveal } from "./case-dom"
import { buildModel, type CaseModel } from "./case-model"
import { CaseHeader, type CaseNav } from "./case-header"
import { DecisionPanel, type DecisionHandle } from "./decision-panel"
import { Inspector, type InspectorTab } from "./inspector"
import { PostingPane, type ActiveQuote } from "./posting-pane"

const prefs = { hints: true }

type Load =
  | { phase: "loading" }
  | { phase: "ready"; model: CaseModel; policy: Json; policyError: unknown; seq: number }
  | { phase: "error"; error: unknown }

const SCREEN = "flex h-[calc(100svh-3.5rem)] min-h-[34rem] flex-col overflow-hidden"

function Loading({ jobId }: { jobId: string }) {
  return (
    <div data-screen="case" aria-busy="true" aria-label={`Case ${jobId}, loading`} className={SCREEN}>
      <div className="grid gap-3 border-b px-6 pt-4 pb-5 lg:px-8">
        <Skeleton className="h-3 w-64" />
        <Skeleton className="h-6 w-[28rem] max-w-full" />
        <Skeleton className="h-3 w-48" />
      </div>
      <div className="flex min-h-0 flex-1">
        <div className="grid flex-[3] content-start gap-3 px-6 pt-16 lg:px-8">
          {Array.from({ length: 9 }, (_, i) => (
            <Skeleton key={i} className="h-3.5" style={{ width: `${92 - ((i * 17) % 30)}%` }} />
          ))}
        </div>
        <div className="grid flex-[2] content-start gap-3 border-l px-5 pt-16">
          <Skeleton className="h-4 w-40" />
          <Skeleton className="h-20" />
          <Skeleton className="h-16" />
        </div>
      </div>
    </div>
  )
}

function Failed({ jobId, error, onRetry }: { jobId: string; error: unknown; onRetry: () => void }) {
  const missing = error instanceof ApiError && error.status === 404
  return (
    <div data-screen="case" aria-label={`Case ${jobId}`} className="grid flex-1 place-items-center p-6">
      <EmptyState
        icon={missing ? SearchX : CircleAlert}
        tone={missing ? "default" : "error"}
        title={missing ? `No posting #${jobId}` : `Case #${jobId} did not load`}
        description={missing ? "The API has no posting with this id. Check the link, or pick the case from the queue." : `${describeError(error)} Try again, or go back to the queue.`}
        action={
          <div className="flex gap-2">
            {missing ? null : (
              <Button size="sm" onClick={onRetry}>
                Try again
              </Button>
            )}
            <Button size="sm" variant="outline" asChild>
              <a href={queueHash()}>Back to the queue</a>
            </Button>
          </div>
        }
      />
    </div>
  )
}

export default function CaseScreen({ jobId, review }: { jobId: string; review: string | null }) {
  useTopics("queue", "queue-row")
  const [load, setLoad] = React.useState<Load>({ phase: "loading" })
  const gen = React.useRef(0)
  const loads = React.useRef(0)

  const fetchCase = React.useCallback(
    async () => {
      const my = ++gen.current
      try {
        const detail = await api.posting(jobId)
        let policy: Json = null
        let policyError: unknown = null
        const version = detail?.result?.policy_version
        if (version) {
          try {
            policy = await getPolicy(version)
          } catch (e) {
            policyError = e
          }
        }
        if (my !== gen.current) return
        setLoad({ phase: "ready", model: buildModel(jobId, detail), policy, policyError, seq: ++loads.current })
      } catch (error) {
        if (my !== gen.current) return
        setLoad({ phase: "error", error })
      }
    },
    [jobId],
  )

  React.useEffect(() => {
    fetchCase()
    if (!isLoadedForCurrentFilters() && !state.queue.loading) reload({ keepSelection: true })
  }, [fetchCase])
  React.useEffect(
    () =>
      on("reviewed", (p) => {
        if ((p as Json)?.jobId === jobId) fetchCase()
      }),
    [jobId, fetchCase],
  )
  const refetch = () => {
    setLoad({ phase: "loading" })
    fetchCase()
  }

  if (load.phase === "loading") return <Loading jobId={jobId} />
  if (load.phase === "error") return <Failed jobId={jobId} error={load.error} onRetry={refetch} />
  return <CaseView seq={load.seq} jobId={jobId} review={review} model={load.model} policy={load.policy} policyError={load.policyError} onReload={refetch} />
}

function CaseView({
  seq,
  jobId,
  review,
  model,
  policy,
  policyError,
  onReload,
}: {
  seq: number
  jobId: string
  review: string | null
  model: CaseModel
  policy: Json
  policyError: unknown
  onReload: () => void
}) {
  const [showHints, setShowHintsState] = React.useState(prefs.hints)
  const [active, setActive] = React.useState<ActiveQuote | null>(null)
  const [tab, setTab] = React.useState<InspectorTab>("label")
  const step = React.useRef(0)
  const paneRef = React.useRef<HTMLDivElement>(null)
  const inspectorRef = React.useRef<HTMLDivElement>(null)
  const decision = React.useRef<DecisionHandle>(null)
  const mobile = useIsMobile()
  const split = useDefaultLayout({ id: "case-split", storage: localStorage })

  const pos = positionOf(jobId)
  const prev = neighbour(jobId, -1)
  const next = neighbour(jobId, 1)
  const nav: CaseNav = {
    index: pos ? pos.index : null,
    total: pos?.total || 0,
    more: Boolean(pos?.more),
    prev: prev ? caseHref(prev.job_id) : null,
    next: next ? caseHref(next.job_id) : null,
    queueHref: queueHash(),
  }

  React.useEffect(() => {
    if (nav.index === null) return
    if (state.queue.selected !== nav.index) state.queue.selected = nav.index
    if (nav.more && nav.index >= nav.total - 3 && !state.queue.loading) loadMore()
  }, [nav.index, nav.total, nav.more])

  const setShowHints = (on: boolean) => {
    prefs.hints = on
    setShowHintsState(on)
  }

  const inspectQuote = (idx: number) => {
    requestAnimationFrame(() => reveal(inspectorRef.current?.querySelector(`[data-quote="${idx}"]`), "nearest"))
  }

  const stepQuote = (delta: number) => {
    const order = model.order
    if (!order.length) return
    const at = active ? order.indexOf(active.idx) : -1
    const to = at < 0 ? (delta > 0 ? 0 : order.length - 1) : (at + delta + order.length) % order.length
    setActive({ idx: order[to], seq: ++step.current, scroll: true })
    if (tab === "label") inspectQuote(order[to])
  }

  const findQuote = (idx: number) => setActive({ idx, seq: ++step.current, scroll: true })

  const markClicked = (idx: number) => {
    setActive({ idx, seq: ++step.current, scroll: false })
    setTab("label")
    inspectQuote(idx)
  }

  const findHint = (idx: number) => {
    setShowHints(true)
    requestAnimationFrame(() =>
      requestAnimationFrame(() => {
        const el = paneRef.current?.closest("[data-screen=case]")?.querySelector(`[data-slot=hint][data-hint~="${idx}"]`)
        reveal(el)
        flash(el)
      }),
    )
  }

  const goToField = (field: string) => {
    const root = paneRef.current?.closest("[data-screen=case]")
    const el = field === "title" ? root?.querySelector("h1") : root?.querySelector(`#pf-${field}`)
    reveal(el, "start")
    flash(field === "title" ? el : el?.querySelector("[data-field]") || el)
  }

  const decide = (d: string) => {
    const r = model.result
    if (!r) {
      toast(`Job ${jobId} has no current label to review: reload the case once it is labeled.`, { timeout: 4000 })
      return
    }
    if (isPending(jobId)) return
    if (d === r.label) {
      const row = state.queue.rows.find((x) => x.job_id === jobId)
      confirmWithUndo(
        {
          job_id: jobId,
          label: r.label,
          label_id: r.label_id,
          policy_sections: r.policy_sections || [],
          review_status: row?.review_status ?? (model.detail.review?.outcome || "unreviewed"),
        },
        { contentHash: model.detail.content_hash },
      )
      const n = neighbour(jobId, 1)
      if (n) navigate(caseHref(n.job_id))
    } else {
      decision.current?.choose(d)
    }
  }

  const afterReview = (rev: Json, d: string) => {
    toast(`${rev?.outcome === "overturned" ? "Overturned to" : "Confirmed"} ${LABEL_TEXT[d]} for job ${jobId}.`, { timeout: 3000 })
    const n = neighbour(jobId, 1)
    if (n) navigate(caseHref(n.job_id))
    else navigate(caseHref(jobId), { replace: true })
  }

  const keys = React.useRef<KeyMap>({})
  React.useLayoutEffect(() => {
    keys.current = {
      j: () => nav.next && navigate(nav.next),
      ArrowRight: () => nav.next && navigate(nav.next),
      k: () => nav.prev && navigate(nav.prev),
      ArrowLeft: () => nav.prev && navigate(nav.prev),
      Escape: () => navigate(queueHash()),
      n: () => stepQuote(1),
      N: () => stepQuote(-1),
      h: () => setShowHints(!showHints),
      r: () => decision.current?.focusNote(),
      [LABEL_KEYS.VIOLATING]: () => decide("VIOLATING"),
      [LABEL_KEYS.ALLOWED]: () => decide("ALLOWED"),
      [LABEL_KEYS.NEEDS_REVIEW]: () => decide("NEEDS_REVIEW"),
    }
  })
  React.useEffect(() => setScreenKeys(() => keys.current), [])
  React.useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Enter" || !(e.ctrlKey || e.metaKey) || e.altKey || e.shiftKey || overlayOpen()) return
      e.preventDefault()
      decision.current?.submit()
    }
    document.addEventListener("keydown", onKey)
    return () => document.removeEventListener("keydown", onKey)
  }, [])

  const initial = review && LABELS.includes(review as LabelName) ? review : null
  React.useEffect(() => {
    if (initial) decision.current?.choose(initial, { focusNote: initial !== model.result?.label })
  }, [initial, model])

  return (
    <div data-screen="case" data-job={jobId} aria-label={`Case ${jobId}`} className={SCREEN}>
      <div
        className="contents [&_mark[data-active]]:outline-2 [&_mark[data-active]]:outline-offset-1 [&_mark[data-active]]:outline-brand [&_mark[data-slot=ev]]:cursor-pointer"
        onClick={(e) => {
          const m = (e.target as Element).closest<HTMLElement>("mark[data-slot=ev]")
          if (m) markClicked(Number((m.dataset.ev || "").split(" ")[0]))
        }}
      >
        <CaseHeader model={model} policy={policy} nav={nav} showHints={showHints} />
      </div>
      <ResizablePanelGroup
        id="case-split"
        orientation={mobile ? "vertical" : "horizontal"}
        defaultLayout={split.defaultLayout}
        onLayoutChanged={split.onLayoutChanged}
        className="min-h-0 flex-1"
      >
        <ResizablePanel id="posting" defaultSize="60%" minSize={mobile ? "30%" : "28rem"}>
          <PostingPane
            model={model}
            policy={policy}
            showHints={showHints}
            onToggleHints={setShowHints}
            active={active}
            onStep={stepQuote}
            onMarkClick={markClicked}
            paneRef={paneRef}
          />
        </ResizablePanel>
        <ResizableHandle withHandle aria-label="Resize the posting and the inspector" />
        <ResizablePanel id="inspector" defaultSize="40%" minSize={mobile ? "30%" : "22rem"} maxSize={mobile ? "70%" : "58%"}>
          <aside aria-label="Inspector" className="flex h-full min-h-0 flex-col bg-muted/25">
            <Inspector
              model={model}
              policy={policy}
              policyError={policyError}
              tab={tab}
              onTab={setTab}
              active={active?.idx ?? null}
              onFind={findQuote}
              onFindHint={findHint}
              onGoToField={goToField}
              scrollRef={inspectorRef}
            />
            <DecisionPanel key={seq} model={model} policy={policy} initial={initial} handleRef={decision} onReviewed={afterReview} onReload={onReload} />
          </aside>
        </ResizablePanel>
      </ResizablePanelGroup>
    </div>
  )
}
