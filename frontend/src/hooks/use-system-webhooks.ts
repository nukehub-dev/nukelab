// SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
// SPDX-License-Identifier: BSD-2-Clause

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { api, queryClient } from '../lib/api'
import { useAuthStore } from '../stores/auth-store'

export interface SystemWebhookEndpoint {
  id: string
  name: string
  url: string
  notify_jobs: boolean
  notify_servers: boolean
  notify_recovery: boolean
  notify_alerts: boolean
  is_active: boolean
  last_delivery_at: string | null
  last_delivery_status: string | null
  last_delivery_error: string | null
  created_by: string | null
  created_at: string | null
  updated_at: string | null
}

export interface SystemWebhookSecretResponse {
  endpoint: SystemWebhookEndpoint
  secret: string
}

export interface SystemWebhookCreatePayload {
  name: string
  url: string
  notify_jobs: boolean
  notify_servers: boolean
  notify_recovery: boolean
  notify_alerts: boolean
  is_active: boolean
}

export const systemWebhookKeys = {
  all: ['admin-system-webhooks'] as const,
  owner: (ownerId: string | undefined) => [...systemWebhookKeys.all, ownerId] as const,
}

// The subscription outlives route mounts, including logout while another page is open.
useAuthStore.subscribe((state, previous) => {
  if (state.user?.id !== previous.user?.id) {
    const filters = { queryKey: systemWebhookKeys.owner(previous.user?.id) }
    void queryClient.cancelQueries(filters)
    queryClient.removeQueries(filters)
  }
})

export function useSystemWebhooks() {
  const ownerId = useAuthStore((state) => state.user?.id)
  const isAdmin = useAuthStore((state) => state.hasPermission('admin:access'))

  return useQuery({
    queryKey: systemWebhookKeys.owner(ownerId),
    queryFn: async () => {
      const response = await api.get<{ items: SystemWebhookEndpoint[]; total: number }>(
        '/admin/webhooks'
      )
      return response.items
    },
    enabled: !!ownerId && isAdmin,
    retry: false,
  })
}

export function useCreateSystemWebhook() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: (payload: SystemWebhookCreatePayload) =>
      api.post<SystemWebhookSecretResponse>('/admin/webhooks', payload),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: systemWebhookKeys.all }),
  })
}

export function useUpdateSystemWebhook() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: ({ id, payload }: { id: string; payload: Partial<SystemWebhookCreatePayload> }) =>
      api.patch<SystemWebhookEndpoint>(`/admin/webhooks/${id}`, payload),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: systemWebhookKeys.all }),
  })
}

export function useDeleteSystemWebhook() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: (id: string) => api.delete(`/admin/webhooks/${id}`),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: systemWebhookKeys.all }),
  })
}

export function useRotateSystemWebhookSecret() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: (id: string) =>
      api.post<SystemWebhookSecretResponse>(`/admin/webhooks/${id}/rotate-secret`, {}),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: systemWebhookKeys.all }),
  })
}

export function useTestSystemWebhook() {
  return useMutation({
    mutationFn: (id: string) => api.post(`/admin/webhooks/${id}/test`, {}),
  })
}
