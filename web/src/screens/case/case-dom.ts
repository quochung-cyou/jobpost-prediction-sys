const reducedMotion = () => window.matchMedia("(prefers-reduced-motion: reduce)").matches

export function reveal(el: Element | null | undefined, block: ScrollLogicalPosition = "center"): void {
  el?.scrollIntoView({ block, behavior: reducedMotion() ? "auto" : "smooth" })
}

export function flash(el: Element | null | undefined): void {
  if (!el || reducedMotion()) return
  el.animate([{ outline: "2px solid var(--brand)", outlineOffset: "2px" }, { outline: "2px solid transparent", outlineOffset: "2px" }], {
    duration: 1400,
    easing: "ease-out",
  })
}
