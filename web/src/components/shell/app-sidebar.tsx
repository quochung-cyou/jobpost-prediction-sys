import { Activity, Inbox, ScrollText, UserRound } from "lucide-react"
import {
  Sidebar,
  SidebarContent,
  SidebarFooter,
  SidebarGroup,
  SidebarGroupContent,
  SidebarGroupLabel,
  SidebarHeader,
  SidebarMenu,
  SidebarMenuBadge,
  SidebarMenuButton,
  SidebarMenuItem,
  SidebarRail,
} from "@/components/ui/sidebar"
import { useTopics } from "@/hooks/use-store"
import { useRoute } from "@/hooks/use-route"
import { getHealth, getMode } from "@/lib/api"
import { count } from "@/lib/format"
import { account, authMode, roleText } from "@/lib/auth"
import { actorName } from "@/lib/session"
import { filtersToQuery, state } from "@/lib/store"
import { setUi } from "@/lib/ui"
import { StatsLedger } from "./stats-ledger"

export function DocketMark({ className = "size-8" }: { className?: string }) {
  return (
    <span
      aria-hidden="true"
      className={`flex shrink-0 items-center justify-center rounded-md bg-brand text-[15px] leading-none font-semibold text-brand-foreground ${className}`}
    >
      §
    </span>
  )
}

export function AppSidebar() {
  useTopics("stats", "policies", "mode")
  const route = useRoute()
  const needsReview = state.stats?.by_label?.NEEDS_REVIEW
  const qs = filtersToQuery()
  const health = getHealth()?.status as string | undefined
  const items = [
    {
      key: "queue",
      title: "Queue",
      href: `#/queue${qs ? `?${qs}` : ""}`,
      icon: Inbox,
      badge: needsReview === undefined || needsReview === null ? null : count(needsReview),
      badgeTitle: "Labels waiting in NEEDS_REVIEW",
      active: route.name === "queue" || route.name === "case",
    },
    {
      key: "policies",
      title: "Policies",
      href: "#/policies",
      icon: ScrollText,
      badge: state.activeVersion,
      badgeTitle: "The active policy version",
      active: route.name === "policies",
    },
    {
      key: "health",
      title: "Pipeline health",
      href: "#/health",
      icon: Activity,
      badge: health && health !== "ok" ? health : null,
      badgeTitle: "The API's health when it is not ok",
      active: route.name === "health",
    },
  ]
  return (
    <Sidebar collapsible="icon" aria-label="Main">
      <SidebarHeader className="h-14 justify-center border-b border-sidebar-border/70 px-3 group-data-[collapsible=icon]:px-2">
        <a href="#/queue" className="flex items-center gap-2.5 rounded-md outline-none focus-visible:ring-2 focus-visible:ring-sidebar-ring" aria-label="Docket, recruitment fraud review: the queue">
          <DocketMark className="size-7" />
          <span className="grid leading-tight group-data-[collapsible=icon]:hidden">
            <span className="text-[15px] font-semibold tracking-tight">Docket</span>
            <span className="text-[11px] text-sidebar-muted-foreground">Recruitment fraud review</span>
          </span>
        </a>
      </SidebarHeader>
      <SidebarContent>
        <SidebarGroup>
          <SidebarGroupContent>
            <nav aria-label="Screens">
              <SidebarMenu>
                {items.map((it) => (
                  <SidebarMenuItem key={it.key}>
                    <SidebarMenuButton
                      asChild
                      isActive={it.active}
                      tooltip={it.title}
                      className="relative data-[active=true]:font-medium data-[active=true]:before:absolute data-[active=true]:before:inset-y-1.5 data-[active=true]:before:-left-2 data-[active=true]:before:w-[3px] data-[active=true]:before:rounded-full data-[active=true]:before:bg-brand"
                    >
                      <a href={it.href} data-nav={it.key} aria-current={it.active ? "page" : undefined}>
                        <it.icon />
                        <span>{it.title}</span>
                      </a>
                    </SidebarMenuButton>
                    {it.badge ? (
                      <SidebarMenuBadge title={it.badgeTitle} className="font-mono text-[11px] text-sidebar-muted-foreground tnum">
                        {it.badge}
                      </SidebarMenuBadge>
                    ) : null}
                  </SidebarMenuItem>
                ))}
              </SidebarMenu>
            </nav>
          </SidebarGroupContent>
        </SidebarGroup>
        <SidebarGroup className="mt-auto group-data-[collapsible=icon]:hidden">
          <SidebarGroupLabel className="text-[11px] font-medium tracking-wide text-sidebar-muted-foreground uppercase">System · 24 h</SidebarGroupLabel>
          <SidebarGroupContent>
            <StatsLedger />
          </SidebarGroupContent>
        </SidebarGroup>
      </SidebarContent>
      <SidebarFooter className="border-t border-sidebar-border/70">
        <Identity />
      </SidebarFooter>
      <SidebarRail />
    </Sidebar>
  )
}

function Identity() {
  useTopics("actor", "mode")
  const name = actorName()
  if (getMode() === "live") {
    const acct = account()
    const shown = name || "local"
    return (
      <SidebarMenu>
        <SidebarMenuItem>
          <SidebarMenuButton size="lg" tooltip={`Signed in as ${shown}`} data-slot="identity" className="pointer-events-none" aria-disabled="true">
            <UserRound />
            <span className="grid min-w-0 leading-tight">
              <span className="truncate text-xs text-sidebar-muted-foreground">{authMode() === "off" ? "Auth off, acting as" : "Signed in as"}</span>
              <span className="truncate font-medium">{shown}</span>
            </span>
            {acct ? <span className="ml-auto truncate text-[11px] text-sidebar-muted-foreground">{roleText(acct.roles)}</span> : null}
          </SidebarMenuButton>
        </SidebarMenuItem>
      </SidebarMenu>
    )
  }
  const shown = name || "offline"
  return (
    <SidebarMenu>
      <SidebarMenuItem>
        <SidebarMenuButton
          size="lg"
          tooltip={`Acting as ${shown}`}
          data-action="act-as"
          onClick={() => setUi({ actas: true })}
          title="Choose the name the sample data records for your reviews"
        >
          <UserRound />
          <span className="grid min-w-0 leading-tight">
            <span className="truncate text-xs text-sidebar-muted-foreground">Acting as</span>
            <span className="truncate font-medium">{shown}</span>
          </span>
          <span className="ml-auto text-[11px] text-sidebar-muted-foreground">Change</span>
        </SidebarMenuButton>
      </SidebarMenuItem>
    </SidebarMenu>
  )
}
