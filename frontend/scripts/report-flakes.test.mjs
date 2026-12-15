// SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
// SPDX-License-Identifier: BSD-2-Clause

import { describe, expect, it } from 'vitest'
import { collectFlakes, formatFlakeReport } from './report-flakes.mjs'

function specWithResults(title, statuses) {
  return {
    file: 'example.spec.ts',
    title,
    tests: [
      {
        title,
        results: statuses.map((status, retry) => ({ status, retry })),
      },
    ],
  }
}

describe('collectFlakes', () => {
  it('detects retry-then-pass tests and final failures', () => {
    const report = {
      stats: { expected: 1, flaky: 1, unexpected: 1, skipped: 0, duration: 42000 },
      suites: [
        {
          file: 'example.spec.ts',
          title: 'example.spec.ts',
          specs: [
            specWithResults('passes first try', ['passed']),
            specWithResults('flaky timeout then pass', ['timedOut', 'passed']),
            specWithResults('always fails', ['failed', 'failed', 'failed']),
            specWithResults('skipped test', ['skipped']),
          ],
          suites: [],
        },
      ],
    }
    const { flakes, failures, summary } = collectFlakes(report)
    expect(flakes).toHaveLength(1)
    expect(flakes[0].title).toContain('flaky timeout then pass')
    expect(flakes[0].statuses).toEqual(['timedOut', 'passed'])
    expect(failures).toHaveLength(1)
    expect(failures[0].title).toContain('always fails')
    expect(summary.expected).toBe(1)
  })

  it('handles an empty report', () => {
    const { flakes, failures } = collectFlakes({ suites: [] })
    expect(flakes).toEqual([])
    expect(failures).toEqual([])
    expect(
      formatFlakeReport({
        flakes,
        failures,
        summary: { expected: 0, flaky: 0, failed: 0, skipped: 0, durationMs: 0 },
      })
    ).toContain('No flakes or failures')
  })
})
