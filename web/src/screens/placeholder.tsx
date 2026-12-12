import { Hammer } from "lucide-react"
import { Button } from "@/components/ui/button"
import { EmptyState } from "@/components/app/empty-state"
import { Page, PageHeader } from "@/components/app/page-header"
import type { Route } from "@/lib/router"
import { queueHash } from "./queue/actions"

const WHAT: Partial<Record<Route["name"], { title: (r: Route) => string; holds: string }>> = {
  case: {
    title: (r) => (r.name === "case" ? `Case #${r.jobId}` : "Case"),
    holds: "The posting with its evidence in place, the agent's reasoning and the review form.",
  },
  policies: {
    title: (r) => (r.name === "policies" && r.version ? `Policy ${r.version}` : "Policies"),
    holds: "Versions and their text, the draft editor, the diff, the dry run, the publish gate and the re-label progress.",
  },
}

export function PlaceholderScreen({ route }: { route: Route }) {
  const w = WHAT[route.name]
  return (
    <Page data-screen={route.name} data-placeholder="true">
      <PageHeader title={w ? w.title(route) : route.name} description="This screen is being rebuilt in the new design." />
      <div className="rounded-lg border border-dashed">
        <EmptyState
          icon={Hammer}
          title="Not rebuilt yet"
          description={w?.holds}
          action={
            <Button variant="outline" size="sm" asChild>
              <a href={queueHash()}>Back to the queue</a>
            </Button>
          }
        />
      </div>
    </Page>
  )
}
