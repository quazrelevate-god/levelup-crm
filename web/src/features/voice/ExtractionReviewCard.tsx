/**
 * One queued extraction, as a decision (docs/18).
 *
 * The comparison is the whole screen: what the field holds, what the agent
 * heard, and whether they disagree. The brief this came from asks that form
 * data never be overwritten automatically, so the question this card has to
 * answer in one glance is "is the AI right, and is it worth replacing what is
 * already there".
 *
 * Three things the layout is doing deliberately.
 *
 * **The original is on the left and is never editable.** It is frozen at the
 * moment the call finished, which is also what the server compares against to
 * detect a lead edited while the row sat in the queue. Showing today's value
 * instead would quietly redefine what the reviewer is agreeing to.
 *
 * **"Same" is called out rather than left to be noticed.** A row whose values
 * match is not a judgment call, and saying so saves reading two strings
 * character by character.
 *
 * **Editing the extracted value is accepting it, not a separate step.** The
 * reviewer who can hear what the agent misheard should fix it in the same
 * action — otherwise they accept something wrong and then edit the lead, which
 * is two entries on the timeline for one decision.
 */

import { useState } from 'react'

import { ApiError } from '@/api/client'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label as FieldLabel } from '@/components/ui/label'
import { cn } from '@/lib/utils'
import { useDecideReview, type ExtractionReview } from '@/features/voice/reviewApi'

function message(cause: unknown): string {
  if (!(cause instanceof ApiError)) return 'That decision failed.'
  if (cause.code === 'already_decided') {
    return 'Somebody else already decided this one. Reload to see what they chose.'
  }
  if (cause.code === 'field_not_editable') {
    return 'Your permission template does not allow editing this field, so you cannot accept it. You can still reject it.'
  }
  if (cause.code === 'insufficient_permissions') {
    return 'Your permission template does not allow updating leads.'
  }
  return cause.message || 'That decision failed.'
}

/** Values arrive as whatever the field type stores, so render, never assume. */
function show(value: unknown): string {
  if (value === null || value === undefined || value === '') return '—'
  if (typeof value === 'string') return value
  if (typeof value === 'number' || typeof value === 'boolean') return String(value)
  return JSON.stringify(value)
}

/** The text an editable extraction starts from. Objects are not editable here. */
function editable(value: unknown): string | null {
  if (typeof value === 'string') return value
  if (typeof value === 'number' || typeof value === 'boolean') return String(value)
  return null
}

export function ExtractionReviewCard({
  workspaceId,
  review,
  onDecided,
}: {
  readonly workspaceId: string
  readonly review: ExtractionReview
  readonly onDecided?: (stale: boolean) => void
}): React.JSX.Element {
  const decide = useDecideReview(workspaceId)
  const startsAs = editable(review.extracted_value)
  const [draft, setDraft] = useState<string | null>(startsAs)
  const [rejecting, setRejecting] = useState(false)
  const [reason, setReason] = useState('')
  const [error, setError] = useState<string | null>(null)

  const unchanged = draft === startsAs
  const same = show(review.original_value) === show(review.extracted_value)
  const decided = review.status !== 'PENDING'

  async function run(verb: 'accept' | 'reject'): Promise<void> {
    setError(null)
    try {
      const result = await decide.mutateAsync({
        id: review.id,
        verb,
        // Sent only when actually edited: the server records whether the
        // reviewer accepted as heard or corrected it, and an untouched input
        // must not arrive as a correction.
        value: verb === 'accept' && !unchanged ? draft : undefined,
        reason: verb === 'reject' ? reason.trim() || undefined : undefined,
      })
      onDecided?.(result.stale)
    } catch (cause) {
      setError(message(cause))
    }
  }

  const confidence = review.confidence === null ? null : Number(review.confidence)

  return (
    <li className="rounded-lg border p-3">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <div className="min-w-0">
          <p className="text-sm font-semibold">
            {review.target_field_label ?? review.target_field_key}
          </p>
          <p className="text-muted-foreground text-xs">
            from “{review.disposition_name}”
            {confidence === null ? (
              <span> · no confidence reported</span>
            ) : (
              <span> · confidence {(confidence * 100).toFixed(0)}%</span>
            )}
          </p>
        </div>
        {decided ? (
          <span className="text-muted-foreground text-xs font-medium uppercase">
            {review.status.toLowerCase()}
          </span>
        ) : same ? (
          // Not a judgment call: say so rather than leaving two identical
          // strings to be compared by eye.
          <span className="text-muted-foreground rounded-full border px-2 py-0.5 text-xs">
            Same as stored
          </span>
        ) : (
          <span className="rounded-full border border-amber-500/40 bg-amber-500/10 px-2 py-0.5 text-xs text-amber-700 dark:text-amber-400">
            Differs
          </span>
        )}
      </div>

      <div className="mt-3 grid gap-3 sm:grid-cols-2">
        <div>
          <FieldLabel className="text-muted-foreground text-xs">
            On the lead when the call ended
          </FieldLabel>
          <p
            className={cn(
              'mt-1 rounded-md border bg-muted/40 px-2.5 py-2 text-sm break-words',
              show(review.original_value) === '—' && 'text-muted-foreground',
            )}
          >
            {show(review.original_value)}
          </p>
        </div>

        <div>
          <FieldLabel className="text-muted-foreground text-xs" htmlFor={`heard-${review.id}`}>
            What the AI heard
          </FieldLabel>
          {decided || draft === null ? (
            <p className="mt-1 rounded-md border px-2.5 py-2 text-sm break-words">
              {show(decided ? review.accepted_value ?? review.extracted_value : review.extracted_value)}
            </p>
          ) : (
            <Input
              id={`heard-${review.id}`}
              className="mt-1"
              value={draft}
              onChange={(event) => setDraft(event.target.value)}
            />
          )}
          {draft !== null && !decided && !unchanged ? (
            <p className="text-muted-foreground mt-1 text-xs">
              Edited. Accepting writes what is in the box, and the original
              extraction is kept as a record of what was heard.
            </p>
          ) : null}
        </div>
      </div>

      {decided ? (
        review.rejection_reason ? (
          <p className="text-muted-foreground mt-2 text-xs">
            Reason: {review.rejection_reason}
          </p>
        ) : null
      ) : (
        <div className="mt-3 flex flex-wrap items-center gap-2">
          <Button size="sm" onClick={() => void run('accept')} disabled={decide.isPending}>
            {unchanged ? 'Accept' : 'Accept edit'}
          </Button>
          {rejecting ? (
            <>
              <Input
                className="h-8 max-w-xs"
                placeholder="Why? (optional)"
                value={reason}
                onChange={(event) => setReason(event.target.value)}
              />
              <Button
                size="sm"
                variant="destructive"
                onClick={() => void run('reject')}
                disabled={decide.isPending}
              >
                Confirm reject
              </Button>
              <Button size="sm" variant="ghost" onClick={() => setRejecting(false)}>
                Cancel
              </Button>
            </>
          ) : (
            <Button size="sm" variant="outline" onClick={() => setRejecting(true)}>
              Reject
            </Button>
          )}
        </div>
      )}

      {error ? <p className="text-destructive mt-2 text-sm">{error}</p> : null}
    </li>
  )
}
