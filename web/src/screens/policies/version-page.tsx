import * as React from "react"
import { CircleAlert, FilePlus2 } from "lucide-react"
import { Button } from "@/components/ui/button"
import { Skeleton } from "@/components/ui/skeleton"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { EmptyState } from "@/components/app/empty-state"
import { Page } from "@/components/app/page-header"
import { SectionList } from "@/components/app/section-chip"
import { StatusBadge } from "@/components/app/verdict-badge"
import { PolicyAdminNote } from "@/components/shell/publish-gate"
import { useTopics } from "@/hooks/use-store"
import { describeError, type Json } from "@/lib/api"
import { mayWritePolicies } from "@/lib/auth"
import { absTime, relTime, shortDate } from "@/lib/format"
import { sectionTitles } from "@/lib/policy"
import { navigate } from "@/lib/router"
import { getPolicy, invalidatePolicy, state } from "@/lib/store"
import { cn } from "@/lib/utils"
import { DiffTab } from "./diff-tab"
import { DryRunTab } from "./dry-run-tab"
import { EditTab } from "./edit-tab"
import { defaultTab, newDraft, policyHref, stepOf, TAB_TEXT, tabsFor, type TabKey } from "./logic"
import { PublishTab } from "./publish-tab"
import { RelabelTab } from "./relabel"
import { RenderedTab } from "./rendered-tab"

function Fact({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="grid gap-0.5">
      <dt className="text-[11px] text-muted-foreground">{label}</dt>
      <dd className="text-[13px]">{children}</dd>
    </div>
  )
}

const READ_ONLY_TEXT: Record<string, (v: string) => string> = {
  draft: (v) => `You can read ${v}, its diff and its dry runs; a policy admin edits, dry-runs and publishes it.`,
  published: (v) => `You can read ${v}, its diff and its re-labels; a policy admin drafts from it and starts re-labels.`,
  archived: (v) => `You can read ${v}, its diff, its dry runs and its re-labels; a policy admin drafts from it or publishes it again.`,
}

function Head({ policy, summary }: { policy: Json; summary: Json }) {
  const status: string = policy.status
  const by = summary?.created_by
  const active = state.activeVersion
  return (
    <header className="grid gap-4">
      <div className="flex flex-wrap items-start justify-between gap-x-6 gap-y-3">
        <div className="grid min-w-0 gap-1">
          <p className="text-xs text-muted-foreground">
            {policy.title}
            {policy.policy_id ? <span className="font-mono"> · {policy.policy_id}</span> : null}
          </p>
          <div className="flex flex-wrap items-center gap-2.5">
            <h1 className="font-mono text-xl font-semibold tracking-tight">{policy.version}</h1>
            <StatusBadge status={status} />
            {status === "published" ? <span className="text-xs text-muted-foreground">labels every new posting</span> : null}
          </div>
          <p className="max-w-3xl text-sm text-muted-foreground">{policy.changelog || "No changelog."}</p>
        </div>
        {!mayWritePolicies() ? (
          <PolicyAdminNote className="max-w-md">{READ_ONLY_TEXT[status]?.(policy.version) ?? READ_ONLY_TEXT.archived(policy.version)}</PolicyAdminNote>
        ) : status !== "draft" ? (
          <Button type="button" variant="outline" size="sm" onClick={() => newDraft(policy.version)}>
            <FilePlus2 aria-hidden="true" />
            New draft from {policy.version}
          </Button>
        ) : null}
      </div>
      <dl className="flex flex-wrap gap-x-8 gap-y-3 border-y py-3">
        <Fact label="Parent">
          {policy.parent_version ? (
            <a href={policyHref(policy.parent_version)} className="font-mono hover:underline">
              {policy.parent_version}
            </a>
          ) : (
            <span className="text-muted-foreground">none</span>
          )}
          {policy.parent_version && policy.parent_version === active && status === "draft" ? <span className="text-muted-foreground"> (active)</span> : null}
        </Fact>
        <Fact label="Created">
          <span title={policy.created_at || undefined}>{shortDate(policy.created_at)}</span>
          {by ? <span className="text-muted-foreground"> by {by}</span> : null}
        </Fact>
        <Fact label="Last saved">
          <span title={absTime(policy.updated_at)}>{relTime(policy.updated_at)}</span>
          {summary?.updated_by ? <span className="text-muted-foreground"> by {summary.updated_by}</span> : null}
        </Fact>
        {policy.published_at ? <Fact label="Published">{shortDate(policy.published_at)}</Fact> : null}
        {policy.archived_at ? <Fact label="Archived">{shortDate(policy.archived_at)}</Fact> : null}
        <Fact label="Content hash">
          <span className="font-mono text-xs" title="sha256 of the policy's content, first 16 hex digits">
            {policy.content_hash || "–"}
          </span>
        </Fact>
        <Fact label="Sections">
          <SectionList ids={(policy.sections || []).map((s: Json) => s.id)} titles={sectionTitles(policy)} />
        </Fact>
      </dl>
    </header>
  )
}

