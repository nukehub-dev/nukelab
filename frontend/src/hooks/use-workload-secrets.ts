// SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
// SPDX-License-Identifier: BSD-2-Clause

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { api, queryClient } from '../lib/api'
import { PERMISSIONS, useAuthStore } from '../stores/auth-store'
import type {
  CreateWorkloadSecretRequest,
  RotateWorkloadSecretRequest,
  WorkloadSecret,
  WorkloadSecretList,
} from '../types/workload-secret'

export const workloadSecretKeys = {
  owner: (ownerId: string | undefined) => ['workload-secrets', ownerId] as const,
  list: (ownerId: string | undefined) => ['workload-secrets', ownerId, 'list'] as const,
}

// Secret metadata is owner-scoped; drop it immediately on account changes.
useAuthStore.subscribe((state, previous) => {
  if (state.user?.id !== previous.user?.id) {
    const filters = { queryKey: workloadSecretKeys.owner(previous.user?.id) }
    void queryClient.cancelQueries(filters)
    queryClient.removeQueries(filters)
  }
})

function useCanReadSecrets() {
  return useAuthStore((state) => state.hasPermission(PERMISSIONS.JOBS_READ_OWN))
}

/** Metadata-only list; the caller gates fetching on capabilities.secrets_enabled. */
export function useWorkloadSecrets(enabled: boolean) {
  const ownerId = useAuthStore((state) => state.user?.id)
  const canRead = useCanReadSecrets()
  return useQuery<WorkloadSecretList>({
    queryKey: workloadSecretKeys.list(ownerId),
    queryFn: () => api.get<WorkloadSecretList>('/workload-secrets'),
    enabled: !!ownerId && canRead && enabled,
    retry: false,
    staleTime: 30_000,
  })
}

function useSecretMutation<TVariables>(
  mutationFn: (variables: TVariables) => Promise<WorkloadSecret>
) {
  const ownerId = useAuthStore((state) => state.user?.id)
  const client = useQueryClient()
  return useMutation<WorkloadSecret, Error, TVariables, { ownerId?: string }>({
    mutationFn: (variables) => {
      if (useAuthStore.getState().user?.id !== ownerId) {
        return Promise.reject(new Error('Account changed. Refresh the page.'))
      }
      return mutationFn(variables)
    },
    onMutate: () => ({ ownerId: useAuthStore.getState().user?.id }),
    onSettled: (_data, _error, _variables, context) => {
      if (!context?.ownerId || useAuthStore.getState().user?.id !== context.ownerId) return
      void client.invalidateQueries({ queryKey: workloadSecretKeys.list(context.ownerId) })
    },
  })
}

export function useCreateWorkloadSecret() {
  return useSecretMutation((request: CreateWorkloadSecretRequest) =>
    api.post<WorkloadSecret>('/workload-secrets', request)
  )
}

export function useRotateWorkloadSecret() {
  return useSecretMutation(
    ({ id, request }: { id: string; request: RotateWorkloadSecretRequest }) =>
      api.post<WorkloadSecret>(`/workload-secrets/${id}/rotate`, request)
  )
}

export function useRevokeWorkloadSecret() {
  return useSecretMutation((id: string) =>
    api.post<WorkloadSecret>(`/workload-secrets/${id}/revoke`, {})
  )
}
