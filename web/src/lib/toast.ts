import { toast as sonner } from "sonner"

export interface ToastHandle {
  id: string | number
  close: () => void
  flush: () => void
  undo: (() => void) | null
  isOpen: () => boolean
}

export interface ToastOptions {
  kind?: "" | "error"
  action?: () => void
  actionLabel?: string
  timeout?: number
  onTimeout?: () => void
}

let seq = 0
let latest: ToastHandle | null = null

export function toast(message: string, { kind = "", action, actionLabel = "Undo", timeout = 4000, onTimeout }: ToastOptions = {}): ToastHandle {
  const id = `t${++seq}`
  let closed = false
  let timer: ReturnType<typeof setTimeout> | undefined
  const close = (why: "timeout" | "action" | "dismiss") => {
    if (closed) return
    closed = true
    clearTimeout(timer)
    sonner.dismiss(id)
    if ((why === "timeout" || (why === "dismiss" && action)) && onTimeout) onTimeout()
  }
  const opts = {
    id,
    duration: Number.POSITIVE_INFINITY,
    onDismiss: () => close("dismiss"),
    action: action
      ? {
          label: actionLabel,
          onClick: (e: { preventDefault: () => void }) => {
            e.preventDefault()
            if (closed) return
            closed = true
            clearTimeout(timer)
            sonner.dismiss(id)
            action()
          },
        }
      : undefined,
    description: action ? `Press U to ${actionLabel.toLowerCase()}.` : undefined,
  }
  if (kind === "error") sonner.error(message, opts)
  else sonner(message, opts)
  timer = setTimeout(() => close("timeout"), timeout)
  const handle: ToastHandle = {
    id,
    close: () => {
      if (closed) return
      closed = true
      clearTimeout(timer)
      sonner.dismiss(id)
    },
    flush: () => close("timeout"),
    undo: action
      ? () => {
          if (closed) return
          closed = true
          clearTimeout(timer)
          sonner.dismiss(id)
          action()
        }
      : null,
    isOpen: () => !closed,
  }
  latest = handle
  return handle
}

export function latestUndo(): ToastHandle | null {
  return latest && latest.undo && latest.isOpen() ? latest : null
}

export function errorToast(message: string): ToastHandle {
  return toast(message, { kind: "error", timeout: 7000 })
}
