import * as React from "react"
import { Activity, FileSearch, Inbox, Keyboard, ListFilter, LogOut, Monitor, Moon, ScrollText, Search, Sun, UserRound } from "lucide-react"
import {
  CommandDialog,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
  CommandSeparator,
  CommandShortcut,
} from "@/components/ui/command"
import { useTopics } from "@/hooks/use-store"
import { useTheme } from "@/hooks/use-theme"
import { getMode } from "@/lib/api"
import { authMode, signOut } from "@/lib/auth"
import { caseHref, navigate } from "@/lib/router"
import { clearedFilters, state, type Filters } from "@/lib/store"
import { setUi, ui } from "@/lib/ui"
import { setFilter } from "@/screens/queue/actions"

export function CommandPalette() {
  useTopics("ui", "policies")
  const { setTheme } = useTheme()
  const [text, setText] = React.useState("")
  React.useEffect(() => {
    if (!ui.palette) setText("")
  }, [ui.palette])

  const close = () => setUi({ palette: false })
  const run = (fn: () => void) => () => {
    close()
    setTimeout(fn, 0)
  }
  const view = (patch: Partial<Filters>) => run(() => setFilter({ ...clearedFilters(), ...patch }))
  const q = text.trim()
  return (
    <CommandDialog open={ui.palette} onOpenChange={(open) => setUi({ palette: open })} title="Search or jump to" description="Screens, queue views, cases and actions">
      <CommandInput placeholder="Search postings, open a case, jump to a screen…" value={text} onValueChange={setText} />
      <CommandList>
        <CommandEmpty>Nothing matches.</CommandEmpty>
        {q ? (
          <CommandGroup heading="Postings">
            <CommandItem value={`search ${q}`} onSelect={run(() => setFilter({ ...clearedFilters(), q }))}>
              <Search />
              Search postings for “{q}”
            </CommandItem>
            <CommandItem value={`open case ${q}`} onSelect={run(() => navigate(caseHref(q)))}>
              <FileSearch />
              Open case #{q}
            </CommandItem>
          </CommandGroup>
        ) : null}
        <CommandGroup heading="Go to">
          <CommandItem value="go queue" onSelect={run(() => navigate("#/queue"))}>
            <Inbox />
            Queue
          </CommandItem>
          <CommandItem value="go policies" onSelect={run(() => navigate("#/policies"))}>
            <ScrollText />
            Policies
          </CommandItem>
          <CommandItem value="go pipeline health stats" onSelect={run(() => navigate("#/health"))}>
            <Activity />
            Pipeline health
          </CommandItem>
          {(state.policies || []).map((p) => (
            <CommandItem key={p.version} value={`policy ${p.version} ${p.status}`} onSelect={run(() => navigate(`#/policies/${encodeURIComponent(p.version)}`))}>
              <ScrollText />
              Policy {p.version}
              <span className="text-muted-foreground">{p.status}</span>
            </CommandItem>
          ))}
        </CommandGroup>
        <CommandSeparator />
        <CommandGroup heading="Queue views">
          <CommandItem value="view needs review" onSelect={view({ label: "NEEDS_REVIEW" })}>
            <ListFilter />
            Needs review
          </CommandItem>
          <CommandItem value="view violating" onSelect={view({ label: "VIOLATING" })}>
            <ListFilter />
            Violating
          </CommandItem>
          <CommandItem value="view allowed" onSelect={view({ label: "ALLOWED" })}>
            <ListFilter />
            Allowed
          </CommandItem>
          <CommandItem value="view lowest confidence first" onSelect={view({ sort: "confidence_asc" })}>
            <ListFilter />
            Lowest confidence first
          </CommandItem>
          <CommandItem value="view highest tier-0 risk first" onSelect={view({ sort: "risk_desc" })}>
            <ListFilter />
            Highest tier-0 risk first
          </CommandItem>
        </CommandGroup>
        <CommandSeparator />
        <CommandGroup heading="Actions">
          {getMode() === "mock" ? (
            <CommandItem value="act as another name" onSelect={run(() => setUi({ actas: true }))}>
              <UserRound />
              Act as another name…
            </CommandItem>
          ) : null}
          {authMode() === "oidc" ? (
            <CommandItem value="sign out" onSelect={run(() => void signOut())}>
              <LogOut />
              Sign out
            </CommandItem>
          ) : null}
          <CommandItem value="keyboard shortcuts help" onSelect={run(() => setUi({ shortcuts: true }))}>
            <Keyboard />
            Keyboard shortcuts
            <CommandShortcut>?</CommandShortcut>
          </CommandItem>
        </CommandGroup>
        <CommandSeparator />
        <CommandGroup heading="Theme">
          <CommandItem value="theme light" onSelect={run(() => setTheme("light"))}>
            <Sun />
            Light
          </CommandItem>
          <CommandItem value="theme dark" onSelect={run(() => setTheme("dark"))}>
            <Moon />
            Dark
          </CommandItem>
          <CommandItem value="theme system" onSelect={run(() => setTheme("system"))}>
            <Monitor />
            Follow the system
          </CommandItem>
        </CommandGroup>
      </CommandList>
    </CommandDialog>
  )
}
