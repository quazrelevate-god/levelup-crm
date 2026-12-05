/**
 * Settings → Voice extraction → "What a finished call does with what it heard".
 *
 * Two modes, and the screen's job is to make the trade honest rather than to
 * recommend one. Auto-write is faster and is the default; review is what a
 * workspace picks when a wrong value in a field costs more than a queue costs
 * to work.
 *
 * The pending count is shown next to the switch because the real question an
 * admin has here is not "which mode" but "is it safe to change this now" —
 * and the answer depends on whether anybody is still holding a queue. Rows
 * already queued are neither applied nor discarded when the mode changes, and
 * the card says so rather than leaving it to be discovered.
 */

import { useState } from 'react'
import { Link } from 'react-router-dom'

import { ApiError } from '@/api/client'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import { cn } from '@/lib/utils'
import {
  useExtractionMode,
  useSetExtractionMode,
  type ExtractionMode,
} from '@/features/voice/reviewApi'

function message(cause: unknown): string {
  if (!(cause instanceof ApiError)) return 'That change failed.'
  if (cause.code === 'insufficient_permissions') {
    return 'Your permission template does not allow managing integrations.'
  }
  return cause.message || 'That change failed.'
}

const CHOICES: readonly {
  readonly mode: ExtractionMode
  readonly title: string
  readonly body: string
}[] = [
  {
    mode: 'auto_write',
    title: 'Apply automatically',
    body:
      'A value above the mapping’s confidence threshold is written to the field as soon as the call ends. Below it, the value goes to the timeline instead.',
  },
  {
    mode: 'review',
    title: 'Hold for review',
    body:
      'Nothing is written to a field. Every mapped value waits for a person, whatever its confidence — the threshold stops deciding anything.',
  },
]

export function ExtractionModeCard({
  workspaceId,
}: {
  readonly workspaceId: string
}): React.JSX.Element {
  const state = useExtractionMode(workspaceId)
  const setMode = useSetExtractionMode(workspaceId)
  const [error, setError] = useState<string | null>(null)

  const current = state.data?.mode
  const pending = state.data?.pending ?? 0

  async function choose(mode: ExtractionMode): Promise<void> {
    setError(null)
    try {
      await setMode.mutateAsync(mode)
    } catch (cause) {
      setError(message(cause))
    }
  }

  return (
    <Card>
      <CardHeader>
        <CardTitle>What a finished call does with what it heard</CardTitle>
      </CardHeader>
      <CardContent className="space-y-3">
        {state.isPending ? (
          <p className="text-muted-foreground text-sm">Loading…</p>
        ) : state.isError ? (
          <p className="text-destructive text-sm">
            This setting could not be loaded.
          </p>
        ) : (
          <>
            <div className="grid gap-2 sm:grid-cols-2">
              {CHOICES.map((choice) => {
                const selected = current === choice.mode
                return (
                  <button
                    key={choice.mode}
                    type="button"
                    onClick={() => void choose(choice.mode)}
                    disabled={setMode.isPending || selected}
                    aria-pressed={selected}
                    className={cn(
                      'rounded-lg border p-3 text-left transition-colors',
                      selected ? 'border-primary bg-primary/5' : 'hover:bg-accent',
                    )}
                  >
                    <span className="block text-sm font-semibold">{choice.title}</span>
                    <span className="text-muted-foreground mt-1 block text-xs">
                      {choice.body}
                    </span>
                    {selected ? (
                      <span className="text-primary mt-2 block text-xs font-medium">
                        In use
                      </span>
                    ) : null}
                  </button>
                )
              })}
            </div>

            {pending > 0 ? (
              <p className="text-sm">
                {pending === 1
                  ? '1 value is waiting for a decision'
                  : `${pending} values are waiting for a decision`}
                .{' '}
                <Link className="underline" to="/extraction-reviews">
                  Open the queue
                </Link>
                . Changing this setting leaves them alone — they are neither
                applied nor discarded.
              </p>
            ) : (
              <p className="text-muted-foreground text-sm">
                Nothing is waiting for a decision.
              </p>
            )}
          </>
        )}

        {error ? <p className="text-destructive text-sm">{error}</p> : null}
      </CardContent>
    </Card>
  )
}
