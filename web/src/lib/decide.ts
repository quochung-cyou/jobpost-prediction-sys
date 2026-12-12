import { api, type Json } from "./api"
import { conflictText } from "./conflicts"
import { LABEL_TEXT } from "./format"
import { updateRow } from "./queue-data"
import { emit } from "./store"
import { errorToast, toast, type ToastHandle } from "./toast"

const UNDO_MS = 4000
const pending = new Map<string, { handle: ToastHandle }>()

export function isPending(jobId: string): boolean {
  return pending.has(jobId)
}

export async function submitReview(jobId: string, body: Json, { label }: { label?: string } = {}): Promise<Json> {
  const review = await api.review(jobId, body)
  const status = body.decision === label ? "confirmed" : "overturned"
  updateRow(jobId, { review_status: status, effective_label: body.decision })
  emit("reviewed", { jobId, review, status })
  return review
}

export function confirmWithUndo(row: Json, { onCommitted, contentHash }: { onCommitted?: (review: Json) => void; contentHash?: string } = {}): void {
  const jobId: string = row.job_id
  if (pending.has(jobId)) return
  const prev = row.review_status
  updateRow(jobId, { review_status: "confirmed", _pending: true })
  const read: Promise<{ hash?: string; labelId?: number; error?: unknown }> = contentHash
    ? Promise.resolve({ hash: contentHash })
    : api.posting(jobId).then(
        (p: Json) => ({ hash: p.content_hash, labelId: p.result?.label_id }),
        (error: unknown) => ({ error }),
      )
  const handle = toast(`Confirmed ${LABEL_TEXT[row.label]} for job ${jobId}.`, {
    timeout: UNDO_MS,
    action: () => {
      pending.delete(jobId)
      updateRow(jobId, { review_status: prev, _pending: false })
    },
    onTimeout: async () => {
      pending.delete(jobId)
      const r = await read
      try {
        if (r.error) throw r.error
        const body = {
          decision: row.label,
          sections: row.policy_sections || [],
          note: "",
          label_id: row.label_id ?? r.labelId,
          content_hash: r.hash,
        }
        const review = await submitReview(jobId, body, { label: row.label })
        updateRow(jobId, { _pending: false })
        onCommitted?.(review)
      } catch (e) {
        updateRow(jobId, { review_status: prev, _pending: false })
        errorToast(`Not recorded for job ${jobId}: ${conflictText(e)}`)
      }
    },
  })
  pending.set(jobId, { handle })
}

export function flushPending(): void {
  for (const { handle } of [...pending.values()]) handle.flush()
}

window.addEventListener("pagehide", flushPending)
