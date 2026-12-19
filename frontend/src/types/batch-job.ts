// SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
// SPDX-License-Identifier: BSD-2-Clause

export type JobState =
  | 'queued'
  | 'starting'
  | 'running'
  | 'cancelling'
  | 'recovery_required'
  | 'succeeded'
  | 'failed'
  | 'cancelled'
  | 'timed_out'
  | 'expired'

export type JobListFilter = 'active' | 'history' | 'all'

export type JobOutcomeCode =
  'succeeded' | 'failed' | 'cancelled' | 'timed_out' | 'expired' | 'runtime_unverifiable'

export type JobLogState = 'pending' | 'available' | 'truncated' | 'unavailable' | 'expired'

export type JobBillingMode = 'zero_cost' | 'paid'

export type JobBillingState = 'none' | 'held' | 'settled' | 'released'

export interface JobLimits {
  max_active_jobs: number
  max_queued_jobs: number
  default_runtime_seconds: number
  max_runtime_seconds: number
  queue_ttl_seconds: number
  max_argv_items: number
  max_input_bytes: number
  log_tail_bytes: number
  log_retention_seconds: number
  max_retry_attempts: number
  retry_default_backoff_seconds: number
  retry_max_backoff_seconds: number
  retry_max_total_credits_per_root: number
  sweep_max_children: number
  max_input_volumes: number
}

export interface JobInputVolumeRequest {
  volume_id: string
  mount_path: string
}

export interface JobInputVolumeSummary {
  volume_id: string
  mount_path: string
  display_name: string
  visibility: string
  available: boolean
}

export interface RetryPolicy {
  /** Total attempts including the first; 1 means no retry. */
  max_attempts: number
  backoff_base_seconds?: number | null
  backoff_cap_seconds?: number | null
}

export interface JobCapabilities {
  enabled: boolean
  can_submit: boolean
  billing_mode: JobBillingMode
  secrets_enabled: boolean
  storage_limits_enforced: boolean
  storage_enforcement_required: boolean
  reason_code: string | null
  limits: JobLimits
}

export interface EligibleJobRevision {
  revision_id: string
  environment_id: string
  environment_name: string
  display_label: string
  fingerprint: string | null
  portable_fingerprint: string | null
  image_reference: string | null
  supports_jobs: boolean
  reason_code: string | null
}

export interface EligibleJobRevisionList {
  items: EligibleJobRevision[]
}

export interface JobSummary {
  id: string
  name: string
  state: JobState
  reason_code: string | null
  environment_name: string
  created_at: string
  scheduled_for: string | null
  started_at: string | null
  finished_at: string | null
  can_cancel: boolean
  attempt_number: number
  parent_id: string | null
  root_id: string | null
  group_id: string | null
  next_attempt_at: string | null
}

export interface JobAttemptSummary {
  id: string
  attempt_number: number
  parent_id: string | null
  state: JobState
  reason_code: string | null
  exit_code: number | null
  outcome_code: string | null
  created_at: string
  finished_at: string | null
  can_cancel: boolean
}

export interface JobPage {
  items: JobSummary[]
  next_cursor: string | null
}

export interface JobEnvironmentSnapshot {
  revision_id: string
  environment_id: string
  name: string
  display_label: string
  fingerprint: string | null
  image_reference: string | null
}

export interface JobPlanSnapshot {
  id: string
  name: string
  cpu: number
  memory_mib: number
  disk_mib: number
  gpu_count: number
  cost_per_hour: number
}

export interface JobVolumeLink {
  id: string
  display_name: string
  available: boolean
}

export interface JobResult {
  exit_code: number | null
  outcome_code: JobOutcomeCode
  started_at: string | null
  finished_at: string | null
  duration_seconds: number | null
  proof: string | null
}

export interface JobLogSummary {
  state: JobLogState
  truncated: boolean
  size_bytes: number
  expires_at: string | null
}

export interface JobBilling {
  mode: JobBillingMode
  charged: number
  authorized: number
  rate_per_hour: number
  state: JobBillingState
  unpaid: number
}

export interface JobOutputEvidence {
  path: string
  exists: boolean
  size_bytes: number | null
}

export interface JobSecretSummary {
  id: string
  name: string
  version: number
  state: string
}

export interface JobDetail {
  id: string
  name: string
  state: JobState
  reason_code: string | null
  reason_message: string | null
  created_at: string
  updated_at: string | null
  scheduled_for: string | null
  activated_at: string | null
  queue_expires_at: string | null
  started_at: string | null
  finished_at: string | null
  deadline_at: string | null
  can_cancel: boolean
  replayed: boolean
  environment: JobEnvironmentSnapshot
  plan: JobPlanSnapshot
  volume: JobVolumeLink | null
  input_volumes: JobInputVolumeSummary[]
  argv: string[]
  limits: { max_runtime_seconds: number }
  result: JobResult | null
  logs: JobLogSummary
  billing: JobBilling
  declared_outputs: string[]
  output_evidence: JobOutputEvidence[]
  secret: JobSecretSummary | null
  reserved_gpu?: number
  reserved_gpu_devices?: string[]
  parent_id: string | null
  root_id: string | null
  attempt_number: number
  retry_policy: RetryPolicy
  next_attempt_at: string | null
  retry_spawned_child_id: string | null
  retry_exhausted_reason: string | null
  group_id: string | null
  attempts: JobAttemptSummary[]
}

export interface JobLogs {
  state: JobLogState
  text?: string | null
  truncated: boolean
  size_bytes: number
  expires_at: string | null
  encoding?: string
}

