/**
 * The automatic calling switch, in the lead list's toolbar (docs/30).
 *
 * It sits beside the **AI call** button, because the two are the same thought:
 * that button calls the leads you ticked, this switch calls the ones that
 * arrive on their own. An operator deciding whether the AI is working the new
 * leads is looking at the lead list, not at the dashboard.
 *
 * The waiting count beside it is the whole point — "on" with nothing waiting
 * and "on" with 180 waiting are very different situations, and a bare toggle
 * cannot tell them apart.
 *
 * Admins only. The endpoint refuses anybody else, so showing the control to a
 * caller who cannot use it would only produce a 403 they cannot act on.
 */

import { ApiError } from '@/api/client'
import { Switch } from '@/components/ui/switch'
import { usePermissions } from '@/features/auth/usePermissions'

import { useAutoCall, useSetAutoCall } from './api'

function message(error: unknown): string {
  return error instanceof ApiError ? error.message : 'Something went wrong'
}

export function AutoCallToggle({ workspaceId }: { readonly workspaceId: string }) {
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
    <span
      className="flex flex-wrap items-center gap-x-3 gap-y-1 rounded-full border py-1.5 pr-3 pl-4 text-sm"
      data-testid="auto-call-toggle"
    >
      <label className="flex items-center gap-2">
        <Switch
          checked={current.enabled}
          onCheckedChange={(enabled) => update({ enabled })}
          aria-label="Call new leads automatically"
          disabled={save.isPending}
        />
        <span>Call new leads automatically</span>
      </label>
      {current.enabled ? (
        <>
          <span className="text-muted-foreground" aria-live="polite">
            {current.waiting > 0
              ? `${current.waiting} waiting`
              : 'nothing waiting — new leads are called within a minute'}
          </span>
          <label className="text-muted-foreground flex items-center gap-2">
            <Switch
              checked={current.retry_unanswered}
              onCheckedChange={(retry_unanswered) => update({ retry_unanswered })}
              aria-label="Try unanswered calls again"
              disabled={save.isPending}
            />
            <span>retry after {current.retry_after_minutes} min</span>
          </label>
        </>
      ) : null}
      {save.isError ? (
        <span role="alert" className="text-destructive">
          {message(save.error)}
        </span>
      ) : null}
    </span>
  )
}
