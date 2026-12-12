import * as React from "react"
import { createPortal } from "react-dom"
import { ChevronDown, ChevronUp } from "lucide-react"
import { Button } from "@/components/ui/button"
import { Kbd } from "@/components/ui/kbd"
import { Label } from "@/components/ui/label"
import { Switch } from "@/components/ui/switch"
import { FieldText } from "@/components/app/field-text"
import { SectionChip } from "@/components/app/section-chip"
import type { Json } from "@/lib/api"
import { FIELD_TEXT } from "@/lib/format"
import { cn } from "@/lib/utils"
import { reveal } from "./case-dom"
import { fieldSpans, META_FIELDS, sectionOf, TEXT_FIELDS, type CaseModel, type FieldHint } from "./case-model"

export const HEADING = "flex items-center gap-2 text-[11px] font-semibold tracking-[0.06em] text-muted-foreground uppercase"

export interface ActiveQuote {
  idx: number
  seq: number
  scroll: boolean
}

export function FieldHintChip({ hint }: { hint: FieldHint }) {
  return (
    <span
      data-slot="field-hint"
      data-section={hint.section}
      title={`Tier-0 hint for ${hint.section}: ${hint.detail}. A pre-filter signal on the field as a whole, not evidence.`}
      className="inline-flex h-4 items-center gap-1 rounded-[4px] border border-dashed border-hint-line px-1 font-mono text-[10px] font-normal tracking-normal text-hint normal-case"
    >
      hint {hint.section}
    </span>
  )
}

function emptyText(value: unknown): string {
  return value === null || value === undefined ? "Not provided by this source" : "Not given"
}

const given = (v: unknown) => typeof v === "boolean" || (typeof v === "string" && v.trim() !== "")

function Particulars({ model, showHints }: { model: CaseModel; showHints: boolean }) {
  const p = model.posting
  const shown = META_FIELDS.filter((f) => given(p[f]))
  const empty = META_FIELDS.filter((f) => !given(p[f]))
  const hintsOf = (f: string) => (showHints ? model.fieldHints.filter((h) => h.field === f) : [])
  return (
    <section aria-labelledby="pf-particulars">
      <h2 id="pf-particulars" className={HEADING}>
        Particulars
      </h2>
      {shown.length ? (
        <dl className="mt-3 grid grid-cols-[repeat(auto-fill,minmax(10rem,1fr))] gap-x-6 gap-y-3">
          {shown.map((f) => {
            const v = p[f]
            const { evidence, hints } = fieldSpans(model, f)
            const long = typeof v === "string" && v.length > 34
            return (
              <div key={f} id={`pf-${f}`} className={cn("min-w-0", long && "col-span-2")}>
                <dt className="flex items-center gap-1.5 text-xs text-muted-foreground">
                  {FIELD_TEXT[f] || f}
                  {hintsOf(f).map((h, i) => (
                    <FieldHintChip key={i} hint={h} />
                  ))}
                </dt>
                <dd className="mt-0.5 text-sm">
                  {typeof v === "boolean" ? (
                    <span>{v ? "Yes" : "No"}</span>
                  ) : (
                    <span data-field={f} className="break-words">
                      <FieldText text={v} evidence={evidence} hints={hints} showHints={showHints} />
                    </span>
                  )}
                </dd>
              </div>
            )
          })}
        </dl>
      ) : null}
      {(["Not given", "Not provided by this source"] as const).map((what) => {
        const fields = empty.filter((f) => emptyText(p[f]) === what)
        if (!fields.length) return null
        return (
          <p key={what} data-slot="empty-fields" className="mt-3 flex flex-wrap items-center gap-x-1.5 gap-y-1 text-xs text-muted-foreground">
            <span className="italic">{what}:</span>
            {fields.map((f, i) => (
              <span key={f} id={`pf-${f}`} className="inline-flex items-center gap-1 text-foreground">
                {FIELD_TEXT[f] || f}
                {hintsOf(f).map((h, j) => (
                  <FieldHintChip key={j} hint={h} />
                ))}
                {i < fields.length - 1 ? <span className="text-muted-foreground">·</span> : null}
              </span>
            ))}
          </p>
        )
      })}
    </section>
  )
}

