import { cn } from "@/lib/utils"
import { LABEL_TEXT } from "@/lib/format"

const STYLE: Record<string, string> = {
  VIOLATING: "border-transparent bg-violating-solid text-violating-solid-fg",
  ALLOWED: "border-allowed/30 bg-allowed-soft text-allowed",
  NEEDS_REVIEW: "border-dashed border-review bg-review-soft text-review",
}

export function VerdictBadge({
  label,
  text,
  size = "default",
  className,
  title,
}: {
  label: string | null | undefined
  text?: string
  size?: "sm" | "default" | "lg"
  className?: string
  title?: string
}) {
  const l = label || ""
  return (
    <span
      data-slot="verdict"
      data-label={l}
      title={title ?? (LABEL_TEXT[l] || l)}
      className={cn(
        "inline-flex w-fit shrink-0 items-center justify-center rounded-[5px] border font-medium whitespace-nowrap",
        size === "sm" && "h-[18px] px-1.5 text-[11px]",
        size === "default" && "h-5 px-1.5 text-xs",
        size === "lg" && "h-7 px-2.5 text-sm",
        STYLE[l] ?? "border-border bg-muted text-muted-foreground",
        className,
      )}
    >
      {text || LABEL_TEXT[l] || l || "–"}
    </span>
  )
}

const STATUS_STYLE: Record<string, string> = {
  published: "border-transparent bg-primary text-primary-foreground",
  draft: "border-dashed border-foreground/40 text-foreground",
  archived: "border-transparent bg-archived-soft text-archived",
}

export function StatusBadge({ status, className }: { status: string; className?: string }) {
  return (
    <span
      data-slot="status"
      data-status={status}
      className={cn(
        "inline-flex h-5 w-fit items-center rounded-[5px] border px-1.5 text-xs font-medium whitespace-nowrap",
        STATUS_STYLE[status] ?? "border-border text-muted-foreground",
        className,
      )}
    >
      {status}
    </span>
  )
}
