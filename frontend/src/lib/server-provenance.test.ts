// SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
// SPDX-License-Identifier: BSD-2-Clause

import { describe, expect, it } from 'vitest'
import {
  artifactRecoveryInfo,
  blankVolumeChoices,
  buildExplicitBindings,
  buildRecoveryDeployPrefill,
  missingArtifactLabels,
  parseManifestInput,
  provenanceErrorMessage,
  recoveryReasonLabel,
  recreationReason,
} from './server-provenance'
import type { ArtifactRecoveryMetadata } from './api'
import type { Environment, Plan, Server } from '../types/api'
import type { Volume } from '../hooks/use-volumes'
import type { VolumeRequirement } from '../types/server-provenance'

const requirements: VolumeRequirement[] = [
  { purpose: 'home', mount_path: '/home/owner', mode: 'read_write' },
]

describe('untrusted environment input', () => {
  it('only parses bounded current-version objects before server approval', () => {
    expect(
      parseManifestInput('{"schema_version":"nukelab.environment/v1","runtime":{"untrusted":true}}')
    ).toMatchObject({ runtime: { untrusted: true } })
    expect(() => parseManifestInput('null')).toThrow('JSON object')
    expect(() => parseManifestInput('[]')).toThrow('JSON object')
    expect(() => parseManifestInput('{')).toThrow('valid environment JSON')
    expect(() => parseManifestInput('{"schema_version":"newer/v2"}')).toThrow('not supported')
  })
  it('bounds UTF-8 bytes rather than only characters', () => {
    expect(() =>
      parseManifestInput(
        JSON.stringify({ schema_version: 'nukelab.environment/v1', text: '界'.repeat(22000) })
      )
    ).toThrow('64 KiB')
  })
})

describe('deliberate volume binding', () => {
  it('never initializes source volume IDs or silently chooses fresh volumes', () => {
    expect(blankVolumeChoices(requirements)).toEqual([{ selection: '', sizeGiB: '' }])
    expect(() => buildExplicitBindings(requirements, blankVolumeChoices(requirements), [])).toThrow(
      'every mount'
    )
  })
  it('preserves validated path/mode with explicit auto-create size', () => {
    expect(
      buildExplicitBindings(requirements, [{ selection: 'fresh', sizeGiB: '1.5' }], [])
    ).toEqual([
      { volume_id: '', mount_path: '/home/owner', mode: 'read_write', max_size_bytes: 1610612736 },
    ])
    for (const sizeGiB of ['', '0', '-1', 'Infinity', 'no'])
      expect(() =>
        buildExplicitBindings(requirements, [{ selection: 'fresh', sizeGiB }], [])
      ).toThrow('positive size')
  })
  it('rejects stale selections and mismatched requirement counts', () => {
    expect(() => buildExplicitBindings(requirements, [], [])).toThrow('Validate')
    expect(() =>
      buildExplicitBindings(requirements, [{ selection: 'foreign-or-deleted', sizeGiB: '' }], [])
    ).toThrow('unavailable')
  })
  it('uses safe feature messages without echoing private backend details', () => {
    const error = Object.assign(new Error('raw private config'), { code: 'invalid_manifest' })
    expect(provenanceErrorMessage(error)).toContain('approved revision')
    expect(provenanceErrorMessage(error)).not.toContain('private config')
    expect(recreationReason('source_not_owned')).toContain('owner')
    const missing = Object.assign(new Error('raw local sha256'), { code: 'artifact_missing' })
    expect(provenanceErrorMessage(missing)).toContain('current environment')
    expect(provenanceErrorMessage(missing)).not.toContain('raw local')
  })
})

