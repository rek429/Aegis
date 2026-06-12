# Local operator security and threat model

The boundary below is implemented for local use. See [testing](testing.md) for
security checks and [measured results](results.md) for local observations.

The simulator, collector, API process, local PostgreSQL role and host administrator
are trusted. Browsers and all request/message content are untrusted. The API and
collector remain separate processes sharing durable PostgreSQL records; browser
sessions never gate telemetry ingestion. No external authentication service is
required. Host administrators and malware with equivalent local privileges can
read process memory, replace code or access the database and are outside this
application boundary. WSL and Windows loopback forwarding do not isolate mutually
hostile local users.

Operator deployment uses one local HTTPS origin and a locally provisioned TLS
certificate. Passwords use Argon2id; random opaque sessions live server-side,
with only SHA-256 token digests persisted. Cookies use Secure, HttpOnly,
SameSite=Strict, host-only scope and Path=/. Login rotates session identity;
logout, account changes and expiry invalidate server-side authority. State changes
require the configured Origin and a session-bound CSRF token retained only in
browser memory. The account database supplies current roles, never browser claims.
Observers read; operators additionally submit validated simulated commands;
administrators additionally manage other accounts and inspect append-only audit
records. Self role/account changes are prohibited. Local CLI bootstrap is limited
to an empty account table, uses hidden password entry and has no default password.

The existing private command capability stays on the server. Browser commands use
their own session-authorized endpoint and the same durable command validation,
boot, lifetime, admission, deduplication and execution-evidence machinery. A
duplicate identifier cannot be used by another account to claim an existing
command. Command intent, actor attribution and its successful submission audit
must commit together. Revocation/role checks repeat at admission, not just when
the form opens. The legacy private-token endpoint retains its own guard.

Spacecraft TCP still uses a provisioned plaintext bearer token on trusted local
interfaces. It authenticates possession at handshake, not cryptographic mutual
identity, confidentiality or protection against an observer who steals that
token. Boot identities, sequence validation, durable deduplication and command
IDs constrain replay within the application protocol; they are not transport
encryption. Operator HTTPS does not encrypt the separate spacecraft channel.

Stolen passwords can authenticate until changed/disabled; stolen session cookies
can act until expiry/revocation. HTTPS, HttpOnly and CSRF protection reduce theft
and cross-site use but do not protect against all same-origin script compromise.
Host/Origin checks, bounded bodies, concurrency, sessions, queues and rate limits
constrain malformed requests and resource consumption. Authentication/database
failures must fail closed. Audit events contain bounded actor/action/target/outcome
fields, never passwords, raw cookies, capability tokens or arbitrary request bodies.
No application endpoint edits/deletes audit records; a database owner can do so.

The low-level application factory's legacy test mode preserves historical
protocol/regression fixtures. CLI use of that mode is limited to explicitly
requested disposable `aegis_test_` databases. Normal operator deployment must not
fall back to anonymous HTTP when TLS or account initialization is missing.

Session restart/revocation, complete role matrix, CSRF/Origin/Host failures,
credential leakage, replay, malformed input, WebSocket expiry and real browser
commands are covered by automated checks. See [testing](testing.md). Performance
qualification is documented separately; automatic retention is not implemented.
