// SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
// SPDX-License-Identifier: BSD-2-Clause

import type { Server } from '../types/api'
import type {
  QueueBlockingReason,
  QueuedServerAcceptance,
  ServerQueueEntry,
} from '../types/server-queue'

export function isQueuedServer(
  result: Server | QueuedServerAcceptance
): result is QueuedServerAcceptance {
  return 'queued' in result && result.queued === true
}

export function isQueueId(value: unknown): value is string {
  return (
    typeof value === 'string' &&
    /^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$/i.test(value)
  )
}

export function parseQueueSearch(search: Record<string, unknown>): {
  tab?: 'queue'
  request?: string
  deploy?: true
} {
  const deploy = search.deploy === true || search.deploy === '1' || search.deploy === 'true'
  return {
    ...(search.tab === 'queue' ? { tab: 'queue' as const } : {}),
    ...(search.tab === 'queue' && isQueueId(search.request) ? { request: search.request } : {}),
    ...(deploy ? { deploy: true as const } : {}),
  }
}

export function isQueueActive(entry: Pick<ServerQueueEntry, 'status'>): boolean {
  return entry.status === 'pending' || entry.status === 'starting' || entry.status === 'scheduled'
}

export function canCancelQueuedRequest(
  entry: Pick<ServerQueueEntry, 'status' | 'can_cancel'>
): boolean {
  return entry.status === 'pending' && entry.can_cancel
}

/** Human label for a server-reported blocking reason. */
export function queueBlockingLabel(reason: QueueBlockingReason | null | undefined): string {
  switch (reason) {
    case 'capacity':
      return 'capacity'
    case 'gpu':
      return 'GPU'
    case 'volume_busy':
      return 'busy volume'
    case 'unknown':
      return 'reason unavailable'
    default:
      return 'no blocker reported'
  }
}

/** Format a bounded ETA; the server only reports an ETA when the entry fits now. */
export function formatQueueEta(etaSeconds: number | null | undefined): string {
  if (etaSeconds === null || etaSeconds === undefined || !Number.isFinite(etaSeconds)) {
    return 'unknown'
  }
  if (etaSeconds <= 0) return 'next dispatch'
  if (etaSeconds < 60) return `${Math.ceil(etaSeconds)} sec`
  if (etaSeconds < 3600) return `${Math.ceil(etaSeconds / 60)} min`
  return `${Math.ceil(etaSeconds / 3600)} hr`
}

/**
 * Honest start-estimate label for a pending entry: an estimate only when the
 * server computed one, otherwise "unknown" with the blocking reason.
 */
export function queueEtaLabel(
  entry: Pick<ServerQueueEntry, 'status' | 'eta_seconds' | 'blocking_reason'>
): string {
  if (entry.status !== 'pending') return 'Not queued'
  if (entry.eta_seconds !== null && entry.eta_seconds !== undefined) {
    return `Estimate: ${formatQueueEta(entry.eta_seconds)}`
  }
  return `Estimate unknown — waiting for ${queueBlockingLabel(entry.blocking_reason)}`
}

/** Label for how many fitting entries are expected to start first. */
export function queueAheadLabel(aheadCount: number | null | undefined): string {
  if (aheadCount === null || aheadCount === undefined || !Number.isFinite(aheadCount)) {
    return 'Requests ahead unavailable'
  }
  if (aheadCount <= 0) return 'No requests ahead'
  return aheadCount === 1 ? '1 request ahead' : `${Math.floor(aheadCount)} requests ahead`
}

export function queuePollInterval(
  active: boolean,
  failures: number,
  hidden: boolean
): number | false {
  if (!active || hidden) return false
  return Math.min(60_000, 5_000 * 2 ** Math.min(Math.max(0, failures), 4))
}
