// SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
// SPDX-License-Identifier: BSD-2-Clause

import { describe, expect, it } from 'vitest'
import {
  MIN_JOB_RUNTIME_SECONDS,
  argvByteLength,
  canCancelJob,
  canCloneJob,
  convertJobRuntime,
  createJobIdempotencyKey,
  declaredOutputFileName,
  declaredOutputFolder,
  disabledJobCapabilities,
  formatJobCredits,
  isJobActive,
  isJobListActive,
  isJobTerminal,
  isValidJobIdempotencyKey,
  jobBillingRefund,
  jobCloneBlockReason,
  jobErrorField,
  jobErrorMessage,
  jobLogStateDescription,
  jobLogStateLabel,
  jobInitialValuesFromDetail,
  jobInitialValuesFromTemplate,
  jobTemplateRequestFromSubmit,
  jobChainMaximumCost,
  jobMaximumCost,
  jobPaidBillingSummary,
  jobPollInterval,
  jobReasonCopy,
  jobRequestSignature,
  jobRuntimeDisplay,
  jobRuntimeSeconds,
  jobStateDescription,
  jobStateLabel,
  localInputValueFromIso,
  nowLocalInputValue,
  parseDeclaredOutputs,
  parseJobArgs,
  parseSweepParameters,
  sweepRequestSignature,
  validateRetryPolicy,
  validateSweepParameters,
  eligibleJobInputVolumes,
  validateInputVolumes,
  scheduledForError,
  scheduledForFromLocalInput,
  parseJobListSearch,
  validateDeclaredOutputs,
  validateJobArgv,
} from './batch-job'
import type { CreateJobRequest, JobTemplate } from '../types/batch-job'

const limits = { max_argv_items: 4, max_input_bytes: 16 }
const request: CreateJobRequest = {
  name: 'Checksum run',
  revision_id: 'revision-1',
  plan_id: 'plan-1',
  volume_id: 'volume-1',
  argv: ['python', '/work/input.py'],
  max_runtime_seconds: 1800,
  outputs: ['results/out.json'],
}

describe('job states', () => {
  it('labels lifecycle states and distinguishes terminal history', () => {
    expect(jobStateLabel('queued')).toBe('Queued')
    expect(jobStateLabel('recovery_required')).toBe('Needs review')
    expect(jobStateDescription('cancelling')).toContain('Resources remain held')
    expect(isJobActive('queued')).toBe(true)
    expect(isJobActive('cancelling')).toBe(true)
    expect(isJobActive('recovery_required')).toBe(true)
    expect(isJobTerminal('succeeded')).toBe(true)
    expect(isJobActive('failed')).toBe(false)
    expect(isJobTerminal('expired')).toBe(true)
  })

  it('detects any active row in a loaded page', () => {
    expect(isJobListActive([{ state: 'succeeded' }, { state: 'running' }])).toBe(true)
    expect(isJobListActive([{ state: 'cancelled' }, { state: 'expired' }])).toBe(false)
  })
})

describe('cancellation fallback', () => {
  it('trusts the server flag when supplied', () => {
    expect(canCancelJob({ state: 'queued', can_cancel: false })).toBe(false)
    expect(canCancelJob({ state: 'failed', can_cancel: true })).toBe(true)
  })

  it('derives the action only from states that can still stop', () => {
    expect(canCancelJob({ state: 'queued' })).toBe(true)
    expect(canCancelJob({ state: 'starting' })).toBe(true)
    expect(canCancelJob({ state: 'running' })).toBe(true)
    expect(canCancelJob({ state: 'cancelling' })).toBe(false)
    expect(canCancelJob({ state: 'recovery_required' })).toBe(false)
    expect(canCancelJob({ state: 'succeeded' })).toBe(false)
  })
})

