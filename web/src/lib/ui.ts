import { emit } from "./store"

export const ui = {
  shortcuts: false,
  palette: false,
  actas: false,
}

export function setUi(patch: Partial<typeof ui>): void {
  Object.assign(ui, patch)
  emit("ui")
}

export type KeyMap = Record<string, () => void>

let screenKeys: () => KeyMap = () => ({})

export function setScreenKeys(fn: () => KeyMap): () => void {
  screenKeys = fn
  return () => {
    if (screenKeys === fn) screenKeys = () => ({})
  }
}

export function currentScreenKeys(): KeyMap {
  return screenKeys()
}

let leaveGuard: ((next: string) => boolean) | null = null

export function setLeaveGuard(fn: ((next: string) => boolean) | null): void {
  leaveGuard = fn
}

export function mayLeave(next: string): boolean {
  return leaveGuard ? leaveGuard(next) : true
}
