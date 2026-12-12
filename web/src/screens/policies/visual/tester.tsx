import * as React from "react"
import { FlaskConical } from "lucide-react"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { Textarea } from "@/components/ui/textarea"
import { Spinner } from "@/components/ui/spinner"
import { api, type Json } from "@/lib/api"
import { cn } from "@/lib/utils"
import { FIELD_LABEL, TEXT_FIELDS, fieldCheckFires, fieldCheckText, matchesIn, type Match, type SectionValue } from "./model"

export const HINT_TONES = ["bg-s1", "bg-s2", "bg-s3", "bg-s4", "bg-s5", "bg-s6", "bg-s7", "bg-s8"]
const MARK_TONES = ["bg-s1-bg", "bg-s2-bg", "bg-s3-bg", "bg-s4-bg", "bg-s5-bg", "bg-s6-bg", "bg-s7-bg", "bg-s8-bg"]
export const hintTone = (i: number): string => HINT_TONES[i % HINT_TONES.length]

const OWN = "__own__"

let samplesCache: Promise<Json[]> | null = null
function samples(): Promise<Json[]> {
  samplesCache ??= api.labels({ limit: 60 }).then((r: Json) => (r?.items || []) as Json[], () => [])
  return samplesCache
}

function Marked({ text, matches }: { text: string; matches: Match[] }) {
  const parts: React.ReactNode[] = []
  let at = 0
  for (const m of matches) {
    if (m.start < at) continue
    if (m.start > at) parts.push(text.slice(at, m.start))
    parts.push(
      <mark key={`${m.start}-${m.hint}`} data-hint={m.hint} title={`hint ${m.hint + 1}`} className={cn("rounded-sm px-0.5 text-foreground ring-1 ring-foreground/15", MARK_TONES[m.hint % MARK_TONES.length])}>
        {text.slice(m.start, m.end)}
        <sup className="ml-0.5 text-[9px] font-semibold text-muted-foreground">{m.hint + 1}</sup>
      </mark>,
    )
    at = m.end
  }
  if (at < text.length) parts.push(text.slice(at))
  return <>{parts}</>
}

function excerpt(text: string, matches: Match[]): { text: string; matches: Match[] } {
  if (!matches.length) return { text: text.length > 280 ? `${text.slice(0, 280)}…` : text, matches }
  const from = Math.max(0, matches[0].start - 120)
  const to = Math.min(text.length, matches[matches.length - 1].end + 120)
  const cut = text.slice(from, to)
  return { text: (from ? "…" : "") + cut + (to < text.length ? "…" : ""), matches: matches.map((m) => ({ ...m, start: m.start - from + (from ? 1 : 0), end: m.end - from + (from ? 1 : 0) })) }
}

export function useSectionTest(section: SectionValue | null) {
  const [source, setSource] = React.useState<string>(OWN)
  const [own, setOwn] = React.useState("")
  const [posting, setPosting] = React.useState<Json>(null)
  const [loading, setLoading] = React.useState(false)
  const [list, setList] = React.useState<Json[]>([])
  React.useEffect(() => {
    let live = true
    samples().then((x) => live && setList(x))
    return () => {
      live = false
    }
  }, [])
  React.useEffect(() => {
    if (source === OWN) {
      setPosting(null)
      return
    }
    let live = true
    setLoading(true)
    api.posting(source).then(
      (d: Json) => live && (setPosting(d?.posting || null), setLoading(false)),
      () => live && (setPosting(null), setLoading(false)),
    )
    return () => {
      live = false
    }
  }, [source])

  const fields: { field: string; text: string }[] = posting
    ? TEXT_FIELDS.map((f) => ({ field: f as string, text: String(posting[f] ?? "") })).filter((x) => x.text.trim())
    : own.trim()
      ? [{ field: "text", text: own }]
      : []
  const hints = section?.hints || []
  const results = fields.map((f) => ({ ...f, ...matchesIn(f.text, hints) }))
  const errors: Record<number, string> = Object.assign({}, ...results.map((r) => r.errors))
  const catches: string[][] = hints.map((_, i) => results.flatMap((r) => r.matches.filter((m) => m.hint === i).map((m) => r.text.slice(m.start, m.end))))
  const tested = fields.length > 0
  return { source, setSource, own, setOwn, posting, loading, list, results, errors, catches, tested }
}

