import { cn } from "@/lib/utils"
import { sectionSlot } from "@/lib/format"

const TONES = [
  { text: "text-s0", bg: "bg-s0-bg", border: "border-s0", decoration: "decoration-s0" },
  { text: "text-s1", bg: "bg-s1-bg", border: "border-s1", decoration: "decoration-s1" },
  { text: "text-s2", bg: "bg-s2-bg", border: "border-s2", decoration: "decoration-s2" },
  { text: "text-s3", bg: "bg-s3-bg", border: "border-s3", decoration: "decoration-s3" },
  { text: "text-s4", bg: "bg-s4-bg", border: "border-s4", decoration: "decoration-s4" },
  { text: "text-s5", bg: "bg-s5-bg", border: "border-s5", decoration: "decoration-s5" },
  { text: "text-s6", bg: "bg-s6-bg", border: "border-s6", decoration: "decoration-s6" },
  { text: "text-s7", bg: "bg-s7-bg", border: "border-s7", decoration: "decoration-s7" },
  { text: "text-s8", bg: "bg-s8-bg", border: "border-s8", decoration: "decoration-s8" },
] as const

export type Tone = (typeof TONES)[number]

export function sectionTone(slotOrId: number | string | null | undefined): Tone {
  const slot = typeof slotOrId === "number" ? slotOrId : sectionSlot(slotOrId)
  return TONES[slot] ?? TONES[0]
}

export function SectionChip({
  id,
  title,
  removed = false,
  className,
}: {
  id: string
  title?: string | null
  removed?: boolean
  className?: string
}) {
  const tone = sectionTone(id)
  return (
    <span
      data-slot="section"
      data-section={id}
      title={title || undefined}
      className={cn(
        "inline-flex h-5 shrink-0 items-center rounded-[5px] px-1.5 font-mono text-[11px] font-medium tnum",
        tone.bg,
        tone.text,
        removed && "line-through decoration-1",
        className,
      )}
    >
      {id}
    </span>
  )
}

export function SectionList({
  ids,
  titles = {},
  className,
}: {
  ids: string[] | null | undefined
  titles?: Record<string, string>
  className?: string
}) {
  if (!ids || !ids.length) return <span className="text-muted-foreground">–</span>
  return (
    <span className={cn("inline-flex flex-wrap gap-1", className)}>
      {ids.map((id) => (
        <SectionChip key={id} id={id} title={titles[id]} />
      ))}
    </span>
  )
}
