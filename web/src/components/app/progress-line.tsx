import { Progress } from "@/components/ui/progress"
import { count } from "@/lib/format"
import { cn } from "@/lib/utils"

export function ProgressLine({ done, total, text }: { done: number; total: number; text?: string }) {
  const pct = total ? Math.min(1, (done || 0) / total) : 1
  return (
    <div className="flex items-center gap-3">
      <Progress
        value={pct * 100}
        className="h-1.5 flex-1"
        aria-label="Progress"
        aria-valuemin={0}
        aria-valuemax={total || 0}
        aria-valuenow={done || 0}
      />
      <span data-slot="progress-text" className="font-mono text-xs text-muted-foreground tnum">
        {text ?? `${count(done)} / ${count(total)}`}
      </span>
    </div>
  )
}

const STATUS_TONE: Record<string, string> = {
  running: "text-info",
  paused: "text-warn",
  done: "text-ok",
  aborted: "text-muted-foreground",
  cancelled: "text-muted-foreground",
  superseded: "text-muted-foreground",
  failed: "text-danger",
}

export function StatusWord({ status, className }: { status: string; className?: string }) {
  return (
    <span data-slot="job-status" className={cn("text-xs font-medium", STATUS_TONE[status], className)}>
      {status}
    </span>
  )
}
