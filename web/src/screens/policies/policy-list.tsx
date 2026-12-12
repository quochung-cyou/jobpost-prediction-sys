import * as React from "react"
import { CircleAlert, Ellipsis, FilePlus2 } from "lucide-react"
import { Button } from "@/components/ui/button"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { Skeleton } from "@/components/ui/skeleton"
import { EmptyState } from "@/components/app/empty-state"
import { Page, PageHeader } from "@/components/app/page-header"
import { StatusBadge } from "@/components/app/verdict-badge"
import { PolicyAdminNote } from "@/components/shell/publish-gate"
import { useTopics } from "@/hooks/use-store"
import { api, describeError, type Json } from "@/lib/api"
import { mayWritePolicies } from "@/lib/auth"
import { absTime, plural, shortDate } from "@/lib/format"
import { navigate } from "@/lib/router"
import { loadPolicies, state } from "@/lib/store"
import { cn } from "@/lib/utils"
import { newDraft, policyHref, shortHash, UNFINISHED_RELABEL } from "./logic"
import { RelabelCard } from "./relabel"
import { usePoll } from "./use-poll"

function DraftGate({ version }: { version: string }) {
  const [gate, setGate] = React.useState<Json>(null)
  React.useEffect(() => {
    let live = true
    api.policyGate(version).then(
      (g: Json) => live && setGate(g),
      () => null,
    )
    return () => {
      live = false
    }
  }, [version])
  if (!gate) return null
  return (
    <span data-slot="draft-gate" className={cn("text-[11px] whitespace-nowrap", gate.ready ? "text-ok" : "text-muted-foreground")}>
      {gate.ready ? "ready to publish" : "needs a clean dry run"}
    </span>
  )
}

function DateCell({ iso }: { iso: string | null | undefined }) {
  return iso ? (
    <time dateTime={iso} title={absTime(iso)} className="tnum">
      {shortDate(iso)}
    </time>
  ) : (
    <span className="text-muted-foreground">–</span>
  )
}

function RowMenu({ p }: { p: Json }) {
  const write = mayWritePolicies()
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button variant="ghost" size="icon-xs" aria-label={`Actions for ${p.version}`}>
          <Ellipsis aria-hidden="true" />
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end" className="w-52">
        <DropdownMenuItem onSelect={() => navigate(policyHref(p.version))}>Open {p.version}</DropdownMenuItem>
        {p.status === "draft" ? (
          <DropdownMenuItem onSelect={() => navigate(policyHref(p.version, "edit"))}>{write ? "Edit the YAML" : "Read the YAML"}</DropdownMenuItem>
        ) : null}
        <DropdownMenuItem onSelect={() => navigate(policyHref(p.version, "text"))}>Rendered text</DropdownMenuItem>
        {p.parent_version ? <DropdownMenuItem onSelect={() => navigate(policyHref(p.version, "diff"))}>Diff against {p.parent_version}</DropdownMenuItem> : null}
        {write ? (
          <>
            <DropdownMenuSeparator />
            <DropdownMenuItem onSelect={() => newDraft(p.version)}>
              <FilePlus2 aria-hidden="true" />
              New draft from {p.version}
            </DropdownMenuItem>
          </>
        ) : null}
      </DropdownMenuContent>
    </DropdownMenu>
  )
}

