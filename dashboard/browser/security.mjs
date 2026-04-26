import { chromium, expect } from '@playwright/test'
import { mkdir, writeFile } from 'node:fs/promises'
import path from 'node:path'
import { setTimeout, clearTimeout } from 'node:timers'
const [base, output] = process.argv.slice(2)
let input = ''
for await (const chunk of process.stdin) {
    input += chunk
    if (input.length > 4096) throw new Error('Credential input limit')
}
const passwords = JSON.parse(input)
await mkdir(output, { recursive: true })
const browser = await chromium.launch({ headless: true })
const watchdog = setTimeout(() => browser.close(), 95000)
const context = await browser.newContext({
    ignoreHTTPSErrors: true,
    viewport: { width: 1440, height: 1050 },
})
const page = await context.newPage()
const errors = []
page.on('pageerror', (error) => errors.push(String(error)))
const start = performance.now()
async function login(role) {
    await page.getByLabel('Username', { exact: true }).fill(role)
    await page.getByLabel('Password', { exact: true }).fill(passwords[role])
    await page.getByRole('button', { name: 'Sign in', exact: true }).click()
    await expect(
        page.getByRole('heading', { name: 'Mission overview' }),
    ).toBeVisible()
    await expect(page.locator('.mission-strip')).toHaveAttribute(
        'data-reading-id',
        /\d+/,
        { timeout: 15000 },
    )
}
async function submit(name, configure) {
    await page.getByLabel('Supported operation').selectOption(name)
    if (configure) await configure()
    const response = page.waitForResponse(
        (response) =>
            response.url().includes('/operator/spacecraft/') &&
            response.request().method() === 'POST',
    )
    await page
        .getByRole('button', { name: 'Submit command', exact: true })
        .click()
    const result = await response
    expect(result.status()).toBe(201)
    const command = await result.json()
    await expect
        .poll(
            async () =>
                (
                    await (
                        await page.request.get(
                            `${base}/api/v1/command-activity/${command.command_id}`,
                        )
                    ).json()
                ).status,
            { timeout: 12000 },
        )
        .toBe(
            name === 'set_telemetry_rate' && configure ? 'rejected' : 'applied',
        )
    return command.command_id
}
try {
    await page.goto(base)
    await login('observer')
    await page.getByRole('button', { name: /Commands/ }).click()
    await expect(
        page.getByRole('button', { name: 'Submit command' }),
    ).toHaveCount(0)
    const observer = await (
        await page.request.get(`${base}/api/v1/auth/session`)
    ).json()
    const denied = await page.request.post(
        `${base}/api/v1/operator/spacecraft/AEGIS-SAT-001/commands`,
        { headers: { Origin: base, 'X-AEGIS-CSRF': observer.csrf }, data: {} },
    )
    expect(denied.status()).toBe(403)
    await page.getByRole('button', { name: 'Sign out' }).click()
    await expect(
        page.getByRole('heading', { name: 'Operator sign in' }),
    ).toBeVisible()
    await login('operator')
    console.log(JSON.stringify({ stage: 'operator_ready_for_restart' }))
    await expect
        .poll(
            async () => {
                try {
                    return (
                        await page.request.get(`${base}/api/v1/auth/session`, {
                            timeout: 1000,
                        })
                    ).status()
                } catch {
                    return 0
                }
            },
            { timeout: 10000, intervals: [100, 100, 200] },
        )
        .toBe(0)
    await expect
        .poll(
            async () => {
                try {
                    return (
                        await page.request.get(`${base}/api/v1/auth/session`, {
                            timeout: 1000,
                        })
                    ).status()
                } catch {
                    return 0
                }
            },
            { timeout: 15000 },
        )
        .toBe(200)
    await page.reload()
    await expect(
        page.getByRole('heading', { name: 'Mission overview' }),
    ).toBeVisible()
    await expect(page.locator('.mission-strip')).toHaveAttribute(
        'data-reading-id',
        /\d+/,
    )
    await page.getByRole('button', { name: /Commands/ }).click()
    const ids = []
    ids.push(await submit('request_status'))
    // Direct form selection is still React UI interaction; no command API bypass.
    await page.getByLabel('Supported operation').selectOption('set_mode')
    await page.getByLabel('Operating mode').selectOption('science')
    const modeResponse = page.waitForResponse(
        (response) =>
            response.url().includes('/operator/spacecraft/') &&
            response.request().method() === 'POST',
    )
    await page
        .getByRole('button', { name: 'Submit command', exact: true })
        .click()
    const mode = await (await modeResponse).json()
    ids.push(mode.command_id)
    await expect
        .poll(
            async () =>
                (
                    await (
                        await page.request.get(
                            `${base}/api/v1/command-activity/${mode.command_id}`,
                        )
                    ).json()
                ).status,
        )
        .toBe('applied')
    await expect(page.locator('.mission-strip')).toContainText('science', {
        timeout: 10000,
    })
    ids.push(await submit('request_diagnostics'))
    ids.push(await submit('clear_fault'))
    // A supported protocol rate incompatible with the 10 ms physics step is a real rejection.
    ids.push(
        await submit('set_telemetry_rate', () =>
            page.getByLabel('Telemetry rate (Hz)').fill('8'),
        ),
    )
    // Restore a compatible reporting rate through the same browser form.
    await page.getByLabel('Telemetry rate (Hz)').fill('10')
    const rateResponse = page.waitForResponse(
        (response) =>
            response.url().includes('/operator/spacecraft/') &&
            response.request().method() === 'POST',
    )
    await page
        .getByRole('button', { name: 'Submit command', exact: true })
        .click()
    const rate = await (await rateResponse).json()
    ids.push(rate.command_id)
    await expect
        .poll(
            async () =>
                (
                    await (
                        await page.request.get(
                            `${base}/api/v1/command-activity/${rate.command_id}`,
                        )
                    ).json()
                ).status,
        )
        .toBe('applied')
    await expect(
        page.getByRole('cell', { name: 'rejected', exact: true }),
    ).toBeVisible({ timeout: 10000 })
    await page.screenshot({
        path: path.join(output, 'operator-command-results.png'),
        fullPage: true,
    })
    const cookies = await context.cookies()
    const stolen = cookies.find(
        (cookie) => cookie.name === '__Host-aegis-session',
    )
    expect(
        stolen.secure && stolen.httpOnly && stolen.sameSite === 'Strict',
    ).toBe(true)
    expect(
        await page.evaluate(() => ({
            local: window.localStorage.length,
            session: window.sessionStorage.length,
        })),
    ).toEqual({ local: 0, session: 0 })
    await page.getByRole('button', { name: 'Sign out' }).click()
    await expect(
        page.getByRole('heading', { name: 'Operator sign in' }),
    ).toBeVisible()
    expect((await page.request.get(`${base}/api/v1/spacecraft`)).status()).toBe(
        401,
    )
    expect(
        (
            await page.request.get(`${base}/api/v1/auth/session`, {
                headers: { Cookie: `__Host-aegis-session=${stolen.value}` },
            })
        ).status(),
    ).toBe(401)
    await login('administrator')
    await page.getByRole('button', { name: /Administration/ }).click()
    await page.getByRole('button', { name: 'Latest audit records' }).click()
    await expect(
        page
            .getByRole('cell', { name: 'command_submitted', exact: true })
            .first(),
    ).toBeVisible()
    await page.screenshot({
        path: path.join(output, 'administrator-audit.png'),
        fullPage: true,
    })
    await page.getByRole('button', { name: 'Sign out' }).click()
    if (errors.length) throw new Error('Page errors observed')
    await writeFile(
        path.join(output, 'browser-report.json'),
        JSON.stringify(
            {
                accepted: true,
                elapsed_s: (performance.now() - start) / 1000,
                observer_denied: true,
                refresh_recovered: true,
                api_restart_session_recovered: true,
                actual_command_ids: ids,
                real_applied_state: 'science',
                real_rejected_rate_hz: 8,
                logout_revoked: true,
                secure_cookie: true,
                browser_storage_empty: true,
                admin_audit_visible: true,
                page_errors: errors,
            },
            null,
            2,
        ),
    )
} catch (error) {
    await page
        .screenshot({
            path: path.join(output, 'security-failure.png'),
            fullPage: true,
        })
        .catch(() => {})
    throw error
} finally {
    clearTimeout(watchdog)
    await browser.close()
}
