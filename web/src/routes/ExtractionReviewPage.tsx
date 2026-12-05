/**
 * Extraction review — the queue (docs/28).
 *
 * Its own route rather than a panel inside Settings, which is the one layout
 * decision here worth justifying. Settings is admin-only: reaching the voice
 * screens needs `automations.manage_webhooks`. The person who should work this
 * queue is whoever knows what the caller actually said — often a telecaller,
 * who holds no such grant. Burying the queue behind the Settings door would
 * make it unreachable for exactly the person it exists for.
 *
 * It is grouped with the manager's day in the sidebar rather than the
 * caller's, because a workspace in auto-write mode — the default — never has
 * anything here.
 *
 * `?call=` narrows to one call, which is how the notification bell's link
 * arrives: a reviewer who followed "3 values awaiting review" wants that
 * call's three rows, not the whole backlog.
 */

import { useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'

import { Button } from '@/components/ui/button'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import { useAuth } from '@/features/auth/context'
import { ExtractionReviewCard } from '@/features/voice/ExtractionReviewCard'
import {
  useExtractionReviews,
  type ReviewStatus,
} from '@/features/voice/reviewApi'

const TABS: readonly { readonly status: ReviewStatus; readonly label: string }[] = [
  { status: 'PENDING', label: 'Waiting' },
  { status: 'ACCEPTED', label: 'Accepted' },
  { status: 'REJECTED', label: 'Rejected' },
]

export function ExtractionReviewPage(): React.JSX.Element {
  const { activeWorkspaceId } = useAuth()
  const [searchParams] = useSearchParams()
  const callId = searchParams.get('call') ?? undefined
  const [status, setStatus] = useState<ReviewStatus>('PENDING')
  const [staleNotice, setStaleNotice] = useState(false)

  const workspaceId = activeWorkspaceId ?? ''
  const queue = useExtractionReviews(
    workspaceId,
    { status, call_id: callId, limit: 50 },
    { enabled: Boolean(workspaceId) },
  )

  const items = queue.data?.items ?? []

  return (
    <div className="space-y-4">
      <div>
        <h1 className="text-xl font-semibold">Extraction review</h1>
        <p className="text-muted-foreground mt-1 text-sm">
          What the AI heard on a call, before it is written to a lead. Nothing
          here has changed a lead yet.
        </p>
      </div>

      {callId ? (
        <p className="text-muted-foreground text-sm">
          Showing one call only.{' '}
          <Link className="underline" to="/extraction-reviews">
            Show the whole queue
          </Link>
          .
        </p>
      ) : null}

      <div className="flex flex-wrap gap-2">
        {TABS.map((tab) => (
          <Button
            key={tab.status}
            size="sm"
            variant={status === tab.status ? 'default' : 'outline'}
            onClick={() => setStatus(tab.status)}
          >
            {tab.label}
          </Button>
        ))}
      </div>

      {staleNotice ? (
        <p className="rounded-md border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-sm text-amber-700 dark:text-amber-400">
          That lead had been edited since the call finished, so the value you
          accepted replaced a newer one. The change is on the lead’s timeline if
          it needs undoing.
        </p>
      ) : null}

      <Card>
        <CardHeader>
          <CardTitle>
            {TABS.find((tab) => tab.status === status)?.label}
            {queue.data ? ` (${queue.data.total})` : ''}
          </CardTitle>
        </CardHeader>
        <CardContent>
          {queue.isPending ? (
            <p className="text-muted-foreground text-sm">Loading…</p>
          ) : queue.isError ? (
            <p className="text-destructive text-sm">The queue could not be loaded.</p>
          ) : items.length === 0 ? (
            <p className="text-muted-foreground text-sm">
              {status === 'PENDING'
                ? 'Nothing is waiting. Finished AI calls show up here when this workspace reviews extractions instead of applying them automatically.'
                : 'Nothing here yet.'}
            </p>
          ) : (
            <ul className="space-y-3">
              {items.map((review) => (
                <ExtractionReviewCard
                  key={review.id}
                  workspaceId={workspaceId}
                  review={review}
                  onDecided={(stale) => setStaleNotice(stale)}
                />
              ))}
            </ul>
          )}
        </CardContent>
      </Card>
    </div>
  )
}
