// SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
// SPDX-License-Identifier: BSD-2-Clause

import {
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
  type InfiniteData,
} from '@tanstack/react-query'
import { api, ApiError, queryClient } from '../lib/api'
import {
  canCancelJob,
  disabledJobCapabilities,
  isJobActive,
  jobPollInterval,
} from '../lib/batch-job'
import { PERMISSIONS, useAuthStore } from '../stores/auth-store'
import type {
  CreateJobRequest,
  CreateJobScheduleRequest,
  CreateJobTemplateRequest,
  CreateJobSweepRequest,
  EligibleJobRevisionList,
  JobBulkCancelResponse,
  JobCapabilities,
  JobDetail,
  JobGroup,
  JobGroupCancelResponse,
  JobGroupList,
  JobListFilter,
  JobLogs,
  JobPage,
  JobSchedule,
  JobScheduleList,
  JobTemplate,
  JobTemplateList,
  ScheduleRunHistoryList,
} from '../types/batch-job'

export const jobKeys = {
  owner: (ownerId: string | undefined) => ['batch-jobs', ownerId] as const,
  capabilities: (ownerId: string | undefined) => ['batch-jobs', ownerId, 'capabilities'] as const,
  eligibleRevisions: (ownerId: string | undefined) =>
    ['batch-jobs', ownerId, 'eligible-revisions'] as const,
  lists: (ownerId: string | undefined) => ['batch-jobs', ownerId, 'list'] as const,
  list: (ownerId: string | undefined, filter: JobListFilter) =>
    ['batch-jobs', ownerId, 'list', filter] as const,
  detail: (ownerId: string | undefined, id: string | undefined) =>
    ['batch-jobs', ownerId, 'detail', id] as const,
  logs: (ownerId: string | undefined, id: string | undefined) =>
    ['batch-jobs', ownerId, 'logs', id] as const,
  groups: (ownerId: string | undefined) => ['batch-jobs', ownerId, 'groups'] as const,
  group: (ownerId: string | undefined, id: string | undefined) =>
    ['batch-jobs', ownerId, 'group', id] as const,
  schedules: (ownerId: string | undefined) => ['batch-jobs', ownerId, 'schedules'] as const,
  templates: (ownerId: string | undefined) => ['batch-jobs', ownerId, 'templates'] as const,
  template: (ownerId: string | undefined, id: string | undefined) =>
    ['batch-jobs', ownerId, 'template', id] as const,
  scheduleRuns: (ownerId: string | undefined, id: string | undefined) =>
    ['batch-jobs', ownerId, 'schedule-runs', id] as const,
}

// The subscription outlives route mounts, including logout while another page is open.
useAuthStore.subscribe((state, previous) => {
  if (state.user?.id !== previous.user?.id) {
    const filters = { queryKey: jobKeys.owner(previous.user?.id) }
    void queryClient.cancelQueries(filters)
    queryClient.removeQueries(filters)
  }
})

function hidden() {
  return typeof document !== 'undefined' && document.hidden
}

function unavailable(error: unknown) {
  return error instanceof ApiError && [403, 404, 503].includes(error.status)
}

function useCanReadJobs() {
  return useAuthStore((state) => state.hasPermission(PERMISSIONS.JOBS_READ_OWN))
}

function useCanWriteJobs() {
  return useAuthStore((state) => state.hasPermission(PERMISSIONS.JOBS_WRITE_OWN))
}

export function useJobCapabilities() {
  const ownerId = useAuthStore((state) => state.user?.id)
  const canRead = useCanReadJobs()
  return useQuery<JobCapabilities>({
    queryKey: jobKeys.capabilities(ownerId),
    queryFn: async () => {
      try {
        return await api.get<JobCapabilities>('/jobs/capabilities')
      } catch (error) {
        if (unavailable(error)) {
          return disabledJobCapabilities(
            error instanceof ApiError && error.status === 403
              ? 'permission_denied'
              : 'feature_disabled'
          )
        }
        throw error
      }
    },
    enabled: !!ownerId && canRead,
    retry: false,
    staleTime: 60_000,
    refetchOnWindowFocus: true,
  })
}

export function useEligibleJobRevisions(enabled: boolean) {
  const ownerId = useAuthStore((state) => state.user?.id)
  const canWrite = useCanWriteJobs()
  return useQuery<EligibleJobRevisionList>({
    queryKey: jobKeys.eligibleRevisions(ownerId),
    queryFn: () => api.get<EligibleJobRevisionList>('/jobs/eligible-revisions'),
    enabled: !!ownerId && canWrite && enabled,
    retry: false,
    staleTime: 30_000,
    refetchOnWindowFocus: true,
  })
}

