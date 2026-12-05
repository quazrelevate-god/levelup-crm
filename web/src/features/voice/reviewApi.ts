/**
 * The extraction review queue's queries (docs/18).
 *
 * Kept apart from `features/voice/api.ts` because the two serve different
 * people. That file is settings: an admin mapping dispositions to fields, read
 * once when the integration is configured. This is daily work for whoever
 * reviews what the agent heard, and its queries poll.
 *
 * Every decision invalidates both the queue and the pending count, and the
 * lead's own queries too — accepting writes a field, so a lead panel left open
 * beside the queue would otherwise show the old value.
 */

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'

import { api } from '@/api/client'
import type { Page } from '@/api/types'

export type ExtractionMode = 'auto_write' | 'review'

export type ReviewStatus = 'PENDING' | 'ACCEPTED' | 'REJECTED'

export interface ExtractionModeState {
  readonly mode: ExtractionMode
  /** How much is waiting. The settings screen's real question. */
  readonly pending: number
}

export interface ExtractionReview {
  readonly id: string
  readonly lead_id: string
  readonly call_id: string
  /** The Bolna disposition, verbatim: which question produced this answer. */
  readonly disposition_name: string
  readonly target_field_key: string
  readonly target_field_label: string | null
  readonly extracted_value: unknown
  /** What the field held when the call finished — not what it holds now. */
  readonly original_value: unknown
  readonly confidence: string | null
  readonly status: ReviewStatus
  readonly accepted_value: unknown
  readonly rejection_reason: string | null
  readonly decided_at: string | null
  readonly decided_by_id: string | null
  readonly created_at: string
}

export interface ReviewDecisionResult {
  readonly review: ExtractionReview
  /** The lead's value changed while this row sat in the queue. */
  readonly stale: boolean
  readonly pending: number
}

/** Long enough to be free, short enough that two reviewers do not collide. */
export const PENDING_POLL_MS = 60_000

const modeKey = (workspaceId: string) => ['extraction-mode', workspaceId] as const
const queueKey = (workspaceId: string, filters: QueueFilters) =>
  ['extraction-reviews', workspaceId, filters] as const
const pendingKey = (workspaceId: string) => ['extraction-reviews', 'pending', workspaceId] as const

function base(workspaceId: string): string {
  return `/workspaces/${workspaceId}/voice`
}

export interface QueueFilters {
  readonly status?: ReviewStatus
  readonly lead_id?: string
  readonly call_id?: string
  readonly limit?: number
  readonly offset?: number
}

function search(filters: QueueFilters): string {
  const params = new URLSearchParams()
  if (filters.status) params.set('status', filters.status)
  if (filters.lead_id) params.set('lead_id', filters.lead_id)
  if (filters.call_id) params.set('call_id', filters.call_id)
  params.set('limit', String(filters.limit ?? 20))
  params.set('offset', String(filters.offset ?? 0))
  return params.toString()
}

// --- the mode ---------------------------------------------------------------

export function useExtractionMode(workspaceId: string) {
  return useQuery({
    queryKey: modeKey(workspaceId),
    queryFn: () => api.get<ExtractionModeState>(`${base(workspaceId)}/extraction-mode`),
  })
}

export function useSetExtractionMode(workspaceId: string) {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: (mode: ExtractionMode) =>
      api.put<ExtractionModeState>(`${base(workspaceId)}/extraction-mode`, { mode }),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: modeKey(workspaceId) }),
  })
}

// --- the queue --------------------------------------------------------------

export function useExtractionReviews(
  workspaceId: string,
  filters: QueueFilters = {},
  options: { enabled?: boolean } = {},
) {
  return useQuery({
    queryKey: queueKey(workspaceId, filters),
    queryFn: () =>
      api.get<Page<ExtractionReview>>(
        `${base(workspaceId)}/extraction-reviews?${search(filters)}`,
      ),
    enabled: options.enabled ?? true,
    // A refetch swaps rows in place rather than flashing an empty queue.
    placeholderData: (previous) => previous,
  })
}

export function usePendingReviewCount(workspaceId: string, options: { enabled?: boolean } = {}) {
  return useQuery({
    queryKey: pendingKey(workspaceId),
    queryFn: () =>
      api.get<{ pending: number }>(`${base(workspaceId)}/extraction-reviews/pending-count`),
    enabled: options.enabled ?? true,
    refetchInterval: PENDING_POLL_MS,
    refetchIntervalInBackground: false,
  })
}

/**
 * Accept or reject one row.
 *
 * `value` present means the reviewer edited the extraction before agreeing.
 * It is sent only when it was actually changed — an unchanged field must not
 * arrive as an edit, because the server records which it was.
 */
export function useDecideReview(workspaceId: string) {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: ({
      id,
      verb,
      value,
      reason,
    }: {
      id: string
      verb: 'accept' | 'reject'
      value?: unknown
      reason?: string
    }) =>
      api.post<ReviewDecisionResult>(
        `${base(workspaceId)}/extraction-reviews/${id}/${verb}`,
        verb === 'accept' ? (value === undefined ? {} : { value }) : { reason },
      ),
    onSuccess: () =>
      Promise.all([
        queryClient.invalidateQueries({ queryKey: ['extraction-reviews', workspaceId] }),
        queryClient.invalidateQueries({ queryKey: pendingKey(workspaceId) }),
        queryClient.invalidateQueries({ queryKey: modeKey(workspaceId) }),
        // Accepting wrote a lead field. A lead panel or list open beside the
        // queue would otherwise keep showing the value that was just replaced.
        queryClient.invalidateQueries({ queryKey: ['leads', workspaceId] }),
        queryClient.invalidateQueries({ queryKey: ['lead-search', workspaceId] }),
      ]),
  })
}
