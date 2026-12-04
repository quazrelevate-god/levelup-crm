/**
 * Voice extraction mapping queries and mutations (docs/12).
 *
 * One workspace-scoped list plus four writes. The writes each invalidate the
 * list — a small enough set that a per-row cache would be more machinery than
 * it earns.
 */

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'

import { api } from '@/api/client'

export interface VoiceExtractionMapping {
  readonly id: string
  readonly disposition_name: string
  readonly target_field_key: string
  readonly min_confidence: number
  readonly is_enabled: boolean
  readonly created_at: string
  readonly updated_at: string
}

export interface VoiceExtractionMappingCreate {
  readonly disposition_name: string
  readonly target_field_key: string
  readonly min_confidence: number
  readonly is_enabled: boolean
}

export interface VoiceExtractionMappingUpdate {
  readonly disposition_name?: string
  readonly target_field_key?: string
  readonly min_confidence?: number
  readonly is_enabled?: boolean
}

const listKey = (workspaceId: string) => ['voice-extraction-mappings', workspaceId] as const

function base(workspaceId: string): string {
  return `/workspaces/${workspaceId}/voice/extraction-mappings`
}

export function useVoiceExtractionMappings(workspaceId: string) {
  return useQuery({
    queryKey: listKey(workspaceId),
    queryFn: () => api.get<VoiceExtractionMapping[]>(base(workspaceId)),
  })
}

function useInvalidate(workspaceId: string) {
  const queryClient = useQueryClient()
  return () => queryClient.invalidateQueries({ queryKey: listKey(workspaceId) })
}

export function useCreateVoiceExtractionMapping(workspaceId: string) {
  const invalidate = useInvalidate(workspaceId)
  return useMutation({
    mutationFn: (body: VoiceExtractionMappingCreate) =>
      api.post<VoiceExtractionMapping>(base(workspaceId), body),
    onSuccess: invalidate,
  })
}

export function useUpdateVoiceExtractionMapping(workspaceId: string) {
  const invalidate = useInvalidate(workspaceId)
  return useMutation({
    mutationFn: ({ id, body }: { id: string; body: VoiceExtractionMappingUpdate }) =>
      api.patch<VoiceExtractionMapping>(`${base(workspaceId)}/${id}`, body),
    onSuccess: invalidate,
  })
}

export function useDeleteVoiceExtractionMapping(workspaceId: string) {
  const invalidate = useInvalidate(workspaceId)
  return useMutation({
    mutationFn: (id: string) => api.delete<void>(`${base(workspaceId)}/${id}`),
    onSuccess: invalidate,
  })
}


/**
 * The AI-call eligibility gate: consent, and the calling window.
 *
 * Both parts are optional and independent, and both absent means no gate —
 * which is the default every workspace starts from. The server enforces this
 * on `POST /voice/calls`, so what this screen configures is a boundary, not a
 * disabled button.
 */

/** Which field records consent. Never a lead's answer, only the field. */
export interface ConsentFieldRef {
  readonly id: string
  readonly key: string
  readonly label: string
}

/** Times are `HH:MM:SS` from the API; `weekdays` is Monday-0. */
export interface CallingWindow {
  readonly start: string
  readonly end: string
  readonly weekdays: readonly number[] | null
}

export interface CallEligibility {
  readonly consent_field: ConsentFieldRef | null
  readonly window: CallingWindow | null
  /** The zone the window is read in — the workspace's, never the browser's. */
  readonly timezone: string
}

export interface CallEligibilityUpdate {
  readonly consent_field_id?: string | null
  readonly window?: { start: string; end: string; weekdays?: number[] } | null
}

const eligibilityKey = (workspaceId: string) => ['voice-call-eligibility', workspaceId] as const

function eligibilityBase(workspaceId: string): string {
  return `/workspaces/${workspaceId}/voice/call-eligibility`
}

export function useCallEligibility(workspaceId: string) {
  return useQuery({
    queryKey: eligibilityKey(workspaceId),
    queryFn: () => api.get<CallEligibility>(eligibilityBase(workspaceId)),
  })
}

export function useSetCallEligibility(workspaceId: string) {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: (body: CallEligibilityUpdate) =>
      api.put<CallEligibility>(eligibilityBase(workspaceId), body),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: eligibilityKey(workspaceId) }),
  })
}

export function useClearCallEligibility(workspaceId: string) {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: () => api.delete<void>(eligibilityBase(workspaceId)),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: eligibilityKey(workspaceId) }),
  })
}
