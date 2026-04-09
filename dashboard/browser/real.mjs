import { chromium, expect } from '@playwright/test'
import { mkdir, writeFile } from 'node:fs/promises'
import path from 'node:path'
import { setTimeout, clearTimeout } from 'node:timers'
const base = process.argv[2],
    output = process.argv[3]
if (!base || !output)
    throw new Error('Usage: node browser/real.mjs URL OUTPUT_DIRECTORY')
async function stage(name, extra = {}) {
    console.log(JSON.stringify({ stage: name, ...extra }))
}
await mkdir(output, { recursive: true })
const browser = await chromium.launch({
    channel: process.platform === 'win32' ? 'chrome' : undefined,
    headless: true,
})
const watchdog = setTimeout(() => browser.close(), 100000)
const page = await browser.newPage({ viewport: { width: 1440, height: 1050 } })
const errors = []
page.on('pageerror', (e) => errors.push(String(e)))
await page.addInitScript(() => {
    const Original = window.WebSocket
    window.__aegisSockets = []
    window.WebSocket = class extends Original {
        constructor(...args) {
            super(...args)
            window.__aegisSockets.push(this)
        }
    }
})
const start = performance.now()
try {
    await page.goto(base)
    await expect(
        page.getByRole('heading', { name: 'Mission overview' }),
    ).toBeVisible()
    await stage('browser_ready')
    await expect
        .poll(
            async () =>
                (
                    await (
                        await page.request.get(base + '/api/v1/spacecraft')
                    ).json()
                ).length,
            { timeout: 20000 },
        )
        .toBeGreaterThan(0)
    await page.reload()
    await expect(page.locator('.mission-strip')).toHaveAttribute(
        'data-reading-id',
        /\d+/,
        { timeout: 20000 },
    )
    const firstBoot = await page
        .locator('.mission-strip')
        .getAttribute('data-boot')
    const firstVisible = performance.now() - start
    await page.screenshot({
        path: path.join(output, 'dashboard-overview-desktop.png'),
        fullPage: true,
    })
    await stage('normal_verified')
    await expect
        .poll(
            async () =>
                await page.locator('.mission-strip').getAttribute('data-boot'),
            { timeout: 20000 },
        )
        .not.toBe(firstBoot)
    await page.getByRole('button', { name: /Faults/ }).click()
    await expect(
        page.getByRole('cell', { name: /hot_temperature/ }),
    ).toBeVisible({ timeout: 15000 })
    await page.getByRole('button', { name: 'Inspect evidence' }).first().click()
    await expect(
        page.getByRole('region', { name: 'Selected evidence' }),
    ).toContainText('telemetry_sequence')
    await page.screenshot({
        path: path.join(output, 'dashboard-fault-desktop.png'),
        fullPage: true,
    })
    await page.getByRole('button', { name: /Commands/ }).click()
    await expect(
        page.getByText('applied', { exact: true }).first(),
    ).toBeVisible({ timeout: 10000 })
    await expect(page.getByText(/deferred to Phase 8/)).toBeVisible()
    await expect(page.getByRole('button', { name: /submit/i })).toHaveCount(0)
    await page
        .getByRole('button', { name: 'Inspect lifecycle' })
        .first()
        .click()
    await expect(
        page.getByRole('region', { name: 'Selected evidence' }),
    ).toContainText('simulation_time_us')
    const before = (
        await (
            await page.request.get(
                base + '/api/v1/spacecraft/AEGIS-SAT-001/latest',
            )
        ).json()
    ).telemetry_sequence
    await page.evaluate(() => {
        for (const socket of window.__aegisSockets)
            if (socket.readyState === 1) socket.close()
    })
    await expect(page.getByText(/Dashboard link · Interrupted/)).toBeVisible({
        timeout: 3000,
    })
    await expect(page.getByText(/Dashboard link · Live/)).toBeVisible({
        timeout: 15000,
    })
    await expect
        .poll(
            async () =>
                (
                    await (
                        await page.request.get(
                            base + '/api/v1/spacecraft/AEGIS-SAT-001/latest',
                        )
                    ).json()
                ).telemetry_sequence,
            { timeout: 10000 },
        )
        .toBeGreaterThan(before)
    await page.getByRole('button', { name: /Faults/ }).click()
    await expect(
        page.getByRole('cell', { name: /communication_stale/ }).first(),
    ).toBeVisible({ timeout: 35000 })
    await expect
        .poll(
            async () => {
                const rows = await (
                    await page.request.get(
                        base + '/api/v1/spacecraft/AEGIS-SAT-001/alerts',
                    )
                ).json()
                return rows.find((r) => r.fault_type === 'hot_temperature')
                    ?.status
            },
            { timeout: 35000 },
        )
        .toBe('resolved')
    await expect
        .poll(
            async () =>
                (
                    await (
                        await page.request.get(
                            base + '/api/v1/spacecraft/AEGIS-SAT-001/latest',
                        )
                    ).json()
                ).simulation_time_us,
            { timeout: 20000 },
        )
        .toBeGreaterThanOrEqual(40_000_000)
    await page.getByRole('button', { name: /Overview/ }).click()
    await expect(page.locator('.mission-strip')).toHaveAttribute(
        'data-reading-id',
        /\d+/,
    )
    await page.getByRole('button', { name: /Commands/ }).click()
    await expect(
        page.getByText('unknown', { exact: true }).first(),
    ).toBeVisible({ timeout: 10000 })
    await page.getByRole('button', { name: /Overview/ }).click()
    const captured = await page.evaluate(() => {
        for (const socket of window.__aegisSockets)
            if (socket.readyState === 1) socket.close()
        return {
            id: Number(
                document.querySelector('.mission-strip').dataset.readingId,
            ),
            value: document.querySelector(
                '[data-metric="Battery charge"] .reading',
            ).textContent,
        }
    })
    const id = captured.id
    const observed = (
        await (
            await page.request.get(
                base +
                    `/api/v1/spacecraft/AEGIS-SAT-001/telemetry?limit=1&before_id=${id + 1}`,
            )
        ).json()
    ).items[0]
    const visible = captured.value
    if (!visible.includes(observed.payload.battery_percent.toFixed(1)))
        throw new Error('Displayed battery does not match persisted reading')
    await expect(page.getByText(/Dashboard link · Live/)).toBeVisible({
        timeout: 15000,
    })
    await page.getByRole('button', { name: /Telemetry/ }).click()
    await page.getByLabel('Receipt window').selectOption('all')
    await expect(page.getByText(/actual readings · maximum/)).toBeVisible()
    await page.setViewportSize({ width: 390, height: 844 })
    await page.screenshot({
        path: path.join(output, 'dashboard-mobile.png'),
        fullPage: true,
    })
    if (
        await page.evaluate(
            () => document.documentElement.scrollWidth > innerWidth + 2,
        )
    )
        throw new Error('Mobile layout overflows')
    await page.keyboard.press('Tab')
    if (errors.length) throw new Error(errors.join('\n'))
    const report = {
        accepted: true,
        first_telemetry_visible_ms: firstVisible,
        elapsed_s: (performance.now() - start) / 1000,
        displayed_reading_id: id,
        displayed_boot: observed.boot_id,
        verified_battery_percent: observed.payload.battery_percent,
        websocket_reconnected: true,
        fault_recovered: true,
        real_command_applied: true,
        command_submission: 'read_only',
        page_errors: errors,
    }
    await writeFile(
        path.join(output, 'browser-report.json'),
        JSON.stringify(report, null, 2),
    )
    await stage('browser_complete', { report })
} catch (error) {
    await page
        .screenshot({
            path: path.join(output, 'dashboard-failure.png'),
            fullPage: true,
        })
        .catch(() => {})
    throw error
} finally {
    clearTimeout(watchdog)
    await browser.close()
}
