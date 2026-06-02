import { chromium, expect } from '@playwright/test'
import { mkdir, writeFile } from 'node:fs/promises'
import path from 'node:path'
import { setTimeout as pause } from 'node:timers/promises'
import { setTimeout, clearTimeout } from 'node:timers'

const [base, output] = process.argv.slice(2)
let input = ''
for await (const part of process.stdin) {
    input += part
    if (input.length > 4096) throw new Error('Input bound')
}
const config = JSON.parse(input)
await mkdir(output, { recursive: true })
const browser = await chromium.launch({ headless: !config.headed })
const watchdog = setTimeout(() => browser.close(), 170000)
const context = await browser.newContext({
    ignoreHTTPSErrors: true,
    viewport: { width: 1440, height: 1050 },
    ...(config.record
        ? { recordVideo: { dir: output, size: { width: 1440, height: 1050 } } }
        : {}),
})
const page = await context.newPage()
const video = page.video()
const errors = []
page.on('pageerror', (error) => errors.push(String(error)))
const outcomes = []
const stages = []
function stage(name) {
    stages.push(name)
    console.log(JSON.stringify({ event: 'demo_stage', stage: name }))
}
async function screenshot(name) {
    await page.screenshot({
        path: path.join(output, `${name}.png`),
        fullPage: name !== 'overview',
    })
}
async function view(name) {
    await page
        .getByRole('navigation', { name: 'Mission navigation' })
        .getByRole('button', { name: new RegExp(name) })
        .click()
    await expect(
        page.getByRole('heading', {
            name: name === 'Overview' ? 'Mission overview' : name,
            exact: true,
        }),
    ).toBeVisible()
}
async function latest() {
    const response = await page.request.get(
        `${base}/api/v1/spacecraft/AEGIS-SAT-001/latest`,
    )
    if (!response.ok()) return null
    return response.json()
}
async function waitSim(seconds) {
    await expect
        .poll(async () => (await latest())?.simulation_time_us || 0, {
            timeout: 130000,
            intervals: [250],
        })
        .toBeGreaterThanOrEqual(seconds * 1000000)
}
async function command(name, expected, configure) {
    await view('Commands')
    await page.getByLabel('Supported operation').selectOption(name)
    if (configure) await configure()
    const pending = page.waitForResponse(
        (response) =>
            response.url().includes('/operator/spacecraft/') &&
            response.request().method() === 'POST',
    )
    await page
        .getByRole('button', { name: 'Submit command', exact: true })
        .click()
    const response = await pending
    expect(response.status()).toBe(201)
    const created = await response.json()
    let result
    await expect
        .poll(
            async () => {
                result = await (
                    await page.request.get(
                        `${base}/api/v1/command-activity/${created.command_id}`,
                    )
                ).json()
                return result.status
            },
            { timeout: 12000, intervals: [100] },
        )
        .toBe(expected)
    if (expected === 'applied') {
        expect(result.result.physics_step_us).toBe(100000)
        expect(result.result.simulation_time_us).toBe(
            result.result.applied_at_simulation_time_us,
        )
    }
    await expect(
        page.locator(`[data-command-id="${created.command_id}"]`),
    ).toContainText(expected, { timeout: 10000 })
    outcomes.push({ command_id: created.command_id, status: expected })
    return created.command_id
}
try {
    await page.goto(base)
    await expect(
        page.getByRole('heading', { name: 'Operator sign in' }),
    ).toBeVisible()
    await screenshot('login')
    await page.getByLabel('Username', { exact: true }).fill(config.username)
    await page.getByLabel('Password', { exact: true }).fill(config.password)
    await page.getByRole('button', { name: 'Sign in', exact: true }).click()
    await expect(
        page.getByRole('heading', { name: 'Mission overview' }),
    ).toBeVisible()
    console.log(JSON.stringify({ event: 'demo_ready' }))
    await expect
        .poll(
            async () =>
                (
                    await (
                        await page.request.get(`${base}/api/v1/spacecraft`)
                    ).json()
                ).length,
            { timeout: 15000 },
        )
        .toBeGreaterThan(0)
    await page.reload()
    await expect(page.locator('.mission-strip')).toHaveAttribute(
        'data-reading-id',
        /\d+/,
        { timeout: 15000 },
    )
    await waitSim(12)
    await screenshot('overview')
    stage('live_model_telemetry')
    await view('Subsystems')
    await screenshot('subsystems')
    await waitSim(25)
    await view('Faults')
    await expect
        .poll(async () =>
            (
                await (
                    await page.request.get(
                        `${base}/api/v1/spacecraft/AEGIS-SAT-001/alerts`,
                    )
                ).json()
            ).some(
                (row) =>
                    row.subsystem === 'thermal' && row.status !== 'resolved',
            ),
        )
        .toBe(true)
    await screenshot('fault-active')
    const evidence = page
        .getByRole('button', { name: 'Inspect evidence' })
        .first()
    await evidence.click()
    const detail = page.getByRole('region', { name: 'Selected evidence' })
    await expect(detail.locator('pre')).toContainText('"evidence"')
    await detail.scrollIntoViewIfNeeded()
    await screenshot('fault-evidence')
    await page.getByRole('button', { name: /Close/ }).click()
    stage('physical_fault_detected')
    await waitSim(30)
    await command('request_status', 'applied')
    await command('set_telemetry_rate', 'rejected', () =>
        page.getByLabel('Telemetry rate (Hz)').fill('8'),
    )
    await screenshot('commands-rejected')
    stage('execution_and_rejection')
    await view('Telemetry')
    await waitSim(55)
    await screenshot('telemetry')
    await view('Faults')
    await expect
        .poll(async () =>
            (
                await (
                    await page.request.get(
                        `${base}/api/v1/spacecraft/AEGIS-SAT-001/alerts`,
                    )
                ).json()
            ).some(
                (row) =>
                    row.subsystem === 'thermal' &&
                    row.status === 'resolved' &&
                    row.recovery,
            ),
        )
        .toBe(true)
    await screenshot('fault-recovered')
    stage('physical_recovery_verified')
    await waitSim(60.5)
    const uncertain = await command('request_status', 'unknown')
    await screenshot('commands-unknown')
    stage('lost_ack_unknown')
    await waitSim(75)
    await command('request_status', 'applied')
    expect(
        (
            await (
                await page.request.get(
                    `${base}/api/v1/command-activity/${uncertain}`,
                )
            ).json()
        ).status,
    ).toBe('unknown')
    await screenshot('commands')
    await waitSim(84)
    await view('Overview')
    await pause(5000)
    await screenshot('communication-interruption')
    await waitSim(98)
    await expect(page.locator('.mission-strip')).toContainText('Nominal', {
        timeout: 10000,
    })
    stage('communication_reconnected')
    await view('Telemetry')
    await waitSim(110)
    await screenshot('telemetry')
    await view('Overview')
    await waitSim(120)
    if (errors.length) throw new Error('Browser page error')
    await writeFile(
        path.join(output, 'browser-report.json'),
        JSON.stringify(
            {
                accepted: true,
                stages,
                commands: outcomes,
                page_errors: errors,
                data_source:
                    'C++ model through TCP, collector, PostgreSQL and HTTPS',
            },
            null,
            2,
        ),
    )
} catch (error) {
    await screenshot('demo-failure').catch(() => {})
    throw error
} finally {
    clearTimeout(watchdog)
    await context.close()
    if (video) await video.saveAs(path.join(output, 'demo.webm'))
    await browser.close()
}
