import * as React from "react"
import { RadioGroup as RadioGroupPrimitive } from "radix-ui"
import { Clock3 } from "lucide-react"
import { Button } from "@/components/ui/button"
import { Kbd } from "@/components/ui/kbd"
import { Label } from "@/components/ui/label"
import { Spinner } from "@/components/ui/spinner"
import { Textarea } from "@/components/ui/textarea"
import { KbdHint } from "@/components/app/kbd-hint"
import { sectionTone } from "@/components/app/section-chip"
import { VerdictBadge } from "@/components/app/verdict-badge"
import { useTopics } from "@/hooks/use-store"
import { errorCode, type Json } from "@/lib/api"
import { conflictText, RELOAD_CODES } from "@/lib/conflicts"
import { isPending, submitReview } from "@/lib/decide"
import { absTime, LABEL_KEYS, LABEL_TEXT, LABELS, relTime, type Label as LabelName } from "@/lib/format"
import { cn } from "@/lib/utils"
import type { CaseModel } from "./case-model"

export interface DecisionHandle {
  choose: (decision: string, opts?: { focusNote?: boolean }) => void
  focusNote: () => void
  submit: () => void
}

interface Refusal {
  text: string
  reload: boolean
}

const sameSet = (a: string[], b: string[]) => a.length === b.length && a.every((x) => b.includes(x))