describe('clone / submit again', () => {
  it('blocks recovery-required jobs and allows other states', () => {
    expect(canCloneJob({ state: 'recovery_required' })).toBe(false)
    expect(jobCloneBlockReason({ state: 'recovery_required' })).toContain('blocked')
    expect(canCloneJob({ state: 'succeeded' })).toBe(true)
    expect(canCloneJob({ state: 'failed' })).toBe(true)
    expect(jobCloneBlockReason({ state: 'succeeded' })).toBeNull()
    expect(jobErrorMessage('recovery_required', 'fallback')).toContain('operator verification')
  })

  it('derives dialog initial values from a detail payload', () => {
    expect(
      jobInitialValuesFromDetail({
        name: 'Checksum run',
        environment: { revision_id: 'revision-1' },
        plan: { id: 'plan-1' },
        volume: { id: 'volume-1' },
        argv: ['python', '/work/input.py'],
        limits: { max_runtime_seconds: 1800 },
        declared_outputs: ['results/out.json'],
      })
    ).toEqual(request)
  })

  it('carries frozen input mounts into clone values', () => {
    const values = jobInitialValuesFromDetail({
      name: 'Checksum run',
      environment: { revision_id: 'revision-1' },
      plan: { id: 'plan-1' },
      volume: { id: 'volume-1' },
      argv: ['python', '/work/input.py'],
      limits: { max_runtime_seconds: 1800 },
      input_volumes: [
        {
          volume_id: 'volume-2',
          mount_path: 'inputs/dataset',
          display_name: 'Dataset',
          visibility: 'workspace',
          available: true,
        },
      ],
    })
    expect(values.input_volumes).toEqual([{ volume_id: 'volume-2', mount_path: 'inputs/dataset' }])
  })
})

describe('saved job templates', () => {
  const template: JobTemplate = {
    id: 'template-1',
    owner_id: 'owner-1',
    name: 'Nightly checksum',
    revision_id: 'revision-1',
    plan_id: 'plan-1',
    volume_id: 'volume-1',
    argv: ['python', '/work/input.py', '--checksum'],
    max_runtime_seconds: 900,
    outputs: ['results/out.json'],
    input_volumes: [{ volume_id: 'volume-2', mount_path: 'inputs/dataset' }],
    retry_policy: { max_attempts: 3, backoff_base_seconds: 30, backoff_cap_seconds: 600 },
    secret_id: 'secret-1',
    created_at: '2026-12-01T00:00:00',
    updated_at: '2026-12-01T00:00:00',
  }

  it('derives dialog prefill carrying outputs, inputs, retry, and secret — but no start time', () => {
    const values = jobInitialValuesFromTemplate(template)
    expect(values).toEqual({
      name: 'Nightly checksum',
      revision_id: 'revision-1',
      plan_id: 'plan-1',
      volume_id: 'volume-1',
      argv: ['python', '/work/input.py', '--checksum'],
      max_runtime_seconds: 900,
      outputs: ['results/out.json'],
      secret_id: 'secret-1',
      retry_policy: { max_attempts: 3, backoff_base_seconds: 30, backoff_cap_seconds: 600 },
      input_volumes: [{ volume_id: 'volume-2', mount_path: 'inputs/dataset' }],
    })
    expect(values.scheduled_for).toBeUndefined()
    // Prefill copies collections so editing the dialog cannot mutate the template.
    values.argv.push('mutated')
    values.input_volumes?.push({ volume_id: 'volume-9', mount_path: 'inputs/extra' })
    expect(template.argv).toHaveLength(3)
    expect(template.input_volumes).toHaveLength(1)
  })

  it('tolerates stale nulled ids from a deleted plan or volume', () => {
    const values = jobInitialValuesFromTemplate({
      ...template,
      plan_id: null,
      volume_id: null,
      secret_id: null,
      retry_policy: null,
    })
    expect(values.plan_id).toBe('')
    expect(values.volume_id).toBe('')
    expect(values.secret_id).toBeUndefined()
    expect(values.retry_policy).toBeUndefined()
  })

  it('builds a save request from a validated submit, dropping scheduled_for', () => {
    const saved = jobTemplateRequestFromSubmit(
      {
        ...request,
        scheduled_for: '2026-12-20T03:00:00.000Z',
        secret_id: 'secret-1',
        retry_policy: { max_attempts: 2 },
        input_volumes: [{ volume_id: 'volume-2', mount_path: 'inputs/dataset' }],
      },
      '  Nightly checksum  '
    )
    expect(saved).toEqual({
      name: 'Nightly checksum',
      revision_id: 'revision-1',
      plan_id: 'plan-1',
      volume_id: 'volume-1',
      argv: ['python', '/work/input.py'],
      max_runtime_seconds: 1800,
      outputs: ['results/out.json'],
      secret_id: 'secret-1',
      retry_policy: { max_attempts: 2 },
      input_volumes: [{ volume_id: 'volume-2', mount_path: 'inputs/dataset' }],
    })
    expect(saved).not.toHaveProperty('scheduled_for')
  })

  it('reports template name conflicts on the name field', () => {
    expect(jobErrorMessage('job_template_name_conflict', 'fallback')).toContain('already exists')
    expect(jobErrorField('job_template_name_conflict')).toBe('name')
    expect(jobErrorMessage('job_template_not_found', 'fallback')).toContain('no longer exists')
  })
})

