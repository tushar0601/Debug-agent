# DebugAgent

An invite-only application for investigating and fixing bugs in reviewed GitHub
repositories. The current implementation covers the FastAPI foundation, shared
configuration/models, initial PostgreSQL migration, Phase 2A security
utilities, administrator bootstrap, cookie authentication and admin-only
user management. Job processing, the worker, sandbox,
and frontend are not implemented yet.

## Local setup (PowerShell)

Run commands from the repository root. Verified with Python 3.13.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r backend/requirements.txt
```

If you do not already have `.env`, copy `.env.example` to `.env`. Set
`DATABASE_URL` to your Neon development connection URL. Keep credentials local;
`.env` is ignored by Git and Docker. Do not overwrite an existing `.env`.

Configuration accepts `postgresql://` or `postgresql+psycopg://`, requires TLS
and channel binding, and explicitly selects Psycopg 3. Process environment
variables override the root `.env`, regardless of the working directory.

| Variable | Purpose | Default | Sensitive |
|---|---|---|---|
| `DATABASE_URL` | Required Neon development connection | None | Yes |
| `TEST_DATABASE_URL` | Separate disposable branch for opt-in database tests | None; no fallback | Yes |
| `JWT_SECRET_KEY` | Backend-only token signing key | None; required for backend startup | Yes |
| `JWT_ALGORITHM` | Signing and verification algorithm | `HS256` only in V1 | No |
| `JWT_ACCESS_TOKEN_EXPIRE_MINUTES` | Token lifetime | `1440` (24 hours), fixed for V1 | No |
| `AUTH_COOKIE_NAME` | authentication cookie name | `debugagent_access_token` | No |
| `AUTH_COOKIE_SECURE` | HTTPS-only cookie flag | `true`; set `false` for local HTTP | No |
| `AUTH_COOKIE_SAMESITE` | cross-site cookie policy | `lax` only in V1 | No |
| `AUTH_COOKIE_PATH` | cookie scope/deletion path | `/` | No |
| `ALLOWED_ORIGINS` | Allowed browser origins | Localhost and 127.0.0.1 on port 8000 | No |
| `LOGIN_RATE_LIMIT_MAX_ATTEMPTS` | Attempts per IP (1–1000) | 5 | No |
| `LOGIN_RATE_LIMIT_WINDOW_SECONDS` | Rolling window (1–86400 seconds) | 60 | No |

Preserve `sslmode=require&channel_binding=require` from the Neon connection
string. `sslmode=verify-ca` and `verify-full` are also accepted. Backend startup
now requires a JWT secret; Alembic and database-only settings do not. No OpenAI
credentials are needed.

Generate a backend secret locally and put the result in `JWT_SECRET_KEY` in
`.env`. Do not share or commit the result:

```powershell
python -c "import secrets; print(secrets.token_hex(32))"
```

The validator checks a minimum of 32 UTF-8 bytes and rejects surrounding
whitespace; it cannot measure randomness, so use the generator above. The
result is 64 hexadecimal characters. Production must use a separate key.
Changing the key invalidates tokens signed with the previous key.

For local HTTP development, use `AUTH_COOKIE_SECURE=false` and
`ALLOWED_ORIGINS=["http://localhost:8000","http://127.0.0.1:8000"]`.
For production, use `AUTH_COOKIE_SECURE=true` and your exact HTTPS origins.
Origins cannot contain wildcards, credentials, paths, queries or fragments;
non-loopback HTTP origins and insecure cookies for non-loopback origins are
rejected. Origin lists use JSON syntax in `.env`.

```powershell
alembic -c backend/alembic.ini upgrade head
alembic -c backend/alembic.ini current
alembic -c backend/alembic.ini check
python -m uvicorn backend.main:app --reload --no-proxy-headers --no-access-log
```

- `GET /api/v1/health`: process liveness.
- `GET /api/v1/health/db`: `SELECT 1` connectivity check; generic HTTP 503 on failure.
- `POST /api/v1/auth/login`: username/password login, sets an HttpOnly JWT cookie.
- `GET /api/v1/auth/me`: current account, validated against the database.
- `POST /api/v1/auth/logout`: clears the cookie; returns HTTP 204.
- `/docs`: interactive API documentation.

With the server running, verify from another PowerShell terminal:

