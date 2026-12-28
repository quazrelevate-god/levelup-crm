/**
 * The pop-up that says a call just ended (docs/27).
 *
 * The bell is a place you go and look. This is the opposite: an AI call ends
 * while the operator is doing something else, and the thing they want to know
 * — whose call, and what it changed — should arrive without being asked for.
 *
 * **It invents nothing.** The sentence is the server's `message`, rendered per
 * reader through `LeadService.project`, so a toast can never show a field this
 * member is not granted View on. This component decides *when* to show, never
 * *what* to say.
 *
 * **It adds no polling of its own.** The unread count is already polled by the
 * bell; this watches that number, and only when it goes up does it fetch the
 * list. While a call is actually in progress the count polls faster, which is
 * the whole reason a finished call appears in seconds rather than in up to
 * half a minute.
 *
 * Unread is deliberately not the test for showing one. A toast is shown once
 * per browser tab, for calls that finish *while the tab is open*: marking
 * something read in another tab should not re-pop it here, and six unread
 * notifications from yesterday should not avalanche onto the screen at login.
 * "While the tab is open" is decided by identity — the ids present when it
 * opened are the baseline — and never by comparing the browser's clock to the
 * server's, which a drifting clock would turn into permanent silence.
 */

import { useEffect, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { Phone, PhoneOff, X } from 'lucide-react'

import { Button } from '@/components/ui/button'
import { useBulkCallStatus } from '@/features/calls/scheduled'
import {
  useMarkNotificationsRead,
  useNotifications,
  useUnreadCount,
  type Notification,
} from '@/features/notifications/api'

/** Long enough to read two lines without hunting for the dismiss button. */
const DISMISS_AFTER_MS = 12_000

/** A ceiling, so a batch of twenty finishing at once cannot bury the page. */
const MAX_ON_SCREEN = 3

export function CallToasts({ workspaceId }: { readonly workspaceId: string }): React.JSX.Element {
  const navigate = useNavigate()
  const bulk = useBulkCallStatus(workspaceId)
  const live = (bulk.data?.on_calls ?? 0) > 0 || (bulk.data?.waiting ?? 0) > 0
  const unread = useUnreadCount(workspaceId, { live })
  // Never fetched on a schedule: `refetch` is called below, only when the
  // unread count has actually risen.
  const list = useNotifications(workspaceId, { enabled: false })
  const markRead = useMarkNotificationsRead(workspaceId)

  const [shown, setShown] = useState<readonly Notification[]>([])
  // Every notification this tab has already accounted for: the ones that
  // existed when it opened, plus the ones it has popped since.
  const seen = useRef<Set<string>>(new Set())
  // Until the baseline has been taken, nothing pops. Identity, not time:
  // comparing `created_at` against `Date.now()` would make a browser clock
  // that runs a minute fast suppress every toast, silently and forever.
  const primed = useRef(false)
  const lastCount = useRef<number | null>(null)

  const count = unread.data?.unread ?? null
  const refetch = list.refetch

  // One fetch when the tab opens, to learn what is already there. Without it
  // the first rise in the count would pop whatever else happens to be on the
  // page alongside the new row.
  useEffect(() => {
    void refetch()
  }, [refetch])

  useEffect(() => {
    if (count === null) return
    const before = lastCount.current
    lastCount.current = count
    // The first reading is the baseline, not news.
    if (before === null || count <= before) return
    void refetch()
  }, [count, refetch])

  const rows = list.data?.items
  useEffect(() => {
    if (!rows) return
    if (!primed.current) {
      for (const row of rows) seen.current.add(row.id)
      primed.current = true
      return
    }
    const fresh = rows.filter(
      (row) =>
        (row.kind === 'AI_CALL_COMPLETED' || row.kind === 'AI_CALL_FAILED') &&
        !seen.current.has(row.id),
    )
    for (const row of rows) seen.current.add(row.id)
    if (fresh.length === 0) return
    setShown((current) => [...fresh, ...current].slice(0, MAX_ON_SCREEN))
  }, [rows])

  // One timer per toast, cleared on unmount so a dismissed toast cannot be
  // dismissed twice.
  useEffect(() => {
    if (shown.length === 0) return
    const timers = shown.map((row) =>
      setTimeout(
        () => setShown((current) => current.filter((candidate) => candidate.id !== row.id)),
        DISMISS_AFTER_MS,
      ),
    )
    return () => {
      for (const timer of timers) clearTimeout(timer)
    }
  }, [shown])

  if (shown.length === 0) return <></>

  return (
    <div
      // `polite`, not `assertive`: a finished call is worth announcing and
      // never worth interrupting what a screen reader is already saying.
      role="status"
      aria-live="polite"
      aria-label="Call updates"
      className="pointer-events-none fixed right-4 bottom-4 z-50 flex w-[min(22rem,calc(100vw-2rem))] flex-col gap-2"
    >
      {shown.map((row) => {
        const Icon = row.kind === 'AI_CALL_FAILED' ? PhoneOff : Phone
        const dismiss = () =>
          setShown((current) => current.filter((candidate) => candidate.id !== row.id))
        return (
          <div
            key={row.id}
            className="bg-card text-card-foreground pointer-events-auto flex items-start gap-3 rounded-lg border p-3 shadow-lg"
          >
            <Icon
              aria-hidden="true"
              className={
                row.kind === 'AI_CALL_FAILED'
                  ? 'text-destructive mt-0.5 size-4 shrink-0'
                  : 'text-success mt-0.5 size-4 shrink-0'
              }
            />
            <div className="min-w-0 flex-1">
              <p className="text-sm">{row.message}</p>
              {row.lead_id ? (
                <Button
                  variant="link"
                  size="sm"
                  className="h-auto p-0 text-xs"
                  onClick={() => {
                    markRead.mutate({ notification_ids: [row.id] })
                    dismiss()
                    // Exactly where the bell sends the same notification: the
                    // call page when there is one, because that is where the
                    // summary and the extracted values are checked; otherwise
                    // the lead panel beside the list.
                    void navigate(
                      row.call_id ? `/calls/${row.call_id}` : `/leads?lead=${row.lead_id}`,
                    )
                  }}
                >
                  Open the lead
                </Button>
              ) : null}
            </div>
            <Button
              variant="ghost"
              size="icon"
              className="size-6 shrink-0"
              aria-label="Dismiss"
              onClick={dismiss}
            >
              <X aria-hidden="true" className="size-3.5" />
            </Button>
          </div>
        )
      })}
    </div>
  )
}
