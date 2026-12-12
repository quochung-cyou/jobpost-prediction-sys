import * as React from "react"
import { ArrowDown, ArrowLeft, ArrowRight, ArrowUp, CircleAlert, Copy, Plus, Trash2 } from "lucide-react"
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog"
import { Button } from "@/components/ui/button"
import { Checkbox } from "@/components/ui/checkbox"
import { Input } from "@/components/ui/input"
import { Kbd } from "@/components/ui/kbd"
import { Select, SelectContent, SelectGroup, SelectItem, SelectLabel, SelectTrigger, SelectValue } from "@/components/ui/select"
import { Spinner } from "@/components/ui/spinner"
import { Textarea } from "@/components/ui/textarea"
import { SectionChip, sectionTone } from "@/components/app/section-chip"
import { ApiError, api, describeError, type Json } from "@/lib/api"
import { plural } from "@/lib/format"
import { navigate } from "@/lib/router"
import { invalidatePolicy, loadPolicies } from "@/lib/store"
import { toast } from "@/lib/toast"
import { setLeaveGuard } from "@/lib/ui"
import { cn } from "@/lib/utils"
import { CheckStatus, SaveStatus, type Check, type Save } from "../editor-status"
import { policyHref } from "../logic"
import { HintEditor } from "./hint-editor"
import { patternWords } from "./regex-view"
import {
  BOOL_FIELDS,
  CONDITION_LABEL,
  FIELD_LABEL,
  TEXT_FIELDS,
  conditionOf,
  conditionsFor,
  emptySection,
  hintIndexOf,
  hintSummary,
  labelFor,
  plainMessage,
  problemsAt,
  sameValue,
  stepOfLoc,
  valueOf,
  withCondition,
  withField,
  yamlOf,
  type FieldHintValue,
  type FieldProblem,
  type PolicyValue,
  type SectionValue,
  type StepKey,
} from "./model"
import { SectionTester, hintTone, useSectionTest } from "./tester"

const CHECK_MS = 600

const STEPS: { key: StepKey; title: string; blurb: string }[] = [
  { key: "basics", title: "Basics", blurb: "Name and what changed" },
  { key: "sections", title: "Sections", blurb: "What counts as fraud" },
  { key: "decision", title: "Decision rule", blurb: "How sections become a label" },
  { key: "edge", title: "Edge cases", blurb: "What is not fraud" },
  { key: "review", title: "Review & save", blurb: "Check and save the draft" },
]

const LABEL_TEXT: Record<string, string> = { ALLOWED: "Allowed", VIOLATING: "Violating", NEEDS_REVIEW: "Needs review" }
const LABEL_TONE: Record<string, string> = {
  ALLOWED: "bg-allowed-soft text-allowed",
  VIOLATING: "bg-violating-solid text-violating-solid-fg",
  NEEDS_REVIEW: "bg-review-soft text-review",
}

function LabelPill({ label, className }: { label: string; className?: string }) {
  return <span className={cn("inline-flex h-5 items-center rounded-full px-2 text-[11px] font-semibold", LABEL_TONE[label], className)}>{LABEL_TEXT[label] ?? label}</span>
}

function FieldBlock({ label, help, problems, children, htmlFor }: { label: string; help?: React.ReactNode; problems?: FieldProblem[]; children: React.ReactNode; htmlFor?: string }) {
  return (
    <div className="grid gap-1.5" data-invalid={problems?.length ? true : undefined}>
      <label htmlFor={htmlFor} className="text-[13px] font-medium">
        {label}
      </label>
      {children}
      {help ? <p className="text-xs text-muted-foreground">{help}</p> : null}
      {problems?.map((p, i) => (
        <p key={i} role="alert" className="text-xs font-medium text-danger">
          {plainMessage(p.message)}
        </p>
      ))}
    </div>
  )
}

function Card({ title, help, children, action }: { title: string; help?: React.ReactNode; children: React.ReactNode; action?: React.ReactNode }) {
  return (
    <section className="grid gap-3 rounded-xl border bg-card p-4">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="grid gap-0.5">
          <h3 className="text-sm font-semibold">{title}</h3>
          {help ? <p className="max-w-2xl text-xs text-muted-foreground">{help}</p> : null}
        </div>
        {action}
      </div>
      {children}
    </section>
  )
}