```powershell
Invoke-RestMethod http://127.0.0.1:8000/api/v1/health
Invoke-RestMethod http://127.0.0.1:8000/api/v1/health/db
```

The application validates configuration at startup and does not automatically
run migrations or create tables. Alembic owns schema changes. Normal runtime
uses the configured connection; migration operations derive the direct endpoint
for pooled `.neon.tech` URLs in memory without editing `.env`.

## Tests

### Phase 2G acceptance checks

From the repository root with the virtual environment active, run the offline suite first.

```powershell
pytest backend/tests -q -W error
python -m pip check
git diff --check
```

Regular tests use fake configuration, offline PostgreSQL DDL, and an in-memory
SQLite table for session lifecycle checks. They do not contact Neon. The live
PostgreSQL integration tests are skipped unless explicitly enabled.

For all nine Phase 2 integration tests, set `TEST_DATABASE_URL` in the root
`.env` to a separate Neon branch at migration `0001` with an empty users table.
The tests create synthetic users inside transactions, roll them back and check
the table is empty again. They do not need your administrator credentials.

```powershell
pytest backend/tests/test_auth_integration.py backend/tests/test_users_integration.py backend/tests/test_user_api_integration.py backend/tests/test_authorization.py -m integration --run-db-tests -q -W error
```

Keep the file selection above. Running the entire suite with `--run-db-tests`
also enables the destructive schema test below. If the branch contains users,
switch to an empty test branch. Preserve existing accounts.

### Phase 1 migration test (destructive)

For the migration test, create a separate disposable Neon branch, then set
`TEST_DATABASE_URL` in `.env`. Neon branches can inherit existing data: use an
empty development/test branch, not a copy containing data you need. The test
rejects the development target, unrelated public tables/views/enums, and
application tables containing rows. There is no fallback to `DATABASE_URL`.

```powershell
pytest backend/tests/test_migrations_integration.py --run-db-tests -q
```

This command upgrades the **test database**, checks the actual schema and
constraints, downgrades it to base, and upgrades again. It deletes application
tables and enum types on that test target. Probe rows are rolled back; the test
branch finishes at the latest migration with empty application tables.

## Migration workflow

The initial revision `0001` creates `users`, `debug_jobs`, `agent_steps`, three
native enums and all approved constraints/indexes. Alembic also maintains its
own `alembic_version` table. UUIDs are generated by SQLAlchemy on insert;
`updated_at` changes through SQLAlchemy's update handling. Raw SQL writers must
supply UUIDs and explicitly maintain update timestamps.

To inspect the test branch instead of development:

```powershell
alembic -c backend/alembic.ini -x target=test current
alembic -c backend/alembic.ini -x target=test check
```

For future schema changes, modify shared models, generate a new revision against
an up-to-date development database, and review the generated migration before
applying it. Pay particular attention to enum changes and downgrade behavior.
Do not edit an already deployed migration to change an existing schema.

```powershell
alembic -c backend/alembic.ini revision --autogenerate -m describe_change
```

`downgrade base` removes application tables and data. Use the guarded integration
test for rollback verification; do not run a downgrade against development data
you need. The worker will reuse `shared/` and will not own a second migration tree.

## Troubleshooting

- Import errors: run from the repository root with the activated environment.
  `python -m pytest backend/tests -q` explicitly uses that Python interpreter;
  root `pytest.ini` also supports the `pytest` command directly.
- Test-client deprecation warning: reinstall `backend/requirements.txt`. The
  project now uses `httpx2` with a compatible FastAPI version, without warning
  filters. Existing installations may retain HTTPX, but it is not required.
- Startup configuration failure: check the local URL's spelling, database,
  credentials and required TLS parameters. The test key is `TEST_DATABASE_URL`.
- Database health returns 503: verify network access and Neon branch/endpoint
  availability and credentials. The response intentionally omits database details.
- Migration drift: inspect the model changes and generate/review a new migration;
  do not use `stamp` to conceal a schema mismatch.
- Windows pytest temporary-directory permission errors: agent-created directories
  can belong to a different Windows account. Use a fresh temporary root in your
  shell session, rather than running the tests as Administrator:

  ```powershell
  $testTempRoot = Join-Path $env:TEMP ("debugagent-pytest-" + [guid]::NewGuid())
  New-Item -ItemType Directory -Path $testTempRoot | Out-Null
  $env:PYTEST_DEBUG_TEMPROOT = $testTempRoot
  pytest backend/tests -q
  ```

