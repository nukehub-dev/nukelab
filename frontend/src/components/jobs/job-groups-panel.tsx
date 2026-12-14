// SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
// SPDX-License-Identifier: BSD-2-Clause

import { useState } from 'react'
import { Link } from '@tanstack/react-router'
import { Ban, ChevronDown, ChevronRight, Layers } from 'lucide-react'
import { useCancelJobGroup, useJobGroups } from '../../hooks/use-jobs'
import { formatDate } from '../../lib/utils'
import { useAuthStore } from '../../stores/auth-store'
import { useToastStore } from '../../stores/toast-store'
import type { JobGroup } from '../../types/batch-job'
import { Button } from '../ui/button'
import { useConfirmDialog } from '../ui/confirm-dialog'
import { JobStatusPill } from './job-status-pill'

function groupCounts(group: JobGroup): string {
  const parts = [`${group.total} job${group.total === 1 ? '' : 's'}`]
  if (group.active > 0) parts.push(`${group.active} active`)
  if (group.succeeded > 0) parts.push(`${group.succeeded} succeeded`)
  if (group.failed > 0) parts.push(`${group.failed} failed`)
  if (group.cancelled > 0) parts.push(`${group.cancelled} cancelled`)
  if (group.timed_out > 0) parts.push(`${group.timed_out} timed out`)
  if (group.expired > 0) parts.push(`${group.expired} expired`)
  if (group.recovery_required > 0) {
    parts.push(`${group.recovery_required} needs review`)
  }
  return parts.join(' · ')
}

function JobGroupRow({ group, canWrite }: { group: JobGroup; canWrite: boolean }) {
  const [expanded, setExpanded] = useState(false)
  const cancelGroup = useCancelJobGroup()
  const { confirm, dialog } = useConfirmDialog()
  const ownerId = useAuthStore((state) => state.user?.id)

  const requestCancel = async () => {
    const confirmed = await confirm({
      title: 'Cancel this sweep?',
      description: `"${group.name}" queued members will be cancelled and running members will receive a stop request. Members already finished keep their results.`,
      confirmLabel: 'Cancel sweep',
      cancelLabel: 'Keep sweep',
      variant: 'warning',
    })
    if (!confirmed) return
    if (useAuthStore.getState().user?.id !== ownerId) return
    cancelGroup.mutate(group.id, {
      onSuccess: (result) => {
        if (useAuthStore.getState().user?.id !== ownerId) return
        useToastStore.getState().addToast({
          type: result.failure_count > 0 ? 'warning' : 'success',
          title:
            result.failure_count > 0
              ? `${result.success_count} updated, ${result.failure_count} failed`
              : 'Sweep cancellation applied',
          message: group.name,
        })
      },
      onError: (error) => {
        if (useAuthStore.getState().user?.id !== ownerId) return
        useToastStore.getState().addToast({
          type: 'error',
          title: 'Could not cancel sweep',
          message: error.message || 'The sweep was not changed. Refresh and try again.',
        })
      },
    })
  }

  return (
    <div className="rounded-lg border border-border/50 bg-surface/50 px-3 py-2.5">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
        <button
          type="button"
          aria-expanded={expanded}
          aria-label={`${expanded ? 'Collapse' : 'Expand'} ${group.name} members`}
          onClick={() => setExpanded((current) => !current)}
          className="inline-flex items-center gap-1 text-sm font-medium text-foreground underline-offset-4 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/50"
        >
          {expanded ? (
            <ChevronDown className="h-4 w-4" aria-hidden="true" />
          ) : (
            <ChevronRight className="h-4 w-4" aria-hidden="true" />
          )}
          <span className="break-all">{group.name}</span>
        </button>
        <span className="text-xs text-muted-foreground">{group.status.replaceAll('_', ' ')}</span>
        <span className="text-xs text-muted-foreground">{groupCounts(group)}</span>
        <span className="text-xs text-muted-foreground">{formatDate(group.created_at)}</span>
        {canWrite && group.status === 'active' && (
          <Button
            type="button"
            variant="outline"
            size="sm"
            loading={cancelGroup.isPending}
            disabled={cancelGroup.isPending}
            onClick={() => void requestCancel()}
            className="ml-auto border-destructive/30 text-destructive hover:bg-destructive/10 hover:text-destructive"
          >
            <Ban className="h-3.5 w-3.5" aria-hidden="true" />
            Cancel sweep
          </Button>
        )}
      </div>
      {expanded && (
        <ul className="mt-2 space-y-1" aria-label={`${group.name} members`}>
          {group.children.map((child) => (
            <li key={child.id} className="flex flex-wrap items-center gap-x-3 gap-y-1">
              <Link
                to="/jobs/$jobId"
                params={{ jobId: child.id }}
                className="break-all text-xs font-medium text-primary underline-offset-4 hover:underline"
              >
                {child.name}
              </Link>
              <JobStatusPill state={child.state} size="sm" />
              {(child.attempt_number ?? 1) > 1 && (
                <span className="text-[11px] text-muted-foreground">
                  Attempt {child.attempt_number}
                </span>
              )}
            </li>
          ))}
        </ul>
      )}
      {dialog}
    </div>
  )
}

export function JobGroupsPanel({ enabled, canWrite }: { enabled: boolean; canWrite: boolean }) {
  const groups = useJobGroups(enabled)
  const items = groups.data?.items ?? []
  return (
    <section aria-label="Parameter sweeps" className="bubble p-5">
      <h2 className="flex items-center gap-2 text-base font-semibold">
        <Layers className="h-4 w-4 text-primary" aria-hidden="true" />
        Parameter sweeps
      </h2>
      <p className="mt-1 text-xs text-muted-foreground">
        Atomic groups of jobs submitted together on one volume. Members run one at a time on the
        shared volume; cancelling a sweep cancels queued members and stop-requests running ones.
      </p>
      {groups.isPending && enabled ? (
        <p role="status" className="mt-3 text-xs text-muted-foreground">
          Loading sweeps…
        </p>
      ) : groups.isError ? (
        <div role="alert" className="mt-3">
          <p className="text-xs text-destructive">
            Sweeps could not be loaded. Job history above is unaffected.
          </p>
          <Button
            variant="outline"
            size="sm"
            className="mt-2"
            onClick={() => void groups.refetch()}
          >
            Retry
          </Button>
        </div>
      ) : items.length === 0 ? (
        <p className="mt-3 text-xs text-muted-foreground">
          No sweeps yet. Choose “Parameter sweep” in the New job dialog to submit a group.
        </p>
      ) : (
        <div className="mt-3 space-y-2">
          {items.map((group) => (
            <JobGroupRow key={group.id} group={group} canWrite={canWrite} />
          ))}
        </div>
      )}
    </section>
  )
}
