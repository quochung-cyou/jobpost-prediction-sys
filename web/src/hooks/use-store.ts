import * as React from "react"
import { on, type Topic } from "@/lib/store"

export function useTopics(...topics: Topic[]): number {
  const key = topics.join(",")
  const version = React.useRef(0)
  const subscribe = React.useCallback(
    (cb: () => void) => {
      const offs = key.split(",").map((t) =>
        on(t as Topic, () => {
          version.current++
          cb()
        }),
      )
      return () => offs.forEach((off) => off())
    },
    [key],
  )
  return React.useSyncExternalStore(subscribe, () => version.current)
}
