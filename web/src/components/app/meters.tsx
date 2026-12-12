import { cn } from "@/lib/utils"
import { decider, fixed } from "@/lib/format"

export function Meter({ value, emphasis = false, label, tone = "default" }: { value: number | null | undefined; emphasis?: boolean; label: string; tone?: "default" | "warn" | "danger" }) {
  const v = value === null || value === undefined ? null : Math.max(0, Math.min(1, value))
  return (
    <span data-slot="meter" data-emphasis={emphasis || undefined} title={label} className="inline-flex items-center justify-end gap-1.5">
      <span className={cn("font-mono text-xs tnum", emphasis ? "font-semibold text-foreground" : "text-muted-foreground")}>{fixed(value)}</span>
      <span aria-hidden="true" className="relative h-1 w-7 overflow-hidden rounded-full bg-muted">
        {v === null ? null : (
          <span
            className={cn(
              "absolute inset-y-0 left-0 rounded-full",
              tone === "danger" ? "bg-danger" : tone === "warn" ? "bg-review" : "bg-foreground/45",
            )}
            style={{ width: `${v * 100}%` }}
          />
        )}
      </span>
    </span>
  )
}

export function ConfidenceMeter({ value }: { value: number | null | undefined }) {
  const low = value !== null && value !== undefined && value < 0.7
  return <Meter value={value} emphasis={low} tone={low ? "warn" : "default"} label={`Confidence ${fixed(value)}${low ? " (below 0.70)" : ""}`} />
}

export function RiskMeter({ value }: { value: number | null | undefined }) {
  const high = value !== null && value !== undefined && value >= 0.7
  return <Meter value={value} emphasis={high} tone={high ? "danger" : "default"} label={`Tier-0 risk ${fixed(value)}${high ? " (0.70 and up)" : ""}`} />
}

export function DeciderBadge({ decidedBy, modelClassName }: { decidedBy: string | null | undefined; modelClassName?: string }) {
  const d = decider(decidedBy)
  return (
    <span data-slot="decider" title={d.raw} className="flex min-w-0 items-baseline gap-1.5 overflow-hidden">
      <span className="shrink-0 font-mono text-xs font-semibold">{d.tier}</span>
      {d.model ? <span className={cn("min-w-0 truncate text-xs text-muted-foreground", modelClassName)}>{d.model}</span> : null}
    </span>
  )
}
