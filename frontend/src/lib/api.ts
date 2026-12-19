// SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
// SPDX-License-Identifier: BSD-2-Clause

import { QueryClient } from '@tanstack/react-query'
import { captureException } from './sentry'
import { isQueueId } from './server-queue'

const API_BASE = import.meta.env.VITE_API_URL || '/api'

export class ApiError extends Error {
  status: number
  retryAfter?: number
  code?: string
  field?: string
  queueId?: string

  constructor(message: string, status: number, retryAfter?: number) {
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.retryAfter = retryAfter
  }
}

export interface ApiRequestOptions {
  headers?: Record<string, string>
}

export const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: 1000 * 30,
      retry: (failureCount, error) => {
        // Don't retry on 401 unauthorized or 429 rate limited
        if (error instanceof ApiError) {
          if (error.status === 401 || error.status === 429) {
            return false
          }
        }
        return failureCount < 2
      },
      refetchOnWindowFocus: false,
    },
  },
})

function getAccessToken(): string {
  return localStorage.getItem('nukelab-token') || ''
}

function getRefreshToken(): string {
  return localStorage.getItem('nukelab-refresh') || ''
}

export function setTokens(access: string, refresh: string) {
  localStorage.setItem('nukelab-token', access)
  localStorage.setItem('nukelab-refresh', refresh)
  // Host-only cookie (no Domain attribute) so it is valid on any host;
  // a hard-coded domain is rejected by browsers on other origins.
  document.cookie = `nukelab_token=${access}; path=/; SameSite=Lax`
}

function clearTokens() {
  localStorage.removeItem('nukelab-token')
  localStorage.removeItem('nukelab-refresh')
  document.cookie = 'nukelab_token=; path=/; expires=Thu, 01 Jan 1970 00:00:00 GMT'
}

function redirectToLogin() {
  if (window.location.pathname !== '/login') {
    window.location.href = '/login'
  }
}

let isRefreshing = false
let refreshPromise: Promise<boolean> | null = null

async function doRefresh(): Promise<boolean> {
  const refreshToken = getRefreshToken()
  if (!refreshToken) return false

  try {
    const response = await fetch(`${API_BASE}/auth/refresh`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ refresh_token: refreshToken }),
    })

    if (!response.ok) {
      clearTokens()
      return false
    }

    const data = await response.json()
    setTokens(data.access_token, data.refresh_token)
    return true
  } catch {
    clearTokens()
    return false
  }
}

export async function refreshAccessToken(): Promise<boolean> {
  if (isRefreshing && refreshPromise) {
    return refreshPromise
  }

  isRefreshing = true
  refreshPromise = doRefresh().finally(() => {
    isRefreshing = false
    refreshPromise = null
  })

  return refreshPromise
}

async function parseJson<T>(response: Response): Promise<T> {
  const text = await response.text()
  return text ? JSON.parse(text) : (undefined as T)
}

function extractErrorDetail(body: unknown, fallback: string): string {
  if (body && typeof body === 'object') {
    const { detail, message } = body as { detail?: unknown; message?: unknown }
    if (typeof detail === 'string' && detail) return detail
    if (detail && typeof detail === 'object' && 'code' in detail) {
      const messages: Record<string, string> = {
        request_already_exists: 'A server or waiting request already uses this name.',
        launch_in_progress: 'Launch is already in progress. Refresh the request to see its status.',
        configuration_changed:
          'The selected configuration changed. Review your selections and submit again.',
        permission_revoked: 'You no longer have permission for this request.',
        volume_busy: 'A selected volume is busy. Try again when its operation finishes.',
        quota_exceeded: 'This request exceeds your current quota.',
        insufficient_credits: 'You do not have enough credits to start this server.',
        queue_limit_exceeded: 'The waiting request limit has been reached. Try again later.',
        revision_unavailable: 'The selected environment revision is unavailable.',
        artifact_missing: 'A required environment image is unavailable.',
        artifact_unavailable: 'A required environment image is unavailable.',
        upload_too_large: 'This file exceeds the maximum upload size.',
        volume_quota_exceeded: 'This file exceeds the remaining space on the volume.',
        folder_download_too_large: 'This folder exceeds the maximum download size or entry count.',
        unsafe_archive_path:
          'This folder contains a link outside the volume and cannot be downloaded as an archive.',
        invalid_filename: 'This file name cannot be used.',
        destination_not_directory: 'The destination is not a folder.',
        destination_is_directory: 'A folder with this name already exists.',
        not_a_directory: 'This path is not a folder.',
        recovery_required:
          'The launch outcome needs operator verification. Check its status before submitting again.',
      }
      return messages[String(detail.code)] ?? fallback
    }
    // FastAPI validation errors arrive as a list of { loc, msg, type } objects.
    if (Array.isArray(detail) && detail.length > 0) {
      return detail
        .map((item) =>
          item && typeof item === 'object' && 'msg' in item ? String(item.msg) : String(item)
        )
        .join('; ')
    }
    if (typeof message === 'string' && message) return message
  }
  return fallback
}

