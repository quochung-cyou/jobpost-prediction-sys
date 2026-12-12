import * as React from "react"
import { flexRender, getCoreRowModel, useReactTable, type ColumnDef } from "@tanstack/react-table"
import { ArrowDownUp, Check, CircleAlert, Clock3, Inbox, RotateCcw, SearchX } from "lucide-react"
import { Button } from "@/components/ui/button"
import { Skeleton } from "@/components/ui/skeleton"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { EmptyState } from "@/components/app/empty-state"
import { InjectionPill } from "@/components/app/pills"
import { SectionList } from "@/components/app/section-chip"
import { VerdictBadge } from "@/components/app/verdict-badge"
import { ConfidenceMeter, DeciderBadge, RiskMeter } from "@/components/app/meters"
import { useTopics } from "@/hooks/use-store"
import type { Json } from "@/lib/api"
import { conflictText } from "@/lib/conflicts"
import { absTime, LABEL_TEXT, relTime, REVIEW_TEXT } from "@/lib/format"
import { loadMore, reload } from "@/lib/queue-data"
import { caseHref, navigate } from "@/lib/router"
import { activeFilterCount, state, type QueueGroup } from "@/lib/store"
import { cn } from "@/lib/utils"
import { clearFilters, select, setFilter } from "./actions"

type Row = Json

function SortHeader({ title, asc, desc, hint }: { title: string; asc: [string, string]; desc: [string, string]; hint: string }) {
  const sort = state.filters.sort
  const on = sort === asc[0] || sort === desc[0]
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <button
          type="button"
          title={hint}
          className={cn(
            "-mr-1 ml-auto inline-flex items-center gap-1 rounded-sm px-1 py-0.5 hover:bg-accent hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none",
            on && "text-foreground",
          )}
        >
          {title}
          <ArrowDownUp aria-hidden="true" className={cn("size-3", on ? "opacity-100" : "opacity-40")} />
          {on ? <span className="sr-only">, sorted {sort === asc[0] ? asc[1] : desc[1]}</span> : null}
        </button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end">
        <DropdownMenuItem onSelect={() => setFilter({ sort: asc[0] })}>{asc[1]}</DropdownMenuItem>
        <DropdownMenuItem onSelect={() => setFilter({ sort: desc[0] })}>{desc[1]}</DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenu>
  )
}

function ReviewCell({ row }: { row: Row }) {
  const s = row.review_status || "unreviewed"
  const title = row._pending
    ? "Sending when the undo window closes"
    : s === "overturned" && row.effective_label
      ? `Overturned to ${LABEL_TEXT[row.effective_label]}`
      : REVIEW_TEXT[s]
  return (
    <span
      data-slot="review"
      data-status={s}
      data-pending={row._pending ? "true" : undefined}
      title={title}
      className={cn(
        "inline-flex items-center gap-1 text-xs",
        s === "unreviewed" ? "text-muted-foreground" : "font-medium",
        s === "confirmed" && "text-ok",
        s === "overturned" && "text-violating",
        row._pending && "text-muted-foreground italic",
      )}
    >
      {row._pending ? <Clock3 className="size-3.5" aria-hidden="true" /> : s === "confirmed" ? <Check className="size-3.5" aria-hidden="true" /> : s === "overturned" ? <RotateCcw className="size-3.5" aria-hidden="true" /> : null}
      {s === "unreviewed" ? "–" : REVIEW_TEXT[s]}
      {row._pending ? <span className="sr-only"> (sending when the undo window closes)</span> : null}
    </span>
  )
}

