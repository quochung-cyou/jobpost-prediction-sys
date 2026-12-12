import { LogOut } from "lucide-react"
import { Button } from "@/components/ui/button"
import { Separator } from "@/components/ui/separator"
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip"
import { useTopics } from "@/hooks/use-store"
import { account, authMode, roleText, signOut } from "@/lib/auth"

function initials(name: string): string {
  const parts = name.split(/[\s._-]+/).filter(Boolean)
  return (parts.length > 1 ? parts[0][0] + parts[1][0] : name.slice(0, 2)).toUpperCase()
}

export function AccountMenu() {
  useTopics("actor", "mode")
  const acct = account()
  if (!acct) return null
  const off = authMode() === "off"
  const roles = off ? "Auth off · local demo" : roleText(acct.roles)
  return (
    <div data-slot="account" data-user={acct.name} data-roles={acct.roles.join(" ")} className="flex items-center gap-1">
      <Separator orientation="vertical" className="mr-1 data-[orientation=vertical]:h-5" />
      <div className="flex items-center gap-2 pl-1" title={[acct.fullName, acct.email].filter(Boolean).join(" · ") || undefined}>
        <span aria-hidden="true" className="flex size-7 shrink-0 items-center justify-center rounded-full bg-brand text-[11px] font-semibold text-brand-foreground">
          {initials(acct.fullName || acct.name)}
        </span>
        <span className="hidden min-w-0 leading-tight sm:grid">
          <span className="sr-only">Signed in as </span>
          <span data-slot="account-name" className="max-w-36 truncate text-sm font-medium">
            {acct.name}
          </span>
          <span data-slot="account-roles" className="max-w-36 truncate text-[11px] text-muted-foreground">
            {roles}
          </span>
        </span>
      </div>
      {off ? null : (
        <Tooltip>
          <TooltipTrigger asChild>
            <Button variant="ghost" size="icon" className="size-8" aria-label="Sign out" data-action="sign-out" onClick={() => void signOut()}>
              <LogOut />
            </Button>
          </TooltipTrigger>
          <TooltipContent>Sign out of Docket and Keycloak</TooltipContent>
        </Tooltip>
      )}
    </div>
  )
}
