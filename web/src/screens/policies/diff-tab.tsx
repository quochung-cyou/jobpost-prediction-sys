import * as React from "react"
import { CircleAlert, GitCompareArrows } from "lucide-react"
import { Skeleton } from "@/components/ui/skeleton"
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group"
import { EmptyState } from "@/components/app/empty-state"
import { Pill } from "@/components/app/pills"
import { SectionChip } from "@/components/app/section-chip"
import { VerdictBadge } from "@/components/app/verdict-badge"
import { api, describeError, type Json } from "@/lib/api"
import { plural, sectionSlot } from "@/lib/format"
import { sectionMap, wordDiff, type WordOp } from "@/lib/policy"
import { getPolicy, state } from "@/lib/store"
import { cn } from "@/lib/utils"

function Words({ a, b }: { a: string; b: string }) {
  const ops: WordOp[] = React.useMemo(() => wordDiff(a, b), [a, b])
  return (
    <>
      {ops.map((o, i) =>
        o.op === "same" ? (
          <React.Fragment key={i}>{o.text}</React.Fragment>
        ) : o.op === "add" ? (
          <ins key={i} className="rounded-[3px] bg-ok-soft px-0.5 text-ok no-underline">
            {o.text}
          </ins>
        ) : (
          <del key={i} className="rounded-[3px] bg-danger-soft px-0.5 text-danger decoration-danger/60">
            {o.text}
          </del>
        ),
      )}
    </>
  )
}

function ListDiff({ label, a, b, mono = false }: { label: string; a: string[]; b: string[]; mono?: boolean }) {
  const old = new Set(a)
  const now = new Set(b)
  if (a.length === b.length && a.every((x, i) => x === b[i])) return null
  const rows = [...b.map((x) => ({ x, kind: old.has(x) ? "same" : "add" })), ...a.filter((x) => !now.has(x)).map((x) => ({ x, kind: "del" }))]
  return (
    <div className="grid gap-1">
      {label ? <p className="text-xs font-medium text-muted-foreground">{label}</p> : null}
      <ul className={cn("grid gap-0.5 text-[13px]", mono && "font-mono text-xs")}>
        {rows.map((r, i) => (
          <li
            key={i}
            data-change={r.kind}
            className={cn(
              "grid grid-cols-[1rem_1fr] gap-1 rounded-[4px] px-1.5 py-0.5 break-all",
              r.kind === "add" && "bg-ok-soft text-ok",
              r.kind === "del" && "bg-danger-soft text-danger line-through decoration-danger/60",
            )}
          >
            <span aria-hidden="true" className="select-none">{r.kind === "add" ? "+" : r.kind === "del" ? "−" : ""}</span>
            <span>
              <span className="sr-only">{r.kind === "add" ? "added: " : r.kind === "del" ? "removed: " : ""}</span>
              {r.x}
            </span>
          </li>
        ))}
      </ul>
    </div>
  )
}

const fieldHint = (f: Json) => Object.entries(f || {}).filter(([, v]) => v !== null && v !== undefined).map(([k, v]) => `${k}: ${JSON.stringify(v)}`).join(", ")

const KIND_TEXT: Record<string, string> = { added: "added", changed: "changed", removed: "removed" }

