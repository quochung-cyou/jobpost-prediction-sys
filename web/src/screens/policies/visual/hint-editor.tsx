import * as React from "react"
import { Code2, Trash2, X } from "lucide-react"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { Switch } from "@/components/ui/switch"
import { Textarea } from "@/components/ui/textarea"
import { cn } from "@/lib/utils"
import { formReady, hintForm, hintPattern, type HintForm } from "./model"
import { RegexView } from "./regex-view"

export function ChipInput({
  values,
  onChange,
  placeholder,
  label,
  disabled,
}: {
  values: string[]
  onChange: (v: string[]) => void
  placeholder: string
  label: string
  disabled?: boolean
}) {
  const [draft, setDraft] = React.useState("")
  const add = (raw: string) => {
    const parts = raw.split(/[,\n]/).map((x) => x.trim()).filter(Boolean)
    if (!parts.length) return
    const seen = new Set(values.map((v) => v.toLowerCase()))
    onChange([...values, ...parts.filter((p) => !seen.has(p.toLowerCase()))])
    setDraft("")
  }
  return (
    <div
      data-slot="chip-input"
      aria-label={label}
      role="group"
      className={cn(
        "flex min-h-9 flex-wrap items-center gap-1 rounded-md border border-input bg-background px-1.5 py-1 shadow-xs focus-within:border-ring focus-within:ring-[3px] focus-within:ring-ring/50",
        disabled && "opacity-70",
      )}
    >
      {values.map((v, i) => (
        <span key={`${v}-${i}`} data-chip={v} className="inline-flex h-6 items-center gap-1 rounded bg-hint/12 pr-0.5 pl-1.5 text-[12px] font-medium ring-1 ring-hint/25">
          {v}
          {disabled ? null : (
            <button
              type="button"
              aria-label={`Remove ${v}`}
              onClick={() => onChange(values.filter((_, j) => j !== i))}
              className="rounded-sm p-0.5 text-muted-foreground hover:bg-background hover:text-foreground"
            >
              <X className="size-3" />
            </button>
          )}
        </span>
      ))}
      {disabled ? null : (
        <input
          value={draft}
          aria-label={`Add to ${label}`}
          placeholder={values.length ? "add another…" : placeholder}
          onChange={(e) => {
            const v = e.target.value
            if (/[,\n]/.test(v)) add(v)
            else setDraft(v)
          }}
          onKeyDown={(e) => {
            if (e.key === "Enter") {
              e.preventDefault()
              add(draft)
            } else if (e.key === "Backspace" && !draft && values.length) onChange(values.slice(0, -1))
          }}
          onBlur={() => add(draft)}
          onPaste={(e) => {
            const t = e.clipboardData.getData("text")
            if (/[,\n]/.test(t)) {
              e.preventDefault()
              add(draft + t)
            }
          }}
          className="h-6 min-w-32 flex-1 bg-transparent px-1 text-[13px] outline-none placeholder:text-muted-foreground"
        />
      )}
    </div>
  )
}

const KIND_TEXT: Record<HintForm["kind"], string> = {
  phrases: "Any of these words",
  near: "A word near another",
  pattern: "Pattern (advanced)",
}

function convert(form: HintForm, kind: HintForm["kind"]): HintForm {
  if (kind === form.kind) return form
  const words = form.kind === "phrases" ? form.phrases : form.kind === "near" ? [...form.first, ...form.second] : []
  if (kind === "phrases") return { kind, phrases: words, whole: true }
  if (kind === "near") return { kind, first: form.kind === "near" ? form.first : words, second: form.kind === "near" ? form.second : [], within: 40 }
  return { kind, pattern: hintPattern(form) }
}

