import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Keys } from "@/components/app/kbd-hint"
import { useTopics } from "@/hooks/use-store"
import { setUi, ui } from "@/lib/ui"

export const KEYS: [string, [string[], string][]][] = [
  [
    "Anywhere",
    [
      [["?"], "This sheet"],
      [["/"], "Search postings"],
      [["u"], "Undo the last quick confirm (4 s window)"],
      [["Esc"], "Close a dialog, leave a text field"],
      [["Ctrl", "K"], "Search or jump to a screen or an action"],
    ],
  ],
  [
    "Queue",
    [
      [["j", "k"], "Next, previous posting"],
      [["Enter"], "Open the decision"],
      [["1"], "Violating"],
      [["2"], "Allowed"],
      [["3"], "Needs review"],
      [["g", "G"], "First, last row"],
    ],
  ],
  [
    "Decision",
    [
      [["j", "k"], "Next, previous case in the queue"],
      [["n", "N"], "Next, previous evidence quote"],
      [["h"], "Show or hide tier-0 hints"],
      [["r"], "Write a review note"],
      [["1", "2", "3"], "Decide (as in the queue)"],
      [["Ctrl", "Enter"], "Submit the review"],
      [["Esc"], "Back to the queue"],
    ],
  ],
  [
    "Policy editor",
    [
      [["Ctrl", "S"], "Save the draft"],
      [["Tab"], "Indent (Shift+Tab outdents)"],
      [["Esc"], "Leave the editor, so keys work again"],
    ],
  ],
]

export function ShortcutsDialog() {
  useTopics("ui")
  return (
    <Dialog open={ui.shortcuts} onOpenChange={(open) => setUi({ shortcuts: open })}>
      <DialogContent className="max-h-[85vh] overflow-y-auto sm:max-w-3xl" aria-describedby="shortcuts-note">
        <DialogHeader>
          <DialogTitle id="shortcuts-title">Keyboard</DialogTitle>
          <DialogDescription id="shortcuts-note">
            A number key that matches the agent's label confirms it, with a 4-second undo before anything is recorded. Another number opens the review
            form on the case with that decision, because an overturn needs a note (and a VIOLATING decision a section).
          </DialogDescription>
        </DialogHeader>
        <div className="grid gap-x-8 gap-y-6 sm:grid-cols-2">
          {KEYS.map(([title, rows]) => (
            <section key={title}>
              <h3 className="mb-2 text-xs font-medium tracking-wide text-muted-foreground uppercase">{title}</h3>
              <dl className="grid gap-1.5 text-sm">
                {rows.map(([keys, text]) => (
                  <div key={text} className="grid grid-cols-[6.5rem_1fr] items-center gap-3">
                    <dt>
                      <Keys keys={keys} />
                    </dt>
                    <dd className="text-muted-foreground">{text}</dd>
                  </div>
                ))}
              </dl>
            </section>
          ))}
        </div>
      </DialogContent>
    </Dialog>
  )
}