const COLUMNS: ColumnDef<Row>[] = [
  { id: "label", header: "Label", size: 96, cell: ({ row }) => <VerdictBadge label={row.original.label} /> },
  {
    id: "posting",
    header: "Posting",
    cell: ({ row }) => {
      const r = row.original
      return (
        <div className="grid min-w-0 gap-0.5">
          <div className="flex min-w-0 items-center gap-1.5">
            {r.injection ? <InjectionPill /> : null}
            <a href={caseHref(r.job_id)} tabIndex={-1} data-slot="row-title" className="truncate font-medium text-foreground hover:underline hover:underline-offset-2">
              {r.title?.trim() || "(untitled)"}
            </a>
          </div>
          <div data-slot="row-sub" className="flex min-w-0 items-center gap-1.5 text-xs text-muted-foreground">
            {r.company ? <span className="truncate">{r.company}</span> : <span className="italic">no company named</span>}
            <span aria-hidden="true">·</span>
            <span className="shrink-0 font-mono tnum">#{r.job_id}</span>
          </div>
        </div>
      )
    },
  },
  { id: "sections", header: "Sections", size: 104, cell: ({ row }) => <SectionList ids={row.original.policy_sections} /> },
  {
    id: "confidence",
    header: () => <SortHeader title="Confidence" hint="Agent confidence in its label" asc={["confidence_asc", "Lowest confidence"]} desc={["confidence_desc", "Highest confidence"]} />,
    size: 92,
    cell: ({ row }) => <ConfidenceMeter value={row.original.confidence} />,
  },
  {
    id: "risk",
    header: () => <SortHeader title="Risk" hint="Tier-0 pre-filter fraud probability (a hint)" asc={["risk_asc", "Lowest tier-0 risk"]} desc={["risk_desc", "Highest tier-0 risk"]} />,
    size: 80,
    cell: ({ row }) => <RiskMeter value={row.original.risk_score} />,
  },
  { id: "decider", header: "Decided by", size: 96, cell: ({ row }) => <DeciderBadge decidedBy={row.original.decided_by} modelClassName="hidden min-[1400px]:inline" /> },
  {
    id: "policy",
    header: "Policy",
    size: 56,
    cell: ({ row }) => {
      const r = row.original
      const old = state.activeVersion && r.policy_version !== state.activeVersion
      return (
        <span
          data-slot="version"
          data-old={old ? "true" : undefined}
          title={old ? `Labeled under ${r.policy_version}; ${state.activeVersion} is active (re-label pending or out of scope)` : "Active policy"}
          className={cn("font-mono text-xs tnum", old ? "rounded-sm bg-review-soft px-1 font-semibold text-review" : "text-muted-foreground")}
        >
          {r.policy_version}
        </span>
      )
    },
  },
  {
    id: "review",
    header: () => <span title="Whether an analyst confirmed or overturned the label">Review</span>,
    size: 148,
    cell: ({ row }) => <ReviewCell row={row.original} />,
  },
  {
    id: "labeled",
    header: "Labeled",
    size: 76,
    cell: ({ row }) => (
      <time dateTime={row.original.labeled_at} title={absTime(row.original.labeled_at)} className="text-xs whitespace-nowrap text-muted-foreground tnum">
        {relTime(row.original.labeled_at)}
      </time>
    ),
  },
]

const ALIGN_END = new Set(["confidence", "risk"])
const COL_WIDTH: Record<string, string> = {
  label: "w-[112px]",
  posting: "",
  sections: "w-[88px] min-[1400px]:w-[112px]",
  confidence: "w-[108px]",
  risk: "w-[78px]",
  decider: "w-[84px] min-[1400px]:w-[150px]",
  policy: "w-[60px]",
  review: "w-[104px]",
  labeled: "w-[92px]",
}