describe('input volumes', () => {
  it('validates mount paths, uniqueness, the four-mount cap, and the output volume', () => {
    expect(
      validateInputVolumes([{ volume_id: 'volume-2', mount_path: 'inputs/dataset' }], 'volume-1')
    ).toBeNull()
    expect(
      validateInputVolumes([{ volume_id: 'volume-2', mount_path: 'dataset' }], 'volume-1')
    ).toContain('inputs/<name>')
    expect(
      validateInputVolumes(
        [
          { volume_id: 'volume-2', mount_path: 'inputs/dataset' },
          { volume_id: 'volume-3', mount_path: 'inputs/dataset' },
        ],
        'volume-1'
      )
    ).toContain('unique')
    expect(
      validateInputVolumes(
        [
          { volume_id: 'volume-2', mount_path: 'inputs/one' },
          { volume_id: 'volume-2', mount_path: 'inputs/two' },
        ],
        'volume-1'
      )
    ).toContain('only once')
    expect(
      validateInputVolumes([{ volume_id: 'volume-1', mount_path: 'inputs/dataset' }], 'volume-1')
    ).toContain('cannot also be mounted')
    expect(
      validateInputVolumes(
        [1, 2, 3, 4, 5].map((index) => ({
          volume_id: `volume-${index}`,
          mount_path: `inputs/input-${index}`,
        })),
        'volume-1'
      )
    ).toContain('at most 4')
  })

  it('offers owned private and shared volumes but never public ones', () => {
    const volumes = [
      { id: 'own-private', owner_id: 'me', visibility: 'private', status: 'active' },
      { id: 'own-public', owner_id: 'me', visibility: 'public', status: 'active' },
      {
        id: 'own-shared',
        owner_id: 'me',
        visibility: 'workspace',
        status: 'active',
        workspace_count: 1,
      },
      { id: 'foreign-shared', owner_id: 'other', visibility: 'workspace', status: 'active' },
      { id: 'foreign-public', owner_id: 'other', visibility: 'public', status: 'active' },
      { id: 'own-archived', owner_id: 'me', visibility: 'private', status: 'archived' },
    ]
    expect(eligibleJobInputVolumes(volumes, 'me').map((volume) => volume.id)).toEqual([
      'own-private',
      'own-shared',
      'foreign-shared',
    ])
  })
})

