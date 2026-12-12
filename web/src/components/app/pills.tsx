import { TriangleAlert } from "lucide-react"
import { cn } from "@/lib/utils"

const TONE = {
  neutral: "border-border bg-background text-foreground",
  muted: "border-transparent bg-muted text-muted-foreground",
  info: "border-info/25 bg-info-soft text-info",
  warn: "border-warn/25 bg-warn-soft text-warn",
  danger: "border-danger/25 bg-danger-soft text-danger",
  ok: "border-ok/25 bg-ok-soft text-ok",
  strong: "border-transparent bg-primary text-primary-foreground",
} as const

export type PillTone = keyof typeof TONE

export function Pill({
  tone = "neutral",
  title,
  className,
  children,
  ...rest
}: {
  tone?: PillTone
  title?: string
  className?: string
  children: React.ReactNode
} & Omit<React.ComponentProps<"span">, "title">) {
  return (
    <span
      data-slot="pill"
      title={title}
      className={cn(
        "inline-flex h-5 shrink-0 items-center gap-1 rounded-full border px-2 text-[11px] leading-none font-medium whitespace-nowrap",
        TONE[tone],
        className,
      )}
      {...rest}
    >
      {children}
    </span>
  )
}

export function InjectionPill({ className }: { className?: string }) {
  return (
    <Pill
      tone="danger"
      data-marker="injection"
      className={className}
      title="Possible prompt injection: the posting contains text aimed at the labeling system. Open the case to see the flagged passages."
    >
      <TriangleAlert aria-hidden="true" className="size-3" />
      Injection
      <span className="sr-only">: possible prompt injection in this posting.</span>
    </Pill>
  )
}
