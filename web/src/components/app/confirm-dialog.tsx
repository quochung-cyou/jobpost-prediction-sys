import * as React from "react"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Textarea } from "@/components/ui/textarea"
import { Spinner } from "@/components/ui/spinner"

export function ConfirmDialog({
  open,
  onOpenChange,
  title,
  description,
  children,
  confirmLabel,
  destructive = false,
  reason,
  typed,
  onConfirm,
  id,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
  title: React.ReactNode
  description?: React.ReactNode
  children?: React.ReactNode
  confirmLabel: string
  destructive?: boolean
  reason?: { label: string; min: number; placeholder?: string }
  typed?: { label: React.ReactNode; expect: string }
  onConfirm: (input: { reason: string }) => Promise<void> | void
  id?: string
}) {
  const [why, setWhy] = React.useState("")
  const [text, setText] = React.useState("")
  const [error, setError] = React.useState("")
  const [busy, setBusy] = React.useState(false)
  React.useEffect(() => {
    if (open) {
      setWhy("")
      setText("")
      setError("")
      setBusy(false)
    }
  }, [open])
  const ready = (!reason || why.trim().length >= reason.min) && (!typed || text.trim() === typed.expect) && !busy
  const base = id || "confirm"
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="sm:max-w-md" id={id}>
        <DialogHeader>
          <DialogTitle id={`${base}-title`}>{title}</DialogTitle>
          {description ? <DialogDescription>{description}</DialogDescription> : null}
        </DialogHeader>
        <form
          className="grid gap-4"
          onSubmit={async (e) => {
            e.preventDefault()
            if (!ready) return
            setBusy(true)
            setError("")
            try {
              await onConfirm({ reason: why.trim() })
            } catch (ex) {
              setError((ex as Error).message || String(ex))
            } finally {
              setBusy(false)
            }
          }}
        >
          {children}
          {reason ? (
            <div className="grid gap-2">
              <Label htmlFor={`${base}-reason`}>{reason.label}</Label>
              <Textarea id={`${base}-reason`} value={why} placeholder={reason.placeholder} onChange={(e) => setWhy(e.target.value)} rows={3} />
            </div>
          ) : null}
          {typed ? (
            <div className="grid gap-2">
              <Label htmlFor={`${base}-typed`}>{typed.label}</Label>
              <Input id={`${base}-typed`} value={text} autoComplete="off" spellCheck={false} onChange={(e) => setText(e.target.value)} className="font-mono" />
            </div>
          ) : null}
          {error ? (
            <p role="alert" className="text-sm text-danger">
              {error}
            </p>
          ) : null}
          <DialogFooter>
            <Button type="button" variant="outline" onClick={() => onOpenChange(false)}>
              Cancel
            </Button>
            <Button type="submit" id={`${base}-submit`} variant={destructive ? "destructive" : "default"} disabled={!ready}>
              {busy ? <Spinner /> : null}
              {confirmLabel}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  )
}
