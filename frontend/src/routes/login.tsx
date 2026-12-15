// SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
// SPDX-License-Identifier: BSD-2-Clause

import { createFileRoute, useNavigate } from '@tanstack/react-router'
import { motion, AnimatePresence } from 'framer-motion'
import {
  LogIn,
  AlertCircle,
  ExternalLink,
  Cloud,
  Wrench,
  Users,
  Eye,
  EyeOff,
  Loader2,
  KeyRound,
  Copy,
  Download,
} from 'lucide-react'
import { useState, useEffect } from 'react'
import { NukeLabLogo } from '../components/logo'
import { Label } from '../components/ui/label'
import { useAuthStore } from '../stores/auth-store'
import { useIsDesktopViewport } from '../hooks/use-is-desktop'
import { EXTERNAL_LINKS } from '../lib/external-links'
import {
  copyText,
  downloadRecoveryCodes,
  formatTotpSecret,
  type TwoFactorEnrollment,
} from '../lib/two-factor'

const API_BASE = import.meta.env.VITE_API_URL || '/api'

interface AuthMethod {
  type: string
  name: string
  enabled: boolean
}

/**
 * All marketing copy and labels for the login page live here so they are easy
 * to rewrite without touching component code.
 */
const loginContent = {
  brand: {
    name: 'NukeLab',
    tagline: 'Your Nuclear Simulation Workspace',
  },
  hero: {
    headline: ['Your Nuclear Simulation', 'Workspace'],
    gradientWord: 'Workspace',
    description:
      'Access NukeIDE, run simulations in isolated containers, and collaborate with your team. Everything you need for computational nuclear engineering in one place.',
  },
  featuresHeading: 'Platform Features',
  features: [
    {
      icon: Cloud,
      title: 'Cloud Simulations',
      desc: 'Run nuclear physics simulations in your browser with zero setup.',
    },
    {
      icon: Wrench,
      title: 'Full Toolset',
      desc: 'Geant4, OpenMC, PyNE, and more pre-installed and ready.',
    },
    {
      icon: Users,
      title: 'Collaboration',
      desc: 'Share workspaces, co-edit notebooks, and publish results.',
    },
  ],
  card: {
    title: 'Sign In',
    subtitle: 'Access your workspace',
    oauthRedirectHint:
      "You'll be redirected to your organization's login page to authenticate securely.",
    divider: 'or continue with email',
    usernameLabel: 'Username',
    usernamePlaceholder: 'Enter your username',
    passwordLabel: 'Password',
    passwordPlaceholder: '••••••••',
    forgotPassword: 'Forgot password?',
    submit: 'Sign In',
    noAccount: "Don't have an account?",
    contactAdmin: 'Contact your administrator',
  },
  loading: {
    ariaLabel: 'Loading login page',
  },
}

export const Route = createFileRoute('/login')({
  component: LoginPage,
})