describe('owner messages', () => {
  it('maps typed API codes to actionable copy and fields', () => {
    expect(jobErrorMessage('argv_too_large', 'fallback')).toContain('command is too long')
    expect(jobErrorMessage('volume_busy', 'fallback')).toContain('busy')
    expect(jobErrorMessage('unknown_code', 'fallback')).toBe('fallback')
    expect(jobErrorField('runtime_too_long')).toBe('max_runtime_seconds')
    expect(jobErrorField('paid_plan_unsupported')).toBe('plan_id')
    expect(jobErrorField('job_limit_reached')).toBeNull()
    expect(jobReasonCopy('waiting_capacity')).toContain('capacity')
    expect(jobReasonCopy(null)).toBeNull()
  })

  it('maps additional admission and lifecycle codes with owner-safe copy', () => {
    expect(jobReasonCopy('cohort_not_allowed')).toContain('pilot cohort')
    expect(jobReasonCopy('queue_expired')).toContain('expired')
    expect(jobReasonCopy('request_cancelled')).toContain('cancelled')
    expect(jobReasonCopy('cancellation_requested')).toContain('stop')
    expect(jobErrorMessage('quota_exceeded', 'fallback')).toContain('quota')
    expect(jobErrorMessage('artifact_missing', 'fallback')).toContain('image')
    expect(jobErrorMessage('permission_revoked', 'fallback')).toContain('permission')
    expect(jobErrorMessage('plan_unavailable', 'fallback')).toContain('plan')
    expect(jobErrorMessage('cohort_not_allowed', 'fallback')).toContain('pilot cohort')
    expect(jobErrorMessage('insufficient_credits', 'fallback')).toContain(
      'Not enough NUKE credits for the maximum runtime'
    )
    expect(jobErrorMessage('insufficient_credits', 'fallback')).toContain('Reduce the runtime')
    expect(jobErrorField('insufficient_credits')).toBeNull()
  })

  it('labels log states without reusing server-view copy', () => {
    expect(jobLogStateLabel('pending')).toBe('Pending')
    expect(jobLogStateLabel('truncated')).toBe('Truncated')
    expect(jobLogStateLabel('expired')).toBe('Expired')
    expect(jobLogStateDescription('expired')).toContain('retention')
  })
})

describe('literal argv parsing', () => {
  it('keeps one argument per line and does not perform shell parsing', () => {
    expect(parseJobArgs('--flag\nvalue with spaces\n\n"quoted" | pipe')).toEqual([
      '--flag',
      'value with spaces',
      '"quoted" | pipe',
    ])
    expect(parseJobArgs('one\r\ntwo\rthree')).toEqual(['one', 'two', 'three'])
  })

  it('preserves intentional leading and trailing whitespace', () => {
    expect(parseJobArgs('  padded  ')).toEqual(['  padded  '])
  })

  it('validates count, NUL characters and input size', () => {
    expect(validateJobArgv([], limits)).toContain('executable')
    expect(validateJobArgv(['one', 'two', 'three', 'four', 'five'], limits)).toContain('at most 4')
    expect(validateJobArgv(['bad\0arg'], limits)).toContain('NUL')
    expect(validateJobArgv(['012345678901234567'], limits)).toContain('input size')
    expect(validateJobArgv(['py', 'x'], limits)).toBeNull()
    expect(argvByteLength(['ab', 'c'])).toBe(5)
  })
})

describe('idempotency keys', () => {
  it('creates a visible ASCII key valid for the header contract', () => {
    const key = createJobIdempotencyKey()
    expect(isValidJobIdempotencyKey(key)).toBe(true)
    expect(key.length).toBeLessThanOrEqual(128)
    expect(isValidJobIdempotencyKey('has space')).toBe(false)
    expect(isValidJobIdempotencyKey('')).toBe(false)
  })

  it('signs material request fields deterministically', () => {
    expect(jobRequestSignature(request)).toBe(jobRequestSignature({ ...request }))
    expect(jobRequestSignature(request)).not.toBe(
      jobRequestSignature({ ...request, argv: ['python', '/work/other.py'] })
    )
    expect(jobRequestSignature(request)).not.toBe(
      jobRequestSignature({ ...request, max_runtime_seconds: 60 })
    )
    expect(jobRequestSignature(request)).not.toBe(
      jobRequestSignature({ ...request, outputs: ['other.json'] })
    )
    expect(jobRequestSignature({ ...request, outputs: undefined })).toBe(
      jobRequestSignature({ ...request, outputs: [] })
    )
  })
})

