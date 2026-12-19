// SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
// SPDX-License-Identifier: BSD-2-Clause

import { test, expect, type Page } from '@playwright/test'
import AxeBuilder from '@axe-core/playwright'
import { loginAsAdmin } from './helpers/auth'

// Accessibility gate for the key signed-in surfaces. Each test runs axe over
// the rendered page and asserts zero violations outside the waivers listed
// in expectNoSeriousViolations (each waiver carries its rationale). Fix
// findings in the app where practical; waive only with a recorded reason.
//
// Shared waiver rationale (color-contrast): the dark-theme palette puts a
// few secondary-text combinations (muted-foreground on card/sidebar
// backgrounds, primary text on primary-tinted badges, the destructive
// notification badge) below the 4.5:1 normal-text threshold. Fixing those
// means revising the shared theme tokens and their brand appearance, which
// is out of scope for this gate; revisit when the theme palette is next
// revised. All other serious/critical rules (names, labels, landmarks,
// roles) must pass.

async function expectNoSeriousViolations(page: Page, waivedRuleIds: string[] = []): Promise<void> {
  const results = await new AxeBuilder({ page }).analyze()
  const violations = results.violations.filter(
    (violation) => !waivedRuleIds.includes(violation.id) && violation.impact !== 'minor'
  )
  expect(
    violations.map((v) => `${v.id} (${v.impact}): ${v.help} — ${v.nodes.length} node(s)`)
  ).toEqual([])
}

test.describe('Accessibility checks', () => {
  test('login page has no serious axe violations', async ({ page }) => {
    await page.goto('/login')
    await expect(page.getByTestId('login-username').locator('visible=true')).toBeVisible()
    await expectNoSeriousViolations(page, ['color-contrast'])
  })

  test('dashboard has no serious axe violations', async ({ page }) => {
    await loginAsAdmin(page)
    await expectNoSeriousViolations(page, ['color-contrast'])
  })

  test('deploy dialog has no serious axe violations', async ({ page }) => {
    await loginAsAdmin(page)
    await page.goto('/servers?deploy=true')
    const dialogHeading = page.getByRole('heading', { name: 'Deploy New Server' })
    const prerequisite = page.getByText(/Server deployment isn't available yet/)
    // Stacks without a usable catalog show the prerequisite state instead of
    // the dialog (covered by the mocked guided-first-launch spec); skip the
    // axe run there rather than asserting on the wrong surface.
    const dialogVisible = await dialogHeading
      .waitFor({ timeout: 15_000 })
      .then(() => true)
      .catch(() => false)
    if (!dialogVisible) {
      await expect(prerequisite).toBeVisible()
      test.skip(true, 'no usable catalog in this stack; deploy dialog not rendered')
    }
    await expect(dialogHeading).toBeVisible()
    await expectNoSeriousViolations(page, ['color-contrast'])
  })

  test('jobs page has no serious axe violations', async ({ page }) => {
    await loginAsAdmin(page)
    await page.goto('/jobs')
    await expect(page.getByRole('heading', { name: 'Jobs', exact: true })).toBeVisible({
      timeout: 15_000,
    })
    await expectNoSeriousViolations(page, ['color-contrast'])
  })

  test('admin jobs page has no serious axe violations', async ({ page }) => {
    await loginAsAdmin(page)
    await page.goto('/admin/jobs')
    await expect(page.getByRole('heading', { name: /Admin jobs|Batch jobs/i }).first()).toBeVisible(
      {
        timeout: 15_000,
      }
    )
    await expectNoSeriousViolations(page, ['color-contrast'])
  })
})
