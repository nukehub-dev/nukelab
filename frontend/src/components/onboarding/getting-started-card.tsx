// SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
// SPDX-License-Identifier: BSD-2-Clause

import { Link } from '@tanstack/react-router'
import { motion } from 'framer-motion'
import { ArrowRight, CheckCircle2, Circle, ListChecks, Rocket } from 'lucide-react'
import type { OnboardingChecklist } from '../../types/api'
import { buttonVariants } from '../ui/button-variants'
import { cn } from '../../lib/utils'

interface StepDefinition {
  key: keyof OnboardingChecklist
  label: string
  detail: string
}

const STEPS: StepDefinition[] = [
  {
    key: 'plan',
    label: 'Review your plan',
    detail:
      'A starter plan is preselected so you do not have to size your first server from scratch.',
  },
  {
    key: 'environment',
    label: 'Review your environment',
    detail:
      'A starter environment is preselected; change it in the deploy dialog if you need another image.',
  },
  {
    key: 'volume',
    label: 'Private storage',
    detail: 'A private volume is created for your server, or an existing one is reused at launch.',
  },
  {
    key: 'launch',
    label: 'Launch your first server',
    detail: 'Capacity and cost are confirmed when you submit the deploy dialog.',
  },
  {
    key: 'open',
    label: 'Open your server',
    detail: 'Open the running server to start working in it.',
  },
]

export interface GettingStartedFacts {
  label: string
  value: string
}

interface GettingStartedCardProps {
  checklist: OnboardingChecklist
  /** False when the catalog cannot deploy yet (missing plan/environment). */
  deployReady: boolean
  facts?: GettingStartedFacts[]
  staleNotice?: string | null
  /** When set, renders a dismiss control (dashboard card). */
  onDismiss?: () => void
  dismissing?: boolean
}

export function GettingStartedCard({
  checklist,
  deployReady,
  facts = [],
  staleNotice,
  onDismiss,
  dismissing = false,
}: GettingStartedCardProps) {
  return (
    <motion.section
      id="getting-started"
      initial={{ opacity: 0, y: 20 }}
      animate={{ opacity: 1, y: 0 }}
      transition={{ duration: 0.4, ease: 'easeOut' }}
      aria-labelledby="getting-started-heading"
      className="bubble relative overflow-hidden p-6 lg:p-8 scroll-mt-28"
    >
      <div
        aria-hidden="true"
        className="pointer-events-none absolute inset-0 bg-gradient-to-br from-primary/10 via-transparent to-transparent"
      />
      <div className="relative flex flex-col gap-6 lg:flex-row lg:items-start lg:justify-between">
        <div className="max-w-xl space-y-4">
          <div className="flex items-center gap-3">
            <div className="flex h-11 w-11 items-center justify-center rounded-xl bg-primary/10 text-primary ring-1 ring-primary/20">
              <Rocket className="h-5 w-5" />
            </div>
            <span className="text-xs font-semibold uppercase tracking-widest text-primary">
              Get started
            </span>
          </div>
          <div className="space-y-2">
            <h2 id="getting-started-heading" className="text-xl font-semibold lg:text-2xl">
              Create your first simulation server
            </h2>
            <p className="text-sm text-muted-foreground">
              Review the starting setup below and change anything you need before launching.
              Capacity is confirmed when you submit.
            </p>
          </div>
          <ol className="space-y-2">
            {STEPS.map((step) => {
              const done = checklist[step.key]
              return (
                <li key={step.key} className="flex items-start gap-2.5">
                  {done ? (
                    <CheckCircle2
                      className="mt-0.5 h-4 w-4 shrink-0 text-emerald-400"
                      aria-hidden="true"
                    />
                  ) : (
                    <Circle
                      className="mt-0.5 h-4 w-4 shrink-0 text-muted-foreground"
                      aria-hidden="true"
                    />
                  )}
                  <span className="min-w-0">
                    <span
                      className={cn(
                        'block text-sm font-medium',
                        done && 'text-muted-foreground line-through decoration-muted-foreground/50'
                      )}
                    >
                      {step.label}
                    </span>
                    <span className="block text-xs text-muted-foreground">{step.detail}</span>
                  </span>
                </li>
              )
            })}
          </ol>
          <div className="flex flex-wrap items-center gap-3">
            {deployReady ? (
              <Link
                to="/servers"
                search={{ deploy: true }}
                className={cn(buttonVariants({ size: 'lg' }), 'group shadow-lg shadow-primary/20')}
              >
                <Rocket className="h-4 w-4" aria-hidden="true" />
                Review your first server
                <ArrowRight
                  className="h-4 w-4 transition-transform group-hover:translate-x-0.5"
                  aria-hidden="true"
                />
              </Link>
            ) : (
              <Link to="/getting-started" className={cn(buttonVariants({ size: 'lg' }), 'group')}>
                <ListChecks className="h-4 w-4" aria-hidden="true" />
                Open getting started
                <ArrowRight
                  className="h-4 w-4 transition-transform group-hover:translate-x-0.5"
                  aria-hidden="true"
                />
              </Link>
            )}
            <Link
              to="/plans"
              className="text-sm font-medium text-muted-foreground transition-colors hover:text-foreground"
            >
              Browse plans
            </Link>
            {onDismiss && (
              <button
                type="button"
                onClick={onDismiss}
                disabled={dismissing}
                className="text-sm font-medium text-muted-foreground transition-colors hover:text-foreground disabled:opacity-50"
              >
                Dismiss
              </button>
            )}
          </div>
        </div>
        {facts.length > 0 && (
          <div className="w-full space-y-2 lg:max-w-md">
            <dl className="grid gap-2 sm:grid-cols-2">
              {facts.map((fact) => (
                <div
                  key={fact.label}
                  className="rounded-xl border border-border/50 bg-background/40 p-3"
                >
                  <dt className="text-[10px] font-medium uppercase tracking-wider text-muted-foreground">
                    {fact.label}
                  </dt>
                  <dd className="mt-0.5 text-xs font-medium break-words">{fact.value}</dd>
                </div>
              ))}
            </dl>
            {staleNotice && (
              <p role="status" className="text-xs text-amber-400">
                {staleNotice}
              </p>
            )}
            <p className="text-xs text-muted-foreground">
              You can change the preselected plan, environment and storage in the deploy dialog.
            </p>
          </div>
        )}
      </div>
    </motion.section>
  )
}
