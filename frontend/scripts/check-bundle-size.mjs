// SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
// SPDX-License-Identifier: BSD-2-Clause
//
// Report the production bundle size by asset class and compare it against
// per-class budgets. Report-only by default: over-budget assets are printed
// as warnings and the exit code stays 0 so the Lint Frontend job never fails
// on bundle growth alone. Pass --enforce (or set BUNDLE_CHECK_ENFORCE=1) to
// exit 1 when a budget is exceeded; CI can adopt that once the budgets below
// have soaked for a release.
//
// Budgets are set from the 2.5.0-baseline build (December 2026) with roughly
// 15% headroom. When a budget is intentionally raised, record the new
// baseline build and date next to the change.

import { existsSync, readFileSync, readdirSync } from 'node:fs'
import { basename, join } from 'node:path'
import { gzipSync } from 'node:zlib'
import { pathToFileURL } from 'node:url'

const KiB = 1024

export const BUDGETS = {
  entry: {
    maxFileBytes: 350 * KiB,
    maxFileGzipBytes: 115 * KiB,
    maxTotalBytes: 350 * KiB,
    maxTotalGzipBytes: 115 * KiB,
  },
  vendor: {
    maxFileBytes: 420 * KiB,
    maxFileGzipBytes: 125 * KiB,
    maxTotalBytes: 1400 * KiB,
    maxTotalGzipBytes: 440 * KiB,
  },
  route: {
    maxFileBytes: 75 * KiB,
    maxFileGzipBytes: 25 * KiB,
    maxTotalBytes: 1024 * KiB,
    maxTotalGzipBytes: 300 * KiB,
  },
  css: {
    maxFileBytes: 200 * KiB,
    maxFileGzipBytes: 45 * KiB,
    maxTotalBytes: 200 * KiB,
    maxTotalGzipBytes: 45 * KiB,
  },
  jsTotal: {
    maxTotalBytes: 2750 * KiB,
    maxTotalGzipBytes: 800 * KiB,
  },
}

const ASSET_CLASSES = ['entry', 'vendor', 'route', 'css', 'other']

function stemOf(fileName) {
  const withoutExt = basename(fileName).replace(/\.[^.]+$/, '')
  // Vite appends "-<hash>"; drop the final segment so "admin.jobs-<hash>"
  // yields "admin.jobs" and "index-<hash>" yields "index".
  const lastDash = withoutExt.lastIndexOf('-')
  return lastDash > 0 ? withoutExt.slice(0, lastDash) : withoutExt
}

/**
 * Classify one built asset. The entry chunk is the module script referenced
 * by dist/index.html (falling back to the index-*.js convention). Route
 * chunks are TanStack auto-split chunks whose stem contains a dot
 * (admin.jobs, servers._serverId, ...). Remaining JS is shared/vendor code.
 */
export function classifyAsset(fileName, entryNames = new Set()) {
  const name = basename(fileName)
  if (name.endsWith('.map')) return 'map'
  if (name.endsWith('.css')) return 'css'
  if (!name.endsWith('.js')) return 'other'
  if (entryNames.has(name) || /^index-[^/]+\.js$/.test(name)) return 'entry'
  if (stemOf(name).includes('.')) return 'route'
  return 'vendor'
}

