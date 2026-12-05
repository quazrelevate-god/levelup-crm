import { useState } from 'react'
import { Link, Navigate, useNavigate } from 'react-router-dom'
import { AudioLines, MailCheck } from 'lucide-react'

import { Button } from '@/components/ui/button'
import { Card, CardContent } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { useAuth } from '@/features/auth/context'
import {
  MIN_PASSWORD_LENGTH,
  SIGNUP_ENABLED,
  signupMessage,
  useSignup,
  useVerifySignup,
  verifyMessage,
} from '@/features/auth/signup'

/**
 * Create your own workspace (docs/29). Two steps on one page.
 *
 * **Details first, code second.** The form takes the password; nothing exists
 * in `users` until the emailed code comes back, so a password typed here is
 * never a password attached to an account somebody else owns.
 *
 * **The password is confirmed in the browser, not the API.** Typing it twice
 * guards against a typo on this keyboard, which only this side can see — by
 * the time two identical strings reach the server they say nothing, and a
 * second copy of a password is a second thing to log by accident.
 *
 * **Neither step says whether the address was new.** The API answers
 * identically whether it recorded a pending signup or did nothing because the
 * address is already in use, and this screen keeps that promise: the code
 * step is shown either way. Somebody who typed an address they do not own
 * simply never receives a code — and the person who does own it gets an email
 * saying somebody tried.
 *
 * **Nothing here establishes a session.** Verification creates the account and
 * this page then calls the ordinary `login`, with the password already in
 * hand, so there stays exactly one path that persists tokens and picks a
 * workspace.
 */
