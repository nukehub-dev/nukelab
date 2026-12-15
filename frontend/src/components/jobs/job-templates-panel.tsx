// SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
// SPDX-License-Identifier: BSD-2-Clause

import { Bookmark, Play, Trash2 } from 'lucide-react'
import { formatDate, formatDuration } from '../../lib/utils'
import { useDeleteJobTemplate, useJobTemplates } from '../../hooks/use-jobs'
import { useAuthStore } from '../../stores/auth-store'
import { useToastStore } from '../../stores/toast-store'
import type { JobTemplate } from '../../types/batch-job'
import { Button } from '../ui/button'
import { useConfirmDialog } from '../ui/confirm-dialog'

function JobTemplateRow({
  template,
  canSubmit,
  canWrite,
  onUse,
}: {
  template: JobTemplate
  canSubmit: boolean
  canWrite: boolean
  onUse: (template: JobTemplate) => void
}) {
  const deleteTemplate = useDeleteJobTemplate()
  const { confirm, dialog } = useConfirmDialog()
  const ownerId = useAuthStore((state) => state.user?.id)

  const requestDelete = async () => {
    const confirmed = await confirm({
      title: 'Delete job template?',
      description: `"${template.name}" will be removed. Jobs already submitted from it are unaffected.`,
      confirmLabel: 'Delete template',
      cancelLabel: 'Keep template',
      variant: 'danger',
    })
    if (!confirmed) return
    if (useAuthStore.getState().user?.id !== ownerId) return
    deleteTemplate.mutate(template.id, {
      onSuccess: () => {
        if (useAuthStore.getState().user?.id !== ownerId) return
        useToastStore.getState().addToast({
          type: 'success',
          title: 'Template deleted',
          message: template.name,
        })
      },
      onError: (error) => {
        if (useAuthStore.getState().user?.id !== ownerId) return
        useToastStore.getState().addToast({
          type: 'error',
          title: 'Could not delete template',
          message: error.message || 'The template was not deleted.',
        })
      },
    })
  }

  const retryAttempts = template.retry_policy?.max_attempts ?? 1

  return (
    <div className="rounded-xl border border-border/50 bg-surface/50 p-3">
      <div className="flex items-start gap-3">
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-sm font-medium">{template.name}</span>
            {template.secret_id && (
              <span className="rounded-full bg-amber-500/10 px-2 py-0.5 text-xs font-medium text-amber-400">
                Secret attached
              </span>
            )}
            {retryAttempts > 1 && (
              <span className="rounded-full bg-muted px-2 py-0.5 text-xs font-medium text-muted-foreground">
                {retryAttempts} attempts
              </span>
            )}
          </div>
          <p className="mt-0.5 truncate font-mono text-xs text-muted-foreground">
            {template.argv.join(' ')}
          </p>
          <p className="mt-0.5 text-xs text-muted-foreground/80">
            Max runtime {formatDuration(template.max_runtime_seconds)}
            {template.input_volumes.length > 0 &&
              ` · ${template.input_volumes.length} input volume${template.input_volumes.length === 1 ? '' : 's'}`}
            {template.outputs.length > 0 &&
              ` · ${template.outputs.length} declared output${template.outputs.length === 1 ? '' : 's'}`}
            {template.created_at ? ` · saved ${formatDate(template.created_at)}` : ''}
          </p>
          <p className="mt-0.5 text-xs text-muted-foreground/80">
            Uses the current revision, plan, and volumes when submitted — choices are rechecked
            then.
          </p>
        </div>
        <div className="flex shrink-0 items-center gap-1">
          <Button
            type="button"
            variant="ghost"
            size="sm"
            data-testid={`job-template-use-${template.id}`}
            disabled={!canSubmit}
            title={
              canSubmit ? 'Prefill a new job from this template' : 'Job submission is unavailable'
            }
            onClick={() => onUse(template)}
          >
            <Play className="h-3.5 w-3.5" aria-hidden="true" />
            Use
          </Button>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            aria-label={`Delete ${template.name}`}
            disabled={!canWrite || deleteTemplate.isPending}
            onClick={() => void requestDelete()}
          >
            <Trash2 className="h-3.5 w-3.5" />
          </Button>
        </div>
      </div>
      {dialog}
    </div>
  )
}

export function JobTemplatesPanel({
  enabled,
  canSubmit,
  canWrite,
  onUse,
}: {
  enabled: boolean
  canSubmit: boolean
  canWrite: boolean
  onUse: (template: JobTemplate) => void
}) {
  const templates = useJobTemplates(enabled)
  const items = templates.data?.items ?? []

  return (
    <section
      aria-label="Saved job templates"
      className="rounded-xl border border-border/50 bg-surface/50 p-4"
    >
      <div className="flex items-center justify-between gap-3">
        <h2 className="flex items-center gap-2 text-sm font-semibold">
          <Bookmark className="h-4 w-4 text-primary" aria-hidden="true" />
          Saved job templates
          <span className="text-xs font-normal text-muted-foreground">{items.length} saved</span>
        </h2>
      </div>
      <p className="mt-1 text-xs text-muted-foreground">
        A template saves the current choices from the new-job dialog (revision, plan, volumes,
        command, outputs, retries, and secret) without a start time. Using one prefills the dialog —
        you choose when it runs, and the backend rechecks every choice at submission.
      </p>

      <div className="mt-4 space-y-2">
        {templates.isPending && <p className="text-xs text-muted-foreground">Loading templates…</p>}
        {templates.isError && (
          <p role="status" className="text-xs text-red-400">
            Saved templates could not be loaded.{' '}
            <button
              type="button"
              className="underline underline-offset-2"
              onClick={() => void templates.refetch()}
            >
              Retry
            </button>
          </p>
        )}
        {templates.data && items.length === 0 && (
          <p className="text-xs text-muted-foreground">
            No saved templates yet. Fill in a new job and choose “Save as template” to reuse those
            choices later.
          </p>
        )}
        {items.map((template) => (
          <JobTemplateRow
            key={template.id}
            template={template}
            canSubmit={canSubmit}
            canWrite={canWrite}
            onUse={onUse}
          />
        ))}
      </div>
    </section>
  )
}
