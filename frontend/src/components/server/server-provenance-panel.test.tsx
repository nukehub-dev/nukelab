// SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
// SPDX-License-Identifier: BSD-2-Clause

import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'
import { EnvironmentRecoveryNotice } from './server-provenance-panel'
import type { ArtifactRecoveryMetadata } from '../../lib/api'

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
      { volume_id: 'vol-1', mount_path: '/home/owner', mode: 'read_write', available: true },
      { volume_id: null, mount_path: '/data', mode: 'read_only', available: false },
    ],
    ...overrides,
  }
}

function renderNotice(
  error: unknown,
  props: { onDeployCurrent?: () => void; onDismiss?: () => void } = {
    onDeployCurrent: () => undefined,
    onDismiss: () => undefined,
  }
) {
  return renderToStaticMarkup(<EnvironmentRecoveryNotice error={error} {...props} />)
}

describe('EnvironmentRecoveryNotice', () => {
  it('explains the missing pinned image and offers a new server from the current environment', () => {
    const html = renderNotice({
      code: 'artifact_missing',
      recovery: recovery(),
    })

    expect(html).toContain('Environment image missing locally')
    expect(html).toContain(
      'Runtime image for this server’s pinned approved revision is not available locally.'
    )
    expect(html).toContain('workspace:2.5.0')
    expect(html).toContain('Workspace')
    expect(html).toContain('never substitutes a newer image')
    expect(html).toContain('1 existing data mount is unavailable')
    expect(html).toContain('mount path stays preserved')
    expect(html).toContain('Deploy new server from current environment')
    expect(html).toContain('Dismiss')
    expect(html).not.toContain('sha256:')
  })

  it('never offers a current-template deploy when the template is inactive', () => {
    const html = renderNotice({
      code: 'revision_unavailable',
      recovery: recovery({
        template_active: false,
        can_deploy_current: false,
        reason_code: 'template_inactive',
        missing_artifacts: [],
        runtime_reference: null,
      }),
    })

    expect(html).toContain('Environment template unavailable')
    expect(html).toContain('inactive')
    expect(html).not.toContain('Deploy new server from current environment')
  })

  it('renders nothing for unrelated errors', () => {
    expect(renderNotice(new Error('other failure'))).toBe('')
  })
})
