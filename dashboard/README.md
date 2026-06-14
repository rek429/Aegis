# Dashboard

React, TypeScript, Tailwind and Recharts views of actual AEGIS telemetry: overview,
subsystems, history, fault evidence and command outcomes. The orbital view is a
schematic; the data comes from stored simulator readings.

```bash
npm ci
npm run check
npm test
npm run build
```

Serve `dist/` through FastAPI with `--dashboard-dir dashboard/dist` from the root.
The Vite development server does not proxy the backend. See the [main setup](../README.md#run-it-locally)
and [accounts/HTTPS](../docs/security.md). No private token belongs in Vite variables
or browser storage. Observers can read; operator commands and administrator views
are enabled by backend permissions.

The browser receives bounded latest-state snapshots every two seconds, rather
than every telemetry sample. It retains at most 500 live readings plus one
500-row history page; cursor controls retrieve older data. It reconnects with
bounded backoff and refreshes history. Gaps remain visible and stale state cannot
appear fresh. Acknowledging an alert does not repair it; a lost command ACK is
unknown until supported by execution evidence.

For real-process browser verification, see [testing](../docs/testing.md) and the
[demo](../docs/demo.md). Derived from the Vite React/TypeScript starter; preserve
[third-party notices](THIRD_PARTY_NOTICES.md) and installed dependency licenses.
