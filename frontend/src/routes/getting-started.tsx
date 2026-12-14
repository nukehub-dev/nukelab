// SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
// SPDX-License-Identifier: BSD-2-Clause

import { createFileRoute, Link } from '@tanstack/react-router'
import { CreditCard, HardDrive, LifeBuoy, ListChecks, Rocket, Server, Timer } from 'lucide-react'
import { GettingStartedCard } from '../components/onboarding/getting-started-card'
import { ResourcePageLayout } from '../components/layout/resource-page-layout'
import { useEnvironments } from '../hooks/use-environments'
import { useOnboarding } from '../hooks/use-onboarding'
import { usePlans } from '../hooks/use-plans'
import { useServers } from '../hooks/use-servers'
import { useVolumes } from '../hooks/use-volumes'
import {
  describeDeployCost,
  resolveDeployDefaults,
  summarizeDeployEnvironment,
  summarizeDeployPlan,
} from '../lib/deploy-defaults'
import { hasOpenedServer } from '../lib/onboarding'
import { isServerPlan } from '../lib/plan-availability'
import { cn } from '../lib/utils'
import { PERMISSIONS, useAuthStore } from '../stores/auth-store'

export const Route = createFileRoute('/getting-started')({
  component: GettingStartedPage,
})

const RESOURCE_LINKS = [
  {
    label: 'Deploy a server',
    detail: 'Launch with the starter plan and environment preselected.',
    icon: Rocket,
    to: '/servers',
    search: { deploy: true },
  },
  {
    label: 'Server queue',
    detail: 'See queued requests and honest fit estimates while capacity is busy.',
    icon: Timer,
    to: '/servers',
    search: { tab: 'queue' },
  },
  {
    label: 'Volumes',
    detail: 'Private storage you can create, reuse, and mount into servers.',
    icon: HardDrive,
    to: '/volumes',
  },
  {
    label: 'Plans',
    detail: 'Compare sizes and hourly costs before you launch.',
    icon: CreditCard,
    to: '/plans',
  },
  {
    label: 'Support',
    detail: 'Ask for help if setup or a launch does not work as expected.',
    icon: LifeBuoy,
    to: '/support',
  },
] as const

function GettingStartedPage() {
  const currentUser = useAuthStore((state) => state.user)
  const hasPermission = useAuthStore((state) => state.hasPermission)
  const canAccessAdmin = hasPermission(PERMISSIONS.ADMIN_ACCESS)
  const { data: servers = [] } = useServers()
  const { data: volumes = [] } = useVolumes()
  const { data: plansData } = usePlans({ is_active: true, limit: 100 })
  const { data: environmentsData } = useEnvironments({ is_active: true, limit: 100 })

  const myServers =
    currentUser?.id !== undefined
      ? servers.filter((server) => server.user_id === currentUser.id)
      : servers
  const plans = (plansData?.data ?? []).filter(isServerPlan)
  const environments = environmentsData?.data ?? []
  const deployDefaults = resolveDeployDefaults({
    plans,
    environments,
    savedPlanId:
      typeof currentUser?.preferences?.default_plan === 'string'
        ? currentUser.preferences.default_plan
        : undefined,
    savedEnvironmentId:
      typeof currentUser?.preferences?.default_environment === 'string'
        ? currentUser.preferences.default_environment
        : undefined,
    canAccessAdmin,
  })
  const catalogReady = deployDefaults.plans.length > 0 && deployDefaults.environments.length > 0
  const savedDefaultNotice =
    deployDefaults.savedPlanStale || deployDefaults.savedEnvironmentStale
      ? `Your saved default ${
          deployDefaults.savedPlanStale ? 'plan' : ''
        }${deployDefaults.savedPlanStale && deployDefaults.savedEnvironmentStale ? ' and ' : ''}${
          deployDefaults.savedEnvironmentStale ? 'environment' : ''
        } is no longer available. Choose a current option when you launch.`
      : null

  const onboarding = useOnboarding({
    hasPlan: deployDefaults.plan !== null,
    hasEnvironment: deployDefaults.environment !== null,
    hasVolume: volumes.length > 0 || myServers.length > 0,
    hasServer: myServers.length > 0,
    hasOpenedServer: hasOpenedServer(myServers),
  })

  return (
    <ResourcePageLayout
      title="Getting started"
      subtitle="Your first server, step by step"
      icon={ListChecks}
      backTo="/"
    >
      <GettingStartedCard
        checklist={onboarding.checklist}
        deployReady={catalogReady}
        staleNotice={savedDefaultNotice}
        facts={[
          {
            label: 'Plan',
            value: summarizeDeployPlan(deployDefaults.plan, deployDefaults.plans.length),
          },
          {
            label: 'Environment',
            value: summarizeDeployEnvironment(
              deployDefaults.environment,
              deployDefaults.environments.length
            ),
          },
          { label: 'Storage', value: 'Private volume, created or reused when you launch' },
          { label: 'Cost', value: describeDeployCost(deployDefaults.plan) },
        ]}
      />

      {!catalogReady && (
        <p role="status" className="text-sm text-muted-foreground">
          {canAccessAdmin
            ? 'NukeLab is not ready for first launches yet: publish an active public environment and a plan available to users in Admin → Setup.'
            : 'Deployments are not available yet because the catalog is still being set up. Contact support if this persists.'}
        </p>
      )}

      <section aria-labelledby="getting-started-resources-heading" className="space-y-3">
        <h2
          id="getting-started-resources-heading"
          className="text-xs font-semibold uppercase tracking-widest text-muted-foreground"
        >
          Useful next steps
        </h2>
        <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
          {RESOURCE_LINKS.map((link) => (
            <Link
              key={link.label}
              to={link.to}
              {...('search' in link ? { search: link.search } : {})}
              className={cn(
                'bubble group flex items-start gap-3 p-4 transition-colors hover:border-primary/50'
              )}
            >
              <span className="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-primary/10 text-primary ring-1 ring-primary/20">
                <link.icon className="h-4 w-4" aria-hidden="true" />
              </span>
              <span className="min-w-0">
                <span className="block text-sm font-medium">{link.label}</span>
                <span className="mt-0.5 block text-xs text-muted-foreground">{link.detail}</span>
              </span>
            </Link>
          ))}
          {myServers.length > 0 && (
            <Link
              to="/servers"
              className="bubble group flex items-start gap-3 p-4 transition-colors hover:border-primary/50"
            >
              <span className="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-primary/10 text-primary ring-1 ring-primary/20">
                <Server className="h-4 w-4" aria-hidden="true" />
              </span>
              <span className="min-w-0">
                <span className="block text-sm font-medium">Your servers</span>
                <span className="mt-0.5 block text-xs text-muted-foreground">
                  {myServers.length} server{myServers.length === 1 ? '' : 's'} — open one to finish
                  the checklist.
                </span>
              </span>
            </Link>
          )}
        </div>
      </section>
    </ResourcePageLayout>
  )
}