export function QueueTable() {
  useTopics("queue", "queue-row", "policies")
  const q = state.queue
  const data = q.rows.slice()
  const table = useReactTable({ data, columns: COLUMNS, getCoreRowModel: getCoreRowModel(), manualSorting: true, manualFiltering: true, manualPagination: true })
  const rows = table.getRowModel().rows
  const sentinel = React.useRef<HTMLDivElement>(null)

  React.useEffect(() => {
    const el = sentinel.current
    if (!el) return
    const io = new IntersectionObserver(
      (entries) => {
        if (entries.some((x) => x.isIntersecting) && !state.queue.loading && !state.queue.exhausted && !state.queue.error) loadMore()
      },
      { rootMargin: "400px" },
    )
    io.observe(el)
    return () => io.disconnect()
  }, [])

  const ncol = COLUMNS.length
  let body: React.ReactNode
  if (!q.rows.length && q.loading) {
    body = Array.from({ length: 8 }, (_, i) => (
      <tr key={`sk${i}`} aria-hidden="true" className="border-b">
        <td className="px-3 py-3">
          <Skeleton className="h-5 w-16" />
        </td>
        <td colSpan={ncol - 1} className="px-3 py-3">
          <Skeleton className="h-4" style={{ width: `${40 + ((i * 17) % 40)}%` }} />
        </td>
      </tr>
    ))
  } else if (!q.rows.length && q.error) {
    body = (
      <tr>
        <td colSpan={ncol} data-slot="empty">
          <EmptyState
            icon={CircleAlert}
            tone="error"
            title="The queue did not load"
            description={conflictText(q.error)}
            action={
              <Button variant="outline" size="sm" onClick={() => reload()}>
                Try again
              </Button>
            }
          />
        </td>
      </tr>
    )
  } else if (!q.rows.length && q.exhausted) {
    const n = activeFilterCount()
    body = (
      <tr>
        <td colSpan={ncol} data-slot="empty">
          <EmptyState
            icon={n ? SearchX : Inbox}
            title={n ? "No postings match these filters" : "The queue is empty"}
            description={n ? "Widen the filters or clear them to see the whole queue." : "Labeled postings appear here as the workers finish them."}
            action={
              n ? (
                <Button variant="outline" size="sm" onClick={() => clearFilters()}>
                  Clear filters
                </Button>
              ) : null
            }
          />
        </td>
      </tr>
    )
  } else {
    const out: React.ReactNode[] = []
    const rowEl = (i: number) => {
      const r = rows[i]
      if (!r) return null
      const data = r.original
      const selected = i === q.selected
      return (
        <tr
          key={data.job_id}
          data-id={data.job_id}
          data-index={i}
          aria-selected={selected}
          data-state={selected ? "selected" : undefined}
          onClick={(e) => {
            if ((e.target as Element).closest("a, button")) return
            select(i, { scroll: false })
            navigate(caseHref(data.job_id))
          }}
          className={cn(
            "group/row cursor-default border-b transition-colors hover:bg-muted/50",
            selected && "bg-brand-soft/70 hover:bg-brand-soft shadow-[inset_3px_0_0_var(--brand)]",
          )}
        >
          {r.getVisibleCells().map((cell) => (
            <td key={cell.id} className={cn("px-2.5 py-1.5 align-middle", ALIGN_END.has(cell.column.id) && "text-right")}>
              {flexRender(cell.column.columnDef.cell, cell.getContext())}
            </td>
          ))}
        </tr>
      )
    }
    if (q.groups.some((g) => g.title)) {
      for (const g of q.groups) {
        out.push(<GroupRow key={`g-${g.key}`} g={g} ncol={ncol} />)
        for (let i = g.start; i < g.start + g.count; i++) out.push(rowEl(i))
      }
    } else {
      rows.forEach((_, i) => out.push(rowEl(i)))
    }
    if (q.error) {
      out.push(
        <tr key="more-error">
          <td colSpan={ncol} data-slot="more" className="px-3 py-3 text-sm text-muted-foreground">
            Loading more failed: {conflictText(q.error)}{" "}
            <Button variant="link" size="sm" className="h-auto p-0" onClick={() => loadMore()}>
              Retry
            </Button>
          </td>
        </tr>,
      )
    } else if (!q.exhausted) {
      out.push(
        <tr key="more">
          <td colSpan={ncol} data-slot="more" className="px-3 py-2.5 text-center text-sm text-muted-foreground">
            {q.loading ? (
              "Loading more…"
            ) : (
              <Button variant="ghost" size="sm" onClick={() => loadMore()}>
                Load more
              </Button>
            )}
          </td>
        </tr>,
      )
    }
    body = out
  }

  return (
    <div aria-busy={q.loading} className="rounded-lg border bg-background max-md:overflow-x-auto md:overflow-x-clip">
      <table aria-label="Labeled postings" aria-rowcount={-1} className="w-full table-fixed border-collapse text-sm">
        <colgroup>
          {COLUMNS.map((c) => (
            <col key={c.id} className={COL_WIDTH[c.id as string]} />
          ))}
        </colgroup>
        <thead className="sticky top-14 z-10 bg-background">
          {table.getHeaderGroups().map((hg) => (
            <tr key={hg.id}>
              {hg.headers.map((h) => (
                <th
                  key={h.id}
                  scope="col"
                  className={cn(
                    "h-9 truncate border-b px-2.5 text-left text-xs font-medium text-muted-foreground first:rounded-tl-lg last:rounded-tr-lg",
                    ALIGN_END.has(h.column.id) && "text-right",
                  )}
                >
                  {ALIGN_END.has(h.column.id) ? <span className="flex justify-end">{flexRender(h.column.columnDef.header, h.getContext())}</span> : flexRender(h.column.columnDef.header, h.getContext())}
                </th>
              ))}
            </tr>
          ))}
        </thead>
        <tbody>{body}</tbody>
      </table>
      <div ref={sentinel} aria-hidden="true" />
    </div>
  )
}

function GroupRow({ g, ncol }: { g: QueueGroup; ncol: number }) {
  const empty = g.count === 0 && g.done
  return (
    <tr data-group={g.key} className="border-b bg-muted/40">
      <th colSpan={ncol} scope="colgroup" className="px-2.5 py-1.5 text-left">
        <span className="inline-flex items-center gap-2">
          {g.key === "review" ? (
            <span aria-hidden="true" className="size-2 rounded-[2px] border border-dashed border-review" />
          ) : g.key === "rest" ? (
            <span aria-hidden="true" className="flex gap-0.5">
              <span className="size-2 rounded-[2px] bg-violating-solid" />
              <span className="size-2 rounded-[2px] bg-allowed" />
            </span>
          ) : null}
          <span data-slot="group-title" className="text-xs font-semibold tracking-wide text-foreground uppercase">
            {g.title}
          </span>
          <span data-slot="group-count" className={cn("font-mono text-xs tnum", empty ? "text-muted-foreground italic" : "text-muted-foreground")}>
            {empty ? "none waiting" : `${g.count.toLocaleString("en-US")}${g.done ? "" : "+"}`}
          </span>
        </span>
      </th>
    </tr>
  )
}
