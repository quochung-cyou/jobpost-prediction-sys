import { CircleAlert, CircleCheck, CircleHelp } from "lucide-react"
import { Spinner } from "@/components/ui/spinner"
import { clock, plural } from "@/lib/format"
import { cn } from "@/lib/utils"

export type Check =
  | { state: "ok"; sections: number; hash: string | null }
  | { state: "pending" }
  | { state: "bad"; count: number }
  | { state: "unknown"; reason: string }

export type Save =
  | { state: "clean"; at: string | null }
  | { state: "dirty" }
  | { state: "saving" }
  | { state: "saved"; at: string }
  | { state: "error"; message: string }

export function CheckStatus({ check }: { check: Check }) {
  const base = "inline-flex items-center gap-1.5 text-xs font-medium"
  if (check.state === "pending") {
    return (
      <span data-slot="check-status" data-state="pending" className={cn(base, "text-muted-foreground")}>
        <Spinner className="size-3.5" /> Checking…
      </span>
    )
  }
  if (check.state === "ok") {
    return (
      <span data-slot="check-status" data-state="ok" className={cn(base, "text-ok")} title={check.hash ? `content hash ${check.hash}` : undefined}>
        <CircleCheck aria-hidden="true" className="size-3.5" /> Valid · {plural(check.sections, "section")}
      </span>
    )
  }
  if (check.state === "bad") {
    return (
      <span data-slot="check-status" data-state="bad" className={cn(base, "text-danger")}>
        <CircleAlert aria-hidden="true" className="size-3.5" /> {plural(check.count, "problem")}
      </span>
    )
  }
  return (
    <span data-slot="check-status" data-state="unknown" className={cn(base, "text-warn")} title={check.reason}>
      <CircleHelp aria-hidden="true" className="size-3.5" /> Not checked
    </span>
  )
}

export function SaveStatus({ save }: { save: Save }) {
  const text =
    save.state === "clean"
      ? save.at
        ? `Last saved ${clock(save.at)}`
        : "No changes"
      : save.state === "dirty"
        ? "Unsaved changes"
        : save.state === "saving"
          ? "Saving…"
          : save.state === "saved"
            ? `Saved ${clock(save.at)}`
            : save.message
  return (
    <span
      data-slot="save-status"
      data-state={save.state}
      role="status"
      className={cn("text-xs", save.state === "error" ? "font-medium text-danger" : save.state === "dirty" ? "text-foreground" : "text-muted-foreground")}
    >
      {text}
    </span>
  )
}