function LoginPage() {
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [showPass, setShowPass] = useState(false)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(false)
  const [pendingToken, setPendingToken] = useState<string | null>(null)
  const [pendingMode, setPendingMode] = useState<'challenge' | 'setup_required' | null>(null)
  const [totpCode, setTotpCode] = useState('')
  const [useRecovery, setUseRecovery] = useState(false)
  const [setupEnrollment, setSetupEnrollment] = useState<TwoFactorEnrollment | null>(null)
  const [authMethods, setAuthMethods] = useState<AuthMethod[]>([])
  const [authLoading, setAuthLoading] = useState(true)
  const navigate = useNavigate()

  const getSafeNextPath = (): string | null => {
    const params = new URLSearchParams(window.location.search)
    const next = params.get('next')
    if (next && next.startsWith('/') && !next.startsWith('//')) {
      return next
    }
    return null
  }

  useEffect(() => {
    const params = new URLSearchParams(window.location.search)
    const token = params.get('token')
    const refresh = params.get('refresh')
    const errMsg = params.get('error')
    const signedOut = params.get('signed_out') === '1'
    const nextPath = getSafeNextPath()
    if (signedOut) {
      localStorage.removeItem('nukelab-token')
      localStorage.removeItem('nukelab-refresh')
      document.cookie = 'nukelab_token=; path=/; expires=Thu, 01 Jan 1970 00:00:00 GMT'
      useAuthStore.getState().setUser(null)
      window.history.replaceState({}, '', '/login')
    }
    if (errMsg) {
      queueMicrotask(() => setError(decodeURIComponent(errMsg)))
      window.history.replaceState({}, '', '/login')
    }
    if (token) {
      localStorage.setItem('nukelab-token', token)
      if (refresh) localStorage.setItem('nukelab-refresh', refresh)
      document.cookie = `nukelab_token=${token}; path=/; SameSite=Lax`
      navigate({ to: nextPath || '/' })
    }
  }, [navigate])

  useEffect(() => {
    fetch(`${API_BASE}/auth/methods`)
      .then((r) => (r.ok ? r.json() : null))
      .then((d) => {
        if (d) {
          setAuthMethods(d.methods || [])
        }
      })
      .catch(() => {})
      .finally(() => setAuthLoading(false))
  }, [])

  const completeWithTokens = (data: { access_token: string; refresh_token?: string }) => {
    localStorage.setItem('nukelab-token', data.access_token)
    if (data.refresh_token) localStorage.setItem('nukelab-refresh', data.refresh_token)
    document.cookie = `nukelab_token=${data.access_token}; path=/; SameSite=Lax`
    navigate({ to: getSafeNextPath() || '/' })
  }

  const cancelTwoFactor = () => {
    setPendingToken(null)
    setPendingMode(null)
    setSetupEnrollment(null)
    setTotpCode('')
    setUseRecovery(false)
    setError('')
  }

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    setError('')
    setLoading(true)
    try {
      const fd = new URLSearchParams()
      fd.append('username', username)
      fd.append('password', password)
      const res = await fetch(`${API_BASE}/auth/login`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: fd.toString(),
      })
      const data = await res.json().catch(() => ({}))
      if (!res.ok) throw new Error(data.detail || 'Login failed')
      if (data.requires_2fa && data.pending_token) {
        setPendingToken(data.pending_token)
        setPendingMode(data.setup_required ? 'setup_required' : 'challenge')
        setSetupEnrollment(null)
        setTotpCode('')
        setUseRecovery(false)
        return
      }
      completeWithTokens(data)
    } catch (err) {
      setError((err instanceof Error ? err.message : String(err)) || 'Login failed')
    } finally {
      setLoading(false)
    }
  }

  const handleTotpVerify = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!pendingToken) return
    setError('')
    setLoading(true)
    try {
      const res = await fetch(`${API_BASE}/auth/2fa/verify`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ pending_token: pendingToken, code: totpCode.trim() }),
      })
      const data = await res.json().catch(() => ({}))
      if (!res.ok) throw new Error(data.detail || 'Verification failed')
      completeWithTokens(data)
    } catch (err) {
      setError((err instanceof Error ? err.message : String(err)) || 'Verification failed')
    } finally {
      setLoading(false)
    }
  }

  const handleTotpEnrollStart = async () => {
    if (!pendingToken) return
    setError('')
    setLoading(true)
    try {
      const res = await fetch(`${API_BASE}/auth/2fa/enroll`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ pending_token: pendingToken }),
      })
      const data = await res.json().catch(() => ({}))
      if (!res.ok) throw new Error(data.detail || 'Could not start enrollment')
      setSetupEnrollment(data)
      setTotpCode('')
    } catch (err) {
      setError((err instanceof Error ? err.message : String(err)) || 'Could not start enrollment')
    } finally {
      setLoading(false)
    }
  }

  const handleTotpSetupConfirm = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!pendingToken) return
    setError('')
    setLoading(true)
    try {
      const res = await fetch(`${API_BASE}/auth/2fa/confirm`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ pending_token: pendingToken, code: totpCode.trim() }),
      })
      const data = await res.json().catch(() => ({}))
      if (!res.ok) throw new Error(data.detail || 'Confirmation failed')
      completeWithTokens(data)
    } catch (err) {
      setError((err instanceof Error ? err.message : String(err)) || 'Confirmation failed')
    } finally {
      setLoading(false)
    }
  }

  const handleOAuth = () => {
    window.location.href = `${API_BASE}/auth/oauth/login`
  }
  const hasLocal = authMethods.some((m) => m.type === 'local')
  const hasOAuth = authMethods.some((m) => m.type === 'oauth')

  if (authLoading) {
    return (
      <div
        className="min-h-screen flex items-center justify-center bg-background"
        aria-label={loginContent.loading.ariaLabel}
      >
        <motion.div
          animate={{ rotate: 360 }}
          transition={{ duration: 2, repeat: Infinity, ease: 'linear' }}
        >
          <NukeLabLogo size={48} className="text-primary" />
        </motion.div>
      </div>
    )
  }

  return (
    <div role="main" className="min-h-screen relative overflow-hidden bg-background">
      <AmbientBackground />

      {/* ── Mobile Layout: Centered Login ── */}
      <div className="lg:hidden relative z-10 flex flex-col items-center justify-center min-h-screen px-6 py-8">
        <motion.div
          initial={{ opacity: 0, y: 20 }}
          animate={{ opacity: 1, y: 0 }}
          transition={{ duration: 0.5 }}
          className="flex flex-col items-center gap-3 mb-8"
        >
          <div className="w-14 h-14 rounded-2xl bg-primary/10 flex items-center justify-center ring-1 ring-primary/20">
            <NukeLabLogo size={40} className="text-primary" />
          </div>
          <div className="text-center">
            <h1 className="text-2xl font-bold tracking-tight">{loginContent.brand.name}</h1>
            <p className="text-sm text-muted-foreground mt-1">{loginContent.brand.tagline}</p>
          </div>
        </motion.div>

        <motion.div
          initial={{ opacity: 0, y: 30 }}
          animate={{ opacity: 1, y: 0 }}
          transition={{ type: 'spring', stiffness: 100, damping: 15, delay: 0.2 }}
          className="w-full max-w-sm"
        >
          <LoginCard
            error={error}
            hasLocal={hasLocal}
            hasOAuth={hasOAuth}
            authMethods={authMethods}
            handleOAuth={handleOAuth}
            handleSubmit={handleSubmit}
            username={username}
            setUsername={setUsername}
            password={password}
            setPassword={setPassword}
            showPass={showPass}
            setShowPass={setShowPass}
            loading={loading}
            twoFactor={{
              pendingToken,
              pendingMode,
              totpCode,
              setTotpCode,
              useRecovery,
              setUseRecovery,
              setupEnrollment,
              onVerify: handleTotpVerify,
              onEnrollStart: handleTotpEnrollStart,
              onSetupConfirm: handleTotpSetupConfirm,
              onCancel: cancelTwoFactor,
            }}
          />
        </motion.div>

        {/* Features on mobile */}
        <motion.div
          initial={{ opacity: 0 }}
          animate={{ opacity: 1 }}
          transition={{ delay: 0.5, duration: 0.6 }}
          className="w-full max-w-sm mt-8 space-y-3"
        >
          <p className="text-center text-xs text-muted-foreground uppercase tracking-wider font-medium mb-4">
            {loginContent.featuresHeading}
          </p>
          {loginContent.features.map((f, i) => (
            <motion.div
              key={f.title}
              initial={{ opacity: 0, y: 20 }}
              animate={{ opacity: 1, y: 0 }}
              transition={{
                delay: 0.5 + i * 0.1,
                type: 'spring',
                stiffness: 300,
                damping: 24,
              }}
              className="flex items-start gap-3 p-3 rounded-xl bg-card/30 border border-border/30 backdrop-blur-sm"
            >
              <div className="flex-shrink-0 w-9 h-9 rounded-lg bg-gradient-to-br from-primary/20 to-primary/5 flex items-center justify-center">
                <f.icon className="w-4 h-4 text-primary" />
              </div>
              <div className="pt-0.5">
                <h3 className="font-semibold text-sm">{f.title}</h3>
                <p className="text-xs text-muted-foreground/80 leading-relaxed">{f.desc}</p>
              </div>
            </motion.div>
          ))}
        </motion.div>
      </div>

      {/* ── Desktop Layout: Split ── */}
      <div className="hidden lg:flex min-h-screen">
        {/* ── Left Panel ── */}
        <motion.div
          initial={{ opacity: 0 }}
          animate={{ opacity: 1 }}
          transition={{ duration: 0.8 }}
          className="relative z-10 flex-1 flex flex-col justify-center px-16 xl:px-24 max-w-[55%]"
        >
          <motion.div
            initial={{ opacity: 0, y: 20 }}
            animate={{ opacity: 1, y: 0 }}
            transition={{ delay: 0.2, duration: 0.6 }}
            className="flex items-center gap-4 mb-10"
          >
            <div className="w-10 h-10 rounded-xl bg-primary/10 flex items-center justify-center ring-1 ring-primary/20">
              <NukeLabLogo size={28} className="text-primary" />
            </div>
            <h1 className="text-[28px] font-bold tracking-tight leading-none">
              {loginContent.brand.name}
            </h1>
          </motion.div>

          <motion.h2
            initial={{ opacity: 0, y: 20 }}
            animate={{ opacity: 1, y: 0 }}
            transition={{ delay: 0.3, duration: 0.6 }}
            className="text-5xl xl:text-6xl font-bold leading-[1.1] mb-6"
          >
            {loginContent.hero.headline[0]}{' '}
            <span className="bg-gradient-to-r from-primary to-chart-2 bg-clip-text text-transparent">
              {loginContent.hero.gradientWord}
            </span>
          </motion.h2>

          <motion.p
            initial={{ opacity: 0, y: 20 }}
            animate={{ opacity: 1, y: 0 }}
            transition={{ delay: 0.4, duration: 0.6 }}
            className="text-lg text-muted-foreground mb-12 max-w-xl leading-relaxed"
          >
            {loginContent.hero.description}
          </motion.p>

          <div className="space-y-3 max-w-lg">
            {loginContent.features.map((f, i) => (
              <motion.div
                key={f.title}
                initial={{ opacity: 0, y: 20 }}
                animate={{ opacity: 1, y: 0 }}
                transition={{
                  delay: 0.3 + i * 0.08,
                  type: 'spring',
                  stiffness: 300,
                  damping: 24,
                }}
                whileHover={{
                  scale: 1.02,
                  transition: { type: 'spring', stiffness: 400, damping: 17 },
                }}
                className="group flex items-start gap-4 p-4 rounded-xl bg-card/30 border border-border/30 backdrop-blur-sm hover:bg-card/50 hover:border-primary/30 transition-colors cursor-default"
              >
                <div className="flex-shrink-0 w-10 h-10 rounded-xl bg-gradient-to-br from-primary/20 to-primary/5 flex items-center justify-center group-hover:from-primary/30 group-hover:to-primary/10 transition-all duration-300 shadow-sm shadow-primary/5 group-hover:shadow-md group-hover:shadow-primary/10">
                  <f.icon className="w-5 h-5 text-primary group-hover:scale-110 transition-transform duration-300" />
                </div>
                <div className="pt-0.5">
                  <h3 className="font-semibold text-sm mb-1 group-hover:text-primary transition-colors duration-300">
                    {f.title}
                  </h3>
                  <p className="text-xs text-muted-foreground/80 leading-relaxed">{f.desc}</p>
                </div>
              </motion.div>
            ))}
          </div>
        </motion.div>

        {/* ── Right Panel ── */}
        <div className="relative z-10 flex-1 flex items-center justify-center px-8">
          <motion.div
            initial={{ opacity: 0, y: 40, scale: 0.95 }}
            animate={{ opacity: 1, y: 0, scale: 1 }}
            transition={{ type: 'spring', stiffness: 100, damping: 15, delay: 0.3 }}
            className="w-full max-w-[420px]"
          >
            <LoginCard
              error={error}
              hasLocal={hasLocal}
              hasOAuth={hasOAuth}
              authMethods={authMethods}
              handleOAuth={handleOAuth}
              handleSubmit={handleSubmit}
              username={username}
              setUsername={setUsername}
              password={password}
              setPassword={setPassword}
              showPass={showPass}
              setShowPass={setShowPass}
              loading={loading}
              twoFactor={{
                pendingToken,
                pendingMode,
                totpCode,
                setTotpCode,
                useRecovery,
                setUseRecovery,
                setupEnrollment,
                onVerify: handleTotpVerify,
                onEnrollStart: handleTotpEnrollStart,
                onSetupConfirm: handleTotpSetupConfirm,
                onCancel: cancelTwoFactor,
              }}
            />
          </motion.div>
        </div>
      </div>
    </div>
  )
}