describe('declared outputs', () => {
  it('parses one trimmed path per line and ignores blank lines', () => {
    expect(parseDeclaredOutputs(' results/out.json \n\nsummary.csv\r\n')).toEqual([
      'results/out.json',
      'summary.csv',
    ])
    expect(parseDeclaredOutputs('')).toEqual([])
  })

  it('rejects absolute, traversing and malformed paths', () => {
    expect(validateDeclaredOutputs(['results/out.json', 'summary.csv'])).toBeNull()
    expect(validateDeclaredOutputs([])).toBeNull()
    expect(validateDeclaredOutputs(['/work/results/out.json'])).toContain('relative to /work')
    expect(validateDeclaredOutputs(['../outside.json'])).toContain('".."')
    expect(validateDeclaredOutputs(['results/../out.json'])).toContain('".."')
    expect(validateDeclaredOutputs(['./out.json'])).toContain('"."')
    expect(validateDeclaredOutputs(['results/'])).toContain('trailing slash')
    expect(validateDeclaredOutputs(['a\\b.json'])).toContain('forward slashes')
    expect(validateDeclaredOutputs(['x'.repeat(1025)])).toContain('too long')
    expect(validateDeclaredOutputs(Array.from({ length: 51 }, (_, i) => `f${i}.txt`))).toContain(
      'at most 50'
    )
  })

  it('derives the containing folder and file name for deep links', () => {
    expect(declaredOutputFolder('results/deep/out.json')).toBe('results/deep')
    expect(declaredOutputFolder('out.json')).toBe('')
    expect(declaredOutputFileName('results/deep/out.json')).toBe('out.json')
    expect(declaredOutputFileName('out.json')).toBe('out.json')
  })
})

describe('runtime units', () => {
  it('converts display values to whole seconds', () => {
    expect(jobRuntimeSeconds('60', 'seconds')).toBe(60)
    expect(jobRuntimeSeconds('30', 'minutes')).toBe(1800)
    expect(jobRuntimeSeconds('2', 'hours')).toBe(7200)
    expect(jobRuntimeSeconds('0.5', 'hours')).toBe(1800)
    expect(jobRuntimeSeconds('0.5', 'minutes')).toBe(30)
    expect(jobRuntimeSeconds('', 'minutes')).toBeNaN()
    expect(jobRuntimeSeconds('0', 'minutes')).toBeNaN()
  })

  it('chooses the largest whole display unit', () => {
    expect(jobRuntimeDisplay(1800)).toEqual({ value: '30', unit: 'minutes' })
    expect(jobRuntimeDisplay(7200)).toEqual({ value: '2', unit: 'hours' })
    expect(jobRuntimeDisplay(90)).toEqual({ value: '90', unit: 'seconds' })
  })

  it('preserves the duration across unit changes', () => {
    expect(convertJobRuntime('30', 'minutes', 'hours')).toBe('0.5')
    expect(convertJobRuntime('2', 'hours', 'minutes')).toBe('120')
    expect(convertJobRuntime('90', 'seconds', 'minutes')).toBe('1.5')
    expect(convertJobRuntime('bad', 'minutes', 'seconds')).toBe('bad')
  })

  it('exposes the one-minute backend minimum', () => {
    expect(MIN_JOB_RUNTIME_SECONDS).toBe(60)
  })
})