## Phase 1 acceptance

Verified on 11 December 2026:

- Regular suite: **36 passed, 1 intentionally skipped** integration test, with
  warnings treated as errors (`pytest backend/tests -q -W error`).
- Dependency consistency: `python -m pip check` passed.
- Live Neon test branch: Phase 1D migration roundtrip and constraint checks passed.
  Migration code was unchanged in 1E, so the destructive test was not repeated.
- Actual Uvicorn HTTP requests: both health endpoints returned 200; the database
  endpoint confirmed Neon connectivity. The temporary acceptance server stopped.
- Development database: revision `0001`, inspected schema matched the models,
  and Alembic reported no pending schema differences.

Phase 1 is complete. Its acceptance results above are historical; see the
Phase 2G checks under Tests for current verification commands.

## Phase 2A: security utilities

`backend/app/core/security.py` provides `hash_password`, `verify_password`,
`create_access_token`, and `decode_access_token`. Argon2id uses an explicit
64 MiB / three-iteration / four-lane profile and a new random salt per hash.
Passwords are not trimmed or normalized. Creation/reset password policy and
request size limits will be implemented with the account/API substeps.

JWTs use HS256 and contain only `sub` (UUID), `role`, `iat`, and `exp`. Tokens
are signed, not encrypted. Decoding verifies the configured algorithm,
signature, required claims, integer timestamps, expiry, UUID, role and a
maximum 24-hour lifetime; invalid tokens raise a generic `InvalidAccessToken`.
The helpers do not log plaintext passwords, hashes, tokens or signing keys.

The backend loads `BackendSettings` at startup. `Settings` and
`IntegrationSettings` remain independent of JWT configuration, so database
tools and the future worker do not require the signing secret.

Verification: **100 passed, 1 intentionally skipped**, no warnings with
`pytest backend/tests -q -W error`; `pip check` passed. Startup and liveness
also passed with the local `.env` without exposing its secret values.

At the end of 2A, only health routes existed; login/cookie handling and admin
authorization dependencies were subsequently added in 2C/2D below. Phase 2F enforces the origin policy and login limit. No accounts or schema changes were made in 2A.

## Phase 2B: create the initial administrator

After applying migration `0001`, run from the repository root in an interactive
terminal with the virtual environment active:

```powershell
python -m scripts.create_admin --username your_admin_name
```

Enter the password twice at the hidden prompts. Passwords must be **6–128
characters**, including spaces and Unicode; they are never trimmed. Usernames
must be 3–64 ASCII letters, digits, underscores, hyphens or dots. Username
matching remains case-sensitive (`Admin` and `admin` are different usernames).
If hidden input is unavailable, the command aborts instead of echoing input.
There is no password command-line argument or environment variable.

The command uses `DATABASE_URL`, creates an active ADMIN with no expiry and a
daily limit of 3, and prints only safe account details after committing. To
choose another quota:

```powershell
python -m scripts.create_admin --username your_admin_name --daily-job-limit 7
```

Administrator status does not bypass the future job quota. A limit of 0 means
no job submissions once quota enforcement is implemented in Phase 3. Database
configuration is required; JWT configuration is not required by this script.

An existing username is never overwritten or promoted. Any existing ADMIN,
including an inactive or expired one, prevents another bootstrap. Concurrent
bootstrap commands serialize their existence check/insertion with a
transaction-level PostgreSQL advisory lock (five-second lock wait limit).
This command is for the first administrator, not password recovery or creating
additional administrators. Phase 2E protects administrator activity and expiry.

The shared repository exposes get-by-ID, exact get-by-username, create, stable
pagination (default 20, maximum 100), and explicit partial updates. It accepts
already-hashed passwords, flushes but never commits, and leaves transaction
ownership to its caller. Omitted expiry preserves it; explicit None clears it.
Role and username cannot be changed through the update method. Repository
objects contain hashes. API responses use an explicit set of safe user fields.

Run the repository/bootstrap integration tests on the separate test branch:

```powershell
pytest backend/tests/test_users_integration.py --run-db-tests -q -W error
```

