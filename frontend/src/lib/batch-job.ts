// SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
// SPDX-License-Identifier: BSD-2-Clause

import type {
  CreateJobRequest,
  CreateJobSweepRequest,
  CreateJobTemplateRequest,
  JobBilling,
  JobBillingMode,
  JobCapabilities,
  JobFormField,
  JobInputVolumeRequest,
  JobInputVolumeSummary,
  JobListFilter,
  JobLogState,
  JobOutcomeCode,
  JobState,
  JobTemplate,
  RetryPolicy,
} from '../types/batch-job'

export const JOB_STATES: readonly JobState[] = [
  'queued',
  'starting',
  'running',
  'cancelling',
  'recovery_required',
  'succeeded',
  'failed',
  'cancelled',
  'timed_out',
  'expired',
]

export const JOB_TERMINAL_STATES: readonly JobState[] = [
  'succeeded',
  'failed',
  'cancelled',
  'timed_out',
  'expired',
]

export const JOB_LIST_FILTERS: readonly JobListFilter[] = ['active', 'history', 'all']

export type JobRuntimeUnit = 'seconds' | 'minutes' | 'hours'

export const JOB_RUNTIME_UNIT_OPTIONS: readonly {
  value: JobRuntimeUnit
  label: string
  shortLabel: string
}[] = [
  { value: 'seconds', label: 'Seconds', shortLabel: 's' },
  { value: 'minutes', label: 'Minutes', shortLabel: 'm' },
  { value: 'hours', label: 'Hours', shortLabel: 'h' },
]

export const MIN_JOB_RUNTIME_SECONDS = 60

const JOB_RUNTIME_UNIT_SECONDS: Record<JobRuntimeUnit, number> = {
  seconds: 1,
  minutes: 60,
  hours: 3600,
}

/** Convert a display value and unit to whole seconds, rounding fractional input. */
export function jobRuntimeSeconds(value: string, unit: JobRuntimeUnit): number {
  const numeric = Number(value)
  if (!Number.isFinite(numeric) || numeric <= 0) return Number.NaN
  return Math.round(numeric * JOB_RUNTIME_UNIT_SECONDS[unit])
}

/** Pick the largest whole unit for a server-provided runtime default. */
export function jobRuntimeDisplay(seconds: number): { value: string; unit: JobRuntimeUnit } {
  if (!Number.isFinite(seconds) || seconds <= 0) {
    return { value: '', unit: 'seconds' }
  }
  if (seconds % 3600 === 0) return { value: String(seconds / 3600), unit: 'hours' }
  if (seconds % 60 === 0) return { value: String(seconds / 60), unit: 'minutes' }
  return { value: String(Math.round(seconds)), unit: 'seconds' }
}

/** Preserve the duration while changing the display unit. */
export function convertJobRuntime(value: string, from: JobRuntimeUnit, to: JobRuntimeUnit): string {
  const seconds = jobRuntimeSeconds(value, from)
  if (!Number.isFinite(seconds)) return value
  const converted = seconds / JOB_RUNTIME_UNIT_SECONDS[to]
  const rounded = Math.round(converted * 100) / 100
  return String(rounded)
}

const JOB_STATE_LABELS: Record<JobState, string> = {
  queued: 'Queued',
  starting: 'Starting',
  running: 'Running',
  cancelling: 'Cancelling',
  recovery_required: 'Needs review',
  succeeded: 'Succeeded',
  failed: 'Failed',
  cancelled: 'Cancelled',
  timed_out: 'Timed out',
  expired: 'Expired',
}

const JOB_STATE_DESCRIPTIONS: Record<JobState, string> = {
  queued: 'The job is waiting for an eligible execution slot.',
  starting: 'Capacity and the work volume are reserved while the runtime starts.',
  running: 'The job is executing in the approved environment.',
  cancelling: 'A stop was requested. Resources remain held until termination is verified.',
  recovery_required:
    'The recorded outcome could not be verified automatically. An operator must review it before the job can be finalized.',
  succeeded: 'The runtime exited successfully and its result was recorded.',
  failed: 'The job did not complete successfully.',
  cancelled: 'The job was cancelled before it produced a completed result.',
  timed_out: 'The job reached its maximum runtime and was stopped.',
  expired: 'The job waited longer than the queue limit and was never admitted.',
}

