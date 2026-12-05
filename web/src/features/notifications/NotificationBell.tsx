/**
 * The notification bell (docs/27).
 *
 * A button with an unread badge, and a panel listing the twenty most recent.
 * Clicking one marks it read and goes to the lead — or to the call, when the
 * notification is about a call, because that is the page where a summary and
 * its extractions are actually verified.
 *
 * The list is not fetched until the panel opens: the badge is the only thing
 * that polls. Closed, this component costs one small request every thirty
 * seconds.
 */

import { useEffect, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { Bell, CheckCheck, PhoneOff, Phone, TriangleAlert, UserPlus } from 'lucide-react'

import { Button } from '@/components/ui/button'
import { cn } from '@/lib/utils'
import {
  useMarkNotificationsRead,
  useNotifications,
  useUnreadCount,
  type Notification,
  type NotificationKind,
} from '@/features/notifications/api'

const ICONS: Record<NotificationKind, typeof Bell> = {
  NEW_LEAD: UserPlus,
  AI_CALL_COMPLETED: Phone,
  AI_CALL_FAILED: PhoneOff,
  EXTRACTION_MISMATCH: TriangleAlert,
}

/** Relative where it helps, absolute once "3 days ago" stops being useful. */
function when(iso: string): string {
  const then = new Date(iso)
  const seconds = Math.round((Date.now() - then.getTime()) / 1000)
  if (seconds < 60) return 'just now'
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`
  if (seconds < 86_400) return `${Math.floor(seconds / 3600)}h ago`
  if (seconds < 604_800) return `${Math.floor(seconds / 86_400)}d ago`
  return then.toLocaleDateString()
}

export function NotificationBell({
  workspaceId,
}: {
  readonly workspaceId: string
}): React.JSX.Element {
  const [open, setOpen] = useState(false)
  const containerRef = useRef<HTMLDivElement | null>(null)
  const navigate = useNavigate()

  const unread = useUnreadCount(workspaceId)
  const list = useNotifications(workspaceId, { enabled: open })
  const markRead = useMarkNotificationsRead(workspaceId)

  const count = unread.data?.unread ?? 0

  // Close on an outside click or Escape. Native rather than a Radix popover
  // for the same reason the kit's other primitives are native: one panel in
  // the header does not earn a dependency.
  useEffect(() => {
    if (!open) return
    function onPointerDown(event: MouseEvent): void {
      if (!containerRef.current?.contains(event.target as Node)) setOpen(false)
    }
    function onKeyDown(event: KeyboardEvent): void {
      if (event.key === 'Escape') setOpen(false)
    }
    document.addEventListener('mousedown', onPointerDown)
    document.addEventListener('keydown', onKeyDown)
    return () => {
      document.removeEventListener('mousedown', onPointerDown)
      document.removeEventListener('keydown', onKeyDown)
    }
  }, [open])

  function openNotification(notification: Notification): void {
    if (notification.read_at === null) {
      markRead.mutate({ notification_ids: [notification.id] })
    }
    setOpen(false)
    // A call notification goes to the call, where the summary and the
    // extractions are; anything else goes to the lead.
    if (notification.call_id) {
      void navigate(`/calls/${notification.call_id}`)
    } else if (notification.lead_id) {
      // `?lead=` rather than a path segment: the lead detail is a panel
      // beside the list, not a page of its own.
      void navigate(`/leads?lead=${notification.lead_id}`)
    }
  }

  const items = list.data?.items ?? []

  return (
    <div className="relative" ref={containerRef}>
      <Button
        variant="ghost"
        size="icon"
        onClick={() => setOpen((previous) => !previous)}
        aria-label={count > 0 ? `Notifications (${count} unread)` : 'Notifications'}
        aria-expanded={open}
        aria-haspopup="true"
      >
        <Bell aria-hidden="true" />
        {count > 0 ? (
          <span
            className="bg-destructive text-destructive-foreground absolute -top-0.5 -right-0.5 flex min-w-4 items-center justify-center rounded-full px-1 text-[10px] leading-4 font-semibold"
            // The number is already in the button's accessible name.
            aria-hidden="true"
          >
            {count > 99 ? '99+' : count}
          </span>
        ) : null}
      </Button>

      {open ? (
        <div
          className="bg-popover text-popover-foreground absolute right-0 z-50 mt-2 w-[22rem] overflow-hidden rounded-lg border shadow-lg"
          role="dialog"
          aria-label="Notifications"
        >
          <div className="flex items-center justify-between border-b px-3 py-2">
            <span className="text-sm font-semibold">Notifications</span>
            {count > 0 ? (
              <Button
                variant="ghost"
                size="sm"
                onClick={() => markRead.mutate({ all: true })}
                disabled={markRead.isPending}
              >
                <CheckCheck aria-hidden="true" className="mr-1 size-3.5" />
                Mark all read
              </Button>
            ) : null}
          </div>

          <div className="max-h-[22rem] overflow-y-auto">
            {list.isPending ? (
              <p className="text-muted-foreground px-3 py-6 text-center text-sm">Loading…</p>
            ) : list.isError ? (
              <p className="text-destructive px-3 py-6 text-center text-sm">
                Notifications could not be loaded.
              </p>
            ) : items.length === 0 ? (
              <p className="text-muted-foreground px-3 py-6 text-center text-sm">
                Nothing yet. New leads and finished AI calls show up here.
              </p>
            ) : (
              <ul>
                {items.map((notification) => {
                  const Icon = ICONS[notification.kind] ?? Bell
                  const isUnread = notification.read_at === null
                  return (
                    <li key={notification.id}>
                      <button
                        type="button"
                        onClick={() => openNotification(notification)}
                        className={cn(
                          'hover:bg-accent flex w-full items-start gap-2.5 px-3 py-2.5 text-left transition-colors',
                          isUnread && 'bg-accent/40',
                        )}
                      >
                        <Icon
                          aria-hidden="true"
                          className={cn(
                            'mt-0.5 size-4 shrink-0',
                            notification.kind === 'AI_CALL_FAILED' && 'text-destructive',
                            notification.kind === 'EXTRACTION_MISMATCH' && 'text-amber-600',
                          )}
                        />
                        <span className="min-w-0 flex-1">
                          <span className="block text-sm leading-snug">
                            {notification.message}
                          </span>
                          <span className="text-muted-foreground mt-0.5 block text-xs">
                            {when(notification.created_at)}
                            {isUnread ? ' · unread' : ''}
                          </span>
                        </span>
                      </button>
                    </li>
                  )
                })}
              </ul>
            )}
          </div>
        </div>
      ) : null}
    </div>
  )
}
