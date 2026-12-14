// SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
// SPDX-License-Identifier: BSD-2-Clause

import { useState, type FormEvent } from 'react'
import { KeyRound, Plus, RefreshCw, ShieldCheck } from 'lucide-react'
import { ApiError } from '../../lib/api'
import { jobErrorMessage } from '../../lib/batch-job'
import { cn, formatDate } from '../../lib/utils'
import {
  useCreateWorkloadSecret,
  useRevokeWorkloadSecret,
  useRotateWorkloadSecret,
  useWorkloadSecrets,
} from '../../hooks/use-workload-secrets'
import { useToastStore } from '../../stores/toast-store'
import type { JobCapabilities } from '../../types/batch-job'
import type { WorkloadSecret } from '../../types/workload-secret'
import { Button } from '../ui/button'
import { Input } from '../ui/input'
import { Label } from '../ui/label'

function errorText(error: unknown, fallback: string): string {
  if (error instanceof ApiError && error.code) return jobErrorMessage(error.code, fallback)
  return error instanceof Error ? error.message : fallback
}

function SecretRow({ secret, canWrite }: { secret: WorkloadSecret; canWrite: boolean }) {
  const rotate = useRotateWorkloadSecret()
  const revoke = useRevokeWorkloadSecret()
  const [rotateValue, setRotateValue] = useState('')
  const [rotating, setRotating] = useState(false)
  const [confirmingRevoke, setConfirmingRevoke] = useState(false)
  const active = secret.status === 'active'

  const submitRotate = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    const value = rotateValue
    setRotateValue('')
    if (!value) return
    rotate.mutate(
      { id: secret.id, request: { value } },
      {
        onSuccess: () =>
          useToastStore.getState().addToast({
            type: 'success',
            title: 'Secret rotated',
            message: `${secret.name} is now version ${secret.current_version + 1}. Jobs pinned to earlier versions will fail before starting.`,
          }),
        onError: (error) =>
          useToastStore.getState().addToast({
            type: 'error',
            title: 'Rotation failed',
            message: errorText(error, 'The secret was not rotated.'),
          }),
      }
    )
  }

  const submitRevoke = () => {
    revoke.mutate(secret.id, {
      onSuccess: () => {
        setConfirmingRevoke(false)
        useToastStore.getState().addToast({
          type: 'success',
          title: 'Secret revoked',
          message: secret.name,
        })
      },
      onError: (error) =>
        useToastStore.getState().addToast({
          type: 'error',
          title: 'Revocation failed',
          message: errorText(error, 'The secret was not revoked.'),
        }),
    })
  }

  return (
    <div className="rounded-xl border border-border/50 bg-surface/50 p-3">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-sm font-medium">{secret.name}</span>
            <span
              className={cn(
                'rounded-full px-2 py-0.5 text-xs font-medium',
                active ? 'bg-emerald-500/10 text-emerald-400' : 'bg-muted text-muted-foreground'
              )}
            >
              {active ? 'Active' : 'Revoked'}
            </span>
            <span className="text-xs text-muted-foreground">version {secret.current_version}</span>
          </div>
          <p className="mt-1 text-xs text-muted-foreground">
            Created {formatDate(secret.created_at)}
            {secret.environment_template_id
              ? ' · scoped to one environment'
              : ' · usable by any of your jobs'}
          </p>
        </div>
        {canWrite && active && !confirmingRevoke && (
          <Button
            type="button"
            variant="ghost"
            size="sm"
            disabled={revoke.isPending}
            onClick={() => setConfirmingRevoke(true)}
          >
            Revoke
          </Button>
        )}
        {canWrite && active && confirmingRevoke && (
          <span className="flex items-center gap-2 text-xs">
            <span className="text-amber-400">Queued jobs pinned to it will fail.</span>
            <Button
              type="button"
              variant="outline"
              size="sm"
              loading={revoke.isPending}
              disabled={revoke.isPending}
              onClick={submitRevoke}
            >
              Confirm revoke
            </Button>
            <Button
              type="button"
              variant="ghost"
              size="sm"
              disabled={revoke.isPending}
              onClick={() => setConfirmingRevoke(false)}
            >
              Keep
            </Button>
          </span>
        )}
      </div>
      {canWrite && active && (
        <form onSubmit={submitRotate} className="mt-3 flex flex-wrap items-end gap-2">
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() => setRotating((current) => !current)}
          >
            <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
            Rotate
          </Button>
          {rotating && (
            <>
              <div className="min-w-48 flex-1 space-y-1">
                <Label htmlFor={`rotate-${secret.id}`} className="text-xs">
                  New value
                </Label>
                <Input
                  id={`rotate-${secret.id}`}
                  type="password"
                  autoComplete="new-password"
                  spellCheck={false}
                  value={rotateValue}
                  maxLength={8192}
                  placeholder="Write-only — never shown again"
                  onChange={(event) => setRotateValue(event.target.value)}
                />
              </div>
              <Button type="submit" size="sm" loading={rotate.isPending} disabled={!rotateValue}>
                Save new version
              </Button>
            </>
          )}
        </form>
      )}
    </div>
  )
}

