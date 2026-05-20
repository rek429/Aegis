import { chromium } from '@playwright/test'
import { setTimeout, clearTimeout } from 'node:timers'

const seconds = Number(process.argv[2] ?? 120)
if (!Number.isFinite(seconds) || seconds < 1 || seconds > 2100)
    throw new Error('Invalid browser server lifetime')
const server = await chromium.launchServer({
    headless: true,
    host: '127.0.0.1',
})
let closing = false
async function close() {
    if (closing) return
    closing = true
    await server.close()
}
const timer = setTimeout(() => void close(), seconds * 1000)
process.on('SIGTERM', () => void close())
process.on('SIGINT', () => void close())
server.on('close', () => clearTimeout(timer))
console.log(
    JSON.stringify({
        event: 'browser_server_ready',
        endpoint: server.wsEndpoint(),
    }),
)
