/**
 * The automatic calling switch, on the dashboard (docs/30).
 *
 * On the dashboard rather than buried in Settings because it is the one
 * control an operator reaches for during a working day: leads land, and this
 * says whether the AI is ringing them. The waiting count beside it is the
 * whole point — "on" with nothing waiting and "on" with 180 waiting are very
 * different situations, and a bare toggle cannot tell them apart.
 *
 * Admins only. The endpoint refuses anybody else, so showing the control to a
 * caller who cannot use it would only produce a 403 they cannot act on.
 */

import { ApiError } from '@/api/client'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import { Switch } from '@/components/ui/switch'
import { usePermissions } from '@/features/auth/usePermissions'

import { useAutoCall, useSetAutoCall } from './api'

function message(error: unknown): string {
  return error instanceof ApiError ? error.message : 'Something went wrong'
}

export function AutoCallCard({ workspaceId }: { readonly workspaceId: string }) {
  const { isAdmin } = usePermissions()
  const setting = useAutoCall(workspaceId)
  const save = useSetAutoCall(workspaceId)

  if (!isAdmin || setting.isLoading || !setting.data) return null
  const current = setting.data

  // `waiting` is the server's to report, never ours to send back.
  const update = (patch: Partial<Omit<typeof current, 'waiting'>>) => {
    save.mutate({
      enabled: current.enabled,
      retry_unanswered: current.retry_unanswered,
      retry_after_minutes: current.retry_after_minutes,
      retry_max_attempts: current.retry_max_attempts,
      ...patch,
    })
  }

  return (
    <Card>
      <CardHeader className="flex flex-row items-center justify-between gap-4 space-y-0">
        <div>
          <CardTitle className="text-base">Call new leads automatically</CardTitle>
          <p className="text-muted-foreground mt-1 text-sm">
            Every lead that arrives in your first stage is queued for an AI call, ten at a
            time — the most the calling account allows at once.
          </p>
        </div>
        <Switch
          checked={current.enabled}
          onCheckedChange={(enabled) => update({ enabled })}
          aria-label="Call new leads automatically"
          disabled={save.isPending}
        />
      </CardHeader>
      {current.enabled ? (
        <CardContent className="space-y-3 pt-0">
          <p className="text-sm" aria-live="polite">
            {current.waiting > 0
              ? `${current.waiting} ${current.waiting === 1 ? 'lead is' : 'leads are'} waiting to be called.`
              : 'Nothing waiting. New leads are called within a minute of arriving.'}
          </p>
          <label className="flex items-center justify-between gap-4 text-sm">
            <span>
              Try again after {current.retry_after_minutes} minutes when nobody answers
            </span>
            <Switch
              checked={current.retry_unanswered}
              onCheckedChange={(retry_unanswered) => update({ retry_unanswered })}
              aria-label="Try unanswered calls again"
              disabled={save.isPending}
            />
          </label>
        </CardContent>
      ) : null}
      {save.isError ? (
        <CardContent className="pt-0">
          <p role="alert" className="text-destructive text-sm">
            {message(save.error)}
          </p>
        </CardContent>
      ) : null}
    </Card>
  )
}
