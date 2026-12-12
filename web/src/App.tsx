import * as React from "react"
import { CircleAlert } from "lucide-react"
import { SidebarInset, SidebarProvider } from "@/components/ui/sidebar"
import { Toaster } from "@/components/ui/sonner"
import { TooltipProvider } from "@/components/ui/tooltip"
import { EmptyState } from "@/components/app/empty-state"
import { Spinner } from "@/components/ui/spinner"
import { AppSidebar } from "@/components/shell/app-sidebar"
import { TopBar } from "@/components/shell/top-bar"
import { CommandPalette } from "@/components/shell/command-palette"
import { ShortcutsDialog } from "@/components/shell/shortcuts-dialog"
import { ActAsDialog } from "@/components/shell/identity-dialogs"
import { PublishGate } from "@/components/shell/publish-gate"
import { ThemeProvider } from "@/hooks/use-theme"
import { useRoute } from "@/hooks/use-route"
import { useTopics } from "@/hooks/use-store"
import { describeError } from "@/lib/api"
import { mayWritePolicies } from "@/lib/auth"
import { isTyping, overlayOpen } from "@/lib/dom"
import { onRoute, navigate, setRouteGuard, startRouter, type Route } from "@/lib/router"
import { boot } from "@/lib/session"
import { startStats } from "@/lib/stats"
import { emit, filtersFromQuery, state } from "@/lib/store"
import { latestUndo } from "@/lib/toast"
import { currentScreenKeys, mayLeave, setUi, ui } from "@/lib/ui"
import { QueueScreen, focusSearchOnMount } from "@/screens/queue/queue-screen"
import { applyRouteFilters, queueHash } from "@/screens/queue/actions"
import { PlaceholderScreen } from "@/screens/placeholder"
const CaseScreen = React.lazy(() => import("@/screens/case/case-screen"))
import { HealthScreen } from "@/screens/health/health-screen"

function titleOf(route: Route): string {
  switch (route.name) {
    case "queue":
      return "Queue · Docket"
    case "case":
      return `Case #${route.jobId} · Docket`
    case "policies":
      return `Policy ${route.version || state.activeVersion || ""} · Docket`
    case "health":
      return "Pipeline health · Docket"
  }
}

let routingStarted = false

function startRouting(): void {
  if (routingStarted) return
  routingStarted = true
  setRouteGuard((route, prev) => {
    const leavingEditor = prev?.name === "policies" && !(route.name === "policies" && route.version === prev.version && route.tab === prev.tab)
    return !leavingEditor || mayLeave(location.hash)
  })
  onRoute((route) => {
    if (route.name === "queue") applyRouteFilters(filtersFromQuery(route.query))
    document.title = titleOf(route)
    emit("route", route)
  })
  if (!location.hash) history.replaceState(null, "", "#/queue")
  startRouter()
}

function onKey(e: KeyboardEvent): void {
  if ((e.ctrlKey || e.metaKey) && !e.altKey && e.key.toLowerCase() === "k") {
    e.preventDefault()
    setUi({ palette: !ui.palette })
    return
  }
  if (e.defaultPrevented || e.ctrlKey || e.metaKey || e.altKey) return
  if (overlayOpen()) return
  if (isTyping(e)) return
  const { key } = e
  const target = e.target instanceof Element ? e.target : null
  if ((key === "Enter" || key === " ") && target?.closest("a, button, summary, [role=button], [role=tab], [role=option], [role=menuitem], [role=checkbox], [role=radio], [role=switch]")) return
  if (key === "?") {
    e.preventDefault()
    setUi({ shortcuts: true })
    return
  }
  if (key === "u") {
    const t = latestUndo()
    if (t) {
      e.preventDefault()
      t.undo?.()
    }
    return
  }
  const keys = currentScreenKeys()
  if (key === "/" && !keys["/"]) {
    e.preventDefault()
    focusSearchOnMount.pending = true
    navigate(queueHash())
    return
  }
  const fn = keys[key]
  if (fn) {
    e.preventDefault()
    fn()
  }
}

const PoliciesScreen = React.lazy(() => import("@/screens/policies/policies-screen"))

function Screen({ route }: { route: Route }) {
  useTopics("actor")
  if (route.name === "policies" && route.tab === "publish" && !mayWritePolicies()) return <PublishGate route={route} />
  if (route.name === "queue") return <QueueScreen />
  if (route.name === "health") return <HealthScreen />
  if (route.name === "case")
    return (
      <React.Suspense fallback={<div data-screen="case" aria-busy="true" className="flex-1" />}>
        <CaseScreen jobId={route.jobId} review={route.params.get("review")} />
      </React.Suspense>
    )
  if (route.name === "policies") {
    return (
      <React.Suspense
        fallback={
          <div role="status" aria-busy="true" className="flex flex-1 items-center justify-center gap-2 p-10 text-sm text-muted-foreground">
            <Spinner /> Opening the policies…
          </div>
        }
      >
        <PoliciesScreen />
      </React.Suspense>
    )
  }
  return <PlaceholderScreen route={route} />
}

function Shell() {
  const route = useRoute()
  const mainRef = React.useRef<HTMLElement>(null)
  React.useEffect(() => {
    if (route.name !== "queue") mainRef.current?.focus({ preventScroll: true })
  }, [route])
  React.useEffect(() => {
    document.addEventListener("keydown", onKey)
    startStats()
    return () => document.removeEventListener("keydown", onKey)
  }, [])
  return (
    <SidebarProvider>
      <a
        href="#main"
        onClick={(e) => {
          e.preventDefault()
          mainRef.current?.focus()
        }}
        className="sr-only z-50 rounded-md bg-background px-3 py-2 focus:not-sr-only focus:fixed focus:top-2 focus:left-2 focus:ring-2 focus:ring-ring"
      >
        Skip to content
      </a>
      <AppSidebar />
      <SidebarInset className="min-w-0">
        <TopBar />
        <main id="main" ref={mainRef} tabIndex={-1} className="flex min-w-0 flex-1 flex-col outline-none">
          <Screen key={route.name === "case" ? `case-${route.jobId}` : route.name} route={route} />
        </main>
      </SidebarInset>
      <CommandPalette />
      <ShortcutsDialog />
      <ActAsDialog />
    </SidebarProvider>
  )
}

export default function App() {
  const [phase, setPhase] = React.useState<"booting" | "ready" | "failed">("booting")
  const [error, setError] = React.useState<unknown>(null)
  React.useEffect(() => {
    boot().then(
      () => {
        startRouting()
        setPhase("ready")
      },
      (e) => {
        setError(e)
        setPhase("failed")
      },
    )
  }, [])
  return (
    <ThemeProvider>
      <TooltipProvider delayDuration={300}>
        {phase === "ready" ? (
          <Shell />
        ) : phase === "failed" ? (
          <div className="flex min-h-svh items-center justify-center p-6">
            <EmptyState icon={CircleAlert} tone="error" title="The app did not start" description={describeError(error)} />
          </div>
        ) : (
          <div role="status" className="flex min-h-svh items-center justify-center gap-2 text-sm text-muted-foreground">
            <Spinner /> Opening the docket…
          </div>
        )}
        <Toaster position="bottom-right" closeButton visibleToasts={4} />
      </TooltipProvider>
    </ThemeProvider>
  )
}