export function useJobs(filter: JobListFilter, enabled: boolean) {
  const ownerId = useAuthStore((state) => state.user?.id)
  return useInfiniteQuery<
    JobPage,
    Error,
    InfiniteData<JobPage, string | null>,
    readonly unknown[],
    string | null
  >({
    queryKey: jobKeys.list(ownerId, filter),
    queryFn: ({ pageParam }) => {
      const params = new URLSearchParams({ state: filter, limit: '25' })
      if (pageParam) params.set('cursor', pageParam)
      return api.get<JobPage>(`/jobs?${params.toString()}`)
    },
    initialPageParam: null,
    getNextPageParam: (lastPage) => lastPage.next_cursor || undefined,
    enabled: !!ownerId && enabled,
    retry: false,
    refetchOnWindowFocus: true,
    refetchInterval: (query) => {
      if (unavailable(query.state.error)) return false
      const pages = query.state.data?.pages ?? []
      const active = pages.some((page) => page.items.some((item) => isJobActive(item.state)))
      return jobPollInterval(active, query.state.fetchFailureCount, hidden())
    },
  })
}

export function useJobDetail(id: string | undefined, enabled: boolean) {
  const ownerId = useAuthStore((state) => state.user?.id)
  return useQuery<JobDetail>({
    queryKey: jobKeys.detail(ownerId, id),
    queryFn: () => api.get<JobDetail>(`/jobs/${id}`),
    enabled: !!ownerId && !!id && enabled,
    retry: false,
    refetchOnWindowFocus: true,
    refetchInterval: (query) => {
      if (unavailable(query.state.error)) return false
      return jobPollInterval(
        !query.state.data || isJobActive(query.state.data.state),
        query.state.fetchFailureCount,
        hidden()
      )
    },
  })
}

/** Logs stay optional so the detail payload remains bounded. */
export function useJobLogs(id: string | undefined, enabled: boolean) {
  const ownerId = useAuthStore((state) => state.user?.id)
  return useQuery<JobLogs>({
    queryKey: jobKeys.logs(ownerId, id),
    queryFn: () => api.get<JobLogs>(`/jobs/${id}/logs`),
    enabled: !!ownerId && !!id && enabled,
    retry: false,
    staleTime: 10_000,
    refetchOnWindowFocus: true,
  })
}

interface CreateJobVariables {
  request: CreateJobRequest
  idempotencyKey: string
}

export function useCreateJob() {
  const ownerId = useAuthStore((state) => state.user?.id)
  const client = useQueryClient()
  return useMutation<JobDetail, Error, CreateJobVariables, { ownerId?: string }>({
    mutationFn: (variables) => {
      if (useAuthStore.getState().user?.id !== ownerId) {
        return Promise.reject(new Error('Account changed. Refresh the page.'))
      }
      return api.post<JobDetail>('/jobs', variables.request, {
        headers: { 'Idempotency-Key': variables.idempotencyKey },
      })
    },
    onMutate: () => ({ ownerId: useAuthStore.getState().user?.id }),
    onSuccess: (job, _variables, context) => {
      if (!context?.ownerId || useAuthStore.getState().user?.id !== context.ownerId) return
      client.setQueryData(jobKeys.detail(context.ownerId, job.id), job)
      void client.invalidateQueries({ queryKey: jobKeys.lists(context.ownerId) })
    },
  })
}

export function useJobGroups(enabled: boolean) {
  const ownerId = useAuthStore((state) => state.user?.id)
  const canRead = useCanReadJobs()
  return useQuery<JobGroupList>({
    queryKey: jobKeys.groups(ownerId),
    queryFn: () => api.get<JobGroupList>('/jobs/groups'),
    enabled: !!ownerId && canRead && enabled,
    retry: false,
    staleTime: 10_000,
    refetchInterval: (query) => {
      if (unavailable(query.state.error)) return false
      const active = (query.state.data?.items ?? []).some((group) => group.status === 'active')
      return jobPollInterval(active, query.state.fetchFailureCount, hidden())
    },
  })
}

export function useJobGroup(id: string | undefined, enabled: boolean) {
  const ownerId = useAuthStore((state) => state.user?.id)
  const canRead = useCanReadJobs()
  return useQuery<JobGroup>({
    queryKey: jobKeys.group(ownerId, id),
    queryFn: () => api.get<JobGroup>(`/jobs/groups/${id}`),
    enabled: !!ownerId && !!id && canRead && enabled,
    retry: false,
    staleTime: 10_000,
  })
}

interface CreateSweepVariables {
  request: CreateJobSweepRequest
  idempotencyKey: string
}

