import { useMutation } from '@tanstack/react-query'

import { ApiError, api } from '@/api/client'

/**
 * Self-serve signup (docs/29).
 *
 * **`SIGNUP_ENABLED` on the API is the boundary; this flag is cosmetic.** The
 * API answers 404 when self-serve is off, so a deployment that has not opted
 * in is safe whatever the frontend was built with — which is the arrangement
 * CLAUDE.md asks for: the flag gates the endpoint, and hiding the link is
 * decoration on top. Two settings to keep in step is the cost, and it buys a
 * login page that does not offer a dead link on an invite-only deployment.
 *
 * Read at module scope because Vite inlines it at build time; there is nothing
 * to re-read at runtime.
 */
export const SIGNUP_ENABLED = import.meta.env.VITE_SIGNUP_ENABLED === 'true'

export interface SignupInput {
  email: string
  full_name: string
  workspace_name: string
}

/**
 * Messages for what signup can answer with.
 *
 * There is deliberately no "that address is already taken". The API answers
 * identically whether it created an account, re-sent a link, or did nothing,
 * so saying otherwise here would reintroduce the oracle the API refuses to
 * be — a prober would learn which addresses have accounts from our copy.
 */
const MESSAGES: Record<string, string> = {
  rate_limited: 'Too many signups from this connection. Try again later.',
  network_error: 'Could not reach the server. Check your connection and try again.',
  not_found: 'Signing up is not enabled on this deployment. Ask for an invitation instead.',
}

export function signupMessage(cause: unknown): string {
  const code = cause instanceof ApiError ? cause.code : 'unknown_error'
  return MESSAGES[code] ?? 'Could not complete signup. Try again.'
}

export function useSignup() {
  return useMutation({
    mutationFn: (input: SignupInput) =>
      // `anonymous`: there is no session yet, and a 404 from a deployment with
      // signup off must not be mistaken for an expired token and send the
      // client into a refresh it has no refresh token for.
      api.post<{ status: string; message: string }>('/auth/signup', input, { anonymous: true }),
  })
}