function TextField({ model, field, showHints }: { model: CaseModel; field: string; showHints: boolean }) {
  const v = model.posting[field]
  const fh = showHints ? model.fieldHints.filter((h) => h.field === field) : []
  const { evidence, hints } = fieldSpans(model, field)
  return (
    <section id={`pf-${field}`} aria-labelledby={`pf-${field}-h`} className="scroll-mt-14">
      <h2 id={`pf-${field}-h`} className={HEADING}>
        {FIELD_TEXT[field] || field}
        {fh.map((h, i) => (
          <FieldHintChip key={i} hint={h} />
        ))}
      </h2>
      {typeof v === "string" && v.trim() ? (
        <div data-field={field} className="mt-2.5 text-[15px] leading-[1.72] break-words whitespace-pre-wrap">
          <FieldText text={v} evidence={evidence} hints={hints} showHints={showHints} />
        </div>
      ) : (
        <p className="mt-2 text-sm text-muted-foreground italic">{emptyText(v)}</p>
      )}
    </section>
  )
}

function SectionCard({ anchor, ids, policy, version }: { anchor: DOMRect; ids: string[]; policy: Json; version: string }) {
  const ref = React.useRef<HTMLDivElement>(null)
  const [pos, setPos] = React.useState<{ top: number; left: number } | null>(null)
  React.useLayoutEffect(() => {
    const el = ref.current
    if (!el) return
    const h = el.offsetHeight
    const w = el.offsetWidth
    let top = anchor.bottom + 8
    if (top + h > window.innerHeight - 8) top = Math.max(8, anchor.top - h - 8)
    const left = Math.max(8, Math.min(window.innerWidth - w - 8, anchor.left))
    setPos({ top, left })
  }, [anchor])
  return createPortal(
    <div
      ref={ref}
      role="tooltip"
      data-slot="section-card"
      style={{ top: pos?.top ?? -9999, left: pos?.left ?? -9999 }}
      className="pointer-events-none fixed z-50 grid w-[min(24rem,calc(100vw-16px))] gap-3 rounded-lg border bg-popover p-3 text-popover-foreground shadow-md"
    >
      {ids.map((id) => {
        const s = sectionOf(policy, id)
        return (
          <div key={id} className="grid gap-1.5">
            <div className="flex items-center gap-2">
              <SectionChip id={id} />
              <span className="text-sm font-medium">{s ? s.title : "Not in this policy version"}</span>
            </div>
            {s ? <p className="text-[13px] leading-relaxed text-muted-foreground">{s.text}</p> : null}
          </div>
        )
      })}
      <p className="border-t pt-2 text-xs text-muted-foreground">Policy {version} · click to find the quote in the inspector</p>
    </div>,
    document.body,
  )
}

