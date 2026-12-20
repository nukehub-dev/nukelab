// SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
// SPDX-License-Identifier: BSD-2-Clause

import { createFileRoute, useNavigate, useRouter } from '@tanstack/react-router'
import { useEffect, useMemo, useState } from 'react'
import { motion } from 'framer-motion'
import {
  ArrowLeft,
  Activity,
  HeartPulse,
  Cpu,
  HardDrive,
  Network,
  Zap,
  Play,
  Pause as PauseIcon,
  Square,
  RotateCcw,
  Trash2,
  ArrowDown,
  ArrowUp,
  Globe,
  Calendar,
  Timer,
  ExternalLink,
  ServerIcon,
  DollarSign,
  Clock,
  AlertTriangle,
} from 'lucide-react'
import { MetricsAreaChart } from '../components/charts/area-chart'
import { formatters } from '../components/charts/chart-formatters'
import { SemiCircularGauge } from '../components/charts/semi-circular-gauge'
import { StatusBadge } from '../components/data/status-badge'
import { useServers, useServerLogs, useServerTasks } from '../hooks/use-servers'
import { useServerActionsWithReason } from '../hooks/use-server-actions-with-reason'
import { useAuthStore } from '../stores/auth-store'
import { LogViewer } from '../components/log-viewer'
import { TasksTable } from '../components/tasks-table'
import { ScheduleDialog } from '../components/server/schedule-dialog'
import {
  EnvironmentRecoveryNotice,
  ServerProvenancePanel,
} from '../components/server/server-provenance-panel'
import { DeployServerDialog } from '../components/server/deploy-server-dialog'
import { useServerMetrics } from '../hooks/use-server-metrics'
import { useEnvironments } from '../hooks/use-environments'
import { usePlans } from '../hooks/use-plans'
import { useVolumes } from '../hooks/use-volumes'
import { isServerPlan } from '../lib/plan-availability'
import { isQueuedServer } from '../lib/server-queue'
import { artifactRecoveryInfo, buildRecoveryDeployPrefill } from '../lib/server-provenance'
import { formatDate, formatBytes, formatPlanResource, cn } from '../lib/utils'
import { counterRate } from '../lib/metrics-rates'
import { parseMemoryToBytes } from '../lib/task-rates'
import { springs } from '../lib/animations'
import { useConfirmDialog } from '../components/ui/confirm-dialog'
import { useActivityHeartbeat } from '../hooks/use-activity-heartbeat'
import { api } from '../lib/api'
import { useToastStore } from '../stores/toast-store'

export const Route = createFileRoute('/servers/$serverId')({
  component: ServerDetailPage,
})

interface MetricCardProps {
  title: string
  value: string | number
  subtitle?: React.ReactNode
  icon: React.ElementType
  iconColor: string
  bgColor: string
  gaugeValue?: number
  gaugeMax?: number
}

function MetricCard({
  title,
  value,
  subtitle,
  icon: Icon,
  iconColor,
  bgColor,
  gaugeValue,
  gaugeMax = 100,
}: MetricCardProps) {
  return (
    <motion.div
      className="bubble p-5 hover-lift cursor-default group relative overflow-hidden"
      whileHover={{ y: -4, transition: springs.gentle }}
      initial={{ opacity: 0, scale: 0.95, y: 20 }}
      animate={{ opacity: 1, scale: 1, y: 0 }}
      transition={springs.gentle}
    >
      <div
        className="pointer-events-none absolute inset-0 bg-gradient-to-br from-current/5 via-transparent to-transparent opacity-0 transition-opacity duration-200 group-hover:opacity-100"
        style={{ color: 'var(--primary)' }}
      />

      <div className="relative">
        <div className="flex items-start justify-between">
          <div className="flex items-center gap-3">
            <div className={cn('p-2 rounded-lg', bgColor)}>
              <Icon className={cn('w-4 h-4', iconColor)} />
            </div>
            <span className="text-sm font-medium text-muted-foreground">{title}</span>
          </div>
        </div>

        <div className="mt-2 flex items-end justify-between">
          <div>
            <p className="text-2xl font-bold tabular-nums">{value}</p>
            {subtitle && <div className="text-xs text-muted-foreground mt-1">{subtitle}</div>}
          </div>
          {gaugeValue !== undefined && (
            <div className="mb-1">
              <SemiCircularGauge
                value={gaugeValue}
                max={gaugeMax}
                width={80}
                height={48}
                strokeWidth={6}
                color={
                  iconColor.includes('destructive')
                    ? 'var(--destructive)'
                    : iconColor.includes('chart-3')
                      ? 'var(--chart-3)'
                      : iconColor.includes('chart-4')
                        ? 'var(--chart-4)'
                        : 'var(--chart-2)'
                }
              />
            </div>
          )}
        </div>
      </div>
    </motion.div>
  )
}

