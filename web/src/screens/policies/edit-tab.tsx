import * as React from "react"
import { FileCode2, LayoutList, LockKeyhole } from "lucide-react"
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
import { Kbd } from "@/components/ui/kbd"
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group"
import { Spinner } from "@/components/ui/spinner"
import { PolicyAdminNote } from "@/components/shell/publish-gate"
import { ApiError, api, describeError, type Json } from "@/lib/api"
import { mayWritePolicies } from "@/lib/auth"
import { plural } from "@/lib/format"
import { navigate } from "@/lib/router"
import { invalidatePolicy, loadPolicies } from "@/lib/store"
import { toast } from "@/lib/toast"
import { mayLeave, setLeaveGuard } from "@/lib/ui"
import { cn } from "@/lib/utils"
import { CheckStatus, SaveStatus, type Check, type Save } from "./editor-status"
import { locText, problemsFrom, shortHash, type Problem } from "./logic"
import { VisualEditor } from "./visual/visual-editor"
import { YamlEditor, type EditorHandle } from "./yaml-editor"

const CHECK_MS = 600

function Problems({ problems, stale, onPick }: { problems: Problem[]; stale: boolean; onPick: (line: number) => void }) {
  return (
    <div data-slot="problems" role="region" aria-label="Problems" className="max-h-36 overflow-y-auto border-t bg-danger-soft px-3 py-2">
      <p className="mb-1 text-xs font-semibold text-danger">
        {plural(problems.length, "problem")}
        {stale ? <span className="ml-2 font-normal text-muted-foreground">from the text before your last edit</span> : null}
      </p>
      <ul className="grid gap-0.5">
        {problems.map((p, i) => (
          <li key={i} data-problem-line={p.line ?? ""} className={cn("text-[13px] leading-5", stale && "text-muted-foreground line-through decoration-danger/50")}>
            {p.line ? (
              <button
                type="button"
                onClick={() => onPick(p.line!)}
                className="mr-2 rounded-sm font-mono text-xs font-medium text-danger underline-offset-2 hover:underline focus-visible:outline-2"
              >
                line {p.line}
              </button>
            ) : (
              <span className="mr-2 font-mono text-xs text-muted-foreground">no line</span>
            )}
            <span>{p.message}</span>
            {p.loc.length ? <span className="ml-2 font-mono text-[11px] text-muted-foreground">{locText(p.loc)}</span> : null}
          </li>
        ))}
      </ul>
    </div>
  )
}

