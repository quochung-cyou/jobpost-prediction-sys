import * as React from "react"

export type ThemeChoice = "system" | "light" | "dark"
const KEY = "docket.theme"

function systemDark(): boolean {
  return typeof window !== "undefined" && window.matchMedia("(prefers-color-scheme: dark)").matches
}

function readChoice(): ThemeChoice {
  try {
    const v = localStorage.getItem(KEY)
    return v === "light" || v === "dark" ? v : "system"
  } catch {
    return "system"
  }
}

function apply(choice: ThemeChoice): "light" | "dark" {
  const resolved = choice === "system" ? (systemDark() ? "dark" : "light") : choice
  document.documentElement.classList.toggle("dark", resolved === "dark")
  return resolved
}

interface ThemeValue {
  theme: ThemeChoice
  resolved: "light" | "dark"
  setTheme: (t: ThemeChoice) => void
}

const ThemeContext = React.createContext<ThemeValue>({ theme: "system", resolved: "light", setTheme: () => {} })

export function ThemeProvider({ children }: { children: React.ReactNode }) {
  const [theme, setThemeState] = React.useState<ThemeChoice>(readChoice)
  const [resolved, setResolved] = React.useState<"light" | "dark">(() => apply(readChoice()))

  React.useEffect(() => {
    setResolved(apply(theme))
    if (theme !== "system") return
    const mq = window.matchMedia("(prefers-color-scheme: dark)")
    const onChange = () => setResolved(apply("system"))
    mq.addEventListener("change", onChange)
    return () => mq.removeEventListener("change", onChange)
  }, [theme])

  const setTheme = React.useCallback((t: ThemeChoice) => {
    try {
      if (t === "system") localStorage.removeItem(KEY)
      else localStorage.setItem(KEY, t)
    } catch {
    }
    setThemeState(t)
  }, [])

  const value = React.useMemo(() => ({ theme, resolved, setTheme }), [theme, resolved, setTheme])
  return <ThemeContext.Provider value={value}>{children}</ThemeContext.Provider>
}

export function useTheme(): ThemeValue {
  return React.useContext(ThemeContext)
}