export function HintEditor({
  index,
  pattern,
  onChange,
  onRemove,
  problem,
  catches,
  disabled,
  tone,
}: {
  index: number
  pattern: string
  onChange: (p: string) => void
  onRemove: () => void
  problem?: string | null
  catches?: string[] | null
  disabled?: boolean
  tone: string
}) {
  const [local, setLocal] = React.useState<HintForm>(() => (pattern ? hintForm(pattern) : { kind: "phrases", phrases: [], whole: true }))
  const [showSource, setShowSource] = React.useState(false)
  React.useEffect(() => {
    if (formReady(local) && hintPattern(local) === pattern) return
    if (!formReady(local) && pattern === "") return
    setLocal(hintForm(pattern))
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pattern])
  const set = (f: HintForm) => {
    setLocal(f)
    onChange(formReady(f) ? hintPattern(f) : "")
  }

  return (
    <div
      data-slot="hint"
      data-hint-index={index}
      data-kind={local.kind}
      className={cn("grid gap-2 rounded-lg border bg-card p-3", problem && "border-danger/60 bg-danger-soft/40")}
    >
      <div className="flex flex-wrap items-center gap-2">
        <span className={cn("inline-flex size-5 items-center justify-center rounded-full text-[10px] font-semibold text-background", tone)}>{index + 1}</span>
        <Select value={local.kind} onValueChange={(k) => set(convert(local, k as HintForm["kind"]))} disabled={disabled}>
          <SelectTrigger size="sm" className="h-7 w-52 text-[13px]" aria-label={`Hint ${index + 1} kind`}>
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            {(Object.keys(KIND_TEXT) as HintForm["kind"][]).map((k) => (
              <SelectItem key={k} value={k}>
                {KIND_TEXT[k]}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        <span className="text-xs text-muted-foreground">
          {local.kind === "phrases"
            ? "matches when the posting contains any of them"
            : local.kind === "near"
              ? "matches when a word of the first list is followed by one of the second in the same sentence"
              : "a regular expression, case-insensitive"}
        </span>
        <span className="ml-auto flex items-center gap-1">
          <Button
            type="button"
            variant="ghost"
            size="xs"
            title={showSource ? "Hide the pattern" : "Show the pattern"}
            aria-pressed={showSource}
            aria-label={`Hint ${index + 1} pattern source`}
            onClick={() => setShowSource((s) => !s)}
          >
            <Code2 /> {local.kind === "pattern" ? (showSource ? "Done" : disabled ? "Pattern" : "Edit pattern") : showSource ? "Hide pattern" : "Pattern"}
          </Button>
          {disabled ? null : (
            <Button type="button" variant="ghost" size="icon-xs" aria-label={`Remove hint ${index + 1}`} onClick={onRemove}>
              <Trash2 />
            </Button>
          )}
        </span>
      </div>

      {local.kind === "phrases" ? (
        <div className="grid gap-1.5">
          <ChipInput
            label={`Hint ${index + 1} words`}
            values={local.phrases}
            onChange={(phrases) => set({ ...local, phrases })}
            placeholder='Type a word or phrase and press Enter, e.g. "starter kit"'
            disabled={disabled}
          />
          <label className="flex w-fit items-center gap-2 text-xs text-muted-foreground">
            <Switch checked={local.whole} onCheckedChange={(whole) => set({ ...local, whole })} disabled={disabled} aria-label="Whole words only" />
            Whole words only <span className="text-muted-foreground/70">(off: “kit” also matches inside “toolkit”)</span>
          </label>
        </div>
      ) : local.kind === "near" ? (
        <div className="grid items-center gap-2 sm:grid-cols-[1fr_auto_1fr]">
          <ChipInput label={`Hint ${index + 1} first words`} values={local.first} onChange={(first) => set({ ...local, first })} placeholder="e.g. pay, buy" disabled={disabled} />
          <span className="flex items-center gap-1.5 text-xs whitespace-nowrap text-muted-foreground">
            then within
            <Input
              type="number"
              min={1}
              max={500}
              value={local.within}
              disabled={disabled}
              aria-label={`Hint ${index + 1} distance`}
              onChange={(e) => set({ ...local, within: Math.max(1, Math.min(500, Number(e.target.value) || 1)) })}
              className="h-7 w-16 px-2 text-[13px]"
            />
            characters
          </span>
          <ChipInput label={`Hint ${index + 1} second words`} values={local.second} onChange={(second) => set({ ...local, second })} placeholder="e.g. starter kit" disabled={disabled} />
        </div>
      ) : (
        <div className="grid gap-2">
          {local.pattern.trim() ? (
            <div className="rounded-md bg-muted/40 p-2">
              <p className="mb-1.5 text-[10px] font-medium tracking-wide text-muted-foreground uppercase">Matches</p>
              <RegexView pattern={local.pattern} />
            </div>
          ) : null}
          {showSource || !local.pattern.trim() ? (
          <Textarea
            value={local.pattern}
            disabled={disabled}
            spellCheck={false}
            aria-label={`Hint ${index + 1} pattern`}
            onChange={(e) => set({ kind: "pattern", pattern: e.target.value })}
            className="min-h-14 font-mono text-xs"
            rows={2}
          />
          ) : null}
        </div>
      )}

      {showSource && local.kind !== "pattern" ? <code className="rounded bg-muted px-2 py-1 font-mono text-[11px] break-all text-muted-foreground">{hintPattern(local)}</code> : null}
      {problem ? (
        <p role="alert" className="text-xs font-medium text-danger">
          {problem}
        </p>
      ) : null}
      {catches ? (
        <p data-slot="hint-catches" className="text-xs text-muted-foreground">
          {catches.length ? (
            <>
              On the test text it catches{" "}
              {catches.slice(0, 6).map((c, i) => (
                <mark key={i} className="mx-0.5 rounded bg-hint/20 px-1 text-foreground">
                  {c}
                </mark>
              ))}
              {catches.length > 6 ? ` +${catches.length - 6} more` : null}
            </>
          ) : (
            "Catches nothing in the test text."
          )}
        </p>
      ) : null}
    </div>
  )
}
