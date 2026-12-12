import * as React from "react"

export function usePoll<T>(
  load: (() => Promise<T>) | null,
  next: (value: T) => number | null,
  deps: React.DependencyList,
): { data: T | null; error: unknown; reload: () => void } {
  const [data, setData] = React.useState<T | null>(null)
  const [error, setError] = React.useState<unknown>(null)
  const [round, setRound] = React.useState(0)
  const nextRef = React.useRef(next)
  nextRef.current = next
  React.useEffect(() => {
    if (!load) return
    let live = true
    let timer: ReturnType<typeof setTimeout> | undefined
    const tick = () => {
      load().then(
        (v) => {
          if (!live) return
          setData(v)
          setError(null)
          const ms = nextRef.current(v)
          if (ms !== null) timer = setTimeout(tick, ms)
        },
        (e) => {
          if (!live) return
          setError(e)
          timer = setTimeout(tick, 5000)
        },
      )
    }
    tick()
    return () => {
      live = false
      clearTimeout(timer)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [...deps, round])
  const reload = React.useCallback(() => setRound((r) => r + 1), [])
  return { data, error, reload }
}
