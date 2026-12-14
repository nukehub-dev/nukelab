// SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
// SPDX-License-Identifier: BSD-2-Clause

export type QueueStatus = 'pending' | 'scheduled' | 'starting' | 'started' | 'failed' | 'cancelled'

/**
 * Why a pending request cannot start in the current simulated dispatch wave.
 * `unknown` means the estimate inputs were unavailable, not a guessed blocker.
 */
export type QueueBlockingReason = 'none' | 'capacity' | 'gpu' | 'volume_busy' | 'unknown'

export interface QueueRequestSummary {
  name: string
  plan_id: string
  environment_id: string
  resources: { cpu: number; memory_mib: number; disk_mib: number; gpu_count: number }
}

export interface QueuedServerAcceptance {
  queued: true
  queue_id: string
  queue_position: number | null
  message: string
  request: QueueRequestSummary
}

export interface ServerQueueEntry {
  id: string
  request: QueueRequestSummary
  status: QueueStatus
  position: number | null
  /** Bounded estimate in seconds, or null when it cannot be computed. */
  eta_seconds: number | null
  blocking_reason: QueueBlockingReason
  /** Fitting entries ahead expected to start before this one, when pending. */
  ahead_count: number | null
  reason_code: string | null
  message: string
  requested_at: string | null
  expires_at: string | null
  started_at: string | null
  server_id: string | null
  can_cancel: boolean
}

export interface ServerQueuePage {
  items: ServerQueueEntry[]
  total: number
  page: number
  page_size: number
}