function TabBody({ tab, policy, onSaved }: { tab: TabKey; policy: Json; onSaved: (p: Json) => void }) {
  const active = state.activeVersion
  switch (tab) {
    case "edit":
      return <EditTab policy={policy} onSaved={onSaved} />
    case "text":
      return <RenderedTab policy={policy} />
    case "diff":
      return <DiffTab policy={policy} />
    case "dryrun":
      return <DryRunTab policy={policy} activeVersion={active} />
    case "publish":
      return <PublishTab policy={policy} activeVersion={active} />
    case "relabel":
      return <RelabelTab version={policy.version} isActive={policy.status === "published"} />
  }
}

export function VersionPage({ version, tab }: { version: string; tab: string | null }) {
  useTopics("policies", "actor")
  const summary = (state.policies || []).find((p: Json) => p.version === version) || null
  const [policy, setPolicy] = React.useState<Json>(null)
  const [error, setError] = React.useState<unknown>(null)
  const stamp = `${summary?.status}|${summary?.content_hash}|${summary?.updated_at}`
  React.useEffect(() => {
    let live = true
    setError(null)
    getPolicy(version).then(
      (p: Json) => {
        if (!live) return
        if (summary && (p.status !== summary.status || p.content_hash !== summary.content_hash)) {
          invalidatePolicy(version)
          getPolicy(version).then((q: Json) => live && setPolicy(q), (e: unknown) => live && setError(e))
        } else setPolicy(p)
      },
      (e: unknown) => live && setError(e),
    )
    return () => {
      live = false
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [version, stamp])

  const status: string | null = summary?.status ?? policy?.status ?? null
  const tabs = tabsFor(status)
  const current: TabKey = tab && (tabs as string[]).includes(tab) ? (tab as TabKey) : defaultTab(status)
  const settled = Boolean(policy) && (!summary || policy.status === summary.status)
  React.useEffect(() => {
    if (settled && tab && tab !== current) navigate(policyHref(version, current), { replace: true })
  }, [settled, tab, current, version])

  const onSaved = React.useCallback((p: Json) => setPolicy(p), [])

  if (error) {
    return (
      <Page data-screen="policies" data-version={version}>
        <div className="rounded-lg border">
          <EmptyState
            icon={CircleAlert}
            tone="error"
            title={`Policy ${version} did not load`}
            description={describeError(error)}
            action={
              <Button variant="outline" size="sm" asChild>
                <a href="#/policies">All versions</a>
              </Button>
            }
          />
        </div>
      </Page>
    )
  }
  if (!policy) {
    return (
      <Page data-screen="policies" data-version={version} aria-busy="true">
        <Skeleton className="h-24 w-full" />
        <Skeleton className="h-96 w-full" />
      </Page>
    )
  }

  return (
    <Page data-screen="policies" data-version={version} data-status={policy.status} aria-label={`Policy ${version}`} className="gap-4">
      <Head policy={policy} summary={summary} />
      <Tabs value={current} onValueChange={(v) => navigate(policyHref(version, v as TabKey))} activationMode="manual" className="gap-4">
        <TabsList variant="line" aria-label={`${version} tabs`} className="h-9 w-full justify-start gap-1 border-b pb-0">
          {tabs.map((t) => {
            const step = stepOf(status, t)
            const after = status === "draft" && t === "text"
            return (
              <TabsTrigger
                key={t}
                value={t}
                data-tab-key={t}
                className={cn("h-9 flex-none px-3 after:bottom-[-1px]", after && "ml-3 before:absolute before:top-2 before:bottom-2 before:-left-2 before:w-px before:bg-border")}
                aria-label={step ? `Step ${step}: ${TAB_TEXT[t]}` : undefined}
              >
                {step ? (
                  <span
                    aria-hidden="true"
                    className="inline-flex size-4 items-center justify-center rounded-full border border-current text-[10px] leading-none font-semibold tnum"
                  >
                    {step}
                  </span>
                ) : null}
                {TAB_TEXT[t]}
              </TabsTrigger>
            )
          })}
        </TabsList>
        <TabsContent value={current} className="min-w-0">
          <TabBody key={`${current}-${policy.version}`} tab={current} policy={policy} onSaved={onSaved} />
        </TabsContent>
      </Tabs>
    </Page>
  )
}
