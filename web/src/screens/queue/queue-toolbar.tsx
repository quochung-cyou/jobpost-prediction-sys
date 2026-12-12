import * as React from "react"
import { Label } from "@/components/ui/label"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { Separator } from "@/components/ui/separator"
import { Switch } from "@/components/ui/switch"
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group"
import { DataTableToolbar, TableSearch } from "@/components/app/data-table-toolbar"
import { FacetedFilter, ResetFilters, type FacetOption } from "@/components/app/faceted-filter"
import { SectionChip } from "@/components/app/section-chip"
import { VerdictBadge } from "@/components/app/verdict-badge"
import { useTopics } from "@/hooks/use-store"
import { bySectionId, count } from "@/lib/format"
import { activeFilterCount, getPolicy, state } from "@/lib/store"
import type { Json } from "@/lib/api"
import { clearFilters, searchBox, setFilter } from "./actions"

export const SORTS: [string, string][] = [
  ["newest", "Newest first"],
  ["oldest", "Oldest first"],
  ["recently_labeled", "Recently labeled"],
  ["confidence_asc", "Lowest confidence"],
  ["confidence_desc", "Highest confidence"],
  ["risk_desc", "Highest tier-0 risk"],
  ["risk_asc", "Lowest tier-0 risk"],
]

function fc(name: string, value: string): number | null {
  const f = state.facets?.facets?.[name]
  if (!f) return null
  return f[value] ?? 0
}

function facetSum(name: string): number | null {
  const f = state.facets?.facets?.[name]
  return f ? (Object.values(f) as number[]).reduce((a, n) => a + n, 0) : null
}

const one = (v: string) => (v ? [v] : [])

function useActivePolicy(): Json {
  const [policy, setPolicy] = React.useState<Json>(null)
  useTopics("policies")
  const v = state.activeVersion
  React.useEffect(() => {
    let live = true
    if (!v) return
    getPolicy(v).then(
      (p) => live && setPolicy(p),
      () => live && setPolicy(null),
    )
    return () => {
      live = false
    }
  }, [v])
  return policy
}

export function QueueToolbar() {
  useTopics("queue", "facets", "policies")
  const f = state.filters
  const active = useActivePolicy()
  const titles: Record<string, string> = {}
  for (const s of active?.sections || []) titles[s.id] = s.title

  const labelOpts: FacetOption[] = ["NEEDS_REVIEW", "VIOLATING", "ALLOWED"].map((l) => ({
    value: l,
    text: { NEEDS_REVIEW: "Needs review", VIOLATING: "Violating", ALLOWED: "Allowed" }[l] as string,
    label: <VerdictBadge label={l} size="sm" />,
    count: fc("label", l),
  }))
  const bySection = state.facets?.facets?.section || {}
  const sectionIds = [...new Set([...(active?.sections || []).map((s: Json) => s.id as string), ...Object.keys(bySection)])].sort(bySectionId)
  const sectionOpts: FacetOption[] = sectionIds.map((id) => ({
    value: id,
    text: id,
    label: <SectionChip id={id} />,
    detail: titles[id] || "not in the active version",
    count: bySection[id] ?? (state.facets ? 0 : null),
  }))
  const chosenSections = f.section ? f.section.split(",") : []

  const shown = state.queue.rows.length
  const q = state.queue
  const countText = q.loading && !shown ? "" : `${count(shown)}${q.exhausted ? "" : "+"} shown`
  return (
    <DataTableToolbar
      end={
        <>
          <span data-slot="queue-count" aria-live="polite" className="min-w-20 text-right font-mono text-xs text-muted-foreground tnum">
            {countText}
          </span>
          <Separator orientation="vertical" className="data-[orientation=vertical]:h-5" />
          <div className="flex items-center gap-2">
            <Switch id="queue-review-first" checked={f.review_first === "1"} onCheckedChange={(on) => setFilter({ review_first: on ? "1" : "0" })} />
            <Label htmlFor="queue-review-first" className="text-xs font-normal whitespace-nowrap text-muted-foreground">
              Needs review first
            </Label>
          </div>
          <Select value={f.sort} onValueChange={(v) => setFilter({ sort: v })}>
            <SelectTrigger size="sm" className="h-8 w-[170px] text-xs" aria-label="Sort" id="queue-sort">
              <SelectValue />
            </SelectTrigger>
            <SelectContent align="end">
              {SORTS.map(([v, t]) => (
                <SelectItem key={v} value={v} className="text-xs">
                  {t}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </>
      }
    >
      <TableSearch
        ref={(el) => {
          searchBox.el = el
        }}
        id="queue-search"
        value={f.q}
        onValueChange={(v) => setFilter({ q: v })}
        placeholder="Search postings"
        label="Search postings: title, company, text or job id"
        className="sm:w-64"
      />
      <FacetedFilter facet="label" title="Label" options={labelOpts} selected={one(f.label)} onChange={(v) => setFilter({ label: v[0] || "" })} allLabel={`All labels${facetSum("label") !== null ? ` · ${count(facetSum("label"))}` : ""}`} />
      <FacetedFilter
        facet="section"
        title="Section"
        options={sectionOpts}
        selected={chosenSections}
        multiple
        searchable
        onChange={(v) => setFilter({ section: [...v].sort(bySectionId).join(",") })}
        footer={
          chosenSections.length > 1 ? (
            <div className="flex items-center gap-2 text-xs text-muted-foreground">
              <span>Cite</span>
              <ToggleGroup
                type="single"
                size="sm"
                variant="outline"
                value={f.section_match || "any"}
                onValueChange={(v) => v && setFilter({ section_match: v })}
                aria-label="Sections must"
                data-slot="section-match"
              >
                <ToggleGroupItem value="any" className="h-7 px-2.5 text-xs">
                  any
                </ToggleGroupItem>
                <ToggleGroupItem value="all" className="h-7 px-2.5 text-xs">
                  all
                </ToggleGroupItem>
              </ToggleGroup>
              <span>of these</span>
            </div>
          ) : null
        }
      />
      <ResetFilters n={activeFilterCount()} onReset={clearFilters} />
    </DataTableToolbar>
  )
}
