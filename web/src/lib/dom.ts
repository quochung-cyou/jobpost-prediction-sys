export function isTyping(event: KeyboardEvent): boolean {
  const t = event.target
  if (!(t instanceof HTMLElement)) return false
  if (t.isContentEditable) return true
  if (t.tagName === "TEXTAREA" || t.tagName === "SELECT") return true
  if (t.tagName === "INPUT") {
    const type = (t.getAttribute("type") || "text").toLowerCase()
    return !["checkbox", "radio", "button", "submit", "range"].includes(type)
  }
  return false
}

export function overlayOpen(): boolean {
  return Boolean(document.querySelector('[role="dialog"][data-state="open"], [role="alertdialog"][data-state="open"], [role="menu"][data-state="open"], [role="listbox"][data-state="open"]'))
}

export function debounce<A extends unknown[]>(fn: (...args: A) => void, ms: number): (...args: A) => void {
  let t: ReturnType<typeof setTimeout> | undefined
  return (...args: A) => {
    clearTimeout(t)
    t = setTimeout(() => fn(...args), ms)
  }
}
