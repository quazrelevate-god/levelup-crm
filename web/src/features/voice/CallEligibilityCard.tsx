/**
 * Settings → Voice extraction → "Before an AI call is placed".
 *
 * Two independent gates, both off by default: a lead field that must be
 * truthy before the lead is called, and the hours during which calling is
 * permitted. The server refuses `POST /voice/calls` when either fails, so
 * this screen configures a real boundary rather than a greyed-out button.
 *
 * The window's hours are the *workspace's*, not the browser's — the timezone
 * is shown next to the inputs because "09:00" is meaningless without it.
 */

import { useEffect, useMemo, useState } from 'react'

import { ApiError } from '@/api/client'
import type { LeadField } from '@/api/types'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import { Checkbox } from '@/components/ui/checkbox'
import { Input } from '@/components/ui/input'
import { Label as FieldLabel } from '@/components/ui/label'
import { Select } from '@/components/ui/select'
import {
  useCallEligibility,
  useClearCallEligibility,
  useSetCallEligibility,
  type CallEligibility,
} from '@/features/voice/api'

/** Monday-0, matching the API and `Date.prototype.getDay()` shifted by one. */
const DAY_LABELS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'] as const
const EVERY_DAY = [0, 1, 2, 3, 4, 5, 6]

function message(cause: unknown): string {
  if (!(cause instanceof ApiError)) return 'That action failed.'
  if (cause.code === 'insufficient_permissions') {
    return 'Your permission template does not allow managing integrations.'
  }
  if (cause.code === 'consent_field_hidden') {
    return 'That field is hidden, so consent could never be confirmed and every AI call would be refused. Unhide it first.'
  }
  if (cause.code === 'not_found') {
    return 'That lead field is not in this workspace.'
  }
  return cause.message
}

/** `HH:MM:SS` from the API, `HH:MM` for an `<input type="time">`. */
function toInputTime(value: string | undefined): string {
  return value ? value.slice(0, 5) : ''
}

interface FormState {
  readonly consentFieldId: string
  readonly windowOn: boolean
  readonly start: string
  readonly end: string
  readonly weekdays: readonly number[]
}

function toFormState(current: CallEligibility | undefined): FormState {
  return {
    consentFieldId: current?.consent_field?.id ?? '',
    windowOn: Boolean(current?.window),
    start: toInputTime(current?.window?.start) || '09:00',
    end: toInputTime(current?.window?.end) || '20:00',
    weekdays: current?.window?.weekdays ?? EVERY_DAY,
  }
}

