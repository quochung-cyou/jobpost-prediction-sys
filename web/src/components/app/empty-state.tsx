import type { LucideIcon } from "lucide-react"
import { Empty, EmptyContent, EmptyDescription, EmptyHeader, EmptyMedia, EmptyTitle } from "@/components/ui/empty"
import { cn } from "@/lib/utils"

export function EmptyState({
  icon: Icon,
  title,
  description,
  action,
  tone = "default",
  className,
}: {
  icon?: LucideIcon
  title: React.ReactNode
  description?: React.ReactNode
  action?: React.ReactNode
  tone?: "default" | "error"
  className?: string
}) {
  return (
    <Empty data-slot="empty-state" data-tone={tone} role={tone === "error" ? "alert" : undefined} className={cn("gap-4 p-8 md:p-10", className)}>
      <EmptyHeader>
        {Icon ? (
          <EmptyMedia variant="icon" className={cn(tone === "error" && "bg-danger-soft text-danger")}>
            <Icon />
          </EmptyMedia>
        ) : null}
        <EmptyTitle className="text-base">{title}</EmptyTitle>
        {description ? <EmptyDescription>{description}</EmptyDescription> : null}
      </EmptyHeader>
      {action ? <EmptyContent>{action}</EmptyContent> : null}
    </Empty>
  )
}