function BasicsStep({ policy, value, set, problems, ro }: StepProps) {
  return (
    <div className="grid max-w-3xl gap-4">
      <Card title="About this version" help="Shown in the version list and on top of this page.">
        <div className="grid gap-4 sm:grid-cols-[1fr_auto]">
          <FieldBlock label="Policy title" htmlFor="vp-title" problems={problemsAt(problems, "title")}>
            <Input id="vp-title" value={value.title} disabled={ro} onChange={(e) => set({ ...value, title: e.target.value })} />
          </FieldBlock>
          <div className="grid content-start gap-1.5 text-[13px]">
            <span className="font-medium">Version</span>
            <span className="flex h-9 items-center gap-2 font-mono text-muted-foreground">
              {policy.version}
              {policy.parent_version ? <span className="text-xs">from {policy.parent_version}</span> : null}
            </span>
          </div>
        </div>
        <FieldBlock
          label="What changed in this version"
          htmlFor="vp-changelog"
          help="One or two sentences for the people who approve the publish and for the re-label history."
          problems={problemsAt(problems, "changelog")}
        >
          <Textarea
            id="vp-changelog"
            value={value.changelog}
            disabled={ro}
            rows={3}
            placeholder="e.g. Added §6 Work-from-home task bait (needs review on its own)."
            onChange={(e) => set({ ...value, changelog: e.target.value })}
          />
        </FieldBlock>
      </Card>
    </div>
  )
}