describe('paging, polling and cost', () => {
  it('retains only validated list filters', () => {
    expect(parseJobListSearch({ state: 'active' })).toEqual({ state: 'active' })
    expect(parseJobListSearch({ state: 'history' })).toEqual({ state: 'history' })
    expect(parseJobListSearch({ state: 'deleted' })).toEqual({})
    expect(parseJobListSearch({ state: ['active'] })).toEqual({})
  })

  it('polls active work with bounded backoff and pauses hidden tabs', () => {
    expect(jobPollInterval(true, 0, false)).toBe(5000)
    expect(jobPollInterval(true, 2, false)).toBe(20000)
    expect(jobPollInterval(true, 100, false)).toBe(60000)
    expect(jobPollInterval(true, 1, true)).toBe(false)
    expect(jobPollInterval(false, 0, false)).toBe(false)
  })

  it('rounds the paid hold up to whole NUKE credits with a one-credit minimum', () => {
    expect(jobMaximumCost(2, 1800, 'zero_cost')).toBe(0)
    expect(jobMaximumCost(2, 1800, 'paid')).toBe(1)
    expect(jobMaximumCost(2, 3600, 'paid')).toBe(2)
    expect(jobMaximumCost(2, 3601, 'paid')).toBe(3)
    expect(jobMaximumCost(10, 900, 'paid')).toBe(3)
    expect(jobMaximumCost(10, 60, 'paid')).toBe(1)
    expect(jobMaximumCost(3600, 1, 'paid')).toBe(1)
    expect(jobMaximumCost(0, 3600, 'paid')).toBe(0)
    expect(jobMaximumCost(2, 0, 'paid')).toBe(0)
  })

  it('formats paid billing states from the server snapshot', () => {
    const billing = {
      mode: 'paid' as const,
      charged: 4,
      authorized: 5,
      rate_per_hour: 10,
      state: 'settled' as const,
      unpaid: 0,
    }
    expect(jobPaidBillingSummary({ ...billing, state: 'held', charged: 0 })).toBe('5 NUKE held')
    expect(jobPaidBillingSummary(billing)).toBe('4 NUKE charged, 1 NUKE refunded')
    expect(jobPaidBillingSummary({ ...billing, charged: 5 })).toBe(
      '5 NUKE charged, 0 NUKE refunded'
    )
    expect(jobPaidBillingSummary({ ...billing, charged: 0, state: 'released' })).toBe(
      '0 NUKE charged; hold released'
    )
    expect(jobPaidBillingSummary({ ...billing, charged: 0, state: 'none' })).toBe('0 NUKE charged')
    expect(jobPaidBillingSummary({ ...billing, charged: 4, unpaid: 1 })).toBe(
      '4 NUKE charged, 1 NUKE unpaid'
    )
    expect(jobBillingRefund(billing)).toBe(1)
    expect(jobBillingRefund({ ...billing, charged: 4, unpaid: 1 })).toBe(0)
    expect(formatJobCredits(1234)).toBe((1234).toLocaleString(undefined))
  })

  it('provides disabled capabilities with complete limits', () => {
    const capabilities = disabledJobCapabilities()
    expect(capabilities.enabled).toBe(false)
    expect(capabilities.can_submit).toBe(false)
    expect(capabilities.limits.max_runtime_seconds).toBe(7200)
  })
})

describe('scheduled start', () => {
  const now = new Date(2026, 0, 15, 10, 0, 0)

  it('converts a local datetime-local value to the UTC instant', () => {
    const local = '2026-01-15T12:30'
    expect(scheduledForFromLocalInput(local)).toBe(new Date(local).toISOString())
    expect(scheduledForFromLocalInput('')).toBeNull()
    expect(scheduledForFromLocalInput('not-a-date')).toBeNull()
  })

  it('round-trips server naive-UTC timestamps into local input values', () => {
    const iso = '2026-01-15T12:30:00'
    const local = localInputValueFromIso(iso)
    expect(scheduledForFromLocalInput(local)).toBe(new Date('2026-01-15T12:30:00Z').toISOString())
    expect(localInputValueFromIso(null)).toBe('')
    expect(localInputValueFromIso('garbage')).toBe('')
    expect(nowLocalInputValue(now)).toMatch(/^2026-01-15T10:00$/)
  })

  it('requires a future start when scheduling is enabled', () => {
    expect(scheduledForError('', now)).toContain('Choose a start time')
    expect(scheduledForError('2026-01-15T09:59', now)).toContain('future')
    expect(scheduledForError('2026-01-15T10:00', now)).toContain('future')
    expect(scheduledForError('2026-01-15T10:01', now)).toBeNull()
    expect(scheduledForError('not-a-date', now)).toContain('valid')
  })

  it('includes the scheduled start in the request signature', () => {
    const scheduled = { ...request, scheduled_for: '2026-01-16T03:00:00.000Z' }
    expect(jobRequestSignature(scheduled)).not.toBe(jobRequestSignature(request))
    expect(jobRequestSignature(scheduled)).toBe(jobRequestSignature({ ...scheduled }))
    expect(jobErrorField('scheduled_for_in_past')).toBe('scheduled_for')
    expect(jobErrorMessage('scheduled_for_in_past', 'fallback')).toContain('future')
    expect(jobReasonCopy('scheduled')).toContain('Scheduled for a future time')
  })
})

