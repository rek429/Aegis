import { chromium, expect } from '@playwright/test'
import { writeFile } from 'node:fs/promises'
import path from 'node:path'
const [base, output] = process.argv.slice(2)
let input = ''
for await (const chunk of process.stdin) {
    input += chunk
    if (input.length > 4096) throw new Error('Input bound')
}
const credentials = JSON.parse(input)
const browser = credentials.browser_endpoint
    ? await chromium.connect(credentials.browser_endpoint)
    : await chromium.launch({ headless: true })
const page = await browser.newPage({
    ignoreHTTPSErrors: true,
    viewport: { width: 1440, height: 1050 },
})
const errors = []
page.on('pageerror', (error) => errors.push(String(error)))
await page.addInitScript(() => {
    const Original = window.WebSocket
    window.WebSocket = class extends Original {
        constructor(...args) {
            super(...args)
            window.__aegisCurrent = this
        }
    }
})
try {
    await page.goto(base)
    await page.getByLabel('Username').fill(credentials.username)
    await page.getByLabel('Password').fill(credentials.password)
    await page.getByRole('button', { name: 'Sign in', exact: true }).click()
    const spacecraft = page.getByRole('combobox', { name: /^Spacecraft/ })
    await expect(spacecraft).toBeVisible()
    await spacecraft.selectOption('AEGIS-SAT-001')
    await expect(page.locator('.mission-strip')).toHaveAttribute(
        'data-reading-id',
        /\d+/,
        { timeout: 15000 },
    )
    const before = Number(
        await page.locator('.mission-strip').getAttribute('data-reading-id'),
    )
    const began = performance.now()
    await page.evaluate(() => window.__aegisCurrent.close())
    await expect(page.getByText(/Dashboard link · Interrupted/)).toBeVisible()
    await expect(page.getByText(/Dashboard link · Live/)).toBeVisible({
        timeout: 10000,
    })
    await expect
        .poll(async () =>
            Number(
                await page
                    .locator('.mission-strip')
                    .getAttribute('data-reading-id'),
            ),
        )
        .toBeGreaterThan(before)
    const recovery = (performance.now() - began) / 1000
    await page.getByRole('button', { name: /Faults/ }).click()
    await page.screenshot({
        path: path.join(output, 'secured-fault-history.png'),
        fullPage: true,
    })
    const expireAt = performance.now()
    console.log(JSON.stringify({ event: 'expire_browser_session' }))
    await expect(
        page.getByRole('heading', { name: 'Operator sign in' }),
    ).toBeVisible({ timeout: 10000 })
    if ((await page.request.get(base + '/api/v1/spacecraft')).status() !== 401)
        throw new Error('Expired session remained authorized')
    if (errors.length) throw new Error('Page error observed')
    await writeFile(
        path.join(output, 'browser-report.json'),
        JSON.stringify(
            {
                accepted: true,
                timing: {
                    platform: process.platform,
                    source: 'performance.now',
                    native_host: process.platform === 'win32',
                },
                websocket_fresh_recovery_seconds: recovery,
                expired_session_ui_seconds:
                    (performance.now() - expireAt) / 1000,
                expired_session_denied: true,
                page_errors: errors,
            },
            null,
            2,
        ),
    )
} catch (error) {
    await page
        .screenshot({
            path: path.join(output, 'failure-browser.png'),
            fullPage: true,
        })
        .catch(() => {})
    throw error
} finally {
    await browser.close()
}