export function SignupPage() {
  const { status, login } = useAuth()
  const navigate = useNavigate()
  const signup = useSignup()
  const verify = useVerifySignup()

  const [step, setStep] = useState<'details' | 'code'>('details')
  const [fullName, setFullName] = useState('')
  const [email, setEmail] = useState('')
  const [workspaceName, setWorkspaceName] = useState('')
  const [password, setPassword] = useState('')
  const [confirmPassword, setConfirmPassword] = useState('')
  const [code, setCode] = useState('')
  const [error, setError] = useState<string | null>(null)
  const [resent, setResent] = useState(false)

  if (status === 'authenticated') {
    return <Navigate to="/" replace />
  }

  // Cosmetic only — the API returns 404 regardless. Here so an invite-only
  // deployment does not present a form that cannot work.
  if (!SIGNUP_ENABLED) {
    return <Navigate to="/login" replace />
  }

  async function startSignup(): Promise<boolean> {
    await signup.mutateAsync({
      email,
      full_name: fullName,
      workspace_name: workspaceName,
      password,
    })
    return true
  }

  async function handleDetails(event: React.FormEvent) {
    event.preventDefault()
    setError(null)

    if (password !== confirmPassword) {
      setError('Those two passwords are not the same.')
      return
    }
    if (password.length < MIN_PASSWORD_LENGTH) {
      setError(`Use at least ${MIN_PASSWORD_LENGTH} characters.`)
      return
    }

    try {
      await startSignup()
      setStep('code')
    } catch (cause) {
      setError(signupMessage(cause))
    }
  }

  async function handleCode(event: React.FormEvent) {
    event.preventDefault()
    setError(null)
    try {
      await verify.mutateAsync({ email, code })
      // The account exists now. Sign in the ordinary way rather than having a
      // second path that mints a session.
      await login(email, password)
      void navigate('/', { replace: true })
    } catch (cause) {
      setError(verifyMessage(cause))
    }
  }

  async function handleResend() {
    setError(null)
    setResent(false)
    try {
      // Signing up again replaces the pending row, which invalidates the old
      // code and resets the attempt count — so this needs no endpoint of its
      // own, and there is never a second live code for one address.
      await startSignup()
      setResent(true)
      setCode('')
    } catch (cause) {
      setError(signupMessage(cause))
    }
  }

  return (
    <main className="flex min-h-screen items-center justify-center p-6">
      <div className="w-full max-w-sm">
        <div className="mb-7 flex flex-col items-center gap-3 text-center">
          <span
            aria-hidden="true"
            className="bg-primary text-primary-foreground shadow-e2 flex size-12 items-center justify-center rounded-2xl"
          >
            <AudioLines className="size-6" />
          </span>
          <span>
            <h1 className="text-xl font-semibold tracking-tight">LevelUp CRM</h1>
            <p className="text-muted-foreground mt-1 text-sm">
              {step === 'code' ? 'Confirm your email.' : 'Create your workspace.'}
            </p>
          </span>
        </div>

        <Card className="glass shadow-e2 w-full">
          <CardContent>
            {step === 'code' ? (
              <form className="flex flex-col gap-4" onSubmit={(e) => void handleCode(e)} noValidate>
                <div className="flex flex-col items-center gap-2 text-center">
                  <MailCheck aria-hidden="true" className="text-muted-foreground size-7" />
                  <p className="text-muted-foreground text-sm">
                    If that address can have an account, a six-digit code is on its way to{' '}
                    <span className="text-foreground font-medium">{email}</span>. It expires in
                    about 15 minutes.
                  </p>
                </div>

                <div className="flex flex-col gap-2">
                  <Label htmlFor="code">Confirmation code</Label>
                  <Input
                    id="code"
                    name="code"
                    inputMode="numeric"
                    autoComplete="one-time-code"
                    maxLength={6}
                    required
                    className="text-center text-lg tracking-[0.4em]"
                    value={code}
                    onChange={(event) => setCode(event.target.value.replace(/\D/g, ''))}
                  />
                </div>

                {resent ? (
                  <p className="text-muted-foreground text-xs">
                    A new code is on its way. The previous one no longer works.
                  </p>
                ) : null}

                {error ? (
                  <p role="alert" className="text-destructive text-sm">
                    {error}
                  </p>
                ) : null}

                <Button type="submit" size="lg" disabled={verify.isPending || code.length < 6}>
                  {verify.isPending ? 'Confirming…' : 'Confirm and open my workspace'}
                </Button>

                <div className="flex items-center justify-between text-xs">
                  <button
                    type="button"
                    className="text-muted-foreground underline"
                    disabled={signup.isPending}
                    onClick={() => void handleResend()}
                  >
                    {signup.isPending ? 'Sending…' : 'Send a new code'}
                  </button>
                  <button
                    type="button"
                    className="text-muted-foreground underline"
                    onClick={() => {
                      setStep('details')
                      setError(null)
                      setResent(false)
                    }}
                  >
                    Change details
                  </button>
                </div>
              </form>
            ) : (
              <form
                className="flex flex-col gap-4"
                onSubmit={(event) => void handleDetails(event)}
                noValidate
              >
                <div className="flex flex-col gap-2">
                  <Label htmlFor="full_name">Your name</Label>
                  <Input
                    id="full_name"
                    name="full_name"
                    autoComplete="name"
                    required
                    value={fullName}
                    onChange={(event) => setFullName(event.target.value)}
                  />
                </div>

                <div className="flex flex-col gap-2">
                  <Label htmlFor="email">Work email</Label>
                  <Input
                    id="email"
                    name="email"
                    type="email"
                    autoComplete="username"
                    required
                    value={email}
                    onChange={(event) => setEmail(event.target.value)}
                  />
                </div>

                <div className="flex flex-col gap-2">
                  <Label htmlFor="workspace_name">Company name</Label>
                  <Input
                    id="workspace_name"
                    name="workspace_name"
                    autoComplete="organization"
                    required
                    value={workspaceName}
                    onChange={(event) => setWorkspaceName(event.target.value)}
                  />
                  {/* Said plainly, because the alternative is somebody typing
                      their employer's name expecting to join them. Signup
                      always creates a new workspace; joining an existing one
                      is an invitation, and only a member can send it. */}
                  <p className="text-muted-foreground text-xs">
                    This creates a new workspace. To join one that already exists, ask someone
                    there to invite you.
                  </p>
                </div>

                <div className="flex flex-col gap-2">
                  <Label htmlFor="password">Password</Label>
                  <Input
                    id="password"
                    name="password"
                    type="password"
                    autoComplete="new-password"
                    required
                    value={password}
                    onChange={(event) => setPassword(event.target.value)}
                  />
                  <p className="text-muted-foreground text-xs">
                    At least {MIN_PASSWORD_LENGTH} characters.
                  </p>
                </div>

                <div className="flex flex-col gap-2">
                  <Label htmlFor="confirm_password">Confirm password</Label>
                  <Input
                    id="confirm_password"
                    name="confirm_password"
                    type="password"
                    autoComplete="new-password"
                    required
                    value={confirmPassword}
                    onChange={(event) => setConfirmPassword(event.target.value)}
                  />
                </div>

                {error ? (
                  <p role="alert" className="text-destructive text-sm">
                    {error}
                  </p>
                ) : null}

                <Button type="submit" size="lg" disabled={signup.isPending}>
                  {signup.isPending ? 'Sending code…' : 'Continue'}
                </Button>

                <Link to="/login" className="text-muted-foreground text-center text-xs underline">
                  Already have an account? Sign in
                </Link>
              </form>
            )}
          </CardContent>
        </Card>
      </div>
    </main>
  )
}
