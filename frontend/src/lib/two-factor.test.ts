// SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
// SPDX-License-Identifier: BSD-2-Clause

import { describe, expect, it } from 'vitest'
import { formatTotpSecret, recoveryCodesDocument } from './two-factor'

describe('formatTotpSecret', () => {
  it('groups in fours and normalises case/whitespace', () => {
    expect(formatTotpSecret('jbswy3dpehpk3pxp')).toBe('JBSW Y3DP EHPK 3PXP')
    expect(formatTotpSecret('JBSW Y3DP')).toBe('JBSW Y3DP')
  })

  it('keeps a short trailing group intact', () => {
    expect(formatTotpSecret('ABCDE')).toBe('ABCD E')
  })
})

describe('recoveryCodesDocument', () => {
  it('lists every code once with the single-use warning', () => {
    const doc = recoveryCodesDocument(['AAAA-1111', 'BBBB-2222'])
    expect(doc).toContain('AAAA-1111')
    expect(doc).toContain('BBBB-2222')
    expect(doc).toContain('used once')
  })
})
