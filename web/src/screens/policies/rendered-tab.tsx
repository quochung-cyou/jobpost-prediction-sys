import * as React from "react"
import { Check, Copy } from "lucide-react"
import { Button } from "@/components/ui/button"
import { SectionChip, sectionTone } from "@/components/app/section-chip"
import type { Json } from "@/lib/api"
import { count } from "@/lib/format"
import { cn } from "@/lib/utils"
import { shortHash } from "./logic"

interface Row {
  n: number
  text: string
  section: string | null
  head: boolean
}

function rowsOf(rendered: string, ids: Set<string>): Row[] {
  let section: string | null = null
  return rendered.replace(/\n$/, "").split("\n").map((text, i) => {
    const m = /^(§\d+)\s/.exec(text)
    let head = false
    if (m && ids.has(m[1])) {
      section = m[1]
      head = true
    } else if (!text.trim() || text === "Edge cases") section = null
    return { n: i + 1, text, section, head }
  })
}

export function RenderedTab({ policy }: { policy: Json }) {
  const rendered: string = policy.rendered || ""
  const ids = React.useMemo(() => new Set<string>((policy.sections || []).map((s: Json) => s.id)), [policy])
  const rows = React.useMemo(() => rowsOf(rendered, ids), [rendered, ids])
  const [copied, setCopied] = React.useState(false)
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(rendered)
      setCopied(true)
      setTimeout(() => setCopied(false), 1600)
    } catch {
      setCopied(false)
    }
  }
  return (
    <section data-tab="text" aria-label="Rendered text" className="overflow-hidden rounded-lg border">
      <div className="flex flex-wrap items-center gap-x-4 gap-y-1 border-b bg-muted/40 px-3 py-1.5">
        <p className="text-xs text-muted-foreground">
          Exactly the text the agent receives as its policy, line for line.
        </p>
        <Button type="button" variant="ghost" size="xs" className="ml-auto" onClick={copy}>
          {copied ? <Check aria-hidden="true" /> : <Copy aria-hidden="true" />}
          {copied ? "Copied" : "Copy text"}
        </Button>
      </div>
      <div className="py-2">
        <div data-slot="rendered" className="font-mono text-[13px] leading-5">
          {rows.map((r) => {
            const tone = r.section ? sectionTone(r.section) : null
            return (
              <div key={r.n} data-line={r.n} data-section={r.section || undefined} className="flex">
                <span aria-hidden="true" className="w-11 shrink-0 pr-3 text-right text-muted-foreground/70 tnum select-none">
                  {r.n}
                </span>
                <span aria-hidden={!r.head} className={cn("flex w-14 shrink-0 items-start border-l-2 pl-2", tone ? tone.border : "border-transparent")}>
                  {r.head && r.section ? <SectionChip id={r.section} /> : null}
                </span>
                <span
                  className={cn(
                    "max-w-[110ch] min-w-0 flex-1 pr-6 pl-2 break-words whitespace-pre-wrap",
                    r.n === 1 && "font-semibold",
                    r.head && "font-semibold",
                    r.text === "Edge cases" && "font-semibold",
                  )}
                >
                  {r.text || " "}
                </span>
              </div>
            )
          })}
        </div>
      </div>
      <div className="flex flex-wrap gap-x-4 border-t bg-muted/40 px-3 py-1 font-mono text-[11px] text-muted-foreground tnum">
        <span>{count(rendered.length)} characters</span>
        <span>{count(rows.length)} lines</span>
        <span>{count(ids.size)} sections</span>
        <span>content hash {shortHash(policy.content_hash)}</span>
      </div>
    </section>
  )
}
