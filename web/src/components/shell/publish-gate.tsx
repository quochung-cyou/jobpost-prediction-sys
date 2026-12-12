import * as React from "react"
import { LockKeyhole } from "lucide-react"
import { Button } from "@/components/ui/button"
import { EmptyState } from "@/components/app/empty-state"
import { Page } from "@/components/app/page-header"
import type { Route } from "@/lib/router"
import { account, roleText } from "@/lib/auth"
import { cn } from "@/lib/utils"

function SignedInAs() {
  const acct = account()
  return (
    <>
      Signed in as <b className="font-medium">{acct?.name ?? "?"}</b> ({roleText(acct?.roles ?? [])}).
    </>
  )
}

export function PublishGate({ route }: { route: Route }) {
  const version = route.name === "policies" ? route.version : null
  const back = version ? `#/policies/${encodeURIComponent(version)}` : "#/policies"
  return (
    <Page data-screen="policies" data-gate="publish">
      <div className="rounded-lg border border-dashed">
        <EmptyState
          icon={LockKeyhole}
          title="Publishing needs the policy admin role"
          description={
            <>
              <SignedInAs /> You can read {version ?? "the policy"}, its diff and its dry runs; a policy admin publishes it.
            </>
          }
          action={
            <Button variant="outline" size="sm" asChild>
              <a href={back}>Back to {version ?? "the policies"}</a>
            </Button>
          }
        />
      </div>
    </Page>
  )
}

export function PolicyAdminNote({ children, who = true, className }: { children: React.ReactNode; who?: boolean; className?: string }) {
  return (
    <p data-slot="policy-admin-note" className={cn("flex items-start gap-2 text-xs text-muted-foreground", className)}>
      <LockKeyhole aria-hidden="true" className="mt-px size-3.5 shrink-0" />
      <span>
        {who ? (
          <>
            <SignedInAs />{" "}
          </>
        ) : null}
        {children}
      </span>
    </p>
  )
}
