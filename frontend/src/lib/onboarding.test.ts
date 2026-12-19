// SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
// SPDX-License-Identifier: BSD-2-Clause

import { describe, expect, it } from 'vitest'
import {
  deriveOnboardingChecklist,
  hasOpenedServer,
  isOnboardingComplete,
  normalizeOnboarding,
  onboardingPatchForDerived,
} from './onboarding'

describe('normalizeOnboarding', () => {
  it('treats a missing or malformed value as unseen', () => {
    for (const value of [undefined, null, 'nope', 42]) {
      const state = normalizeOnboarding(value)
      expect(state.seen_at).toBeNull()
      expect(state.dismissed_at).toBeNull()
      expect(state.checklist.launch).toBe(false)
      expect(state.quick_start_accepted).toBe(false)
    }
  })

  it('keeps valid fields and drops unknown checklist steps', () => {
    const state = normalizeOnboarding({
      seen_at: '2026-01-01T00:00:00',
      dismissed_at: '',
      checklist: { plan: true, launch: 'yes', bogus: true },
      quick_start_accepted: true,
    })
    expect(state.seen_at).toBe('2026-01-01T00:00:00')
    expect(state.dismissed_at).toBeNull()
    expect(state.checklist.plan).toBe(true)
    expect(state.checklist.launch).toBe(false)
    expect(state.quick_start_accepted).toBe(true)
  })
})

describe('deriveOnboardingChecklist', () => {
  const state = normalizeOnboarding({ checklist: { open: true } })

  it('or-merges stored steps with observable signals', () => {
    const derived = deriveOnboardingChecklist(state, {
      hasPlan: true,
      hasEnvironment: false,
      hasVolume: true,
      hasServer: true,
      hasOpenedServer: false,
    })
    expect(derived).toEqual({
      plan: true,
      environment: false,
      volume: true,
      launch: true,
      open: true,
    })
  })

  it('reports completeness only when every step is satisfied', () => {
    const derived = deriveOnboardingChecklist(state, {
      hasPlan: true,
      hasEnvironment: false,
      hasVolume: true,
      hasServer: true,
      hasOpenedServer: false,
    })
    expect(isOnboardingComplete(derived)).toBe(false)
    expect(
      isOnboardingComplete({
        plan: true,
        environment: true,
        volume: true,
        launch: true,
        open: true,
      })
    ).toBe(true)
  })
})

describe('onboardingPatchForDerived', () => {
  it('returns only newly derived steps', () => {
    const state = normalizeOnboarding({ checklist: { plan: true } })
    const derived = deriveOnboardingChecklist(state, {
      hasPlan: true,
      hasEnvironment: true,
      hasVolume: false,
      hasServer: false,
      hasOpenedServer: false,
    })
    expect(onboardingPatchForDerived(state, derived)).toEqual({
      checklist: { environment: true },
    })
  })

  it('returns null when nothing new is derived', () => {
    const state = normalizeOnboarding({ checklist: { plan: true } })
    expect(onboardingPatchForDerived(state, state.checklist)).toBeNull()
  })
})

describe('hasOpenedServer', () => {
  it('does not count the launch stamp itself as opening', () => {
    expect(
      hasOpenedServer([{ started_at: '2026-01-01T10:00:00', last_activity: '2026-01-01T10:00:00' }])
    ).toBe(false)
  })

  it('counts later activity as opening', () => {
    expect(
      hasOpenedServer([{ started_at: '2026-01-01T10:00:00', last_activity: '2026-01-01T10:05:00' }])
    ).toBe(true)
    expect(hasOpenedServer([{ last_activity: '2026-01-01T10:05:00' }])).toBe(true)
    expect(hasOpenedServer([{ started_at: '2026-01-01T10:00:00' }])).toBe(false)
    expect(hasOpenedServer([])).toBe(false)
  })
})
