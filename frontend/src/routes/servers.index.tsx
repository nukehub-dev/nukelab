// SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
// SPDX-License-Identifier: BSD-2-Clause

import { createFileRoute, Link } from '@tanstack/react-router'
import {
  Server,
  Activity,
  Cpu,
  MemoryStick,
  Play,
  Pause,
  Square,
  RotateCcw,
  Trash2,
  ExternalLink,
  Eye,
  HardDrive,
  Plus,
  X,
  Pencil,
  Calendar,
  AlertTriangle,
  Clock,
  Import,
} from 'lucide-react'
import { Tooltip } from '../components/ui/tooltip'
import { Checkbox } from '../components/ui/checkbox'
import { useState, useEffect, useRef, useMemo, useCallback } from 'react'
import {
  type ColumnDef,
  type SortingState,
  type ColumnFiltersState,
  type VisibilityState,
} from '@tanstack/react-table'
import { ResourcePageLayout } from '../components/layout/resource-page-layout'
import { DataTable } from '../components/data/data-table'
import { EmptyState } from '../components/feedback/empty-state'
import { StatusBadge } from '../components/data/status-badge'
import { useServers, useServerActions, useBulkServerActions } from '../hooks/use-servers'
import { saveOnboardingPatch } from '../hooks/use-onboarding'
import { useReasonDialog } from '../hooks/use-reason-dialog'
import { useEnvironments } from '../hooks/use-environments'
import { usePlans } from '../hooks/use-plans'
import { isServerPlan } from '../lib/plan-availability'
import { useVolumes } from '../hooks/use-volumes'
import { useDataTable } from '../hooks/use-data-table'
import { useAuthStore, PERMISSIONS } from '../stores/auth-store'
import { isQueuedServer, parseQueueSearch } from '../lib/server-queue'
import { useQueueCapabilities } from '../hooks/use-server-queue'
import { ServerQueuePanel } from '../components/server/server-queue-panel'
import { formatDate, formatBytes, formatPlanResource, parseMemoryString, cn } from '../lib/utils'
import type { Server as ServerType } from '../types/api'
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogDescription,
  DialogFooter,
  DialogClose,
} from '../components/ui/dialog'
import { Input } from '../components/ui/input'
import { Label } from '../components/ui/label'
import { Button } from '../components/ui/button'
import { Select, SelectItem } from '../components/ui/select'
import { useConfirmDialog } from '../components/ui/confirm-dialog'
import { ScheduleDialog } from '../components/server/schedule-dialog'
import { DeployServerDialog } from '../components/server/deploy-server-dialog'
import { RecreateServerDialog } from '../components/server/recreate-server-dialog'
import { EnvironmentRecoveryNotice } from '../components/server/server-provenance-panel'
import { artifactRecoveryInfo, buildRecoveryDeployPrefill } from '../lib/server-provenance'
import { useProvenanceCapabilities } from '../hooks/use-server-provenance'

export const Route = createFileRoute('/servers/')({
  component: ServersPage,
  validateSearch: parseQueueSearch,
})