function FieldCheckRow({ f, onChange, onRemove, ro, problems }: { f: FieldHintValue; onChange: (f: FieldHintValue) => void; onRemove: () => void; ro: boolean; problems: FieldProblem[] }) {
  const c = conditionOf(f)
  return (
    <div data-slot="field-check" className="grid gap-1">
      <div className="flex flex-wrap items-center gap-2 rounded-lg border bg-card p-2">
        <span className="text-xs text-muted-foreground">When</span>
        <Select value={f.field} onValueChange={(field) => onChange(withField(f, field))} disabled={ro}>
          <SelectTrigger size="sm" className="h-7 w-48 text-[13px]" aria-label="Posting field">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectGroup>
              <SelectLabel>Text fields</SelectLabel>
              {TEXT_FIELDS.map((x) => (
                <SelectItem key={x} value={x}>
                  {FIELD_LABEL[x]}
                </SelectItem>
              ))}
            </SelectGroup>
            <SelectGroup>
              <SelectLabel>Yes / no fields</SelectLabel>
              {BOOL_FIELDS.map((x) => (
                <SelectItem key={x} value={x}>
                  {FIELD_LABEL[x]}
                </SelectItem>
              ))}
            </SelectGroup>
          </SelectContent>
        </Select>
        <Select value={c} onValueChange={(v) => onChange(withCondition(f, v as never))} disabled={ro}>
          <SelectTrigger size="sm" className="h-7 w-36 text-[13px]" aria-label="Condition">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            {conditionsFor(f.field).map((x) => (
              <SelectItem key={x} value={x}>
                {CONDITION_LABEL[x]}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        {c === "equals" ? (
          <Input
            value={typeof f.equals === "string" ? f.equals : ""}
            disabled={ro}
            aria-label="Value"
            placeholder="value (case-insensitive)"
            onChange={(e) => onChange(withCondition(f, "equals", e.target.value))}
            className="h-7 w-48 text-[13px]"
          />
        ) : null}
        {ro ? null : (
          <Button type="button" variant="ghost" size="icon-xs" className="ml-auto" aria-label="Remove field check" onClick={onRemove}>
            <Trash2 />
          </Button>
        )}
      </div>
      {problems.map((p, i) => (
        <p key={i} role="alert" className="text-xs font-medium text-danger">
          {plainMessage(p.message)}
        </p>
      ))}
    </div>
  )
}

function SectionForm({
  section,
  index,
  total,
  onChange,
  onMove,
  onDuplicate,
  onRemove,
  problems,
  ro,
}: {
  section: SectionValue
  index: number
  total: number
  onChange: (s: SectionValue) => void
  onMove: (d: -1 | 1) => void
  onDuplicate: () => void
  onRemove: () => void
  problems: FieldProblem[]
  ro: boolean
}) {
  const test = useSectionTest(section)
  const at = (...p: Array<string | number>) => problemsAt(problems, "sections", index, ...p)
  const hintProblems = at("hints")
  const problemOfHint = (k: number) => {
    const p = hintProblems.find((x) => hintIndexOf(x) === k)
    return p ? plainMessage(p.message) : test.errors[k] ? `This pattern does not compile: ${test.errors[k]}` : null
  }
  const tone = sectionTone(section.id)
  const setHints = (hints: string[]) => onChange({ ...section, hints })
  return (
    <div className="grid gap-4 xl:grid-cols-[minmax(0,1fr)_22rem]">
      <div className="grid content-start gap-4">
        <Card
          title={`${section.id || "§?"} ${section.title || "Untitled section"}`}
          help="The model reads the title and the description; the hints and field checks below route postings and point the model at text."
          action={
            ro ? null : (
              <div className="flex items-center gap-1">
                <Button type="button" variant="ghost" size="icon-xs" aria-label="Move section up" disabled={index === 0} onClick={() => onMove(-1)}>
                  <ArrowUp />
                </Button>
                <Button type="button" variant="ghost" size="icon-xs" aria-label="Move section down" disabled={index === total - 1} onClick={() => onMove(1)}>
                  <ArrowDown />
                </Button>
                <Button type="button" variant="ghost" size="icon-xs" aria-label="Duplicate section" onClick={onDuplicate}>
                  <Copy />
                </Button>
                <Button type="button" variant="ghost" size="icon-xs" aria-label="Delete section" onClick={onRemove}>
                  <Trash2 />
                </Button>
              </div>
            )
          }
        >
          <div className="grid gap-4 sm:grid-cols-[6rem_1fr]">
            <FieldBlock label="Number" htmlFor={`vs-id-${index}`} problems={at("id")}>
              <Input id={`vs-id-${index}`} value={section.id} disabled={ro} onChange={(e) => onChange({ ...section, id: e.target.value })} className="font-mono" />
            </FieldBlock>
            <FieldBlock label="Title" htmlFor={`vs-title-${index}`} problems={at("title")}>
              <Input id={`vs-title-${index}`} value={section.title} disabled={ro} placeholder="e.g. Advance fee / payment to apply" onChange={(e) => onChange({ ...section, title: e.target.value })} />
            </FieldBlock>
          </div>
          <FieldBlock
            label="Description the model reads"
            htmlFor={`vs-text-${index}`}
            help="Say what the posting does, with a short example in quotes. Plain sentences work best."
            problems={at("text")}
          >
            <Textarea id={`vs-text-${index}`} value={section.text} disabled={ro} rows={4} onChange={(e) => onChange({ ...section, text: e.target.value })} />
          </FieldBlock>
          <FieldBlock label="When only this section applies, the posting is" problems={at("alone")}>
            <div role="radiogroup" aria-label="Label on its own" className="grid gap-2 sm:grid-cols-2">
              {(["VIOLATING", "NEEDS_REVIEW"] as const).map((a) => (
                <button
                  key={a}
                  type="button"
                  role="radio"
                  aria-checked={section.alone === a}
                  disabled={ro}
                  onClick={() => onChange({ ...section, alone: a })}
                  className={cn(
                    "grid gap-1 rounded-lg border p-3 text-left transition-colors hover:bg-accent/50 disabled:cursor-default",
                    section.alone === a && "border-ring bg-accent/40 ring-2 ring-ring/30",
                  )}
                >
                  <LabelPill label={a} className="w-fit" />
                  <span className="text-xs text-muted-foreground">
                    {a === "VIOLATING" ? "Clear fraud: this section alone is enough." : "A weak signal: sent to an analyst alone, violating together with any other section."}
                  </span>
                </button>
              ))}
            </div>
          </FieldBlock>
        </Card>

        <Card
          title="Text hints"
          help="Words and phrases that suggest this section. A hint never labels a posting by itself: its matches show the model and the analyst where to look. The risk score uses the hints the classifier was trained with, so editing them here does not change it."
          action={
            ro ? null : (
              <div className="flex flex-wrap gap-1.5">
                <Button type="button" variant="outline" size="xs" onClick={() => setHints([...section.hints, ""])}>
                  <Plus /> Add hint
                </Button>
              </div>
            )
          }
        >
          {hintProblems.filter((p) => hintIndexOf(p) === null).map((p, i) => (
            <p key={i} role="alert" className="text-xs font-medium text-danger">
              {plainMessage(p.message)}
            </p>
          ))}
          {section.hints.length ? (
            <div className="grid gap-2">
              {section.hints.map((h, k) => (
                <HintEditor
                  key={`${index}-${k}`}
                  index={k}
                  pattern={h}
                  tone={hintTone(k)}
                  disabled={ro}
                  problem={problemOfHint(k)}
                  catches={test.tested ? test.catches[k] : null}
                  onChange={(p) => setHints(section.hints.map((x, j) => (j === k ? p : x)))}
                  onRemove={() => setHints(section.hints.filter((_, j) => j !== k))}
                />
              ))}
            </div>
          ) : (
            <p className="text-xs text-muted-foreground">No text hints. The model still reads the section; nothing points it at a phrase.</p>
          )}
        </Card>

        <Card
          title="Field checks"
          help="Conditions on the posting's form fields, e.g. an empty company profile. A field that the posting's source does not send never counts."
          action={
            ro ? null : (
              <Button type="button" variant="outline" size="xs" onClick={() => onChange({ ...section, field_hints: [...section.field_hints, { field: "company_profile", empty: true, equals: null }] })}>
                <Plus /> Add field check
              </Button>
            )
          }
        >
          {section.field_hints.length ? (
            <div className="grid gap-2">
              {section.field_hints.map((f, k) => (
                <FieldCheckRow
                  key={k}
                  f={f}
                  ro={ro}
                  problems={at("field_hints", k)}
                  onChange={(nf) => onChange({ ...section, field_hints: section.field_hints.map((x, j) => (j === k ? nf : x)) })}
                  onRemove={() => onChange({ ...section, field_hints: section.field_hints.filter((_, j) => j !== k) })}
                />
              ))}
            </div>
          ) : (
            <p className="text-xs text-muted-foreground">No field checks.</p>
          )}
        </Card>
      </div>
      <div className={cn("xl:sticky xl:top-4 xl:self-start", tone.border)}>
        <SectionTester section={section} test={test} />
      </div>
    </div>
  )
}

function SectionsStep({ value, set, problems, ro, selected, setSelected }: StepProps & { selected: number; setSelected: (i: number) => void }) {
  const [removing, setRemoving] = React.useState<number | null>(null)
  const sections = value.sections
  const i = Math.min(selected, sections.length - 1)
  const setSections = (s: SectionValue[]) => set({ ...value, sections: s })
  return (
    <div className="grid gap-4 lg:grid-cols-[15rem_minmax(0,1fr)]">
      <nav aria-label="Sections" className="grid content-start gap-1">
        {sections.map((s, k) => {
          const n = problemsAt(problems, "sections", k).length
          return (
            <button
              key={k}
              type="button"
              data-section={s.id}
              aria-current={k === i ? "true" : undefined}
              onClick={() => setSelected(k)}
              className={cn("grid min-w-0 gap-1 rounded-lg border border-transparent p-2 text-left hover:bg-accent/50", k === i && "border-border bg-card shadow-xs")}
            >
              <span className="flex items-center gap-2">
                <SectionChip id={s.id || "§?"} />
                <span className="min-w-0 truncate text-[13px] font-medium">{s.title || "Untitled"}</span>
                {n ? (
                  <span className="ml-auto inline-flex items-center gap-0.5 text-[11px] font-semibold text-danger">
                    <CircleAlert className="size-3" />
                    {n}
                  </span>
                ) : null}
              </span>
              <span className="flex items-center gap-1.5 pl-1 text-[11px] text-muted-foreground">
                <LabelPill label={s.alone} className="h-4 px-1.5 text-[10px]" />
                {plural(s.hints.length, "hint")}
                {s.field_hints.length ? ` · ${plural(s.field_hints.length, "check")}` : ""}
              </span>
            </button>
          )
        })}
        {ro ? null : (
          <Button
            type="button"
            variant="outline"
            size="sm"
            className="mt-1 justify-start"
            onClick={() => {
              setSections([...sections, emptySection(sections)])
              setSelected(sections.length)
            }}
          >
            <Plus /> Add section
          </Button>
        )}
      </nav>
      {sections.length ? (
        <SectionForm
          key={i}
          section={sections[i]}
          index={i}
          total={sections.length}
          ro={ro}
          problems={problems}
          onChange={(s) => setSections(sections.map((x, k) => (k === i ? s : x)))}
          onMove={(d) => {
            const j = i + d
            const next = [...sections]
            ;[next[i], next[j]] = [next[j], next[i]]
            setSections(next)
            setSelected(j)
          }}
          onDuplicate={() => {
            const copy = { ...structuredClone(sections[i]), id: emptySection(sections).id, title: `${sections[i].title} (copy)` }
            setSections([...sections.slice(0, i + 1), copy, ...sections.slice(i + 1)])
            setSelected(i + 1)
          }}
          onRemove={() => setRemoving(i)}
        />
      ) : (
        <p className="text-sm text-muted-foreground">A policy needs at least one section.</p>
      )}
      <AlertDialog open={removing !== null} onOpenChange={(o) => !o && setRemoving(null)}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Delete {removing !== null ? sections[removing]?.id : ""}?</AlertDialogTitle>
            <AlertDialogDescription>
              The section, its hints and its field checks leave this draft. Nothing is saved until you save; Revert brings it back.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Keep it</AlertDialogCancel>
            <AlertDialogAction
              variant="destructive"
              onClick={() => {
                if (removing === null) return
                setSections(sections.filter((_, k) => k !== removing))
                setSelected(Math.max(0, removing - 1))
                setRemoving(null)
              }}
            >
              Delete section
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  )
}

function DecisionStep({ value, set, problems, ro }: StepProps) {
  const [applied, setApplied] = React.useState<Set<string>>(new Set())
  const label = labelFor(value.sections, applied)
  const hit = value.sections.filter((s) => applied.has(s.id))
  const why =
    label === "ALLOWED"
      ? "No section applies."
      : hit.some((s) => s.alone === "VIOLATING")
        ? `${hit.filter((s) => s.alone === "VIOLATING").map((s) => s.id).join(", ")} is violating on its own.`
        : hit.length >= 2
          ? `${hit.map((s) => s.id).join(" and ")} apply together: two or more sections make a violation.`
          : `Only ${hit[0].id} applies, and on its own it goes to an analyst.`
  return (
    <div className="grid max-w-5xl gap-4 lg:grid-cols-[minmax(0,1fr)_22rem]">
      <div className="grid content-start gap-4">
        <Card title="How a posting gets its label" help="Applied by the engine after the model answers, the same way on every posting. Only sections the model backs with a quote from the posting count.">
          <ol className="grid gap-2 text-[13px]">
            {[
              ["VIOLATING", "Any section that is violating on its own applies."],
              ["VIOLATING", "Two or more sections apply, whatever they give on their own."],
              ["NEEDS_REVIEW", "Exactly one needs-review section applies, or the evidence is not enough to decide."],
              ["ALLOWED", "No section applies."],
            ].map(([l, t], k) => (
              <li key={k} className="flex items-start gap-3 rounded-lg border bg-background p-2.5">
                <span className="mt-0.5 inline-flex size-5 shrink-0 items-center justify-center rounded-full bg-muted text-[11px] font-semibold">{k + 1}</span>
                <span className="grid gap-1">
                  <LabelPill label={l} className="w-fit" />
                  <span className="text-muted-foreground">{t}</span>
                </span>
              </li>
            ))}
          </ol>
          <p className="text-xs text-muted-foreground">
            Also fixed by the engine: missing fields alone never make a violation, and if the model's own label disagrees with this rule the posting goes to review (and may be escalated to the stronger model).
          </p>
        </Card>
        <Card title="Decision text the model reads" help="The first paragraph of the policy. Keep it in line with the rule above.">
          <FieldBlock label="Decision" htmlFor="vp-decision" problems={problemsAt(problems, "decision")}>
            <Textarea id="vp-decision" value={value.decision} disabled={ro} rows={4} onChange={(e) => set({ ...value, decision: e.target.value })} />
          </FieldBlock>
        </Card>
      </div>
      <aside data-slot="rule-simulator" className="grid content-start gap-3 rounded-lg border bg-muted/20 p-3 lg:sticky lg:top-4 lg:self-start">
        <h4 className="text-sm font-semibold">Try the rule</h4>
        <p className="text-xs text-muted-foreground">Tick the sections the model found, with quotes, in a posting.</p>
        <ul className="grid gap-1.5">
          {value.sections.map((s) => (
            <li key={s.id}>
              <label className="flex cursor-pointer items-center gap-2 rounded-md border bg-background p-2 text-[13px]">
                <Checkbox
                  checked={applied.has(s.id)}
                  aria-label={`${s.id} applies`}
                  onCheckedChange={(c) => {
                    const next = new Set(applied)
                    if (c) next.add(s.id)
                    else next.delete(s.id)
                    setApplied(next)
                  }}
                />
                <SectionChip id={s.id} />
                <span className="min-w-0 flex-1 truncate">{s.title}</span>
                <LabelPill label={s.alone} className="h-4 px-1.5 text-[10px]" />
              </label>
            </li>
          ))}
        </ul>
        <div data-slot="rule-result" data-label={label} className="grid gap-1 rounded-md border bg-background p-3">
          <span className="text-xs text-muted-foreground">Label</span>
          <LabelPill label={label} className="w-fit text-xs" />
          <span className="text-xs text-muted-foreground">{why}</span>
        </div>
      </aside>
    </div>
  )
}

function EdgeStep({ value, set, problems, ro }: StepProps) {
  const edges = value.edge_cases
  const setEdges = (e: string[]) => set({ ...value, edge_cases: e })
  return (
    <div className="grid max-w-3xl gap-4">
      <Card
        title="Edge cases"
        help="Short rules the model reads after the sections, usually about what is NOT fraud. They apply to every posting."
        action={
          ro ? null : (
            <Button type="button" variant="outline" size="xs" onClick={() => setEdges([...edges, ""])}>
              <Plus /> Add edge case
            </Button>
          )
        }
      >
        {edges.length ? (
          <ol className="grid gap-2">
            {edges.map((e, k) => (
              <li key={k} className="grid gap-1">
                <div className="flex items-start gap-2">
                  <span className="mt-2 inline-flex size-5 shrink-0 items-center justify-center rounded-full bg-muted text-[11px] font-semibold">{k + 1}</span>
                  <Textarea value={e} rows={2} disabled={ro} aria-label={`Edge case ${k + 1}`} onChange={(ev) => setEdges(edges.map((x, j) => (j === k ? ev.target.value : x)))} />
                  {ro ? null : (
                    <Button type="button" variant="ghost" size="icon-xs" className="mt-2" aria-label={`Remove edge case ${k + 1}`} onClick={() => setEdges(edges.filter((_, j) => j !== k))}>
                      <Trash2 />
                    </Button>
                  )}
                </div>
                {problemsAt(problems, "edge_cases", k).map((p, i) => (
                  <p key={i} role="alert" className="pl-7 text-xs font-medium text-danger">
                    {plainMessage(p.message)}
                  </p>
                ))}
              </li>
            ))}
          </ol>
        ) : (
          <p className="text-xs text-muted-foreground">No edge cases.</p>
        )}
      </Card>
    </div>
  )
}

function changesOf(saved: PolicyValue, value: PolicyValue): string[] {
  const out: string[] = []
  if (saved.title !== value.title) out.push("Title changed")
  if (saved.changelog !== value.changelog) out.push("Changelog changed")
  if (saved.decision !== value.decision) out.push("Decision text changed")
  const o = new Map(saved.sections.map((s) => [s.id, s]))
  const n = new Map(value.sections.map((s) => [s.id, s]))
  for (const s of value.sections) {
    const was = o.get(s.id)
    if (!was) out.push(`${s.id} ${s.title || "(untitled)"} added`)
    else if (JSON.stringify(was) !== JSON.stringify(s)) {
      const what = [
        was.title !== s.title && "title",
        was.text !== s.text && "description",
        was.alone !== s.alone && `label on its own (${LABEL_TEXT[was.alone]} → ${LABEL_TEXT[s.alone]})`,
        JSON.stringify(was.hints) !== JSON.stringify(s.hints) && "hints",
        JSON.stringify(was.field_hints) !== JSON.stringify(s.field_hints) && "field checks",
      ].filter(Boolean)
      out.push(`${s.id} changed: ${what.join(", ") || "order"}`)
    }
  }
  for (const s of saved.sections) if (!n.has(s.id)) out.push(`${s.id} ${s.title} removed`)
  if (saved.sections.map((s) => s.id).join() !== value.sections.map((s) => s.id).join() && saved.sections.length === value.sections.length) out.push("Sections reordered")
  if (JSON.stringify(saved.edge_cases) !== JSON.stringify(value.edge_cases)) out.push("Edge cases changed")
  return out
}

function hintText(h: string): string {
  const s = hintSummary(h)
  if (s !== "Pattern") return s
  const w = patternWords(h)
  return w.length ? `Pattern: ${w.slice(0, 5).map((x) => `"${x}"`).join(", ")}${w.length > 5 ? ` +${w.length - 5}` : ""}` : "Pattern"
}

function ReviewStep({ policy, value, saved, problems, goTo, check, ro }: StepProps & { saved: PolicyValue; goTo: (loc: Array<string | number>) => void; check: Check }) {
  const changes = changesOf(saved, value)
  return (
    <div className="grid max-w-4xl gap-4">
      <Card title="Problems" help="Every problem the API found in the draft as it is now.">
        {problems.length ? (
          <ul className="grid gap-1.5">
            {problems.map((p, i) => (
              <li key={i} className="flex items-start gap-2 text-[13px]">
                <CircleAlert className="mt-0.5 size-4 shrink-0 text-danger" />
                <span className="flex-1">{plainMessage(p.message)}</span>
                <Button type="button" variant="link" size="xs" className="h-auto p-0" onClick={() => goTo(p.loc)}>
                  {STEPS.find((s) => s.key === stepOfLoc(p.loc))?.title} →
                </Button>
              </li>
            ))}
          </ul>
        ) : (
          <p className="text-[13px] text-muted-foreground">{check.state === "pending" ? "Checking…" : check.state === "ok" ? "None: the draft is valid." : "Not checked yet."}</p>
        )}
      </Card>
      {ro ? null : (
        <Card title="Unsaved changes">
          {changes.length ? (
            <ul className="grid list-disc gap-1 pl-5 text-[13px]">
              {changes.map((c, i) => (
                <li key={i}>{c}</li>
              ))}
            </ul>
          ) : (
            <p className="text-[13px] text-muted-foreground">Nothing changed since the last save.</p>
          )}
        </Card>
      )}
      <Card title="Sections at a glance">
        <ul className="grid gap-2">
          {value.sections.map((s) => (
            <li key={s.id} className="grid gap-1 rounded-lg border bg-background p-2.5">
              <span className="flex items-center gap-2">
                <SectionChip id={s.id} />
                <span className="text-[13px] font-medium">{s.title}</span>
                <LabelPill label={s.alone} className="ml-auto" />
              </span>
              {s.hints.length ? (
                <ul className="grid gap-0.5 pl-1 text-xs text-muted-foreground">
                  {s.hints.map((h, k) => (
                    <li key={k} className="truncate">
                      <span className={cn("mr-1.5 inline-block size-2 rounded-full", hintTone(k))} />
                      {hintText(h)}
                    </li>
                  ))}
                </ul>
              ) : null}
            </li>
          ))}
        </ul>
      </Card>
      <p className="text-xs text-muted-foreground">
        After saving, step 2 compares this draft with {policy.parent_version || "its parent"} and step 3 dry-runs it on recorded postings before it can be published.
      </p>
    </div>
  )
}

interface StepProps {
  policy: Json
  value: PolicyValue
  set: (v: PolicyValue) => void
  problems: FieldProblem[]
  ro: boolean
}

function problemsOf(e: unknown): FieldProblem[] {
  if (e instanceof ApiError && Array.isArray(e.detail)) return e.detail.map((d: Json) => ({ loc: Array.isArray(d.loc) ? d.loc : [], message: String(d.msg ?? JSON.stringify(d)) }))
  return [{ loc: [], message: describeError(e) }]
}

export function VisualEditor({ policy, onSaved, readOnly = false }: { policy: Json; onSaved: (p: Json) => void; readOnly?: boolean }) {
  const version: string = policy.version
  const [saved, setSaved] = React.useState<PolicyValue>(() => valueOf(policy))
  const [value, setValue] = React.useState<PolicyValue>(saved)
  const [step, setStep] = React.useState<StepKey>("sections")
  const [selected, setSelected] = React.useState(0)
  const [problems, setProblems] = React.useState<FieldProblem[]>([])
  const [check, setCheck] = React.useState<Check>({ state: "ok", sections: (policy.sections || []).length, hash: policy.content_hash || null })
  const [save, setSave] = React.useState<Save>({ state: "clean", at: policy.updated_at || null })
  const [leaving, setLeaving] = React.useState<string | null>(null)
  const seq = React.useRef(0)
  const timer = React.useRef<ReturnType<typeof setTimeout> | undefined>(undefined)
  const saving = React.useRef(false)
  const dirty = !sameValue(saved, value)
  const dirtyRef = React.useRef(dirty)
  dirtyRef.current = dirty
  const policyRef = React.useRef(policy)
  policyRef.current = policy
  const valueRef = React.useRef(value)
  valueRef.current = value

  const runCheck = React.useCallback(
    async (v: PolicyValue) => {
      const my = ++seq.current
      setCheck({ state: "pending" })
      try {
        const res = await api.validatePolicy(version, { yaml: yamlOf(policyRef.current, v) })
        if (my !== seq.current) return
        setProblems([])
        setCheck({ state: "ok", sections: (res.sections || []).length, hash: res.content_hash || null })
      } catch (e) {
        if (my !== seq.current) return
        if (e instanceof ApiError && e.status === 422) {
          const list = problemsOf(e)
          setProblems(list)
          setCheck({ state: "bad", count: list.length })
        } else setCheck({ state: "unknown", reason: describeError(e) })
      }
    },
    [version],
  )

  const set = (v: PolicyValue) => {
    if (readOnly) return
    setValue(v)
    seq.current++
    const d = !sameValue(saved, v)
    setSave(d ? { state: "dirty" } : { state: "clean", at: policy.updated_at || null })
    setCheck({ state: "pending" })
    clearTimeout(timer.current)
    timer.current = setTimeout(() => runCheck(v), CHECK_MS)
  }

  const doSave = React.useCallback(async () => {
    if (readOnly || saving.current) return
    const v = valueRef.current
    saving.current = true
    clearTimeout(timer.current)
    ++seq.current
    setSave({ state: "saving" })
    setCheck({ state: "pending" })
    try {
      const p = await api.updatePolicy(version, { yaml: yamlOf(policyRef.current, v) })
      const nv = valueOf(p)
      setSaved(nv)
      if (sameValue(valueRef.current, v)) setValue(nv)
      setProblems([])
      setCheck({ state: "ok", sections: (p.sections || []).length, hash: p.content_hash || null })
      setSave({ state: "saved", at: p.updated_at || new Date().toISOString() })
      invalidatePolicy(version)
      loadPolicies().catch(() => null)
      onSaved(p)
      toast(`Saved ${version}.`, { timeout: 2500 })
    } catch (e) {
      if (e instanceof ApiError && e.status === 422) {
        const list = problemsOf(e)
        setProblems(list)
        setCheck({ state: "bad", count: list.length })
        setSave({ state: "error", message: "Not saved: fix the problems first." })
        setStep(stepOfLoc(list[0]?.loc || []))
      } else {
        setCheck({ state: "unknown", reason: describeError(e) })
        setSave({ state: "error", message: `Not saved: ${describeError(e)}` })
      }
    } finally {
      saving.current = false
    }
  }, [version, onSaved, readOnly])

  const revert = () => {
    seq.current++
    clearTimeout(timer.current)
    setValue(saved)
    setProblems([])
    setSave({ state: "clean", at: policy.updated_at || null })
    runCheck(saved)
  }

  React.useEffect(() => {
    if (readOnly) return
    const onKey = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && !e.altKey && e.key.toLowerCase() === "s") {
        e.preventDefault()
        doSave()
      }
    }
    const onUnload = (e: BeforeUnloadEvent) => {
      if (dirtyRef.current) e.preventDefault()
    }
    document.addEventListener("keydown", onKey)
    window.addEventListener("beforeunload", onUnload)
    return () => {
      document.removeEventListener("keydown", onKey)
      window.removeEventListener("beforeunload", onUnload)
    }
  }, [doSave, readOnly])

  React.useEffect(() => {
    if (readOnly) return
    setLeaveGuard((next) => {
      if (!dirtyRef.current) return true
      setLeaving(next)
      return false
    })
    return () => {
      setLeaveGuard(null)
      clearTimeout(timer.current)
      seq.current++
    }
  }, [readOnly])

  const goTo = (loc: Array<string | number>) => {
    const s = stepOfLoc(loc)
    if (s === "sections" && typeof loc[1] === "number") setSelected(loc[1])
    setStep(s)
  }

  const counts: Record<StepKey, number> = { basics: 0, sections: 0, decision: 0, edge: 0, review: 0 }
  for (const p of problems) counts[stepOfLoc(p.loc)]++
  const at = STEPS.findIndex((s) => s.key === step)
  const props: StepProps = { policy, value, set, problems, ro: readOnly }

  return (
    <div className="grid gap-4" data-slot="visual-editor" data-step={step}>
      <div className="flex flex-wrap items-center gap-x-4 gap-y-2 rounded-xl border bg-card px-3 py-2">
        <ol aria-label="Editor steps" className="flex flex-wrap items-center gap-1">
          {STEPS.map((s, k) => {
            const on = s.key === step
            const n = s.key === "review" ? problems.length : counts[s.key]
            return (
              <li key={s.key} className="flex items-center">
                {k ? <span aria-hidden="true" className="mx-1 h-px w-4 bg-border" /> : null}
                <button
                  type="button"
                  data-step-key={s.key}
                  aria-current={on ? "step" : undefined}
                  onClick={() => setStep(s.key)}
                  title={s.blurb}
                  className={cn("flex items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-[13px] hover:bg-accent/60", on && "bg-accent font-semibold")}
                >
                  <span className={cn("inline-flex size-5 items-center justify-center rounded-full border text-[11px] font-semibold", on ? "border-primary bg-primary text-primary-foreground" : "border-muted-foreground/40")}>
                    {String.fromCharCode(65 + k)}
                  </span>
                  {s.title}
                  {n ? <span className="rounded-full bg-danger px-1.5 text-[10px] leading-4 font-semibold text-background">{n}</span> : null}
                </button>
              </li>
            )
          })}
        </ol>
        {readOnly ? null : (
          <div className="ml-auto flex items-center gap-3">
            <CheckStatus check={check} />
            <span className="h-4 w-px bg-border" />
            <SaveStatus save={save} />
            <Button type="button" variant="ghost" size="xs" onClick={revert} disabled={!dirty && !problems.length}>
              Revert
            </Button>
            <Button type="button" size="xs" onClick={doSave} disabled={save.state === "saving"} aria-keyshortcuts="Control+S">
              {save.state === "saving" ? <Spinner className="size-3" /> : null}
              Save
              <Kbd className="h-4 bg-primary-foreground/15 px-1 text-[10px] text-primary-foreground">Ctrl S</Kbd>
            </Button>
          </div>
        )}
      </div>

      <div className="min-h-[24rem]">
        {step === "basics" ? <BasicsStep {...props} /> : null}
        {step === "sections" ? <SectionsStep {...props} selected={selected} setSelected={setSelected} /> : null}
        {step === "decision" ? <DecisionStep {...props} /> : null}
        {step === "edge" ? <EdgeStep {...props} /> : null}
        {step === "review" ? <ReviewStep {...props} saved={saved} goTo={goTo} check={check} /> : null}
      </div>

      <div className="flex items-center justify-between border-t pt-3">
        <Button type="button" variant="outline" size="sm" disabled={at === 0} onClick={() => setStep(STEPS[at - 1].key)}>
          <ArrowLeft /> {at > 0 ? STEPS[at - 1].title : "Back"}
        </Button>
        {at < STEPS.length - 1 ? (
          <Button type="button" variant="outline" size="sm" onClick={() => setStep(STEPS[at + 1].key)}>
            {STEPS[at + 1].title} <ArrowRight />
          </Button>
        ) : readOnly ? null : dirty ? (
          <Button type="button" size="sm" onClick={doSave}>
            Save draft
          </Button>
        ) : (
          <Button type="button" size="sm" onClick={() => navigate(policyHref(version, "diff"))}>
            Next: compare with {policy.parent_version || "parent"} <ArrowRight />
          </Button>
        )}
      </div>

      <AlertDialog open={leaving !== null} onOpenChange={(o) => !o && setLeaving(null)}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Leave without saving?</AlertDialogTitle>
            <AlertDialogDescription>{version} has unsaved changes. Leaving drops them; the saved draft stays as it was.</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Keep editing</AlertDialogCancel>
            <AlertDialogAction
              variant="destructive"
              onClick={() => {
                const next = leaving
                dirtyRef.current = false
                setLeaving(null)
                if (next) navigate(next)
              }}
            >
              Discard changes
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  )
}
