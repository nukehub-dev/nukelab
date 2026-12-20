// SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
// SPDX-License-Identifier: BSD-2-Clause

import type { ArtifactRecoveryMetadata } from './api'
import { isServerPlan } from './plan-availability'
import type { Environment, Plan, Server } from '../types/api'
import type { Volume } from '../hooks/use-volumes'
import type { ExplicitVolumeBinding, VolumeRequirement } from '../types/server-provenance'

export const MANIFEST_MAX_BYTES = 65_536

export function parseManifestInput(raw: string): Record<string, unknown> {
  if (new TextEncoder().encode(raw).byteLength > MANIFEST_MAX_BYTES) {
    throw new Error('Environment files must be 64 KiB or smaller.')
  }
  let data: unknown
  try {
    data = JSON.parse(raw)
  } catch {
    throw new Error('Enter a valid environment JSON file.')
  }
  if (!data || typeof data !== 'object' || Array.isArray(data)) {
    throw new Error('An environment file must contain a JSON object.')
  }
  if (!('schema_version' in data) || data.schema_version !== 'nukelab.environment/v1') {
    throw new Error('This environment file version is not supported.')
  }
  return data as Record<string, unknown>
}

export interface VolumeChoice {
  selection: string
  sizeGiB: string
}

export function blankVolumeChoices(requirements: VolumeRequirement[]): VolumeChoice[] {
  return requirements.map(() => ({ selection: '', sizeGiB: '' }))
}

export function buildExplicitBindings(
  requirements: VolumeRequirement[],
  choices: VolumeChoice[],
  volumes: Volume[]
): ExplicitVolumeBinding[] {
  if (!requirements.length || requirements.length !== choices.length) {
    throw new Error('Validate the environment before choosing its data volumes.')
  }
  return requirements.map((requirement, index) => {
    const choice = choices[index]
    if (!choice.selection) throw new Error('Choose a fresh or existing volume for every mount.')
    if (choice.selection === 'fresh') {
      const bytes = Math.ceil(Number(choice.sizeGiB) * 1024 ** 3)
      if (!Number.isSafeInteger(bytes) || bytes <= 0) {
        throw new Error('Enter a positive size for each fresh volume.')
      }
      return {
        volume_id: '',
        mount_path: requirement.mount_path,
        mode: requirement.mode,
        max_size_bytes: bytes,
      }
    }
    const volume = volumes.find((item) => item.id === choice.selection && item.status === 'active')
    if (!volume) throw new Error('A selected volume is unavailable. Refresh the volume choices.')
    return { volume_id: volume.id, mount_path: requirement.mount_path, mode: requirement.mode }
  })
}

const errors: Record<string, string> = {
  invalid_manifest: 'The environment file is invalid or does not match an approved revision.',
  source_unrecorded: 'This server has no captured environment to recreate.',
  unrecorded: 'This server has no captured environment to recreate.',
  source_launch_not_found: 'The captured source launch is unavailable to this account.',
  source_not_owned: 'Recreation from a launch is available only to its owner.',
  revision_unavailable: 'The approved environment revision is unavailable or has been revoked.',
  artifact_missing:
    'A captured environment image is missing locally. NukeLab never substitutes a newer image; deploy a new server from the current environment instead.',
  artifact_unavailable:
    'A captured environment image is temporarily unavailable. Try again shortly or deploy from the current environment.',
  artifact_mismatch:
    'The captured image does not match its approved identity. NukeLab never substitutes a different image.',
  permission_revoked: 'You no longer have access to this approved environment.',
  unsupported_manifest: 'This environment file version is not supported.',
  volume_bindings_mismatch:
    'Choose a volume for each validated mount without changing its path or access mode.',
  invalid_volume_requirement: 'This environment has unsupported data mount requirements.',
  provenance_unavailable: 'Recorded environment details are temporarily unavailable.',
  volume_requirements_mismatch:
    'Choose a volume for each validated mount without changing its path or access mode.',
}

export function provenanceErrorMessage(error: unknown): string {
  if (error && typeof error === 'object' && 'code' in error && typeof error.code === 'string') {
    const message = errors[error.code]
    if (message) return message
  }
  return error instanceof Error ? error.message : 'Environment details are temporarily unavailable.'
}

export function recreationReason(code: string | null): string {
  return code && errors[code]
    ? errors[code]
    : 'Recreation is unavailable under the current environment permissions.'
}

const RECOVERY_ERROR_CODES = new Set([
  'artifact_missing',
  'artifact_unavailable',
  'artifact_mismatch',
  'revision_unavailable',
])