const JOB_REASON_COPY: Record<string, string> = {
  waiting_capacity: 'Waiting for available CPU and memory capacity.',
  gpu_wait: 'Waiting for an available GPU device.',
  gpu_unavailable: 'GPU support is disabled on this deployment.',
  volume_busy: 'Waiting for the selected work volume to finish another operation.',
  revision_unavailable: 'The selected environment revision is no longer available.',
  plan_changed: 'The selected resource plan changed before the job could start.',
  plan_unavailable: 'The selected resource plan is no longer available.',
  insufficient_credits: 'The account does not have enough credits for this job.',
  quota_exceeded: 'This job exceeds the current resource quota.',
  artifact_missing: 'A required environment image is unavailable.',
  permission_revoked: 'You no longer have permission for this job.',
  cohort_not_allowed: 'Batch jobs are limited to an approved pilot cohort.',
  runtime_unverifiable: 'The runtime outcome could not be verified.',
  job_deadline_exceeded: 'The job reached its maximum runtime and was stopped.',
  queue_expired: 'The job waited past the queue limit and expired before it could start.',
  request_cancelled: 'The job was cancelled before it started.',
  cancellation_requested: 'A stop was requested for this job.',
  recovery_required:
    'The outcome needs operator verification. No retry is available until it is reconciled.',
  feature_disabled: 'Batch job submission is disabled on this deployment.',
  scheduled: 'Scheduled for a future time. It activates at the chosen start time.',
  secret_unavailable: 'The workload secret for this job is unavailable.',
  billing_unavailable: 'Job credit authorization is unavailable. Submit a new job.',
  retry_cost_cap_exceeded:
    'The maximum possible cost across all retry attempts exceeds the per-job limit.',
  invalid_retry_policy: 'The retry policy is outside the allowed bounds.',
  max_attempts_exceeded: 'The retry chain has used all of its attempts.',
}

const JOB_FORM_FIELDS: readonly JobFormField[] = [
  'name',
  'revision_id',
  'plan_id',
  'volume_id',
  'argv',
  'max_runtime_seconds',
  'scheduled_for',
  'outputs',
  'secret_id',
  'retry_policy',
  'parameters',
  'input_volumes',
]

export const MAX_DECLARED_OUTPUTS = 50
export const MAX_DECLARED_OUTPUT_PATH_BYTES = 1024

export const MAX_INPUT_VOLUMES = 4
/** Mirror of the backend mount contract: inputs/<slug> -> /inputs/<slug>, read-only. */
export const INPUT_MOUNT_PATH_RE = /^inputs\/[a-z0-9][a-z0-9_-]*$/

/**
 * Mirror of the backend input-volume validation: at most four mounts, each
 * volume and mount path unique, and the /work output volume never listed.
 */
export function validateInputVolumes(
  inputs: readonly JobInputVolumeRequest[],
  outputVolumeId: string
): string | null {
  if (inputs.length > MAX_INPUT_VOLUMES) {
    return `Mount at most ${MAX_INPUT_VOLUMES} input volumes.`
  }
  const paths = new Set<string>()
  const volumes = new Set<string>()
  for (const input of inputs) {
    if (!input.volume_id) return 'Choose a volume for every input mount.'
    if (!INPUT_MOUNT_PATH_RE.test(input.mount_path)) {
      return 'Each input mount must look like inputs/<name> (lowercase letters, digits, "-" or "_").'
    }
    if (paths.has(input.mount_path)) return 'Each input mount path must be unique.'
    if (volumes.has(input.volume_id)) return 'Mount each input volume only once.'
    if (outputVolumeId && input.volume_id === outputVolumeId) {
      return 'The work volume cannot also be mounted as a read-only input.'
    }
    paths.add(input.mount_path)
    volumes.add(input.volume_id)
  }
  return null
}

/**
 * Volumes offered as job inputs: owned private volumes plus workspace-shared
 * volumes the account can read (foreign volumes in the list are workspace
 * volumes; public volumes are never offered). The backend rechecks access.
 */
