// SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
// SPDX-License-Identifier: BSD-2-Clause

import { describe, expect, it } from 'vitest'
import { BUDGETS, checkBudgets, classifyAsset, summarizeAssets } from './check-bundle-size.mjs'

describe('classifyAsset', () => {
  it('classifies the index.html entry chunk as entry', () => {
    const entryNames = new Set(['index-AbC123.js'])
    expect(classifyAsset('index-AbC123.js', entryNames)).toBe('entry')
    expect(classifyAsset('index-AbC123.js')).toBe('entry')
  })

  it('classifies dotted TanStack chunks as route chunks', () => {
    expect(classifyAsset('admin.jobs-AbC123.js')).toBe('route')
    expect(classifyAsset('servers._serverId-AbC123.js')).toBe('route')
    expect(classifyAsset('jobs.index-AbC123.js')).toBe('route')
  })

  it('classifies remaining JS as vendor/shared', () => {
    expect(classifyAsset('generateCategoricalChart-AbC123.js')).toBe('vendor')
    expect(classifyAsset('proxy-AbC123.js')).toBe('vendor')
  })

  it('separates css, sourcemaps, and other assets', () => {
    expect(classifyAsset('index-AbC123.css')).toBe('css')
    expect(classifyAsset('index-AbC123.js.map')).toBe('map')
    expect(classifyAsset('maskable-icon-512x512.png')).toBe('other')
  })
})

describe('summarizeAssets and checkBudgets', () => {
  const assets = [
    { file: 'index-A.js', class: 'entry', bytes: 1000, gzipBytes: 300 },
    { file: 'vendor-B.js', class: 'vendor', bytes: 5000, gzipBytes: 1500 },
    { file: 'admin.jobs-C.js', class: 'route', bytes: 2000, gzipBytes: 600 },
    { file: 'index-A.js.map', class: 'map', bytes: 9000, gzipBytes: 9000 },
  ]

  it('totals each class and tracks the largest file', () => {
    const summary = summarizeAssets(assets)
    expect(summary.vendor.files).toBe(1)
    expect(summary.vendor.bytes).toBe(5000)
    expect(summary.route.largest.file).toBe('admin.jobs-C.js')
    expect(summary.jsTotal.bytes).toBe(8000)
    expect(summary.jsTotal.gzipBytes).toBe(2400)
    // Sourcemaps never pollute the JS totals.
    expect(summary.map.bytes).toBe(9000)
  })

  it('reports violations against tight budgets and passes loose ones', () => {
    const summary = summarizeAssets(assets)
    const tight = {
      entry: {
        maxFileBytes: 2000,
        maxFileGzipBytes: 2000,
        maxTotalBytes: 500,
        maxTotalGzipBytes: 2000,
      },
      vendor: {
        maxFileBytes: 99999,
        maxFileGzipBytes: 99999,
        maxTotalBytes: 99999,
        maxTotalGzipBytes: 99999,
      },
      route: {
        maxFileBytes: 99999,
        maxFileGzipBytes: 99999,
        maxTotalBytes: 99999,
        maxTotalGzipBytes: 99999,
      },
      css: { maxFileBytes: 1, maxFileGzipBytes: 1, maxTotalBytes: 1, maxTotalGzipBytes: 1 },
      jsTotal: { maxTotalBytes: 99999, maxTotalGzipBytes: 99999 },
    }
    const violations = checkBudgets(summary, tight)
    expect(violations).toHaveLength(1)
    expect(violations[0].label).toBe('entry total')

    expect(checkBudgets(summary, BUDGETS)).toEqual([])
  })
})
