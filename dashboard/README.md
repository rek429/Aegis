# Mission control dashboard

React, TypeScript, Tailwind and Recharts views of actual AEGIS records: overview,
subsystems, telemetry history, faults and permission-aware command activity.

```sh
npm ci
npm run check
npm test
npm run build
```

Serve the built `dist/` through FastAPI using `--dashboard-dir dashboard/dist`
from the repository root. The Vite development server does not proxy the API.
See dashboard operation for setup, bounds, security and
real-process browser verification. No browser token configuration is required.

Derived from the Vite React/TypeScript starter (create-vite 9.3.4); application
components and styling are specific to AEGIS. Preserve [third-party notices](THIRD_PARTY_NOTICES.md)
and licenses in the package inventory and installed distributions.

Phase 8 adds same-origin HTTPS login/logout, server session recovery, operator
command forms and administrator account/audit views. Follow operator setup; no private command token belongs in the frontend.
