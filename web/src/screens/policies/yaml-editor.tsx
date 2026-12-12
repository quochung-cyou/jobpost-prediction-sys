import * as React from "react"
import { sectionTone } from "@/components/app/section-chip"
import { cn } from "@/lib/utils"
import type { Problem } from "./logic"
import { tokenize, type Token } from "./yaml-tokens"

const INDENT = "  "

export interface EditorHandle {
  value: () => string
  setValue: (text: string) => void
  focusLine: (line: number) => void
  focus: () => void
}

const TOKEN_CLASS: Record<string, string> = {
  key: "text-foreground font-medium",
  punct: "text-muted-foreground",
  text: "text-foreground",
  string: "text-foreground",
  literal: "text-muted-foreground italic",
  comment: "text-muted-foreground italic",
  pattern: "text-foreground/85",
  space: "",
}

const VERDICT_CLASS: Record<string, string> = {
  VIOLATING: "text-violating font-medium",
  NEEDS_REVIEW: "text-review font-medium",
  ALLOWED: "text-allowed font-medium",
}

function TokenSpan({ t }: { t: Token }) {
  if (t.kind === "section") return <span className={cn("font-medium", sectionTone(t.text).text)}>{t.text}</span>
  if (t.kind === "verdict") return <span className={VERDICT_CLASS[t.text]}>{t.text}</span>
  const cls = TOKEN_CLASS[t.kind]
  return cls ? <span className={cls}>{t.text}</span> : <>{t.text}</>
}

function insertText(ta: HTMLTextAreaElement, text: string): void {
  ta.focus()
  let done = false
  try {
    done = document.execCommand("insertText", false, text)
  } catch {
    done = false
  }
  if (!done) {
    ta.setRangeText(text, ta.selectionStart, ta.selectionEnd, "end")
    ta.dispatchEvent(new Event("input", { bubbles: true }))
  }
}

function indent(ta: HTMLTextAreaElement, outdent: boolean): void {
  const { selectionStart: s, selectionEnd: e, value: v } = ta
  if (!outdent && s === e) {
    insertText(ta, INDENT)
    return
  }
  const lineStart = v.lastIndexOf("\n", s - 1) + 1
  const last = e > s && v[e - 1] === "\n" ? e - 1 : e
  const lineEnd = v.indexOf("\n", last)
  const end = lineEnd < 0 ? v.length : lineEnd
  const lines = v.slice(lineStart, end).split("\n")
  const next = lines.map((l) => (outdent ? l.replace(/^ {1,2}/, "") : INDENT + l))
  const before = lines.join("\n")
  const after = next.join("\n")
  if (before === after) return
  const firstShift = next[0].length - lines[0].length
  ta.setSelectionRange(lineStart, end)
  insertText(ta, after)
  const start = s === lineStart && s !== e ? s : Math.max(lineStart, s + firstShift)
  ta.setSelectionRange(start, s === e ? start : e + after.length - before.length)
}

function caretOf(ta: HTMLTextAreaElement): { line: number; col: number; selected: number } {
  const v = ta.value
  const at = ta.selectionDirection === "backward" ? ta.selectionStart : ta.selectionEnd
  const before = v.slice(0, at)
  const line = before.split("\n").length
  const col = at - (before.lastIndexOf("\n") + 1) + 1
  return { line, col, selected: Math.abs(ta.selectionEnd - ta.selectionStart) }
}

