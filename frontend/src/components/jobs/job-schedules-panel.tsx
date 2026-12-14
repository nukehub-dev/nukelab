// SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
// SPDX-License-Identifier: BSD-2-Clause

import { useState, type FormEvent } from 'react'
import { CalendarClock, ChevronDown, ChevronRight, Plus, Trash2 } from 'lucide-react'
import { ApiError } from '../../lib/api'
import {
  MIN_JOB_RUNTIME_SECONDS,
  formatJobCredits,
  jobErrorMessage,
  parseJobArgs,
  validateJobArgv,
} from '../../lib/batch-job'
import { isBatchJobPlan } from '../../lib/plan-availability'
import { humanizeSchedule, parseCron } from '../../lib/cron-utils'
import { cn, formatBytes, formatDate, formatDuration, parseMemoryString } from '../../lib/utils'
import {
  useEligibleJobRevisions,
  useJobScheduleRuns,
  useJobSchedules,
  useCreateJobSchedule,
  useDeleteJobSchedule,
} from '../../hooks/use-jobs'
import { usePlans } from '../../hooks/use-plans'
import { useVolumes } from '../../hooks/use-volumes'
import { PERMISSIONS, useAuthStore } from '../../stores/auth-store'
import { useToastStore } from '../../stores/toast-store'
import type { JobCapabilities, JobSchedule } from '../../types/batch-job'
import type { Plan } from '../../types/api'
import { Button } from '../ui/button'
import { Combobox, type ComboboxOption } from '../ui/combobox'
import { Input } from '../ui/input'
import { Label } from '../ui/label'
import { Textarea } from '../ui/textarea'
import { useConfirmDialog } from '../ui/confirm-dialog'
import { CronBuilder } from '../cron-builder'

function browserZone(): string {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC'
  } catch {
    return 'UTC'
  }
}

function isJobPlan(plan: Plan) {
  return plan.is_active && isBatchJobPlan(plan)
}

function planLabel(plan: Plan) {
  const cost = plan.cost_per_hour > 0 ? ` · ${formatJobCredits(plan.cost_per_hour)} NUKE/h` : ''
  return `${plan.name} · ${plan.cpu_limit} vCPU · ${formatBytes(
    parseMemoryString(plan.memory_limit)
  )} RAM · ${formatBytes(parseMemoryString(plan.disk_limit))} disk${cost}`
}

