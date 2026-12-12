import * as React from "react"
import { Button } from "@/components/ui/button"
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { useTopics } from "@/hooks/use-store"
import { ACTOR_RE, getActor } from "@/lib/api"
import { actAs } from "@/lib/session"
import { toast } from "@/lib/toast"
import { setUi, ui } from "@/lib/ui"

export function ActAsDialog() {
  useTopics("ui")
  const [name, setName] = React.useState("")
  const [error, setError] = React.useState("")
  React.useEffect(() => {
    if (ui.actas) {
      setName(getActor())
      setError("")
    }
  }, [ui.actas])
  return (
    <Dialog open={ui.actas} onOpenChange={(o) => setUi({ actas: o })}>
      <DialogContent className="sm:max-w-md" data-dialog="act-as">
        <DialogHeader>
          <DialogTitle id="actas-title">Act as</DialogTitle>
          <DialogDescription id="actor-help">
            The sample data records every review under this name; empty records it as offline. Letters, digits, dot, dash
            and underscore, up to 32.
          </DialogDescription>
        </DialogHeader>
        <form
          className="grid gap-4"
          onSubmit={(e) => {
            e.preventDefault()
            const n = name.trim()
            if (n && !ACTOR_RE.test(n)) {
              setError("Use letters, digits, dot, dash and underscore (up to 32), starting with a letter or digit.")
              return
            }
            actAs(n)
            setUi({ actas: false })
            toast(n ? `Acting as ${n}.` : "Acting under the API's default name.", { timeout: 2500 })
          }}
        >
          <div className="grid gap-2">
            <Label htmlFor="actor-name">Act as</Label>
            <Input
              id="actor-name"
              autoComplete="off"
              spellCheck={false}
              placeholder="local"
              value={name}
              onChange={(e) => setName(e.target.value)}
              aria-describedby="actor-help"
              autoFocus
            />
          </div>
          {error ? (
            <p role="alert" className="text-sm text-danger">
              {error}
            </p>
          ) : null}
          <DialogFooter>
            <Button type="button" variant="outline" onClick={() => setUi({ actas: false })}>
              Cancel
            </Button>
            <Button type="submit">Act as this name</Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  )
}