export function eligibleJobInputVolumes<
  V extends { owner_id: string; visibility: string; status: string; workspace_count?: number },
>(volumes: readonly V[], ownerId: string | undefined): V[] {
  return volumes.filter((volume) => {
    if (volume.status !== 'active' || volume.visibility === 'public') return false
    if (volume.owner_id === ownerId) {
      return volume.visibility === 'private' || (volume.workspace_count ?? 0) > 0
    }
    return true
  })
}

const JOB_ERROR_COPY: Record<string, string> = {
  feature_disabled: 'Batch job submission is disabled on this deployment.',
  permission_denied: 'You no longer have permission to do that.',
  job_not_found: 'This job is unavailable or no longer exists.',
  idempotency_conflict:
    'This submission changed after a previous attempt. Review the form and submit again.',
  invalid_request: 'Review the request fields and try again.',
  argv_too_large: 'The command is too long. Reduce the number of arguments or their size.',
  runtime_too_long: 'Choose a maximum runtime within the allowed limit.',
  revision_unavailable: 'The selected environment revision is no longer available.',
  plan_unavailable: 'The selected resource plan is no longer available.',
  paid_plan_unsupported: 'Paid plans are not supported for batch jobs on this deployment.',
  insufficient_credits:
    'Not enough NUKE credits for the maximum runtime. Reduce the runtime or add credits.',
  volume_unavailable: 'The selected work volume is no longer available.',
  volume_busy: 'The selected work volume is busy with another operation.',
  job_limit_reached: 'You already have the maximum number of active or queued jobs.',
  job_not_cancellable: 'This job can no longer be cancelled.',
  recovery_required:
    'This job needs operator verification before it can be submitted again. Do not submit a duplicate until it is reconciled.',
  runtime_unverifiable: 'The runtime outcome could not be verified.',
  cohort_not_allowed:
    'Batch jobs are limited to an approved pilot cohort. Contact an administrator.',
  quota_exceeded: 'This job exceeds your current resource quota.',
  artifact_missing: 'A required environment image is unavailable.',
  permission_revoked: 'You no longer have permission for this job.',
  queue_expired: 'The job waited past the queue limit and expired before it could start.',
  request_cancelled: 'The job was cancelled before it started.',
  cancellation_requested: 'A stop was requested for this job.',
  scheduled_for_in_past: 'Choose a start time in the future.',
  job_schedule_not_found: 'This recurring job schedule is unavailable or no longer exists.',
  secret_unavailable: 'That workload secret is unavailable. Choose another secret or none.',
  invalid_retry_policy: 'The retry policy is outside the allowed bounds.',
  retry_cost_cap_exceeded:
    'The maximum possible cost across all retry attempts exceeds the per-job limit. Reduce the attempts or the maximum runtime.',
  queue_full:
    'This sweep would exceed your queued job limit. Cancel queued jobs or submit fewer parameters.',
  job_group_not_found: 'This job group is unavailable or no longer exists.',
  job_template_not_found: 'This job template is unavailable or no longer exists.',
  job_template_name_conflict: 'A template with that name already exists. Choose another name.',
}

const JOB_ERROR_FIELDS: Record<string, JobFormField> = {
  argv_too_large: 'argv',
  runtime_too_long: 'max_runtime_seconds',
  revision_unavailable: 'revision_id',
  plan_unavailable: 'plan_id',
  paid_plan_unsupported: 'plan_id',
  volume_unavailable: 'volume_id',
  volume_busy: 'volume_id',
  scheduled_for_in_past: 'scheduled_for',
  secret_unavailable: 'secret_id',
  invalid_retry_policy: 'retry_policy',
  retry_cost_cap_exceeded: 'retry_policy',
  job_template_name_conflict: 'name',
}

const JOB_LOG_LABELS: Record<JobLogState, string> = {
  pending: 'Pending',
  available: 'Available',
  truncated: 'Truncated',
  unavailable: 'Unavailable',
  expired: 'Expired',
}