export function useCreateSweep() {
  const ownerId = useAuthStore((state) => state.user?.id)
  const client = useQueryClient()
  return useMutation<JobGroup, Error, CreateSweepVariables, { ownerId?: string }>({
    mutationFn: (variables) => {
      if (useAuthStore.getState().user?.id !== ownerId) {
        return Promise.reject(new Error('Account changed. Refresh the page.'))
      }
      return api.post<JobGroup>('/jobs/sweep', variables.request, {
        headers: { 'Idempotency-Key': variables.idempotencyKey },
      })
    },
    onMutate: () => ({ ownerId: useAuthStore.getState().user?.id }),
    onSuccess: (group, _variables, context) => {
      if (!context?.ownerId || useAuthStore.getState().user?.id !== context.ownerId) return
      client.setQueryData(jobKeys.group(context.ownerId, group.id), group)
      void client.invalidateQueries({ queryKey: jobKeys.groups(context.ownerId) })
      void client.invalidateQueries({ queryKey: jobKeys.lists(context.ownerId) })
    },
  })
}

export function useCancelJobGroup() {
  const ownerId = useAuthStore((state) => state.user?.id)
  const client = useQueryClient()
  return useMutation<JobGroupCancelResponse, Error, string, { ownerId?: string }>({
    mutationFn: (groupId) => {
      if (useAuthStore.getState().user?.id !== ownerId) {
        return Promise.reject(new Error('Account changed. Refresh the page.'))
      }
      return api.post<JobGroupCancelResponse>(`/jobs/groups/${groupId}/cancel`, {})
    },
    onMutate: () => ({ ownerId: useAuthStore.getState().user?.id }),
    onSettled: (_data, _error, groupId, context) => {
      if (!context?.ownerId || useAuthStore.getState().user?.id !== context.ownerId) return
      void client.invalidateQueries({ queryKey: jobKeys.group(context.ownerId, groupId) })
      void client.invalidateQueries({ queryKey: jobKeys.groups(context.ownerId) })
      void client.invalidateQueries({ queryKey: jobKeys.lists(context.ownerId) })
      void client.invalidateQueries({ queryKey: jobKeys.owner(context.ownerId) })
    },
  })
}

export function useBulkCancelJobs() {
  const ownerId = useAuthStore((state) => state.user?.id)
  const client = useQueryClient()
  return useMutation<JobBulkCancelResponse, Error, string[], { ownerId?: string }>({
    mutationFn: (jobIds) => {
      if (useAuthStore.getState().user?.id !== ownerId) {
        return Promise.reject(new Error('Account changed. Refresh the page.'))
      }
      const unique = [...new Set(jobIds)].slice(0, 50)
      return api.post<JobBulkCancelResponse>('/jobs/bulk-cancel', { job_ids: unique })
    },
    onMutate: () => ({ ownerId: useAuthStore.getState().user?.id }),
    onSettled: (_data, _error, _ids, context) => {
      if (!context?.ownerId || useAuthStore.getState().user?.id !== context.ownerId) return
      void client.invalidateQueries({ queryKey: jobKeys.lists(context.ownerId) })
      void client.invalidateQueries({ queryKey: jobKeys.owner(context.ownerId) })
    },
  })
}

export function useCancelJob() {
  const ownerId = useAuthStore((state) => state.user?.id)
  const client = useQueryClient()
  return useMutation<JobDetail, Error, JobDetail, { ownerId?: string }>({
    mutationFn: (job) => {
      if (useAuthStore.getState().user?.id !== ownerId) {
        return Promise.reject(new Error('Account changed. Refresh the page.'))
      }
      if (!canCancelJob(job)) {
        return Promise.reject(new Error('This job can no longer be cancelled.'))
      }
      return api.post<JobDetail>(`/jobs/${job.id}/cancel`, {})
    },
    onMutate: () => ({ ownerId: useAuthStore.getState().user?.id }),
    onSuccess: (job, _submitted, context) => {
      if (!context?.ownerId || useAuthStore.getState().user?.id !== context.ownerId) return
      client.setQueryData(jobKeys.detail(context.ownerId, job.id), job)
    },
    onSettled: (_data, _error, job, context) => {
      if (!context?.ownerId || useAuthStore.getState().user?.id !== context.ownerId) return
      void client.invalidateQueries({ queryKey: jobKeys.detail(context.ownerId, job.id) })
      void client.invalidateQueries({ queryKey: jobKeys.lists(context.ownerId) })
    },
  })
}

export function useJobSchedules(enabled: boolean) {
  const ownerId = useAuthStore((state) => state.user?.id)
  const canRead = useCanReadJobs()
  return useQuery<JobScheduleList>({
    queryKey: jobKeys.schedules(ownerId),
    queryFn: () => api.get<JobScheduleList>('/jobs/schedules'),
    enabled: !!ownerId && canRead && enabled,
    retry: false,
    staleTime: 30_000,
  })
}

