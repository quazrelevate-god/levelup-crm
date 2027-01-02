/**
 * Saved filters, layouts and filtered search (M6).
 *
 * Search is a POST, not a GET with a query string: the DSL is a nested
 * document, and URL-encoding one would be unreadable in a log, would hit length
 * limits on a real filter, and would put a customer's values in a URL — which
 * is the one place they must never go.
 */

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'

import { api } from '@/api/client'
import type {
  FilterNode,
  FilterStats,
  Lead,
  LeadSearchRequest,
  Page,
  SavedFilter,
  SavedFilterVisibility,
  TableLayout,
} from '@/api/types'

const filtersKey = (workspaceId: string) => ['saved-filters', workspaceId] as const
const layoutKey = (workspaceId: string, filterId: string | null) =>
  ['table-layout', workspaceId, filterId ?? 'default'] as const

function base(workspaceId: string): string {
  return `/workspaces/${workspaceId}`
}

/** How often an open lead list re-checks for leads that arrived meanwhile. */
export const LEAD_LIST_POLL_MS = 60_000

/**
 * The same list while the AI is working through a batch.
 *
 * A minute is right for leads trickling in from an ad form, and far too slow
 * to watch a call land: the operator sees the lead ring, sees the summary
 * written on the lead screen, and the row behind it still says New for most of
 * a minute. Reported from production, 2027-01-02, as "it only moves after I
 * refresh the page". It was never stale — just a minute behind.
 *
 * Ten seconds costs six list queries a minute on one focused tab, and only on
 * the tabs of a company whose AI calling is switched on. When it is off the
 * list falls back to the minute.
 */
export const LEAD_LIST_CALLING_POLL_MS = 10_000

/**
 * The lead list, filtered.
 *
 * `keepPreviousData` matters more here than it looks: without it, paging or
 * changing a sort blanks the table for the length of a round trip, and on a
 * 50,000-lead workspace that reads as the filter having broken. It is also
 * what makes the poll below invisible: a refetch swaps the rows in place
 * instead of flashing an empty table every minute.
 *
 * **The poll.** A lead that arrives from an ad form should appear without
 * somebody pressing reload. A minute, not the badge's thirty seconds: this
 * request filters and projects a page of leads, where the badge is a count
 * over a partial index, so it is the more expensive of the two by a wide
 * margin and nobody is watching the list for a specific second. Background
 * tabs do not poll at all — `refetchIntervalInBackground` stays false, so a
 * forgotten tab costs nothing until it is looked at again.
 */
export function useLeadSearch(
  workspaceId: string,
  request: LeadSearchRequest,
  options: { readonly refetchInterval?: number } = {},
) {
  return useQuery({
    queryKey: ['lead-search', workspaceId, request] as const,
    placeholderData: (previous) => previous,
    queryFn: () => api.post<Page<Lead>>(`${base(workspaceId)}/leads/search`, request),
    refetchInterval: options.refetchInterval ?? LEAD_LIST_POLL_MS,
    refetchIntervalInBackground: false,
  })
}

export function useSavedFilters(workspaceId: string) {
  return useQuery({
    queryKey: filtersKey(workspaceId),
    queryFn: () => api.get<SavedFilter[]>(`${base(workspaceId)}/filters`),
  })
}

export function useFilterStats(workspaceId: string, filterId: string | null) {
  return useQuery({
    queryKey: ['filter-stats', workspaceId, filterId] as const,
    enabled: filterId !== null,
    queryFn: () => api.get<FilterStats>(`${base(workspaceId)}/filters/${filterId as string}/stats`),
  })
}

export function useCreateFilter(workspaceId: string) {
  const client = useQueryClient()
  return useMutation({
    mutationFn: (body: {
      name: string
      description?: string | null
      definition: FilterNode
      visibility: SavedFilterVisibility
      template_id?: string | null
    }) => api.post<SavedFilter>(`${base(workspaceId)}/filters`, body),
    onSuccess: () => client.invalidateQueries({ queryKey: filtersKey(workspaceId) }),
  })
}

export function useUpdateFilter(workspaceId: string) {
  const client = useQueryClient()
  return useMutation({
    mutationFn: ({ id, ...body }: { id: string } & Record<string, unknown>) =>
      api.patch<SavedFilter>(`${base(workspaceId)}/filters/${id}`, body),
    onSuccess: () => client.invalidateQueries({ queryKey: filtersKey(workspaceId) }),
  })
}

export function useDuplicateFilter(workspaceId: string) {
  const client = useQueryClient()
  return useMutation({
    mutationFn: (id: string) =>
      api.post<SavedFilter>(`${base(workspaceId)}/filters/${id}/duplicate`, {}),
    onSuccess: () => client.invalidateQueries({ queryKey: filtersKey(workspaceId) }),
  })
}

export function useArchiveFilter(workspaceId: string) {
  const client = useQueryClient()
  return useMutation({
    mutationFn: (id: string) => api.delete<SavedFilter>(`${base(workspaceId)}/filters/${id}`),
    onSuccess: () => client.invalidateQueries({ queryKey: filtersKey(workspaceId) }),
  })
}

export function useReorderFilters(workspaceId: string) {
  const client = useQueryClient()
  return useMutation({
    mutationFn: (filter_ids: readonly string[]) =>
      api.patch<SavedFilter[]>(`${base(workspaceId)}/filters/reorder`, { filter_ids }),
    onSuccess: () => client.invalidateQueries({ queryKey: filtersKey(workspaceId) }),
  })
}

export function useTableLayout(workspaceId: string, filterId: string | null) {
  return useQuery({
    queryKey: layoutKey(workspaceId, filterId),
    queryFn: () =>
      api.get<TableLayout | null>(`${base(workspaceId)}/layouts`, {
        query: filterId ? { filter_id: filterId } : {},
      }),
  })
}

export function useSaveLayout(workspaceId: string, filterId: string | null) {
  const client = useQueryClient()
  return useMutation({
    mutationFn: (body: {
      columns: readonly string[]
      column_widths?: Record<string, number>
      sort_key?: string | null
      sort_desc?: boolean
    }) =>
      api.put<TableLayout>(`${base(workspaceId)}/layouts`, body, {
        query: filterId ? { filter_id: filterId } : {},
      }),
    onSuccess: () => client.invalidateQueries({ queryKey: layoutKey(workspaceId, filterId) }),
  })
}