const JOB_LOG_DESCRIPTIONS: Record<JobLogState, string> = {
  pending: 'Logs will appear after the runtime starts producing output.',
  available: 'The retained output tail is available.',
  truncated: 'Only the bounded tail of the output was retained.',
  unavailable: 'Logs could not be captured for this job.',
  expired: 'The log retention window has passed.',
}

const JOB_OUTCOME_LABELS: Record<JobOutcomeCode, string> = {
  succeeded: 'Succeeded',
  failed: 'Failed',
  cancelled: 'Cancelled',
  timed_out: 'Timed out',
  expired: 'Expired',
  runtime_unverifiable: 'Runtime unverifiable',
}

export function isJobState(value: unknown): value is JobState {
  return typeof value === 'string' && (JOB_STATES as readonly string[]).includes(value)
}

export function isJobListFilter(value: unknown): value is JobListFilter {
  return typeof value === 'string' && (JOB_LIST_FILTERS as readonly string[]).includes(value)
}

export function isJobFormField(value: unknown): value is JobFormField {
  return typeof value === 'string' && (JOB_FORM_FIELDS as readonly string[]).includes(value)
}

export function parseJobListSearch(search: Record<string, unknown>): {
  state?: JobListFilter
} {
  return isJobListFilter(search.state) ? { state: search.state } : {}
}

export function isJobTerminal(state: JobState): boolean {
  return JOB_TERMINAL_STATES.includes(state)
}

/**
 * Cheap active-state check for polling. Everything that is not a confirmed
 * terminal state can still change, including recovery_required after an
 * operator reconciles it.
 */
export function isJobActive(state: JobState): boolean {
  return !isJobTerminal(state)
}

export function isJobListActive(items: readonly { state: JobState }[]): boolean {
  return items.some((item) => isJobActive(item.state))
}

export function jobStateLabel(state: JobState): string {
  return JOB_STATE_LABELS[state]
}

export function jobStateDescription(state: JobState): string {
  return JOB_STATE_DESCRIPTIONS[state]
}

export function jobReasonCopy(reasonCode: string | null | undefined): string | null {
  if (!reasonCode) return null
  return JOB_REASON_COPY[reasonCode] ?? null
}

export function jobErrorMessage(code: string | null | undefined, fallback: string): string {
  if (!code) return fallback
  return JOB_ERROR_COPY[code] ?? fallback
}

export function jobErrorField(code: string | null | undefined): JobFormField | null {
  if (!code) return null
  return JOB_ERROR_FIELDS[code] ?? null
}

export function jobFieldLabel(field: JobFormField): string {
  switch (field) {
    case 'name':
      return 'Job name'
    case 'revision_id':
      return 'Environment revision'
    case 'plan_id':
      return 'Resource plan'
    case 'volume_id':
      return 'Work volume'
    case 'argv':
      return 'Command'
    case 'max_runtime_seconds':
      return 'Maximum runtime'
    case 'scheduled_for':
      return 'Start time'
    case 'outputs':
      return 'Declared outputs'
    case 'secret_id':
      return 'Workload secret'
    case 'retry_policy':
      return 'Retry policy'
    case 'parameters':
      return 'Parameter sets'
    case 'input_volumes':
      return 'Input volumes'
  }
}

export function jobLogStateLabel(state: JobLogState): string {
  return JOB_LOG_LABELS[state]
}

export function jobLogStateDescription(state: JobLogState): string {
  return JOB_LOG_DESCRIPTIONS[state]
}

export function jobOutcomeLabel(outcome: JobOutcomeCode): string {
  return JOB_OUTCOME_LABELS[outcome]
}

export function jobProofLabel(proof: string | null | undefined): string {
  if (proof === 'observed') return 'Observed by the runtime'
  if (!proof) return 'No proof recorded'
  return proof.replaceAll('_', ' ')
}

/**
 * Trust the server flag when present. Older or degraded payloads without the
 * flag still allow the actions the public lifecycle permits.
 */
export function canCancelJob(job: { state: JobState; can_cancel?: boolean | null }): boolean {
  if (typeof job.can_cancel === 'boolean') return job.can_cancel
  return job.state === 'queued' || job.state === 'starting' || job.state === 'running'
}