export interface JobBulkCancelItem {
  job_id: string
  status: 'ok' | 'failed'
  error: string | null
  outcome: string | null
}

export interface JobBulkCancelResponse {
  results: JobBulkCancelItem[]
  succeeded: string[]
  failed: Array<{ job_id: string; error: string }>
  total: number
  success_count: number
  failure_count: number
}

export interface CreateJobRequest {
  name: string
  revision_id: string
  plan_id: string
  volume_id: string
  argv: string[]
  max_runtime_seconds: number
  /** ISO instant; omit/null submits immediately, a future value creates a dormant scheduled job. */
  scheduled_for?: string | null
  outputs?: string[]
  /** Logical workload-secret id; the server pins the current version. */
  secret_id?: string | null
  retry_policy?: RetryPolicy | null
  /** Extra read-only mounts at /inputs/<slug> beside the /work output volume. */
  input_volumes?: JobInputVolumeRequest[]
}

export interface CreateJobSweepRequest {
  name?: string | null
  revision_id: string
  plan_id: string
  volume_id: string
  /** One full argv vector per member job, in submission order. */
  parameters: string[][]
  max_runtime_seconds?: number | null
  outputs?: string[]
  retry_policy?: RetryPolicy | null
  input_volumes?: JobInputVolumeRequest[]
}

export interface JobGroup {
  id: string
  name: string
  /** Derived from member states: active, succeeded, failed, mixed, etc. */
  status: string
  total: number
  active: number
  succeeded: number
  failed: number
  cancelled: number
  timed_out: number
  expired: number
  recovery_required: number
  retry_policy: RetryPolicy
  created_at: string
  replayed: boolean
  children: JobSummary[]
}

export interface JobGroupList {
  items: JobGroup[]
}

export interface JobGroupCancelResponse {
  group: JobGroup
  results: JobBulkCancelItem[]
  succeeded: string[]
  failed: Array<{ job_id: string; error: string }>
  total: number
  success_count: number
  failure_count: number
}

export interface JobSchedule {
  id: string
  user_id: string
  name: string
  cron_expression: string
  timezone: string | null
  is_active: boolean
  revision_id: string | null
  plan_id: string | null
  volume_id: string | null
  argv: string[]
  max_runtime_seconds: number
  input_volumes: JobInputVolumeRequest[]
  last_run_at: string | null
  next_run_at: string | null
  run_count: number
  missed_count: number
  consecutive_failures: number
  last_error: string | null
  last_outcome: string | null
  created_at: string | null
  updated_at: string | null
}

export interface CreateJobScheduleRequest {
  name: string
  cron_expression: string
  timezone: string
  is_active?: boolean
  revision_id: string
  plan_id: string
  volume_id: string
  argv: string[]
  max_runtime_seconds?: number
  input_volumes?: JobInputVolumeRequest[]
}

export interface JobScheduleList {
  items: JobSchedule[]
}

/**
 * Saved job template: a reusable submit payload with current logical ids.
 * There is deliberately no ``scheduled_for`` — templates are timeless and
 * scheduling is chosen per submission. ``secret_id`` is a logical reference;
 * submitting re-pins the secret's current version.
 */
export interface JobTemplate {
  id: string
  owner_id: string
  name: string
  revision_id: string | null
  plan_id: string | null
  volume_id: string | null
  argv: string[]
  max_runtime_seconds: number
  outputs: string[]
  input_volumes: JobInputVolumeRequest[]
  retry_policy: RetryPolicy | null
  secret_id: string | null
  created_at: string | null
  updated_at: string | null
}

export interface CreateJobTemplateRequest {
  name: string
  revision_id: string
  plan_id: string
  volume_id: string
  argv: string[]
  max_runtime_seconds?: number | null
  outputs?: string[]
  retry_policy?: RetryPolicy | null
  secret_id?: string | null
  input_volumes?: JobInputVolumeRequest[]
}

export interface JobTemplateList {
  items: JobTemplate[]
}

export interface ScheduleRunHistoryItem {
  id: string
  schedule_kind: string
  schedule_id: string
  outcome: string
  reason_code: string | null
  detail: string | null
  occurrence_at: string | null
  evaluated_at: string | null
  missed_count: number
  result_id: string | null
  created_at: string | null
}

export interface ScheduleRunHistoryList {
  items: ScheduleRunHistoryItem[]
}

export type JobErrorCode =
  | 'feature_disabled'
  | 'permission_denied'
  | 'job_not_found'
  | 'idempotency_conflict'
  | 'invalid_request'
  | 'argv_too_large'
  | 'runtime_too_long'
  | 'revision_unavailable'
  | 'plan_unavailable'
  | 'paid_plan_unsupported'
  | 'insufficient_credits'
  | 'volume_unavailable'
  | 'volume_busy'
  | 'job_limit_reached'
  | 'job_not_cancellable'
  | 'recovery_required'
  | 'runtime_unverifiable'
  | 'scheduled_for_in_past'
  | 'job_schedule_not_found'
  | 'secret_unavailable'
  | 'invalid_retry_policy'
  | 'retry_cost_cap_exceeded'
  | 'queue_full'
  | 'job_group_not_found'
  | 'job_template_not_found'
  | 'job_template_name_conflict'

export type JobFormField =
  | 'name'
  | 'revision_id'
  | 'plan_id'
  | 'volume_id'
  | 'argv'
  | 'max_runtime_seconds'
  | 'scheduled_for'
  | 'outputs'
  | 'secret_id'
  | 'retry_policy'
  | 'parameters'
  | 'input_volumes'
