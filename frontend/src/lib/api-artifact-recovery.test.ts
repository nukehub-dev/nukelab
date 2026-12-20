// SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
// SPDX-License-Identifier: BSD-2-Clause

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ApiError, api, parseArtifactRecovery } from './api'

function jsonResponse(body: unknown, status: number): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

beforeEach(() => {
  vi.stubGlobal('localStorage', {
    getItem: (key: string) => (key === 'nukelab-token' ? 'token' : null),
    setItem: vi.fn(),
    removeItem: vi.fn(),
  })
})

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('artifact recovery error metadata', () => {
  it('parses bounded recovery hints and maps artifact_missing to actionable copy', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(
        jsonResponse(
          {
            detail: {
              code: 'artifact_missing',
              recovery: {
                revision_id: '11111111-1111-4111-8111-111111111111',
                environment_id: '22222222-2222-4222-8222-222222222222',
                environment_name: 'Workspace',
                template_active: true,
                plan_id: '33333333-3333-4333-8333-333333333333',
                plan_eligible: true,
                can_deploy_current: true,
                reason_code: null,
                missing_artifacts: ['runtime', 'ignored'],
                runtime_reference: 'workspace:2.5.0',
                toolchain_reference: null,
                mounts: [
                  {
                    volume_id: '44444444-4444-4444-8444-444444444444',
                    mount_path: '/home/owner',
                    mode: 'read_write',
                    available: true,
                  },
                  {
                    volume_id: null,
                    mount_path: '/data',
                    mode: 'read_only',
                    available: false,
                  },
                ],
                local_id: 'sha256:secret-local-id',
                host_path: '/var/lib/docker/secret',
              },
            },
          },
          409
        )
      )
    )

    const error = await api.post('/servers/1/start', {}).catch((reason: unknown) => reason)

    expect(error).toBeInstanceOf(ApiError)
    const apiError = error as ApiError
    expect(apiError.status).toBe(409)
    expect(apiError.code).toBe('artifact_missing')
    expect(apiError.message).toContain('current environment')
    expect(apiError.recovery).toMatchObject({
      environment_id: '22222222-2222-4222-8222-222222222222',
      template_active: true,
      can_deploy_current: true,
      missing_artifacts: ['runtime'],
      runtime_reference: 'workspace:2.5.0',
    })
    expect(apiError.recovery?.mounts).toEqual([
      {
        volume_id: '44444444-4444-4444-8444-444444444444',
        mount_path: '/home/owner',
        mode: 'read_write',
        available: true,
      },
      { volume_id: null, mount_path: '/data', mode: 'read_only', available: false },
    ])
    expect(JSON.stringify(apiError.recovery)).not.toContain('secret')
  })

  it('ignores malformed recovery metadata and keeps generic artifact errors sane', async () => {
    expect(parseArtifactRecovery({ can_deploy_current: 'yes', mounts: 'bad' })).toMatchObject({
      can_deploy_current: false,
      mounts: [],
    })
    expect(parseArtifactRecovery(null)).toBeUndefined()

    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(jsonResponse({ detail: { code: 'artifact_unavailable' } }, 503))
    )
    const error = await api.post('/servers/1/start', {}).catch((reason: unknown) => reason)
    expect(error).toBeInstanceOf(ApiError)
    expect((error as ApiError).code).toBe('artifact_unavailable')
    expect((error as Error).message).toContain('environment image is unavailable')
    expect((error as ApiError).recovery).toBeUndefined()
  })
})
