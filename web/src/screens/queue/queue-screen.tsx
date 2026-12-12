import * as React from "react"
import { KbdHint } from "@/components/app/kbd-hint"
import { Page, PageHeader } from "@/components/app/page-header"
import { useRoute } from "@/hooks/use-route"
import { LABEL_KEYS } from "@/lib/format"
import { isLoadedForCurrentFilters, reload } from "@/lib/queue-data"
import { state } from "@/lib/store"
import { setScreenKeys } from "@/lib/ui"
import { decideSelected, openSelected, searchBox, select } from "./actions"
import { QueueTable } from "./queue-table"
import { QueueToolbar } from "./queue-toolbar"

export const focusSearchOnMount = { pending: false }

function focusSearch(): void {
  const s = searchBox.el
  s?.focus()
  s?.select()
}

export function queueKeys(): Record<string, () => void> {
  return {
    j: () => select(state.queue.selected + 1),
    ArrowDown: () => select(state.queue.selected + 1),
    k: () => select(state.queue.selected - 1),
    ArrowUp: () => select(state.queue.selected - 1),
    Enter: () => openSelected(),
    o: () => openSelected(),
    "/": () => focusSearch(),
    [LABEL_KEYS.VIOLATING]: () => decideSelected("VIOLATING"),
    [LABEL_KEYS.ALLOWED]: () => decideSelected("ALLOWED"),
    [LABEL_KEYS.NEEDS_REVIEW]: () => decideSelected("NEEDS_REVIEW"),
    g: () => select(0),
    G: () => select(state.queue.rows.length - 1),
  }
}

export function QueueScreen() {
  const route = useRoute()
  React.useEffect(() => setScreenKeys(queueKeys), [])
  React.useEffect(() => {
    if (isLoadedForCurrentFilters()) requestAnimationFrame(() => window.scrollTo(0, state.queue.scrollY || 0))
    if (focusSearchOnMount.pending) {
      focusSearchOnMount.pending = false
      requestAnimationFrame(focusSearch)
    }
    return () => {
      state.queue.scrollY = window.scrollY
    }
  }, [])
  React.useEffect(() => {
    if (!isLoadedForCurrentFilters()) reload()
  }, [route.query])

  return (
    <Page data-screen="queue" aria-label="Queue">
      <PageHeader title="Queue" description="Current labels, needs review first. Confirm with one key; overturn on the case with a note." />
      <section aria-label="Labeled postings" className="grid gap-3">
        <QueueToolbar />
        <QueueTable />
      </section>
      <footer className="flex flex-wrap items-center gap-x-5 gap-y-2 pb-2">
        <KbdHint keys={["j", "k"]} label="move" />
        <KbdHint keys={["Enter"]} label="open" />
        <KbdHint keys={["1", "2", "3"]} label="confirm or overturn" />
        <KbdHint keys={["u"]} label="undo" />
        <KbdHint keys={["/"]} label="search" />
        <KbdHint keys={["?"]} label="all keys" />
      </footer>
    </Page>
  )
}
