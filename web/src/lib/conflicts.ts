import { describeError, errorCode, type Json } from "./api"
import { LABEL_TEXT, relTime, span } from "./format"

export function conflictText(e: unknown): string {
  const code = errorCode(e)
  const d: Json = (e && (e as Json).detail) || {}
  switch (code) {
    case "label_moved":
      return `The label changed while you were reading: the current label is ${LABEL_TEXT[d.current_model_label] || d.current_model_label}${d.labeled_at ? `, written ${relTime(d.labeled_at)}` : ""}. Nothing was recorded; reload the case to review the current label.`
    case "content_changed":
      return "The employer edited the posting after you opened it. Nothing was recorded; reload the case to read the new text."
    case "label_stale":
      return "The posting was edited and its new text has no label yet. Nothing was recorded; review it once the new label arrives."
    case "velocity_limit": {
      const what = d.limit === "overturn_max_per_10min" ? `${d.limit_value} overturns in ten minutes` : `${d.limit_value} reviews a minute`
      return `Slow down: the limit is ${what}. Nothing was recorded; try again in ${span(d.retry_after_seconds ?? 60)}.`
    }
    case "not_running":
      return d.message || "It is not running any more."
    default:
      return describeError(e)
  }
}

export const RELOAD_CODES = new Set(["label_moved", "content_changed"])