export function CallEligibilityCard({
  workspaceId,
  leadFields,
}: {
  readonly workspaceId: string
  readonly leadFields: readonly LeadField[]
}): React.JSX.Element {
  const eligibility = useCallEligibility(workspaceId)
  const save = useSetCallEligibility(workspaceId)
  const clear = useClearCallEligibility(workspaceId)

  const [form, setForm] = useState<FormState>(() => toFormState(eligibility.data))
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)

  // Re-seed once the query resolves, and after a save, so the form always
  // shows what is actually stored rather than a stale draft.
  useEffect(() => {
    if (eligibility.data) setForm(toFormState(eligibility.data))
  }, [eligibility.data])

  const candidates = useMemo(
    () => leadFields.filter((field) => !field.is_hidden),
    [leadFields],
  )

  const configured = Boolean(eligibility.data?.consent_field || eligibility.data?.window)

  function toggleDay(day: number): void {
    setForm((previous) => ({
      ...previous,
      weekdays: previous.weekdays.includes(day)
        ? previous.weekdays.filter((d) => d !== day)
        : [...previous.weekdays, day].sort((a, b) => a - b),
    }))
  }

  async function submit(): Promise<void> {
    setError(null)
    setNotice(null)
    if (form.windowOn) {
      if (!form.start || !form.end) {
        setError('A window needs both a start and an end time.')
        return
      }
      if (form.start === form.end) {
        setError('The start and end cannot be the same time — that window is empty.')
        return
      }
      if (form.weekdays.length === 0) {
        setError('Pick at least one day, or switch the window off.')
        return
      }
    }
    try {
      await save.mutateAsync({
        consent_field_id: form.consentFieldId || null,
        window: form.windowOn
          ? { start: form.start, end: form.end, weekdays: [...form.weekdays] }
          : null,
      })
      setNotice('Saved.')
    } catch (cause) {
      setError(message(cause))
    }
  }

  async function removeGate(): Promise<void> {
    if (
      !window.confirm(
        'Remove the gate? AI calls will then be placed to any lead, at any hour, with no consent check.',
      )
    ) {
      return
    }
    setError(null)
    setNotice(null)
    try {
      await clear.mutateAsync()
      setNotice('Gate removed. AI calls are no longer restricted.')
    } catch (cause) {
      setError(message(cause))
    }
  }

  const busy = save.isPending || clear.isPending

  return (
    <Card>
      <CardHeader>
        <CardTitle>Before an AI call is placed</CardTitle>
        <p className="text-muted-foreground mt-1 text-sm">
          Two optional checks. Both are enforced on the server, so they hold for anything that
          asks the CRM to dial &mdash; not just this interface. Leave both off and AI calls behave
          exactly as they do today.
        </p>
      </CardHeader>
      <CardContent className="space-y-6">
        {error ? (
          <p className="text-destructive text-sm" role="alert">
            {error}
          </p>
        ) : null}
        {notice ? <p className="text-muted-foreground text-sm">{notice}</p> : null}

        <div className="space-y-2">
          <FieldLabel htmlFor="consent-field">Require consent recorded in</FieldLabel>
          <Select
            id="consent-field"
            value={form.consentFieldId}
            onChange={(event) =>
              setForm((previous) => ({ ...previous, consentFieldId: event.target.value }))
            }
          >
            <option value="">No consent check</option>
            {candidates.map((field) => (
              <option key={field.id} value={field.id}>
                {field.label}
              </option>
            ))}
          </Select>
          <p className="text-muted-foreground text-xs">
            A lead whose value here is empty, false or &ldquo;no&rdquo; is not called. A checkbox
            field is the usual choice. If this field is later hidden or deleted, every AI call is
            refused rather than quietly allowed.
          </p>
        </div>

        <div className="space-y-3">
          <label className="flex items-center gap-2 text-sm font-medium">
            <Checkbox
              checked={form.windowOn}
              onChange={(event) =>
                setForm((previous) => ({ ...previous, windowOn: event.target.checked }))
              }
            />
            Only call during set hours
          </label>

          {form.windowOn ? (
            <div className="space-y-3 pl-6">
              <div className="flex flex-wrap items-end gap-3">
                <div className="space-y-1">
                  <FieldLabel htmlFor="window-start">From</FieldLabel>
                  <Input
                    id="window-start"
                    type="time"
                    value={form.start}
                    onChange={(event) =>
                      setForm((previous) => ({ ...previous, start: event.target.value }))
                    }
                  />
                </div>
                <div className="space-y-1">
                  <FieldLabel htmlFor="window-end">To</FieldLabel>
                  <Input
                    id="window-end"
                    type="time"
                    value={form.end}
                    onChange={(event) =>
                      setForm((previous) => ({ ...previous, end: event.target.value }))
                    }
                  />
                </div>
                <p className="text-muted-foreground pb-2 text-xs">
                  {eligibility.data?.timezone ?? 'the workspace timezone'}
                </p>
              </div>
              <div className="flex flex-wrap gap-3">
                {DAY_LABELS.map((label, day) => (
                  <label key={label} className="flex items-center gap-1.5 text-sm">
                    <Checkbox
                      checked={form.weekdays.includes(day)}
                      onChange={() => toggleDay(day)}
                    />
                    {label}
                  </label>
                ))}
              </div>
            </div>
          ) : null}
        </div>

        <div className="flex items-center gap-3">
          <Button onClick={() => void submit()} disabled={busy}>
            {save.isPending ? 'Saving…' : 'Save'}
          </Button>
          {configured ? (
            <Button variant="outline" onClick={() => void removeGate()} disabled={busy}>
              Remove gate
            </Button>
          ) : null}
        </div>
      </CardContent>
    </Card>
  )
}