interface TwoFactorLoginProps {
  pendingToken: string | null
  pendingMode: 'challenge' | 'setup_required' | null
  totpCode: string
  setTotpCode: (v: string) => void
  useRecovery: boolean
  setUseRecovery: (v: boolean) => void
  setupEnrollment: TwoFactorEnrollment | null
  onVerify: (e: React.FormEvent) => Promise<void>
  onEnrollStart: () => Promise<void>
  onSetupConfirm: (e: React.FormEvent) => Promise<void>
  onCancel: () => void
}

interface LoginCardProps {
  error: string
  hasLocal: boolean
  hasOAuth: boolean
  authMethods: AuthMethod[]
  handleOAuth: () => void
  handleSubmit: (e: React.FormEvent) => void
  username: string
  setUsername: (v: string) => void
  password: string
  setPassword: (v: string) => void
  showPass: boolean
  setShowPass: (v: boolean) => void
  loading: boolean
  twoFactor: TwoFactorLoginProps
}

function LoginCard({
  error,
  hasLocal,
  hasOAuth,
  authMethods,
  handleOAuth,
  handleSubmit,
  username,
  setUsername,
  password,
  setPassword,
  showPass,
  setShowPass,
  loading,
  twoFactor,
}: LoginCardProps) {
  const showBoth = hasLocal && hasOAuth
  const oauthMethod = authMethods.find((m) => m.type === 'oauth')
  const oauthName = oauthMethod?.name || 'OAuth'
  const setupEnrollment = twoFactor.setupEnrollment

  return (
    <div className="relative rounded-2xl border border-border/50 bg-card/60 backdrop-blur-xl shadow-2xl shadow-black/20 overflow-hidden">
      {/* Card top glow */}
      <div className="absolute top-0 left-0 right-0 h-px bg-gradient-to-r from-transparent via-primary/30 to-transparent" />
      <div className="absolute top-0 left-1/2 -translate-x-1/2 w-32 h-16 bg-primary/10 blur-2xl rounded-full" />

      <div className="relative p-8 space-y-6">
        {/* Header */}
        <div className="text-center space-y-1">
          <h2 className="text-xl font-bold">{loginContent.card.title}</h2>
          <p className="text-sm text-muted-foreground">{loginContent.card.subtitle}</p>
        </div>

        {/* Error */}
        <AnimatePresence>
          {error && (
            <motion.div
              initial={{ opacity: 0, height: 0 }}
              animate={{ opacity: 1, height: 'auto' }}
              exit={{ opacity: 0, height: 0 }}
              className="flex items-center gap-2 p-3 rounded-lg bg-destructive/10 border border-destructive/20 text-destructive text-sm"
            >
              <AlertCircle className="w-4 h-4 shrink-0" />
              {error}
            </motion.div>
          )}
        </AnimatePresence>

        {/* Two-factor challenge / forced setup (replaces the password form) */}
        {twoFactor.pendingToken && twoFactor.pendingMode === 'challenge' && (
          <form
            onSubmit={twoFactor.onVerify}
            className="space-y-4"
            data-testid="totp-challenge-form"
          >
            <div className="flex flex-col items-center gap-2 text-center">
              <KeyRound className="w-8 h-8 text-primary" />
              <p className="text-sm text-muted-foreground">
                {twoFactor.useRecovery
                  ? 'Enter one of your one-time recovery codes.'
                  : 'Enter the 6-digit code from your authenticator app.'}
              </p>
            </div>
            <div className="space-y-1.5">
              <Label className="text-xs font-medium text-muted-foreground uppercase tracking-wider">
                {twoFactor.useRecovery ? 'Recovery code' : 'Authenticator code'}
              </Label>
              <input
                type="text"
                data-testid="totp-code-input"
                value={twoFactor.totpCode}
                onChange={(e) => twoFactor.setTotpCode(e.target.value)}
                placeholder={twoFactor.useRecovery ? 'XXXX-XXXX' : '123456'}
                autoComplete="one-time-code"
                inputMode={twoFactor.useRecovery ? 'text' : 'numeric'}
                className="w-full px-3.5 py-2.5 rounded-lg bg-input/60 border border-border/60 text-sm placeholder:text-muted-foreground/60 focus:outline-none focus:ring-2 focus:ring-primary/30 focus:border-primary/50 transition-all"
              />
            </div>
            <button
              type="button"
              onClick={() => twoFactor.setUseRecovery(!twoFactor.useRecovery)}
              className="text-xs text-primary font-medium hover:underline"
              data-testid="totp-toggle-recovery"
            >
              {twoFactor.useRecovery
                ? 'Use an authenticator code instead'
                : 'Use a recovery code instead'}
            </button>
            <button
              type="submit"
              data-testid="totp-verify-submit"
              disabled={loading || !twoFactor.totpCode.trim()}
              className="w-full flex items-center justify-center gap-2 px-4 py-2.5 rounded-lg bg-primary text-primary-foreground font-medium text-sm hover:bg-primary/90 active:scale-[0.98] transition-all duration-150 disabled:opacity-50 disabled:pointer-events-none shadow-lg shadow-primary/20"
            >
              {loading ? <Loader2 className="w-4 h-4 animate-spin" /> : 'Verify and sign in'}
            </button>
            <button
              type="button"
              onClick={twoFactor.onCancel}
              className="w-full text-center text-xs text-muted-foreground hover:text-foreground"
            >
              Back to sign in
            </button>
          </form>
        )}

        {twoFactor.pendingToken && twoFactor.pendingMode === 'setup_required' && (
          <div className="space-y-4" data-testid="totp-setup-form">
            <div className="flex flex-col items-center gap-2 text-center">
              <KeyRound className="w-8 h-8 text-primary" />
              <p className="text-sm text-muted-foreground">
                This administrator account must enable two-factor authentication before signing in.
                Set it up now — you will be signed in as soon as you confirm a live code.
              </p>
            </div>
            {!setupEnrollment ? (
              <button
                type="button"
                onClick={() => void twoFactor.onEnrollStart()}
                disabled={loading}
                data-testid="totp-enroll-start"
                className="w-full flex items-center justify-center gap-2 px-4 py-2.5 rounded-lg bg-primary text-primary-foreground font-medium text-sm hover:bg-primary/90 active:scale-[0.98] transition-all duration-150 disabled:opacity-50 disabled:pointer-events-none shadow-lg shadow-primary/20"
              >
                {loading ? (
                  <Loader2 className="w-4 h-4 animate-spin" />
                ) : (
                  'Set up authenticator app'
                )}
              </button>
            ) : (
              <>
                <div className="space-y-3 rounded-lg border border-border/50 bg-muted/30 p-3 text-sm">
                  <div>
                    <p className="text-xs font-medium text-muted-foreground uppercase tracking-wider">
                      Secret (manual entry)
                    </p>
                    <div className="flex items-center gap-2">
                      <code className="break-all font-mono" data-testid="totp-setup-secret">
                        {formatTotpSecret(setupEnrollment.secret)}
                      </code>
                      <button
                        type="button"
                        aria-label="Copy secret"
                        onClick={() => void copyText(setupEnrollment.secret)}
                        className="shrink-0 text-muted-foreground hover:text-foreground"
                      >
                        <Copy className="w-4 h-4" />
                      </button>
                    </div>
                  </div>
                  <div>
                    <p className="text-xs font-medium text-muted-foreground uppercase tracking-wider">
                      Recovery codes (shown once, one-time use)
                    </p>
                    <div
                      className="grid grid-cols-2 gap-1.5"
                      data-testid="totp-setup-recovery-codes"
                    >
                      {setupEnrollment.recovery_codes.map((code) => (
                        <code
                          key={code}
                          className="rounded bg-background px-2 py-1 text-center font-mono"
                        >
                          {code}
                        </code>
                      ))}
                    </div>
                    <div className="flex gap-3 pt-1">
                      <button
                        type="button"
                        onClick={() => void copyText(setupEnrollment.recovery_codes.join('\n'))}
                        className="inline-flex items-center gap-1 text-xs text-primary font-medium hover:underline"
                      >
                        <Copy className="w-3.5 h-3.5" /> Copy codes
                      </button>
                      <button
                        type="button"
                        onClick={() => downloadRecoveryCodes(setupEnrollment.recovery_codes)}
                        className="inline-flex items-center gap-1 text-xs text-primary font-medium hover:underline"
                      >
                        <Download className="w-3.5 h-3.5" /> Download codes
                      </button>
                    </div>
                  </div>
                </div>
                <form onSubmit={twoFactor.onSetupConfirm} className="space-y-3">
                  <div className="space-y-1.5">
                    <Label className="text-xs font-medium text-muted-foreground uppercase tracking-wider">
                      Confirm with a live code
                    </Label>
                    <input
                      type="text"
                      data-testid="totp-setup-code-input"
                      value={twoFactor.totpCode}
                      onChange={(e) => twoFactor.setTotpCode(e.target.value)}
                      placeholder="123456"
                      autoComplete="one-time-code"
                      inputMode="numeric"
                      className="w-full px-3.5 py-2.5 rounded-lg bg-input/60 border border-border/60 text-sm placeholder:text-muted-foreground/60 focus:outline-none focus:ring-2 focus:ring-primary/30 focus:border-primary/50 transition-all"
                    />
                  </div>
                  <button
                    type="submit"
                    data-testid="totp-setup-confirm-submit"
                    disabled={loading || !twoFactor.totpCode.trim()}
                    className="w-full flex items-center justify-center gap-2 px-4 py-2.5 rounded-lg bg-primary text-primary-foreground font-medium text-sm hover:bg-primary/90 active:scale-[0.98] transition-all duration-150 disabled:opacity-50 disabled:pointer-events-none shadow-lg shadow-primary/20"
                  >
                    {loading ? <Loader2 className="w-4 h-4 animate-spin" /> : 'Confirm and sign in'}
                  </button>
                </form>
              </>
            )}
            <button
              type="button"
              onClick={twoFactor.onCancel}
              className="w-full text-center text-xs text-muted-foreground hover:text-foreground"
            >
              Back to sign in
            </button>
          </div>
        )}

        {/* OAuth Only Mode */}
        {!twoFactor.pendingToken && hasOAuth && !hasLocal && (
          <div className="space-y-4">
            <button
              onClick={handleOAuth}
              className="w-full flex items-center justify-center gap-3 px-6 py-3 rounded-xl bg-primary text-primary-foreground font-semibold text-base hover:bg-primary/90 active:scale-[0.98] transition-all duration-150 shadow-lg shadow-primary/25 hover:shadow-xl hover:shadow-primary/30 hover:-translate-y-0.5"
            >
              <ExternalLink className="w-5 h-5" />
              Sign in with {oauthName}
            </button>

            <p className="text-center text-xs text-muted-foreground/70 leading-relaxed">
              {loginContent.card.oauthRedirectHint}
            </p>
          </div>
        )}

        {/* Both or Local Only Mode */}
        {!twoFactor.pendingToken && (hasLocal || showBoth) && (
          <>
            {/* OAuth (when both enabled) */}
            {hasOAuth && hasLocal && (
              <button
                onClick={handleOAuth}
                className="w-full flex items-center justify-center gap-2.5 px-4 py-2.5 rounded-lg bg-secondary hover:bg-secondary/80 border border-border/50 text-secondary-foreground font-medium text-sm active:scale-[0.98] transition-all duration-150 hover:-translate-y-0.5"
              >
                <ExternalLink className="w-4 h-4" />
                Sign in with {oauthName}
              </button>
            )}

            {/* Divider */}
            {showBoth && (
              <div className="relative">
                <div className="absolute inset-0 flex items-center">
                  <span className="w-full border-t border-border/50" />
                </div>
                <div className="relative flex justify-center text-[10px] uppercase tracking-wider">
                  <span className="bg-card px-3 text-muted-foreground font-medium">
                    {loginContent.card.divider}
                  </span>
                </div>
              </div>
            )}

            {/* Local Form */}
            {hasLocal && (
              <form onSubmit={handleSubmit} className="space-y-4">
                <div className="space-y-1.5">
                  <Label className="text-xs font-medium text-muted-foreground uppercase tracking-wider">
                    {loginContent.card.usernameLabel}
                  </Label>
                  <div className="relative group">
                    <input
                      type="text"
                      data-testid="login-username"
                      value={username}
                      onChange={(e) => setUsername(e.target.value)}
                      placeholder={loginContent.card.usernamePlaceholder}
                      className="w-full px-3.5 py-2.5 rounded-lg bg-input/60 border border-border/60 text-sm placeholder:text-muted-foreground/60 focus:outline-none focus:ring-2 focus:ring-primary/30 focus:border-primary/50 transition-all group-hover:border-border"
                    />
                  </div>
                </div>

                <div className="space-y-1.5">
                  <Label className="text-xs font-medium text-muted-foreground uppercase tracking-wider">
                    {loginContent.card.passwordLabel}
                  </Label>
                  <div className="relative group">
                    <input
                      type={showPass ? 'text' : 'password'}
                      data-testid="login-password"
                      value={password}
                      onChange={(e) => setPassword(e.target.value)}
                      placeholder={loginContent.card.passwordPlaceholder}
                      className="w-full px-3.5 py-2.5 pr-10 rounded-lg bg-input/60 border border-border/60 text-sm placeholder:text-muted-foreground/60 focus:outline-none focus:ring-2 focus:ring-primary/30 focus:border-primary/50 transition-all group-hover:border-border"
                    />
                    <button
                      type="button"
                      onClick={() => setShowPass(!showPass)}
                      aria-label={showPass ? 'Hide password' : 'Show password'}
                      aria-pressed={showPass}
                      className="absolute right-3 top-1/2 -translate-y-1/2 text-muted-foreground/60 hover:text-muted-foreground transition-colors p-0.5"
                      tabIndex={-1}
                    >
                      {showPass ? <EyeOff className="w-4 h-4" /> : <Eye className="w-4 h-4" />}
                    </button>
                  </div>
                </div>

                <div className="flex justify-end">
                  <a
                    href="/forgot-password"
                    data-testid="forgot-password-link"
                    className="text-xs text-primary font-medium hover:underline"
                  >
                    {loginContent.card.forgotPassword}
                  </a>
                </div>

                <button
                  type="submit"
                  data-testid="login-submit"
                  disabled={loading}
                  className="w-full flex items-center justify-center gap-2 px-4 py-2.5 rounded-lg bg-primary text-primary-foreground font-medium text-sm hover:bg-primary/90 active:scale-[0.98] transition-all duration-150 disabled:opacity-50 disabled:pointer-events-none shadow-lg shadow-primary/20 hover:-translate-y-0.5"
                >
                  {loading ? (
                    <Loader2 className="w-4 h-4 animate-spin" />
                  ) : (
                    <>
                      <LogIn className="w-4 h-4" />
                      {loginContent.card.submit}
                    </>
                  )}
                </button>
              </form>
            )}

            {/* Only show for local auth */}
            {hasLocal && (
              <p className="text-center text-xs text-muted-foreground pt-2">
                {loginContent.card.noAccount}{' '}
                <a
                  href={EXTERNAL_LINKS.contact.url}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="text-primary font-medium hover:underline"
                >
                  {loginContent.card.contactAdmin}
                </a>
              </p>
            )}
          </>
        )}

        {/* Support links */}
        <div className="flex items-center justify-center gap-4 pt-3 border-t border-border/30">
          {([EXTERNAL_LINKS.community, EXTERNAL_LINKS.contact, EXTERNAL_LINKS.blog] as const).map(
            (link) => (
              <a
                key={link.url}
                href={link.url}
                target="_blank"
                rel="noopener noreferrer"
                className="text-[11px] text-muted-foreground/70 hover:text-primary transition-colors"
              >
                {link.shortLabel}
              </a>
            )
          )}
        </div>
      </div>
    </div>
  )
}