export function PostingPane({
  model,
  policy,
  showHints,
  onToggleHints,
  active,
  onStep,
  onMarkClick,
  paneRef,
}: {
  model: CaseModel
  policy: Json
  showHints: boolean
  onToggleHints: (on: boolean) => void
  active: ActiveQuote | null
  onStep: (delta: number) => void
  onMarkClick: (idx: number) => void
  paneRef: React.RefObject<HTMLDivElement | null>
}) {
  const [hover, setHover] = React.useState<{ rect: DOMRect; ids: string[] } | null>(null)
  const n = model.order.length
  const pos = active ? model.order.indexOf(active.idx) : -1
  const hintCount = model.hints.length + model.fieldHints.length

  const sectionsOf = (mark: HTMLElement): string[] => {
    const idx = (mark.dataset.ev || "").split(" ").map(Number)
    return [...new Set(idx.map((i) => model.quotes[i]?.section).filter((s): s is string => Boolean(s)))]
  }

  return (
    <div
      ref={paneRef}
      data-slot="posting-pane"
      className="h-full overflow-y-auto overscroll-contain"
      onScroll={() => hover && setHover(null)}
      onMouseOver={(e) => {
        const m = (e.target as Element).closest<HTMLElement>("mark[data-slot=ev]")
        if (!m) return
        const ids = sectionsOf(m)
        if (ids.length) setHover({ rect: m.getBoundingClientRect(), ids })
      }}
      onMouseOut={(e) => {
        const m = (e.target as Element).closest("mark[data-slot=ev]")
        if (!m || m.contains(e.relatedTarget as Node | null)) return
        setHover(null)
      }}
      onClick={(e) => {
        const m = (e.target as Element).closest<HTMLElement>("mark[data-slot=ev]")
        if (m) onMarkClick(Number((m.dataset.ev || "").split(" ")[0]))
      }}
    >
      <div data-slot="posting-toolbar" className="sticky top-0 z-10 flex h-11 items-center gap-3 border-b bg-background px-6 lg:px-8">
        <span className={HEADING}>Posting</span>
        {model.detail.split ? <span className="truncate font-mono text-xs text-muted-foreground">{model.detail.split}</span> : null}
        <div className="ml-auto flex items-center gap-4">
          <div className="flex items-center gap-1" role="group" aria-label="Evidence quotes">
            <span data-slot="quote-position" aria-live="polite" className="mr-1 text-xs text-muted-foreground tnum">
              {n === 0 ? "No quotes in the text" : pos >= 0 ? `Quote ${pos + 1} of ${n}` : `${n} ${n === 1 ? "quote" : "quotes"}`}
            </span>
            <Button variant="ghost" size="icon-xs" disabled={!n} onClick={() => onStep(-1)} aria-label="Previous quote (N)" aria-keyshortcuts="Shift+N" title="Previous quote (N)">
              <ChevronUp />
            </Button>
            <Button variant="ghost" size="icon-xs" disabled={!n} onClick={() => onStep(1)} aria-label="Next quote (n)" aria-keyshortcuts="n" title="Next quote (n)">
              <ChevronDown />
            </Button>
          </div>
          <div className="flex items-center gap-2">
            <Switch id="show-hints" size="sm" checked={showHints} onCheckedChange={onToggleHints} aria-keyshortcuts="h" disabled={!hintCount} />
            <Label htmlFor="show-hints" className="text-xs font-normal text-muted-foreground">
              Tier-0 hints{hintCount ? <span className="font-mono tnum"> {hintCount}</span> : null}
            </Label>
            <Kbd>h</Kbd>
          </div>
        </div>
      </div>
      <article
        aria-label="Posting"
        data-hints={showHints ? "shown" : "hidden"}
        className={cn(
          "grid max-w-[46rem] gap-8 px-6 pt-6 pb-24 lg:px-8",
          "[&_mark[data-active]]:outline-2 [&_mark[data-active]]:outline-offset-1 [&_mark[data-active]]:outline-brand [&_mark[data-slot=ev]]:cursor-pointer",
        )}
      >
        <Particulars model={model} showHints={showHints} />
        {TEXT_FIELDS.map((f) => (
          <TextField key={f} model={model} field={f} showHints={showHints} />
        ))}
      </article>
      {hover ? <SectionCard anchor={hover.rect} ids={hover.ids} policy={policy} version={model.result?.policy_version || ""} /> : null}
      <ActiveMarks active={active} paneRef={paneRef} showHints={showHints} model={model} />
    </div>
  )
}

function ActiveMarks({
  active,
  paneRef,
  showHints,
  model,
}: {
  active: ActiveQuote | null
  paneRef: React.RefObject<HTMLDivElement | null>
  showHints: boolean
  model: CaseModel
}) {
  const scrolled = React.useRef(-1)
  React.useEffect(() => {
    const root = paneRef.current?.closest("[data-screen=case]") || document
    for (const m of root.querySelectorAll("mark[data-slot=ev][data-active]")) m.removeAttribute("data-active")
    if (!active) return
    const marks = [...root.querySelectorAll<HTMLElement>(`mark[data-slot=ev][data-ev~="${active.idx}"]`)]
    for (const m of marks) m.setAttribute("data-active", "true")
    if (active.scroll && scrolled.current !== active.seq && marks[0]) {
      scrolled.current = active.seq
      reveal(marks[0])
    }
  }, [active, paneRef, showHints, model])
  return null
}
