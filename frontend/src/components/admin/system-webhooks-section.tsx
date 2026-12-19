// SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
// SPDX-License-Identifier: BSD-2-Clause

import { useState } from 'react'
import { AlertCircle, CheckCircle2, KeyRound, RefreshCw, Send, Trash2, Webhook } from 'lucide-react'
import { Button } from '../ui/button'
import { Input } from '../ui/input'
import { Switch } from '../ui/switch'
import { useToast } from '../../stores/toast-store'
import {
  useCreateSystemWebhook,
  useDeleteSystemWebhook,
  useRotateSystemWebhookSecret,
  useSystemWebhooks,
  useTestSystemWebhook,
  useUpdateSystemWebhook,
  type SystemWebhookEndpoint,
} from '../../hooks/use-system-webhooks'
import { formatRelativeTime } from '../../lib/utils'
import { cn } from '../../lib/utils'

const FAMILIES = [
  { key: 'notify_jobs', label: 'Jobs' },
  { key: 'notify_servers', label: 'Servers' },
  { key: 'notify_recovery', label: 'Recovery' },
  { key: 'notify_alerts', label: 'Alerts' },
] as const

type FamilyKey = (typeof FAMILIES)[number]['key']

function familyChips(endpoint: SystemWebhookEndpoint) {
  return FAMILIES.filter((f) => endpoint[f.key]).map((f) => f.label)
}

