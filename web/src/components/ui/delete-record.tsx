import { useId, useState } from "react"
import { Button } from "@/components/ui/button"
import { ConfirmDialog } from "@/components/ui/confirm-dialog"

// Delete for a trigger or an authored session type (Andrey, 2026-11-29). pu retires the record: gone from the listings,
// history kept, the name free again. The caller hides this for built-in and declared types, which pu refuses anyway.
// onDelete resolves once pu has answered 200 (the caller then leaves the panel); a refusal shows pu's own words here.
// pending and error are the starting state (the gallery shows them; the page starts idle).
const AFTER = {
  trigger: "It stops firing and leaves the trigger list. It keeps its cursor, so re-creating it under this name won't report the same items again.",
  type: "It leaves the session-type list and no task waits on it any more. Its past runs stay recorded.",
}

function DeleteRecord({ kind, name, onDelete, disabledReason, pending: startPending = false, error: startError }: {
  kind: "trigger" | "type"; name: string; onDelete: () => Promise<unknown>; disabledReason?: string; pending?: boolean; error?: string
}) {
  const [ask, setAsk] = useState(false), [pending, setPending] = useState(startPending), [error, setError] = useState(startError)
  const errorId = useId(), noun = kind === "type" ? "session type" : "trigger"
  const run = () => {
    setAsk(false); setPending(true); setError(undefined)
    onDelete().catch((e: unknown) => setError(`pu refused: ${(e as Error).message}`)).finally(() => setPending(false))
  }
  return (
    <div className="flex flex-col items-start gap-1">
      <Button variant="outline" size="sm" disabled={pending || !!disabledReason} aria-busy={pending || undefined} aria-invalid={!!error || undefined}
        aria-describedby={error ? errorId : undefined} title={disabledReason} onClick={() => setAsk(true)}>Delete {noun}</Button>
      {pending && <span role="status" className="text-xs text-muted-foreground">Deleting…</span>}
      {disabledReason && <span className="text-xs text-muted-foreground">{disabledReason}</span>}
      {error && <span id={errorId} role="alert" className="text-sm text-foreground">{error}</span>}
      <ConfirmDialog open={ask} title={`Delete ${name}?`} body={AFTER[kind]} confirmLabel={`Delete ${noun}`} onConfirm={run} onCancel={() => setAsk(false)} />
    </div>
  )
}

export { DeleteRecord }
