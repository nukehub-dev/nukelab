// SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
// SPDX-License-Identifier: BSD-2-Clause
//
// Parse a Playwright JSON report and list tests that failed at least once
// before passing on a retry ("flaky" in Playwright terms), plus tests that
// still failed after all retries. This is reporting only: the script always
// exits 0 (unless the input is unreadable and --strict is passed) so it can
// never turn a green CI job red or mask a real failure, which the Playwright
// run itself already reported.

import { existsSync, readFileSync, writeFileSync } from 'node:fs'
import { pathToFileURL } from 'node:url'

function isPassed(result) {
  return result.status === 'passed'
}

function collectFromTest(testCase, file, titles, flakes, failures) {
  const results = testCase.results ?? []
  if (results.length === 0) return
  const title = [...titles, testCase.title].filter(Boolean).join(' > ')
  const failedAttempts = results.filter(
    (result) => !isPassed(result) && result.status !== 'skipped'
  )
  const last = results[results.length - 1]
  if (failedAttempts.length > 0 && isPassed(last)) {
    flakes.push({
      file,
      title,
      attempts: results.length,
      failedAttempts: failedAttempts.length,
      statuses: results.map((result) => result.status),
    })
  } else if (!isPassed(last) && last.status !== 'skipped') {
    failures.push({ file, title, attempts: results.length, statuses: results.map((r) => r.status) })
  }
}

function walkSuite(suite, flakes, failures) {
  const file = suite.file ?? ''
  const titles = suite.title ? [suite.title] : []
  for (const spec of suite.specs ?? []) {
    for (const testCase of spec.tests ?? []) {
      collectFromTest(testCase, file, titles, flakes, failures)
    }
  }
  for (const child of suite.suites ?? []) {
    walkSuite(child, flakes, failures)
  }
}

/**
 * Extract retry-then-pass flakes and final failures from a Playwright JSON
 * report object. A test is flaky when an earlier attempt failed (or timed
 * out / was interrupted) and the final attempt passed.
 */
export function collectFlakes(report) {
  const flakes = []
  const failures = []
  for (const suite of report?.suites ?? []) {
    walkSuite(suite, flakes, failures)
  }
  flakes.sort((a, b) => `${a.file}:${a.title}`.localeCompare(`${b.file}:${b.title}`))
  failures.sort((a, b) => `${a.file}:${a.title}`.localeCompare(`${b.file}:${b.title}`))
  const stats = report?.stats ?? {}
  return {
    flakes,
    failures,
    summary: {
      expected: stats.expected ?? 0,
      flaky: stats.flaky ?? flakes.length,
      failed: stats.unexpected ?? failures.length,
      skipped: stats.skipped ?? 0,
      durationMs: stats.duration ?? 0,
    },
  }
}

export function formatFlakeReport({ flakes, failures, summary }) {
  const lines = ['## Playwright flake report', '']
  lines.push(
    `- Expected/passed first try: ${summary.expected}`,
    `- Flaky (failed, then passed on retry): ${flakes.length}`,
    `- Failed after retries: ${failures.length}`,
    `- Skipped: ${summary.skipped}`,
    `- Duration: ${Math.round(summary.durationMs / 1000)}s`,
    ''
  )
  if (flakes.length === 0 && failures.length === 0) {
    lines.push('No flakes or failures recorded in this run.', '')
    return `${lines.join('\n')}`
  }
  if (flakes.length > 0) {
    lines.push('### Retry-then-pass (flaky)', '')
    for (const flake of flakes) {
      lines.push(
        `- \`${flake.file}\` ${flake.title} — ${flake.failedAttempts} failed attempt(s) of ${flake.attempts} (${flake.statuses.join(' → ')})`
      )
    }
    lines.push('')
  }
  if (failures.length > 0) {
    lines.push('### Failed after all retries', '')
    for (const failure of failures) {
      lines.push(
        `- \`${failure.file}\` ${failure.title} — ${failure.attempts} attempt(s) (${failure.statuses.join(' → ')})`
      )
    }
    lines.push('')
  }
  return `${lines.join('\n')}`
}

function parseArgs(argv) {
  const options = { input: 'test-results/playwright-results.json', output: null, strict: false }
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i]
    if (arg === '--strict') options.strict = true
    else if (arg === '--input') options.input = argv[++i]
    else if (arg.startsWith('--input=')) options.input = arg.slice('--input='.length)
    else if (arg === '--output') options.output = argv[++i]
    else if (arg.startsWith('--output=')) options.output = arg.slice('--output='.length)
    else throw new Error(`Unknown argument: ${arg}`)
  }
  return options
}

function main() {
  let options
  try {
    options = parseArgs(process.argv.slice(2))
  } catch (error) {
    console.error(`report-flakes: ${error.message}`)
    console.error(
      'Usage: node scripts/report-flakes.mjs [--input <playwright-json>] [--output <markdown>] [--strict]'
    )
    process.exitCode = 2
    return
  }
  if (!existsSync(options.input)) {
    const message = `report-flakes: no Playwright JSON report at ${options.input}; nothing to report.`
    if (options.output) writeFileSync(options.output, `# Playwright flake report\n\n${message}\n`)
    console.log(message)
    if (options.strict) process.exitCode = 1
    return
  }
  const report = JSON.parse(readFileSync(options.input, 'utf8'))
  const collected = collectFlakes(report)
  const markdown = formatFlakeReport(collected)
  if (options.output) {
    writeFileSync(options.output, markdown)
    console.log(
      `report-flakes: wrote ${options.output} (${collected.flakes.length} flaky, ${collected.failures.length} failed)`
    )
  } else {
    console.log(markdown)
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  main()
}
