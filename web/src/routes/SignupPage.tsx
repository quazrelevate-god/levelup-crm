import { useState } from 'react'
import { Link, Navigate } from 'react-router-dom'
import { AudioLines, MailCheck } from 'lucide-react'

import { Button } from '@/components/ui/button'
import { Card, CardContent } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { useAuth } from '@/features/auth/context'
import { SIGNUP_ENABLED, signupMessage, useSignup } from '@/features/auth/signup'

/**
 * Create your own workspace (docs/29).
 *
 * **No password field.** The address is proved by the mailbox: signup mails a
 * link, and the password is chosen on `/set-password` — the same page, and the
 * same single-use token, an invited colleague uses. Taking a password here
 * would mean an account existed before anyone showed they could read the mail
 * sent to it.
 *
 * **The success state never says whether the address was new.** The API
 * answers identically whether it created an account, re-sent a link to an
 * unclaimed one, or did nothing because the address is already in use, and
 * this screen has to keep that promise — "check your email" is true in all
 * three cases, and anything more specific would tell a prober which addresses
 * belong to customers.
 */
export function SignupPage() {
  const { status } = useAuth()
  const signup = useSignup()

  const [email, setEmail] = useState('')
  const [fullName, setFullName] = useState('')
  const [workspaceName, setWorkspaceName] = useState('')
  const [error, setError] = useState<string | null>(null)
  const [sent, setSent] = useState(false)

  if (status === 'authenticated') {
    return <Navigate to="/" replace />
  }

  // Cosmetic only — the API returns 404 regardless. Here so an invite-only
  // deployment does not present a form that cannot work.
  if (!SIGNUP_ENABLED) {
    return <Navigate to="/login" replace />
  }

  async function handleSubmit(event: React.FormEvent) {
    event.preventDefault()
    setError(null)
    try {
      await signup.mutateAsync({
        email,
        full_name: fullName,
        workspace_name: workspaceName,
      })
      setSent(true)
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
              {sent ? 'Almost there.' : 'Create your workspace.'}
            </p>
          </span>
        </div>

        <Card className="glass shadow-e2 w-full">
          <CardContent>
            {sent ? (
              <div className="flex flex-col items-center gap-3 py-2 text-center">
                <MailCheck aria-hidden="true" className="text-muted-foreground size-8" />
                <h2 className="text-base font-medium">Check your email</h2>
                <p className="text-muted-foreground text-sm">
                  If that address can have an account, a link to set your password is on its
                  way. It works once, and expires in a day.
                </p>
                <Link to="/login" className="text-muted-foreground mt-1 text-xs underline">
                  Back to sign in
                </Link>
              </div>
            ) : (
              <form
                className="flex flex-col gap-4"
                onSubmit={(event) => void handleSubmit(event)}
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

                {error ? (
                  <p role="alert" className="text-destructive text-sm">
                    {error}
                  </p>
                ) : null}

                <Button type="submit" size="lg" disabled={signup.isPending}>
                  {signup.isPending ? 'Creating…' : 'Create workspace'}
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