/**
 * A job can be submitted again unless its outcome still needs operator
 * verification. Cloning a recovery-required job could duplicate a run whose
 * runtime state is unproven, so it stays blocked with an explanation.
 */
export function canCloneJob(job: { state: JobState }): boolean {
  return job.state !== 'recovery_required'
}

export function jobCloneBlockReason(job: { state: JobState }): string | null {
  return job.state === 'recovery_required'
    ? 'Submit again is blocked until an operator verifies this job. Do not submit a duplicate.'
    : null
}

/** Prefill values for the new-job dialog derived from a job detail payload. */
export function jobInitialValuesFromDetail(job: {
  name: string
  environment: { revision_id: string }
  plan: { id: string }
  volume: { id: string } | null
  argv: readonly string[]
  limits: { max_runtime_seconds: number }
  declared_outputs?: readonly string[]
  secret?: { id: string } | null
  retry_policy?: RetryPolicy | null
  input_volumes?: readonly (JobInputVolumeRequest | JobInputVolumeSummary)[]
}): CreateJobRequest {
  return {
    name: job.name,
    revision_id: job.environment.revision_id,
    plan_id: job.plan.id,
    volume_id: job.volume?.id ?? '',
    argv: [...job.argv],
    max_runtime_seconds: job.limits.max_runtime_seconds,
    outputs: [...(job.declared_outputs ?? [])],
    ...(job.secret ? { secret_id: job.secret.id } : {}),
    retry_policy: job.retry_policy ? { ...job.retry_policy } : undefined,
    ...((job.input_volumes ?? []).length > 0
      ? {
          input_volumes: (job.input_volumes ?? []).map((input) => ({
            volume_id: input.volume_id,
            mount_path: input.mount_path,
          })),
        }
      : {}),
  }
}

/**
 * Prefill values for the new-job dialog derived from a saved template.
 * Templates carry no start time, so the result never sets ``scheduled_for``;
 * the user picks scheduling per submission in the dialog.
 */
export function jobInitialValuesFromTemplate(template: JobTemplate): CreateJobRequest {
  return {
    name: template.name,
    revision_id: template.revision_id ?? '',
    plan_id: template.plan_id ?? '',
    volume_id: template.volume_id ?? '',
    argv: [...template.argv],
    max_runtime_seconds: template.max_runtime_seconds,
    outputs: [...template.outputs],
    ...(template.secret_id ? { secret_id: template.secret_id } : {}),
    retry_policy: template.retry_policy ? { ...template.retry_policy } : undefined,
    input_volumes: template.input_volumes.map((input) => ({ ...input })),
  }
}

/**
 * Build a template-save request from a validated single-job submit request.
 * The start time is dropped on purpose: templates are timeless.
 */
export function jobTemplateRequestFromSubmit(
  request: CreateJobRequest,
  templateName: string
): CreateJobTemplateRequest {
  return {
    name: templateName.trim(),
    revision_id: request.revision_id,
    plan_id: request.plan_id,
    volume_id: request.volume_id,
    argv: [...request.argv],
    max_runtime_seconds: request.max_runtime_seconds,
    outputs: [...(request.outputs ?? [])],
    secret_id: request.secret_id ?? null,
    retry_policy: request.retry_policy ? { ...request.retry_policy } : null,
    input_volumes: (request.input_volumes ?? []).map((input) => ({ ...input })),
  }
}

export function jobPollInterval(
  active: boolean,
  failures: number,
  hidden: boolean
): number | false {
  if (!active || hidden) return false
  return Math.min(60_000, 5_000 * 2 ** Math.min(Math.max(0, failures), 4))
}

/** Parse the argument textarea literally: one argument per line, no shell parsing. */
export function parseJobArgs(text: string): string[] {
  return text.split(/\r\n|\n|\r/).filter((line) => line.trim().length > 0)
}

/** Parse declared output paths: one volume-relative path per line, trimmed. */
export function parseDeclaredOutputs(text: string): string[] {
  return text
    .split(/\r\n|\n|\r/)
    .map((line) => line.trim())
    .filter((line) => line.length > 0)
}

