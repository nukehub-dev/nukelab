// SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
// SPDX-License-Identifier: BSD-2-Clause

import type { OnboardingChecklist, OnboardingState } from '../types/api'
import { parseUtcDate } from './utils'

export const ONBOARDING_STEPS: (keyof OnboardingChecklist)[] = [
  'plan',
  'environment',
  'volume',
  'launch',
  'open',
]

export function defaultOnboardingState(): OnboardingState {
  return {
    seen_at: null,
    dismissed_at: null,
    checklist: {
      plan: false,
      environment: false,
      volume: false,
      launch: false,
      open: false,
    },
    quick_start_accepted: false,
  }
}

function timestampOrNull(value: unknown): string | null {
  return typeof value === 'string' && value ? value : null
}

/**
 * Normalise any stored preference value into a complete onboarding state.
 * Users without the key (created before onboarding shipped) are unseen.
 */
export function normalizeOnboarding(value: unknown): OnboardingState {
  const state = defaultOnboardingState()
  if (!value || typeof value !== 'object') return state
  const raw = value as Record<string, unknown>
  state.seen_at = timestampOrNull(raw.seen_at)
  state.dismissed_at = timestampOrNull(raw.dismissed_at)
  if (raw.checklist && typeof raw.checklist === 'object') {
    const checklist = raw.checklist as Record<string, unknown>
    for (const step of ONBOARDING_STEPS) {
      if (typeof checklist[step] === 'boolean') state.checklist[step] = checklist[step]
    }
  }
  if (typeof raw.quick_start_accepted === 'boolean') {
    state.quick_start_accepted = raw.quick_start_accepted
  }
  return state
}

export function isOnboardingComplete(checklist: OnboardingChecklist): boolean {
  return ONBOARDING_STEPS.every((step) => checklist[step])
}

/** Observable signals that can honestly satisfy checklist steps. */
export interface OnboardingDerivedSignals {
  /** A starter/saved eligible plan is resolved and ready to review. */
  hasPlan: boolean
  /** A starter/saved eligible environment is resolved and ready to review. */
  hasEnvironment: boolean
  /** The user owns a volume, or a server (launch creates/reuses one). */
  hasVolume: boolean
  /** The user owns at least one server. */
  hasServer: boolean
  /** A server shows interaction after its launch (see hasOpenedServer). */
  hasOpenedServer: boolean
}

export function deriveOnboardingChecklist(
  state: OnboardingState,
  signals: OnboardingDerivedSignals
): OnboardingChecklist {
  return {
    plan: state.checklist.plan || signals.hasPlan,
    environment: state.checklist.environment || signals.hasEnvironment,
    volume: state.checklist.volume || signals.hasVolume,
    launch: state.checklist.launch || signals.hasServer,
    open: state.checklist.open || signals.hasOpenedServer,
  }
}

/**
 * Build the smallest patch that persists newly-derived steps, or null when
 * the stored state already reflects every derived step.
 */
export function onboardingPatchForDerived(
  state: OnboardingState,
  derived: OnboardingChecklist
): { checklist: Partial<OnboardingChecklist> } | null {
  const checklist: Partial<OnboardingChecklist> = {}
  for (const step of ONBOARDING_STEPS) {
    if (derived[step] && !state.checklist[step]) checklist[step] = true
  }
  return Object.keys(checklist).length > 0 ? { checklist } : null
}

interface ServerActivityLike {
  started_at?: string | null
  last_activity?: string | null
}

/**
 * A server counts as opened when activity was recorded strictly after its
 * launch stamp: launch itself sets last_activity == started_at, while the
 * access-token path and the in-page heartbeat move it later.
 */
export function hasOpenedServer(servers: ServerActivityLike[]): boolean {
  return servers.some((server) => {
    if (!server.last_activity) return false
    if (!server.started_at) return true
    return parseUtcDate(server.last_activity).getTime() > parseUtcDate(server.started_at).getTime()
  })
}