async function apiFetch<T>(path: string, options: RequestInit = {}): Promise<T> {
  const makeRequest = (token: string): Promise<Response> =>
    fetch(`${API_BASE}${path}`, {
      ...options,
      headers: {
        Authorization: `Bearer ${token}`,
        'Content-Type': 'application/json',
        ...options.headers,
      },
    })

  // First attempt
  let response = await makeRequest(getAccessToken())

  // If 401, try to refresh and retry once
  if (response.status === 401) {
    const refreshed = await refreshAccessToken()
    if (refreshed) {
      response = await makeRequest(getAccessToken())
    } else {
      redirectToLogin()
      throw new Error('Session expired. Please log in again.')
    }
  }

  if (!response.ok) {
    // Try to get detailed error message from response body
    let detail = response.statusText
    let retryAfter: number | undefined
    let code: string | undefined
    let field: string | undefined
    let queueId: string | undefined
    try {
      const body = await response.json()
      detail = extractErrorDetail(body, response.statusText)
      if (body?.detail && typeof body.detail === 'object') {
        code = typeof body.detail.code === 'string' ? body.detail.code : undefined
        field = typeof body.detail.field === 'string' ? body.detail.field : undefined
        queueId = isQueueId(body.detail.queue_id) ? body.detail.queue_id : undefined
      }
      if (response.status === 429 && body.retry_after) {
        retryAfter = body.retry_after
        detail = `${detail} Retry in ${body.retry_after}s.`
      }
    } catch {
      // ignore JSON parse errors
    }
    const error = new ApiError(detail, response.status, retryAfter)
    error.code = code
    error.field = field
    error.queueId = queueId
    // Capture server errors (5xx) in Sentry
    if (response.status >= 500) {
      captureException(error, {
        tags: { api_endpoint: path, api_status: String(response.status) },
        extra: { response_detail: detail },
      })
    }
    throw error
  }

  return parseJson<T>(response)
}

export const api = {
  async get<T>(path: string): Promise<T> {
    return apiFetch<T>(path)
  },

  async post<T>(path: string, data: unknown, options: ApiRequestOptions = {}): Promise<T> {
    return apiFetch<T>(path, {
      method: 'POST',
      body: JSON.stringify(data),
      headers: options.headers,
    })
  },

  async put<T>(path: string, data: unknown): Promise<T> {
    return apiFetch<T>(path, {
      method: 'PUT',
      body: JSON.stringify(data),
    })
  },

  async patch<T>(path: string, data: unknown): Promise<T> {
    return apiFetch<T>(path, {
      method: 'PATCH',
      body: JSON.stringify(data),
    })
  },

  async delete<T>(
    path: string,
    queryParams?: Record<string, string>,
    options?: { body?: unknown }
  ): Promise<T> {
    const queryString = queryParams ? '?' + new URLSearchParams(queryParams).toString() : ''
    return apiFetch<T>(path + queryString, {
      method: 'DELETE',
      body: options?.body !== undefined ? JSON.stringify(options.body) : undefined,
    })
  },

  async upload<T>(path: string, formData: FormData): Promise<T> {
    const makeRequest = (token: string): Promise<Response> =>
      fetch(`${API_BASE}${path}`, {
        method: 'POST',
        headers: {
          Authorization: `Bearer ${token}`,
        },
        body: formData,
      })

    let response = await makeRequest(getAccessToken())
    if (response.status === 401) {
      const refreshed = await refreshAccessToken()
      if (refreshed) {
        response = await makeRequest(getAccessToken())
      } else {
        redirectToLogin()
        throw new Error('Session expired. Please log in again.')
      }
    }

    if (!response.ok) {
      let detail = response.statusText
      let code: string | undefined
      let field: string | undefined
      try {
        const body = await response.json()
        detail = extractErrorDetail(body, response.statusText)
        if (body?.detail && typeof body.detail === 'object') {
          code = typeof body.detail.code === 'string' ? body.detail.code : undefined
          field = typeof body.detail.field === 'string' ? body.detail.field : undefined
        }
      } catch {
        // ignore JSON parse errors
      }
      const error = new ApiError(detail, response.status)
      error.code = code
      error.field = field
      if (response.status >= 500) {
        captureException(error, {
          tags: { api_endpoint: path, api_status: String(response.status) },
          extra: { response_detail: detail },
        })
      }
      throw error
    }

    return parseJson<T>(response)
  },

  async download(path: string, filename?: string): Promise<void> {
    const response = await fetch(`${API_BASE}${path}`, {
      headers: {
        Authorization: `Bearer ${getAccessToken()}`,
      },
    })

    if (response.status === 401) {
      const refreshed = await refreshAccessToken()
      if (refreshed) {
        return this.download(path, filename)
      }
      redirectToLogin()
      throw new Error('Session expired. Please log in again.')
    }

    if (!response.ok) {
      let detail = response.statusText
      let retryAfter: number | undefined
      let code: string | undefined
      try {
        const body = await response.json()
        detail = extractErrorDetail(body, response.statusText)
        if (body?.detail && typeof body.detail === 'object') {
          code = typeof body.detail.code === 'string' ? body.detail.code : undefined
        }
        if (response.status === 429 && body.retry_after) {
          retryAfter = body.retry_after
          detail = `${detail} Retry in ${body.retry_after}s.`
        }
      } catch {
        // ignore
      }
      const error = new ApiError(detail, response.status, retryAfter)
      error.code = code
      // Capture server errors (5xx) in Sentry
      if (response.status >= 500) {
        captureException(error, {
          tags: { api_endpoint: path, api_status: String(response.status) },
          extra: { response_detail: detail },
        })
      }
      throw error
    }

    const blob = await response.blob()
    const url = window.URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = filename || 'download'
    document.body.appendChild(a)
    a.click()
    document.body.removeChild(a)
    window.URL.revokeObjectURL(url)
  },
}
