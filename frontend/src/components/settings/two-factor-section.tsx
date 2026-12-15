// SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
// SPDX-License-Identifier: BSD-2-Clause

import { useCallback, useEffect, useState } from 'react'
import { Copy, Download, KeyRound, Loader2, ShieldCheck, ShieldOff } from 'lucide-react'
import { api } from '../../lib/api'
import {
  copyText,
  downloadRecoveryCodes,
  formatTotpSecret,
  type TwoFactorEnrollment,
  type TwoFactorStatus,
} from '../../lib/two-factor'
import { parseUtcDate } from '../../lib/utils'
import { useToast } from '../../stores/toast-store'
import { Button } from '../ui/button'
import { Card } from '../ui/card'
import { Input } from '../ui/input'
import { Label } from '../ui/label'

export function TwoFactorSection() {
  const { success, error } = useToast()
  const [status, setStatus] = useState<TwoFactorStatus | null>(null)
  const [enrollment, setEnrollment] = useState<TwoFactorEnrollment | null>(null)
  const [confirmCode, setConfirmCode] = useState('')
  const [disablePassword, setDisablePassword] = useState('')
  const [disableCode, setDisableCode] = useState('')
  const [busy, setBusy] = useState<string | null>(null)

  const loadStatus = useCallback(async () => {
    try {
      setStatus(await api.get<TwoFactorStatus>('/auth/2fa/status'))
    } catch {
      setStatus(null)
    }
  }, [])

  useEffect(() => {
    let active = true
    api
      .get<TwoFactorStatus>('/auth/2fa/status')
      .then((data) => {
        if (active) setStatus(data)
      })
      .catch(() => {
        if (active) setStatus(null)
      })
    return () => {
      active = false
    }
  }, [])

  const startEnroll = async () => {
    setBusy('enroll')
    try {
      const data = await api.post<TwoFactorEnrollment>('/auth/2fa/enroll', {})
      setEnrollment(data)
      setConfirmCode('')
    } catch (err) {
      error('Could not start enrollment', err instanceof Error ? err.message : 'Try again')
    } finally {
      setBusy(null)
    }
  }

  const confirmEnroll = async () => {
    setBusy('confirm')
    try {
      await api.post<TwoFactorStatus>('/auth/2fa/confirm', { code: confirmCode.trim() })
      setEnrollment(null)
      setConfirmCode('')
      await loadStatus()
      success('Two-factor authentication enabled', 'Your account now requires a code at sign-in')
    } catch (err) {
      error('Confirmation failed', err instanceof Error ? err.message : 'Check the code and retry')
    } finally {
      setBusy(null)
    }
  }

  const disable = async () => {
    setBusy('disable')
    try {
      const body =
        status?.has_password === false
          ? { code: disableCode.trim() }
          : { password: disablePassword }
      await api.delete('/auth/2fa', undefined, { body })
      setDisablePassword('')
      setDisableCode('')
      await loadStatus()
      success('Two-factor authentication disabled', 'Sign-in no longer requires a code')
    } catch (err) {
      error('Could not disable', err instanceof Error ? err.message : 'Try again')
    } finally {
      setBusy(null)
    }
  }

  return (
    <Card variant="default" className="relative overflow-hidden p-6">
      <div className="flex items-start gap-3">
        <div className="p-2 rounded-xl bg-primary/10 shrink-0">
          <KeyRound className="w-5 h-5 text-primary" />
        </div>
        <div className="min-w-0">
          <h3 className="text-lg font-semibold">Two-factor authentication</h3>
          <p className="text-sm text-muted-foreground">
            Require an authenticator-app code (or a one-time recovery code) after your password at
            sign-in.
          </p>
        </div>
      </div>

      {!status ? (
        <p className="flex items-center gap-2 pt-4 text-sm text-muted-foreground">
          <Loader2 className="w-4 h-4 animate-spin" /> Loading two-factor status…
        </p>
      ) : (
        <div className="space-y-4 pt-4">
          {status.setup_required_for_admin && (
            <p
              data-testid="totp-setup-required"
              className="rounded-lg border border-amber-300/40 bg-amber-500/10 p-3 text-sm text-amber-700 dark:text-amber-300"
            >
              Administrator accounts must enable two-factor authentication. Finish enrollment below
              — or at your next sign-in — to keep full access.
            </p>
          )}

          {status.enabled ? (
            <div className="space-y-4">
              <p className="flex items-center gap-2 text-sm text-emerald-600 dark:text-emerald-400">
                <ShieldCheck className="w-4 h-4" />
                Enabled
                {status.enabled_at &&
                  ` since ${parseUtcDate(status.enabled_at).toLocaleDateString()}`}
                <span className="text-muted-foreground">
                  ({status.recovery_codes_remaining} recovery codes left)
                </span>
              </p>
              {!status.setup_required_for_admin && (
                <div className="space-y-2 rounded-xl border border-border/50 bg-muted/30 p-4">
                  <Label htmlFor="totp-disable-password">
                    {status.has_password
                      ? 'Current password to disable'
                      : 'Authenticator code to disable'}
                  </Label>
                  {status.has_password ? (
                    <Input
                      id="totp-disable-password"
                      data-testid="totp-disable-password"
                      type="password"
                      value={disablePassword}
                      onChange={(e) => setDisablePassword(e.target.value)}
                      placeholder="Your current password"
                    />
                  ) : (
                    <Input
                      id="totp-disable-code"
                      data-testid="totp-disable-code"
                      value={disableCode}
                      onChange={(e) => setDisableCode(e.target.value)}
                      placeholder="6-digit code"
                      inputMode="numeric"
                      autoComplete="one-time-code"
                    />
                  )}
                  <Button
                    variant="destructive"
                    size="sm"
                    onClick={() => void disable()}
                    loading={busy === 'disable'}
                    data-testid="totp-disable-submit"
                  >
                    <ShieldOff className="w-4 h-4 mr-2" />
                    Disable two-factor authentication
                  </Button>
                </div>
              )}
            </div>
          ) : (
            <div className="space-y-3">
              {status.pending_enrollment && !enrollment && (
                <p className="text-sm text-muted-foreground">
                  Enrollment was started but not confirmed. Starting again replaces the previous
                  secret and recovery codes.
                </p>
              )}
              {!enrollment && (
                <Button
                  onClick={() => void startEnroll()}
                  loading={busy === 'enroll'}
                  data-testid="totp-enroll-start"
                >
                  Enable two-factor authentication
                </Button>
              )}
            </div>
          )}

          {enrollment && (
            <div
              className="space-y-4 rounded-xl border border-border/50 bg-muted/30 p-4"
              data-testid="totp-enrollment"
            >
              <p className="text-sm">
                Add this secret to your authenticator app, save the recovery codes, then enter a
                live 6-digit code to finish. The secret and codes are shown only once.
              </p>
              <div className="space-y-1">
                <Label>Secret (manual entry)</Label>
                <div className="flex items-center gap-2">
                  <code className="break-all font-mono text-sm" data-testid="totp-secret">
                    {formatTotpSecret(enrollment.secret)}
                  </code>
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() => void copyText(enrollment.secret)}
                  >
                    <Copy className="w-4 h-4" />
                  </Button>
                </div>
              </div>
              <div className="space-y-1">
                <Label>Setup URI</Label>
                <div className="flex items-center gap-2">
                  <code className="break-all font-mono text-xs text-muted-foreground">
                    {enrollment.otpauth_uri}
                  </code>
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() => void copyText(enrollment.otpauth_uri)}
                  >
                    <Copy className="w-4 h-4" />
                  </Button>
                </div>
              </div>
              <div className="space-y-2">
                <Label>Recovery codes (one-time use)</Label>
                <div
                  className="grid grid-cols-2 gap-1.5 sm:grid-cols-4"
                  data-testid="totp-recovery-codes"
                >
                  {enrollment.recovery_codes.map((code) => (
                    <code
                      key={code}
                      className="rounded-md bg-background px-2 py-1 text-center font-mono text-sm"
                    >
                      {code}
                    </code>
                  ))}
                </div>
                <div className="flex gap-2">
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() =>
                      void copyText(enrollment.recovery_codes.join('\n')).then((ok) => {
                        if (ok) success('Recovery codes copied', 'Store them somewhere safe')
                      })
                    }
                  >
                    <Copy className="w-4 h-4 mr-2" />
                    Copy codes
                  </Button>
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() => downloadRecoveryCodes(enrollment.recovery_codes)}
                  >
                    <Download className="w-4 h-4 mr-2" />
                    Download codes
                  </Button>
                </div>
              </div>
              <div className="space-y-2">
                <Label htmlFor="totp-confirm-code">Confirm with a live code</Label>
                <div className="flex gap-2">
                  <Input
                    id="totp-confirm-code"
                    data-testid="totp-confirm-code"
                    value={confirmCode}
                    onChange={(e) => setConfirmCode(e.target.value)}
                    placeholder="123456"
                    inputMode="numeric"
                    autoComplete="one-time-code"
                  />
                  <Button
                    onClick={() => void confirmEnroll()}
                    loading={busy === 'confirm'}
                    disabled={!confirmCode.trim()}
                    data-testid="totp-confirm-submit"
                  >
                    Confirm
                  </Button>
                </div>
              </div>
            </div>
          )}
        </div>
      )}
    </Card>
  )
}
