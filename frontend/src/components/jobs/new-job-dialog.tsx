// SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
// SPDX-License-Identifier: BSD-2-Clause

import { useEffect, useId, useRef, useState, type FormEvent } from 'react'
import { useNavigate } from '@tanstack/react-router'
import {
  AlertTriangle,
  Bookmark,
  Cpu,
  ExternalLink,
  HardDrive,
  Info,
  MemoryStick,
  Play,
  Terminal,
  Zap,
} from 'lucide-react'
import { ApiError } from '../../lib/api'
import {
  JOB_RUNTIME_UNIT_OPTIONS,
  MIN_JOB_RUNTIME_SECONDS,
  convertJobRuntime,
  createJobIdempotencyKey,
  formatJobCredits,
  isJobFormField,
  jobErrorMessage,
  jobErrorField,
  jobChainMaximumCost,
  jobRequestSignature,
  jobTemplateRequestFromSubmit,
  jobRuntimeDisplay,
  jobRuntimeSeconds,
  localInputValueFromIso,
  nowLocalInputValue,
  parseJobArgs,
  parseSweepParameters,
  scheduledForError,
  scheduledForFromLocalInput,
  sweepRequestSignature,
  validateRetryPolicy,
  validateSweepParameters,
  parseDeclaredOutputs,
  validateDeclaredOutputs,
  eligibleJobInputVolumes,
  validateInputVolumes,
  validateJobArgv,
  type JobRuntimeUnit,
} from '../../lib/batch-job'
import { cn, formatBytes, formatDate, formatDuration, parseMemoryString } from '../../lib/utils'
import { isBatchJobPlan } from '../../lib/plan-availability'
import { usePlans } from '../../hooks/use-plans'
import { useWorkloadSecrets } from '../../hooks/use-workload-secrets'
import {
  useEligibleJobRevisions,
  useCreateJob,
  useCreateJobTemplate,
  useCreateSweep,
} from '../../hooks/use-jobs'
import { useVolumes } from '../../hooks/use-volumes'
import { PERMISSIONS, useAuthStore } from '../../stores/auth-store'
import { useToastStore } from '../../stores/toast-store'
import type {
  CreateJobRequest,
  CreateJobSweepRequest,
  EligibleJobRevision,
  JobCapabilities,
  JobFormField,
  RetryPolicy,
} from '../../types/batch-job'
import type { Plan } from '../../types/api'
import type { Volume } from '../../hooks/use-volumes'
import { Button } from '../ui/button'
import { Combobox, type ComboboxOption } from '../ui/combobox'
import { Input } from '../ui/input'
import { Label } from '../ui/label'
import { Textarea } from '../ui/textarea'
import {
  Dialog,
  DialogClose,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '../ui/dialog'

interface JobFormState {
  mode: 'single' | 'sweep'
  name: string
  revisionId: string
  planId: string
  volumeId: string
  executable: string
  argsText: string
  sweepText: string
  retryAttempts: string
  retryBaseSeconds: string
  retryCapSeconds: string
  outputsText: string
  inputVolumes: { volume_id: string; mount_path: string }[]
  runtimeValue: string
  runtimeUnit: JobRuntimeUnit
  scheduledEnabled: boolean
  scheduledFor: string
  secretId: string
}

const RUNTIME_UNIT_FACTOR: Record<JobRuntimeUnit, number> = {
  seconds: 1,
  minutes: 60,
  hours: 3600,
}

function emptyForm(capabilities: JobCapabilities): JobFormState {
  const runtime = jobRuntimeDisplay(capabilities.limits.default_runtime_seconds)
  return {
    mode: 'single',
    name: '',
    revisionId: '',
    planId: '',
    volumeId: '',
    executable: '',
    argsText: '',
    sweepText: '',
    retryAttempts: '1',
    retryBaseSeconds: '',
    retryCapSeconds: '',
    outputsText: '',
    inputVolumes: [],
    runtimeValue: runtime.value,
    runtimeUnit: runtime.unit,
    scheduledEnabled: false,
    scheduledFor: '',
    secretId: '',
  }
}

function formFromInitialValues(initial: CreateJobRequest): JobFormState {
  const runtime = jobRuntimeDisplay(initial.max_runtime_seconds)
  const argv = initial.argv ?? []
  const scheduledIso = scheduledForFromLocalInput(
    localInputValueFromIso(initial.scheduled_for ?? null)
  )
  const scheduledInFuture = scheduledIso !== null && new Date(scheduledIso).getTime() > Date.now()
  return {
    mode: 'single',
    name: initial.name ?? '',
    revisionId: initial.revision_id ?? '',
    planId: initial.plan_id ?? '',
    volumeId: initial.volume_id ?? '',
    executable: argv[0] ?? '',
    argsText: argv.slice(1).join('\n'),
    sweepText: '',
    retryAttempts: String(initial.retry_policy?.max_attempts ?? 1),
    retryBaseSeconds:
      initial.retry_policy?.backoff_base_seconds === null ||
      initial.retry_policy?.backoff_base_seconds === undefined
        ? ''
        : String(initial.retry_policy.backoff_base_seconds),
    retryCapSeconds:
      initial.retry_policy?.backoff_cap_seconds === null ||
      initial.retry_policy?.backoff_cap_seconds === undefined
        ? ''
        : String(initial.retry_policy.backoff_cap_seconds),
    outputsText: (initial.outputs ?? []).join('\n'),
    inputVolumes: (initial.input_volumes ?? []).map((input) => ({ ...input })),
    runtimeValue: runtime.value,
    runtimeUnit: runtime.unit,
    scheduledEnabled: scheduledInFuture,
    scheduledFor: scheduledInFuture ? localInputValueFromIso(initial.scheduled_for ?? null) : '',
    secretId: initial.secret_id ?? '',
  }
}

function FieldMessage({ id, message }: { id: string; message?: string }) {
  if (!message) return null
  return (
    <p id={id} role="alert" className="text-xs text-destructive">
      {message}
    </p>
  )
}

function isJobPlan(plan: Plan) {
  return plan.is_active && isBatchJobPlan(plan)
}

function planLabel(plan: Plan) {
  const cost = plan.cost_per_hour > 0 ? ` · ${formatJobCredits(plan.cost_per_hour)} NUKE/h` : ''
  const gpu = plan.gpu_limit > 0 ? ` · ${plan.gpu_limit} GPU` : ''
  return `${plan.name} · ${plan.cpu_limit} vCPU · ${formatBytes(
    parseMemoryString(plan.memory_limit)
  )} RAM · ${formatBytes(parseMemoryString(plan.disk_limit))} disk${gpu}${cost}`
}

function eligibleVolumes(volumes: Volume[], ownerId: string | undefined) {
  return volumes.filter(
    (volume) =>
      volume.visibility === 'private' && volume.owner_id === ownerId && volume.status === 'active'
  )
}

function revisionLabel(revision: EligibleJobRevision) {
  return revision.display_label || `${revision.environment_name} (${revision.revision_id})`
}

export function NewJobDialog({
  open,
  onOpenChange,
  capabilities,
  initialValues = null,
  submissionSource = 'job',
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
  capabilities: JobCapabilities
  initialValues?: CreateJobRequest | null
  /** Where the prefill came from; templates are timeless, so no start time is carried. */
  submissionSource?: 'job' | 'template'
}) {
  const navigate = useNavigate()
  const user = useAuthStore((state) => state.user)
  const ownerId = user?.id
  const canWrite = useAuthStore((state) => state.hasPermission(PERMISSIONS.JOBS_WRITE_OWN))
  const titleId = useId()
  const descriptionId = useId()
  const contentRef = useRef<HTMLDivElement>(null)

  const revisions = useEligibleJobRevisions(capabilities.enabled && capabilities.can_submit)
  const secretsQuery = useWorkloadSecrets(
    capabilities.enabled && capabilities.secrets_enabled && capabilities.can_submit
  )
  const plansQuery = usePlans({ is_active: true, limit: 100 })
  const volumesQuery = useVolumes()
  const createJob = useCreateJob()
  const createSweep = useCreateSweep()
  const createTemplate = useCreateJobTemplate()

  const allJobPlans = (plansQuery.data?.data ?? []).filter(isJobPlan)
  const paidPlansDisabled = capabilities.billing_mode === 'zero_cost'
  const plans = allJobPlans.filter((plan) => !paidPlansDisabled || plan.cost_per_hour === 0)
  const disabledPaidPlans = allJobPlans.length - plans.length
  const volumes = eligibleVolumes(volumesQuery.data ?? [], ownerId)
  const inputCandidates = eligibleJobInputVolumes(volumesQuery.data ?? [], ownerId)
  const inputVolumeOptions: ComboboxOption[] = inputCandidates.map((volume) => ({
    value: volume.id,
    label: `${volume.display_name} · ${formatBytes(volume.size_bytes)}${
      volume.owner_id === ownerId ? '' : ' · shared'
    }`,
    testId: `job-input-volume-option-${volume.id}`,
  }))
  const revisionsAvailable = (revisions.data?.items ?? []).filter(
    (revision) => revision.supports_jobs && !revision.reason_code
  )
  const revisionOptions: ComboboxOption[] = revisionsAvailable.map((revision) => ({
    value: revision.revision_id,
    label: revisionLabel(revision),
    testId: `job-revision-${revision.revision_id}`,
  }))
  const planOptions: ComboboxOption[] = allJobPlans.map((plan) => {
    const disabled = paidPlansDisabled && plan.cost_per_hour > 0
    return {
      value: plan.id,
      label: planLabel(plan),
      testId: `job-plan-${plan.id}`,
      disabled,
      hint: disabled ? 'Paid plan — paid batch jobs are disabled on this deployment' : undefined,
    }
  })
  const volumeOptions: ComboboxOption[] = volumes.map((volume) => ({
    value: volume.id,
    label: `${volume.display_name} · ${formatBytes(volume.size_bytes)}`,
    testId: `job-volume-${volume.id}`,
  }))
  const savedPlanId =
    typeof user?.preferences?.default_plan === 'string' ? user.preferences.default_plan : ''
  const savedEnvironmentId =
    typeof user?.preferences?.default_environment === 'string'
      ? user.preferences.default_environment
      : ''
  const savedRevisions = revisionsAvailable.filter(
    (revision) => revision.environment_id === savedEnvironmentId
  )
  const defaultRevisionId =
    savedRevisions.length === 1
      ? savedRevisions[0].revision_id
      : revisionsAvailable.length === 1
        ? revisionsAvailable[0].revision_id
        : ''
  const defaultPlanId = plans.some((plan) => plan.id === savedPlanId)
    ? savedPlanId
    : plans.length === 1
      ? plans[0].id
      : ''
  const [form, setForm] = useState<JobFormState>(() =>
    initialValues ? formFromInitialValues(initialValues) : emptyForm(capabilities)
  )
  const [fieldErrors, setFieldErrors] = useState<Partial<Record<JobFormField, string>>>({})
  const [formError, setFormError] = useState<string | null>(null)
  const [saveTemplateOpen, setSaveTemplateOpen] = useState(false)
  const [templateName, setTemplateName] = useState('')
  const [templateError, setTemplateError] = useState<string | null>(null)
  const keyRef = useRef<{ key: string | null; signature: string | null }>({
    key: null,
    signature: null,
  })
  const effectiveRevisionId = form.revisionId || defaultRevisionId
  const effectivePlanId = form.planId || defaultPlanId
  const selectedPlan = plans.find((plan) => plan.id === effectivePlanId)
  const selectedVolume = volumes.find((volume) => volume.id === form.volumeId)
  const selectedRevision = revisionsAvailable.find(
    (revision) => revision.revision_id === effectiveRevisionId
  )
  const selectableSecrets = (secretsQuery.data?.items ?? []).filter(
    (secret) =>
      secret.status === 'active' &&
      (!secret.environment_template_id ||
        !selectedRevision ||
        secret.environment_template_id === selectedRevision.environment_id)
  )
  const secretOptions: ComboboxOption[] = [
    { value: '', label: 'No secret', testId: 'job-secret-none' },
    ...selectableSecrets.map((secret) => ({
      value: secret.id,
      label: `${secret.name} · version ${secret.current_version}`,
      testId: `job-secret-${secret.id}`,
    })),
  ]
  const selectedSecret = selectableSecrets.find((secret) => secret.id === form.secretId)
  const runtimeSeconds = jobRuntimeSeconds(form.runtimeValue, form.runtimeUnit)
  const runtimeFactor = RUNTIME_UNIT_FACTOR[form.runtimeUnit]
  const runtimeMin = MIN_JOB_RUNTIME_SECONDS / runtimeFactor
  const runtimeMax = capabilities.limits.max_runtime_seconds / runtimeFactor
  const retryAttemptsValue = Number(form.retryAttempts)
  const chainMaximumCost =
    selectedPlan && Number.isFinite(runtimeSeconds)
      ? jobChainMaximumCost(
          selectedPlan.cost_per_hour,
          runtimeSeconds,
          capabilities.billing_mode,
          Number.isInteger(retryAttemptsValue) && retryAttemptsValue > 0 ? retryAttemptsValue : 1
        )
      : 0
  const parsedSweep = parseSweepParameters(form.sweepText)
  const submissionDisabled = !capabilities.can_submit || !canWrite
  const scheduledIso = form.scheduledEnabled ? scheduledForFromLocalInput(form.scheduledFor) : null

  useEffect(() => {
    if (!open) return
    const previous = document.activeElement
    const frame = requestAnimationFrame(() => contentRef.current?.focus())
    return () => {
      cancelAnimationFrame(frame)
      if (previous instanceof HTMLElement && previous.isConnected) previous.focus()
    }
  }, [open])

  const update = <K extends keyof JobFormState>(key: K, value: JobFormState[K]) => {
    setForm((current) => ({ ...current, [key]: value }))
    const field =
      key === 'revisionId'
        ? 'revision_id'
        : key === 'planId'
          ? 'plan_id'
          : key === 'volumeId'
            ? 'volume_id'
            : key === 'runtimeValue' || key === 'runtimeUnit'
              ? 'max_runtime_seconds'
              : key === 'executable' || key === 'argsText'
                ? 'argv'
                : key === 'sweepText'
                  ? 'parameters'
                  : key === 'retryAttempts' ||
                      key === 'retryBaseSeconds' ||
                      key === 'retryCapSeconds'
                    ? 'retry_policy'
                    : key === 'scheduledFor' || key === 'scheduledEnabled'
                      ? 'scheduled_for'
                      : key === 'outputsText'
                        ? 'outputs'
                        : key === 'secretId'
                          ? 'secret_id'
                          : key === 'inputVolumes'
                            ? 'input_volumes'
                            : key === 'name'
                              ? 'name'
                              : null
    if (!field) return
    setFieldErrors((current) => {
      if (!current[field]) return current
      const next = { ...current }
      delete next[field]
      return next
    })
  }

  const updateRuntimeUnit = (unit: JobRuntimeUnit) => {
    setForm((current) => ({
      ...current,
      runtimeUnit: unit,
      runtimeValue: convertJobRuntime(current.runtimeValue, current.runtimeUnit, unit),
    }))
    setFieldErrors((current) => {
      if (!current.max_runtime_seconds) return current
      const next = { ...current }
      delete next.max_runtime_seconds
      return next
    })
  }

  const retryPolicyFromForm = (): RetryPolicy | null => {
    const attempts = Number(form.retryAttempts)
    const base = form.retryBaseSeconds.trim() === '' ? null : Number(form.retryBaseSeconds)
    const cap = form.retryCapSeconds.trim() === '' ? null : Number(form.retryCapSeconds)
    if (attempts === 1 && base === null && cap === null) return null
    return {
      max_attempts: attempts,
      backoff_base_seconds: base,
      backoff_cap_seconds: cap,
    }
  }

  const validate = (options?: {
    forTemplate?: boolean
  }):
    | { kind: 'single'; request: CreateJobRequest }
    | { kind: 'sweep'; request: CreateJobSweepRequest }
    | null => {
    const errors: Partial<Record<JobFormField, string>> = {}
    const isSweep = form.mode === 'sweep'
    const name = form.name.trim()
    // Saving a template supplies its own name and carries no start time, so
    // neither the job name nor the scheduling picker gates the save.
    if (!name && !isSweep && !options?.forTemplate) errors.name = 'Enter a name for this job.'
    if (!selectedRevision) errors.revision_id = 'Select an approved environment revision.'
    if (!selectedPlan) {
      errors.plan_id =
        capabilities.billing_mode === 'zero_cost'
          ? 'Select an available zero-cost plan.'
          : 'Select an available plan.'
    }
    if (!selectedVolume) errors.volume_id = 'Select an owned private volume.'

    let argv: string[] = []
    let parameters: string[][] = []
    if (isSweep) {
      const parsed = parseSweepParameters(form.sweepText)
      if (parsed.error) {
        errors.parameters = parsed.error
      } else {
        parameters = parsed.parameters
        const sweepError = validateSweepParameters(parameters, capabilities.limits)
        if (sweepError) errors.parameters = sweepError
      }
    } else {
      if (!form.executable.trim()) {
        errors.argv = 'Enter the executable to run.'
      } else if (form.executable.includes('\n') || form.executable.includes('\r')) {
        errors.argv = 'The executable must be one argument.'
      }
      argv = [form.executable, ...parseJobArgs(form.argsText)]
      if (!errors.argv) {
        const argvError = validateJobArgv(argv, capabilities.limits)
        if (argvError) errors.argv = argvError
      }
    }

    const retryPolicy = retryPolicyFromForm()
    const retryError = validateRetryPolicy(retryPolicy ?? { max_attempts: 1 }, capabilities.limits)
    if (retryError) errors.retry_policy = retryError

    const outputs = parseDeclaredOutputs(form.outputsText)
    const outputsError = validateDeclaredOutputs(outputs)
    if (outputsError) errors.outputs = outputsError

    const inputVolumes = form.inputVolumes.map((input) => ({
      volume_id: input.volume_id,
      mount_path: input.mount_path.trim(),
    }))
    const inputsError = validateInputVolumes(inputVolumes, form.volumeId)
    if (inputsError) errors.input_volumes = inputsError

    if (!Number.isFinite(runtimeSeconds) || runtimeSeconds <= 0) {
      errors.max_runtime_seconds = 'Enter a positive duration.'
    } else if (runtimeSeconds < MIN_JOB_RUNTIME_SECONDS) {
      errors.max_runtime_seconds = 'Use at least 1 minute (60 seconds).'
    } else if (runtimeSeconds > capabilities.limits.max_runtime_seconds) {
      errors.max_runtime_seconds = `Use at most ${formatDuration(
        capabilities.limits.max_runtime_seconds
      )}.`
    }

    if (form.scheduledEnabled && !isSweep && !options?.forTemplate) {
      const scheduledError = scheduledForError(form.scheduledFor)
      if (scheduledError) errors.scheduled_for = scheduledError
    }

    if (capabilities.secrets_enabled && form.secretId && !selectedSecret) {
      errors.secret_id =
        'That secret is not available for the selected environment. Choose another secret or none.'
    }

    setFieldErrors(errors)
    if (Object.keys(errors).length > 0) return null
    if (isSweep) {
      return {
        kind: 'sweep',
        request: {
          name: name || null,
          revision_id: effectiveRevisionId,
          plan_id: effectivePlanId,
          volume_id: form.volumeId,
          parameters,
          max_runtime_seconds: runtimeSeconds,
          outputs,
          retry_policy: retryPolicy,
          input_volumes: inputVolumes,
        },
      }
    }
    return {
      kind: 'single',
      request: {
        name,
        revision_id: effectiveRevisionId,
        plan_id: effectivePlanId,
        volume_id: form.volumeId,
        argv,
        max_runtime_seconds: runtimeSeconds,
        scheduled_for: form.scheduledEnabled ? scheduledForFromLocalInput(form.scheduledFor) : null,
        outputs,
        secret_id: capabilities.secrets_enabled && form.secretId ? form.secretId : null,
        retry_policy: retryPolicy,
        input_volumes: inputVolumes,
      },
    }
  }

  const handleSubmit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (submissionDisabled || createJob.isPending || createSweep.isPending) return
    setFormError(null)
    const validated = validate()
    if (!validated) return

    const signature =
      validated.kind === 'sweep'
        ? sweepRequestSignature(validated.request)
        : jobRequestSignature(validated.request)
    let idempotencyKey = keyRef.current.key
    if (!idempotencyKey || keyRef.current.signature !== signature) {
      idempotencyKey = createJobIdempotencyKey()
      keyRef.current = { key: idempotencyKey, signature }
    }

    const reportError = (error: Error) => {
      if (useAuthStore.getState().user?.id !== ownerId) return
      const apiError = error instanceof ApiError ? error : null
      const code = apiError?.code
      const reportedField = apiError?.field
      const field = isJobFormField(reportedField) ? reportedField : jobErrorField(code)
      const message = code
        ? jobErrorMessage(code, error.message)
        : error.message || 'The job could not be submitted. Try again.'
      if (field) {
        setFieldErrors((current) => ({ ...current, [field]: message }))
      } else {
        setFormError(message)
      }
      if (code === 'idempotency_conflict') {
        // This request identity can no longer be reused; the draft stays editable.
        keyRef.current = { key: null, signature: null }
      }
    }

    if (validated.kind === 'sweep') {
      createSweep.mutate(
        { request: validated.request, idempotencyKey },
        {
          onSuccess: (group) => {
            if (useAuthStore.getState().user?.id !== ownerId) return
            useToastStore.getState().addToast({
              type: group.replayed ? 'info' : 'success',
              title: group.replayed ? 'Existing sweep opened' : 'Sweep submitted',
              message: `${group.name} · ${group.total} jobs`,
            })
            onOpenChange(false)
            void navigate({ to: '/jobs' })
          },
          onError: reportError,
        }
      )
      return
    }

    createJob.mutate(
      { request: validated.request, idempotencyKey },
      {
        onSuccess: (job) => {
          if (useAuthStore.getState().user?.id !== ownerId) return
          useToastStore.getState().addToast({
            type: job.replayed ? 'info' : 'success',
            title: job.replayed ? 'Existing job opened' : 'Job submitted',
            message: job.name,
          })
          onOpenChange(false)
          void navigate({ to: '/jobs/$jobId', params: { jobId: job.id } })
        },
        onError: (error) => {
          if (useAuthStore.getState().user?.id !== ownerId) return
          const apiError = error instanceof ApiError ? error : null
          const code = apiError?.code
          const reportedField = apiError?.field
          const field = isJobFormField(reportedField) ? reportedField : jobErrorField(code)
          const message = code
            ? jobErrorMessage(code, error.message)
            : error.message || 'The job could not be submitted. Try again.'
          if (field) {
            setFieldErrors((current) => ({ ...current, [field]: message }))
          } else {
            setFormError(message)
          }
          if (code === 'idempotency_conflict') {
            // This request identity can no longer be reused; the draft stays editable.
            keyRef.current = { key: null, signature: null }
          }
        },
      }
    )
  }

  const openSaveTemplate = () => {
    setTemplateName(form.name.trim())
    setTemplateError(null)
    setSaveTemplateOpen(true)
  }

  const handleSaveTemplate = () => {
    if (!canWrite || createTemplate.isPending) return
    if (form.mode !== 'single') {
      setTemplateError('Templates save one single job. Switch to Single job mode first.')
      return
    }
    const name = templateName.trim()
    if (!name) {
      setTemplateError('Enter a name for this template.')
      return
    }
    if (name.length > 120) {
      setTemplateError('Use a template name of at most 120 characters.')
      return
    }
    setTemplateError(null)
    const validated = validate({ forTemplate: true })
    if (!validated || validated.kind !== 'single') {
      if (!validated) setTemplateError('Review the highlighted fields before saving a template.')
      return
    }
    createTemplate.mutate(jobTemplateRequestFromSubmit(validated.request, name), {
      onSuccess: (template) => {
        if (useAuthStore.getState().user?.id !== ownerId) return
        useToastStore.getState().addToast({
          type: 'success',
          title: 'Template saved',
          message: template.name,
        })
        setSaveTemplateOpen(false)
      },
      onError: (error) => {
        if (useAuthStore.getState().user?.id !== ownerId) return
        const apiError = error instanceof ApiError ? error : null
        const code = apiError?.code
        const reportedField = apiError?.field
        const field = isJobFormField(reportedField) ? reportedField : jobErrorField(code)
        const message = code
          ? jobErrorMessage(code, error.message)
          : error.message || 'The template could not be saved. Try again.'
        if (field && field !== 'name') {
          setFieldErrors((current) => ({ ...current, [field]: message }))
        }
        setTemplateError(message)
      },
    })
  }

  const nameErrorId = 'job-name-error'
  const argvErrorId = 'job-argv-error'
  const runtimeErrorId = 'job-runtime-error'

  return (
    <Dialog open={open} onOpenChange={onOpenChange} size="lg">
      <DialogContent
        ref={contentRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        aria-describedby={descriptionId}
        tabIndex={-1}
        className="flex min-h-full flex-col"
        onKeyDown={(event) => {
          if (event.key !== 'Tab') return
          const contentControls = Array.from(
            contentRef.current?.querySelectorAll<HTMLElement>(
              'button:not(:disabled), a[href], input:not(:disabled), textarea:not(:disabled), select:not(:disabled), [tabindex="0"]'
            ) ?? []
          )
          // Combobox panels are portaled so they escape drawer clipping.
          // Include their open controls in the dialog's focus cycle.
          const panelControls = Array.from(
            document.querySelectorAll<HTMLElement>(
              '[data-combobox-panel] input:not(:disabled), [data-combobox-panel] button:not(:disabled)'
            )
          )
          const controls = [...contentControls, ...panelControls]
          const first = controls[0]
          const last = controls[controls.length - 1]
          if (!first || !last) {
            event.preventDefault()
            return
          }
          if (
            event.shiftKey &&
            (document.activeElement === first || document.activeElement === contentRef.current)
          ) {
            event.preventDefault()
            last.focus()
          } else if (
            !event.shiftKey &&
            (document.activeElement === last || document.activeElement === contentRef.current)
          ) {
            event.preventDefault()
            first.focus()
          }
        }}
      >
        <DialogHeader>
          <DialogTitle id={titleId} className="flex items-center gap-2">
            <Terminal className="h-4 w-4 text-primary" aria-hidden="true" />
            {submissionSource === 'template'
              ? 'New job from template'
              : initialValues
                ? 'Submit again'
                : form.mode === 'sweep'
                  ? 'New parameter sweep'
                  : 'New job'}
          </DialogTitle>
          <DialogDescription id={descriptionId}>
            {submissionSource === 'template'
              ? 'Prefilled from a saved template, which carries no start time. Review every choice — the backend rechecks each one before queueing, and the current plan, revision, and volumes are used.'
              : initialValues
                ? 'Prefilled from the previous job. Review every choice — the backend rechecks each one before queueing.'
                : 'Run one noninteractive command in an approved environment using an owned private volume. The backend rechecks every choice before queueing.'}
          </DialogDescription>
        </DialogHeader>

        <form onSubmit={handleSubmit} className="mt-5 flex flex-1 flex-col gap-5" noValidate>
          {submissionDisabled && (
            <div
              role="status"
              className="flex items-start gap-2 rounded-lg border border-amber-500/20 bg-amber-500/10 p-3 text-xs text-muted-foreground"
            >
              <AlertTriangle
                className="mt-0.5 h-4 w-4 shrink-0 text-amber-400"
                aria-hidden="true"
              />
              <span>
                {capabilities.reason_code
                  ? jobErrorMessage(capabilities.reason_code, 'Job submission is unavailable.')
                  : !canWrite
                    ? 'You do not have permission to submit jobs.'
                    : 'Job submission is currently disabled.'}{' '}
                Authorized history remains available.
              </span>
            </div>
          )}

          {formError && (
            <div
              role="alert"
              className="rounded-lg border border-destructive/20 bg-destructive/5 px-3 py-2 text-xs text-destructive"
            >
              {formError}
            </div>
          )}

          {!initialValues && (
            <div
              role="group"
              aria-label="Submission mode"
              className="flex w-fit items-center gap-0.5 rounded-lg border border-input/50 bg-input/80 p-0.5"
            >
              {(
                [
                  { value: 'single', label: 'Single job' },
                  { value: 'sweep', label: 'Parameter sweep' },
                ] as const
              ).map((option) => {
                const selected = form.mode === option.value
                return (
                  <button
                    key={option.value}
                    type="button"
                    aria-pressed={selected}
                    data-testid={`job-mode-${option.value}`}
                    onClick={() => update('mode', option.value)}
                    className={cn(
                      'rounded-md px-3 py-1.5 text-xs font-medium transition-all',
                      selected
                        ? 'bg-background text-foreground shadow-sm'
                        : 'text-muted-foreground hover:text-foreground'
                    )}
                  >
                    {option.label}
                  </button>
                )
              })}
            </div>
          )}

          <div className="space-y-1.5">
            <Label htmlFor="job-name">Job name</Label>
            <Input
              id="job-name"
              data-testid="job-name"
              value={form.name}
              maxLength={120}
              autoComplete="off"
              placeholder="Checksum run"
              aria-invalid={!!fieldErrors.name}
              aria-describedby={fieldErrors.name ? nameErrorId : undefined}
              onChange={(event) => update('name', event.target.value)}
            />
            <FieldMessage id={nameErrorId} message={fieldErrors.name} />
          </div>

          <div className="space-y-1.5">
            <Label>Environment revision</Label>
            <Combobox
              value={effectiveRevisionId}
              onChange={(value) => update('revisionId', value)}
              options={revisionOptions}
              placeholder={
                revisions.isPending ? 'Loading approved environments…' : 'Select a revision'
              }
              searchPlaceholder="Search approved revisions…"
              disabled={revisions.isPending || revisions.isError || revisionsAvailable.length === 0}
              data-testid="job-revision"
            />
            <p className="text-xs text-muted-foreground">
              Only approved revisions that support single-run jobs are listed. The selected image is
              fixed at submission.
            </p>
            {revisions.isError ? (
              <p role="status" className="text-xs text-destructive">
                Approved environments could not be loaded.{' '}
                <button
                  type="button"
                  className="underline underline-offset-2"
                  onClick={() => void revisions.refetch()}
                >
                  Retry
                </button>
              </p>
            ) : revisions.data && revisionsAvailable.length === 0 ? (
              <p role="status" className="text-xs text-amber-400">
                No approved environment revision is available for jobs. Contact an administrator.
              </p>
            ) : null}
            <FieldMessage id="job-revision-error" message={fieldErrors.revision_id} />
          </div>

          <div className="space-y-1.5">
            <Label>Resource plan</Label>
            <Combobox
              value={effectivePlanId}
              onChange={(value) => update('planId', value)}
              options={planOptions}
              placeholder={plansQuery.isPending ? 'Loading plans…' : 'Select a plan'}
              searchPlaceholder="Search CPU plans…"
              disabled={plansQuery.isPending || plansQuery.isError || allJobPlans.length === 0}
              data-testid="job-plan"
            />
            {plansQuery.isError ? (
              <p role="status" className="text-xs text-destructive">
                Resource plans could not be loaded.{' '}
                <button
                  type="button"
                  className="underline underline-offset-2"
                  onClick={() => void plansQuery.refetch()}
                >
                  Retry
                </button>
              </p>
            ) : plansQuery.data && allJobPlans.length === 0 ? (
              <p role="status" className="text-xs text-amber-400">
                No active CPU plan is enabled for batch jobs. Contact an administrator.
              </p>
            ) : plansQuery.data && plans.length === 0 ? (
              <p role="status" className="text-xs text-amber-400">
                All active CPU plans are paid, and paid batch jobs are disabled on this deployment.
              </p>
            ) : null}
            {disabledPaidPlans > 0 && (
              <p className="text-xs text-muted-foreground">
                {disabledPaidPlans} paid CPU plan{disabledPaidPlans === 1 ? '' : 's'} listed but
                disabled because paid batch jobs are off.
              </p>
            )}
            <FieldMessage id="job-plan-error" message={fieldErrors.plan_id} />
          </div>

          <div className="space-y-1.5">
            <div className="flex items-center justify-between gap-3">
              <Label>Private work volume</Label>
              <div className="flex items-center gap-3 text-xs">
                <button
                  type="button"
                  className="text-muted-foreground underline underline-offset-2 hover:text-foreground"
                  onClick={() => void volumesQuery.refetch()}
                >
                  Refresh
                </button>
                <a
                  href="/volumes"
                  target="_blank"
                  rel="noreferrer"
                  className="inline-flex items-center gap-1 text-primary underline-offset-2 hover:underline"
                >
                  Create volume
                  <ExternalLink className="h-3 w-3" aria-hidden="true" />
                </a>
              </div>
            </div>
            <Combobox
              value={form.volumeId}
              onChange={(value) => update('volumeId', value)}
              options={volumeOptions}
              placeholder={volumesQuery.isPending ? 'Loading volumes…' : 'Select a private volume'}
              searchPlaceholder="Search owned private volumes…"
              disabled={volumesQuery.isPending || volumesQuery.isError || volumes.length === 0}
              data-testid="job-volume"
            />
            <p className="text-xs text-muted-foreground">
              The volume is mounted read/write at <code className="font-mono">/work</code> for the
              exclusive duration of the job. Inputs must already be present.
            </p>
            {volumesQuery.isError ? (
              <p role="status" className="text-xs text-destructive">
                Volumes could not be loaded.{' '}
                <button
                  type="button"
                  className="underline underline-offset-2"
                  onClick={() => void volumesQuery.refetch()}
                >
                  Retry
                </button>
              </p>
            ) : volumesQuery.data && volumes.length === 0 ? (
              <p role="status" className="text-xs text-amber-400">
                No owned private volume is available.{' '}
                <a
                  href="/volumes"
                  target="_blank"
                  rel="noreferrer"
                  className="underline underline-offset-2"
                >
                  Create an active private volume
                </a>{' '}
                first.
              </p>
            ) : null}
            <FieldMessage id="job-volume-error" message={fieldErrors.volume_id} />
          </div>

          <div className="space-y-1.5">
            <div className="flex items-center justify-between gap-3">
              <Label>Input volumes (optional, read-only)</Label>
              <button
                type="button"
                data-testid="job-input-add"
                className="text-xs text-muted-foreground underline underline-offset-2 hover:text-foreground disabled:opacity-50"
                disabled={
                  form.inputVolumes.length >= capabilities.limits.max_input_volumes ||
                  inputCandidates.length === 0
                }
                onClick={() =>
                  update('inputVolumes', [
                    ...form.inputVolumes,
                    {
                      volume_id: '',
                      mount_path: `inputs/input-${form.inputVolumes.length + 1}`,
                    },
                  ])
                }
              >
                Add input volume
              </button>
            </div>
            <p className="text-xs text-muted-foreground">
              Mount up to {capabilities.limits.max_input_volumes} owned private or workspace-shared
              volumes read-only beside <code className="font-mono">/work</code> — for example at{' '}
              <code className="font-mono">/inputs/dataset</code>. Read access is enough; inputs
              cannot be written by the job, and access is rechecked when the job starts.
            </p>
            {form.inputVolumes.map((input, index) => (
              <div key={index} className="flex items-center gap-2">
                <Combobox
                  value={input.volume_id}
                  onChange={(value) =>
                    update(
                      'inputVolumes',
                      form.inputVolumes.map((row, rowIndex) =>
                        rowIndex === index ? { ...row, volume_id: value } : row
                      )
                    )
                  }
                  options={inputVolumeOptions}
                  placeholder="Select an input volume"
                  searchPlaceholder="Search input volumes…"
                  disabled={volumesQuery.isPending || volumesQuery.isError}
                  className="min-w-0 flex-1"
                  data-testid={`job-input-volume-${index}`}
                />
                <Input
                  value={input.mount_path}
                  data-testid={`job-input-path-${index}`}
                  autoComplete="off"
                  spellCheck={false}
                  placeholder="inputs/dataset"
                  className="w-40 shrink-0 font-mono"
                  aria-label={`Mount path for input ${index + 1}`}
                  aria-invalid={!!fieldErrors.input_volumes}
                  onChange={(event) =>
                    update(
                      'inputVolumes',
                      form.inputVolumes.map((row, rowIndex) =>
                        rowIndex === index ? { ...row, mount_path: event.target.value } : row
                      )
                    )
                  }
                />
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  data-testid={`job-input-remove-${index}`}
                  aria-label={`Remove input volume ${index + 1}`}
                  onClick={() =>
                    update(
                      'inputVolumes',
                      form.inputVolumes.filter((_, rowIndex) => rowIndex !== index)
                    )
                  }
                >
                  Remove
                </Button>
              </div>
            ))}
            {form.inputVolumes.length === 0 &&
              volumesQuery.data &&
              inputCandidates.length === 0 && (
                <p role="status" className="text-xs text-muted-foreground">
                  No owned private or workspace-shared volume is available to mount as an input.
                </p>
              )}
            <FieldMessage id="job-input-volumes-error" message={fieldErrors.input_volumes} />
          </div>

          {form.mode === 'single' && (
            <>
              {capabilities.secrets_enabled && (
                <div className="space-y-1.5">
                  <Label>Workload secret (optional)</Label>
                  <Combobox
                    value={form.secretId}
                    onChange={(value) => update('secretId', value)}
                    options={secretOptions}
                    placeholder={secretsQuery.isPending ? 'Loading secrets…' : 'No secret'}
                    searchPlaceholder="Search workload secrets…"
                    disabled={secretsQuery.isPending || secretsQuery.isError}
                    data-testid="job-secret"
                  />
                  <p className="text-xs text-muted-foreground">
                    The pinned version is delivered to{' '}
                    <code className="font-mono">/tmp/.nukelab-secret/secret</code> just before the
                    job starts. Its value is never shown in the job, logs, or terminal output.
                    Rotating or revoking the secret after submission fails this job before it
                    starts.
                  </p>
                  {secretsQuery.isError ? (
                    <p role="status" className="text-xs text-destructive">
                      Workload secrets could not be loaded.{' '}
                      <button
                        type="button"
                        className="underline underline-offset-2"
                        onClick={() => void secretsQuery.refetch()}
                      >
                        Retry
                      </button>
                    </p>
                  ) : secretsQuery.data && selectableSecrets.length === 0 ? (
                    <p role="status" className="text-xs text-muted-foreground">
                      No active secret is available for this environment. Create one in the Workload
                      secrets panel on the Jobs page.
                    </p>
                  ) : null}
                  <FieldMessage id="job-secret-error" message={fieldErrors.secret_id} />
                </div>
              )}

              <div className="space-y-1.5">
                <Label htmlFor="job-executable">Executable</Label>
                <Input
                  id="job-executable"
                  data-testid="job-executable"
                  value={form.executable}
                  autoComplete="off"
                  spellCheck={false}
                  placeholder="python"
                  className="font-mono"
                  aria-invalid={!!fieldErrors.argv}
                  aria-describedby={fieldErrors.argv ? argvErrorId : undefined}
                  onChange={(event) => update('executable', event.target.value)}
                />
                <p className="text-xs text-muted-foreground">
                  One executable name or path. It is passed to the runtime literally; no shell is
                  involved.
                </p>
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="job-executable">Executable</Label>
                <Input
                  id="job-executable"
                  data-testid="job-executable"
                  value={form.executable}
                  autoComplete="off"
                  spellCheck={false}
                  placeholder="python"
                  className="font-mono"
                  aria-invalid={!!fieldErrors.argv}
                  aria-describedby={fieldErrors.argv ? argvErrorId : undefined}
                  onChange={(event) => update('executable', event.target.value)}
                />
                <p className="text-xs text-muted-foreground">
                  One executable name or path. It is passed to the runtime literally; no shell is
                  involved.
                </p>
              </div>

              <div className="space-y-1.5">
                <Label htmlFor="job-args">Arguments</Label>
                <Textarea
                  id="job-args"
                  data-testid="job-args"
                  value={form.argsText}
                  autoResize={false}
                  spellCheck={false}
                  rows={4}
                  placeholder={'/work/input.py\n--checksum'}
                  className="min-h-24 font-mono text-xs"
                  aria-invalid={!!fieldErrors.argv}
                  aria-describedby={fieldErrors.argv ? argvErrorId : 'job-args-help'}
                  onChange={(event) => update('argsText', event.target.value)}
                />
                <p id="job-args-help" className="text-xs text-muted-foreground">
                  One argument per line. Quoting, pipes, globs and variable expansion are not
                  parsed.
                </p>
                <FieldMessage id={argvErrorId} message={fieldErrors.argv} />
              </div>
            </>
          )}

          {form.mode === 'sweep' && (
            <div className="space-y-1.5">
              <Label htmlFor="job-sweep-parameters">Parameter sets</Label>
              <Textarea
                id="job-sweep-parameters"
                data-testid="job-sweep-parameters"
                value={form.sweepText}
                autoResize={false}
                spellCheck={false}
                rows={6}
                placeholder={
                  '["python", "/work/run.py", "--lr", "0.1"]\n["python", "/work/run.py", "--lr", "0.01"]'
                }
                className="min-h-32 font-mono text-xs"
                aria-invalid={!!fieldErrors.parameters}
                aria-describedby={fieldErrors.parameters ? 'job-sweep-error' : 'job-sweep-help'}
                onChange={(event) => update('sweepText', event.target.value)}
              />
              <p id="job-sweep-help" className="text-xs text-muted-foreground">
                One JSON array of arguments per line; each line becomes one job on the same volume,
                revision, and plan. Sweeps are submitted atomically — if one set is invalid, no jobs
                are created. At most {capabilities.limits.sweep_max_children} sets per sweep.
                {parsedSweep.parameters.length > 0 &&
                  ` ${parsedSweep.parameters.length} valid set(s) parsed.`}
              </p>
              <FieldMessage id="job-sweep-error" message={fieldErrors.parameters} />
            </div>
          )}

          <div className="space-y-1.5">
            <Label htmlFor="job-outputs">Declared outputs (optional)</Label>
            <Textarea
              id="job-outputs"
              data-testid="job-outputs"
              value={form.outputsText}
              autoResize={false}
              spellCheck={false}
              rows={3}
              placeholder={'results/out.json\nsummary.csv'}
              className="min-h-20 font-mono text-xs"
              aria-invalid={!!fieldErrors.outputs}
              aria-describedby={fieldErrors.outputs ? 'job-outputs-error' : 'job-outputs-help'}
              onChange={(event) => update('outputsText', event.target.value)}
            />
            <p id="job-outputs-help" className="text-xs text-muted-foreground">
              One file per line, as a path relative to <code className="font-mono">/work</code> (for
              example <code className="font-mono">results/out.json</code>). When the job finishes,
              NukeLab records whether each declared file exists and its size, and links it from the
              job page.
            </p>
            <FieldMessage id="job-outputs-error" message={fieldErrors.outputs} />
          </div>

          <div className="space-y-1.5">
            <Label htmlFor="job-retry-attempts">Maximum attempts</Label>
            <Input
              id="job-retry-attempts"
              data-testid="job-retry-attempts"
              type="number"
              min={1}
              step={1}
              max={capabilities.limits.max_retry_attempts}
              value={form.retryAttempts}
              aria-invalid={!!fieldErrors.retry_policy}
              aria-describedby={fieldErrors.retry_policy ? 'job-retry-error' : 'job-retry-help'}
              onChange={(event) => update('retryAttempts', event.target.value)}
            />
            <p id="job-retry-help" className="text-xs text-muted-foreground">
              1 means no retry. With more attempts, a failed or timed-out attempt respawns as a new
              job after a capped backoff; cancelled, expired, and policy failures never retry. Each
              attempt is billed separately.
            </p>
            {Number(form.retryAttempts) > 1 && (
              <div className="grid grid-cols-2 gap-2">
                <div className="space-y-1.5">
                  <Label htmlFor="job-retry-base">Initial backoff (seconds)</Label>
                  <Input
                    id="job-retry-base"
                    data-testid="job-retry-base"
                    type="number"
                    min={0}
                    step={1}
                    max={capabilities.limits.retry_max_backoff_seconds}
                    value={form.retryBaseSeconds}
                    placeholder={String(capabilities.limits.retry_default_backoff_seconds)}
                    onChange={(event) => update('retryBaseSeconds', event.target.value)}
                  />
                </div>
                <div className="space-y-1.5">
                  <Label htmlFor="job-retry-cap">Maximum backoff (seconds)</Label>
                  <Input
                    id="job-retry-cap"
                    data-testid="job-retry-cap"
                    type="number"
                    min={0}
                    step={1}
                    max={capabilities.limits.retry_max_backoff_seconds}
                    value={form.retryCapSeconds}
                    placeholder={String(capabilities.limits.retry_max_backoff_seconds)}
                    onChange={(event) => update('retryCapSeconds', event.target.value)}
                  />
                </div>
              </div>
            )}
            <FieldMessage id="job-retry-error" message={fieldErrors.retry_policy} />
          </div>

          <div className="space-y-1.5">
            <Label htmlFor="job-runtime">Maximum runtime</Label>
            <div className="flex gap-2">
              <Input
                id="job-runtime"
                data-testid="job-runtime"
                type="number"
                min={runtimeMin}
                step="any"
                max={runtimeMax}
                value={form.runtimeValue}
                className="flex-1"
                aria-invalid={!!fieldErrors.max_runtime_seconds}
                aria-describedby={
                  fieldErrors.max_runtime_seconds ? runtimeErrorId : 'job-runtime-help'
                }
                onChange={(event) => update('runtimeValue', event.target.value)}
              />
              <div
                role="group"
                aria-label="Runtime unit"
                className="flex h-9 shrink-0 overflow-hidden rounded-lg border border-input bg-input/80"
              >
                {JOB_RUNTIME_UNIT_OPTIONS.map((option) => {
                  const selected = form.runtimeUnit === option.value
                  return (
                    <button
                      key={option.value}
                      type="button"
                      aria-pressed={selected}
                      aria-label={option.label}
                      data-testid={`job-runtime-unit-${option.value}`}
                      onClick={() => updateRuntimeUnit(option.value)}
                      className={cn(
                        'w-9 text-xs font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring/50',
                        selected
                          ? 'bg-primary text-primary-foreground'
                          : 'text-muted-foreground hover:bg-accent'
                      )}
                    >
                      {option.shortLabel}
                    </button>
                  )
                })}
              </div>
            </div>
            <p id="job-runtime-help" className="text-xs text-muted-foreground">
              Default {formatDuration(capabilities.limits.default_runtime_seconds)}; minimum{' '}
              {formatDuration(MIN_JOB_RUNTIME_SECONDS)}; maximum{' '}
              {formatDuration(capabilities.limits.max_runtime_seconds)}. The deadline starts when
              the runtime is observed running.
            </p>
            <FieldMessage id={runtimeErrorId} message={fieldErrors.max_runtime_seconds} />
          </div>

          {form.mode === 'single' && (
            <div className="space-y-1.5">
              <div className="flex items-center gap-2">
                <input
                  id="job-schedule-toggle"
                  data-testid="job-schedule-toggle"
                  type="checkbox"
                  checked={form.scheduledEnabled}
                  onChange={(event) => update('scheduledEnabled', event.target.checked)}
                  className="h-4 w-4 rounded border-input accent-primary"
                />
                <Label htmlFor="job-schedule-toggle">Schedule for later</Label>
              </div>
              <Input
                id="job-scheduled-for"
                data-testid="job-scheduled-for"
                type="datetime-local"
                value={form.scheduledFor}
                min={nowLocalInputValue()}
                disabled={!form.scheduledEnabled}
                aria-invalid={!!fieldErrors.scheduled_for}
                aria-describedby={
                  fieldErrors.scheduled_for ? 'job-scheduled-for-error' : 'job-scheduled-for-help'
                }
                onChange={(event) => update('scheduledFor', event.target.value)}
              />
              <p id="job-scheduled-for-help" className="text-xs text-muted-foreground">
                {form.scheduledEnabled
                  ? capabilities.billing_mode === 'paid'
                    ? 'The job stays dormant until this time — no queue deadline runs and no credit hold is taken until it activates. Choices and balance are rechecked then.'
                    : 'The job stays dormant until this time — no queue deadline runs while it waits. Choices are rechecked when it activates.'
                  : 'Leave off to run as soon as capacity allows.'}
              </p>
              <FieldMessage id="job-scheduled-for-error" message={fieldErrors.scheduled_for} />
            </div>
          )}

          <div className="rounded-xl border border-border/50 bg-surface/50 p-4">
            <h3 className="flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wider text-muted-foreground">
              <Info className="h-3.5 w-3.5" aria-hidden="true" />
              Execution summary
            </h3>
            <dl className="mt-3 grid grid-cols-1 gap-3 text-xs sm:grid-cols-2">
              <div>
                <dt className="text-muted-foreground">Working directory</dt>
                <dd className="mt-0.5 font-mono text-foreground">/work</dd>
              </div>
              <div>
                <dt className="text-muted-foreground">Output volume</dt>
                <dd className="mt-0.5 break-words text-foreground">
                  {selectedVolume?.display_name ?? 'Select a volume'}
                </dd>
              </div>
              <div>
                <dt className="text-muted-foreground">Input volumes (read-only)</dt>
                <dd className="mt-0.5 break-words text-foreground">
                  {form.inputVolumes.length === 0
                    ? 'None'
                    : form.inputVolumes
                        .map((input) => {
                          const candidate = inputCandidates.find(
                            (volume) => volume.id === input.volume_id
                          )
                          return `${candidate?.display_name ?? 'Selected volume'} at /${input.mount_path.trim() || 'inputs/…'}`
                        })
                        .join(', ')}
                </dd>
              </div>
              <div>
                <dt className="text-muted-foreground">Requested plan</dt>
                <dd className="mt-0.5 break-words text-foreground">
                  {selectedPlan?.name ?? 'Select a plan'}
                </dd>
              </div>
              <div>
                <dt className="text-muted-foreground">Starts</dt>
                <dd className="mt-0.5 break-words text-foreground">
                  {scheduledIso ? formatDate(scheduledIso) : 'As soon as capacity allows'}
                </dd>
              </div>
              <div>
                <dt className="text-muted-foreground">
                  {capabilities.billing_mode === 'paid' ? 'Maximum hold' : 'Maximum cost'}
                </dt>
                <dd
                  className="mt-0.5 font-medium text-foreground"
                  data-testid={
                    capabilities.billing_mode === 'paid' ? 'job-maximum-hold' : undefined
                  }
                >
                  {capabilities.billing_mode === 'zero_cost'
                    ? 'Zero cost'
                    : selectedPlan
                      ? `${formatJobCredits(chainMaximumCost)} NUKE`
                      : 'Select a plan'}
                </dd>
                {capabilities.billing_mode === 'paid' && selectedPlan && (
                  <p
                    data-testid="job-hold-refund-note"
                    className="mt-1 text-[11px] leading-relaxed text-muted-foreground"
                  >
                    {form.scheduledEnabled
                      ? 'No hold is taken while the job waits. The maximum hold is created when the scheduled start arrives, and unused credits are refunded after the terminal result.'
                      : 'Held until the job finishes. Unused credits are refunded after the terminal result.'}
                  </p>
                )}
              </div>
            </dl>
            {selectedPlan && (
              <div className="mt-3 flex flex-wrap gap-1.5">
                <span className="inline-flex items-center gap-1 rounded-md border border-border/50 bg-surface/60 px-2 py-1 text-[11px] text-muted-foreground">
                  <Cpu className="h-3 w-3" aria-hidden="true" />
                  {selectedPlan.cpu_limit} vCPU
                </span>
                <span className="inline-flex items-center gap-1 rounded-md border border-border/50 bg-surface/60 px-2 py-1 text-[11px] text-muted-foreground">
                  <MemoryStick className="h-3 w-3" aria-hidden="true" />
                  {selectedPlan.memory_limit} RAM
                </span>
                <span className="inline-flex items-center gap-1 rounded-md border border-border/50 bg-surface/60 px-2 py-1 text-[11px] text-muted-foreground">
                  <HardDrive className="h-3 w-3" aria-hidden="true" />
                  {selectedPlan.disk_limit} disk
                </span>
                <span className="inline-flex items-center gap-1 rounded-md border border-border/50 bg-surface/60 px-2 py-1 text-[11px] text-muted-foreground">
                  <Zap className="h-3 w-3" aria-hidden="true" />
                  {selectedPlan.gpu_limit} GPU
                </span>
              </div>
            )}
            <p className="mt-3 text-[11px] leading-relaxed text-muted-foreground">
              The environment is offline. Write outputs under{' '}
              <code className="font-mono">/work</code> so they remain on the selected volume after
              the runtime is removed.
            </p>
          </div>

          {saveTemplateOpen && form.mode === 'single' && (
            <div className="space-y-2 rounded-xl border border-border/50 bg-surface/50 p-3">
              <div className="space-y-1.5">
                <Label htmlFor="job-template-name">Template name</Label>
                <Input
                  id="job-template-name"
                  data-testid="job-template-name"
                  value={templateName}
                  maxLength={120}
                  autoComplete="off"
                  placeholder="Nightly checksum"
                  aria-invalid={!!templateError}
                  onChange={(event) => {
                    setTemplateName(event.target.value)
                    setTemplateError(null)
                  }}
                />
                <p className="text-xs text-muted-foreground">
                  Saves the current choices without a start time. When you use this template later,
                  you pick the start time then, and every choice is rechecked with the current plan,
                  revision, and volumes.
                </p>
                {templateError && (
                  <p role="alert" className="text-xs text-destructive">
                    {templateError}
                  </p>
                )}
              </div>
              <div className="flex items-center gap-2">
                <Button
                  type="button"
                  size="sm"
                  data-testid="job-template-save"
                  loading={createTemplate.isPending}
                  disabled={!canWrite || createTemplate.isPending}
                  onClick={handleSaveTemplate}
                >
                  <Bookmark className="h-4 w-4" aria-hidden="true" />
                  Save template
                </Button>
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  onClick={() => {
                    setSaveTemplateOpen(false)
                    setTemplateError(null)
                  }}
                >
                  Cancel
                </Button>
              </div>
            </div>
          )}

          <DialogFooter className="mt-auto">
            {form.mode === 'single' && !saveTemplateOpen && (
              <Button
                type="button"
                variant="outline"
                data-testid="job-save-template"
                disabled={!canWrite || createTemplate.isPending}
                onClick={openSaveTemplate}
              >
                <Bookmark className="h-4 w-4" aria-hidden="true" />
                Save as template
              </Button>
            )}
            <Button type="button" variant="outline" onClick={() => onOpenChange(false)}>
              Cancel
            </Button>
            <Button
              type="submit"
              data-testid="job-submit"
              loading={createJob.isPending || createSweep.isPending}
              disabled={submissionDisabled}
            >
              <Play className="h-4 w-4" aria-hidden="true" />
              {form.mode === 'sweep' ? 'Submit sweep' : 'Submit job'}
            </Button>
          </DialogFooter>
        </form>
        <DialogClose onClick={() => onOpenChange(false)} />
      </DialogContent>
    </Dialog>
  )
}