/**
 * Mirror of the backend declared-output contract: at most 50 relative POSIX
 * file paths under /work, each at most 1024 UTF-8 bytes, with no empty,
 * '.' or '..' components, backslashes, drive prefixes or control characters.
 */
export function validateDeclaredOutputs(outputs: readonly string[]): string | null {
  if (outputs.length > MAX_DECLARED_OUTPUTS) {
    return `Declare at most ${MAX_DECLARED_OUTPUTS} outputs.`
  }
  for (const output of outputs) {
    if (!output || output !== output.trim()) {
      return 'Each declared output must be a non-empty relative path.'
    }
    if (output.includes('\\') || output.includes('\0') || /^[A-Za-z]:/.test(output)) {
      return 'Declared outputs must use relative paths with forward slashes.'
    }
    if (output.startsWith('/') || output.endsWith('/')) {
      return 'Declare files relative to /work, without a leading or trailing slash.'
    }
    if (utf8ByteLength(output) > MAX_DECLARED_OUTPUT_PATH_BYTES) {
      return 'A declared output path is too long.'
    }
    // Control characters other than the separators already split away.
    if ([...output].some((char) => char.codePointAt(0)! < 32 || char.codePointAt(0) === 127)) {
      return 'Declared output paths must not contain control characters.'
    }
    if (output.split('/').some((part) => part === '' || part === '.' || part === '..')) {
      return 'Declared outputs must not contain empty, "." or ".." path parts.'
    }
  }
  return null
}

/** Folder (volume-relative) containing a declared output path; '' for root files. */
export function declaredOutputFolder(path: string): string {
  const slash = path.lastIndexOf('/')
  return slash >= 0 ? path.slice(0, slash) : ''
}

/** File name component of a declared output path. */
export function declaredOutputFileName(path: string): string {
  const slash = path.lastIndexOf('/')
  return slash >= 0 ? path.slice(slash + 1) : path
}

export function utf8ByteLength(value: string): number {
  return new TextEncoder().encode(value).length
}

export function argvByteLength(argv: readonly string[]): number {
  return argv.reduce((total, value) => total + utf8ByteLength(value) + 1, 0)
}

export function validateJobArgv(
  argv: readonly string[],
  limits: Pick<JobCapabilities['limits'], 'max_argv_items' | 'max_input_bytes'>
): string | null {
  if (argv.length === 0) return 'Enter one executable or argument per line.'
  if (argv.some((value) => value.includes('\0'))) {
    return 'Arguments cannot contain NUL characters.'
  }
  if (argv.length > limits.max_argv_items) {
    return `Use at most ${limits.max_argv_items} arguments.`
  }
  if (argvByteLength(argv) > limits.max_input_bytes) {
    return 'The command exceeds the allowed input size.'
  }
  return null
}

export function createJobIdempotencyKey(): string {
  const randomUUID = globalThis.crypto?.randomUUID
  if (typeof randomUUID === 'function') return randomUUID.call(globalThis.crypto)
  return `job-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 14)}`
}

/** Contract: 1..128 visible ASCII characters. */
export function isValidJobIdempotencyKey(key: string | null | undefined): key is string {
  return typeof key === 'string' && /^[\x21-\x7e]{1,128}$/.test(key)
}

export function jobRequestSignature(request: CreateJobRequest): string {
  return JSON.stringify({
    name: request.name,
    revision_id: request.revision_id,
    plan_id: request.plan_id,
    volume_id: request.volume_id,
    argv: request.argv,
    max_runtime_seconds: request.max_runtime_seconds,
    scheduled_for: request.scheduled_for ?? null,
    outputs: request.outputs ?? [],
    secret_id: request.secret_id ?? null,
    retry_policy: request.retry_policy ?? null,
    input_volumes: request.input_volumes ?? [],
  })
}

export function sweepRequestSignature(request: CreateJobSweepRequest): string {
  return JSON.stringify({
    sweep: true,
    name: request.name ?? null,
    revision_id: request.revision_id,
    plan_id: request.plan_id,
    volume_id: request.volume_id,
    parameters: request.parameters,
    max_runtime_seconds: request.max_runtime_seconds ?? null,
    outputs: request.outputs ?? [],
    retry_policy: request.retry_policy ?? null,
    input_volumes: request.input_volumes ?? [],
  })
}