function entryNamesFromIndexHtml(distDir) {
  const names = new Set()
  const indexHtml = join(distDir, 'index.html')
  if (!existsSync(indexHtml)) return names
  const html = readFileSync(indexHtml, 'utf8')
  // Only the module entry script counts as the entry chunk; the many
  // modulepreload links for its imports stay in their own classes.
  for (const match of html.matchAll(/<script[^>]*type="module"[^>]*src="[^"]*\/([^"/]+\.js)"/g)) {
    names.add(match[1])
  }
  if (names.size === 0) {
    for (const match of html.matchAll(/<script[^>]*src="[^"]*\/([^"/]+\.js)"/g)) {
      names.add(match[1])
    }
  }
  return names
}

export function collectAssets(distDir) {
  const entryNames = entryNamesFromIndexHtml(distDir)
  const assets = []
  const walk = (dir) => {
    for (const entry of readdirSync(dir, { withFileTypes: true })) {
      const path = join(dir, entry.name)
      if (entry.isDirectory()) {
        walk(path)
      } else if (entry.isFile()) {
        const bytes = readFileSync(path)
        assets.push({
          file: basename(path),
          class: classifyAsset(path, entryNames),
          bytes: bytes.length,
          gzipBytes:
            entry.name.endsWith('.js') || entry.name.endsWith('.css')
              ? gzipSync(bytes).length
              : bytes.length,
        })
      }
    }
  }
  walk(distDir)
  return assets.sort((a, b) => b.bytes - a.bytes)
}

export function summarizeAssets(assets) {
  const summary = {}
  for (const cls of [...ASSET_CLASSES, 'map']) {
    summary[cls] = { files: 0, bytes: 0, gzipBytes: 0, largest: null }
  }
  for (const asset of assets) {
    const bucket = summary[asset.class]
    bucket.files += 1
    bucket.bytes += asset.bytes
    bucket.gzipBytes += asset.gzipBytes
    if (!bucket.largest || asset.bytes > bucket.largest.bytes) {
      bucket.largest = { file: asset.file, bytes: asset.bytes, gzipBytes: asset.gzipBytes }
    }
  }
  summary.jsTotal = {
    bytes: summary.entry.bytes + summary.vendor.bytes + summary.route.bytes,
    gzipBytes: summary.entry.gzipBytes + summary.vendor.gzipBytes + summary.route.gzipBytes,
  }
  return summary
}

export function checkBudgets(summary, budgets = BUDGETS) {
  const violations = []
  const check = (label, actual, budget, budgetName) => {
    if (budget !== undefined && actual > budget) {
      violations.push({ label, actual, budget, budgetName })
    }
  }
  for (const cls of ['entry', 'vendor', 'route', 'css']) {
    const budget = budgets[cls]
    const bucket = summary[cls]
    if (!budget || !bucket) continue
    check(`${cls} total`, bucket.bytes, budget.maxTotalBytes, 'maxTotalBytes')
    check(`${cls} total (gzip)`, bucket.gzipBytes, budget.maxTotalGzipBytes, 'maxTotalGzipBytes')
    if (bucket.largest) {
      check(
        `${cls} largest file ${bucket.largest.file}`,
        bucket.largest.bytes,
        budget.maxFileBytes,
        'maxFileBytes'
      )
      check(
        `${cls} largest file ${bucket.largest.file} (gzip)`,
        bucket.largest.gzipBytes,
        budget.maxFileGzipBytes,
        'maxFileGzipBytes'
      )
    }
  }
  if (budgets.jsTotal) {
    check('js total', summary.jsTotal.bytes, budgets.jsTotal.maxTotalBytes, 'maxTotalBytes')
    check(
      'js total (gzip)',
      summary.jsTotal.gzipBytes,
      budgets.jsTotal.maxTotalGzipBytes,
      'maxTotalGzipBytes'
    )
  }
  return violations
}

function formatKiB(bytes) {
  return `${(bytes / KiB).toFixed(1)} KiB`
}

function printReport(summary, violations, enforce) {
  console.log('Bundle size by class (raw / gzip):')
  for (const cls of [...ASSET_CLASSES, 'map']) {
    const bucket = summary[cls]
    const largest = bucket.largest
      ? ` largest: ${bucket.largest.file} (${formatKiB(bucket.largest.bytes)})`
      : ''
    console.log(
      `  ${cls.padEnd(6)} files=${String(bucket.files).padStart(3)} ${formatKiB(bucket.bytes).padStart(9)} / ${formatKiB(bucket.gzipBytes).padStart(9)}${largest}`
    )
  }
  console.log(
    `  jsTotal files=${summary.entry.files + summary.vendor.files + summary.route.files} ${formatKiB(summary.jsTotal.bytes)} / ${formatKiB(summary.jsTotal.gzipBytes)} (gzip)`
  )
  if (violations.length === 0) {
    console.log('Bundle budgets: all within budget.')
    return
  }
  const mode = enforce
    ? 'over budget (enforced)'
    : 'over budget (report-only; pass --enforce to fail)'
  console.log(`Bundle budgets: ${violations.length} exceeded, ${mode}:`)
  for (const violation of violations) {
    console.log(
      `  - ${violation.label}: ${formatKiB(violation.actual)} > ${formatKiB(violation.budget)} (${violation.budgetName})`
    )
  }
}

function parseArgs(argv) {
  const options = {
    distDir: 'dist',
    enforce: process.env.BUNDLE_CHECK_ENFORCE === '1',
    json: false,
  }
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i]
    if (arg === '--enforce') options.enforce = true
    else if (arg === '--json') options.json = true
    else if (arg === '--dist') {
      const value = argv[i + 1]
      if (!value) throw new Error('--dist requires a directory')
      options.distDir = value
      i += 1
    } else if (arg.startsWith('--dist=')) options.distDir = arg.slice('--dist='.length)
    else throw new Error(`Unknown argument: ${arg}`)
  }
  return options
}

function main() {
  let options
  try {
    options = parseArgs(process.argv.slice(2))
  } catch (error) {
    console.error(`check-bundle-size: ${error.message}`)
    console.error('Usage: node scripts/check-bundle-size.mjs [--dist <dir>] [--enforce] [--json]')
    process.exitCode = 2
    return
  }
  if (!existsSync(options.distDir)) {
    console.error(
      `check-bundle-size: dist directory not found: ${options.distDir} (run npm run build first)`
    )
    process.exitCode = 2
    return
  }
  const assets = collectAssets(options.distDir)
  const summary = summarizeAssets(assets)
  const violations = checkBudgets(summary)
  if (options.json) {
    console.log(JSON.stringify({ summary, violations, enforce: options.enforce }, null, 2))
  } else {
    printReport(summary, violations, options.enforce)
  }
  if (options.enforce && violations.length > 0) {
    process.exitCode = 1
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  main()
}