function ExternalUrlLink({
  server,
  onStart,
  requestReason,
  isOperationPending,
  canAccess,
  isOwnServer,
}: {
  server: { id: string; status: string; username?: string; name: string; external_url?: string }
  onStart: () => Promise<boolean>
  requestReason: () => Promise<string | null>
  isOperationPending: (
    serverId: string,
    type?: 'start' | 'stop' | 'restart' | 'delete' | 'pause' | 'resume'
  ) => boolean
  canAccess: boolean
  isOwnServer: boolean
}) {
  const gatewayUrl = server.username
    ? `/user/${server.username}/${server.name}`
    : server.external_url

  const handleOpen = async (e: React.MouseEvent) => {
    e.preventDefault()
    if (!canAccess) return
    let shouldOpen = true
    if (server.status !== 'running') {
      const started = await onStart()
      if (!started) shouldOpen = false
    } else if (!isOwnServer) {
      const reason = await requestReason()
      if (reason === null) shouldOpen = false
    }
    if (!shouldOpen || !gatewayUrl) return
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

  if (!canAccess) {
    return (
      <span className="text-sm text-muted-foreground inline-flex items-center gap-1 min-w-0">
        <span className="truncate">{server.external_url}</span>
      </span>
    )
  }

  return (
    <button
      onClick={handleOpen}
      disabled={anyPending}
      className="text-sm font-medium text-primary hover:underline inline-flex items-center gap-1 disabled:opacity-50 min-w-0"
    >
      <span className="truncate">{server.external_url}</span>
      <ExternalLink className="w-3 h-3 flex-shrink-0" />
      {isOperationPending(server.id, 'start') && (
        <span className="text-xs text-muted-foreground ml-1 flex-shrink-0">(starting...)</span>
      )}
    </button>
  )
}

function ServerDetailPage() {
  const { serverId } = Route.useParams()
  const navigate = useNavigate()
  const router = useRouter()
  const { data: servers = [] } = useServers()
  const {
    startServer,
    stopServer,
    restartServer,
    pauseServer,
    resumeServer,
    deleteServer,
    startServerAsync,
    promptAccessReason,
    isOperationPending,
    createServer,
    startServerError,
    startServerErrorServerId,
    restartServerError,
    restartServerErrorServerId,
    dialog: reasonDialog,
  } = useServerActionsWithReason()
  const user = useAuthStore((state) => state.user)
  const canAccessOthersServers = useAuthStore((state) => state.canAccessOthersServers())
  const { data: envData } = useEnvironments({ is_active: true, limit: 100 })
  const { data: plansData } = usePlans({ is_active: true, limit: 100 })
  const { data: volumesData } = useVolumes()
  const plans = useMemo(() => (plansData?.data || []).filter(isServerPlan), [plansData])
  const environments = useMemo(() => envData?.data || [], [envData])
  const volumes = useMemo(() => volumesData || [], [volumesData])
  const [recoveryDeployOpen, setRecoveryDeployOpen] = useState(false)
  const [dismissedRecovery, setDismissedRecovery] = useState<unknown>(null)
  const canAccessServer = (s: typeof server) =>
    !user || !s || s.user_id === user.id || canAccessOthersServers
  const isOwnServer = (s: typeof server) => !user || !s || s.user_id === user.id
  const server = servers.find((s) => s.id === serverId)
  const { metrics, currentMetrics, isLive } = useServerMetrics(serverId)
  const [activeTab, setActiveTab] = useState<'overview' | 'logs' | 'tasks'>('overview')
  const [logsPaused, setLogsPaused] = useState(false)
  const { data: logsData, isLoading: logsLoading } = useServerLogs(
    serverId,
    100,
    logsPaused,
    activeTab === 'logs'
  )
  const { data: tasksData, isLoading: tasksLoading } = useServerTasks(
    serverId,
    activeTab === 'tasks',
    server?.allocated_cpu,
    parseMemoryToBytes(server?.allocated_memory)
  )

  const { confirm, dialog } = useConfirmDialog()
  const [showScheduleDialog, setShowScheduleDialog] = useState(false)
  const startFailure =
    startServerError && startServerErrorServerId === serverId ? startServerError : null
  const restartFailure =
    restartServerError && restartServerErrorServerId === serverId ? restartServerError : null
  const recoveryError = artifactRecoveryInfo(startFailure)
    ? startFailure
    : artifactRecoveryInfo(restartFailure)
      ? restartFailure
      : null
  const recoveryInfo = artifactRecoveryInfo(recoveryError)
  const recoveryPrefill =
    recoveryInfo && server
      ? buildRecoveryDeployPrefill({
          recovery: recoveryInfo.recovery,
          server,
          plans,
          environments,
          volumes,
        })
      : null
  const showRecovery = Boolean(recoveryInfo && server && dismissedRecovery !== recoveryError)

  useEffect(() => {
    queueMicrotask(() => {
      setRecoveryDeployOpen(false)
      setDismissedRecovery(null)
    })
  }, [serverId, user?.id])

  // Refresh server last_activity while the detail page is open, visible, the
  // server is running, and the user recently interacted with the page. The
  // interaction gate keeps an unattended open tab from blocking idle shutdown.
  useActivityHeartbeat(server?.id, server?.status === 'running')

  // Network and disk counters are cumulative since container start — derive
  // per-second rates between consecutive points for display.
  const chartData = useMemo(() => {
    return metrics.map((m, i) => {
      const prev = i > 0 ? metrics[i - 1] : null
      const rate = (key: 'diskRead' | 'diskWrite' | 'networkRx' | 'networkTx') =>
        counterRate(prev && { t: prev.epochMs, value: prev[key] }, { t: m.epochMs, value: m[key] })
      const diskRead = rate('diskRead')
      const diskWrite = rate('diskWrite')
      const networkRx = rate('networkRx')
      const networkTx = rate('networkTx')
      return {
        timestamp: m.timestamp,
        cpu: m.cpu,
        memory: m.memory,
        memoryUsed: m.memoryUsed,
        memoryTotal: m.memoryTotal,
        diskTotal: diskRead + diskWrite,
        diskRead,
        diskWrite,
        networkTotal: networkRx + networkTx,
        networkRx,
        networkTx,
      }
    })
  }, [metrics])

  // Current throughput = rate of the most recent segment.
  const latestRates = chartData.length > 0 ? chartData[chartData.length - 1] : null
  const networkRxRate = latestRates?.networkRx ?? 0
  const networkTxRate = latestRates?.networkTx ?? 0
  const diskReadRate = latestRates?.diskRead ?? 0
  const diskWriteRate = latestRates?.diskWrite ?? 0

  if (!server) {
    return (
      <div className="min-h-screen p-6 lg:p-10 space-y-8">
        {/* Skeleton Header */}
        <div className="flex items-center gap-4">
          <div className="w-10 h-10 rounded-lg bg-muted animate-pulse" />
          <div className="space-y-2">
            <div className="h-8 w-48 bg-muted rounded animate-pulse" />
            <div className="h-4 w-32 bg-muted rounded animate-pulse" />
          </div>
        </div>
        {/* Skeleton Content */}
        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-4">
          {Array.from({ length: 6 }).map((_, i) => (
            <div key={i} className="bubble p-4 animate-pulse">
              <div className="h-4 w-24 bg-muted rounded mb-2" />
              <div className="h-6 w-16 bg-muted rounded" />
            </div>
          ))}
        </div>
        <div className="bubble p-5 animate-pulse h-64" />
      </div>
    )
  }

  return (
    <div className="min-h-screen p-6 lg:p-10 space-y-8">
      {/* Header */}
      <motion.div
        initial={{ opacity: 0, y: 20 }}
        animate={{ opacity: 1, y: 0 }}
        transition={springs.gentle}
        className="flex flex-col lg:flex-row lg:items-start lg:justify-between gap-4"
      >
        <div className="flex items-start gap-3 min-w-0">
          <button
            onClick={() => router.history.back()}
            className="p-2 rounded-lg hover:bg-accent transition-colors mt-0.5 shrink-0"
          >
            <ArrowLeft className="w-5 h-5" />
          </button>
          <div className="min-w-0">
            <div className="flex items-center gap-2 flex-wrap">
              <h1 className="text-xl sm:text-2xl font-bold truncate">{server.name}</h1>
              <StatusBadge status={server.status} pulse={server.status === 'running'} />
            </div>
            <p className="text-xs sm:text-sm text-muted-foreground mt-1 break-all">
              <span className="font-mono">{server.id}</span>
              {server.container_id && (
                <>
                  {' · '}
                  <span className="font-mono">{server.container_id.slice(0, 12)}</span>
                </>
              )}
            </p>
          </div>
        </div>

        <div className="flex items-center gap-2 flex-wrap shrink-0">
          {server.status === 'stopped' && (
            <button
              onClick={() => startServer(server)}
              disabled={isOperationPending(server.id, 'start')}
              className="inline-flex items-center gap-1.5 sm:gap-2 px-3 sm:px-4 py-2 rounded-lg bg-emerald-500/10 text-emerald-400 hover:bg-emerald-500/20 transition-all duration-100 text-sm font-medium disabled:opacity-50 disabled:cursor-not-allowed hover:-translate-y-[1px] active:translate-y-[1px]"
            >
              {isOperationPending(server.id, 'start') ? (
                <RotateCcw className="w-4 h-4 animate-spin" />
              ) : (
                <Play className="w-4 h-4" />
              )}
              <span className="hidden sm:inline">
                {isOperationPending(server.id, 'start') ? 'Starting...' : 'Start'}
              </span>
              <span className="sm:hidden">
                {isOperationPending(server.id, 'start') ? '...' : 'Start'}
              </span>
            </button>
          )}
          {server.status === 'running' && (
            <>
              <button
                onClick={() => pauseServer(server)}
                disabled={isOperationPending(server.id, 'pause')}
                className="inline-flex items-center gap-1.5 sm:gap-2 px-3 sm:px-4 py-2 rounded-lg bg-amber-500/10 text-amber-400 hover:bg-amber-500/20 transition-all duration-100 text-sm font-medium disabled:opacity-50 disabled:cursor-not-allowed hover:-translate-y-[1px] active:translate-y-[1px]"
              >
                {isOperationPending(server.id, 'pause') ? (
                  <RotateCcw className="w-4 h-4 animate-spin" />
                ) : (
                  <PauseIcon className="w-4 h-4" />
                )}
                <span className="hidden sm:inline">
                  {isOperationPending(server.id, 'pause') ? 'Pausing...' : 'Pause'}
                </span>
                <span className="sm:hidden">
                  {isOperationPending(server.id, 'pause') ? '...' : 'Pause'}
                </span>
              </button>
              <button
                onClick={() => stopServer(server)}
                disabled={isOperationPending(server.id, 'stop')}
                className="inline-flex items-center gap-1.5 sm:gap-2 px-3 sm:px-4 py-2 rounded-lg bg-amber-500/10 text-amber-400 hover:bg-amber-500/20 transition-all duration-100 text-sm font-medium disabled:opacity-50 disabled:cursor-not-allowed hover:-translate-y-[1px] active:translate-y-[1px]"
              >
                {isOperationPending(server.id, 'stop') ? (
                  <RotateCcw className="w-4 h-4 animate-spin" />
                ) : (
                  <Square className="w-4 h-4" />
                )}
                <span className="hidden sm:inline">
                  {isOperationPending(server.id, 'stop') ? 'Stopping...' : 'Stop'}
                </span>
                <span className="sm:hidden">
                  {isOperationPending(server.id, 'stop') ? '...' : 'Stop'}
                </span>
              </button>
              <button
                onClick={() => restartServer(server)}
                disabled={isOperationPending(server.id, 'restart')}
                className="inline-flex items-center gap-1.5 sm:gap-2 px-3 sm:px-4 py-2 rounded-lg bg-primary/10 text-primary hover:bg-primary/20 transition-all duration-100 text-sm font-medium disabled:opacity-50 disabled:cursor-not-allowed hover:-translate-y-[1px] active:translate-y-[1px]"
              >
                {isOperationPending(server.id, 'restart') ? (
                  <RotateCcw className="w-4 h-4 animate-spin" />
                ) : (
                  <RotateCcw className="w-4 h-4" />
                )}
                <span className="hidden sm:inline">
                  {isOperationPending(server.id, 'restart') ? 'Restarting...' : 'Restart'}
                </span>
                <span className="sm:hidden">
                  {isOperationPending(server.id, 'restart') ? '...' : 'Restart'}
                </span>
              </button>
            </>
          )}
          {server.status === 'paused' && (
            <>
              <button
                onClick={() => resumeServer(server)}
                disabled={isOperationPending(server.id, 'resume')}
                className="inline-flex items-center gap-1.5 sm:gap-2 px-3 sm:px-4 py-2 rounded-lg bg-emerald-500/10 text-emerald-400 hover:bg-emerald-500/20 transition-all duration-100 text-sm font-medium disabled:opacity-50 disabled:cursor-not-allowed hover:-translate-y-[1px] active:translate-y-[1px]"
              >
                {isOperationPending(server.id, 'resume') ? (
                  <RotateCcw className="w-4 h-4 animate-spin" />
                ) : (
                  <Play className="w-4 h-4" />
                )}
                <span className="hidden sm:inline">
                  {isOperationPending(server.id, 'resume') ? 'Resuming...' : 'Resume'}
                </span>
                <span className="sm:hidden">
                  {isOperationPending(server.id, 'resume') ? '...' : 'Resume'}
                </span>
              </button>
              <button
                onClick={() => stopServer(server)}
                disabled={isOperationPending(server.id, 'stop')}
                className="inline-flex items-center gap-1.5 sm:gap-2 px-3 sm:px-4 py-2 rounded-lg bg-amber-500/10 text-amber-400 hover:bg-amber-500/20 transition-all duration-100 text-sm font-medium disabled:opacity-50 disabled:cursor-not-allowed hover:-translate-y-[1px] active:translate-y-[1px]"
              >
                {isOperationPending(server.id, 'stop') ? (
                  <RotateCcw className="w-4 h-4 animate-spin" />
                ) : (
                  <Square className="w-4 h-4" />
                )}
                <span className="hidden sm:inline">
                  {isOperationPending(server.id, 'stop') ? 'Stopping...' : 'Stop'}
                </span>
                <span className="sm:hidden">
                  {isOperationPending(server.id, 'stop') ? '...' : 'Stop'}
                </span>
              </button>
              <button
                onClick={() => restartServer(server)}
                disabled={isOperationPending(server.id, 'restart')}
                className="inline-flex items-center gap-1.5 sm:gap-2 px-3 sm:px-4 py-2 rounded-lg bg-primary/10 text-primary hover:bg-primary/20 transition-all duration-100 text-sm font-medium disabled:opacity-50 disabled:cursor-not-allowed hover:-translate-y-[1px] active:translate-y-[1px]"
              >
                <RotateCcw className="w-4 h-4" />
                <span className="hidden sm:inline">Restart</span>
                <span className="sm:hidden">Restart</span>
              </button>
            </>
          )}
          <button
            onClick={() => setShowScheduleDialog(true)}
            className="inline-flex items-center gap-1.5 sm:gap-2 px-3 sm:px-4 py-2 rounded-lg bg-violet-500/10 text-violet-400 hover:bg-violet-500/20 transition-all duration-100 text-sm font-medium hover:-translate-y-[1px] active:translate-y-[1px]"
          >
            <Calendar className="w-4 h-4" />
            <span className="hidden sm:inline">Schedule</span>
          </button>
          <button
            onClick={async () => {
              const confirmed = await confirm({
                title: 'Delete Server',
                description: 'Are you sure you want to delete this server?',
                confirmLabel: 'Delete',
                cancelLabel: 'Cancel',
                variant: 'danger',
              })
              if (confirmed) deleteServer(server)
            }}
            disabled={isOperationPending(server.id, 'delete')}
            className="inline-flex items-center gap-1.5 sm:gap-2 px-3 sm:px-4 py-2 rounded-lg bg-destructive/10 text-destructive hover:bg-destructive/20 transition-all duration-100 text-sm font-medium disabled:opacity-50 disabled:cursor-not-allowed hover:-translate-y-[1px] active:translate-y-[1px]"
          >
            {isOperationPending(server.id, 'delete') ? (
              <RotateCcw className="w-4 h-4 animate-spin" />
            ) : (
              <Trash2 className="w-4 h-4" />
            )}
            <span className="hidden sm:inline">
              {isOperationPending(server.id, 'delete') ? 'Deleting...' : 'Delete'}
            </span>
            <span className="sm:hidden">
              {isOperationPending(server.id, 'delete') ? '...' : 'Del'}
            </span>
          </button>
        </div>
      </motion.div>

      {showRecovery && recoveryInfo && (
        <EnvironmentRecoveryNotice
          error={recoveryError}
          onDeployCurrent={recoveryPrefill ? () => setRecoveryDeployOpen(true) : undefined}
          onDismiss={() => setDismissedRecovery(recoveryError)}
        />
      )}

      {/* Server Details */}
      <motion.div
        className="bubble p-5"
        initial={{ opacity: 0, y: 20 }}
        animate={{ opacity: 1, y: 0 }}
        transition={{ delay: 0.1, ...springs.gentle }}
      >
        <div className="flex items-center gap-2 mb-6">
          <ServerIcon className="w-4 h-4 text-primary" />
          <h3 className="text-base font-semibold">Server Details</h3>
        </div>

        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-4">
          {/* Status Card */}
          <div className="flex items-start gap-4 p-4 rounded-xl bg-surface/50 border border-border/50">
            <div className="p-2.5 rounded-lg bg-primary/10">
              <Activity className="w-4 h-4 text-primary" />
            </div>
            <div>
              <p className="text-xs text-muted-foreground mb-1">Status</p>
              <StatusBadge status={server.status} pulse={server.status === 'running'} />
            </div>
          </div>

          {/* Health Card */}
          <div className="flex items-start gap-4 p-4 rounded-xl bg-surface/50 border border-border/50">
            <div className="p-2.5 rounded-lg bg-chart-3/10">
              <HeartPulse className="w-4 h-4 text-chart-3" />
            </div>
            <div>
              <p className="text-xs text-muted-foreground mb-1">Health</p>
              <StatusBadge
                status={(server.health_status || 'unknown') as 'healthy' | 'unhealthy' | 'unknown'}
              />
            </div>
          </div>

          {/* Created Card */}
          <div className="flex items-start gap-4 p-4 rounded-xl bg-surface/50 border border-border/50">
            <div className="p-2.5 rounded-lg bg-chart-2/10">
              <Calendar className="w-4 h-4 text-chart-2" />
            </div>
            <div className="min-w-0">
              <p className="text-xs text-muted-foreground mb-1">Created</p>
              <p className="text-sm font-medium">{formatDate(server.created_at || '')}</p>
            </div>
          </div>

          {/* Started Card */}
          <div className="flex items-start gap-4 p-4 rounded-xl bg-surface/50 border border-border/50">
            <div className="p-2.5 rounded-lg bg-chart-3/10">
              <Timer className="w-4 h-4 text-chart-3" />
            </div>
            <div className="min-w-0">
              <p className="text-xs text-muted-foreground mb-1">Started</p>
              {server.status === 'running' && server.started_at ? (
                <p className="text-sm font-medium">{formatDate(server.started_at || '')}</p>
              ) : (
                <p className="text-sm font-medium text-muted-foreground">Not started</p>
              )}
            </div>
          </div>

          {/* CPU Card */}
          {server.allocated_cpu !== undefined && (
            <div className="flex items-start gap-4 p-4 rounded-xl bg-surface/50 border border-border/50">
              <div className="p-2.5 rounded-lg bg-chart-1/10">
                <Cpu className="w-4 h-4 text-chart-1" />
              </div>
              <div>
                <p className="text-xs text-muted-foreground mb-1">CPU Cores</p>
                <p className="text-sm font-medium">{server.allocated_cpu}</p>
              </div>
            </div>
          )}

          {/* Memory Card */}
          {server.allocated_memory !== undefined && (
            <div className="flex items-start gap-4 p-4 rounded-xl bg-surface/50 border border-border/50">
              <div className="p-2.5 rounded-lg bg-chart-2/10">
                <Zap className="w-4 h-4 text-chart-2" />
              </div>
              <div>
                <p className="text-xs text-muted-foreground mb-1">Memory</p>
                <p className="text-sm font-medium">{formatPlanResource(server.allocated_memory)}</p>
              </div>
            </div>
          )}

          {/* Storage Card */}
          {server.allocated_disk !== undefined && (
            <div className="flex items-start gap-4 p-4 rounded-xl bg-surface/50 border border-border/50">
              <div className="p-2.5 rounded-lg bg-chart-3/10">
                <HardDrive className="w-4 h-4 text-chart-3" />
              </div>
              <div>
                <p className="text-xs text-muted-foreground mb-1">Storage</p>
                <p className="text-sm font-medium">{formatPlanResource(server.allocated_disk)}</p>
              </div>
            </div>
          )}

          {/* Cost Card */}
          {server.total_cost !== undefined && (
            <div className="flex items-start gap-4 p-4 rounded-xl bg-surface/50 border border-border/50">
              <div className="p-2.5 rounded-lg bg-chart-1/10">
                <DollarSign className="w-4 h-4 text-chart-1" />
              </div>
              <div>
                <p className="text-xs text-muted-foreground mb-1">Total Cost</p>
                <p className="text-sm font-medium">{server.total_cost} NUKE</p>
              </div>
            </div>
          )}

          {/* Expiration Card */}
          {server.expires_at && (
            <div className="flex items-start gap-4 p-4 rounded-xl bg-surface/50 border border-border/50">
              <div className="p-2.5 rounded-lg bg-destructive/10">
                <Clock className="w-4 h-4 text-destructive" />
              </div>
              <div>
                <p className="text-xs text-muted-foreground mb-1">Expires</p>
                <p className="text-sm font-medium">{formatDate(server.expires_at)}</p>
              </div>
            </div>
          )}

          {/* Stop Reason Card */}
          {server.stop_reason && (
            <div className="flex items-start gap-4 p-4 rounded-xl bg-surface/50 border border-border/50">
              <div className="p-2.5 rounded-lg bg-amber-500/10">
                <AlertTriangle className="w-4 h-4 text-amber-400" />
              </div>
              <div>
                <p className="text-xs text-muted-foreground mb-1">Stop Reason</p>
                <p className="text-sm font-medium capitalize">
                  {server.stop_reason.replace(/_/g, ' ')}
                </p>
              </div>
            </div>
          )}

          {/* External URL Card — full width at bottom */}
          {server.external_url && (
            <div className="flex items-start gap-4 p-4 rounded-xl bg-surface/50 border border-border/50 sm:col-span-2 lg:col-span-3">
              <div className="p-2.5 rounded-lg bg-chart-4/10">
                <Globe className="w-4 h-4 text-chart-4" />
              </div>
              <div className="min-w-0 flex-1 overflow-hidden">
                <p className="text-xs text-muted-foreground mb-1">External URL</p>
                <ExternalUrlLink
                  server={server}
                  onStart={() => startServerAsync(server)}
                  requestReason={() => promptAccessReason(server, 'open')}
                  isOperationPending={isOperationPending}
                  canAccess={canAccessServer(server)}
                  isOwnServer={isOwnServer(server)}
                />
              </div>
            </div>
          )}
        </div>
      </motion.div>

      <ServerProvenancePanel server={server} />

      {/* Tabs */}
      <div className="flex items-center gap-1 border-b border-border">
        {['overview', 'logs', 'tasks'].map((tab: string) => (
          <button
            key={tab}
            onClick={() => setActiveTab(tab as 'overview' | 'logs' | 'tasks')}
            className={cn(
              'px-4 py-2 text-sm font-medium capitalize transition-colors relative',
              activeTab === tab ? 'text-primary' : 'text-muted-foreground hover:text-foreground'
            )}
          >
            {tab}
            {activeTab === tab && (
              <span className="absolute bottom-0 left-0 right-0 h-0.5 bg-primary transition-all duration-200" />
            )}
          </button>
        ))}
      </div>

      {/* Tab Content */}
      {activeTab === 'overview' && (
        <div className="space-y-6">
          {/* Volume Mounts */}
          {server.volume_mounts && server.volume_mounts.length > 0 && (
            <motion.div
              className="bubble p-5"
              initial={{ opacity: 0, y: 20 }}
              animate={{ opacity: 1, y: 0 }}
              transition={{ delay: 0.05, ...springs.gentle }}
            >
              <div className="flex items-center gap-2 mb-4">
                <HardDrive className="w-4 h-4 text-primary" />
                <h3 className="text-base font-semibold">Volume Mounts</h3>
              </div>
              <div className="space-y-2">
                {server.volume_mounts.map((mount, idx) => (
                  <div
                    key={idx}
                    className={cn(
                      'flex items-center justify-between p-3 rounded-lg border',
                      mount.is_primary
                        ? 'bg-primary/5 border-primary/20'
                        : 'bg-surface/50 border-border/50'
                    )}
                  >
                    <div className="flex items-center gap-3">
                      <div
                        className={cn(
                          'p-1.5 rounded',
                          mount.mode === 'read_write'
                            ? 'bg-emerald-500/10 text-emerald-400'
                            : 'bg-amber-500/10 text-amber-400'
                        )}
                      >
                        <HardDrive className="w-3.5 h-3.5" />
                      </div>
                      <div>
                        <p className="text-sm font-medium">
                          {mount.volume?.display_name || mount.volume?.name || mount.volume_id}
                          {mount.is_primary && (
                            <span className="ml-1.5 text-xs text-primary">(primary)</span>
                          )}
                        </p>
                        <p className="text-xs text-muted-foreground font-mono">
                          {mount.mount_path}
                        </p>
                      </div>
                    </div>
                    <span
                      className={cn(
                        'text-xs px-2 py-0.5 rounded-full font-medium',
                        mount.mode === 'read_write'
                          ? 'bg-emerald-500/10 text-emerald-400'
                          : 'bg-amber-500/10 text-amber-400'
                      )}
                    >
                      {mount.mode === 'read_write' ? 'RW' : 'RO'}
                    </span>
                  </div>
                ))}
              </div>
            </motion.div>
          )}
          {/* Connection Status */}
          <div className="flex items-center gap-2">
            <div
              className={cn(
                'w-2 h-2 rounded-full transition-colors',
                isLive ? 'bg-emerald-400 live-pulse' : 'bg-muted-foreground'
              )}
            />
            <span className="text-xs text-muted-foreground">
              {isLive
                ? 'Live metrics'
                : server.status === 'paused'
                  ? 'Server paused'
                  : server.status === 'stopped'
                    ? 'Server stopped'
                    : 'Connecting...'}
            </span>
          </div>

          {/* Metric Cards Grid */}
          <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
            <MetricCard
              title="CPU Usage"
              value={`${currentMetrics.cpu.toFixed(1)}%`}
              subtitle={
                server.allocated_cpu ? `${server.allocated_cpu} cores allocated` : undefined
              }
              icon={Cpu}
              iconColor="text-chart-1"
              bgColor="bg-chart-1/10"
              gaugeValue={currentMetrics.cpu}
            />

            <MetricCard
              title="Memory"
              value={`${currentMetrics.memory.toFixed(1)}%`}
              subtitle={
                currentMetrics.memoryCache > 0
                  ? `${formatBytes(currentMetrics.memoryUsed)} / ${formatBytes(currentMetrics.memoryTotal)} · ${formatBytes(currentMetrics.memoryCache)} cache`
                  : `${formatBytes(currentMetrics.memoryUsed)} / ${formatBytes(currentMetrics.memoryTotal)}`
              }
              icon={Zap}
              iconColor="text-chart-2"
              bgColor="bg-chart-2/10"
              gaugeValue={currentMetrics.memory}
            />

            <MetricCard
              title="Disk I/O"
              value={`${formatBytes(diskReadRate + diskWriteRate)}/s`}
              subtitle={`${formatBytes(diskReadRate)}/s read · ${formatBytes(diskWriteRate)}/s write`}
              icon={HardDrive}
              iconColor="text-chart-3"
              bgColor="bg-chart-3/10"
            />

            <MetricCard
              title="Network"
              value={`${formatBytes(networkRxRate + networkTxRate)}/s`}
              subtitle={
                <div className="flex items-center gap-3">
                  <span className="flex items-center gap-1">
                    <ArrowDown className="w-3 h-3 text-chart-4" />
                    {formatBytes(networkRxRate)}/s
                  </span>
                  <span className="flex items-center gap-1">
                    <ArrowUp className="w-3 h-3 text-destructive" />
                    {formatBytes(networkTxRate)}/s
                  </span>
                </div>
              }
              icon={Network}
              iconColor="text-chart-4"
              bgColor="bg-chart-4/10"
            />
          </div>

          {/* Charts Grid */}
          <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
            <motion.div
              className="bubble p-5 overflow-hidden"
              initial={{ opacity: 0, y: 20 }}
              animate={{ opacity: 1, y: 0 }}
              transition={{ delay: 0.2, ...springs.gentle }}
            >
              <div className="flex items-start justify-between mb-4">
                <div>
                  <h3 className="text-base font-semibold">CPU Usage</h3>
                  <p className="text-sm text-muted-foreground mt-0.5">Average CPU utilization</p>
                </div>
                <Activity className="w-4 h-4 text-muted-foreground mt-1" />
              </div>
              <MetricsAreaChart
                data={chartData}
                series={[{ key: 'cpu', name: 'CPU', color: 'var(--chart-1)' }]}
                height={240}
                yTickFormatter={formatters.percent}
              />
            </motion.div>

            <motion.div
              className="bubble p-5 overflow-hidden"
              initial={{ opacity: 0, y: 20 }}
              animate={{ opacity: 1, y: 0 }}
              transition={{ delay: 0.3, ...springs.gentle }}
            >
              <div className="flex items-start justify-between mb-4">
                <div>
                  <h3 className="text-base font-semibold">Memory Usage</h3>
                  <p className="text-sm text-muted-foreground mt-0.5">
                    Memory utilization over time
                  </p>
                </div>
                <Zap className="w-4 h-4 text-muted-foreground mt-1" />
              </div>
              <MetricsAreaChart
                data={chartData}
                series={[{ key: 'memory', name: 'Memory', color: 'var(--chart-2)' }]}
                height={240}
                yTickFormatter={formatters.percent}
              />
            </motion.div>

            <motion.div
              className="bubble p-5 overflow-hidden"
              initial={{ opacity: 0, y: 20 }}
              animate={{ opacity: 1, y: 0 }}
              transition={{ delay: 0.35, ...springs.gentle }}
            >
              <div className="flex items-start justify-between mb-4">
                <div>
                  <h3 className="text-base font-semibold">Disk I/O</h3>
                  <p className="text-sm text-muted-foreground mt-0.5">
                    Read/Write bytes per second
                  </p>
                </div>
                <HardDrive className="w-4 h-4 text-muted-foreground mt-1" />
              </div>
              <MetricsAreaChart
                data={chartData}
                series={[
                  { key: 'diskRead', name: 'Read', color: 'var(--chart-3)' },
                  { key: 'diskWrite', name: 'Write', color: 'var(--destructive)' },
                ]}
                height={240}
                yTickFormatter={formatters.bytesPerSecond}
                tooltipFormatter={(data) => [
                  {
                    label: 'Write',
                    value: formatters.bytesPerSecond(Number(data.diskWrite || 0)),
                    color: 'var(--destructive)',
                  },
                  {
                    label: 'Read',
                    value: formatters.bytesPerSecond(Number(data.diskRead || 0)),
                    color: 'var(--chart-3)',
                  },
                  {
                    label: 'Total',
                    value: formatters.bytesPerSecond(Number(data.diskTotal || 0)),
                    color: undefined,
                  },
                ]}
              />
            </motion.div>

            <motion.div
              className="bubble p-5 overflow-hidden"
              initial={{ opacity: 0, y: 20 }}
              animate={{ opacity: 1, y: 0 }}
              transition={{ delay: 0.4, ...springs.gentle }}
            >
              <div className="flex items-start justify-between mb-4">
                <div>
                  <h3 className="text-base font-semibold">Network Traffic</h3>
                  <p className="text-sm text-muted-foreground mt-0.5">
                    Network traffic of interfaces
                  </p>
                </div>
                <Network className="w-4 h-4 text-muted-foreground mt-1" />
              </div>
              <MetricsAreaChart
                data={chartData}
                series={[
                  { key: 'networkRx', name: 'RX (Download)', color: 'var(--chart-4)' },
                  { key: 'networkTx', name: 'TX (Upload)', color: 'var(--destructive)' },
                ]}
                height={240}
                yTickFormatter={formatters.bytesPerSecond}
                tooltipFormatter={(data) => [
                  {
                    label: 'TX (Upload)',
                    value: formatters.bytesPerSecond(Number(data.networkTx || 0)),
                    color: 'var(--destructive)',
                  },
                  {
                    label: 'RX (Download)',
                    value: formatters.bytesPerSecond(Number(data.networkRx || 0)),
                    color: 'var(--chart-4)',
                  },
                  {
                    label: 'Total',
                    value: formatters.bytesPerSecond(Number(data.networkTotal || 0)),
                    color: undefined,
                  },
                ]}
              />
            </motion.div>
          </div>
        </div>
      )}

      <ScheduleDialog
        open={showScheduleDialog}
        onOpenChange={setShowScheduleDialog}
        serverId={serverId}
      />

      <DeployServerDialog
        open={recoveryDeployOpen && showRecovery}
        onOpenChange={setRecoveryDeployOpen}
        plans={plans}
        environments={environments}
        volumes={volumes}
        defaultUsername={user?.username}
        defaultPlanId={user?.preferences?.default_plan as string | undefined}
        defaultEnvironmentId={user?.preferences?.default_environment as string | undefined}
        initialValues={recoveryPrefill}
        isPending={createServer.isPending}
        error={createServer.error}
        onViewQueued={(request) => {
          setRecoveryDeployOpen(false)
          void navigate({ to: '/servers', search: { tab: 'queue', request } })
        }}
        onDeploy={(data) => {
          createServer.mutate(data, {
            onSuccess: (result) => {
              if (useAuthStore.getState().user?.id !== user?.id) return
              setRecoveryDeployOpen(false)
              if (isQueuedServer(result)) {
                void navigate({
                  to: '/servers',
                  search: { tab: 'queue', request: result.queue_id },
                })
              } else {
                void navigate({ to: '/servers/$serverId', params: { serverId: result.id } })
              }
            },
          })
        }}
      />

      {activeTab === 'logs' && (
        <motion.div
          className="bubble p-5"
          initial={{ opacity: 0, y: 20 }}
          animate={{ opacity: 1, y: 0 }}
          transition={springs.gentle}
        >
          <LogViewer
            logs={logsData?.logs || ''}
            status={logsData?.status as 'running' | 'stopped' | 'error'}
            tail={logsData?.tail}
            isLoading={logsLoading}
            onPauseChange={setLogsPaused}
            onDownload={async () => {
              try {
                await api.download(
                  `/servers/${serverId}/logs/download?tail=1000`,
                  `server-${serverId}-logs.txt`
                )
              } catch (error) {
                useToastStore.getState().addToast({
                  type: 'error',
                  title: 'Log download failed',
                  message: error instanceof Error ? error.message : 'Could not download logs.',
                  duration: 8000,
                })
              }
            }}
          />
        </motion.div>
      )}
      {activeTab === 'tasks' && (
        <motion.div
          className="bubble p-5"
          initial={{ opacity: 0, y: 20 }}
          animate={{ opacity: 1, y: 0 }}
          transition={springs.gentle}
        >
          <TasksTable
            tasks={tasksData?.tasks || []}
            status={tasksData?.status as 'running' | 'stopped' | 'error'}
            isLoading={tasksLoading}
          />
        </motion.div>
      )}
      {dialog}
      {reasonDialog}
    </div>
  )
}
