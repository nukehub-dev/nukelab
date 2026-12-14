// SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
// SPDX-License-Identifier: BSD-2-Clause

import { createFileRoute, Link } from '@tanstack/react-router'
import { useState } from 'react'
import { Loader2 } from 'lucide-react'

const API_BASE = import.meta.env.VITE_API_URL || '/api'

export const Route = createFileRoute('/verify-email')({
  component: VerifyEmailPage,
})

function VerifyEmailPage() {
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const [done, setDone] = useState(false)

  const token = new URLSearchParams(window.location.search).get('token') || ''

  const handleVerify = async () => {
    setError('')
    setLoading(true)
    try {
      const res = await fetch(`${API_BASE}/auth/verify-email`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ token }),
      })
      const data = await res.json().catch(() => ({}))
      if (!res.ok) throw new Error(data.detail || 'Could not verify your email.')
      setDone(true)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not verify your email.')
    } finally {
      setLoading(false)
    }
  }

  return (
    <div className="min-h-screen flex items-center justify-center bg-background px-6 py-8">
      <div className="w-full max-w-sm rounded-2xl border border-border/50 bg-card/60 backdrop-blur-xl shadow-2xl shadow-black/20 p-8 space-y-6 text-center">
        <h1 className="text-xl font-bold">Verify your email</h1>

        {done ? (
          <p className="text-sm text-muted-foreground" data-testid="verify-done">
            Your email address has been verified.
          </p>
        ) : (
          <>
            {error && (
              <p className="p-3 rounded-lg bg-destructive/10 border border-destructive/20 text-destructive text-sm">
                {error}
              </p>
            )}
            <button
              type="button"
              onClick={handleVerify}
              data-testid="verify-submit"
              disabled={loading || !token}
              className="w-full flex items-center justify-center gap-2 px-4 py-2.5 rounded-lg bg-primary text-primary-foreground font-medium text-sm hover:bg-primary/90 transition-all disabled:opacity-50 disabled:pointer-events-none"
            >
              {loading ? <Loader2 className="w-4 h-4 animate-spin" /> : 'Verify email address'}
            </button>
          </>
        )}

        <p className="text-sm text-muted-foreground">
          <Link to="/login" className="text-primary font-medium hover:underline">
            Back to sign in
          </Link>
        </p>
      </div>
    </div>
  )
}
