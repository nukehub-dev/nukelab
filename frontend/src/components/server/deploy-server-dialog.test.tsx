// SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
// SPDX-License-Identifier: BSD-2-Clause

import type { ReactNode } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it, vi } from 'vitest'

vi.mock('@tanstack/react-router', () => ({
  Link: ({ children }: { children: ReactNode }) => <a href="#deploy-test">{children}</a>,
}))

import { DeployServerDialog } from './deploy-server-dialog'

describe('DeployServerDialog recovery preset', () => {
  it('shows the recovery notice while leaving normal validation and naming to the dialog', () => {
    const html = renderToStaticMarkup(
      <DeployServerDialog
        open
        onOpenChange={() => undefined}
        plans={[]}
        environments={[]}
        volumes={[]}
        initialValues={{
          name: '',
          environment_id: 'env-1',
          volume_mounts: [{ volume_id: '', mount_path: '/home/owner', mode: 'read_write' }],
          recoveryNotice:
            'Deploying a new server from the current environment. The previous server and its launch history stay unchanged.',
        }}
        isPending={false}
        onDeploy={() => undefined}
      />
    )

    expect(html).toContain('data-testid="deploy-recovery-notice"')
    expect(html).toContain('current environment')
    expect(html).toContain('Deploy')
  })
})
