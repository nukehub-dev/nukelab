// SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
// SPDX-License-Identifier: BSD-2-Clause

import { useEffect, useRef, useState } from 'react'
import { createFileRoute } from '@tanstack/react-router'
import { AlertTriangle, Ban, Info, Plus, RefreshCw, Terminal } from 'lucide-react'
import { ResourcePageLayout } from '../components/layout/resource-page-layout'
import { Button } from '../components/ui/button'
import {
  JobsCapabilityLoadingState,
  JobsCards,
  JobsDisabledState,
  JobsEmptyState,
  JobsErrorState,
  JobsLoadingState,
  JobsLoadMore,
  JobsTable,
} from '../components/jobs/job-list'
import { NewJobDialog } from '../components/jobs/new-job-dialog'
import { JobGroupsPanel } from '../components/jobs/job-groups-panel'
import { JobTemplatesPanel } from '../components/jobs/job-templates-panel'
import { JobSchedulesPanel } from '../components/jobs/job-schedules-panel'
import { WorkloadSecretsPanel } from '../components/jobs/workload-secrets-panel'
import {
  canCloneJob,
  jobCloneBlockReason,
  jobInitialValuesFromDetail,
  jobInitialValuesFromTemplate,
  parseJobListSearch,
  jobErrorMessage,
  JOB_LIST_FILTERS,
} from '../lib/batch-job'
import { api } from '../lib/api'
import { useBulkCancelJobs, useJobCapabilities, useJobs } from '../hooks/use-jobs'
import { PERMISSIONS, useAuthStore } from '../stores/auth-store'
import { usePageGuard } from '../hooks/use-page-guard'
import { useConfirmDialog } from '../components/ui/confirm-dialog'
import { useToastStore } from '../stores/toast-store'
import { cn } from '../lib/utils'
import type {
  CreateJobRequest,
  JobDetail,
  JobListFilter,
  JobSummary,
  JobTemplate,
} from '../types/batch-job'

export const Route = createFileRoute('/jobs/')({
  component: JobsPage,
  validateSearch: parseJobListSearch,
})

const filterLabels: Record<JobListFilter, string> = {
  active: 'Active',
  history: 'History',
  all: 'All',
}

