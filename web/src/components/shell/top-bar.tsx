import { Fragment } from "react"
import { Check, Keyboard, Monitor, Moon, Search, Sun } from "lucide-react"
import {
  Breadcrumb,
  BreadcrumbItem,
  BreadcrumbLink,
  BreadcrumbList,
  BreadcrumbPage,
  BreadcrumbSeparator,
} from "@/components/ui/breadcrumb"
import { Button } from "@/components/ui/button"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { Kbd } from "@/components/ui/kbd"
import { Separator } from "@/components/ui/separator"
import { SidebarTrigger } from "@/components/ui/sidebar"
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip"
import { useRoute } from "@/hooks/use-route"
import { useTopics } from "@/hooks/use-store"
import { useTheme, type ThemeChoice } from "@/hooks/use-theme"
import { getHealth, getMode, getSample, sampleNote } from "@/lib/api"
import type { Route } from "@/lib/router"
import { filtersToQuery } from "@/lib/store"
import { setUi } from "@/lib/ui"
import { cn } from "@/lib/utils"
import { AccountMenu } from "./account-menu"

const TAB_NAMES: Record<string, string> = { text: "Rendered", dryrun: "Dry run", relabel: "Re-label" }

function crumbs(route: Route): { text: string; href?: string }[] {
  const qs = filtersToQuery()
  const queue = { text: "Queue", href: `#/queue${qs ? `?${qs}` : ""}` }
  switch (route.name) {
    case "queue":
      return [{ text: "Queue" }]
    case "case":
      return [queue, { text: `Case #${route.jobId}` }]
    case "policies": {
      const out: { text: string; href?: string }[] = [{ text: "Policies", href: "#/policies" }]
      if (route.version) out.push({ text: route.version, href: `#/policies/${encodeURIComponent(route.version)}` })
      if (route.tab) out.push({ text: TAB_NAMES[route.tab] ?? route.tab[0].toUpperCase() + route.tab.slice(1) })
      if (out.length === 1) delete out[0].href
      else delete out[out.length - 1].href
      return out
    }
    case "health":
      return [{ text: "Pipeline health" }]
  }
}

const IS_MAC = typeof navigator !== "undefined" && /Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent)

export function TopBar() {
  useTopics("mode", "queue")
  const route = useRoute()
  const trail = crumbs(route)
  return (
    <header className="sticky top-0 z-20 flex h-14 shrink-0 items-center gap-2 border-b bg-background/95 px-3 backdrop-blur supports-[backdrop-filter]:bg-background/80 md:px-4">
      <SidebarTrigger className="-ml-1" aria-label="Toggle the sidebar" />
      <Separator orientation="vertical" className="mr-1 data-[orientation=vertical]:h-4" />
      <Breadcrumb className="min-w-0 flex-1">
        <BreadcrumbList className="flex-nowrap">
          {trail.map((c, i) => (
            <Fragment key={`${c.text}-${i}`}>
              {i > 0 ? <BreadcrumbSeparator /> : null}
              <BreadcrumbItem className="min-w-0">
                {c.href ? (
                  <BreadcrumbLink href={c.href} className="truncate">
                    {c.text}
                  </BreadcrumbLink>
                ) : (
                  <BreadcrumbPage className="truncate font-medium">{c.text}</BreadcrumbPage>
                )}
              </BreadcrumbItem>
            </Fragment>
          ))}
        </BreadcrumbList>
      </Breadcrumb>
      <Button
        variant="outline"
        size="sm"
        onClick={() => setUi({ palette: true })}
        aria-keyshortcuts="Control+K Meta+K"
        className="hidden h-8 w-56 justify-start gap-2 px-2.5 font-normal text-muted-foreground shadow-none md:flex lg:w-64"
      >
        <Search />
        <span className="flex-1 text-left">Search or jump to…</span>
        <Kbd>{IS_MAC ? "⌘K" : "Ctrl K"}</Kbd>
      </Button>
      <Button variant="ghost" size="icon" className="size-8 md:hidden" aria-label="Search or jump to (Ctrl+K)" onClick={() => setUi({ palette: true })}>
        <Search />
      </Button>
      <ModeBadge />
      <ThemeToggle />
      <Tooltip>
        <TooltipTrigger asChild>
          <Button variant="ghost" size="icon" className="size-8" aria-label="Keyboard shortcuts" aria-keyshortcuts="?" onClick={() => setUi({ shortcuts: true })}>
            <Keyboard />
          </Button>
        </TooltipTrigger>
        <TooltipContent>
          Keyboard shortcuts <Kbd>?</Kbd>
        </TooltipContent>
      </Tooltip>
      <AccountMenu />
    </header>
  )
}

function ModeBadge() {
  const mode = getMode()
  const h = getHealth()
  if (!mode) return null
  const live = mode === "live"
  const degraded = live && h?.status && h.status !== "ok"
  const recorded = getSample()?.kind === "recorded"
  const title = live
    ? `Connected: API ${h?.status ?? "?"}${h?.reason ? ` (${String(h.reason).replace(/_/g, " ")})` : ""}`
    : `No API answered /healthz, so this session runs on the bundled data. ${sampleNote()} Changes last until reload; nothing is labeled offline.`
  return (
    <span
      data-slot="mode-badge"
      data-mode={mode}
      title={title}
      className={cn(
        "hidden h-6 items-center gap-1.5 rounded-full border px-2.5 text-xs whitespace-nowrap sm:inline-flex",
        live ? "text-muted-foreground" : "border-dashed text-foreground",
        degraded && "border-warn/40 bg-warn-soft text-warn",
      )}
    >
      <span aria-hidden="true" className={cn("size-1.5 rounded-full", live ? (degraded ? "bg-warn" : "bg-ok") : "bg-muted-foreground")} />
      {live ? (degraded ? `API ${h.status}` : "Live API") : recorded ? "Recorded data" : "Sample data"}
    </span>
  )
}

const THEMES: { value: ThemeChoice; text: string; icon: typeof Sun }[] = [
  { value: "light", text: "Light", icon: Sun },
  { value: "dark", text: "Dark", icon: Moon },
  { value: "system", text: "System", icon: Monitor },
]

export function ThemeToggle() {
  const { theme, resolved, setTheme } = useTheme()
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button variant="ghost" size="icon" className="size-8" aria-label={`Theme: ${theme}`}>
          {resolved === "dark" ? <Moon /> : <Sun />}
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end" className="w-36">
        <DropdownMenuLabel className="text-xs text-muted-foreground">Theme</DropdownMenuLabel>
        <DropdownMenuSeparator />
        {THEMES.map((t) => (
          <DropdownMenuItem key={t.value} onSelect={() => setTheme(t.value)}>
            <t.icon />
            {t.text}
            {theme === t.value ? <Check className="ml-auto" /> : null}
          </DropdownMenuItem>
        ))}
      </DropdownMenuContent>
    </DropdownMenu>
  )
}