export function useJobScheduleRuns(scheduleId: string | undefined, enabled: boolean) {
  const ownerId = useAuthStore((state) => state.user?.id)
  const canRead = useCanReadJobs()
  return useQuery<ScheduleRunHistoryList>({
    queryKey: jobKeys.scheduleRuns(ownerId, scheduleId),
    queryFn: () => api.get<ScheduleRunHistoryList>(`/jobs/schedules/${scheduleId}/runs`),
    enabled: !!ownerId && !!scheduleId && canRead && enabled,
    retry: false,
    staleTime: 30_000,
  })
}

export function useCreateJobSchedule() {
  const ownerId = useAuthStore((state) => state.user?.id)
  const client = useQueryClient()
  return useMutation<JobSchedule, Error, CreateJobScheduleRequest, { ownerId?: string }>({
    mutationFn: (request) => {
      if (useAuthStore.getState().user?.id !== ownerId) {
        return Promise.reject(new Error('Account changed. Refresh the page.'))
      }
      return api.post<JobSchedule>('/jobs/schedules', request)
    },
    onMutate: () => ({ ownerId: useAuthStore.getState().user?.id }),
    onSettled: (_data, _error, _request, context) => {
      if (!context?.ownerId || useAuthStore.getState().user?.id !== context.ownerId) return
      void client.invalidateQueries({ queryKey: jobKeys.schedules(context.ownerId) })
    },
  })
}

export function useDeleteJobSchedule() {
  const ownerId = useAuthStore((state) => state.user?.id)
  const client = useQueryClient()
  return useMutation<unknown, Error, string, { ownerId?: string }>({
    mutationFn: (scheduleId) => {
      if (useAuthStore.getState().user?.id !== ownerId) {
        return Promise.reject(new Error('Account changed. Refresh the page.'))
      }
      return api.delete(`/jobs/schedules/${scheduleId}`)
    },
    onMutate: () => ({ ownerId: useAuthStore.getState().user?.id }),
    onSettled: (_data, _error, scheduleId, context) => {
      if (!context?.ownerId || useAuthStore.getState().user?.id !== context.ownerId) return
      void client.invalidateQueries({ queryKey: jobKeys.schedules(context.ownerId) })
      void client.invalidateQueries({ queryKey: jobKeys.scheduleRuns(context.ownerId, scheduleId) })
    },
  })
}

export function useJobTemplates(enabled: boolean) {
  const ownerId = useAuthStore((state) => state.user?.id)
  const canRead = useCanReadJobs()
  return useQuery<JobTemplateList>({
    queryKey: jobKeys.templates(ownerId),
    queryFn: () => api.get<JobTemplateList>('/jobs/templates'),
    enabled: !!ownerId && canRead && enabled,
    retry: false,
    staleTime: 30_000,
  })
}

export function useCreateJobTemplate() {
  const ownerId = useAuthStore((state) => state.user?.id)
  const client = useQueryClient()
  return useMutation<JobTemplate, Error, CreateJobTemplateRequest, { ownerId?: string }>({
    mutationFn: (request) => {
      if (useAuthStore.getState().user?.id !== ownerId) {
        return Promise.reject(new Error('Account changed. Refresh the page.'))
      }
      return api.post<JobTemplate>('/jobs/templates', request)
    },
    onMutate: () => ({ ownerId: useAuthStore.getState().user?.id }),
    onSuccess: (template, _request, context) => {
      if (!context?.ownerId || useAuthStore.getState().user?.id !== context.ownerId) return
      client.setQueryData(jobKeys.template(context.ownerId, template.id), template)
    },
    onSettled: (_data, _error, _request, context) => {
      if (!context?.ownerId || useAuthStore.getState().user?.id !== context.ownerId) return
      void client.invalidateQueries({ queryKey: jobKeys.templates(context.ownerId) })
    },
  })
}

export function useDeleteJobTemplate() {
  const ownerId = useAuthStore((state) => state.user?.id)
  const client = useQueryClient()
  return useMutation<unknown, Error, string, { ownerId?: string }>({
    mutationFn: (templateId) => {
      if (useAuthStore.getState().user?.id !== ownerId) {
        return Promise.reject(new Error('Account changed. Refresh the page.'))
      }
      return api.delete(`/jobs/templates/${templateId}`)
    },
    onMutate: () => ({ ownerId: useAuthStore.getState().user?.id }),
    onSettled: (_data, _error, templateId, context) => {
      if (!context?.ownerId || useAuthStore.getState().user?.id !== context.ownerId) return
      void client.invalidateQueries({ queryKey: jobKeys.templates(context.ownerId) })
      void client.invalidateQueries({ queryKey: jobKeys.template(context.ownerId, templateId) })
    },
  })
}