describe('retry policy helpers', () => {
  const retryLimits = { max_retry_attempts: 5, retry_max_backoff_seconds: 3600 }

  it('validates attempts and backoff against server caps', () => {
    expect(validateRetryPolicy({ max_attempts: 1 }, retryLimits)).toBeNull()
    expect(
      validateRetryPolicy(
        { max_attempts: 3, backoff_base_seconds: 30, backoff_cap_seconds: 300 },
        retryLimits
      )
    ).toBeNull()
    expect(validateRetryPolicy({ max_attempts: 6 }, retryLimits)).toContain('total attempts')
    expect(validateRetryPolicy({ max_attempts: 0 }, retryLimits)).toContain('total attempts')
    expect(
      validateRetryPolicy({ max_attempts: 2, backoff_base_seconds: 7200 }, retryLimits)
    ).toContain('Backoff delays')
    expect(
      validateRetryPolicy(
        { max_attempts: 2, backoff_base_seconds: 100, backoff_cap_seconds: 50 },
        retryLimits
      )
    ).toContain('at least the initial delay')
  })

  it('prices the whole chain as attempts times the per-attempt hold', () => {
    expect(jobChainMaximumCost(36, 600, 'paid', 3)).toBe(18)
    expect(jobChainMaximumCost(36, 600, 'paid', 1)).toBe(6)
    expect(jobChainMaximumCost(36, 600, 'zero_cost', 3)).toBe(0)
  })

  it('includes the retry policy in the request signature', () => {
    const withRetry = {
      ...request,
      retry_policy: { max_attempts: 2, backoff_base_seconds: 0, backoff_cap_seconds: 0 },
    }
    expect(jobRequestSignature(withRetry)).not.toBe(jobRequestSignature(request))
    expect(jobErrorField('retry_cost_cap_exceeded')).toBe('retry_policy')
  })
})

describe('sweep parameter parsing', () => {
  it('parses one JSON argv array per line', () => {
    const parsed = parseSweepParameters(
      '["python", "/work/run.py", "--lr", "0.1"]\n\n["python", "/work/run.py", "--lr", "0.01"]\n'
    )
    expect(parsed.error).toBeNull()
    expect(parsed.parameters).toEqual([
      ['python', '/work/run.py', '--lr', '0.1'],
      ['python', '/work/run.py', '--lr', '0.01'],
    ])
  })

  it('rejects malformed lines with their line number', () => {
    expect(parseSweepParameters('python run.py').error).toContain('Line 1')
    expect(parseSweepParameters('[]').error).toContain('Line 1')
    expect(parseSweepParameters('[1, 2]').error).toContain('array of strings')
    expect(parseSweepParameters('').error).toContain('at least one')
    expect(parseSweepParameters('["python"]\nnope').error).toContain('Line 2')
  })

  it('enforces the member-count cap and per-member argv bounds', () => {
    const sweepLimits = { ...limits, sweep_max_children: 2 }
    expect(validateSweepParameters([['python']], sweepLimits)).toBeNull()
    expect(validateSweepParameters([['python'], ['python'], ['python']], sweepLimits)).toContain(
      'at most 2'
    )
    expect(validateSweepParameters([[]], sweepLimits)).toContain('Parameter set 1')
  })

  it('distinguishes sweep signatures from single-job signatures', () => {
    const sweep = {
      name: 'Grid',
      revision_id: 'revision-1',
      plan_id: 'plan-1',
      volume_id: 'volume-1',
      parameters: [['python', 'run.py']],
      max_runtime_seconds: 600,
      outputs: [],
      retry_policy: null,
    }
    expect(sweepRequestSignature(sweep)).toBe(sweepRequestSignature({ ...sweep }))
    expect(sweepRequestSignature(sweep)).not.toBe(jobRequestSignature(request))
  })
})
