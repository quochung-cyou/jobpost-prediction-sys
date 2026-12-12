import { Fragment } from "react"
import { sectionTone } from "@/components/app/section-chip"
import { cn } from "@/lib/utils"
import { segmentField, textParts, TOKEN_TEXT, type EvidenceSpan, type HintSpan } from "@/lib/highlight"

export function EntityText({ text }: { text: string }) {
  return (
    <>
      {textParts(text).map((p, i) =>
        p.entity ? (
          <span key={i} className="ent" data-glyph={p.entity.glyph} title={`Written as ${p.entity.raw} in the source text`}>
            <span className="ent-raw">{p.entity.raw}</span>
          </span>
        ) : (
          p.text
        ),
      )}
    </>
  )
}

export function FieldText({
  text,
  evidence = [],
  hints = [],
  showHints = true,
  onMismatch,
}: {
  text: string
  evidence?: EvidenceSpan[]
  hints?: HintSpan[]
  showHints?: boolean
  onMismatch?: (idx: number[]) => void
}) {
  const { segments, mismatched } = segmentField(text, { evidence, hints: showHints ? hints : [] })
  if (onMismatch && mismatched.length) queueMicrotask(() => onMismatch(mismatched))
  return (
    <>
      {segments.map((s, i) => {
        if (s.kind === "ev-tag") {
          const tone = sectionTone(s.slot)
          return (
            <span
              key={`t${i}`}
              data-slot="ev-tag"
              data-ev={String(s.idx)}
              aria-hidden="true"
              className={cn("mr-0.5 rounded-[3px] px-1 align-[1px] font-mono text-[10px] font-semibold", tone.bg, tone.text)}
            >
              {s.section || "ev"}
            </span>
          )
        }
        if (s.kind === "hint-tag") {
          return (
            <sup key={`h${i}`} data-slot="hint-tag" data-hint={String(s.idx)} aria-hidden="true" className="ml-px font-mono text-[10px] text-hint">
              {s.section}
            </sup>
          )
        }
        let node: React.ReactNode = s.token ? s.text : <EntityText text={s.text} />
        if (s.token) {
          node = (
            <span data-slot="token" title={`Placeholder for a ${TOKEN_TEXT[s.token]} (anonymised in the source data)`} className="rounded-sm bg-muted px-0.5 font-mono text-[0.85em]">
              {node}
            </span>
          )
        }
        if (s.hints) {
          node = (
            <span
              data-slot="hint"
              data-hint={s.hints.idx.join(" ")}
              data-sec={s.hints.first || ""}
              title={`Tier-0 hint ${s.hints.sections.join(", ")}: a pattern match that routed this posting. A hint, not evidence.`}
              className="underline decoration-hint-line decoration-dotted underline-offset-4"
            >
              {node}
            </span>
          )
        }
        if (s.evidence) {
          const tone = sectionTone(s.evidence.slot)
          node = (
            <mark
              data-slot="ev"
              data-ev={s.evidence.idx.join(" ")}
              data-sec={s.evidence.section || ""}
              data-overlap={s.evidence.overlap || undefined}
              className={cn("rounded-[2px] text-foreground underline decoration-2 underline-offset-[3px]", tone.bg, tone.decoration)}
            >
              {node}
            </mark>
          )
        }
        return <Fragment key={`s${i}`}>{node}</Fragment>
      })}
    </>
  )
}
