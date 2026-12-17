# DebugAgent

An invite-only application for investigating and fixing bugs in reviewed GitHub
repositories. FastAPI handles cookie authentication, user management and job
APIs. A single worker polls PostgreSQL. Simulation is the default. Explicit
sandbox mode prepares pinned repositories and runs their tests in disposable
containers. See [Phase 4G](#phase-4g---worker-integration-and-recovery) for
the opt-in settings, recovery process and controlled calculator demo.
No AI service is called.

For the complete test workflow see [Phase 3H acceptance](#phase-3h-acceptance).
For a manual demo follow local setup, then [submit through Swagger](#phase-3b---submit-and-inspect-jobs)
and [start the worker](#phase-3c---standalone-simulation-worker).

## Local setup (PowerShell)

Run commands from the repository root. Verified with Python 3.13.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r backend/requirements.txt -r worker/requirements.txt
```

If you do not already have `.env`, copy `.env.example` to `.env`. Set
`DATABASE_URL` to your Neon development connection URL. Keep credentials local;
`.env` is ignored by Git and Docker. Do not overwrite an existing `.env`.

### PostgreSQL on Neon

Neon hosts PostgreSQL for this project. Select the development branch in Neon
and use its connection string in the root `.env`. No local PostgreSQL service
or Compose database is needed. Connect with Alembic below to initialize the
schema and check `/api/v1/health/db` after starting the API. If the compute
was idle, allow time for the first connection. Use a different, empty branch
for automated tests.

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
| `WORKER_POLL_INTERVAL_SECONDS` | Worker idle queue check interval | 2 seconds | No |
| `JOB_TIMEOUT_SECONDS` | Worker execution deadline from claim | 300 seconds | No |
| `WORKER_HEARTBEAT_INTERVAL_SECONDS` | Worker check-in interval | 10 seconds | No |
| `JOB_HEARTBEAT_STALE_SECONDS` | Age at which a heartbeat is stale | 60 seconds | No |
| `JOB_RECOVERY_INTERVAL_SECONDS` | Backend stale-job scan interval | 30 seconds | No |
| `MAX_ISSUE_DESCRIPTION_LENGTH` | Backend issue length limit | 5000 characters | No |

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
```

On a fresh development database only, bootstrap the first administrator with
`python -m scripts.create_admin --username your_admin_name` and enter the password
at the hidden prompts. Skip bootstrap when an administrator already exists.
Start the API with one scheduler process.

```powershell
python -m uvicorn backend.main:app --workers 1 --no-proxy-headers --no-access-log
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

## Phase 4G - Worker integration and recovery

Set the same `JOB_EXECUTION_MODE` for the backend and worker in the root
`.env`. The default `simulation` keeps the Phase 3 behavior. Empty the queue
before changing modes because the setting applies when a job is claimed.

- `sandbox` requires a reviewed entry in `ALLOWED_REPOSITORIES` for every job.
  An empty list rejects all sandbox submissions before quota consumption.
  The worker rechecks the repository, branch and actual SHA. Failures never
  fall back to simulation. Keep simulation enabled for normal development
  until hard workspace quotas and a real benchmark have been verified.
- Ordinary pinned repositories run Pytest. Passing tests need no patch.
  Unexpected file changes or failing tests fail the job. The only demo edit
  targets the local calculator layout with `calculator.py`, `test_math.py`
  and `demo_edit.py`. The worker checks the calculator and test contents in
  the sandbox and applies its own fixed edit. It never runs the supplied
  edit script in the job pipeline. This demonstration is independent of AI.
- The worker records progress, the latest bounded test counts and any verified
  patch. It checks cancellation and ownership during sandbox work, and limits
  Git and commands by the claim-time deadline. Raw command logs stay private.
  A command timeout fails that operation. Exhausting the job budget results in
  TIMED_OUT. Cancellation takes precedence during guarded finalization.

### Recovery ownership

Compose runs one API, one worker and one independent watchdog. Only the
worker and watchdog get Docker and workspace access. The API scheduler runs
only in standalone simulation. Start the complete Compose stack together.
Stop other processes consuming the same database first.

```powershell
docker compose config --quiet
docker compose build worker backend
docker build -f sandbox/Dockerfile -t debugagent-sandbox:v1 .
docker compose up -d
docker compose ps
docker compose logs --tail 50 worker watchdog
```

Every `JOB_RECOVERY_INTERVAL_SECONDS` (30 by default), the watchdog marks
stale running jobs FAILED using the existing database guard. It commits
that decision before contacting Docker. It also scans already-terminal jobs
with leftover resources. It matches the canonical job UUID, container labels,
name, workspace mount and stored container ID when present. This covers a
crash between Docker creation and database persistence. Mismatches, unknown
database rows and active jobs do not authorize deletion. Failed cleanup is
rechecked on later scans. Jobs are never automatically retried. Keep the
watchdog running during worker restarts. If the whole stack stops, the next
startup reconciles leftovers.

### Controlled queue test

Use the built images and an isolated empty Neon test branch at revision
0001. Stop other test consumers. This opt-in test authenticates through the
API, claims a real job, substitutes a local Git transport for a deterministic
fixture, runs the real sandbox pipeline and applies the downloaded patch to
a clean checkout. It then leaves a disposable sibling behind without a stored
container ID, ages the heartbeat and runs the watchdog twice. The trusted
test worker and watchdog receive the test URL via stdin. The sandbox never
receives credentials. The fixture removes its rows.

```powershell
$env:RUN_DOCKER_TESTS = "1"
try {
    pytest backend/tests/test_recovery_integration.py::test_sandbox_queue_and_abandoned_container --run-db-tests -q -W error
    pytest worker/tests/test_worker_integration.py::test_sandbox_fences_cancellation_timeout_and_failed_preparation --run-db-tests -q -W error
} finally { Remove-Item Env:RUN_DOCKER_TESTS }
docker ps -a --filter label=debugagent.sandbox=true
Get-ChildItem ./workspaces -Force
```

## Phase 4F - Verified Git patches

The worker generates a patch **after the sandbox is removed** and before
the job workspace is deleted. Sandbox mode uses this flow during execution.

- `generate_patch` compares regular files with the original commit in
  `baseline.git`. The worker supplies exact approved source paths. An empty
  set permits no edits. Test files, hidden metadata, links, special entries,
  permission changes on existing files and unapproved changes fail validation.
- A temporary index and object directory live outside the writable checkout.
  Git receives raw data without filters. Hooks, text conversion and external
  diff helpers are disabled. New, modified and deleted files can share a patch.
- The worker applies the generated bytes to a fresh index at the same commit
  and compares tree IDs before returning a patch. No change returns `None`.
  The complete patch must fit `MAX_PATCH_SIZE_BYTES` (default 1 MiB) and be
  representable as UTF-8 text. Oversized patches are rejected in full.
- `JobRepository.record_patch` writes `debug_jobs.final_patch` once for the
  current owner of a running, uncancelled job at the matching commit. Download
  through the authenticated `GET /api/v1/jobs/{id}/patch` route.

### Reproduce the predefined calculator demonstration

The tests build a disposable local Git repository. Only the fixture redirects
the clone to local Git. Pytest first observes the failing addition test. A
predefined edit changes subtraction to addition inside the sandbox, then
Pytest runs again. No AI calls, remote changes or public GitHub access occur.
The Docker tests also cover a multi-file patch, rejection cases and integrity
of the original bare repository. Start Docker Desktop with Linux containers,
activate the virtual environment and run from the repository root.

```powershell
docker compose build worker
docker build -f sandbox/Dockerfile -t debugagent-sandbox:v1 .
pytest worker/tests/test_repository.py -q -W error
$env:RUN_DOCKER_TESTS = "1"
try { pytest worker/tests/test_docker.py -k patch -q -W error }
finally { Remove-Item Env:RUN_DOCKER_TESTS }
```

To include persistence and download, use an isolated, empty Neon test branch
at revision 0001 in `TEST_DATABASE_URL`. Stop other processes using that
branch. This test uses FastAPI TestClient with an authenticated owner, saves
the verified patch in PostgreSQL, downloads it, compares bytes, then runs
`git apply --check` and `git apply` against a clean copy at the original SHA.
The test rolls back its rows. No demo job remains in Swagger.

```powershell
$env:RUN_DOCKER_TESTS = "1"
try {
    pytest backend/tests/test_jobs_integration.py::test_download_generated_calculator_patch --run-db-tests -q -W error
} finally {
    Remove-Item Env:RUN_DOCKER_TESTS
}
```

## Phase 4E - Restricted Python and Pytest execution

Only use reviewed, pinned repositories. The internal worker interface offers
`active.run_python("scripts/check.py")` for a literal relative script path and
`active.run_pytest()` for the test suite. There is no shell, user-supplied
flag list or command endpoint. No packages are installed at runtime. A
missing module reported in captured output gets a short diagnostic. Treat
all captured bytes as untrusted and keep raw logs out of API responses.

The worker transfers the exported files to UID/GID 10001 and leaves the
bare Git baseline outside the mount. A probe verifies write access in the
container before any tests. The default runtime settings are:

| Control | Default |
| --- | --- |
| CPU, RAM and processes | 1 core, 512 MiB, no extra swap, 64 PIDs |
| Storage | Read-only root, job-only writable bind, 64 MiB noexec tmpfs at `/tmp` |
| Network and privileges | None beyond loopback, all capabilities dropped, no new privileges |
| Output | Combined 65,536 bytes across separate stdout and stderr streams |
| Command budget | 30 seconds or the remaining job deadline, whichever is shorter |

Pass the original claim-time `Deadline` to `sandbox(..., deadline=deadline)`
during worker integration. Each result carries an exit code (possibly absent
after forced termination), stdout, stderr, duration, timeout and truncation
flags, and an optional diagnostic. Excess output is drained and discarded.
On timeout the worker kills the entire container, verifies termination and
retires that sandbox. It also rejects leftover background processes after a
command exits. Normal cleanup removes the container before its workspace.

The 250 MB workspace budget is separate from RAM. A file-size ulimit bounds
individual files. The worker checks aggregate logical and allocated sizes
before, during and after execution, including the protected baseline.
An overflow or unsupported entry stops the sandbox. Sampling can miss brief
spikes and unlinked open files. The Windows 9p bind has no verified hard
aggregate quota. Provision quota-backed storage before enabling live jobs.
Containers share the Docker host's Linux kernel, so a kernel or runtime
vulnerability could bypass isolation. Keep the repository review gate.

With the Phase 4B images present, verify the controlled fixtures in PowerShell.

```powershell
docker compose build worker
pytest worker/tests/test_docker_manager.py -q -W error
$env:RUN_DOCKER_TESTS = "1"
try { pytest worker/tests/test_docker.py -q -W error }
finally { Remove-Item Env:RUN_DOCKER_TESTS }
docker ps -a --filter label=debugagent.sandbox=true
Get-ChildItem ./workspaces -Force
```

## Phase 4D - Temporary sibling containers

The worker's `sandbox(...)` context runs inside the lifetime of a prepared
workspace. The Docker lifecycle tests use synthetic settings and temporary
fixtures. Sandbox mode runs the same manager for pinned, reviewed jobs.

1. Ping the daemon, look up the local sandbox image and use its immutable ID.
2. Inspect the worker bind source and append the job UUID and `repository`.
   On Windows this preserves the drive letter. Never use a path from a request.
3. Create a sibling named `debugagent-sandbox-<job UUID>`. The only bind is
   the job repository at `/workspace`. The trusted worker retains the socket.
4. Save the ID once, before starting, for the owner of a prepared RUNNING job
   with no cancellation request. The transaction ends before the Docker start.
5. Inspect status and mounts. A fixed isolated Python probe checks a temporary
   random marker, non-root identity and absence of sensitive settings. The
   worker streams stdout and stderr under one byte cap and checks the exit code.
6. Stop and remove the container in a finally block before workspace removal.
   A lost create response triggers lookup by name with job and attempt label
   checks. The stored ID is historical after cleanup. If Docker cannot confirm
   removal, the worker retains the workspace for later trusted recovery.

The following CLI operations correspond to the Docker SDK calls. They are
illustrative. The integration test below runs the whole sequence with a fresh
fixture, real mount checks and cleanup. Do not mount the whole workspace root.

| Docker CLI | Python Docker SDK |
| --- | --- |
| `docker version` | `client.ping()` to check connectivity |
| `docker image inspect debugagent-sandbox:v1` | `client.images.get(...)` |
| `docker create --name <name> --network none --read-only --cap-drop ALL --security-opt no-new-privileges --mount type=bind,src=<job-repository>,dst=/workspace <image-id>` | `client.containers.create(...)` with labels and mount |
| `docker start <id>` | `container.start()` |
| `docker inspect <id>` | `container.reload()` and inspect attributes |
| `docker exec <id> python -I -B -S -c "<fixed probe>"` | `exec_create`, streaming `exec_start`, then `exec_inspect` |
| `docker stop -t 2 <id>` | `container.stop(timeout=2)` |
| `docker rm -fv <id>` | `container.remove(force=True, v=True)` |

Run in PowerShell with the virtual environment activated and Phase 4B images built.

```powershell
python -m pip install -r worker/requirements.txt
docker compose build worker
pytest worker/tests/test_docker_manager.py -q -W error
$env:RUN_DOCKER_TESTS = "1"
try { pytest worker/tests/test_docker.py -q -W error }
finally { Remove-Item Env:RUN_DOCKER_TESTS }
docker ps -a --filter label=debugagent.sandbox=true
Get-ChildItem ./workspaces -Force
```

Run the separate database test only on an empty, migrated Neon test branch
with other test processes stopped. Use
`pytest worker/tests/test_worker_integration.py::test_container_requires_owned_prepared_running_job --run-db-tests -q -W error`.

The Docker client timeout covers API communication. The worker separately
enforces command timeouts. See Phase 4G for independent crash cleanup.

## Phase 4C - Reviewed repository preparation

The Linux worker can prepare a pinned repository. Leave `ALLOWED_REPOSITORIES=[]` until a public
benchmark and commit have been reviewed. The Docker test uses a temporary
calculator repository with local Git transport and networking disabled.

For a claimed job, `prepare_repository` checks ownership before reading the
URL and branch, then releases the transaction. It checks the allowlist,
clones a single branch into a bare Git repository and verifies the actual
commit. Raw Git blobs are exported without checkout filters. Hooks, interactive
credentials, redirects, submodules and symlinks are disabled or rejected.
A guarded transaction saves the SHA once before the workspace is yielded.
No source is stored in PostgreSQL. Stop all writers before context exit,
which removes the job directory.

| View | Path |
| --- | --- |
| Host | `./workspaces/<job UUID>/` |
| Worker | `/tmp/debugagent/<job UUID>/` by default |
| Protected Git data | `<job UUID>/baseline.git/` |
| Sandbox | Mount only `<job UUID>/repository/` at `/workspace` |

Use the daemon's bind source from the worker's mount metadata for a future
sibling mount. It differs from the worker path on Docker Desktop.

The initial 50 MB repository budget counts Git data plus expanded files.
The 250 MB job budget includes temporary batch files. Both use decimal MB.
Depth one limits history only. The worker monitors logical file sizes while
Git runs, checks expanded sizes before export and stops the Git process group
on timeout or detected overflow. The 60-second clone budget is capped by the
remaining job deadline. Sampling allows transient overshoot and excludes
filesystem overhead. The Windows Docker Desktop 9p bind has no verified
per-job quota. Verify hard disk limits before enabling real sandbox jobs.

With the Phase 4B images present, run the following from the repository root.

```powershell
docker compose build worker
pytest worker/tests/test_repository.py -q -W error
$env:RUN_DOCKER_TESTS = "1"
try { pytest worker/tests/test_docker.py -q -W error }
finally { Remove-Item Env:RUN_DOCKER_TESTS }
```

On a separate empty Neon test branch at revision 0001 only, run
`pytest worker/tests/test_worker_integration.py::test_record_commit_is_owned_immutable_and_cancel_safe --run-db-tests -q -W error`.

## Phase 4B - Local Docker images and Compose

Use Docker Desktop with Linux containers. The API and worker share the
existing Neon PostgreSQL branch at revision 0001. Configure the root
`.env` first. Keep it outside images. Use `docker compose config --quiet`
because unfiltered configuration output can contain credentials.

From PowerShell in the repository root, build the API and worker from the
independent targets in `worker/Dockerfile`, then build the reusable sandbox.

```powershell
docker compose config --quiet
docker compose build backend worker
docker build -f sandbox/Dockerfile -t debugagent-sandbox:v1 .
```

For POSIX shells, `sh scripts/build_sandbox.sh` performs the sandbox build.
The script reads the exported `SANDBOX_IMAGE` or uses the default tag. If
overriding the tag in .env, build that same tag explicitly. The following
checks use the default tag and synthetic settings. They never start the
queue consumer or access Neon.

```powershell
$env:RUN_DOCKER_TESTS = "1"
try { pytest worker/tests/test_docker.py -q -W error }
finally { Remove-Item Env:RUN_DOCKER_TESTS }
```

These tests run trusted local images. The worker calls the Docker API via
`docker.from_env().ping()` and looks up the sandbox image. The worker and watchdog
mount `/var/run/docker.sock`. Socket access grants powerful daemon control
even with a read-only mount. Never add it to the API or sandbox. Rebuild
images after source changes. The build context uses an allowlist in
`.dockerignore` that must include any new runtime packages.

**Starting the services consumes pending jobs and enables stale-job recovery.**
Stop other API, worker and recovery processes using the same branch first.
There is no permanent sandbox service.

```powershell
docker compose up -d
docker compose ps
Invoke-RestMethod http://127.0.0.1:8000/api/v1/health/db
docker compose logs --tail 30 worker watchdog
docker compose down
```

Only the API publishes a port, on loopback. The worker sees the ignored
host directory `./workspaces` at `WORKSPACE_ROOT` (default `/tmp/debugagent`).
Phase 4D verified the daemon source mapping and job-only bind on Docker
Desktop. The image runs as a non-root user. The manager disables networking
and makes the root filesystem read-only. See Phase 4E for runtime limits.

## Phase 4A - Repository and sandbox configuration

The API and worker read `ALLOWED_REPOSITORIES` from the root `.env` or process
environment. Keep `ALLOWED_REPOSITORIES=[]` until a repository is reviewed.
An empty list approves no checkout. Simulation still accepts syntactically
valid submissions. These settings do not enable cloning or Docker execution.

The following example uses a fictional repository and placeholder SHA.

```dotenv
ALLOWED_REPOSITORIES='[{"repository_url":"https://github.com/example/demo","branch":"main","commit_sha":"0123456789abcdef0123456789abcdef01234567"}]'
```

Use one full 40-digit hexadecimal commit per repository and branch. GitHub
repository matching ignores case, a trailing slash and one optional `.git`
suffix. Branches are case-sensitive. A changed branch tip requires review
before updating the pin. The future worker must compare the actual checkout
with the approved SHA before running code.

Worker defaults are listed in [.env.example](.env.example). No changes to
an existing root `.env` are required for simulation.

| Worker setting | Default | Intended use |
| --- | --- | --- |
| `SANDBOX_IMAGE` | `debugagent-sandbox:v1` | Reusable image |
| `WORKSPACE_ROOT` | `/tmp/debugagent` | Linux parent directory for per-job workspaces |
| `SANDBOX_MEMORY_LIMIT_MB` | 512 | Container RAM |
| `SANDBOX_CPU_LIMIT` | 1.0 | CPU cores, including fractional values |
| `SANDBOX_PIDS_LIMIT` | 64 | Processes and threads |
| `SANDBOX_TMPFS_LIMIT_MB` | 64 | Temporary memory-backed filesystem |
| `MAX_REPOSITORY_SIZE_MB` | 50 | Repository preparation limit |
| `MAX_WORKSPACE_SIZE_MB` | 250 | Per-job storage budget including baseline |
| `REPOSITORY_CLONE_TIMEOUT_SECONDS` | 60 | Clone budget |
| `SANDBOX_COMMAND_TIMEOUT_SECONDS` | 30 | Individual command budget |
| `MAX_COMMAND_OUTPUT_BYTES` | 65536 | Combined stdout and stderr capture |
| `MAX_PATCH_SIZE_BYTES` | 1048576 | Maximum complete patch |

All limits must be positive. The repository must fit in the workspace.
The existing `JOB_TIMEOUT_SECONDS=300` covers preparation and execution.
Each operation will be capped by the remaining job time.

Workspace validation checks Linux path syntax even on Windows. Before real
execution, verify the dedicated directory's visibility to the Docker daemon,
mount permissions, symlink safety and storage quotas. No filesystem or
Docker resources are created during configuration validation.

Run `pytest backend/tests/test_config.py -q -W error` to check the settings.

## Phase 3A - Job configuration

The six job settings above are optional positive integers. Existing root `.env`
files work without edits. Both services validate the heartbeat interval and stale
threshold together. Use the same pair in each environment and keep the interval
strictly below the threshold. The default 10-second interval leaves room for
delayed check-ins before a heartbeat becomes stale at 60 seconds.

`get_worker_settings()` uses the same Neon `DATABASE_URL` as FastAPI and
requires no JWT secret. Database-only tools remain independent of job settings.
Phase 3B uses the issue limit during submission. The worker simulates execution.
The worker enforces the execution deadline. FastAPI checks for stale jobs while running.

Revision `0001` already stores ownership, heartbeat, cancellation, results and
timings. V1 will use one sequential worker. The existing partial unique index
allows one pending or running job per user. It does not limit the total number
of workers. The execution timeout is configured per worker, with no per-job
snapshot. Patches use the existing `final_patch` text column.

Run the configuration tests without connecting to Neon.

```powershell
pytest backend/tests/test_config.py -q -W error
```

## Phase 3B - Submit and inspect jobs

Use a disposable development account for manual checks. Jobs stay PENDING
until the standalone worker claims them. Each submission uses a daily quota slot.

1. Start FastAPI and open `http://127.0.0.1:8000/docs`. Sign in through
   `POST /api/v1/auth/login` and use the same browser window for the jobs routes.
2. Execute `POST /api/v1/jobs` with this illustrative JSON body.

```json
{
  "repository_url": "https://github.com/example/demo",
  "branch": "main",
  "issue_description": "The total is incorrect when the cart is empty."
}
```

3. Expect 201 and copy the returned `id` into `GET /api/v1/jobs/{id}`.
4. Try `GET /api/v1/jobs?status=PENDING&limit=20&offset=0`. Users see their own
   submissions. Administrators can list and retrieve all jobs.

The API validates URL syntax only. It does not contact GitHub, check visibility,
clone anything or execute the issue. Use only reviewed public repositories.
Omitting `branch` selects `main`. The issue must contain non-whitespace text
within the configured character limit. Keep secrets out of submissions.

The API locks the current user row, rechecks the account and counts all jobs
submitted since midnight UTC, including failed, timed-out and cancelled jobs.
Quota exhaustion returns 429. Otherwise an existing pending or running job
returns 409. Rejected submissions consume no quota.

## Phase 3C - Standalone simulation worker

Start FastAPI as above. In another PowerShell terminal at the repository root,
activate the same environment and run one worker.

```powershell
.\.venv\Scripts\Activate.ps1
python -m pip install -r worker/requirements.txt
python -m worker.main
```

The worker uses the root `DATABASE_URL`. It will process **all pending jobs**
on that database, including earlier submissions. It needs no JWT or AI key.
Use Ctrl+C to request shutdown after the current simulation. Start only **one**
worker per database. Each process handles one job at a time. Row locking stops
two processes claiming the same job but permits them to claim different jobs.

Submit a job as described above. Poll `GET /api/v1/jobs/{id}` every two seconds
or watch the worker logs. Expect PENDING, RUNNING and then COMPLETED. A fast
transition may occur between reads. Completion means three simulated steps
finished, with about three seconds of simulated work plus database time.
No repository is contacted, code changed, tests run, patch created or tokens used.
Tests can inject a failure through the executor's Python-only fail_at argument.

When idle the worker waits WORKER_POLL_INTERVAL_SECONDS (default 2). It picks
the oldest available pending row by created_at and UUID. FOR UPDATE locks it
and SKIP LOCKED passes rows held by another transaction. Selection and assignment
of RUNNING, worker ID, start time and initial heartbeat share one transaction.
The commit releases the lock before execution. Each step uses a new transaction
that checks current ownership. Only the current owner of a RUNNING job can
finalize it. Failed jobs are never automatically retried.

A separate heartbeat thread renews ownership during execution. If the
process stops unexpectedly, the backend detects stale jobs as described in
Phase 3F below. Restarting a worker never requeues an abandoned job.

## Phase 3D - Inspect job progress

In Swagger, sign in as the submitter or an administrator. Use the job UUID
from the submission response for `{id}`.

1. Execute `GET /api/v1/jobs/{id}/steps`. The response is an array in execution
   order. An empty array means no visible steps have been persisted yet.
2. Use the last returned `step_number` as `after_step_index` on the next call.
   For example, `?after_step_index=1` returns steps 2 and 3 once both exist.
   Keep the cursor unchanged on an empty result. Store it separately per job.
3. Copy a step's UUID from its `id` field into
   `GET /api/v1/jobs/{id}/steps/{step_id}` to inspect that event.
4. Poll job detail and steps every two seconds while active. After the job
   reaches a terminal status, fetch steps once more to pick up the last event.

The simulator records each step after it finishes. The API serves public labels
and timing information only. Raw tool inputs, outputs and internal logs stay
private. A step UUID under a different job returns 404 even for administrators.

```powershell
pytest backend/tests/test_agent_steps.py -q -W error
pytest backend/tests/test_jobs_integration.py -k worker_progress --run-db-tests -q -W error
```

The second command requires the migrated, empty Neon test branch described
below. It runs the consumer inside the test and rolls back the test records.

## Phase 3E - Cancel a job or verify its timeout

In Swagger, sign in as the owner or an administrator. Use the job UUID with
`POST /api/v1/jobs/{id}/cancel`. No body is needed. A trusted Origin is required.

| State when PostgreSQL applies the request | HTTP | Result |
|---|---|---|
| PENDING | 200 | Immediately CANCELLED with a completion timestamp |
| RUNNING | 202 | Still RUNNING with cancel_requested true until the worker stops |
| COMPLETED, FAILED, CANCELLED or TIMED_OUT | 409 | Terminal result preserved |

Repeat requests while RUNNING are accepted. Poll job detail after a 202.
The worker checks cancellation when writing a step and again when finalizing.
If cancellation commits first, it wins over success, failure or timeout.
If completion commits first, cancellation returns 409. Previously recorded
steps stay available. The account's active slot is released at the terminal
transition. Cancelled and timed-out jobs still count toward the UTC daily limit.

### Reproduce with the simulator

Use an isolated development account with available quota and no unrelated
pending jobs. The worker always uses DATABASE_URL, not TEST_DATABASE_URL.

1. Stop the worker with Ctrl+C. Submit a job and cancel it before starting
   the worker. Check that status is CANCELLED and started_at is null.
2. Submit another job. Prepare the cancellation request in Swagger before
   starting the worker. Execute it as soon as the worker logs the claim.
   Check for 202, then CANCELLED. If the short simulation already completed,
   the expected response is 409. Stop the worker before the next check.
3. For timeout, start one worker with a temporary one-second deadline in its
   own PowerShell terminal. Submit a job and check for TIMED_OUT and the
   message "Job timed out". Stop with Ctrl+C to restore the previous setting.

```powershell
$previousTimeout = $env:JOB_TIMEOUT_SECONDS
try {
    $env:JOB_TIMEOUT_SECONDS = "1"
    python -m worker.main
} finally {
    $env:JOB_TIMEOUT_SECONDS = $previousTimeout
}
```

The normal budget is 300 seconds from claim. A monotonic timer excludes
queue time and avoids wall-clock adjustments. The simulator caps each wait
to the remaining budget and closes its generator on exit. Database latency
can delay the visible terminal update. Future external calls will need their
own deadlines. An offline worker cannot acknowledge a running cancellation.

For repeatable checks on the separate empty, migrated test branch, with no
other workers using that branch, run the following serially.

```powershell
pytest backend/tests/test_jobs_integration.py worker/tests/test_worker_integration.py --run-db-tests -q -W error
```

## Phase 3F - Worker heartbeat and crash recovery

Install the updated backend requirements in the project virtual environment.
Start exactly one FastAPI process per database for V1 and one standalone worker
in a second terminal. The example below starts the API without a reloader.

```powershell
python -m pip install -r backend/requirements.txt
python -m uvicorn backend.main:app --workers 1 --no-proxy-headers --no-access-log
```

```powershell
python -m worker.main
```

FastAPI starts one in-memory APScheduler interval job during startup and
waits for it to shut down before disposing the database engine. It coalesces
missed intervals and runs at most one scan at a time **per process**. Multiple
API replicas or Uvicorn workers would each start another scheduler. Do not
run multiple instances against the same database in V1.

The claim sets the first heartbeat. During execution a separate thread opens
a short transaction every `WORKER_HEARTBEAT_INTERVAL_SECONDS` (10 by default).
Only the current worker can refresh a RUNNING job. A typical three-second
simulation completes before its first periodic update. If ownership is lost,
the executor stops at a safe boundary. Progress and final writes also verify
ownership in PostgreSQL.

Every `JOB_RECOVERY_INTERVAL_SECONDS` (30 by default), the backend marks
RUNNING jobs older than `JOB_HEARTBEAT_STALE_SECONDS` (60 by default) since
the last heartbeat as FAILED. If heartbeat is missing, the scan uses start
time, then creation time. PostgreSQL evaluates freshness and status in one
conditional update. This protects a heartbeat committed while a scan waits.
The usual detection delay is 60-90 seconds from the last heartbeat. An API
outage or database connectivity problem can delay recovery. A long worker
connectivity outage can also cause recovery even if the process is alive.

Recovered jobs retain their history and quota usage, release the active
slot and are never automatically retried. Recovery also applies to abandoned
RUNNING jobs with a pending cancellation. No Docker access is needed. Phase 4
will define trusted cleanup of abandoned workspaces outside the public API.

### Reproduce a worker crash safely

Use an empty, migrated, separate `TEST_DATABASE_URL` branch with no other
workers or API processes connected to it. Run from the repository root.

```powershell
pytest backend/tests/test_recovery_integration.py -k crash_and_restart --run-db-tests -q -W error
```

This opt-in test starts the FastAPI lifespan and submits a synthetic job,
then launches its own worker with one-second heartbeats. It observes a renewal,
kills that subprocess, checks the heartbeat stops and waits for FAILED using
a five-second stale threshold and one-second scans. It verifies late writes
are rejected, restarts the worker, and verifies a new job finishes while the
original stays failed. It removes its test rows and checks cleanup. The short
intervals are local to the test. Ctrl+C in normal use is a graceful stop.

## Phase 3G - Download a job patch

Sign in as the job owner or a verified administrator. Check
`GET /api/v1/jobs/{id}` for the summary, safe test counts and `patch_available`.
When true, execute `GET /api/v1/jobs/{id}/patch` using the same session.
The response is a UTF-8 text attachment named `debugagent-<job-uuid>.patch`.
The API reads the existing PostgreSQL text column directly. No artifact
directory or additional environment variable is required.

The simulator produces no patches, so a normal simulated job reports
`patch_available: false` and returns 404 on download. A patch being present
does not establish that it fixes the issue. Review any patch before applying it.

The following checks use synthetic content. The second command runs the
download fixture inside a rollback-only transaction on the isolated, empty,
migrated Neon test branch. It leaves no demo patch for subsequent downloads.

```powershell
pytest backend/tests/test_jobs.py -k patch -q -W error
pytest backend/tests/test_jobs_integration.py -k patch_download --run-db-tests -q -W error
```

## Phase 3H acceptance

On 15 December 2026 the offline run passed 365 tests and skipped 23 opt-in
tests. All 13 Phase 3 PostgreSQL tests passed separately on Neon. The remaining
opt-in tests cover earlier phases. Alembic found no drift at revision 0001.
A read-only check confirmed zero users, jobs and steps on the test branch
after cleanup. Dependency and Git whitespace checks passed.

Use the activated virtual environment at the repository root. No manually
started API or worker is needed for these tests. Run the offline checks first.

```powershell
pytest -q -W error
python -m pip check
git diff --check
```

For live testing, set `TEST_DATABASE_URL` to a separate empty Neon branch.
Check that it did not inherit accounts or jobs from its parent. Do not clear
a populated branch to make the tests pass. Stop other processes using the
test branch and run the following commands serially. The schema and connection
checks below explicitly select the test target.

```powershell
alembic -c backend/alembic.ini -x target=test current
# Uncomment only for a new, empty test database below revision 0001
# alembic -c backend/alembic.ini -x target=test upgrade head
alembic -c backend/alembic.ini -x target=test check
pytest backend/tests/test_jobs_integration.py backend/tests/test_recovery_integration.py worker/tests/test_worker_integration.py --run-db-tests -q -W error
```

Keep the file selection above. A blanket `pytest --run-db-tests` includes the
destructive Phase 1 migration test. The Phase 3 suite uses rollback where
possible. Separate connections and subprocesses require committed data, so
those tests remove their own rows and check cleanup. A forced interruption
can leave synthetic data behind.

| What to verify | Where it runs |
|---|---|
| Cookie login, submission, real worker process, progress cursor, terminal results and logout | `backend/tests/test_recovery_integration.py -k authenticated_job_lifecycle` |
| Kill after renewal, detect failure and restart without retry | `backend/tests/test_recovery_integration.py -k crash_and_restart` |
| Quota races, ownership, pagination, cancellation, timeout, step access and patch fixture | `backend/tests/test_jobs_integration.py` |
| FIFO, competing claims, transaction release, failure, stale owners and heartbeat races | `worker/tests/test_worker_integration.py` |

The HTTP tests use FastAPI TestClient with the application lifespan. The
process tests launch `python -m worker.main` against the test branch.
For a manual walkthrough use the Phase 3B through 3G sections above.

## Additional test commands

Regular tests use fake configuration, offline PostgreSQL DDL, and an in-memory
SQLite table for session lifecycle checks. They do not contact Neon. The live
PostgreSQL integration tests are skipped unless explicitly enabled.

### Phase 2G acceptance checks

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

### Phase 3B job integration tests

Use the separate, migrated `TEST_DATABASE_URL` branch at revision `0001`
with an empty users table and no worker running. Run these tests serially.
The visibility test rolls back. The concurrency test commits one synthetic
account and its job so two connections can observe the same rows. It removes
only that account and its jobs and verifies cleanup. An interrupted test run
can leave synthetic rows behind.

```powershell
pytest backend/tests/test_jobs_integration.py --run-db-tests -q -W error
```

### Phase 3C worker integration tests

Stop other workers on the isolated test branch. Use a migrated, empty
`TEST_DATABASE_URL` distinct from the development database. These tests use
real PostgreSQL connections with overlapping transactions. They commit synthetic
accounts, jobs and steps, remove only their own records and verify cleanup.
Run serially. Forced termination can leave fixture rows behind.

```powershell
pytest worker/tests -q -W error
pytest worker/tests/test_worker_integration.py --run-db-tests -q -W error
```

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
you need. The worker reuses `shared/` and will not own a second migration tree.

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
tools and the worker do not require the signing secret.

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

Administrators have the same quota rules as other users. A limit of 0 blocks
new submissions. Database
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
Login, user creation, user updates and job submission require `Content-Type: application/json`
(400 otherwise). Logout needs no body. Reads work without an Origin header.

Credentialed CORS permits GET, POST, PATCH and OPTIONS for configured origins.
Use Accept and Content-Type headers and include credentials for browser requests.
Rejected CORS preflights return 400. The browser can read `Retry-After` and `Content-Disposition` on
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