function SectionDiff({ id, kind, a, b }: { id: string; kind: "added" | "changed" | "removed"; a: Json; b: Json }) {
  const cur = b || a
  return (
    <article
      data-diff-section={id}
      data-kind={kind}
      className="grid gap-3 rounded-lg border border-l-[3px] px-4 py-3"
      style={{ borderLeftColor: `var(--s${sectionSlot(id)})` }}
    >
      <header className="flex flex-wrap items-center gap-2">
        <SectionChip id={id} removed={kind === "removed"} />
        <h3 className={cn("text-sm font-semibold", kind === "removed" && "text-muted-foreground line-through")}>
          {kind === "changed" ? <Words a={a.title} b={b.title} /> : cur.title}
        </h3>
        <Pill tone={kind === "added" ? "ok" : kind === "removed" ? "danger" : "info"} className="ml-auto">
          {KIND_TEXT[kind]}
        </Pill>
      </header>
      <p className={cn("text-[13px] leading-relaxed", kind === "removed" && "text-muted-foreground line-through")}>
        {kind === "changed" ? <Words a={a.text} b={b.text} /> : cur.text}
      </p>
      {kind === "changed" && (a.alone || "VIOLATING") !== (b.alone || "VIOLATING") ? (
        <p className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
          Alone, this section means
          <VerdictBadge label={a.alone || "VIOLATING"} size="sm" className="opacity-70" />
          <span aria-hidden="true">→</span>
          <VerdictBadge label={b.alone || "VIOLATING"} size="sm" />
        </p>
      ) : null}
      {kind === "changed" ? (
        <>
          <ListDiff label="Tier-0 hints" a={a.hints || []} b={b.hints || []} mono />
          <ListDiff label="Field hints" a={(a.field_hints || []).map(fieldHint)} b={(b.field_hints || []).map(fieldHint)} mono />
        </>
      ) : cur.hints?.length ? (
        <p className="text-xs text-muted-foreground">{plural(cur.hints.length, "tier-0 hint")}</p>
      ) : null}
    </article>
  )
}