export type SectionTest = ReturnType<typeof useSectionTest>

export function SectionTester({ section, test }: { section: SectionValue; test: SectionTest }) {
  const { source, setSource, own, setOwn, posting, loading, list, results, tested } = test
  const hit = results.filter((r) => r.matches.length)
  const fieldChecks = posting ? section.field_hints.map((f) => ({ f, fires: fieldCheckFires(posting, f) })) : []
  const textFires = hit.length > 0
  const fires = textFires || fieldChecks.some((x) => x.fires)
  return (
    <aside data-slot="section-tester" aria-label="Test this section" className="grid content-start gap-3 rounded-lg border bg-muted/20 p-3">
      <div className="flex items-center gap-2">
        <FlaskConical aria-hidden="true" className="size-4 text-muted-foreground" />
        <h4 className="text-sm font-semibold">Test {section.id}</h4>
        {tested ? (
          <span data-slot="tester-verdict" data-fires={fires || undefined} className={cn("ml-auto rounded-full px-2 py-0.5 text-[11px] font-medium", fires ? "bg-hint/15 text-foreground" : "bg-muted text-muted-foreground")}>
            {fires ? "hints fire" : "no hint fires"}
          </span>
        ) : null}
      </div>
      <Select value={source} onValueChange={setSource}>
        <SelectTrigger size="sm" className="w-full text-[13px]" aria-label="Test text">
          <SelectValue />
        </SelectTrigger>
        <SelectContent className="max-h-80">
          <SelectItem value={OWN}>My own text</SelectItem>
          {list.map((r: Json) => (
            <SelectItem key={r.job_id} value={String(r.job_id)}>
              <span className="truncate">{r.title || r.job_id}</span>
              <span className="ml-2 text-[11px] text-muted-foreground">{String(r.effective_label || r.label || "").replace("NEEDS_REVIEW", "REVIEW")}</span>
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
      {source === OWN ? (
        <Textarea
          value={own}
          onChange={(e) => setOwn(e.target.value)}
          aria-label="Text to test"
          placeholder={"Paste a posting or a sentence, e.g.\n“Work from home data entry, pay a $50 starter kit fee to begin.”"}
          className="min-h-28 text-[13px]"
        />
      ) : loading ? (
        <p className="flex items-center gap-2 text-xs text-muted-foreground">
          <Spinner className="size-3.5" /> Loading the posting…
        </p>
      ) : null}

      {tested ? (
        <div data-slot="tester-results" className="grid max-h-[28rem] gap-2 overflow-y-auto">
          {(source === OWN ? results : hit).map((r) => {
            const ex = source === OWN ? r : excerpt(r.text, r.matches)
            return (
              <div key={r.field} data-field={r.field} className="rounded-md border bg-background p-2">
                {source !== OWN ? <p className="mb-1 text-[10px] font-medium tracking-wide text-muted-foreground uppercase">{FIELD_LABEL[r.field] ?? r.field}</p> : null}
                <p className="text-[13px] leading-relaxed whitespace-pre-wrap">
                  <Marked text={ex.text} matches={ex.matches} />
                </p>
              </div>
            )
          })}
          {source !== OWN && !hit.length && posting ? <p className="text-xs text-muted-foreground">No text hint of {section.id} matches this posting.</p> : null}
          {fieldChecks.length ? (
            <ul className="grid gap-1 rounded-md border bg-background p-2 text-xs">
              {fieldChecks.map(({ f, fires: on }, i) => (
                <li key={i} className="flex items-center gap-2">
                  <span className={cn("size-2 rounded-full", on ? "bg-hint" : on === null ? "bg-muted-foreground/30" : "bg-border")} />
                  {fieldCheckText(f)}
                  <span className="ml-auto text-muted-foreground">{on === null ? "not provided" : on ? "holds" : "does not hold"}</span>
                </li>
              ))}
            </ul>
          ) : null}
        </div>
      ) : (
        <p className="text-xs text-muted-foreground">Pick a recorded posting or paste text to see what each hint catches, highlighted with its number.</p>
      )}
      <p className="text-[11px] leading-snug text-muted-foreground">
        Hints only route a posting and point the model at text; the label comes from the model and the decision rule. Step 3 (Dry run) measures the change on real postings.
      </p>
    </aside>
  )
}