function recovery(overrides: Partial<ArtifactRecoveryMetadata> = {}): ArtifactRecoveryMetadata {
  return {
    revision_id: 'rev-1',
    environment_id: 'env-1',
    environment_name: 'Workspace',
    template_active: true,
    plan_id: 'plan-1',
    plan_eligible: true,
    can_deploy_current: true,
    reason_code: null,
    missing_artifacts: ['runtime'],
    runtime_reference: 'workspace:2.5.0',
    toolchain_reference: null,
    mounts: [
      {
        volume_id: 'vol-1',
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
    ...overrides,
  }
}

function deployPlan(overrides: Partial<Plan> = {}): Plan {
  return {
    id: 'plan-1',
    name: 'Small',
    slug: 'small',
    category: 'cpu',
    cpu_limit: 2,
    memory_limit: '4g',
    disk_limit: '20g',
    gpu_limit: 0,
    max_servers_per_user: 3,
    cost_per_hour: 1,
    cooldown_seconds: 0,
    is_public: true,
    visible_to_roles: ['user'],
    allow_servers: true,
    is_active: true,
    priority: 0,
    created_at: '2026-01-01T00:00:00',
    ...overrides,
  }
}

function deployEnvironment(overrides: Partial<Environment> = {}): Environment {
  return {
    id: 'env-1',
    name: 'Workspace',
    slug: 'workspace',
    image: 'workspace:current',
    is_active: true,
    is_public: true,
    created_at: '2026-01-01T00:00:00',
    ...overrides,
  }
}

function deployVolume(overrides: Partial<Volume> = {}): Volume {
  return {
    id: 'vol-1',
    name: 'nukelab-vol-1',
    display_name: 'Data',
    owner_id: 'owner-1',
    visibility: 'private',
    size_bytes: 0,
    max_size_bytes: 1024 ** 3,
    status: 'active',
    server_count: 0,
    created_at: '2026-01-01T00:00:00',
    updated_at: '2026-01-01T00:00:00',
    ...overrides,
  }
}

const sourceServer: Server = {
  id: 'server-1',
  name: 'old-server',
  status: 'stopped',
  user_id: 'owner-1',
  volume_mounts: [
    { volume_id: 'vol-1', mount_path: '/home/owner', mode: 'read_write', is_primary: true },
    { volume_id: 'foreign-vol', mount_path: '/data', mode: 'read_only' },
  ],
}

describe('artifact recovery experience', () => {
  it('extracts only bounded recovery errors', () => {
    const apiError = Object.assign(new Error('missing'), {
      code: 'artifact_missing',
      recovery: recovery(),
    })
    expect(artifactRecoveryInfo(apiError)).toMatchObject({
      code: 'artifact_missing',
      recovery: { missing_artifacts: ['runtime'] },
    })
    expect(artifactRecoveryInfo({ code: 'quota_exceeded', recovery: recovery() })).toBeNull()
    expect(artifactRecoveryInfo({ code: 'artifact_missing' })).toBeNull()
    expect(
      missingArtifactLabels(recovery({ missing_artifacts: ['runtime', 'toolchain'] }))
    ).toEqual(['Runtime image', 'Toolchain image'])
    expect(recoveryReasonLabel('template_inactive')).toContain('inactive')
  })

  it('prefills the current template, eligible plan, and only valid data volumes', () => {
    const prefill = buildRecoveryDeployPrefill({
      recovery: recovery(),
      server: sourceServer,
      plans: [deployPlan()],
      environments: [deployEnvironment()],
      volumes: [deployVolume()],
    })
    expect(prefill).not.toBeNull()
    expect(prefill?.name).toBe('')
    expect(prefill?.environment_id).toBe('env-1')
    expect(prefill?.plan_id).toBe('plan-1')
    expect(prefill?.volume_mounts).toEqual([
      { volume_id: 'vol-1', mount_path: '/home/owner', mode: 'read_write' },
      { volume_id: '', mount_path: '/data', mode: 'read_only' },
    ])
    expect(prefill?.recoveryNotice).toContain('Unavailable existing volumes')
  })

  it('drops inactive templates, ineligible plans, and foreign volumes', () => {
    expect(
      buildRecoveryDeployPrefill({
        recovery: recovery({ template_active: false, can_deploy_current: false }),
        server: sourceServer,
        plans: [deployPlan()],
        environments: [deployEnvironment({ is_active: false })],
        volumes: [deployVolume()],
      })
    ).toBeNull()
    expect(
      buildRecoveryDeployPrefill({
        recovery: recovery({ environment_id: 'missing-env' }),
        server: sourceServer,
        plans: [deployPlan()],
        environments: [deployEnvironment()],
        volumes: [deployVolume()],
      })
    ).toBeNull()

    const prefill = buildRecoveryDeployPrefill({
      recovery: recovery({ plan_eligible: false }),
      server: sourceServer,
      plans: [deployPlan()],
      environments: [deployEnvironment()],
      volumes: [deployVolume()],
    })
    expect(prefill?.plan_id).toBeUndefined()
    expect(prefill?.volume_mounts).toEqual([
      { volume_id: 'vol-1', mount_path: '/home/owner', mode: 'read_write' },
      { volume_id: '', mount_path: '/data', mode: 'read_only' },
    ])

    const noMetadataMounts = buildRecoveryDeployPrefill({
      recovery: recovery({ mounts: [] }),
      server: sourceServer,
      plans: [deployPlan()],
      environments: [deployEnvironment()],
      volumes: [deployVolume()],
    })
    expect(noMetadataMounts?.volume_mounts).toEqual([
      { volume_id: 'vol-1', mount_path: '/home/owner', mode: 'read_write' },
      { volume_id: '', mount_path: '/data', mode: 'read_only' },
    ])
  })
})