/**
 * Animated background with soft ambient blobs that drift and breathe. The
 * motion is subtle so it never competes with the login form. The animated
 * blur blobs are desktop-only: large animated `filter: blur()` layers force
 * continuous GPU compositing, which causes jank and battery drain on mobile.
 */
function AmbientBackground() {
  const isDesktop = useIsDesktopViewport()

  return (
    <div className="absolute inset-0 pointer-events-none overflow-hidden">
      {/* Base gradient wash */}
      <div className="absolute inset-0 bg-gradient-to-br from-primary/[0.10] via-background to-chart-2/[0.08]" />

      {isDesktop && (
        <>
          {/* Top-left primary blob */}
          <motion.div
            className="absolute -top-[10%] -left-[10%] w-[60vw] h-[60vw] rounded-full bg-primary/[0.12] blur-[100px]"
            animate={{
              x: [0, 40, 0],
              y: [0, -30, 0],
              scale: [1, 1.08, 1],
            }}
            transition={{ duration: 18, repeat: Infinity, ease: 'easeInOut' }}
          />

          {/* Bottom-right chart blob */}
          <motion.div
            className="absolute -bottom-[10%] -right-[10%] w-[55vw] h-[55vw] rounded-full bg-chart-2/[0.10] blur-[100px]"
            animate={{
              x: [0, -30, 0],
              y: [0, 40, 0],
              scale: [1.08, 1, 1.08],
            }}
            transition={{ duration: 22, repeat: Infinity, ease: 'easeInOut', delay: 3 }}
          />

          {/* Center muted glow */}
          <motion.div
            className="absolute top-[30%] left-[40%] w-[40vw] h-[40vw] rounded-full bg-primary/[0.07] blur-[110px]"
            animate={{
              x: [0, 20, 0],
              y: [0, -15, 0],
              scale: [1, 1.1, 1],
              opacity: [0.6, 0.9, 0.6],
            }}
            transition={{ duration: 16, repeat: Infinity, ease: 'easeInOut', delay: 1 }}
          />

          {/* Accent blob near the card */}
          <motion.div
            className="absolute top-[55%] right-[5%] w-[25vw] h-[25vw] rounded-full bg-chart-2/[0.08] blur-[90px]"
            animate={{
              x: [0, -20, 0],
              y: [0, 20, 0],
              scale: [1, 1.1, 1],
            }}
            transition={{ duration: 20, repeat: Infinity, ease: 'easeInOut', delay: 5 }}
          />
        </>
      )}

      {/* Soft vignette to keep focus in the center */}
      <div className="absolute inset-0 bg-[radial-gradient(circle_at_center,transparent_0%,var(--background)_80%)] opacity-50" />

      {/* Dot grid pattern */}
      <div
        className="absolute inset-0 opacity-[0.04]"
        style={{
          backgroundImage: 'radial-gradient(circle, currentColor 1px, transparent 1px)',
          backgroundSize: '32px 32px',
        }}
      />
    </div>
  )
}