/**
 * Validate retry inputs against the server-reported caps. Returns an error
 * message or null; the backend re-enforces every bound authoritatively.
 */
export function validateRetryPolicy(
  policy: RetryPolicy,
  limits: Pick<JobCapabilities['limits'], 'max_retry_attempts' | 'retry_max_backoff_seconds'>
): string | null {
  if (
    !Number.isInteger(policy.max_attempts) ||
    policy.max_attempts < 1 ||
    policy.max_attempts > limits.max_retry_attempts
  ) {
    return `Use between 1 and ${limits.max_retry_attempts} total attempts.`
  }
  for (const value of [policy.backoff_base_seconds, policy.backoff_cap_seconds]) {
    if (value === null || value === undefined) continue
    if (!Number.isInteger(value) || value < 0 || value > limits.retry_max_backoff_seconds) {
      return `Backoff delays must be between 0 and ${limits.retry_max_backoff_seconds} seconds.`
    }
  }
  const base = policy.backoff_base_seconds ?? null
  const cap = policy.backoff_cap_seconds ?? null
  if (base !== null && cap !== null && cap < base) {
    return 'The backoff cap must be at least the initial delay.'
  }
  return null
}

/** Worst-case hold across a whole retry chain for one member job. */
export function jobChainMaximumCost(
  costPerHour: number,
  runtimeSeconds: number,
  billingMode: JobBillingMode,
  maxAttempts: number
): number {
  return jobMaximumCost(costPerHour, runtimeSeconds, billingMode) * Math.max(1, maxAttempts)
}

/**
 * Parse sweep parameter sets: one JSON array of strings per line, e.g.
 * ``["python", "/work/run.py", "--lr", "0.1"]``. No shell parsing occurs.
 */
export function parseSweepParameters(text: string): {
  parameters: string[][]
  error: string | null
} {
  const parameters: string[][] = []
  const lines = text.split(/\r\n|\n|\r/)
  for (let index = 0; index < lines.length; index += 1) {
    const line = lines[index].trim()
    if (!line) continue
    let parsed: unknown
    try {
      parsed = JSON.parse(line)
    } catch {
      return {
        parameters: [],
        error: `Line ${index + 1} is not a JSON array of arguments.`,
      }
    }
    if (
      !Array.isArray(parsed) ||
      parsed.length === 0 ||
      parsed.some((value) => typeof value !== 'string')
    ) {
      return {
        parameters: [],
        error: `Line ${index + 1} must be a non-empty JSON array of strings.`,
      }
    }
    parameters.push(parsed as string[])
  }
  if (parameters.length === 0) {
    return { parameters: [], error: 'Enter at least one parameter set, one per line.' }
  }
  return { parameters, error: null }
}

/** Mirror of the server sweep bounds for client-side feedback. */
export function validateSweepParameters(
  parameters: readonly (readonly string[])[],
  limits: Pick<
    JobCapabilities['limits'],
    'max_argv_items' | 'max_input_bytes' | 'sweep_max_children'
  >
): string | null {
  if (parameters.length === 0) return 'Enter at least one parameter set, one per line.'
  if (parameters.length > limits.sweep_max_children) {
    return `Submit at most ${limits.sweep_max_children} parameter sets in one sweep.`
  }
  for (let index = 0; index < parameters.length; index += 1) {
    const error = validateJobArgv(parameters[index], limits)
    if (error) return `Parameter set ${index + 1}: ${error}`
  }
  return null
}