function Versions({ rows }: { rows: Json[] }) {
  return (
    <div className="overflow-hidden rounded-lg border">
      <table className="w-full text-sm" aria-label="Policy versions" data-slot="versions">
        <thead>
          <tr className="border-b bg-muted/40 text-left text-xs text-muted-foreground">
            <th scope="col" className="h-8 px-4 font-medium">Version</th>
            <th scope="col" className="h-8 px-4 font-medium">Status</th>
            <th scope="col" className="h-8 px-4 font-medium">Changelog</th>
            <th scope="col" className="h-8 px-4 font-medium">Author</th>
            <th scope="col" className="h-8 px-4 font-medium">Created</th>
            <th scope="col" className="h-8 px-4 font-medium">Published</th>
            <th scope="col" className="h-8 px-4 font-medium">Archived</th>
            <th scope="col" className="h-8 px-4 font-medium">Content hash</th>
            <th scope="col" className="h-8 w-10 px-2">
              <span className="sr-only">Actions</span>
            </th>
          </tr>
        </thead>
        <tbody>
          {rows.map((p) => (
            <tr
              key={p.version}
              data-version={p.version}
              data-status={p.status}
              className={cn("group border-b last:border-0 hover:bg-muted/40", p.status === "published" && "bg-brand-soft/40")}
            >
              <td className="px-4 py-2.5 align-top">
                <a href={policyHref(p.version)} className="grid rounded-sm outline-offset-2">
                  <span className="font-mono text-[13px] font-semibold group-hover:underline">{p.version}</span>
                  <span className="text-xs whitespace-nowrap text-muted-foreground">{plural((p.sections || []).length, "section")}</span>
                </a>
              </td>
              <td className="px-4 py-2.5 align-top">
                <span className="grid justify-items-start gap-1">
                  <StatusBadge status={p.status} />
                  {p.status === "published" ? <span className="text-[11px] text-muted-foreground">active</span> : null}
                  {p.status === "draft" ? <DraftGate version={p.version} /> : null}
                </span>
              </td>
              <td className="max-w-[28rem] px-4 py-2.5 align-top text-[13px]">
                <span className="line-clamp-2">{p.changelog || <span className="text-muted-foreground">No changelog.</span>}</span>
                {p.parent_version ? (
                  <span className="mt-0.5 block text-xs text-muted-foreground">
                    from <a href={policyHref(p.parent_version)} className="font-mono hover:underline">{p.parent_version}</a>
                  </span>
                ) : null}
              </td>
              <td className="px-4 py-2.5 align-top text-[13px]">
                {p.created_by || <span className="text-muted-foreground">–</span>}
                {p.updated_by && p.updated_by !== p.created_by ? <span className="block text-xs text-muted-foreground">edited by {p.updated_by}</span> : null}
              </td>
              <td className="px-4 py-2.5 align-top text-[13px]">
                <DateCell iso={p.created_at} />
              </td>
              <td className="px-4 py-2.5 align-top text-[13px]">
                <DateCell iso={p.published_at} />
              </td>
              <td className="px-4 py-2.5 align-top text-[13px]">
                <DateCell iso={p.archived_at} />
              </td>
              <td className="px-4 py-2.5 align-top">
                <span className="font-mono text-xs text-muted-foreground" title={p.content_hash}>
                  {shortHash(p.content_hash)}
                </span>
              </td>
              <td className="px-2 py-2 align-top">
                <RowMenu p={p} />
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

export function PolicyList() {
  useTopics("policies", "actor")
  const write = mayWritePolicies()
  const [error, setError] = React.useState<unknown>(null)
  React.useEffect(() => {
    loadPolicies().then(
      () => setError(null),
      (e) => setError(e),
    )
  }, [])
  const relabels = usePoll(() => api.listRelabels() as Promise<Json[]>, () => null, [])
  const unfinished = (relabels.data || []).filter((r) => UNFINISHED_RELABEL.includes(r.status))
  const rows: Json[] = (state.policies || []).slice()
  const active = state.activeVersion
  const drafts = rows.filter((p) => p.status === "draft")
  const busy = (!state.policies && !error) || (!relabels.data && !relabels.error)

  return (
    <Page data-screen="policies" aria-label="Policies" aria-busy={busy}>
      <PageHeader
        title="Policies"
        description="The policy the agent labels under and every version of it. Drafts are edited, dry-run and published from their own page."
        actions={
          active && write ? (
            <Button type="button" size="sm" onClick={() => newDraft(active)} data-action="new-draft">
              <FilePlus2 aria-hidden="true" />
              New draft from {active}
            </Button>
          ) : null
        }
      >
        {write ? null : (
          <PolicyAdminNote className="pt-1">You can read every version, its diff, its dry runs and its re-labels; a policy admin drafts, publishes and re-labels.</PolicyAdminNote>
        )}
      </PageHeader>
      {unfinished.length ? (
        <section aria-label="Re-labels in progress" className="grid gap-2">
          <div className="flex items-baseline justify-between gap-3">
            <h2 className="text-sm font-semibold">Re-labels in progress</h2>
            <p className="text-xs text-muted-foreground">after a publish, on the backfill lane</p>
          </div>
          <div className={cn("grid gap-3", unfinished.length > 1 && "xl:grid-cols-2")}>
            {unfinished.map((r) => (
              <RelabelCard key={r.id} id={r.id} />
            ))}
          </div>
        </section>
      ) : null}
      <section aria-label="Versions" className="grid gap-2">
        <div className="flex items-baseline justify-between gap-3">
          <h2 className="text-sm font-semibold">Versions</h2>
          <p className="text-xs text-muted-foreground">
            {rows.length ? `${plural(rows.length, "version")}${active ? `, ${active} active` : ", none published"}${drafts.length ? `, ${plural(drafts.length, "draft")}` : ""}` : ""}
          </p>
        </div>
        {error && !state.policies ? (
          <div className="rounded-lg border">
            <EmptyState
              icon={CircleAlert}
              tone="error"
              title="The versions did not load"
              description={describeError(error)}
              action={
                <Button variant="outline" size="sm" onClick={() => loadPolicies().then(() => setError(null), setError)}>
                  Try again
                </Button>
              }
            />
          </div>
        ) : !state.policies ? (
          <Skeleton className="h-40 w-full" />
        ) : rows.length ? (
          <Versions rows={rows} />
        ) : (
          <div className="rounded-lg border border-dashed">
            <EmptyState title="No policy yet" description="The API has no policy version yet: `labeler app seed` loads the packs in policies/." />
          </div>
        )}
      </section>
    </Page>
  )
}
