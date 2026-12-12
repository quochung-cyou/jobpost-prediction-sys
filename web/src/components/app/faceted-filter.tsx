import * as React from "react"
import { Check, PlusCircle, X } from "lucide-react"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
  CommandSeparator,
} from "@/components/ui/command"
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover"
import { Separator } from "@/components/ui/separator"
import { cn } from "@/lib/utils"
import { count as fmtCount } from "@/lib/format"

export interface FacetOption {
  value: string
  label?: React.ReactNode
  text: string
  count?: number | null
  detail?: string
}

export function FacetedFilter({
  facet,
  title,
  options,
  selected,
  onChange,
  multiple = false,
  allLabel,
  footer,
  searchable,
  className,
}: {
  facet: string
  title: string
  options: FacetOption[]
  selected: string[]
  onChange: (values: string[]) => void
  multiple?: boolean
  allLabel?: string
  footer?: React.ReactNode
  searchable?: boolean
  className?: string
}) {
  const [open, setOpen] = React.useState(false)
  const chosen = new Set(selected)
  const shown = options.filter((o) => chosen.has(o.value))
  const search = searchable ?? options.length > 7
  const pick = (value: string) => {
    if (!multiple) {
      onChange(chosen.has(value) ? [] : [value])
      setOpen(false)
      return
    }
    const next = new Set(chosen)
    if (next.has(value)) next.delete(value)
    else next.add(value)
    onChange([...next])
  }
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <Button
          variant="outline"
          size="sm"
          data-facet={facet}
          aria-label={shown.length ? `${title}: ${shown.map((o) => o.text).join(", ")}` : title}
          className={cn("h-8 border-dashed px-2.5 font-normal", shown.length && "border-solid", className)}
        >
          <PlusCircle className="text-muted-foreground" />
          {title}
          {shown.length > 0 && (
            <>
              <Separator orientation="vertical" className="mx-0.5 data-[orientation=vertical]:h-4" />
              {shown.length > 2 ? (
                <Badge variant="secondary" className="rounded-sm px-1 font-normal">
                  {shown.length} selected
                </Badge>
              ) : (
                shown.map((o) => (
                  <Badge key={o.value} variant="secondary" className="rounded-sm px-1 font-normal">
                    {o.text}
                  </Badge>
                ))
              )}
            </>
          )}
        </Button>
      </PopoverTrigger>
      <PopoverContent className="w-72 p-0" align="start" data-facet-menu={facet}>
        <Command>
          {search ? <CommandInput placeholder={title} /> : null}
          <CommandList>
            <CommandEmpty>No match.</CommandEmpty>
            <CommandGroup>
              {!multiple && allLabel ? (
                <CommandItem value={`__all ${allLabel}`} onSelect={() => { onChange([]); setOpen(false) }}>
                  <CheckBox on={!selected.length} round />
                  <span className="truncate">{allLabel}</span>
                </CommandItem>
              ) : null}
              {options.map((o) => {
                const on = chosen.has(o.value)
                return (
                  <CommandItem
                    key={o.value}
                    value={`${o.value} ${o.text} ${o.detail ?? ""}`}
                    onSelect={() => pick(o.value)}
                    data-option={o.value}
                    aria-checked={on}
                  >
                    <CheckBox on={on} round={!multiple} />
                    <span className="flex min-w-0 flex-1 items-center gap-2">
                      {o.label ?? <span className="truncate">{o.text}</span>}
                      {o.detail ? <span className="truncate text-xs text-muted-foreground">{o.detail}</span> : null}
                    </span>
                    {o.count !== undefined && o.count !== null ? (
                      <span data-slot="facet-count" className="ml-auto font-mono text-xs text-muted-foreground tnum">
                        {fmtCount(o.count)}
                      </span>
                    ) : null}
                  </CommandItem>
                )
              })}
            </CommandGroup>
            {footer ? (
              <>
                <CommandSeparator />
                <div className="p-2">{footer}</div>
              </>
            ) : null}
            {selected.length > 0 && (
              <>
                <CommandSeparator />
                <CommandGroup>
                  <CommandItem value="__clear" onSelect={() => { onChange([]); setOpen(false) }} className="justify-center text-center">
                    Clear {title.toLowerCase()}
                  </CommandItem>
                </CommandGroup>
              </>
            )}
          </CommandList>
        </Command>
      </PopoverContent>
    </Popover>
  )
}

function CheckBox({ on, round = false }: { on: boolean; round?: boolean }) {
  return (
    <span
      aria-hidden="true"
      className={cn(
        "flex size-4 shrink-0 items-center justify-center border border-primary/60",
        round ? "rounded-full" : "rounded-[4px]",
        on ? "border-primary bg-primary text-primary-foreground" : "[&_svg]:invisible",
      )}
    >
      <Check className="size-3 text-current" />
    </span>
  )
}

export function ResetFilters({ n, onReset }: { n: number; onReset: () => void }) {
  if (!n) return null
  return (
    <Button variant="ghost" size="sm" className="h-8 px-2 text-muted-foreground" onClick={onReset}>
      Reset {n}
      <X />
    </Button>
  )
}