export function DecisionPanel({
  model,
  policy,
  initial,
  handleRef,
  onReviewed,
  onReload,
}: {
  model: CaseModel
  policy: Json
  initial: string | null
  handleRef: React.Ref<DecisionHandle>
  onReviewed: (review: Json, decision: string) => void
  onReload: () => void
}) {
  useTopics("queue-row")
  const r = model.result
  const latest: Json = model.detail.review
  const label: string = r?.label || ""
  const [decision, setDecision] = React.useState<string>(initial || label)
  const [sections, setSections] = React.useState<string[]>(r?.policy_sections || [])
  const [note, setNote] = React.useState("")
  const [refusal, setRefusal] = React.useState<Refusal | null>(null)
  const [busy, setBusy] = React.useState(false)
  const formRef = React.useRef<HTMLFormElement>(null)
  const noteRef = React.useRef<HTMLTextAreaElement>(null)
  const pending = isPending(model.jobId)
  const overturn = Boolean(r) && decision !== label
  const options: Json[] = policy?.sections || []

  const choose = React.useCallback(
    (d: string, { focusNote = true }: { focusNote?: boolean } = {}) => {
      if (!LABELS.includes(d as LabelName)) return
      setDecision(d)
      setRefusal(null)
      if (d === "VIOLATING" && !sections.length) setSections(r?.policy_sections || [])
      if (focusNote) requestAnimationFrame(() => noteRef.current?.focus({ preventScroll: false }))
    },
    [r, sections.length],
  )
  React.useImperativeHandle(
    handleRef,
    () => ({
      choose,
      focusNote: () => noteRef.current?.focus(),
      submit: () => formRef.current?.requestSubmit(),
    }),
    [choose],
  )

  if (!r) {
    return (
      <div data-slot="decision" className="border-t px-4 py-3 text-sm text-muted-foreground lg:px-5">
        Nothing to review until the posting has a current label.
      </div>
    )
  }

  const submit = async (e: React.FormEvent) => {
    e.preventDefault()
    if (busy || pending) return
    const chosen = decision === "ALLOWED" ? [] : sections
    const text = note.trim()
    if (overturn && !text) {
      setRefusal({ text: `Add a reason for overturning ${LABEL_TEXT[label]} to ${LABEL_TEXT[decision]}: overturns feed the quality metrics and the next policy version.`, reload: false })
      noteRef.current?.focus()
      return
    }
    if (decision === "VIOLATING" && !chosen.length) {
      setRefusal({ text: "Pick at least one section for a Violating decision: the section is what the employer is told they broke.", reload: false })
      return
    }
    setBusy(true)
    setRefusal(null)
    try {
      const review = await submitReview(
        model.jobId,
        { decision, sections: chosen, note: text, label_id: r.label_id, content_hash: model.detail.content_hash },
        { label },
      )
      setNote("")
      onReviewed(review, decision)
    } catch (ex) {
      const code = errorCode(ex)
      setRefusal({ text: conflictText(ex), reload: Boolean(code && RELOAD_CODES.has(code)) })
    } finally {
      setBusy(false)
    }
  }

  const sectionsChanged = decision !== "ALLOWED" && !sameSet(sections, r.policy_sections || [])
  return (
    <form
      ref={formRef}
      data-form="review"
      data-mode={overturn ? "overturn" : "confirm"}
      noValidate
      onSubmit={submit}
      onKeyDown={(e) => {
        if (e.key === "Escape" && e.target instanceof HTMLTextAreaElement) {
          e.preventDefault()
          e.currentTarget.ownerDocument.defaultView?.getSelection()?.removeAllRanges()
          e.target.blur()
        }
      }}
      aria-labelledby="review-title"
      className="grid shrink-0 gap-2.5 border-t bg-background px-4 pt-3 pb-3.5 lg:px-5"
    >
      <div className="flex items-baseline justify-between gap-3">
        <h2 id="review-title" className="text-sm font-semibold">
          Your review
        </h2>
        {latest ? (
          <span data-slot="latest-review" className="truncate text-xs text-muted-foreground" title={absTime(latest.created_at)}>
            {latest.outcome === "overturned" ? `Overturned to ${LABEL_TEXT[latest.decision]}` : "Confirmed"} by {latest.reviewer} {relTime(latest.created_at)}
          </span>
        ) : (
          <span className="text-xs text-muted-foreground">Not reviewed yet</span>
        )}
      </div>

      <RadioGroupPrimitive.Root
        value={decision}
        onValueChange={(v) => choose(v, { focusNote: v !== label })}
        aria-label="Decision"
        className="grid grid-cols-3 gap-1.5 pt-1"
        disabled={pending}
      >
        {LABELS.map((l) => {
          const on = decision === l
          return (
            <RadioGroupPrimitive.Item
              key={l}
              value={l}
              aria-label={`${LABEL_TEXT[l]}${l === label ? " (the agent's label)" : ""}`}
              className={cn(
                "relative flex h-9 min-w-0 items-center gap-1.5 rounded-md border px-2 text-left transition-colors outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-1 focus-visible:ring-offset-background disabled:opacity-60",
                on ? "border-brand bg-brand-soft shadow-[inset_0_0_0_1px_var(--brand)]" : "hover:bg-muted/60",
              )}
            >
              {l === label ? (
                <span className={cn("absolute -top-2 right-1.5 rounded-sm px-1 text-[10px] leading-4", on ? "bg-brand text-brand-foreground" : "bg-background text-muted-foreground")}>
                  agent
                </span>
              ) : null}
              <Kbd className={cn("h-4 min-w-4 shrink-0 text-[10px]", on && "bg-background")}>{LABEL_KEYS[l]}</Kbd>
              <VerdictBadge label={l} size="sm" className="max-w-full min-w-0" />
            </RadioGroupPrimitive.Item>
          )
        })}
      </RadioGroupPrimitive.Root>

      {decision !== "ALLOWED" && options.length ? (
        <fieldset className="flex flex-wrap items-center gap-x-2 gap-y-1.5" disabled={pending}>
          <legend className="sr-only">Sections{decision === "VIOLATING" ? ", at least one" : ""}</legend>
          <span aria-hidden="true" className="text-xs text-muted-foreground">
            Sections{decision === "VIOLATING" ? <span className="text-foreground"> · at least one</span> : null}
          </span>
          <div className="flex flex-wrap gap-1">
            {options.map((s: Json) => {
              const on = sections.includes(s.id)
              const tone = sectionTone(s.id)
              return (
                <button
                  key={s.id}
                  type="button"
                  role="checkbox"
                  aria-checked={on}
                  data-section-option={s.id}
                  aria-label={`${s.id} ${s.title}`}
                  title={`${s.id} ${s.title}${(r.policy_sections || []).includes(s.id) ? " (cited by the agent)" : ""}`}
                  onClick={() => {
                    setRefusal(null)
                    setSections((cur) => (cur.includes(s.id) ? cur.filter((x) => x !== s.id) : [...cur, s.id]))
                  }}
                  className={cn(
                    "inline-flex h-6 items-center rounded-[5px] border px-1.5 font-mono text-[11px] font-medium tnum transition-colors focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none",
                    on ? cn(tone.bg, tone.text, "border-transparent") : "border-dashed text-muted-foreground hover:bg-muted",
                  )}
                >
                  {s.id}
                </button>
              )
            })}
          </div>
          {sectionsChanged ? (
            <button type="button" className="ml-auto text-xs text-muted-foreground underline-offset-2 hover:text-foreground hover:underline" onClick={() => setSections(r.policy_sections || [])}>
              Use the agent's
            </button>
          ) : null}
        </fieldset>
      ) : null}

      <div className="grid gap-1.5">
        <Label htmlFor="review-note" className="justify-between text-xs font-normal text-muted-foreground">
          <span>
            Note{overturn ? <span className="font-medium text-foreground"> · required to overturn</span> : " · optional"}
          </span>
          <KbdHint keys={["r"]} label="" />
        </Label>
        <Textarea
          ref={noteRef}
          id="review-note"
          name="note"
          rows={2}
          value={note}
          disabled={pending}
          aria-invalid={refusal && overturn && !note.trim() ? true : undefined}
          aria-keyshortcuts="r"
          onChange={(e) => {
            setNote(e.target.value)
            if (refusal && !refusal.reload) setRefusal(null)
          }}
          placeholder={overturn ? `Why ${LABEL_TEXT[label]} is wrong and ${LABEL_TEXT[decision]} is right` : "Anything worth recording (optional)"}
          className="min-h-[2.75rem] resize-none py-1.5 text-[13px]"
        />
      </div>

      {refusal ? (
        <p role="alert" data-slot="refusal" className="text-[13px] leading-snug text-danger">
          {refusal.text}
          {refusal.reload ? (
            <>
              {" "}
              <button type="button" data-action="reload-case" onClick={onReload} className="font-medium underline underline-offset-2">
                Reload the case
              </button>
            </>
          ) : null}
        </p>
      ) : null}

      {pending ? (
        <p data-slot="pending" role="status" className="flex items-center gap-1.5 text-[13px] text-muted-foreground italic">
          <Clock3 className="size-3.5" aria-hidden="true" />
          Confirmed {LABEL_TEXT[label]}, sent when the undo window closes. Press <Kbd>u</Kbd> to undo.
        </p>
      ) : null}

      <div className="flex items-center gap-3">
        <Button type="submit" size="sm" disabled={busy || pending} className="min-w-0">
          {busy ? <Spinner /> : null}
          <span className="truncate">{overturn ? `Overturn to ${LABEL_TEXT[decision]}` : `Confirm ${LABEL_TEXT[label]}`}</span>
        </Button>
        <KbdHint keys={["Ctrl", "Enter"]} label="submit" />
      </div>
    </form>
  )
}