These tests require migration `0001` and an empty test `users` table. They use
savepoints inside an outer transaction and roll back test accounts after each
case, without changing schema or development data. They verify persisted
hashes, role/activity/expiry, duplicates, partial updates, pagination and
rollback. The existing migration integration test remains separately destructive.

Phase 2B verification at completion: **129 regular tests passed, 7 integration tests skipped**,
no warnings; the **six Phase 2B Neon integration tests passed** separately.
The Phase 1 migration roundtrip was not repeated because its code is unchanged.
The development administrator is created manually through the interactive
command above, then verified using safe confirmation/database fields only.

## Phase 2C: cookie authentication

Start the backend, then open `http://localhost:8000/docs` using the same host
throughout the session (cookies for localhost and 127.0.0.1 are separate):

```powershell
python -m uvicorn backend.main:app --reload --no-proxy-headers --no-access-log
```

In Swagger, execute `POST /api/v1/auth/login` with your locally created admin
username and password. The response contains only safe user fields. The browser
stores the HttpOnly authentication cookie; no bearer-token copying or Swagger
Authorize action is required. Execute `GET /api/v1/auth/me` to read your current
account, then `POST /api/v1/auth/logout` to clear the cookie. Subsequent `/me`
requests return 401. See the Phase 2F walkthrough below.

Login failures for unknown usernames, incorrect passwords, inactive users and
expired accounts all return `401 {"detail":"Invalid credentials or account unavailable"}`.
Unknown usernames still perform password verification against a startup-generated
dummy hash; this reduces an obvious timing difference, not every timing variation.
Invalid request bodies return a generic 422 without reflecting values or keys.

Cookies have HttpOnly, SameSite=Lax, the configured Secure flag/path, a 24-hour
Max-Age/expiry and no Domain attribute. Logout deletes with matching attributes
and succeeds even without a valid token. Successful auth responses use
Cache-Control: no-store. JWTs are never returned in JSON.

Every `/me` request uses a fresh session and reloads account activity, expiry
and current role from PostgreSQL. Disabling/expiring an account blocks its
existing cookie. Logout does **not** revoke a copied JWT; it remains usable
until expiration or account restrictions prevent access. Password changes alone
also do not introduce token revocation in V1.

Verification: **153 regular tests passed, 8 integration tests intentionally
skipped**, no warnings. The separate live authentication test passed on the
Neon test branch and rolled back its synthetic user. Existing migration and
repository integration results remain applicable; no schema changes occurred.

```powershell
pytest backend/tests -q -W error
pytest backend/tests/test_auth_integration.py --run-db-tests -q -W error
```

The live auth test requires a migrated, empty test users table and never uses
the real administrator or backend JWT signing secret. Admin authorization is
implemented in 2D below and user management in 2E. Phase 2F adds request protections.

## Phase 2D: administrator authorization

`require_admin()` in `backend/app/core/dependencies.py` reuses verified token
claims and `get_current_user()`. It requires ADMIN in **both** the JWT and the
current database account. FastAPI caches the shared dependency results within
each request, avoiding duplicate account lookups.

- Missing/invalid/expired authentication, or an unavailable account: HTTP 401
  with `{"detail":"Not authenticated"}`.
- Authenticated account with a non-ADMIN database role or token role: HTTP 403
  with `{"detail":"Administrator access required"}`.
- Valid ADMIN token and current active, unexpired ADMIN account: dependency
  returns that account to the protected handler.

Demoting an administrator in the database blocks its existing token on the next
request. Promoting a USER does not elevate an already-issued USER token; the
user must log in again. Role changes are exercised directly in the isolated
tests, not exposed as an API. Admin user-management routes use this
dependency in Phase 2E. No demonstration/admin route was added to production.

Verification: **166 regular tests passed, 9 integration tests skipped**, without
warnings. The authorization test file passed **14 tests** with live database
testing enabled, including one rollback-isolated Neon test of demotion,
promotion/re-login, disabling, expiry and deletion. Your real administrator was
not modified. No new dependencies, configuration variables or migrations.

```powershell
pytest backend/tests -q -W error
pytest backend/tests/test_authorization.py --run-db-tests -q -W error
```

## Phase 2E — Manage recruiter accounts