function JobScheduleRow({ schedule, canWrite }: { schedule: JobSchedule; canWrite: boolean }) {
  const [expanded, setExpanded] = useState(false)
  const runs = useJobScheduleRuns(schedule.id, expanded)
  const deleteSchedule = useDeleteJobSchedule()
  const { confirm, dialog } = useConfirmDialog()
  const parsed = parseCron(schedule.cron_expression)
  const humanCron = humanizeSchedule(parsed.minute, parsed.hour, parsed.days)

  const requestDelete = async () => {
    const confirmed = await confirm({
      title: 'Delete recurring schedule?',
      description: `"${schedule.name}" will no longer submit jobs. Already-created jobs are unaffected.`,
      confirmLabel: 'Delete schedule',
      cancelLabel: 'Keep schedule',
      variant: 'danger',
    })
    if (!confirmed) return
    deleteSchedule.mutate(schedule.id, {
      onSuccess: () =>
        useToastStore.getState().addToast({
          type: 'success',
          title: 'Schedule deleted',
          message: schedule.name,
        }),
      onError: (error) =>
        useToastStore.getState().addToast({
          type: 'error',
          title: 'Could not delete schedule',
          message: error.message || 'The schedule was not deleted.',
        }),
    })
  }

  return (
    <div className="rounded-xl border border-border/50 bg-surface/50 p-3">
      <div className="flex items-start gap-3">
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-sm font-medium">{schedule.name}</span>
            <span
              className={cn(
                'rounded-full px-2 py-0.5 text-xs font-medium',
                schedule.is_active
                  ? 'bg-emerald-500/10 text-emerald-400'
                  : 'bg-muted text-muted-foreground'
              )}
            >
              {schedule.is_active ? 'Active' : 'Inactive'}
            </span>
            {schedule.missed_count > 0 && (
              <span className="rounded-full bg-amber-500/10 px-2 py-0.5 text-xs font-medium text-amber-400">
                {schedule.missed_count} missed
              </span>
            )}
          </div>
          <p className="mt-0.5 text-xs text-muted-foreground">
            {humanCron} · {schedule.timezone || 'UTC'} ·{' '}
            <span className="font-mono">{schedule.cron_expression}</span>
          </p>
          <p className="mt-0.5 text-xs text-muted-foreground/80">
            Next: {schedule.next_run_at ? formatDate(schedule.next_run_at) : '—'} ·{' '}
            {schedule.run_count} run{schedule.run_count === 1 ? '' : 's'}
            {schedule.last_run_at ? ` · last ${formatDate(schedule.last_run_at)}` : ''}
          </p>
          {schedule.last_error && (
            <p role="status" className="mt-0.5 text-xs text-red-400">
              Last outcome failed: {schedule.last_error}
            </p>
          )}
        </div>
        <div className="flex shrink-0 items-center gap-1">
          <Button
            type="button"
            variant="ghost"
            size="sm"
            aria-expanded={expanded}
            onClick={() => setExpanded((value) => !value)}
          >
            {expanded ? (
              <ChevronDown className="h-3.5 w-3.5" />
            ) : (
              <ChevronRight className="h-3.5 w-3.5" />
            )}
            History
          </Button>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            aria-label={`Delete ${schedule.name}`}
            disabled={!canWrite || deleteSchedule.isPending}
            onClick={() => void requestDelete()}
          >
            <Trash2 className="h-3.5 w-3.5" />
          </Button>
        </div>
      </div>
      {expanded && (
        <div className="mt-3 border-t border-border/40 pt-2">
          {runs.isPending && <p className="text-xs text-muted-foreground">Loading run history…</p>}
          {runs.isError && <p className="text-xs text-red-400">Run history could not be loaded.</p>}
          {runs.data && runs.data.items.length === 0 && (
            <p className="text-xs text-muted-foreground">No runs recorded yet.</p>
          )}
          {runs.data && runs.data.items.length > 0 && (
            <ul className="space-y-1">
              {runs.data.items.map((run) => (
                <li key={run.id} className="flex flex-wrap items-center gap-2 text-xs">
                  <span
                    className={cn(
                      'font-medium capitalize',
                      run.outcome === 'fired' && 'text-emerald-400',
                      run.outcome === 'skipped' && 'text-amber-400',
                      run.outcome === 'failed' && 'text-red-400'
                    )}
                  >
                    {run.outcome}
                  </span>
                  {(run.reason_code || run.detail) && (
                    <span className="text-muted-foreground">{run.detail || run.reason_code}</span>
                  )}
                  {run.missed_count > 0 && (
                    <span className="text-amber-400">{run.missed_count} missed</span>
                  )}
                  <span className="text-muted-foreground/70">
                    {run.occurrence_at ? formatDate(run.occurrence_at) : ''}
                  </span>
                </li>
              ))}
            </ul>
          )}
        </div>
      )}
      {dialog}
    </div>
  )
}