export interface ArtifactRecoveryInfo {
  code: string
  recovery: ArtifactRecoveryMetadata
}

/** Extract server-supplied recovery hints only for bounded artifact failure codes. */
export function artifactRecoveryInfo(error: unknown): ArtifactRecoveryInfo | null {
  if (!error || typeof error !== 'object') return null
  const candidate = error as {
    code?: unknown
    recovery?: ArtifactRecoveryMetadata
  }
  if (typeof candidate.code !== 'string' || !RECOVERY_ERROR_CODES.has(candidate.code)) return null
  if (!candidate.recovery || typeof candidate.recovery !== 'object') return null
  return { code: candidate.code, recovery: candidate.recovery }
}

export function recoveryReasonLabel(reason: string | null | undefined): string {
  switch (reason) {
    case 'template_inactive':
      return 'The environment template is inactive.'
    case 'template_unavailable':
      return 'The environment template no longer exists.'
    case 'environment_unavailable':
      return 'The current environment is not available to this account.'
    case 'permission_revoked':
      return 'You no longer have permission to deploy from this environment.'
    case 'plan_unavailable':
      return 'The previous plan is no longer available.'
    default:
      return 'A new server cannot be deployed from the current environment right now.'
  }
}

export function missingArtifactLabels(recovery: ArtifactRecoveryMetadata): string[] {
  return recovery.missing_artifacts.map((kind) =>
    kind === 'toolchain' ? 'Toolchain image' : 'Runtime image'
  )
}

export interface RecoveryDeployPrefill {
  name: string
  plan_id?: string
  environment_id?: string
  volume_mounts: Array<{
    volume_id: string
    mount_path: string
    mode: 'read_only' | 'read_write'
    max_size_bytes?: number | null
  }>
  recoveryNotice: string
}

/**
 * Build deliberate deploy-dialog defaults from recovery metadata, the current
 * catalogs, and the source server's mounts. Invalid/foreign volume IDs are
 * dropped while their container paths and modes stay visible for review.
 */
export function buildRecoveryDeployPrefill({
  recovery,
  server,
  plans,
  environments,
  volumes,
}: {
  recovery: ArtifactRecoveryMetadata
  server?: Server | null
  plans: Plan[]
  environments: Environment[]
  volumes: Volume[]
}): RecoveryDeployPrefill | null {
  if (!recovery.can_deploy_current || !recovery.environment_id) return null
  const serverPlans = plans.filter((plan) => isServerPlan(plan) && plan.is_active)
  const eligibleEnvironments = environments.filter((environment) => environment.is_active)
  const environment = eligibleEnvironments.find((item) => item.id === recovery.environment_id)
  if (environments.length > 0 && !environment) return null
  if (environments.length === 0 && !recovery.template_active) return null
  const environmentId = environment?.id ?? recovery.environment_id
  if (!environmentId) return null

  const planId =
    recovery.plan_eligible &&
    recovery.plan_id &&
    (plans.length === 0 || serverPlans.some((plan) => plan.id === recovery.plan_id))
      ? recovery.plan_id
      : undefined

  const activeVolumeIds = new Set(
    volumes.filter((volume) => volume.status === 'active').map((volume) => volume.id)
  )
  const sourceMounts = recovery.mounts.length
    ? recovery.mounts
    : (server?.volume_mounts ?? []).map((mount) => ({
        volume_id: mount.volume_id,
        mount_path: mount.mount_path,
        mode: mount.mode,
        available: activeVolumeIds.has(mount.volume_id),
      }))
  const mounts: RecoveryDeployPrefill['volume_mounts'] = sourceMounts.slice(0, 32).map((mount) => {
    const mode: 'read_only' | 'read_write' = mount.mode === 'read_only' ? 'read_only' : 'read_write'
    const volumeId =
      mount.available !== false &&
      mount.volume_id &&
      (volumes.length === 0 || activeVolumeIds.has(mount.volume_id))
        ? mount.volume_id
        : ''
    return {
      volume_id: volumeId,
      mount_path: mount.mount_path,
      mode,
    }
  })
  const unavailableCount = mounts.filter((mount) => !mount.volume_id).length
  const recoveryNotice = unavailableCount
    ? 'Deploying a new server from the current environment. The previous server and its launch history stay unchanged. Unavailable existing volumes are not preselected; their mount paths are preserved and you can choose a current or fresh volume.'
    : 'Deploying a new server from the current environment. The previous server and its launch history stay unchanged. Choose a new name and review the current plan and volumes before deploying.'
  return {
    name: '',
    plan_id: planId,
    environment_id: environmentId,
    volume_mounts: mounts,
    recoveryNotice,
  }
}
