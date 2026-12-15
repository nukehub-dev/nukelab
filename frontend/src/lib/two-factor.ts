// SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
// SPDX-License-Identifier: BSD-2-Clause

/** Pure helpers for the TOTP two-factor UI (settings + login challenge). */

export interface TwoFactorStatus {
  enabled: boolean
  enabled_at: string | null
  pending_enrollment: boolean
  recovery_codes_remaining: number
  has_password: boolean
  setup_required_for_admin: boolean
  policy_requires_2fa_for_admins: boolean
}

export interface TwoFactorEnrollment {
  secret: string
  otpauth_uri: string
  recovery_codes: string[]
}

/** Group a base32 secret in blocks of four for manual authenticator entry. */
export function formatTotpSecret(secret: string): string {
  const cleaned = secret.replace(/\s+/g, '').toUpperCase()
  return cleaned.match(/.{1,4}/g)?.join(' ') ?? cleaned
}

/** Plain-text backup document for recovery codes (shown once at enrollment). */
export function recoveryCodesDocument(codes: string[]): string {
  return [
    'NukeLab two-factor recovery codes',
    '',
    'Each code can be used once, instead of your authenticator app, when signing in.',
    'Store this file somewhere safe. Anyone with a code can sign in as you.',
    '',
    ...codes,
    '',
  ].join('\n')
}

/** Trigger a browser download of the recovery-code document. */
export function downloadRecoveryCodes(codes: string[]): void {
  const blob = new Blob([recoveryCodesDocument(codes)], { type: 'text/plain' })
  const url = window.URL.createObjectURL(blob)
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = 'nukelab-recovery-codes.txt'
  document.body.appendChild(anchor)
  anchor.click()
  document.body.removeChild(anchor)
  window.URL.revokeObjectURL(url)
}

export async function copyText(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text)
    return true
  } catch {
    return false
  }
}