export function JobSchedulesPanel({
  capabilities,
  canSubmit,
}: {
  capabilities: JobCapabilities
  canSubmit: boolean
}) {
  const user = useAuthStore((state) => state.user)
  const ownerId = user?.id
  const canWrite = useAuthStore((state) => state.hasPermission(PERMISSIONS.JOBS_WRITE_OWN))
  const schedules = useJobSchedules(capabilities.enabled)
  const createSchedule = useCreateJobSchedule()
  const revisions = useEligibleJobRevisions(capabilities.enabled && canSubmit)
  const plansQuery = usePlans({ is_active: true, limit: 100 })
  const volumesQuery = useVolumes()
  const [showForm, setShowForm] = useState(false)
  const [formError, setFormError] = useState<string | null>(null)
  const [form, setForm] = useState({
    name: '',
    cron_expression: '0 3 * * *',
    timezone: browserZone(),
    revisionId: '',
    planId: '',
    volumeId: '',
    executable: '',
    argsText: '',
    runtimeSeconds: String(capabilities.limits.default_runtime_seconds),
  })

  const paidPlansDisabled = capabilities.billing_mode === 'zero_cost'
  const allJobPlans = (plansQuery.data?.data ?? []).filter(isJobPlan)
  const planOptions: ComboboxOption[] = allJobPlans.map((plan) => {
    const disabled = paidPlansDisabled && plan.cost_per_hour > 0
    return {
      value: plan.id,
      label: planLabel(plan),
      testId: `job-schedule-plan-${plan.id}`,
      disabled,
      hint: disabled ? 'Paid plan — paid batch jobs are disabled on this deployment' : undefined,
    }
  })
  const revisionOptions: ComboboxOption[] = (revisions.data?.items ?? [])
    .filter((revision) => revision.supports_jobs && !revision.reason_code)
    .map((revision) => ({
      value: revision.revision_id,
      label: revision.display_label || revision.environment_name,
      testId: `job-schedule-revision-${revision.revision_id}`,
    }))
  const volumeOptions: ComboboxOption[] = (volumesQuery.data ?? [])
    .filter(
      (volume) =>
        volume.visibility === 'private' && volume.owner_id === ownerId && volume.status === 'active'
    )
    .map((volume) => ({
      value: volume.id,
      label: `${volume.display_name} · ${formatBytes(volume.size_bytes)}`,
      testId: `job-schedule-volume-${volume.id}`,
    }))

  const update = <K extends keyof typeof form>(key: K, value: (typeof form)[K]) =>
    setForm((current) => ({ ...current, [key]: value }))

  const handleSubmit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (!canSubmit || createSchedule.isPending) return
    setFormError(null)
    const argv = [form.executable.trim(), ...parseJobArgs(form.argsText)].filter(Boolean)
    if (!form.name.trim()) return setFormError('Enter a name for this schedule.')
    if (!form.revisionId || !form.planId || !form.volumeId)
      return setFormError('Select a revision, a plan, and a private volume.')
    if (!form.executable.trim()) return setFormError('Enter the executable to run.')
    const argvError = validateJobArgv(argv, capabilities.limits)
    if (argvError) return setFormError(argvError)
    const runtimeSeconds = Number(form.runtimeSeconds)
    if (!Number.isFinite(runtimeSeconds) || runtimeSeconds < MIN_JOB_RUNTIME_SECONDS) {
      return setFormError(
        `Use a maximum runtime of at least ${formatDuration(MIN_JOB_RUNTIME_SECONDS)}.`
      )
    }
    if (runtimeSeconds > capabilities.limits.max_runtime_seconds) {
      return setFormError(
        `Use a maximum runtime of at most ${formatDuration(capabilities.limits.max_runtime_seconds)}.`
      )
    }
    createSchedule.mutate(
      {
        name: form.name.trim(),
        cron_expression: form.cron_expression,
        timezone: form.timezone.trim() || 'UTC',
        is_active: true,
        revision_id: form.revisionId,
        plan_id: form.planId,
        volume_id: form.volumeId,
        argv,
        max_runtime_seconds: Math.round(runtimeSeconds),
      },
      {
        onSuccess: () => {
          useToastStore.getState().addToast({
            type: 'success',
            title: 'Recurring schedule created',
            message: form.name.trim(),
          })
          setShowForm(false)
        },
        onError: (error) => {
          const code = error instanceof ApiError ? error.code : null
          setFormError(
            code
              ? jobErrorMessage(code, error.message)
              : error.message || 'Could not create the schedule.'
          )
        },
      }
    )
  }

  const items = schedules.data?.items ?? []

  return (
    <section
      aria-label="Recurring job schedules"
      className="rounded-xl border border-border/50 bg-surface/50 p-4"
    >
      <div className="flex items-center justify-between gap-3">
        <h2 className="flex items-center gap-2 text-sm font-semibold">
          <CalendarClock className="h-4 w-4 text-primary" aria-hidden="true" />
          Recurring job schedules
          <span className="text-xs font-normal text-muted-foreground">
            {items.length} configured
          </span>
        </h2>
        {!showForm && (
          <Button
            type="button"
            size="sm"
            variant="outline"
            data-testid="job-schedule-new"
            disabled={!canSubmit}
            onClick={() => setShowForm(true)}
          >
            <Plus className="h-3.5 w-3.5" aria-hidden="true" />
            New schedule
          </Button>
        )}
      </div>
      <p className="mt-1 text-xs text-muted-foreground">
        Each firing submits the frozen job through the normal checks; a firing that cannot run (for
        example at your job limit) is recorded in the schedule history instead of firing late.
      </p>

      {showForm && (
        <form onSubmit={handleSubmit} className="mt-4 space-y-4" noValidate>
          {formError && (
            <p
              role="alert"
              className="rounded-lg border border-destructive/20 bg-destructive/5 px-3 py-2 text-xs text-destructive"
            >
              {formError}
            </p>
          )}
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div className="space-y-1.5">
              <Label htmlFor="job-schedule-name">Schedule name</Label>
              <Input
                id="job-schedule-name"
                data-testid="job-schedule-name"
                value={form.name}
                maxLength={120}
                autoComplete="off"
                placeholder="Nightly checksum"
                onChange={(event) => update('name', event.target.value)}
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="job-schedule-timezone">Timezone</Label>
              <Input
                id="job-schedule-timezone"
                data-testid="job-schedule-timezone"
                value={form.timezone}
                autoComplete="off"
                placeholder="UTC"
                onChange={(event) => update('timezone', event.target.value)}
              />
            </div>
          </div>
          <div className="space-y-1.5">
            <Label>Schedule</Label>
            <CronBuilder
              value={form.cron_expression}
              onChange={(cron) => update('cron_expression', cron)}
            />
          </div>
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
            <div className="space-y-1.5">
              <Label>Environment revision</Label>
              <Combobox
                value={form.revisionId}
                onChange={(value) => update('revisionId', value)}
                options={revisionOptions}
                placeholder="Select a revision"
                disabled={revisions.isPending || revisionOptions.length === 0}
                data-testid="job-schedule-revision"
              />
            </div>
            <div className="space-y-1.5">
              <Label>Resource plan</Label>
              <Combobox
                value={form.planId}
                onChange={(value) => update('planId', value)}
                options={planOptions}
                placeholder="Select a plan"
                disabled={plansQuery.isPending || planOptions.length === 0}
                data-testid="job-schedule-plan"
              />
            </div>
            <div className="space-y-1.5">
              <Label>Private work volume</Label>
              <Combobox
                value={form.volumeId}
                onChange={(value) => update('volumeId', value)}
                options={volumeOptions}
                placeholder="Select a volume"
                disabled={volumesQuery.isPending || volumeOptions.length === 0}
                data-testid="job-schedule-volume"
              />
            </div>
          </div>
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div className="space-y-1.5">
              <Label htmlFor="job-schedule-executable">Executable</Label>
              <Input
                id="job-schedule-executable"
                data-testid="job-schedule-executable"
                value={form.executable}
                autoComplete="off"
                spellCheck={false}
                className="font-mono"
                placeholder="python"
                onChange={(event) => update('executable', event.target.value)}
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="job-schedule-runtime">Maximum runtime (seconds)</Label>
              <Input
                id="job-schedule-runtime"
                data-testid="job-schedule-runtime"
                type="number"
                min={MIN_JOB_RUNTIME_SECONDS}
                value={form.runtimeSeconds}
                onChange={(event) => update('runtimeSeconds', event.target.value)}
              />
            </div>
          </div>
          <div className="space-y-1.5">
            <Label htmlFor="job-schedule-args">Arguments</Label>
            <Textarea
              id="job-schedule-args"
              data-testid="job-schedule-args"
              value={form.argsText}
              autoResize={false}
              spellCheck={false}
              rows={3}
              className="min-h-20 font-mono text-xs"
              placeholder={'/work/input.py\n--checksum'}
              onChange={(event) => update('argsText', event.target.value)}
            />
            <p className="text-xs text-muted-foreground">
              One argument per line, passed literally.
            </p>
          </div>
          <div className="flex items-center gap-2">
            <Button
              type="submit"
              size="sm"
              data-testid="job-schedule-create"
              loading={createSchedule.isPending}
              disabled={!canSubmit}
            >
              Create schedule
            </Button>
            <Button type="button" size="sm" variant="outline" onClick={() => setShowForm(false)}>
              Cancel
            </Button>
          </div>
        </form>
      )}

      <div className="mt-4 space-y-2">
        {schedules.isPending && <p className="text-xs text-muted-foreground">Loading schedules…</p>}
        {schedules.isError && (
          <p role="status" className="text-xs text-red-400">
            Recurring schedules could not be loaded.{' '}
            <button
              type="button"
              className="underline underline-offset-2"
              onClick={() => void schedules.refetch()}
            >
              Retry
            </button>
          </p>
        )}
        {schedules.data && items.length === 0 && !showForm && (
          <p className="text-xs text-muted-foreground">
            No recurring schedules yet. A schedule submits the same frozen job on its cron cadence.
          </p>
        )}
        {items.map((schedule) => (
          <JobScheduleRow key={schedule.id} schedule={schedule} canWrite={canWrite} />
        ))}
      </div>
    </section>
  )
}
