// SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
// SPDX-License-Identifier: BSD-2-Clause

import { test, expect } from '@playwright/test'
import type { APIRequestContext } from '@playwright/test'
import {
  adminLogin,
  createServer,
  createTestEnvironment,
  createVolume,
  deactivateEnvironment,
  deleteServer,
  deleteVolumeWhenDetached,
  getPlanBySlug,
  getServer,
  startServer,
  waitForServerStatus,
} from './helpers/api'
import { execInContainer, poll } from './helpers/combined-fixtures'
import {
  E2E_DEV_IMAGE,
  E2E_TOOLCHAIN_IMAGE,
  E2E_WORKSPACE_IMAGE,
  EXTERNAL_SERVER,
  uniqueName,
} from './helpers/runtime'

interface SpawnedEnvironmentServer {
  environmentId: string
  volumeId: string
  serverId: string
}

interface SpawnOptions {
  prefix: string
  image: string
  category: string
  toolImage?: string
}

async function spawnEnvironmentServer(
  request: APIRequestContext,
  token: string,
  options: SpawnOptions
): Promise<SpawnedEnvironmentServer> {
  const environment = await createTestEnvironment(request, token, {
    prefix: options.prefix,
    image: options.image,
    category: options.category,
    toolImage: options.toolImage,
    toolMounts: options.toolImage ? ['/opt/nuke'] : undefined,
  })
  const volume = await createVolume(request, token, {
    display_name: uniqueName(`${options.prefix}-home`),
    max_size_bytes: 2 * 1024 ** 3,
  })
  const plan = await getPlanBySlug(request, token, 'small')
  const created = await createServer(request, token, {
    name: uniqueName(options.prefix),
    plan_id: plan.id,
    environment_id: environment.id,
    volume_id: volume.id,
    volume_mode: 'read_write',
  })
  if (created.status === 'stopped') {
    await startServer(request, token, created.id)
  }
  await waitForServerStatus(request, token, created.id, ['running'], {
    timeoutMs: 180_000,
  })
  return { environmentId: environment.id, volumeId: volume.id, serverId: created.id }
}

async function cleanupSpawned(
  request: APIRequestContext,
  token: string,
  spawned: SpawnedEnvironmentServer | undefined
): Promise<void> {
  if (!spawned) return
  try {
    await deleteServer(request, token, spawned.serverId)
  } finally {
    try {
      await deleteVolumeWhenDetached(request, token, spawned.volumeId)
    } finally {
      await deactivateEnvironment(request, token, spawned.environmentId)
    }
  }
}

async function runningContainerId(
  request: APIRequestContext,
  token: string,
  serverId: string
): Promise<string> {
  return poll(
    'running server container id',
    async () => {
      const server = await getServer(request, token, serverId)
      if (!server.container_id) throw new Error('server has no container yet')
      return server.container_id
    },
    (containerId) => containerId.length > 0,
    { timeoutMs: 60_000, intervalMs: 2000 }
  )
}

test.describe('Dev environment image', () => {
  test.describe.configure({ timeout: 240_000 })

  test.skip(
    !EXTERNAL_SERVER,
    'Dev image smoke needs a single-origin stack; set E2E_EXTERNAL_SERVER=1 (and BASE_URL).'
  )

  let token: string | undefined
  let spawned: SpawnedEnvironmentServer | undefined

  test.beforeAll(async ({ request }) => {
    if (!EXTERNAL_SERVER) return
    token = (await adminLogin(request)).access_token
    spawned = await spawnEnvironmentServer(request, token, {
      prefix: 'e2e-dev',
      image: E2E_DEV_IMAGE,
      category: 'dev',
    })
  })

  test.afterAll(async ({ request }) => {
    if (!token) return
    await cleanupSpawned(request, token, spawned)
  })

  test('ttyd responds on port 7681 inside the dev server @workspace @dev', async ({ request }) => {
    if (!token || !spawned) throw new Error('dev server was not spawned')
    const containerId = await runningContainerId(request, token, spawned.serverId)
    const probe = await poll(
      'ttyd on port 7681',
      () => execInContainer(containerId, 'curl -fsS http://127.0.0.1:7681/ > /dev/null && echo ok'),
      (value) => value === 'ok',
      { timeoutMs: 60_000, intervalMs: 2000 }
    )
    expect(probe).toBe('ok')
  })
})

test.describe('Toolchain composition into the workspace runtime', () => {
  test.describe.configure({ timeout: 240_000 })

  test.skip(
    !EXTERNAL_SERVER,
    'Toolchain composition needs a single-origin stack; set E2E_EXTERNAL_SERVER=1 (and BASE_URL).'
  )

  let token: string | undefined
  let spawned: SpawnedEnvironmentServer | undefined

  test.beforeAll(async ({ request }) => {
    if (!EXTERNAL_SERVER) return
    token = (await adminLogin(request)).access_token
    spawned = await spawnEnvironmentServer(request, token, {
      prefix: 'e2e-toolchain',
      image: E2E_WORKSPACE_IMAGE,
      category: 'workspace',
      toolImage: E2E_TOOLCHAIN_IMAGE,
    })
  })

  test.afterAll(async ({ request }) => {
    if (!token) return
    await cleanupSpawned(request, token, spawned)
  })

  test('toolchain volume mounts and env reaches the workspace runtime @workspace @toolchain', async ({
    request,
  }) => {
    if (!token || !spawned) throw new Error('workspace server was not spawned')
    const containerId = await runningContainerId(request, token, spawned.serverId)

    const manifestText = await poll(
      'toolchain manifest at /opt/nuke/nukelab-toolchain.json',
      () => execInContainer(containerId, 'cat /opt/nuke/nukelab-toolchain.json'),
      (value) => value.includes('"e2e-toolchain"'),
      { timeoutMs: 60_000, intervalMs: 2000 }
    )
    const manifest = JSON.parse(manifestText) as {
      name: string
      env: Record<string, string>
      env_prepend: Record<string, string>
    }
    expect(manifest.name).toBe('e2e-toolchain')
    expect(manifest.env.NUKE_E2E_TOOLCHAIN).toBe('fixture')
    expect((manifest.env_prepend.PATH ?? '').split(':')).toContain('/opt/nuke/bin')

    // The spawner composes the manifest into the container environment:
    // env scalars are set directly and env_prepend entries lead PATH.
    expect(execInContainer(containerId, 'printenv NUKE_E2E_TOOLCHAIN')).toBe('fixture')
    expect(execInContainer(containerId, 'printenv NUKE_TOOLCHAIN_DATA_DIR')).toBe('/opt/nuke/data')
    expect(execInContainer(containerId, 'printenv NUKE_DIR')).toBe('/opt/nuke')
    expect(execInContainer(containerId, 'printenv PATH')).toMatch(/^\/opt\/nuke\/bin:/)
    expect(execInContainer(containerId, 'command -v e2e-toolchain-probe')).toBe(
      '/opt/nuke/bin/e2e-toolchain-probe'
    )
    expect(execInContainer(containerId, 'e2e-toolchain-probe')).toBe(
      'e2e-toolchain:fixture:/opt/nuke/data'
    )
  })
})