export function YamlEditor({
  initial,
  problems,
  stale,
  label = "Policy YAML",
  fileName,
  dirty,
  status,
  actions,
  onInput,
  editorRef,
  panel,
  readOnly = false,
  className,
}: {
  initial: string
  problems: Problem[]
  stale: boolean
  label?: string
  fileName: string
  dirty: boolean
  status?: React.ReactNode
  actions?: React.ReactNode
  onInput: (text: string) => void
  editorRef?: React.Ref<EditorHandle>
  panel?: React.ReactNode
  readOnly?: boolean
  className?: string
}) {
  const taRef = React.useRef<HTMLTextAreaElement>(null)
  const backRef = React.useRef<HTMLDivElement>(null)
  const gutterRef = React.useRef<HTMLDivElement>(null)
  const frameRef = React.useRef<HTMLDivElement>(null)
  const [text, setText] = React.useState(initial)
  const [caret, setCaret] = React.useState({ line: 1, col: 1, selected: 0 })
  const [focused, setFocused] = React.useState(false)
  const onInputRef = React.useRef(onInput)
  onInputRef.current = onInput

  const sync = React.useCallback(() => {
    const ta = taRef.current
    if (!ta) return
    if (backRef.current) backRef.current.style.transform = `translate(${-ta.scrollLeft}px, ${-ta.scrollTop}px)`
    if (gutterRef.current) gutterRef.current.style.transform = `translateY(${-ta.scrollTop}px)`
  }, [])

  React.useImperativeHandle(
    editorRef,
    () => ({
      value: () => taRef.current?.value ?? "",
      setValue: (v: string) => {
        const ta = taRef.current
        if (!ta) return
        ta.value = v
        setText(v)
      },
      focus: () => taRef.current?.focus(),
      focusLine: (line: number) => {
        const ta = taRef.current
        if (!ta) return
        const lines = ta.value.split("\n")
        const start = lines.slice(0, line - 1).reduce((a, l) => a + l.length + 1, 0)
        ta.focus()
        ta.setSelectionRange(start, start + (lines[line - 1] || "").length)
        const lh = parseFloat(getComputedStyle(ta).lineHeight) || 20
        ta.scrollTop = Math.max(0, (line - 4) * lh)
        setCaret(caretOf(ta))
        sync()
      },
    }),
    [sync],
  )

  React.useEffect(() => {
    const ta = taRef.current!
    const onIn = () => {
      setText(ta.value)
      setCaret(caretOf(ta))
      onInputRef.current(ta.value)
    }
    const onSel = () => {
      if (document.activeElement === ta) setCaret(caretOf(ta))
    }
    ta.addEventListener("input", onIn)
    document.addEventListener("selectionchange", onSel)
    return () => {
      ta.removeEventListener("input", onIn)
      document.removeEventListener("selectionchange", onSel)
    }
  }, [])

  React.useLayoutEffect(sync, [text, sync])

  const lines = React.useMemo(() => tokenize(text), [text])
  const byLine = React.useMemo(() => {
    const m = new Map<number, string[]>()
    for (const p of problems) {
      if (!p.line) continue
      if (!m.has(p.line)) m.set(p.line, [])
      m.get(p.line)!.push(p.message)
    }
    return m
  }, [problems])

  const onKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Escape") {
      e.preventDefault()
      e.stopPropagation()
      frameRef.current?.focus()
      return
    }
    if (e.key === "Tab" && !readOnly && !e.ctrlKey && !e.metaKey && !e.altKey) {
      e.preventDefault()
      indent(e.currentTarget, e.shiftKey)
    }
  }

  const errorCount = problems.length
  return (
    <section
      ref={frameRef}
      tabIndex={-1}
      aria-label={`${label} editor`}
      data-slot="yaml-editor"
      data-stale={stale || undefined}
      className={cn(
        "flex min-h-0 flex-col overflow-hidden rounded-lg border bg-background outline-none focus-visible:ring-[3px] focus-visible:ring-ring/40",
        className,
      )}
    >
      <div className="flex min-h-11 flex-wrap items-center gap-x-3 gap-y-1 border-b bg-muted/40 px-3 py-1.5">
        <div className="flex min-w-0 items-center gap-2">
          <span className="font-mono text-[13px] font-medium">{fileName}</span>
          <span
            data-slot="dirty-mark"
            aria-hidden={!dirty}
            title={dirty ? "Unsaved changes" : undefined}
            className={cn("size-2 rounded-full transition-opacity", dirty ? "bg-foreground opacity-100" : "opacity-0")}
          />
          {dirty ? <span className="sr-only">unsaved changes</span> : null}
        </div>
        <div className="ml-auto flex items-center gap-3">
          {status}
          {actions}
        </div>
      </div>
      <div className="relative flex min-h-0 flex-1 font-mono text-[13px] leading-5">
        <div aria-hidden="true" className="relative w-12 shrink-0 overflow-hidden border-r bg-muted/40 select-none" data-slot="gutter">
          <div ref={gutterRef} className="py-2 will-change-transform">
            {lines.map((_, i) => {
              const n = i + 1
              const bad = byLine.has(n)
              return (
                <div
                  key={n}
                  data-line={n}
                  data-error={bad || undefined}
                  className={cn(
                    "relative h-5 pr-2.5 text-right tnum text-muted-foreground",
                    focused && caret.line === n && "text-foreground",
                    bad && "font-semibold text-danger",
                  )}
                >
                  {bad ? <span className={cn("absolute top-1/2 left-1.5 size-1.5 -translate-y-1/2 rounded-full bg-danger", stale && "opacity-40")} /> : null}
                  {n}
                </div>
              )
            })}
          </div>
        </div>
        <div className="relative min-w-0 flex-1 overflow-hidden">
          <div aria-hidden="true" className="pointer-events-none absolute inset-0 overflow-hidden">
            <div ref={backRef} className="w-max min-w-full py-2 will-change-transform">
              {lines.map((toks, i) => {
                const n = i + 1
                const msgs = byLine.get(n)
                return (
                  <div
                    key={n}
                    data-line={n}
                    className={cn(
                      "h-5 px-3 whitespace-pre",
                      focused && caret.line === n && !msgs && "bg-muted/70",
                      msgs && "bg-danger-soft",
                    )}
                  >
                    {toks.length ? toks.map((t, j) => <TokenSpan key={j} t={t} />) : " "}
                    {msgs ? (
                      <span
                        data-slot="line-message"
                        className={cn("ml-6 font-sans text-xs text-danger", stale && "line-through decoration-danger/70 opacity-70")}
                      >
                        {msgs.join(" · ")}
                      </span>
                    ) : null}
                  </div>
                )
              })}
            </div>
          </div>
          <textarea
            ref={taRef}
            defaultValue={initial}
            aria-label={label}
            aria-invalid={errorCount ? true : undefined}
            aria-describedby="yaml-editor-status"
            spellCheck={false}
            autoCapitalize="off"
            autoComplete="off"
            autoCorrect="off"
            wrap="off"
            readOnly={readOnly}
            onScroll={sync}
            onKeyDown={onKeyDown}
            onFocus={() => setFocused(true)}
            onBlur={() => setFocused(false)}
            className="absolute inset-0 h-full w-full resize-none overflow-auto bg-transparent px-3 py-2 font-mono text-[13px] leading-5 whitespace-pre text-transparent caret-foreground outline-none selection:bg-brand/25 [tab-size:2]"
          />
        </div>
      </div>
      {panel}
      <div
        id="yaml-editor-status"
        className="flex flex-wrap items-center gap-x-4 gap-y-1 border-t bg-muted/40 px-3 py-1 text-[11px] text-muted-foreground"
      >
        <span className="font-mono tnum" data-slot="caret">
          Ln {caret.line}, Col {caret.col}
          {caret.selected ? ` (${caret.selected} selected)` : ""}
        </span>
        <span className="font-mono tnum">{lines.length} lines</span>
        <span>Spaces: 2</span>
        <span>YAML</span>
        <span className="ml-auto hidden items-center gap-3 sm:inline-flex">
          {readOnly ? null : (
            <>
              <span>
                <kbd className="font-sans font-medium text-foreground">Tab</kbd> indent
              </span>
              <span>
                <kbd className="font-sans font-medium text-foreground">Ctrl+S</kbd> save
              </span>
            </>
          )}
          <span>
            <kbd className="font-sans font-medium text-foreground">Esc</kbd> leave the editor
          </span>
        </span>
      </div>
    </section>
  )
}