Start Uvicorn as described above, open `http://localhost:8000/docs` and log in
as the administrator. In the **users** section, use **Try it out** on
`POST /api/v1/users`. Send only `username` and `password` for the default
three jobs per day and 48-hour account lifetime. Remove Swagger's example
`expires_at` field to use that default. Explicit `null` creates a non-expiring
account. Use a unique password of 6–128 characters.

Copy the returned ID into `GET /api/v1/users/{id}` or `PATCH /api/v1/users/{id}`.
Send only the fields to change, for example `{"daily_job_limit": 5}` or
`{"is_active": false}`. A disabled user loses access on their next protected
request. Resetting a password alone leaves existing signed cookies valid.
Administrators can change their password or quota. The API blocks administrator
deactivation, administrator expiry changes, and all username or role changes.

`GET /api/v1/users?limit=20&offset=0` lists all accounts including inactive
and expired ones. The response contains `items`, `total`, `limit` and `offset`.
The maximum page size is 100. All four routes require administrator access.

Run the regular suite and the optional user API test separately. The latter
requires the migrated test branch with an empty users table and rolls back
its synthetic accounts.

```powershell
pytest backend/tests -q -W error
pytest backend/tests/test_user_api_integration.py backend/tests/test_users_integration.py --run-db-tests -q -W error
```

## Phase 2F — Request security

Every write, including login and logout, requires exactly one `Origin` matching
`ALLOWED_ORIGINS` by scheme, host and port. Missing, duplicate, null and untrusted
origins return 403. CLI and test clients must supply the header explicitly.
Login, user creation and user updates require `Content-Type: application/json`
(400 otherwise). Logout needs no body. Reads work without an Origin header.

Credentialed CORS permits GET, POST, PATCH and OPTIONS for configured origins.
Use Accept and Content-Type headers and include credentials for browser requests.
Rejected CORS preflights return 400. The browser can read `Retry-After` on
allowed origins.

After the origin check, each login request counts toward a rolling limit of
five per client IP in 60 seconds, including malformed bodies and successful logins.
Excess requests return 429 with `Retry-After` in seconds before password verification.
Each process keeps its own counters, cleared on restart. At 10,000 active IPs,
new addresses wait for space. Use a shared limit before scaling to multiple workers.
For direct local use, run Uvicorn with `--no-proxy-headers --no-access-log`.
Behind a proxy, trust forwarded addresses only from your configured proxy.

Validation failures return 422 without echoing input. Unexpected failures return
500 and database connectivity failures return 503. The error handler logs only
the status code. Keep passwords and tokens out of URLs.

### Swagger walkthrough on an isolated development database

1. Start the backend and open `http://127.0.0.1:8000/docs`. Allow this origin
   and set `AUTH_COOKIE_SECURE=false` only for local HTTP. Use HTTPS and Secure
   cookies outside local development.
2. Use **Try it out** and **Execute** to log in as the test administrator.
   Check `GET /api/v1/auth/me`, create a recruiter with `POST /api/v1/users`
   and copy the returned ID. List users, fetch that ID and PATCH its daily job limit.
3. Log out (204), check that `/me` returns 401, then sign back in as admin.
4. In a private window, log in as the recruiter. Verify `/me` succeeds and
   listing users returns 403.
5. In the admin window PATCH the recruiter with `{"is_active":false}`.
   Refresh `/me` in the private window and expect 401. Log out of both sessions.

### Troubleshooting authentication

| Symptom | What to check |
|---|---|
| 401 immediately after login | Keep the same hostname throughout. Check the cookie path is `/` and use `AUTH_COOKIE_SECURE=false` only on local HTTP. Restart the server after editing the root `.env`. |
| 403 on login or logout | Match the browser scheme, host and port to an entry in `ALLOWED_ORIGINS`. For CLI requests include that exact `Origin`. |
| 403 on user management | Check `GET /api/v1/auth/me` for an active ADMIN session. |
| 422 on creation or update | Use a 6-128 character password. Remove extra fields and supply a future timezone-aware expiry or null. |
| 429 on login | Wait the number of seconds in `Retry-After`. All sessions on one IP share the limit. |
| 503 | Check `/api/v1/health/db` and the Neon branch configuration without printing credentials. |

Detailed design and development notes are under local, Git-ignored `docs/`.