export function DiffTab({ policy }: { policy: Json }) {
  const version: string = policy.version
  const active = state.activeVersion
  const choices = React.useMemo(() => {
    const out: { key: string; version: string; text: string }[] = []
    if (policy.parent_version) out.push({ key: "parent", version: policy.parent_version, text: "parent" })
    if (active && active !== version) {
      const same = out.find((c) => c.version === active)
      if (same) same.text = "parent, active"
      else out.push({ key: "active", version: active, text: "active" })
    }
    return out
  }, [policy, active, version])
  const [base, setBase] = React.useState<string | null>(choices[0]?.version ?? null)
  const [data, setData] = React.useState<{ d: Json; old: Json } | null>(null)
  const [error, setError] = React.useState<unknown>(null)

  React.useEffect(() => {
    if (!base) return
    let live = true
    setData(null)
    setError(null)
    Promise.all([api.diff(version, base), getPolicy(base)]).then(
      ([d, old]) => live && setData({ d, old }),
      (e) => live && setError(e),
    )
    return () => {
      live = false
    }
  }, [version, base, policy.content_hash])

  if (!base) {
    return (
      <div className="rounded-lg border" data-tab="diff">
        <EmptyState icon={GitCompareArrows} title="Nothing to compare with" description={`${version} has no parent and there is no other active version.`} />
      </div>
    )
  }

  let body: React.ReactNode
  if (error) {
    body = (
      <div className="rounded-lg border">
        <EmptyState icon={CircleAlert} tone="error" title="The diff did not load" description={describeError(error)} />
      </div>
    )
  } else if (!data) {
    body = <Skeleton className="h-64 w-full" />
  } else {
    const { d, old } = data
    const o = sectionMap(old)
    const n = sectionMap(policy)
    const touched = [...d.added, ...d.changed, ...d.removed]
    const unchanged = (policy.sections || []).map((s: Json) => s.id).filter((id: string) => !touched.includes(id))
    const order: { id: string; kind: "added" | "changed" | "removed" }[] = [
      ...(policy.sections || []).filter((s: Json) => d.added.includes(s.id) || d.changed.includes(s.id)).map((s: Json) => ({ id: s.id, kind: d.added.includes(s.id) ? "added" : "changed" })),
      ...d.removed.map((id: string) => ({ id, kind: "removed" as const })),
    ]
    const nothing = !touched.length && !d.decision_changed && !d.edge_cases_changed
    body = nothing ? (
      <div className="rounded-lg border">
        <EmptyState icon={GitCompareArrows} title={`No change against ${base}`} description="The sections, the decision and the edge cases are the same. A dry run would change no label." />
      </div>
    ) : (
      <div className="grid gap-3">
        {d.global_change ? (
          <p data-slot="global-change" className="flex items-start gap-2 rounded-lg border border-warn/30 bg-warn-soft px-4 py-2.5 text-[13px] text-warn">
            <CircleAlert aria-hidden="true" className="mt-0.5 size-4 shrink-0" />
            <span>
              <b className="font-semibold">A global change.</b>{" "}
              {(() => {
                const what = [d.decision_changed && "the decision", d.edge_cases_changed && "the edge cases", d.removed.length && plural(d.removed.length, "removed section")]
                  .filter(Boolean)
                  .join(" and ")
                return `${what[0].toUpperCase()}${what.slice(1)} changed`
              })()}
              : that can move any label, so a re-label after publishing covers every label in its window.
            </span>
          </p>
        ) : null}
        {d.decision_changed ? (
          <article data-diff-section="decision" data-kind="changed" className="grid gap-2 rounded-lg border px-4 py-3">
            <h3 className="text-sm font-semibold">Decision</h3>
            <p className="text-[13px] leading-relaxed">
              <Words a={old.decision} b={policy.decision} />
            </p>
          </article>
        ) : null}
        {order.map((x) => (
          <SectionDiff key={x.id} id={x.id} kind={x.kind} a={o[x.id]} b={n[x.id]} />
        ))}
        {d.edge_cases_changed ? (
          <article data-diff-section="edge_cases" data-kind="changed" className="grid gap-2 rounded-lg border px-4 py-3">
            <h3 className="text-sm font-semibold">Edge cases</h3>
            <ListDiff label="" a={(old.edge_cases || []).map((e: string) => e.trim())} b={(policy.edge_cases || []).map((e: string) => e.trim())} />
          </article>
        ) : null}
        {unchanged.length ? (
          <p className="flex flex-wrap items-center gap-1.5 text-xs text-muted-foreground">
            Unchanged:
            {unchanged.map((id: string) => (
              <SectionChip key={id} id={id} title={n[id]?.title} />
            ))}
          </p>
        ) : null}
      </div>
    )
  }

  const summary = data && !error ? data.d : null
  return (
    <section data-tab="diff" aria-label={`Diff of ${version} against ${base}`} aria-busy={!data && !error} className="grid gap-4">
      <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
        <div className="flex items-center gap-2">
          <span className="text-xs text-muted-foreground">{version} against</span>
          {choices.length > 1 ? (
            <ToggleGroup type="single" variant="outline" size="sm" value={base} onValueChange={(v) => v && setBase(v)} aria-label="Compare with">
              {choices.map((c) => (
                <ToggleGroupItem key={c.key} value={c.version} className="px-2.5 text-xs">
                  <span className="font-mono">{c.version}</span>
                  <span className="text-muted-foreground">{c.text}</span>
                </ToggleGroupItem>
              ))}
            </ToggleGroup>
          ) : (
            <span className="text-sm">
              <span className="font-mono font-medium">{base}</span> <span className="text-muted-foreground">({choices[0]?.text})</span>
            </span>
          )}
        </div>
        {summary ? (
          <p data-slot="diff-summary" className="flex flex-wrap items-center gap-1.5 text-xs">
            {summary.added.length ? <Pill tone="ok">{plural(summary.added.length, "section")} added</Pill> : null}
            {summary.changed.length ? <Pill tone="info">{plural(summary.changed.length, "section")} changed</Pill> : null}
            {summary.removed.length ? <Pill tone="danger">{plural(summary.removed.length, "section")} removed</Pill> : null}
            {summary.decision_changed ? <Pill tone="warn">decision changed</Pill> : null}
            {summary.edge_cases_changed ? <Pill tone="warn">edge cases changed</Pill> : null}
          </p>
        ) : null}
      </div>
      {body}
    </section>
  )
}