/** Format a Date as a local ``datetime-local`` input value (minute precision). */
export function toLocalInputValue(date: Date): string {
  const pad = (value: number) => String(value).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(
    date.getHours()
  )}:${pad(date.getMinutes())}`
}

/** Current local time as a ``datetime-local`` value, for use as an input minimum. */
export function nowLocalInputValue(now: Date = new Date()): string {
  return toLocalInputValue(now)
}

/** Convert a ``datetime-local`` value (browser-local) to the UTC ISO instant the API stores. */
export function scheduledForFromLocalInput(value: string): string | null {
  if (!value) return null
  const parsed = new Date(value)
  return Number.isNaN(parsed.getTime()) ? null : parsed.toISOString()
}

/** Convert a server timestamp (naive UTC or offset ISO) to a local ``datetime-local`` value. */
export function localInputValueFromIso(iso: string | null | undefined): string {
  if (!iso) return ''
  const hasOffset = /(?:Z|[+-]\d{2}:?\d{2})$/i.test(iso)
  const parsed = new Date(hasOffset ? iso : `${iso}Z`)
  return Number.isNaN(parsed.getTime()) ? '' : toLocalInputValue(parsed)
}

/** Validate a scheduled start: empty is immediate; a set value must be a future instant. */
export function scheduledForError(value: string, now: Date = new Date()): string | null {
  if (!value) return 'Choose a start time, or turn scheduling off to run now.'
  const parsed = new Date(value)
  if (Number.isNaN(parsed.getTime())) return 'Choose a valid start time.'
  if (parsed.getTime() <= now.getTime()) return 'Choose a start time in the future.'
  return null
}

/**
 * Maximum hold for a paid job: the rate times the maximum runtime, rounded up to
 * whole NUKE credits with a one-credit minimum for any started paid job.
 */
export function jobMaximumCost(
  costPerHour: number,
  runtimeSeconds: number,
  billingMode: JobBillingMode
): number {
  if (billingMode === 'zero_cost') return 0
  const rate = Math.max(0, costPerHour)
  const seconds = Math.max(0, runtimeSeconds)
  if (!Number.isFinite(rate) || !Number.isFinite(seconds) || rate === 0 || seconds === 0) {
    return 0
  }
  return Math.max(1, Math.ceil((rate * seconds) / 3600))
}

/** NUKE credits are whole units in owner-facing billing copy. */
export function formatJobCredits(value: number): string {
  return Math.max(0, value).toLocaleString(undefined, { maximumFractionDigits: 0 })
}

/** Refund returned after settlement: the authorized hold minus the captured charge. */
export function jobBillingRefund(
  billing: Pick<JobBilling, 'authorized' | 'charged' | 'unpaid'>
): number {
  return Math.max(0, billing.authorized - billing.charged - billing.unpaid)
}

/** Owner-facing paid billing summary derived only from the server's billing snapshot. */
export function jobPaidBillingSummary(billing: JobBilling): string {
  switch (billing.state) {
    case 'held':
      return `${formatJobCredits(billing.authorized)} NUKE held`
    case 'settled': {
      const refunded = jobBillingRefund(billing)
      const unpaid = Math.max(0, billing.unpaid)
      if (unpaid > 0) {
        return `${formatJobCredits(billing.charged)} NUKE charged, ${formatJobCredits(
          unpaid
        )} NUKE unpaid`
      }
      return `${formatJobCredits(billing.charged)} NUKE charged, ${formatJobCredits(
        refunded
      )} NUKE refunded`
    }
    case 'released':
      return '0 NUKE charged; hold released'
    case 'none':
    default:
      return '0 NUKE charged'
  }
}

export function disabledJobCapabilities(reasonCode = 'feature_disabled'): JobCapabilities {
  return {
    enabled: false,
    can_submit: false,
    billing_mode: 'zero_cost',
    secrets_enabled: false,
    storage_limits_enforced: false,
    storage_enforcement_required: false,
    reason_code: reasonCode,
    limits: {
      max_active_jobs: 1,
      max_queued_jobs: 3,
      default_runtime_seconds: 1800,
      max_runtime_seconds: 7200,
      queue_ttl_seconds: 86400,
      max_argv_items: 64,
      max_input_bytes: 16384,
      log_tail_bytes: 262144,
      log_retention_seconds: 604800,
      max_retry_attempts: 5,
      retry_default_backoff_seconds: 60,
      retry_max_backoff_seconds: 3600,
      retry_max_total_credits_per_root: 100000,
      sweep_max_children: 20,
      max_input_volumes: MAX_INPUT_VOLUMES,
    },
  }
}
