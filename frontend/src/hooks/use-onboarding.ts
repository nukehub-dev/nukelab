// SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
// SPDX-License-Identifier: BSD-2-Clause

import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { api } from '../lib/api'
import {
  deriveOnboardingChecklist,
  isOnboardingComplete,
  normalizeOnboarding,
  onboardingPatchForDerived,
  type OnboardingDerivedSignals,
} from '../lib/onboarding'
import { useAuthStore } from '../stores/auth-store'
import type { OnboardingChecklist, OnboardingState } from '../types/api'

export type OnboardingPatch = {
  seen_at?: string | null
  dismissed_at?: string | null
  checklist?: Partial<OnboardingChecklist>
  quick_start_accepted?: boolean
}

/**
 * Persist an onboarding patch through the preferences API and mirror the
 * merged state into the auth store. Best-effort: callers fire-and-forget
 * from flows (deploy submit, server open) that must not fail on it.
 */
export async function saveOnboardingPatch(patch: OnboardingPatch): Promise<OnboardingState | null> {
  const user = useAuthStore.getState().user
  if (!user) return null
  const response = await api.put<Record<string, unknown>>('/preferences/', {
    onboarding: patch,
  })
  const onboarding = normalizeOnboarding(response.onboarding)
  const current = useAuthStore.getState().user
  if (current && current.id === user.id) {
    useAuthStore.getState().setUser({
      ...current,
      preferences: { ...(current.preferences ?? {}), onboarding },
    })
  }
  return onboarding
}

interface UseOnboardingOptions {
  /** Persist seen_at + newly derived steps (default true). */
  autoSync?: boolean
}

/**
 * Derive the checklist from stored state + observable signals and persist
 * progress (seen_at, newly satisfied steps) back through preferences.
 */
export function useOnboarding(
  signals: OnboardingDerivedSignals,
  options: UseOnboardingOptions = {}
) {
  const autoSync = options.autoSync !== false
  const user = useAuthStore((state) => state.user)
  const state = useMemo(
    () => normalizeOnboarding(user?.preferences?.onboarding),
    [user?.preferences?.onboarding]
  )
  const checklist = useMemo(
    () => deriveOnboardingChecklist(state, signals),
    [
      state,
      signals.hasPlan,
      signals.hasEnvironment,
      signals.hasVolume,
      signals.hasServer,
      signals.hasOpenedServer,
    ]
  )
  const [saving, setSaving] = useState(false)
  const savingRef = useRef(false)
  const seenRef = useRef(false)

  const persist = useCallback(async (patch: OnboardingPatch) => {
    if (savingRef.current) return null
    savingRef.current = true
    setSaving(true)
    try {
      return await saveOnboardingPatch(patch)
    } catch {
      return null
    } finally {
      savingRef.current = false
      setSaving(false)
    }
  }, [])

  useEffect(() => {
    if (!autoSync || !user) return
    if (!state.seen_at && !seenRef.current) {
      seenRef.current = true
      void persist({ seen_at: new Date().toISOString() })
      return
    }
    const patch = onboardingPatchForDerived(state, checklist)
    if (patch) void persist(patch)
  }, [autoSync, user, state, checklist, persist])

  const dismiss = useCallback(() => {
    void persist({ dismissed_at: new Date().toISOString() })
  }, [persist])

  const reopen = useCallback(() => {
    seenRef.current = true
    return persist({ seen_at: new Date().toISOString(), dismissed_at: null })
  }, [persist])

  return {
    state,
    checklist,
    isComplete: isOnboardingComplete(checklist),
    isDismissed: Boolean(state.dismissed_at),
    saving,
    dismiss,
    reopen,
  }
}
