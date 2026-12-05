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
 * to re-read at runtime. For the same reason it has to be a Docker build ARG
 * in production, not a runtime variable — setting it on the service alone does
 * nothing, which is a mistake that looks exactly like the flag being off.
 */
export const SIGNUP_ENABLED = import.meta.env.VITE_SIGNUP_ENABLED === 'true'

/** Matches the API's floor. Checked here so the form can say so before posting. */
export const MIN_PASSWORD_LENGTH = 12

export interface SignupInput {
  email: string
  full_name: string
  workspace_name: string
  password: string
}

export interface SignupVerifyInput {
  email: string
  code: string
}

/**
 * Messages for what the first step can answer with.
 *
 * There is deliberately no "that address is already taken". The API answers
 * identically whether it recorded a pending signup or did nothing because the
 * address already has an account, so saying otherwise here would reintroduce
 * the oracle the API refuses to be. The person who owns such an address is
 * told by email instead — the one who typed it learns nothing.
 */
const START_MESSAGES: Record<string, string> = {
  rate_limited: 'Too many signups from this connection. Try again later.',
  network_error: 'Could not reach the server. Check your connection and try again.',
  not_found: 'Signing up is not enabled on this deployment. Ask for an invitation instead.',
}

const VERIFY_MESSAGES: Record<string, string> = {
  invalid_code: 'That code is not valid. Check it, or go back and start again for a new one.',
  rate_limited: 'Too many attempts. Try again later.',
  network_error: 'Could not reach the server. Check your connection and try again.',
  not_found: 'Signing up is not enabled on this deployment.',
}

function messageFor(table: Record<string, string>, cause: unknown, fallback: string): string {
  const code = cause instanceof ApiError ? cause.code : 'unknown_error'
  return table[code] ?? fallback
}

export function signupMessage(cause: unknown): string {
  return messageFor(START_MESSAGES, cause, 'Could not start signup. Try again.')
}

export function verifyMessage(cause: unknown): string {
  return messageFor(VERIFY_MESSAGES, cause, 'Could not confirm that code. Try again.')
}

/**
 * `anonymous` on both: there is no session yet, and a 404 from a deployment
 * with signup off must not be mistaken for an expired token and send the
 * client into a refresh it has no refresh token for.
 */
export function useSignup() {
  return useMutation({
    mutationFn: (input: SignupInput) =>
      api.post<{ status: string; message: string }>('/auth/signup', input, { anonymous: true }),
  })
}

export function useVerifySignup() {
  return useMutation({
    mutationFn: (input: SignupVerifyInput) =>
      api.post<{ status: string; message: string }>('/auth/signup/verify', input, {
        anonymous: true,
      }),
  })
}
