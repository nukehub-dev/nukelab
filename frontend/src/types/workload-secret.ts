// SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
// SPDX-License-Identifier: BSD-2-Clause

/** Metadata-only workload secret. Values are write-only and never returned. */
export interface WorkloadSecret {
  id: string
  name: string
  environment_template_id: string | null
  status: string
  current_version: number
  created_at: string
  updated_at: string
}

export interface WorkloadSecretList {
  items: WorkloadSecret[]
}

export interface CreateWorkloadSecretRequest {
  name: string
  value: string
  environment_template_id?: string | null
}

export interface RotateWorkloadSecretRequest {
  value: string
}
