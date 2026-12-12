import { Kbd } from "@/components/ui/kbd"
import { cn } from "@/lib/utils"

export function Keys({ keys, className }: { keys: string[]; className?: string }) {
  const chord = keys[0] === "Ctrl" || keys[0] === "⌘"
  return (
    <span className={cn("inline-flex items-center gap-0.5", className)}>
      {keys.map((k, i) => (
        <span key={`${k}-${i}`} className="inline-flex items-center gap-0.5">
          {i > 0 && chord ? <span className="text-muted-foreground">+</span> : null}
          <Kbd>{k}</Kbd>
        </span>
      ))}
    </span>
  )
}

export function KbdHint({ keys, label, className }: { keys: string[]; label: string; className?: string }) {
  return (
    <span className={cn("inline-flex items-center gap-1.5 text-xs text-muted-foreground", className)}>
      <Keys keys={keys} />
      <span>{label}</span>
    </span>
  )
}
