import { chromium, expect } from '@playwright/test'
import { writeFile } from 'node:fs/promises'
import path from 'node:path'
import { setTimeout as pause } from 'node:timers/promises'
const [base, output] = process.argv.slice(2)
let input = ''
for await (const part of process.stdin) {
    input += part
    if (input.length > 4096) throw new Error('Input bound')
}
const config = JSON.parse(input)
const browser = config.browser_endpoint
    ? await chromium.connect(config.browser_endpoint)
    : await chromium.launch({ headless: true })
let driverDisconnected = false
browser.on('disconnected', () => {
    driverDisconnected = true
})
const page = await browser.newPage({
    ignoreHTTPSErrors: true,
    viewport: { width: 1440, height: 1050 },
})
const cdp = await page.context().newCDPSession(page)
await cdp.send('Performance.enable')
const errors = []
page.on('pageerror', (error) => errors.push(String(error)))
async function login() {
    await page.getByLabel('Username').fill(config.username)
    await page.getByLabel('Password').fill(config.password)
    await page.getByRole('button', { name: 'Sign in', exact: true }).click()
    await expect(page.locator('.mission-strip')).toHaveAttribute(
        'data-reading-id',
        /\d+/,
        { timeout: 20000 },
    )
}
function stats(values) {
    const sorted = [...values].sort((a, b) => a - b)
    return {
        count: values.length,
        ...Object.fromEntries(
            [
                ['p50', 0.5],
                ['p95', 0.95],
                ['p99', 0.99],
                ['max', 1],
            ].map(([name, q]) => [
                name,
                sorted[Math.floor((sorted.length - 1) * q)],
            ]),
        ),
    }
}
const samples = { api: [], durable_application: [], dashboard: [] },
    ids = []
const start = performance.now()
let measuredAt = -10000,
    reauthenticated = false
try {
    await page.goto(base)
    await login()
    await page.getByRole('button', { name: /Commands/ }).click()
    let index = 0
    while (performance.now() - start < (config.seconds + 3) * 1000) {
        if (driverDisconnected) throw new Error('Browser driver disconnected')
        if (performance.now() - measuredAt >= 10000) {
            const values = await cdp.send('Performance.getMetrics')
            const data = Object.fromEntries(
                values.metrics.map((value) => [value.name, value.value]),
            )
            console.log(
                JSON.stringify({
                    event: 'browser_sample',
                    elapsed_seconds: (performance.now() - start) / 1000,
                    js_heap_bytes: data.JSHeapUsedSize,
                    dom_nodes: data.Nodes,
                    task_seconds: data.TaskDuration,
                    driver_platform: process.platform,
                    driver_rss_kib: process.memoryUsage().rss / 1024,
                    driver_cpu_seconds:
                        (process.cpuUsage().user + process.cpuUsage().system) /
                        1000000,
                }),
            )
            measuredAt = performance.now()
        }
        if (
            config.seconds >= 1800 &&
            !reauthenticated &&
            performance.now() - start > 900000
        ) {
            await page.getByRole('button', { name: 'Sign out' }).click()
            await login()
            reauthenticated = true
            await page.getByRole('button', { name: /Commands/ }).click()
        }
        if (index >= config.commands) {
            await pause(500)
            continue
        }
        const identity = config.identities[index % config.identities.length]
        const selector = page.getByRole('combobox', { name: /^Spacecraft/ })
        const previous = await selector.inputValue()
        await selector.selectOption(identity)
        if (previous !== identity) {
            await expect(page.locator('.mission-strip')).toHaveAttribute(
                'data-spacecraft',
                identity,
            )
            await expect(page.locator('.mission-strip')).toHaveAttribute(
                'data-reading-id',
                /\d+/,
            )
            await expect(
                page.getByRole('form', { name: 'Submit spacecraft command' }),
            ).toContainText('Target boot:')
        }
        await page
            .getByLabel('Supported operation')
            .selectOption('request_status')
        const response = page.waitForResponse(
            (value) =>
                value.url().includes('/operator/spacecraft/') &&
                value.request().method() === 'POST',
        )
        const began = performance.now()
        await page
            .getByRole('button', { name: 'Submit command', exact: true })
            .click()
        const submitted = await response
        if (submitted.status() !== 201)
            throw new Error('Command submission rejected')
        const command = await submitted.json()
        samples.api.push((performance.now() - began) / 1000)
        let result
        for (let attempt = 0; attempt < 100; attempt++) {
            result = await (
                await page.request.get(
                    `${base}/api/v1/command-activity/${command.command_id}`,
                )
            ).json()
            if (result.status === 'applied') break
            if (['unknown', 'rejected', 'timed_out'].includes(result.status))
                throw new Error('Unsuccessful measured command')
            await pause(50)
        }
        if (
            result.status !== 'applied' ||
            !result.result?.physics_step_us ||
            result.result.simulation_time_us !==
                result.result.applied_at_simulation_time_us
        )
            throw new Error('Missing execution evidence')
        samples.durable_application.push((performance.now() - began) / 1000)
        // Only one new command per current selected spacecraft; wait for actual DOM state.
        await expect
            .poll(
                async () => {
                    const snapshot = await page
                        .locator('.mission-strip')
                        .getAttribute('data-boot')
                    return (
                        snapshot === command.target_boot_id &&
                        (await page
                            .locator(
                                `[data-command-id="${command.command_id}"]`,
                            )
                            .getByRole('cell', { name: 'applied', exact: true })
                            .count()) > 0
                    )
                },
                { timeout: 10000, intervals: [50, 100, 100] },
            )
            .toBe(true)
        samples.dashboard.push((performance.now() - began) / 1000)
        ids.push(command.command_id)
        index++
    }
    if (index !== config.commands || errors.length)
        throw new Error('Incomplete browser measurement')
    await page.screenshot({
        path: path.join(output, 'benchmark-dashboard.png'),
        fullPage: true,
    })
    await writeFile(
        path.join(output, 'browser-report.json'),
        JSON.stringify(
            {
                accepted: true,
                timing: {
                    platform: process.platform,
                    source: 'performance.now',
                    native_host: process.platform === 'win32',
                    elapsed_seconds: (performance.now() - start) / 1000,
                },
                commands: {
                    count: index,
                    api_seconds: stats(samples.api),
                    durable_application_seconds: stats(
                        samples.durable_application,
                    ),
                    dashboard_seconds: stats(samples.dashboard),
                },
                raw_seconds: samples,
                command_ids: ids,
                reauthenticated,
                page_errors: errors,
            },
            null,
            2,
        ),
    )
} catch (error) {
    await page
        .screenshot({
            path: path.join(output, 'benchmark-failure.png'),
            fullPage: true,
        })
        .catch(() => {})
    throw error
} finally {
    await browser.close()
}