export function WorkloadSecretsPanel({
  capabilities,
  canWrite,
}: {
  capabilities: JobCapabilities
  canWrite: boolean
}) {
  const enabled = capabilities.enabled && capabilities.secrets_enabled
  const secrets = useWorkloadSecrets(enabled)
  const create = useCreateWorkloadSecret()
  const [name, setName] = useState('')
  const [value, setValue] = useState('')
  const [formError, setFormError] = useState<string | null>(null)

  if (!enabled) return null

  const items = secrets.data?.items ?? []

  const submitCreate = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    setFormError(null)
    if (!name.trim() || !value) {
      setFormError('Enter a name and a secret value.')
      return
    }
    const request = { name: name.trim(), value }
    // Clear the write-only field immediately; it is never retained in state.
    setValue('')
    create.mutate(request, {
      onSuccess: (secret) => {
        setName('')
        useToastStore.getState().addToast({
          type: 'success',
          title: 'Secret created',
          message: `${secret.name} version 1. The value cannot be viewed again.`,
        })
      },
      onError: (error) => setFormError(errorText(error, 'The secret could not be created.')),
    })
  }

  return (
    <section
      aria-label="Workload secrets"
      className="rounded-xl border border-border/50 bg-surface/50 p-4"
    >
      <div className="flex items-center justify-between gap-3">
        <h2 className="flex items-center gap-2 text-sm font-semibold">
          <KeyRound className="h-4 w-4 text-primary" aria-hidden="true" />
          Workload secrets
          <span className="text-xs font-normal text-muted-foreground">
            {items.length} configured
          </span>
        </h2>
        <Button
          variant="ghost"
          size="sm"
          aria-label="Refresh workload secrets"
          disabled={secrets.isFetching}
          onClick={() => void secrets.refetch()}
        >
          <RefreshCw className={cn('h-3.5 w-3.5', secrets.isFetching && 'animate-spin')} />
          Refresh
        </Button>
      </div>
      <p className="mt-2 flex items-start gap-2 text-xs text-muted-foreground">
        <ShieldCheck className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
        <span>
          A pinned secret is delivered to the job at{' '}
          <code className="font-mono">/tmp/.nukelab-secret/secret</code> just before it starts.
          Values are encrypted at rest, write-only here, and never shown again. Rotating or revoking
          fails not-yet-started jobs pinned to an older version.
        </span>
      </p>

      {secrets.isError && (
        <p role="alert" className="mt-3 text-xs text-destructive">
          Workload secrets could not be loaded. Refresh to try again.
        </p>
      )}

      <div className="mt-3 space-y-2">
        {items.map((secret) => (
          <SecretRow key={secret.id} secret={secret} canWrite={canWrite} />
        ))}
        {!secrets.isPending && items.length === 0 && !secrets.isError && (
          <p className="text-xs text-muted-foreground">No workload secrets configured yet.</p>
        )}
      </div>

      {canWrite && (
        <form onSubmit={submitCreate} className="mt-4 space-y-3" noValidate>
          <div className="grid gap-3 sm:grid-cols-2">
            <div className="space-y-1.5">
              <Label htmlFor="workload-secret-name">Secret name</Label>
              <Input
                id="workload-secret-name"
                data-testid="workload-secret-name"
                value={name}
                maxLength={120}
                autoComplete="off"
                placeholder="registry-token"
                onChange={(event) => setName(event.target.value)}
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="workload-secret-value">Secret value</Label>
              <Input
                id="workload-secret-value"
                data-testid="workload-secret-value"
                type="password"
                autoComplete="new-password"
                spellCheck={false}
                value={value}
                maxLength={8192}
                placeholder="Write-only — cleared on save"
                onChange={(event) => setValue(event.target.value)}
              />
            </div>
          </div>
          {formError && (
            <p role="alert" className="text-xs text-destructive">
              {formError}
            </p>
          )}
          <Button type="submit" size="sm" loading={create.isPending} disabled={create.isPending}>
            <Plus className="h-3.5 w-3.5" aria-hidden="true" />
            Create secret
          </Button>
        </form>
      )}
    </section>
  )
}