function EditForm({ policy, onSaved }: { policy: Json; onSaved: (p: Json) => void }) {
  const version: string = policy.version
  const editor = React.useRef<EditorHandle>(null)
  const saved = React.useRef<string>(policy.yaml || "")
  const [dirty, setDirty] = React.useState(false)
  const dirtyRef = React.useRef(false)
  const [problems, setProblems] = React.useState<Problem[]>([])
  const [stale, setStale] = React.useState(false)
  const [check, setCheck] = React.useState<Check>({ state: "ok", sections: (policy.sections || []).length, hash: policy.content_hash || null })
  const [save, setSave] = React.useState<Save>({ state: "clean", at: policy.updated_at || null })
  const [leaving, setLeaving] = React.useState<string | null>(null)
  const seq = React.useRef(0)
  const timer = React.useRef<ReturnType<typeof setTimeout> | undefined>(undefined)
  const saving = React.useRef(false)
  const problemsRef = React.useRef(problems)
  problemsRef.current = problems

  const markDirty = (d: boolean) => {
    dirtyRef.current = d
    setDirty(d)
  }

  const runCheck = React.useCallback(
    async (text: string) => {
      const my = ++seq.current
      setCheck({ state: "pending" })
      try {
        const res = await api.validatePolicy(version, { yaml: text })
        if (my !== seq.current) return
        setProblems([])
        setStale(false)
        setCheck({ state: "ok", sections: (res.sections || []).length, hash: res.content_hash || null })
      } catch (e) {
        if (my !== seq.current) return
        if (e instanceof ApiError && e.status === 422) {
          const list = problemsFrom(e, text)
          setProblems(list)
          setStale(false)
          setCheck({ state: "bad", count: list.length })
        } else {
          setStale(problemsRef.current.length > 0)
          setCheck({ state: "unknown", reason: describeError(e) })
        }
      }
    },
    [version],
  )

  const onInput = (text: string) => {
    seq.current++
    const d = text !== saved.current
    markDirty(d)
    setSave(d ? { state: "dirty" } : { state: "clean", at: policy.updated_at || null })
    if (problemsRef.current.length) setStale(true)
    setCheck({ state: "pending" })
    clearTimeout(timer.current)
    timer.current = setTimeout(() => runCheck(text), CHECK_MS)
  }

  const doSave = React.useCallback(async () => {
    if (saving.current || !editor.current) return
    const text = editor.current.value()
    saving.current = true
    clearTimeout(timer.current)
    const my = ++seq.current
    setSave({ state: "saving" })
    setCheck({ state: "pending" })
    try {
      const p = await api.updatePolicy(version, { yaml: text })
      saved.current = p.yaml ?? text
      if (my === seq.current && editor.current.value() === text && p.yaml && p.yaml !== text) editor.current.setValue(p.yaml)
      const still = editor.current.value() !== saved.current
      markDirty(still)
      setProblems([])
      setStale(false)
      setCheck({ state: "ok", sections: (p.sections || []).length, hash: p.content_hash || null })
      setSave(still ? { state: "dirty" } : { state: "saved", at: p.updated_at || new Date().toISOString() })
      invalidatePolicy(version)
      loadPolicies().catch(() => null)
      onSaved(p)
      toast(`Saved ${version}.`, { timeout: 2500 })
    } catch (e) {
      if (e instanceof ApiError && e.status === 422) {
        const list = problemsFrom(e, text)
        setProblems(list)
        setStale(editor.current?.value() !== text)
        setCheck({ state: "bad", count: list.length })
        setSave({ state: "error", message: "Not saved: fix the problems below." })
      } else {
        setCheck({ state: "unknown", reason: describeError(e) })
        setSave({ state: "error", message: `Not saved: ${describeError(e)}` })
      }
    } finally {
      saving.current = false
    }
  }, [version, onSaved])

  const revert = () => {
    seq.current++
    clearTimeout(timer.current)
    editor.current?.setValue(saved.current)
    markDirty(false)
    setProblems([])
    setStale(false)
    setSave({ state: "clean", at: policy.updated_at || null })
    runCheck(saved.current)
  }

  React.useEffect(() => {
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
  }, [doSave])

  React.useEffect(() => {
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
  }, [])

  return (
    <div className="grid gap-3" data-tab="edit">
      <YamlEditor
        editorRef={editor}
        initial={saved.current}
        problems={problems}
        stale={stale}
        dirty={dirty}
        fileName={`${version}.yaml`}
        onInput={onInput}
        status={<CheckStatus check={check} />}
        actions={
          <div className="flex items-center gap-2 border-l pl-3">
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
        }
        panel={problems.length ? <Problems problems={problems} stale={stale} onPick={(line) => editor.current?.focusLine(line)} /> : null}
        className="h-[calc(100svh-19.75rem)] min-h-[360px]"
      />
      <p className="text-xs text-muted-foreground">
        Checked by the API 600 ms after you stop typing; nothing is saved until you save. The saved draft's content hash is{" "}
        <span className="font-mono">{shortHash(policy.content_hash)}</span>: a dry run counts for publishing only on this exact content.
      </p>
      <AlertDialog open={leaving !== null} onOpenChange={(o) => !o && setLeaving(null)}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Leave without saving?</AlertDialogTitle>
            <AlertDialogDescription>
              {version} has unsaved changes. Leaving drops them; the saved draft stays as it was.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Keep editing</AlertDialogCancel>
            <AlertDialogAction
              variant="destructive"
              onClick={() => {
                const next = leaving
                markDirty(false)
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

function ReadOnlyYaml({ policy }: { policy: Json }) {
  const version: string = policy.version
  return (
    <div className="grid gap-3" data-tab="edit" data-read-only="true">
      <YamlEditor
        initial={policy.yaml || ""}
        problems={[]}
        stale={false}
        dirty={false}
        readOnly
        fileName={`${version}.yaml`}
        onInput={() => {}}
        status={
          <span data-slot="read-only" className="inline-flex items-center gap-1.5 text-xs font-medium text-muted-foreground">
            <LockKeyhole aria-hidden="true" className="size-3.5" /> Read only
          </span>
        }
        className="h-[calc(100svh-19.75rem)] min-h-[360px]"
      />
      <PolicyAdminNote who={false}>
        A policy admin edits and saves {version}. Its content hash is <span className="font-mono">{shortHash(policy.content_hash)}</span>: a dry run counts for
        publishing only on this exact content.
      </PolicyAdminNote>
    </div>
  )
}

type Mode = "visual" | "yaml"
const MODE_KEY = "docket.policyEditor"

function readMode(): Mode {
  try {
    return localStorage.getItem(MODE_KEY) === "yaml" ? "yaml" : "visual"
  } catch {
    return "visual"
  }
}

export function EditTab({ policy, onSaved }: { policy: Json; onSaved: (p: Json) => void }) {
  const [mode, setModeState] = React.useState<Mode>(readMode)
  const write = mayWritePolicies()
  const setMode = (m: Mode) => {
    if (m === mode) return
    if (!mayLeave(`#/policies/${encodeURIComponent(policy.version)}/edit`)) return
    setLeaveGuard(null)
    setModeState(m)
    try {
      localStorage.setItem(MODE_KEY, m)
    } catch {
    }
  }
  return (
    <div className="grid gap-3" data-editor-mode={mode}>
      <div className="flex flex-wrap items-center gap-3">
        <ToggleGroup type="single" variant="outline" size="sm" value={mode} onValueChange={(v) => v && setMode(v as Mode)} aria-label="Editor">
          <ToggleGroupItem value="visual" className="px-3 text-[13px]">
            <LayoutList aria-hidden="true" /> Visual
          </ToggleGroupItem>
          <ToggleGroupItem value="yaml" className="px-3 text-[13px]">
            <FileCode2 aria-hidden="true" /> YAML
          </ToggleGroupItem>
        </ToggleGroup>
        <span className="text-xs text-muted-foreground">
          {mode === "visual"
            ? "Edit the policy step by step. Both editors save the same file; YAML is for bulk edits and comments."
            : "The policy file as text, for bulk edits and comments. The visual editor saves the same file."}
        </span>
      </div>
      {mode === "visual" ? (
        <div data-tab="edit" data-read-only={write ? undefined : "true"}>
          <VisualEditor key={policy.version} policy={policy} onSaved={onSaved} readOnly={!write} />
          {write ? null : (
            <PolicyAdminNote who={false} className="mt-3">
              A policy admin edits and saves {policy.version}. Its content hash is <span className="font-mono">{shortHash(policy.content_hash)}</span>: a dry run counts for
              publishing only on this exact content.
            </PolicyAdminNote>
          )}
        </div>
      ) : write ? (
        <EditForm policy={policy} onSaved={onSaved} />
      ) : (
        <ReadOnlyYaml policy={policy} />
      )}
    </div>
  )
}
