/**
 * The notification bell's queries (docs/27).
 *
 * Two queries with deliberately different costs. The badge count is polled;
 * the list is not fetched until the dropdown opens. That split exists on the
 * server too — `unread-count` is a `count(*)` over a partial index, while the
 * list projects a lead per row — and honouring it here is what keeps an idle
 * tab from re-projecting twenty leads every half minute.
 *
 * Polling rather than a socket: this is an admin console, and a websocket's
 * operational cost (a second protocol, reconnection, server-side fan-out)
 * buys nothing a 30-second poll does not already give. The same decision the
 * AI call summary card already made for the same reason.
 */

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'

import { api } from '@/api/client'
import type { Page } from '@/api/types'

/** Kept as the server's strings; the UI switches on them for an icon. */
export type NotificationKind =
  | 'NEW_LEAD'
  | 'AI_CALL_COMPLETED'
  | 'AI_CALL_FAILED'
  | 'EXTRACTION_MISMATCH'

export interface Notification {
  readonly id: string
  readonly kind: NotificationKind
  /** Built server-side from this reader's projected view of the lead. */
  readonly message: string
  readonly lead_headline: string | null
  readonly lead_id: string | null
  readonly call_id: string | null
  readonly read_at: string | null
  readonly created_at: string
}

export interface UnreadCount {
  readonly unread: number
}

/** How often the badge re-checks. Long enough to be free, short enough to notice. */
export const UNREAD_POLL_MS = 30_000

/**
 * How often it re-checks while an AI call is actually on the phone.
 *
 * Thirty seconds is right for a bell nobody is watching and wrong for the one
 * moment somebody is: a call ends and the operator is looking at the screen
 * waiting to see it land. This is the same bargain `useBulkCallStatus` already
 * strikes — quick while something is happening, cheap the rest of the time —
 * so an idle workspace pays nothing for it.
 */
export const UNREAD_POLL_LIVE_MS = 5_000

const unreadKey = (workspaceId: string) => ['notifications', 'unread', workspaceId] as const
const listKey = (workspaceId: string) => ['notifications', 'list', workspaceId] as const

function base(workspaceId: string): string {
  return `/workspaces/${workspaceId}/notifications`
}

export function useUnreadCount(workspaceId: string, { live = false }: { live?: boolean } = {}) {
  return useQuery({
    queryKey: unreadKey(workspaceId),
    queryFn: () => api.get<UnreadCount>(`${base(workspaceId)}/unread-count`),
    refetchInterval: live ? UNREAD_POLL_LIVE_MS : UNREAD_POLL_MS,
    // A badge that keeps counting while the tab is in the background is
    // wasted requests; it refetches on focus instead.
    refetchIntervalInBackground: false,
  })
}

/**
 * The dropdown's list. `enabled` is the open state, so a closed bell costs
 * nothing beyond its count.
 */
export function useNotifications(workspaceId: string, { enabled }: { enabled: boolean }) {
  return useQuery({
    queryKey: listKey(workspaceId),
    queryFn: () => api.get<Page<Notification>>(`${base(workspaceId)}?limit=20`),
    enabled,
  })
}

export function useMarkNotificationsRead(workspaceId: string) {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: (body: { notification_ids?: string[]; all?: boolean }) =>
      api.post<UnreadCount>(`${base(workspaceId)}/mark-read`, body),
    // The response already carries the new count, but the *list* has stale
    // `read_at`s, so both keys are invalidated rather than one patched.
    onSuccess: () =>
      Promise.all([
        queryClient.invalidateQueries({ queryKey: unreadKey(workspaceId) }),
        queryClient.invalidateQueries({ queryKey: listKey(workspaceId) }),
      ]),
  })
}