function ServersPage() {
  const search = Route.useSearch()
  const navigate = Route.useNavigate()
  const capabilities = useQueueCapabilities()
  const provenanceCapabilities = useProvenanceCapabilities()
  const canRecreate = useAuthStore((state) => state.hasPermission(PERMISSIONS.SERVERS_WRITE_OWN))
  const canImportEnvironment = canRecreate && provenanceCapabilities.data?.enabled === true
  const [importOpen, setImportOpen] = useState(false)
  const canReadQueue = useAuthStore((state) => state.hasPermission(PERMISSIONS.SERVERS_READ_OWN))
  const queueEnabled = canReadQueue && capabilities.data?.enabled === true
  const viewingQueue = search.tab === 'queue' && queueEnabled
  const { confirm, dialog } = useConfirmDialog()
  const { data: servers = [], isLoading, isError, error } = useServers()
  const {
    createServer,
    updateServer,
    startServer,
    stopServer,
    restartServer,
    pauseServer,
    resumeServer,
    deleteServer,
    isOperationPending,
  } = useServerActions()
  const { bulkAction } = useBulkServerActions()
  const { prompt, dialog: reasonDialog } = useReasonDialog()
  const { data: envData, isPending: environmentsLoading } = useEnvironments({
    is_active: true,
    limit: 100,
  })
  const { data: plansData, isPending: plansLoading } = usePlans({ is_active: true, limit: 100 })
  const { data: volumesData } = useVolumes()
  const user = useAuthStore((state) => state.user)
  const canAccessAdmin = useAuthStore((state) => state.hasPermission(PERMISSIONS.ADMIN_ACCESS))

  const {
    state: tableState,
    setPage,
    setLimit,
    setSearch,
    setFilter,
  } = useDataTable({ defaultLimit: 10 })

  const [sorting, setSorting] = useState<SortingState>([])
  const [rowSelection, setRowSelection] = useState<Record<string, boolean>>({})
  const [columnFilters, setColumnFilters] = useState<ColumnFiltersState>([])
  const [columnVisibility, setColumnVisibility] = useState<VisibilityState>({})

  // Sync React Table column filters with client-side filter state
  const prevColumnFiltersRef = useRef<ColumnFiltersState>([])
  useEffect(() => {
    const currentIds = new Set(columnFilters.map((f) => f.id))

    columnFilters.forEach((filter) => {
      if (filter.value !== undefined && filter.value !== null) {
        setFilter(filter.id, String(filter.value))
      }
    })

    prevColumnFiltersRef.current.forEach((filter) => {
      if (!currentIds.has(filter.id)) {
        setFilter(filter.id, null)
      }
    })

    prevColumnFiltersRef.current = columnFilters
  }, [columnFilters, setFilter])

  interface VolumeMountForm {
    volume_id: string
    mount_path: string
    mode: 'read_write' | 'read_only'
    max_size_gb: number
  }

  const [dialogOpen, setDialogOpen] = useState(false)
  const [recoveryDialogOpen, setRecoveryDialogOpen] = useState(false)
  const [dismissedRecovery, setDismissedRecovery] = useState<unknown>(null)

  // Edit dialog state
  const [editDialogOpen, setEditDialogOpen] = useState(false)
  const [editServerId, setEditServerId] = useState<string | null>(null)
  const [editForm, setEditForm] = useState({
    name: '',
    plan_id: '',
    environment_id: '',
  })
  const [editVolumeMounts, setEditVolumeMounts] = useState<VolumeMountForm[]>([
    { volume_id: '', mount_path: '', mode: 'read_write', max_size_gb: 10 },
  ])
  const [editVisibleError, setEditVisibleError] = useState<string | null>(null)

  useEffect(() => {
    if (updateServer.error) {
      queueMicrotask(() => setEditVisibleError(updateServer.error.message))
    }
  }, [updateServer.error])

  const openEditDialog = useCallback(
    (server: ServerType) => {
      setEditVisibleError(null)
      setEditServerId(server.id)
      setEditForm({
        name: server.name,
        plan_id: server.plan_id || '',
        environment_id: server.environment_id || '',
      })
      if (server.volume_mounts && server.volume_mounts.length > 0) {
        setEditVolumeMounts(
          server.volume_mounts.map((m) => ({
            volume_id: m.volume_id,
            mount_path: m.mount_path,
            mode: m.mode,
            max_size_gb: m.volume?.max_size_bytes
              ? Math.round(m.volume.max_size_bytes / (1024 * 1024 * 1024))
              : 10,
          }))
        )
      } else {
        setEditVolumeMounts([
          {
            volume_id: server.volume_id || '',
            mount_path: server.volume_mode ? `/home/${user?.username || 'user'}` : '',
            mode: (server.volume_mode as 'read_write' | 'read_only') || 'read_write',
            max_size_gb: 10,
          },
        ])
      }
      setEditDialogOpen(true)
    },
    [user?.username]
  )

  const handleEdit = (e: React.FormEvent) => {
    e.preventDefault()
    setEditVisibleError(null)
    if (!editServerId) return

    const mounts = editVolumeMounts.map((m, idx) => ({
      volume_id: m.volume_id,
      mount_path:
        idx === 0 && !m.mount_path ? `/home/${user?.username || 'user'}` : m.mount_path || '/data',
      mode: m.mode,
      max_size_bytes: !m.volume_id ? m.max_size_gb * 1024 * 1024 * 1024 : undefined,
    }))

    updateServer.mutate(
      {
        serverId: editServerId,
        data: {
          name: editForm.name,
          plan_id: editForm.plan_id || undefined,
          environment_id: editForm.environment_id || undefined,
          volume_mounts: mounts.length > 0 ? mounts : undefined,
        },
      },
      {
        onSuccess: () => {
          setEditDialogOpen(false)
          setEditServerId(null)
        },
      }
    )
  }

  const addEditVolumeMount = () => {
    setEditVolumeMounts((prev) => [
      ...prev,
      { volume_id: '', mount_path: '/data', mode: 'read_write', max_size_gb: 10 },
    ])
  }

  const removeEditVolumeMount = (index: number) => {
    setEditVolumeMounts((prev) => prev.filter((_, i) => i !== index))
  }

  const updateEditVolumeMount = (
    index: number,
    field: keyof VolumeMountForm,
    value: string | number
  ) => {
    setEditVolumeMounts((prev) => prev.map((m, i) => (i === index ? { ...m, [field]: value } : m)))
  }

  // Schedule dialog state
  const [scheduleDialogOpen, setScheduleDialogOpen] = useState(false)
  const [scheduleServerId, setScheduleServerId] = useState<string | null>(null)
  const openScheduleDialog = (server: ServerType) => {
    setScheduleServerId(server.id)
    setScheduleDialogOpen(true)
  }

  const environments = envData?.data || []
  const plans = (plansData?.data || []).filter(isServerPlan)
  const volumes = volumesData || []
  const catalogSettled = !environmentsLoading && !plansLoading
  // Admins see the full catalog; normal users only receive plans/environments
  // already filtered for their access, including direct/workspace grants.
  const catalogReady = canAccessAdmin
    ? plans.some(
        (plan) =>
          plan.is_active && (plan.is_public || (plan.visible_to_roles || []).includes('user'))
      ) && environments.some((env) => env.is_active && env.is_public)
    : plans.some((plan) => plan.is_active) && environments.some((env) => env.is_active)

  // Pre-fill deploy dialog with saved defaults
  const defaultPlanId = user?.preferences?.default_plan as string | undefined
  const defaultEnvironmentId = user?.preferences?.default_environment as string | undefined

  useEffect(() => {
    // Handle navigation from other pages via Alt+N shortcut
    if (sessionStorage.getItem('nukelab-new-server') === 'true') {
      sessionStorage.removeItem('nukelab-new-server')
      queueMicrotask(() => setDialogOpen(true))
    }
  }, [])

  useEffect(() => {
    const handleNewServer = () => {
      setDialogOpen(true)
    }
    window.addEventListener('new-server', handleNewServer)
    return () => window.removeEventListener('new-server', handleNewServer)
  }, [])

  // Deep link from the dashboard first-run card: open the deploy dialog once,
  // then strip the flag so closing or refreshing does not reopen it.
  useEffect(() => {
    if (search.deploy !== true) return
    const { deploy: _deploy, ...queueSearch } = search
    queueMicrotask(() => setDialogOpen(true))
    void navigate({ search: queueSearch, replace: true })
  }, [search, navigate])

  // Filter to only current user's servers
  const myServers = servers.filter((server) => !user || server.user_id === user.id)

  const recoveryCandidates = [
    { error: startServer.error, serverId: startServer.variables?.serverId },
    { error: restartServer.error, serverId: restartServer.variables?.serverId },
  ]
  const recoveryFailure = recoveryCandidates.find(
    (candidate) =>
      candidate.serverId &&
      artifactRecoveryInfo(candidate.error) &&
      servers.some((server) => server.id === candidate.serverId)
  )
  const recoveryError = recoveryFailure?.error ?? null
  const recoveryServer =
    (recoveryFailure?.serverId &&
      servers.find((server) => server.id === recoveryFailure.serverId)) ||
    null
  const recoveryInfo = artifactRecoveryInfo(recoveryError)
  const recoveryPrefill =
    recoveryInfo && recoveryServer
      ? buildRecoveryDeployPrefill({
          recovery: recoveryInfo.recovery,
          server: recoveryServer,
          plans,
          environments,
          volumes,
        })
      : null
  const showRecovery = Boolean(
    !viewingQueue && recoveryInfo && recoveryServer && dismissedRecovery !== recoveryError
  )

  // Client-side filtering and sorting
  const filteredServers = myServers.filter((server) => {
    let matches = true

    if (tableState.search) {
      const search = tableState.search.toLowerCase()
      matches =
        matches &&
        (server.name.toLowerCase().includes(search) || server.status.toLowerCase().includes(search))
    }

    // Filter by status
    const statusFilter = tableState.filters.status
    if (statusFilter && server.status !== statusFilter) {
      matches = false
    }

    return matches
  })

  const sortedServers = [...filteredServers].sort((a, b) => {
    if (sorting.length === 0) return 0
    const sort = sorting[0]
    const aVal = a[sort.id as keyof ServerType]
    const bVal = b[sort.id as keyof ServerType]
    if (aVal == null || bVal == null) return 0
    if (aVal < bVal) return sort.desc ? 1 : -1
    if (aVal > bVal) return sort.desc ? -1 : 1
    return 0
  })

  // Client-side pagination
  const pageCount = Math.ceil(sortedServers.length / tableState.limit) || 1
  const paginatedServers = sortedServers.slice(
    (tableState.page - 1) * tableState.limit,
    tableState.page * tableState.limit
  )

  const columns = useMemo<ColumnDef<ServerType>[]>(
    () => [
      {
        id: 'select',
        header: ({ table }) => (
          <Checkbox
            checked={table.getIsAllPageRowsSelected()}
            onChange={(checked) => table.toggleAllPageRowsSelected(checked)}
          />
        ),
        cell: ({ row }) => (
          <Checkbox
            checked={row.getIsSelected()}
            onChange={(checked) => row.toggleSelected(checked)}
          />
        ),
        enableSorting: false,
        size: 40,
      },
      {
        accessorKey: 'name',
        header: 'Name',
        cell: ({ row }) => <div className="font-medium">{row.getValue('name')}</div>,
      },
      {
        accessorKey: 'status',
        header: 'Status',
        cell: ({ row }) => {
          const status = row.getValue('status') as string
          return (
            <StatusBadge
              status={status as 'running' | 'paused' | 'stopped' | 'pending' | 'error'}
              pulse={status === 'running'}
            />
          )
        },
      },
      {
        accessorKey: 'external_url',
        header: 'URL',
        cell: ({ row }) => {
          const server = row.original
          const url = row.getValue('external_url') as string
          if (!url) return <span className="text-muted-foreground">—</span>

          const gatewayUrl = server.username ? `/user/${server.username}/${server.name}` : url

          const handleOpen = async (e: React.MouseEvent) => {
            e.preventDefault()
            let shouldOpen = true
            if (server.status !== 'running') {
              try {
                await startServer.mutateAsync({ serverId: server.id })
              } catch {
                shouldOpen = false
              }
            } else if (server.user_id !== user?.id) {
              const reason = await prompt({
                description: `You are about to open a server owned by ${server.username || 'another user'}. Please provide a reason.`,
                actionLabel: 'Open',
              })
              if (reason === null) shouldOpen = false
            }
            if (!shouldOpen) return
            // Open synchronously inside the user gesture to avoid popup blockers.
            const newWindow = window.open('about:blank', '_blank')
            if (!newWindow) return
            try {
              newWindow.opener = null
            } catch {
              // ignore
            }
            newWindow.location.href = gatewayUrl
          }

          const anyPending = isOperationPending(server.id)

          return (
            <button
              onClick={handleOpen}
              disabled={anyPending}
              className="inline-flex items-center gap-1 text-primary hover:underline disabled:opacity-50"
            >
              <ExternalLink className="w-3.5 h-3.5" />
              {isOperationPending(server.id, 'start')
                ? 'Starting...'
                : server.status !== 'running'
                  ? 'Start & Open'
                  : 'Open'}
            </button>
          )
        },
      },
      {
        accessorKey: 'created_at',
        header: 'Created',
        cell: ({ row }) => formatDate(row.getValue('created_at') as string),
      },
      {
        id: 'actions',
        header: 'Actions',
        cell: ({ row }) => {
          const server = row.original
          return (
            <div className="flex items-center gap-1">
              <Tooltip content="View Details">
                <Link
                  aria-label="View Details"
                  to="/servers/$serverId"
                  params={{ serverId: server.id }}
                  className="p-1.5 rounded-lg hover:bg-primary/10 text-primary transition-colors inline-flex"
                >
                  <Eye className="w-4 h-4" />
                </Link>
              </Tooltip>
              <Tooltip content="Edit Server">
                <button
                  aria-label="Edit Server"
                  onClick={() => openEditDialog(server)}
                  className="p-1.5 rounded-lg hover:bg-primary/10 text-primary transition-all duration-100 inline-flex hover:-translate-y-[1px] active:translate-y-[1px]"
                >
                  <Pencil className="w-4 h-4" />
                </button>
              </Tooltip>
              <Tooltip content="Schedules">
                <button
                  aria-label="Schedules"
                  onClick={() => openScheduleDialog(server)}
                  className="p-1.5 rounded-lg hover:bg-primary/10 text-primary transition-all duration-100 inline-flex hover:-translate-y-[1px] active:translate-y-[1px]"
                >
                  <Calendar className="w-4 h-4" />
                </button>
              </Tooltip>
              {server.status === 'stopped' && (
                <Tooltip content={isOperationPending(server.id, 'start') ? 'Starting...' : 'Start'}>
                  <button
                    aria-label="Start"
                    onClick={() => startServer.mutate({ serverId: server.id })}
                    disabled={isOperationPending(server.id, 'start')}
                    className="p-1.5 rounded-lg hover:bg-emerald-500/10 text-emerald-400 transition-all duration-100 inline-flex disabled:opacity-50 disabled:cursor-not-allowed hover:-translate-y-[1px] active:translate-y-[1px]"
                  >
                    {isOperationPending(server.id, 'start') ? (
                      <RotateCcw className="w-4 h-4 animate-spin" />
                    ) : (
                      <Play className="w-4 h-4" />
                    )}
                  </button>
                </Tooltip>
              )}
              {server.status === 'running' && (
                <>
                  <Tooltip
                    content={isOperationPending(server.id, 'pause') ? 'Pausing...' : 'Pause'}
                  >
                    <button
                      aria-label="Pause"
                      onClick={() => pauseServer.mutate({ serverId: server.id })}
                      disabled={isOperationPending(server.id, 'pause')}
                      className="p-1.5 rounded-lg hover:bg-amber-500/10 text-amber-400 transition-all duration-100 inline-flex disabled:opacity-50 disabled:cursor-not-allowed hover:-translate-y-[1px] active:translate-y-[1px]"
                    >
                      {isOperationPending(server.id, 'pause') ? (
                        <RotateCcw className="w-4 h-4 animate-spin" />
                      ) : (
                        <Pause className="w-4 h-4" />
                      )}
                    </button>
                  </Tooltip>
                  <Tooltip content={isOperationPending(server.id, 'stop') ? 'Stopping...' : 'Stop'}>
                    <button
                      aria-label="Stop"
                      onClick={() => stopServer.mutate({ serverId: server.id })}
                      disabled={isOperationPending(server.id, 'stop')}
                      className="p-1.5 rounded-lg hover:bg-amber-500/10 text-amber-400 transition-all duration-100 inline-flex disabled:opacity-50 disabled:cursor-not-allowed hover:-translate-y-[1px] active:translate-y-[1px]"
                    >
                      {isOperationPending(server.id, 'stop') ? (
                        <RotateCcw className="w-4 h-4 animate-spin" />
                      ) : (
                        <Square className="w-4 h-4" />
                      )}
                    </button>
                  </Tooltip>
                  <Tooltip
                    content={isOperationPending(server.id, 'restart') ? 'Restarting...' : 'Restart'}
                  >
                    <button
                      aria-label="Restart"
                      onClick={() => restartServer.mutate({ serverId: server.id })}
                      disabled={isOperationPending(server.id, 'restart')}
                      className="p-1.5 rounded-lg hover:bg-primary/10 text-primary transition-all duration-100 inline-flex disabled:opacity-50 disabled:cursor-not-allowed hover:-translate-y-[1px] active:translate-y-[1px]"
                    >
                      {isOperationPending(server.id, 'restart') ? (
                        <RotateCcw className="w-4 h-4 animate-spin" />
                      ) : (
                        <RotateCcw className="w-4 h-4" />
                      )}
                    </button>
                  </Tooltip>
                </>
              )}
              {server.status === 'paused' && (
                <>
                  <Tooltip
                    content={isOperationPending(server.id, 'resume') ? 'Resuming...' : 'Resume'}
                  >
                    <button
                      aria-label="Resume"
                      onClick={() => resumeServer.mutate({ serverId: server.id })}
                      disabled={isOperationPending(server.id, 'resume')}
                      className="p-1.5 rounded-lg hover:bg-emerald-500/10 text-emerald-400 transition-all duration-100 inline-flex disabled:opacity-50 disabled:cursor-not-allowed hover:-translate-y-[1px] active:translate-y-[1px]"
                    >
                      {isOperationPending(server.id, 'resume') ? (
                        <RotateCcw className="w-4 h-4 animate-spin" />
                      ) : (
                        <Play className="w-4 h-4" />
                      )}
                    </button>
                  </Tooltip>
                  <Tooltip content={isOperationPending(server.id, 'stop') ? 'Stopping...' : 'Stop'}>
                    <button
                      aria-label="Stop"
                      onClick={() => stopServer.mutate({ serverId: server.id })}
                      disabled={isOperationPending(server.id, 'stop')}
                      className="p-1.5 rounded-lg hover:bg-amber-500/10 text-amber-400 transition-all duration-100 inline-flex disabled:opacity-50 disabled:cursor-not-allowed hover:-translate-y-[1px] active:translate-y-[1px]"
                    >
                      {isOperationPending(server.id, 'stop') ? (
                        <RotateCcw className="w-4 h-4 animate-spin" />
                      ) : (
                        <Square className="w-4 h-4" />
                      )}
                    </button>
                  </Tooltip>
                </>
              )}
              <Tooltip content={isOperationPending(server.id, 'delete') ? 'Deleting...' : 'Delete'}>
                <button
                  aria-label="Delete"
                  onClick={async () => {
                    const confirmed = await confirm({
                      title: 'Delete Server',
                      description: 'Are you sure you want to delete this server?',
                      confirmLabel: 'Delete',
                      cancelLabel: 'Cancel',
                      variant: 'danger',
                    })
                    if (confirmed) deleteServer.mutate({ serverId: server.id })
                  }}
                  disabled={isOperationPending(server.id, 'delete')}
                  className="p-1.5 rounded-lg hover:bg-destructive/10 text-destructive transition-all duration-100 inline-flex disabled:opacity-50 disabled:cursor-not-allowed hover:-translate-y-[1px] active:translate-y-[1px]"
                >
                  {isOperationPending(server.id, 'delete') ? (
                    <RotateCcw className="w-4 h-4 animate-spin" />
                  ) : (
                    <Trash2 className="w-4 h-4" />
                  )}
                </button>
              </Tooltip>
            </div>
          )
        },
        enableSorting: false,
      },
    ],
    [
      isOperationPending,
      startServer,
      stopServer,
      restartServer,
      pauseServer,
      resumeServer,
      deleteServer,
      confirm,
      openEditDialog,
      prompt,
      user?.id,
    ]
  )

  const activeServers = myServers.filter((s) => s.status === 'running').length
  const parseMemory = (mem: string | undefined) => {
    if (!mem) return 0
    const match = mem.match(/^(\d+)/)
    return match ? parseInt(match[1]) : 0
  }
  const totalMemory = myServers.reduce((acc, s) => acc + parseMemory(s.allocated_memory), 0)

  const stats = [
    {
      title: 'Active Servers',
      value: activeServers,
      icon: Server,
      iconColor: 'text-emerald-400',
      bgColor: 'bg-emerald-500/10',
    },
    {
      title: 'Total Servers',
      value: myServers.length,
      icon: Activity,
      iconColor: 'text-blue-400',
      bgColor: 'bg-blue-500/10',
    },
    {
      title: 'Memory Allocated',
      value: `${totalMemory} GB`,
      icon: MemoryStick,
      iconColor: 'text-rose-400',
      bgColor: 'bg-rose-500/10',
    },
    {
      title: 'CPU Cores',
      value: myServers.reduce((acc, s) => acc + (s.allocated_cpu || 0), 0),
      icon: Cpu,
      iconColor: 'text-amber-400',
      bgColor: 'bg-amber-500/10',
    },
  ]

  const bulkActions = [
    {
      label: 'Start',
      icon: <Play className="w-4 h-4" />,
      onClick: (ids: string[]) => {
        bulkAction.mutate(
          { action: 'start', server_ids: ids },
          {
            onSuccess: () => setRowSelection({}),
          }
        )
      },
    },
    {
      label: 'Stop',
      icon: <Square className="w-4 h-4" />,
      onClick: (ids: string[]) => {
        bulkAction.mutate(
          { action: 'stop', server_ids: ids },
          {
            onSuccess: () => setRowSelection({}),
          }
        )
      },
    },
    {
      label: 'Restart',
      icon: <RotateCcw className="w-4 h-4" />,
      onClick: (ids: string[]) => {
        bulkAction.mutate(
          { action: 'restart', server_ids: ids },
          {
            onSuccess: () => setRowSelection({}),
          }
        )
      },
    },
    {
      label: 'Delete',
      icon: <Trash2 className="w-4 h-4" />,
      onClick: async (ids: string[]) => {
        const confirmed = await confirm({
          title: 'Delete Servers',
          description: `Are you sure you want to delete ${ids.length} servers?`,
          confirmLabel: 'Delete',
          cancelLabel: 'Cancel',
          variant: 'danger',
        })
        if (confirmed) {
          bulkAction.mutate(
            { action: 'delete', server_ids: ids },
            {
              onSuccess: () => setRowSelection({}),
            }
          )
        }
      },
      variant: 'destructive' as const,
    },
  ]

  const filters = [
    {
      key: 'status',
      label: 'Status',
      options: [
        { label: 'Running', value: 'running' },
        { label: 'Paused', value: 'paused' },
        { label: 'Stopped', value: 'stopped' },
        { label: 'Pending', value: 'pending' },
        { label: 'Error', value: 'error' },
      ],
    },
  ]

  const mobileCardRenderer = (server: ServerType) => (
    <div className="p-4 space-y-3">
      <div className="flex items-center justify-between">
        <div className="font-medium">{server.name}</div>
        <StatusBadge
          status={server.status as 'running' | 'paused' | 'stopped' | 'pending' | 'error'}
          pulse={server.status === 'running'}
        />
      </div>
      <div className="text-sm text-muted-foreground">
        Created: {formatDate(server.created_at || '')}
      </div>
      <div className="flex items-center justify-between pt-1">
        {server.external_url && (
          <button
            onClick={async (e) => {
              e.preventDefault()
              let shouldOpen = true
              if (server.status !== 'running') {
                try {
                  await startServer.mutateAsync({ serverId: server.id })
                } catch {
                  shouldOpen = false
                }
              } else if (server.user_id !== user?.id) {
                const reason = await prompt({
                  description: `You are about to open a server owned by ${server.username || 'another user'}. Please provide a reason.`,
                  actionLabel: 'Open',
                })
                if (reason === null) shouldOpen = false
              }
              if (!shouldOpen) return
              const gatewayUrl = server.username
                ? `/user/${server.username}/${server.name}`
                : server.external_url
              if (!gatewayUrl) return
              // Open synchronously inside the user gesture to avoid popup blockers.
              const newWindow = window.open('about:blank', '_blank')
              if (!newWindow) return
              try {
                newWindow.opener = null
              } catch {
                // ignore
              }
              newWindow.location.href = gatewayUrl
            }}
            disabled={isOperationPending(server.id)}
            className="inline-flex items-center gap-1 text-sm text-primary hover:underline disabled:opacity-50"
          >
            <ExternalLink className="w-3.5 h-3.5" />
            {isOperationPending(server.id, 'start')
              ? 'Starting...'
              : server.status !== 'running'
                ? 'Start & Open'
                : 'Open Server'}
          </button>
        )}
        <div className="flex items-center gap-1 ml-auto">
          <Tooltip content="View Details">
            <Link
              aria-label="View Details"
              to="/servers/$serverId"
              params={{ serverId: server.id }}
              className="p-1.5 rounded-lg hover:bg-primary/10 text-primary transition-colors inline-flex"
            >
              <Eye className="w-4 h-4" />
            </Link>
          </Tooltip>
          <Tooltip content="Edit Server">
            <button
              aria-label="Edit Server"
              onClick={() => openEditDialog(server)}
              className="p-1.5 rounded-lg hover:bg-primary/10 text-primary transition-all duration-100 inline-flex"
            >
              <Pencil className="w-4 h-4" />
            </button>
          </Tooltip>
          <Tooltip content="Schedules">
            <button
              aria-label="Schedules"
              onClick={() => openScheduleDialog(server)}
              className="p-1.5 rounded-lg hover:bg-primary/10 text-primary transition-all duration-100 inline-flex"
            >
              <Calendar className="w-4 h-4" />
            </button>
          </Tooltip>
          {server.status === 'stopped' && (
            <Tooltip content={isOperationPending(server.id, 'start') ? 'Starting...' : 'Start'}>
              <button
                aria-label="Start"
                onClick={() => startServer.mutate({ serverId: server.id })}
                disabled={isOperationPending(server.id, 'start')}
                className="p-1.5 rounded-lg hover:bg-emerald-500/10 text-emerald-400 transition-all duration-100 inline-flex disabled:opacity-50 disabled:cursor-not-allowed hover:-translate-y-[1px] active:translate-y-[1px]"
              >
                {isOperationPending(server.id, 'start') ? (
                  <RotateCcw className="w-4 h-4 animate-spin" />
                ) : (
                  <Play className="w-4 h-4" />
                )}
              </button>
            </Tooltip>
          )}
          {server.status === 'running' && (
            <>
              <Tooltip content={isOperationPending(server.id, 'pause') ? 'Pausing...' : 'Pause'}>
                <button
                  aria-label="Pause"
                  onClick={() => pauseServer.mutate({ serverId: server.id })}
                  disabled={isOperationPending(server.id, 'pause')}
                  className="p-1.5 rounded-lg hover:bg-amber-500/10 text-amber-400 transition-all duration-100 inline-flex disabled:opacity-50 disabled:cursor-not-allowed hover:-translate-y-[1px] active:translate-y-[1px]"
                >
                  {isOperationPending(server.id, 'pause') ? (
                    <RotateCcw className="w-4 h-4 animate-spin" />
                  ) : (
                    <Pause className="w-4 h-4" />
                  )}
                </button>
              </Tooltip>
              <Tooltip content={isOperationPending(server.id, 'stop') ? 'Stopping...' : 'Stop'}>
                <button
                  aria-label="Stop"
                  data-testid={`stop-server-${server.id}`}
                  onClick={() => stopServer.mutate({ serverId: server.id })}
                  disabled={isOperationPending(server.id, 'stop')}
                  className="p-1.5 rounded-lg hover:bg-amber-500/10 text-amber-400 transition-all duration-100 inline-flex disabled:opacity-50 disabled:cursor-not-allowed hover:-translate-y-[1px] active:translate-y-[1px]"
                >
                  {isOperationPending(server.id, 'stop') ? (
                    <RotateCcw className="w-4 h-4 animate-spin" />
                  ) : (
                    <Square className="w-4 h-4" />
                  )}
                </button>
              </Tooltip>
              <Tooltip
                content={isOperationPending(server.id, 'restart') ? 'Restarting...' : 'Restart'}
              >
                <button
                  aria-label="Restart"
                  onClick={() => restartServer.mutate({ serverId: server.id })}
                  disabled={isOperationPending(server.id, 'restart')}
                  className="p-1.5 rounded-lg hover:bg-primary/10 text-primary transition-all duration-100 inline-flex disabled:opacity-50 disabled:cursor-not-allowed hover:-translate-y-[1px] active:translate-y-[1px]"
                >
                  {isOperationPending(server.id, 'restart') ? (
                    <RotateCcw className="w-4 h-4 animate-spin" />
                  ) : (
                    <RotateCcw className="w-4 h-4" />
                  )}
                </button>
              </Tooltip>
            </>
          )}
          {server.status === 'paused' && (
            <>
              <Tooltip content={isOperationPending(server.id, 'resume') ? 'Resuming...' : 'Resume'}>
                <button
                  aria-label="Resume"
                  onClick={() => resumeServer.mutate({ serverId: server.id })}
                  disabled={isOperationPending(server.id, 'resume')}
                  className="p-1.5 rounded-lg hover:bg-emerald-500/10 text-emerald-400 transition-all duration-100 inline-flex disabled:opacity-50 disabled:cursor-not-allowed hover:-translate-y-[1px] active:translate-y-[1px]"
                >
                  {isOperationPending(server.id, 'resume') ? (
                    <RotateCcw className="w-4 h-4 animate-spin" />
                  ) : (
                    <Play className="w-4 h-4" />
                  )}
                </button>
              </Tooltip>
              <Tooltip content={isOperationPending(server.id, 'stop') ? 'Stopping...' : 'Stop'}>
                <button
                  aria-label="Stop"
                  onClick={() => stopServer.mutate({ serverId: server.id })}
                  disabled={isOperationPending(server.id, 'stop')}
                  className="p-1.5 rounded-lg hover:bg-amber-500/10 text-amber-400 transition-all duration-100 inline-flex disabled:opacity-50 disabled:cursor-not-allowed hover:-translate-y-[1px] active:translate-y-[1px]"
                >
                  {isOperationPending(server.id, 'stop') ? (
                    <RotateCcw className="w-4 h-4 animate-spin" />
                  ) : (
                    <Square className="w-4 h-4" />
                  )}
                </button>
              </Tooltip>
            </>
          )}
          <Tooltip content={isOperationPending(server.id, 'delete') ? 'Deleting...' : 'Delete'}>
            <button
              aria-label="Delete"
              onClick={async () => {
                const confirmed = await confirm({
                  title: 'Delete Server',
                  description: 'Are you sure you want to delete this server?',
                  confirmLabel: 'Delete',
                  cancelLabel: 'Cancel',
                  variant: 'danger',
                })
                if (confirmed) deleteServer.mutate({ serverId: server.id })
              }}
              disabled={isOperationPending(server.id, 'delete')}
              className="p-1.5 rounded-lg hover:bg-destructive/10 text-destructive transition-all duration-100 inline-flex disabled:opacity-50 disabled:cursor-not-allowed hover:-translate-y-[1px] active:translate-y-[1px]"
            >
              {isOperationPending(server.id, 'delete') ? (
                <RotateCcw className="w-4 h-4 animate-spin" />
              ) : (
                <Trash2 className="w-4 h-4" />
              )}
            </button>
          </Tooltip>
        </div>
      </div>
    </div>
  )

  return (
    <>
      <ResourcePageLayout
        title="My Servers"
        subtitle="Manage your personal simulation servers"
        icon={Server}
        stats={stats}
        actions={[
          {
            action: 'deploy',
            onClick: () => setDialogOpen(true),
          },
        ]}
      >
        {(queueEnabled || canImportEnvironment) && (
          <div
            className={cn(
              'flex flex-col gap-3 sm:flex-row sm:items-center',
              queueEnabled ? 'sm:justify-between' : 'sm:justify-end'
            )}
          >
            {queueEnabled && (
              <nav
                aria-label="Server sections"
                className="flex w-fit items-center gap-0.5 rounded-lg border border-input/50 bg-input/80 p-0.5"
              >
                <button
                  type="button"
                  aria-current={!viewingQueue ? 'page' : undefined}
                  onClick={() => navigate({ search: {} })}
                  className={cn(
                    'inline-flex items-center gap-1.5 rounded-md px-3 py-1.5 text-xs font-medium transition-all',
                    !viewingQueue
                      ? 'bg-background text-foreground shadow-sm'
                      : 'text-muted-foreground hover:text-foreground'
                  )}
                >
                  <Server className="h-3.5 w-3.5" aria-hidden="true" />
                  Servers
                </button>
                <button
                  type="button"
                  aria-current={viewingQueue ? 'page' : undefined}
                  onClick={() => navigate({ search: { tab: 'queue' } })}
                  className={cn(
                    'inline-flex items-center gap-1.5 rounded-md px-3 py-1.5 text-xs font-medium transition-all',
                    viewingQueue
                      ? 'bg-background text-foreground shadow-sm'
                      : 'text-muted-foreground hover:text-foreground'
                  )}
                >
                  <Clock className="h-3.5 w-3.5" aria-hidden="true" />
                  Waiting requests
                </button>
              </nav>
            )}
            {canImportEnvironment && (
              <Button variant="outline" onClick={() => setImportOpen(true)}>
                <Import className="h-4 w-4" aria-hidden="true" />
                Import environment
              </Button>
            )}
          </div>
        )}
        {search.tab === 'queue' && !queueEnabled && (
          <p role="status" className="mb-4 text-sm text-muted-foreground">
            {capabilities.isPending
              ? 'Checking request availability…'
              : 'Waiting requests are currently unavailable.'}
          </p>
        )}
        {showRecovery && recoveryInfo && (
          <div className="mb-4">
            <EnvironmentRecoveryNotice
              error={recoveryError}
              onDeployCurrent={recoveryPrefill ? () => setRecoveryDialogOpen(true) : undefined}
              onDismiss={() => setDismissedRecovery(recoveryError)}
            />
          </div>
        )}
        {viewingQueue ? (
          <ServerQueuePanel
            requestId={search.request}
            plans={plans}
            environments={environments}
            onSelect={(request) => navigate({ search: { tab: 'queue', request } })}
          />
        ) : (
          <>
            {catalogSettled &&
              !catalogReady &&
              !isLoading &&
              !isError &&
              myServers.length === 0 && (
                <div className="mb-4 flex items-start gap-2 rounded-xl border border-amber-500/20 bg-amber-500/10 p-4">
                  <AlertTriangle
                    className="mt-0.5 h-4 w-4 shrink-0 text-amber-400"
                    aria-hidden="true"
                  />
                  <p className="text-sm text-muted-foreground">
                    {canAccessAdmin ? (
                      <>
                        Deployment prerequisites aren't complete yet.{' '}
                        <Link
                          to="/admin/setup"
                          className="font-medium text-primary hover:underline"
                        >
                          Finish setup
                        </Link>{' '}
                        to publish an environment and a plan for users.
                      </>
                    ) : (
                      <>
                        Server deployment isn't available yet.{' '}
                        <Link to="/support" className="font-medium text-primary hover:underline">
                          Contact support
                        </Link>{' '}
                        if you need access.
                      </>
                    )}
                  </p>
                </div>
              )}
            <DataTable
              columns={columns}
              data={paginatedServers}
              totalCount={sortedServers.length}
              pageCount={pageCount}
              page={tableState.page}
              limit={tableState.limit}
              sorting={sorting}
              rowSelection={rowSelection}
              columnFilters={columnFilters}
              columnVisibility={columnVisibility}
              globalFilter={tableState.search}
              isLoading={isLoading}
              isError={isError}
              errorMessage={error?.message}
              onPageChange={setPage}
              onLimitChange={setLimit}
              onSortingChange={setSorting}
              onRowSelectionChange={setRowSelection}
              onColumnFiltersChange={setColumnFilters}
              onColumnVisibilityChange={setColumnVisibility}
              onGlobalFilterChange={setSearch}
              getRowId={(row) => row.id}
              bulkActions={bulkActions}
              filters={filters}
              searchable
              searchPlaceholder="Search by name or status..."
              mobileCardRenderer={mobileCardRenderer}
              emptyState={
                <EmptyState
                  icon={Server}
                  title="No servers yet"
                  description="Deploy your first simulation server to get started."
                  action={{
                    label: 'Deploy Server',
                    onClick: () => setDialogOpen(true),
                    icon: Plus,
                  }}
                />
              }
            />
          </>
        )}
      </ResourcePageLayout>

      <RecreateServerDialog open={importOpen} onOpenChange={setImportOpen} />

      <DeployServerDialog
        open={dialogOpen}
        onOpenChange={setDialogOpen}
        plans={plans}
        environments={environments}
        volumes={volumes}
        defaultUsername={user?.username}
        defaultPlanId={defaultPlanId}
        defaultEnvironmentId={defaultEnvironmentId}
        isPending={createServer.isPending}
        error={createServer.error}
        onViewQueued={(request) => {
          setDialogOpen(false)
          void navigate({ search: { tab: 'queue', request } })
        }}
        onDeploy={(data) => {
          createServer.mutate(data, {
            onSuccess: (result) => {
              if (useAuthStore.getState().user?.id !== user?.id) return
              // Durable onboarding progress: plan/environment/volume were
              // chosen in the dialog; launch counts once a server (not just
              // a queue acceptance) exists. Best-effort, never blocks deploy.
              const accepted = isQueuedServer(result)
              void saveOnboardingPatch({
                quick_start_accepted: true,
                checklist: { plan: true, environment: true, volume: true, launch: !accepted },
              }).catch(() => {})
              setDialogOpen(false)
              if (isQueuedServer(result)) {
                void navigate({ search: { tab: 'queue', request: result.queue_id } })
              }
            },
          })
        }}
      />
      {recoveryDialogOpen && showRecovery && (
        <DeployServerDialog
          open={recoveryDialogOpen}
          onOpenChange={setRecoveryDialogOpen}
          plans={plans}
          environments={environments}
          volumes={volumes}
          defaultUsername={user?.username}
          defaultPlanId={defaultPlanId}
          defaultEnvironmentId={defaultEnvironmentId}
          initialValues={recoveryPrefill}
          isPending={createServer.isPending}
          error={createServer.error}
          onViewQueued={(request) => {
            setRecoveryDialogOpen(false)
            void navigate({ search: { tab: 'queue', request } })
          }}
          onDeploy={(data) => {
            createServer.mutate(data, {
              onSuccess: (result) => {
                if (useAuthStore.getState().user?.id !== user?.id) return
                setRecoveryDialogOpen(false)
                if (isQueuedServer(result)) {
                  void navigate({ search: { tab: 'queue', request: result.queue_id } })
                } else {
                  void navigate({ to: '/servers/$serverId', params: { serverId: result.id } })
                }
              },
            })
          }}
        />
      )}
      {/* Edit Server Dialog */}
      <Dialog open={editDialogOpen} onOpenChange={setEditDialogOpen}>
        <DialogContent className="max-w-lg overflow-y-auto">
          <DialogHeader>
            <DialogTitle>Edit Server</DialogTitle>
            <DialogDescription>
              Update server configuration. Changes to plan, environment, or volumes require a
              container restart.
            </DialogDescription>
          </DialogHeader>
          <form id="edit-form" onSubmit={handleEdit} className="space-y-4 mt-4" noValidate>
            {editVisibleError && (
              <div className="flex items-start gap-2 p-3 rounded-lg bg-destructive/10 border border-destructive/20">
                <AlertTriangle className="w-4 h-4 text-destructive flex-shrink-0 mt-0.5" />
                <p className="text-sm text-destructive">{editVisibleError}</p>
              </div>
            )}
            <div className="space-y-2">
              <Label>Server Name</Label>
              <Input
                type="text"
                value={editForm.name}
                onChange={(e) => {
                  setEditForm({ ...editForm, name: e.target.value })
                  if (editVisibleError) setEditVisibleError(null)
                }}
                placeholder="my-simulation-server"
              />
            </div>
            <div className="space-y-2">
              <Label>Plan</Label>
              <Select
                value={editForm.plan_id}
                onChange={(value) => {
                  setEditForm({ ...editForm, plan_id: value })
                  if (editVisibleError) setEditVisibleError(null)
                }}
                placeholder="Select a plan..."
              >
                {plans.map((plan) => (
                  <SelectItem key={plan.id} value={plan.id}>
                    {plan.name} ({plan.cpu_limit} CPU / {plan.memory_limit} /{' '}
                    {formatPlanResource(plan.disk_limit)} disk)
                  </SelectItem>
                ))}
              </Select>
            </div>
            <div className="space-y-2">
              <Label>Environment</Label>
              <Select
                value={editForm.environment_id}
                onChange={(value) => {
                  setEditForm({ ...editForm, environment_id: value })
                  if (editVisibleError) setEditVisibleError(null)
                }}
                placeholder="Select an environment..."
              >
                {environments.map((env) => (
                  <SelectItem key={env.id} value={env.id}>
                    {env.name} ({env.slug})
                  </SelectItem>
                ))}
              </Select>
            </div>
            <div className="space-y-3">
              <div className="flex items-center justify-between">
                <Label className="flex items-center gap-1.5">
                  <HardDrive className="w-4 h-4" />
                  Volume Mounts
                </Label>
                <button
                  type="button"
                  onClick={addEditVolumeMount}
                  className="inline-flex items-center gap-1 text-xs text-primary hover:underline"
                >
                  <Plus className="w-3.5 h-3.5" />
                  Add Volume
                </button>
              </div>

              {/* Capacity indicator */}
              {(() => {
                const selectedPlan = plans.find((p) => p.id === editForm.plan_id)
                if (!selectedPlan) return null
                const planDiskBytes = parseMemoryString(selectedPlan.disk_limit)
                const totalBytes = editVolumeMounts.reduce((sum, mount) => {
                  if (!mount.volume_id) {
                    return sum + mount.max_size_gb * 1024 * 1024 * 1024
                  }
                  const vol = volumes.find((v) => v.id === mount.volume_id)
                  return sum + (vol?.max_size_bytes || vol?.size_bytes || 0)
                }, 0)
                const isOver = planDiskBytes > 0 && totalBytes > planDiskBytes
                const pct =
                  planDiskBytes > 0 ? Math.min(100, (totalBytes / planDiskBytes) * 100) : 0
                return (
                  <div className="space-y-1.5">
                    <div className="flex items-center justify-between text-xs">
                      <span className="text-muted-foreground">
                        Plan capacity: {formatPlanResource(selectedPlan.disk_limit)}
                      </span>
                      <span
                        className={
                          isOver ? 'text-destructive font-medium' : 'text-muted-foreground'
                        }
                      >
                        {formatBytes(totalBytes)} / {formatPlanResource(selectedPlan.disk_limit)}
                      </span>
                    </div>
                    <div className="h-1.5 w-full rounded-full bg-muted overflow-hidden">
                      <div
                        className={`h-full rounded-full transition-all duration-300 ${
                          isOver ? 'bg-destructive' : pct > 80 ? 'bg-amber-500' : 'bg-emerald-500'
                        }`}
                        style={{ width: `${pct}%` }}
                      />
                    </div>
                    {isOver && (
                      <p className="text-xs text-destructive">
                        Total volume capacity exceeds plan disk limit.
                      </p>
                    )}
                  </div>
                )
              })()}

              {editVolumeMounts.map((mount, index) => {
                const selectedVol = volumes.find((v) => v.id === mount.volume_id)
                const isNewVolume = !mount.volume_id
                return (
                  <div
                    key={index}
                    className="space-y-2 p-3 rounded-lg bg-surface/50 border border-border/50"
                  >
                    <div className="flex items-center justify-between">
                      <span className="text-xs text-muted-foreground">
                        {index === 0 ? 'Primary Mount' : `Additional Mount ${index}`}
                      </span>
                      {editVolumeMounts.length > 1 && (
                        <button
                          type="button"
                          onClick={() => removeEditVolumeMount(index)}
                          className="p-1 rounded hover:bg-destructive/10 text-muted-foreground hover:text-destructive transition-colors"
                        >
                          <X className="w-3.5 h-3.5" />
                        </button>
                      )}
                    </div>

                    <Select
                      value={mount.volume_id}
                      onChange={(value) => updateEditVolumeMount(index, 'volume_id', value)}
                      placeholder="Select a volume..."
                    >
                      <SelectItem value="">Create new volume</SelectItem>
                      {volumes.map((vol) => (
                        <SelectItem key={vol.id} value={vol.id}>
                          {vol.display_name}{' '}
                          {vol.max_size_bytes
                            ? `(${formatBytes(vol.max_size_bytes)} limit${vol.size_bytes > 0 ? `, ${formatBytes(vol.size_bytes)} used` : ''})`
                            : vol.size_bytes > 0
                              ? `(${formatBytes(vol.size_bytes)} used)`
                              : '(unused)'}
                        </SelectItem>
                      ))}
                    </Select>

                    {/* Size input for new volumes */}
                    {isNewVolume && (
                      <div className="flex items-center gap-2">
                        <span className="text-xs text-muted-foreground whitespace-nowrap">
                          Size:
                        </span>
                        <Input
                          type="number"
                          aria-label="Volume size in GB"
                          min={1}
                          max={500}
                          value={mount.max_size_gb}
                          onChange={(e) => {
                            const val = parseInt(e.target.value, 10)
                            updateEditVolumeMount(
                              index,
                              'max_size_gb',
                              String(isNaN(val) ? 1 : Math.max(1, Math.min(500, val)))
                            )
                          }}
                          className="w-20 text-sm"
                        />
                        <span className="text-xs text-muted-foreground">GB</span>
                      </div>
                    )}

                    {/* Show existing volume size info */}
                    {selectedVol && (
                      <div className="text-xs text-muted-foreground">
                        {selectedVol.max_size_bytes
                          ? `Capacity: ${formatBytes(selectedVol.max_size_bytes)}${selectedVol.size_bytes > 0 ? ` • Used: ${formatBytes(selectedVol.size_bytes)}` : ''}`
                          : selectedVol.size_bytes > 0
                            ? `Used: ${formatBytes(selectedVol.size_bytes)}`
                            : 'Empty volume'}
                      </div>
                    )}

                    <div className="flex gap-2">
                      <Input
                        type="text"
                        value={mount.mount_path}
                        onChange={(e) => updateEditVolumeMount(index, 'mount_path', e.target.value)}
                        placeholder={index === 0 ? `/home/${user?.username || 'user'}` : '/data'}
                        className="flex-1 text-sm"
                      />
                      <div className="flex gap-1">
                        <Button
                          type="button"
                          variant={mount.mode === 'read_write' ? 'default' : 'outline'}
                          size="sm"
                          onClick={() => updateEditVolumeMount(index, 'mode', 'read_write')}
                          className="text-xs px-2"
                        >
                          RW
                        </Button>
                        <Button
                          type="button"
                          variant={mount.mode === 'read_only' ? 'default' : 'outline'}
                          size="sm"
                          onClick={() => updateEditVolumeMount(index, 'mode', 'read_only')}
                          className="text-xs px-2"
                        >
                          RO
                        </Button>
                      </div>
                    </div>
                  </div>
                )
              })}
            </div>

            <div className="flex items-center gap-2 p-3 rounded-lg bg-amber-500/5 border border-amber-500/20">
              <AlertTriangle className="w-4 h-4 text-amber-400 flex-shrink-0" />
              <p className="text-xs text-amber-400">
                Changing plan, environment, or volumes will stop and recreate the container.
              </p>
            </div>
          </form>
          <DialogFooter>
            <Button
              variant="outline"
              type="button"
              onClick={() => {
                setEditDialogOpen(false)
                setEditServerId(null)
              }}
            >
              Cancel
            </Button>
            {(() => {
              const selectedPlan = plans.find((p) => p.id === editForm.plan_id)
              const planDiskBytes = selectedPlan ? parseMemoryString(selectedPlan.disk_limit) : 0
              const totalBytes = editVolumeMounts.reduce((sum, mount) => {
                if (!mount.volume_id) {
                  return sum + mount.max_size_gb * 1024 * 1024 * 1024
                }
                const vol = volumes.find((v) => v.id === mount.volume_id)
                return sum + (vol?.max_size_bytes || vol?.size_bytes || 0)
              }, 0)
              const isOver = planDiskBytes > 0 && totalBytes > planDiskBytes
              return (
                <Button
                  type="submit"
                  form="edit-form"
                  loading={updateServer.isPending}
                  disabled={isOver}
                >
                  {updateServer.isPending ? 'Saving...' : 'Save Changes'}
                </Button>
              )
            })()}
          </DialogFooter>
          <DialogClose onClick={() => setEditDialogOpen(false)} />
        </DialogContent>
      </Dialog>

      {/* Schedule Dialog */}
      <ScheduleDialog
        open={scheduleDialogOpen}
        onOpenChange={setScheduleDialogOpen}
        serverId={scheduleServerId}
      />

      {dialog}
      {reasonDialog}
    </>
  )
}