function JobsPage() {
  const allowed = usePageGuard({ permission: PERMISSIONS.JOBS_READ_OWN })
  const search = Route.useSearch()
  const navigate = Route.useNavigate()
  const filter = search.state ?? 'all'
  const [newJobOpen, setNewJobOpen] = useState(false)
  const [newJobSession, setNewJobSession] = useState(0)
  const [cloneInitialValues, setCloneInitialValues] = useState<CreateJobRequest | null>(null)
  const [dialogSource, setDialogSource] = useState<'job' | 'template'>('job')
  const [selectedJobIds, setSelectedJobIds] = useState<string[]>([])
  const bulkCancel = useBulkCancelJobs()
  const { confirm, dialog } = useConfirmDialog()
  const ownerId = useAuthStore((state) => state.user?.id)
  const previousOwner = useRef(ownerId)
  const openNewJob = () => {
    setCloneInitialValues(null)
    setDialogSource('job')
    setNewJobSession((session) => session + 1)
    setNewJobOpen(true)
  }

  const openTemplate = (template: JobTemplate) => {
    setCloneInitialValues(jobInitialValuesFromTemplate(template))
    setDialogSource('template')
    setNewJobSession((session) => session + 1)
    setNewJobOpen(true)
  }

  const openClone = async (item: JobSummary) => {
    const blockReason = jobCloneBlockReason(item)
    if (!canCloneJob(item) || blockReason) {
      useToastStore.getState().addToast({
        type: 'warning',
        title: 'Submit again is blocked',
        message: blockReason ?? 'This job cannot be submitted again.',
      })
      return
    }
    try {
      const detail = await api.get<JobDetail>(`/jobs/${item.id}`)
      if (useAuthStore.getState().user?.id !== ownerId) return
      setCloneInitialValues(jobInitialValuesFromDetail(detail))
      setDialogSource('job')
      setNewJobSession((session) => session + 1)
      setNewJobOpen(true)
    } catch {
      if (useAuthStore.getState().user?.id !== ownerId) return
      useToastStore.getState().addToast({
        type: 'error',
        title: 'Could not load job',
        message: 'The job details could not be loaded for resubmission.',
      })
    }
  }

  const toggleSelection = (item: JobSummary, selected: boolean) => {
    if (!item.can_cancel) return
    setSelectedJobIds((current) => {
      const next = new Set(current)
      if (selected) next.add(item.id)
      else next.delete(item.id)
      return [...next]
    })
  }

  const requestBulkCancel = async () => {
    const cancellable = selectedJobIds.filter((id) =>
      items.find((item) => item.id === id && item.can_cancel)
    )
    if (cancellable.length === 0 || bulkCancel.isPending) return
    const confirmed = await confirm({
      title: `Cancel ${cancellable.length} job${cancellable.length === 1 ? '' : 's'}?`,
      description:
        'Queued jobs are cancelled immediately. Starting or running jobs record a stop request and keep resources until termination is verified.',
      confirmLabel: 'Cancel jobs',
      cancelLabel: 'Keep jobs',
      variant: 'warning',
    })
    if (!confirmed) return
    if (useAuthStore.getState().user?.id !== ownerId) return
    bulkCancel.mutate(cancellable, {
      onSuccess: (result) => {
        if (useAuthStore.getState().user?.id !== ownerId) return
        setSelectedJobIds([])
        useToastStore.getState().addToast({
          type: result.failure_count > 0 ? 'warning' : 'success',
          title:
            result.failure_count > 0
              ? `${result.success_count} cancelled, ${result.failure_count} failed`
              : `${result.success_count} job${result.success_count === 1 ? '' : 's'} cancelled`,
          message:
            result.failed
              .map((f) => f.error)
              .filter(Boolean)
              .join('; ') || 'Selected jobs were updated.',
        })
      },
      onError: () => {
        if (useAuthStore.getState().user?.id !== ownerId) return
        useToastStore.getState().addToast({
          type: 'error',
          title: 'Bulk cancel failed',
          message: 'No selection was changed. Refresh and try again.',
        })
      },
    })
  }

  useEffect(() => {
    if (previousOwner.current === ownerId) return
    previousOwner.current = ownerId
    // Close and discard a draft when the authorized account changes.
    setNewJobOpen(false)
    setCloneInitialValues(null)
    setDialogSource('job')
    setSelectedJobIds([])
    setNewJobSession((session) => session + 1)
  }, [ownerId])

  const canWrite = useAuthStore((state) => state.hasPermission(PERMISSIONS.JOBS_WRITE_OWN))
  const capabilities = useJobCapabilities()
  const jobsEnabled = capabilities.data?.enabled === true
  const canSubmit = jobsEnabled && capabilities.data?.can_submit === true && canWrite
  const jobs = useJobs(filter, jobsEnabled)

  const items = (() => {
    const seen = new Set<string>()
    const result = []
    for (const page of jobs.data?.pages ?? []) {
      for (const item of page.items) {
        if (seen.has(item.id)) continue
        seen.add(item.id)
        result.push(item)
      }
    }
    return result
  })()

  if (!allowed) return null

  const retryCapabilities = () => void capabilities.refetch()

  return (
    <ResourcePageLayout
      title="Jobs"
      subtitle="Run one noninteractive command in an approved environment and review its result."
      icon={Terminal}
    >
      {capabilities.isPending && <JobsCapabilityLoadingState />}

      {capabilities.isError && (
        <JobsErrorState error={capabilities.error} retry={retryCapabilities} />
      )}

      {capabilities.data && !capabilities.data.enabled && (
        <JobsDisabledState reasonCode={capabilities.data.reason_code} />
      )}

      {jobsEnabled && capabilities.data && (
        <div className="space-y-4">
          <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
            <div
              role="group"
              aria-label="Job status filter"
              className="flex w-fit items-center gap-0.5 rounded-lg border border-input/50 bg-input/80 p-0.5"
            >
              {JOB_LIST_FILTERS.map((value) => (
                <button
                  key={value}
                  type="button"
                  aria-pressed={filter === value}
                  onClick={() => void navigate({ search: { state: value } })}
                  className={cn(
                    'rounded-md px-3 py-1.5 text-xs font-medium transition-all',
                    filter === value
                      ? 'bg-background text-foreground shadow-sm'
                      : 'text-muted-foreground hover:text-foreground'
                  )}
                >
                  {filterLabels[value]}
                </button>
              ))}
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <Button
                variant="outline"
                size="sm"
                aria-label="Refresh jobs"
                disabled={jobs.isFetching}
                onClick={() => void jobs.refetch()}
              >
                <RefreshCw
                  className={cn('h-3.5 w-3.5', jobs.isFetching && 'animate-spin')}
                  aria-hidden="true"
                />
                Refresh
              </Button>
              <Button data-testid="new-job" disabled={!canSubmit} onClick={openNewJob}>
                <Plus className="h-4 w-4" aria-hidden="true" />
                New job
              </Button>
            </div>
          </div>

          {!canSubmit && (
            <div
              role="status"
              className="flex items-start gap-2 rounded-xl border border-amber-500/20 bg-amber-500/10 p-3 text-xs text-muted-foreground"
            >
              <AlertTriangle
                className="mt-0.5 h-4 w-4 shrink-0 text-amber-400"
                aria-hidden="true"
              />
              <span>
                {!canWrite
                  ? 'You can review existing jobs but do not have permission to submit new ones.'
                  : jobErrorMessage(
                      capabilities.data.reason_code,
                      'New job submission is currently disabled. Authorized job history remains available.'
                    )}
              </span>
            </div>
          )}

          <div className="flex items-start gap-2 rounded-xl border border-primary/15 bg-primary/5 p-3 text-xs text-muted-foreground">
            <Info className="mt-0.5 h-3.5 w-3.5 shrink-0 text-primary" aria-hidden="true" />
            <p>
              Jobs run offline with one owned private volume mounted at{' '}
              <code className="font-mono">/work</code>. Active jobs refresh automatically; queued
              time is not billed.
            </p>
          </div>

          {jobs.isError && (
            <JobsErrorState error={jobs.error} retry={() => void jobs.refetch()} compact />
          )}

          {jobs.isPending && <JobsLoadingState />}

          {jobs.data && items.length === 0 && (
            <JobsEmptyState
              filter={filter}
              canSubmit={canSubmit}
              onNewJob={openNewJob}
              onShowAll={() => void navigate({ search: { state: 'all' } })}
            />
          )}

          {selectedJobIds.filter((id) => items.find((i) => i.id === id && i.can_cancel)).length >
            0 && (
            <div
              role="status"
              data-testid="jobs-bulk-cancel-bar"
              className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-primary/30 bg-primary/5 p-3"
            >
              <span className="text-sm font-medium">
                {
                  selectedJobIds.filter((id) => items.find((i) => i.id === id && i.can_cancel))
                    .length
                }{' '}
                cancellable job(s) selected
              </span>
              <div className="flex items-center gap-2">
                <Button
                  type="button"
                  variant="destructive"
                  size="sm"
                  data-testid="jobs-bulk-cancel"
                  loading={bulkCancel.isPending}
                  disabled={!canWrite || bulkCancel.isPending}
                  onClick={() => void requestBulkCancel()}
                >
                  <Ban className="h-3.5 w-3.5" aria-hidden="true" />
                  Cancel selected
                </Button>
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  onClick={() => setSelectedJobIds([])}
                >
                  Clear
                </Button>
              </div>
            </div>
          )}

          {items.length > 0 && (
            <>
              <JobsTable
                items={items}
                selectedIds={selectedJobIds}
                onToggleSelection={canWrite ? toggleSelection : undefined}
                onClone={canSubmit ? openClone : undefined}
                canClone={canSubmit}
              />
              <JobsCards
                items={items}
                selectedIds={selectedJobIds}
                onToggleSelection={canWrite ? toggleSelection : undefined}
                onClone={canSubmit ? openClone : undefined}
                canClone={canSubmit}
              />
              <JobsLoadMore
                hasNextPage={jobs.hasNextPage}
                loading={jobs.isFetchingNextPage}
                onLoadMore={() => void jobs.fetchNextPage()}
              />
            </>
          )}

          <WorkloadSecretsPanel capabilities={capabilities.data} canWrite={canWrite} />
          <JobGroupsPanel enabled={jobsEnabled} canWrite={canWrite} />

          <JobTemplatesPanel
            enabled={jobsEnabled}
            canSubmit={canSubmit}
            canWrite={canWrite}
            onUse={openTemplate}
          />

          <JobSchedulesPanel capabilities={capabilities.data} canSubmit={canSubmit} />

          <NewJobDialog
            key={`${ownerId ?? 'signed-out'}:${newJobSession}`}
            open={newJobOpen}
            onOpenChange={setNewJobOpen}
            capabilities={capabilities.data}
            initialValues={cloneInitialValues}
            submissionSource={dialogSource}
          />
          {dialog}
        </div>
      )}
    </ResourcePageLayout>
  )
}
