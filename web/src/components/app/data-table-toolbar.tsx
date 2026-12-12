import * as React from "react"
import { Search } from "lucide-react"
import { Input } from "@/components/ui/input"
import { Kbd } from "@/components/ui/kbd"
import { cn } from "@/lib/utils"

export function DataTableToolbar({ className, children, end }: { className?: string; children: React.ReactNode; end?: React.ReactNode }) {
  return (
    <div data-slot="table-toolbar" className={cn("flex flex-wrap items-center justify-between gap-2", className)}>
      <div className="flex min-w-0 flex-1 flex-wrap items-center gap-2">{children}</div>
      {end ? <div className="flex flex-wrap items-center gap-2">{end}</div> : null}
    </div>
  )
}

export const TableSearch = React.forwardRef<
  HTMLInputElement,
  { value: string; onValueChange: (v: string) => void; placeholder: string; label: string; className?: string; id?: string }
>(function TableSearch({ value, onValueChange, placeholder, label, className, id }, ref) {
  const [text, setText] = React.useState(value)
  const timer = React.useRef<ReturnType<typeof setTimeout> | undefined>(undefined)
  React.useEffect(() => setText(value), [value])
  React.useEffect(() => () => clearTimeout(timer.current), [])
  return (
    <div className={cn("relative w-full sm:w-72", className)}>
      <Search aria-hidden="true" className="pointer-events-none absolute top-1/2 left-2.5 size-4 -translate-y-1/2 text-muted-foreground" />
      <Input
        ref={ref}
        id={id}
        type="search"
        value={text}
        placeholder={placeholder}
        aria-label={label}
        aria-keyshortcuts="/"
        autoComplete="off"
        spellCheck={false}
        className="h-8 pr-8 pl-8 [&::-webkit-search-cancel-button]:hidden"
        onChange={(e) => {
          const v = e.target.value
          setText(v)
          clearTimeout(timer.current)
          timer.current = setTimeout(() => onValueChange(v.trim()), 250)
        }}
        onKeyDown={(e) => {
          if (e.key === "Escape") {
            e.currentTarget.blur()
            e.stopPropagation()
          }
          if (e.key === "Enter") e.currentTarget.blur()
        }}
      />
      <Kbd aria-hidden="true" className="absolute top-1/2 right-2 -translate-y-1/2">
        /
      </Kbd>
    </div>
  )
})