export function SystemWebhooksSection() {
  const { success, error: toastError } = useToast()
  const { data: endpoints, isLoading, isError, refetch } = useSystemWebhooks()
  const createWebhook = useCreateSystemWebhook()
  const updateWebhook = useUpdateSystemWebhook()
  const deleteWebhook = useDeleteSystemWebhook()
  const rotateSecret = useRotateSystemWebhookSecret()
  const testWebhook = useTestSystemWebhook()

  const [name, setName] = useState('')
  const [url, setUrl] = useState('')
  const [families, setFamilies] = useState<Record<FamilyKey, boolean>>({
    notify_jobs: true,
    notify_servers: false,
    notify_recovery: true,
    notify_alerts: false,
  })
  const [revealedSecret, setRevealedSecret] = useState<string | null>(null)
  const [confirmingDeleteId, setConfirmingDeleteId] = useState<string | null>(null)

  const handleCreate = () => {
    if (!name.trim() || !url.trim()) return
    createWebhook.mutate(
      {
        name: name.trim(),
        url: url.trim(),
        notify_jobs: families.notify_jobs,
        notify_servers: families.notify_servers,
        notify_recovery: families.notify_recovery,
        notify_alerts: families.notify_alerts,
        is_active: true,
      },
      {
        onSuccess: (data) => {
          setRevealedSecret(data.secret)
          setName('')
          setUrl('')
          success('System webhook created', 'Copy the signing secret now — it is shown only once.')
        },
        onError: (err) =>
          toastError(
            'Failed to create webhook',
            err instanceof Error ? err.message : 'Unknown error'
          ),
      }
    )
  }

  const handleToggleActive = (endpoint: SystemWebhookEndpoint, active: boolean) => {
    updateWebhook.mutate(
      { id: endpoint.id, payload: { is_active: active } },
      {
        onSuccess: () =>
          success('Webhook updated', active ? 'Endpoint enabled.' : 'Endpoint disabled.'),
        onError: (err) =>
          toastError(
            'Failed to update webhook',
            err instanceof Error ? err.message : 'Unknown error'
          ),
      }
    )
  }

  const handleRotate = (endpoint: SystemWebhookEndpoint) => {
    rotateSecret.mutate(endpoint.id, {
      onSuccess: (data) => {
        setRevealedSecret(data.secret)
        success('Secret rotated', 'Copy the new signing secret now — it is shown only once.')
      },
      onError: (err) =>
        toastError('Failed to rotate secret', err instanceof Error ? err.message : 'Unknown error'),
    })
  }

  const handleTest = (endpoint: SystemWebhookEndpoint) => {
    testWebhook.mutate(endpoint.id, {
      onSuccess: () =>
        success('Test queued', `A signed test event was queued for ${endpoint.name}.`),
      onError: (err) =>
        toastError('Failed to queue test', err instanceof Error ? err.message : 'Unknown error'),
    })
  }

  const handleRevoke = (endpoint: SystemWebhookEndpoint) => {
    deleteWebhook.mutate(endpoint.id, {
      onSuccess: () => {
        setConfirmingDeleteId(null)
        success('Webhook revoked', 'The endpoint and its secret were deleted.')
      },
      onError: (err) =>
        toastError(
          'Failed to revoke webhook',
          err instanceof Error ? err.message : 'Unknown error'
        ),
    })
  }

  return (
    <div className="bubble space-y-5 p-6">
      <div className="flex items-center justify-between">
        <div className="flex items-center gap-3">
          <div className="w-10 h-10 rounded-xl bg-primary/10 flex items-center justify-center">
            <Webhook className="w-5 h-5 text-primary" />
          </div>
          <div>
            <h3 className="font-semibold text-base">System Webhooks</h3>
            <p className="text-xs text-muted-foreground">
              Signed platform events (jobs, recovery, alerts) delivered to admin-configured
              receivers. Metadata/link-local targets are blocked; private/internal receivers are
              allowed.
            </p>
          </div>
        </div>
        <button
          onClick={() => refetch()}
          className="p-1.5 rounded-lg hover:bg-accent transition-colors"
          aria-label="Refresh system webhooks"
        >
          <RefreshCw className={cn('w-4 h-4 text-muted-foreground', isLoading && 'animate-spin')} />
        </button>
      </div>

      {revealedSecret && (
        <div className="flex items-start gap-2.5 p-3 rounded-xl bg-amber-500/5 border border-amber-500/20 text-sm">
          <KeyRound className="w-4 h-4 shrink-0 mt-0.5 text-amber-400" />
          <div className="min-w-0 flex-1">
            <p className="font-medium text-amber-400">Signing secret — shown only once</p>
            <p className="font-mono text-xs break-all mt-1">{revealedSecret}</p>
          </div>
          <button
            onClick={() => setRevealedSecret(null)}
            className="text-xs text-muted-foreground hover:text-foreground shrink-0"
          >
            Dismiss
          </button>
        </div>
      )}

      {isLoading ? (
        <div className="space-y-2">
          <div className="h-16 bg-muted/50 rounded-xl animate-pulse" />
          <div className="h-16 bg-muted/50 rounded-xl animate-pulse" />
        </div>
      ) : isError ? (
        <div className="p-4 rounded-xl bg-red-500/5 border border-red-500/10 text-red-400 text-sm">
          Failed to load system webhooks.
        </div>
      ) : endpoints && endpoints.length > 0 ? (
        <div className="space-y-2">
          {endpoints.map((endpoint) => (
            <div
              key={endpoint.id}
              className="flex flex-col gap-3 p-3 rounded-xl bg-muted/30 border border-border/30"
            >
              <div className="flex items-start justify-between gap-3">
                <div className="min-w-0">
                  <p className="text-sm font-medium truncate">{endpoint.name}</p>
                  <p className="text-xs text-muted-foreground truncate">{endpoint.url}</p>
                  <div className="flex flex-wrap gap-1 mt-1.5">
                    {familyChips(endpoint).map((label) => (
                      <span
                        key={label}
                        className="px-1.5 py-0.5 rounded-md bg-background border border-border/40 text-[11px] text-muted-foreground"
                      >
                        {label}
                      </span>
                    ))}
                  </div>
                </div>
                <Switch
                  checked={endpoint.is_active}
                  onCheckedChange={(v) => handleToggleActive(endpoint, v)}
                  disabled={updateWebhook.isPending}
                  aria-label={`${endpoint.is_active ? 'Disable' : 'Enable'} ${endpoint.name}`}
                />
              </div>
              <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-muted-foreground">
                {endpoint.last_delivery_status === 'success' && (
                  <span className="flex items-center gap-1 text-emerald-400">
                    <CheckCircle2 className="w-3.5 h-3.5" /> Delivered
                    {endpoint.last_delivery_at
                      ? ` ${formatRelativeTime(endpoint.last_delivery_at)}`
                      : ''}
                  </span>
                )}
                {endpoint.last_delivery_status === 'failed' && (
                  <span className="flex items-center gap-1 text-red-400">
                    <AlertCircle className="w-3.5 h-3.5" />
                    Failed{endpoint.last_delivery_error ? `: ${endpoint.last_delivery_error}` : ''}
                  </span>
                )}
                {!endpoint.last_delivery_status && <span>No deliveries yet</span>}
              </div>
              <div className="flex flex-wrap items-center gap-2">
                <Button
                  variant="outline"
                  size="sm"
                  onClick={() => handleTest(endpoint)}
                  disabled={testWebhook.isPending}
                >
                  <Send className="w-3.5 h-3.5 mr-1.5" /> Send test
                </Button>
                <Button
                  variant="outline"
                  size="sm"
                  onClick={() => handleRotate(endpoint)}
                  disabled={rotateSecret.isPending}
                >
                  <KeyRound className="w-3.5 h-3.5 mr-1.5" /> Rotate secret
                </Button>
                {confirmingDeleteId === endpoint.id ? (
                  <>
                    <Button size="sm" variant="destructive" onClick={() => handleRevoke(endpoint)}>
                      Confirm revoke
                    </Button>
                    <Button size="sm" variant="ghost" onClick={() => setConfirmingDeleteId(null)}>
                      Cancel
                    </Button>
                  </>
                ) : (
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() => setConfirmingDeleteId(endpoint.id)}
                  >
                    <Trash2 className="w-3.5 h-3.5 mr-1.5" /> Revoke
                  </Button>
                )}
              </div>
            </div>
          ))}
        </div>
      ) : (
        <p className="text-sm text-muted-foreground">No system webhooks configured.</p>
      )}

      <div className="pt-2 border-t border-border/30 space-y-3">
        <p className="text-sm font-medium">New endpoint</p>
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
          <Input
            placeholder="Name (e.g. ops-chat)"
            value={name}
            onChange={(e) => setName(e.target.value)}
            className="h-9"
          />
          <Input
            placeholder="https://receiver.example/hook"
            value={url}
            onChange={(e) => setUrl(e.target.value)}
            className="h-9"
          />
        </div>
        <div className="flex flex-wrap gap-4">
          {FAMILIES.map((family) => (
            <label key={family.key} className="flex items-center gap-2 text-sm cursor-pointer">
              <input
                type="checkbox"
                checked={families[family.key]}
                onChange={(e) =>
                  setFamilies((prev) => ({ ...prev, [family.key]: e.target.checked }))
                }
                className="rounded"
              />
              {family.label}
            </label>
          ))}
        </div>
        <div className="flex items-center justify-end">
          <Button
            onClick={handleCreate}
            disabled={createWebhook.isPending || !name.trim() || !url.trim()}
            className="h-9"
          >
            {createWebhook.isPending ? <RefreshCw className="w-4 h-4 animate-spin" /> : null}
            <span className="ml-2">Create endpoint</span>
          </Button>
        </div>
      </div>
    </div>
  )
}
