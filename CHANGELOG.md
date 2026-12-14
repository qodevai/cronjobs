# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [2.5.0] - 2026-12-14

### Added
- **A job's output is exported as an OpenTelemetry log record.** With telemetry enabled,
  each run that printed something produces one log record: the whole output as the body
  (cut to the limits of the scheduler's own log), the attributes `cronjob.job_id`,
  `cronjob.container_name`, `cronjob.status` and `cronjob.exit_code`, and the trace and
  span id of the run's `cronjob.execute` span. A backend can show a run's output with the
  run, and the output stays one record; container log collection splits it into one
  record per line. `INFO` for a successful run, `WARN` for a failed one.

  **If you have telemetry enabled, job output now goes to your OTLP backend** (to
  `/v1/logs` of the configured endpoint, or to `OTEL_EXPORTER_OTLP_LOGS_ENDPOINT`). Set
  `OTEL_LOGS_EXPORTER=none` to keep it out; metrics and traces stay on.

## [2.4.2] - 2026-12-14

### Changed
- **A successful job's output is logged up to 2000 characters, not 200.** Jobs that print
  a summary (a sync's counts, a report's totals) had it cut in the middle, and the
  scheduler's log is often the only place that summary is kept. The new environment
  variable `SUCCESS_OUTPUT_CHARS` sets another limit; `0` logs no output of successful
  jobs, and a value that is not a whole number stops the scheduler at start. Output beyond
  the limit is now marked with `…[truncated to first N chars]`. Set
  `SUCCESS_OUTPUT_CHARS=200` to keep the old amount.

## [2.4.1] - 2026-11-12

### Security
- Locked runtime dependencies updated for scanner findings: `certifi` 2026.6.17 →
  2026.10.23 (critical), `aiohttp` 3.13.0 → 3.14.5 (with `yarl` 1.25.1) and `urllib3`
  2.7.0 → 2.8.0 (high).
- The image now runs `apk upgrade` on its Alpine base (krb5-libs, high), and release
  builds skip the layer cache so that upgrade is never reused from an older build.

## [2.4.0] - 2026-09-29

### Changed
- **Job ids are now stable across redeploys and label edits.** An id was
  `<container-id>-job-<line-index>`, which moved on two axes: the container id is a fresh
  SHA on every redeploy, and the line index shifts whenever a line above it is added,
  removed, or reordered. Both re-identified the job in the `cronjob.last_run_failed`
  series, so a job that was failing across a redeploy had its alert resolve and re-fire
  under a new name — splitting its history and briefly hiding a real failure.

  Ids are now `<container-name>:<command>`, e.g.
  `linkedin-dashboard-dashboard-1:python-sync_outlook_emails.py`, so an alert also names
  the job instead of a 64-character hash. The compose replica suffix is kept
  deliberately: jobs live in a dict keyed by id, so collapsing `-1`/`-2` would let one
  replica's job silently overwrite the other's. Where slugging is ambiguous — the same
  command on several schedules, or different commands that slug alike — each member gets
  a digest of its own command and schedule, never its position, so reordering cannot swap
  identities.

  **Upgrade note:** this re-identifies every job once. An alert firing at the moment of
  upgrade resolves as its old series stops being exported (the gauge prune from 2.3.2
  handles that) and re-fires under the new id if the job is still failing. Upgrade while
  the board is green.

## [2.3.2] - 2026-07-10

### Fixed
- `cronjob.last_run_failed` no longer stays firing forever after a container redeploy. The
  gauge is keyed partly by job id (`<container-id>-job-N`), so a redeployed container's jobs
  get new ids and the old entries were never overwritten — a lingering `failed=1` from before
  the redeploy kept being re-exported on every scrape, holding the alert open until a scheduler
  restart. The gauge callback now reconciles against the live scheduled-job set and prunes state
  for jobs that are no longer scheduled, so a redeployed-away hash disappears on the next scrape.

## [2.3.1] - 2026-07-02

### Fixed
- A failed job now logs the **tail** of its output (last 4000 chars) instead of the first 200.
  Errors and tracebacks surface at the end of a run, so head-truncation typically logged only
  startup noise and hid the actual failure. Successful runs still log a short (200-char) snippet.

## [2.3.0] - 2026-07-01

### Added
- New metric `cronjob.last_run_failed` (observable gauge): `1` when a job's most recent run
  did not succeed, else `0`, carrying `cronjob.job_id` and `cronjob.container_name`. The value
  is held between runs, so it reflects each job's *current* state and only clears when the same
  job runs again and succeeds. This lets an alert on `latest(cronjob.last_run_failed) == 1` stay
  firing until the job recovers, instead of flapping like a windowed count of non-success
  `cronjob.executions` (which auto-resolves once a brief periodic failure ages out of the window).

## [2.2.0] - 2026-06-23

### Added
- Optional, vendor-neutral **OpenTelemetry** support, configured entirely via standard `OTEL_*`
  environment variables and disabled by default (no-op unless `OTEL_EXPORTER_OTLP_ENDPOINT` is set):
  - Metrics: `cronjob.executions` (counter) and `cronjob.duration` (histogram, seconds), tagged
    with `cronjob.job_id`, `cronjob.container_name`, and `cronjob.status`
    (`success`/`failure`/`timeout`/`error`).
  - Traces: one `cronjob.execute` span per run, marked as an error on non-zero exit, timeout, or
    failure to start.
  - **Trace-context propagation**: the active span's W3C context is injected into each executed
    command's environment (`TRACEPARENT`/`TRACESTATE`), so an instrumented job can continue the
    same trace and appear as a child of `cronjob.execute`.
  - Documented under "OpenTelemetry (metrics & traces)" in the README.
- New runtime dependencies: `opentelemetry-sdk`, `opentelemetry-exporter-otlp-proto-http`
  (imported lazily; inert when telemetry is not configured).

## [2.1.0] - 2025-11-10

### Added
- Docker healthcheck to verify scheduler process is running
  - Checks every 10s with 10s start period
  - Prevents unhealthy containers from receiving traffic
  - Enables proper dependency ordering in docker-compose
- Enhanced CI/CD pipeline with comprehensive error detection:
  - Added smoke test to verify production Docker image can start
  - Added healthcheck verification to catch crash-looping containers
  - Added job execution verification (line count > 0) to ensure scheduler actually works
  - Fixed e2e test that was passing even when no jobs executed

### Fixed
- Fixed ModuleNotFoundError in production Docker image by using `uv run` to access virtualenv
- Fixed pyright type checking in CI by installing libatomic1 dependency for Node.js
- Fixed e2e test that wasn't actually verifying jobs executed (only checked if file exists)
- Schedule display now shows RRULE syntax instead of unhelpful DTSTART timestamp
- Improved type annotations for `Job.rrule` field (changed from `any` to `RRule | RRuleSet`)

### Changed
- docker-compose now waits for scheduler to be healthy before starting worker containers
- e2e tests now verify container health instead of just checking if it's "Up"

## [2.0.0] - 2025-10-13

### Changed (BREAKING)
- **Changed default label from `cronjob` to `ai.qodev.cronjobs`** for better Docker naming conventions
  - Follows reverse DNS notation as per Docker documentation
  - Label name remains configurable via `WATCH_LABEL` environment variable
  - Users can continue using `cronjob` by setting `WATCH_LABEL=cronjob`

### Added
- Developer experience improvements:
  - Comprehensive Makefile with 15+ commands for common tasks
  - Pre-commit hooks with auto-formatting and linting
  - `make help` command for command discovery
  - Quick setup commands: `make install`, `make check`, `make test`
- Enhanced CI/CD:
  - Added typos workflow for spell checking
  - Enhanced CI with better path filtering and optimizations
  - Codecov integration for test coverage tracking
  - Duration tracking for slow tests (`--durations=10`)
- New formatting utilities module (`formatting.py`):
  - Human-readable duration formatting
  - Next run time calculations with RRULE support
  - Comprehensive test coverage for formatting logic
- Documentation improvements:
  - Added CONTRIBUTING.md with detailed development guidelines
  - Enhanced CLAUDE.md with Alpine migration learnings and git conventions
  - Added pre-commit hook documentation
  - Updated all examples to use new label name

### Changed
- Migrated Docker base image from `python:3.12-slim` to `python:3.12-alpine`
- Reduced Docker image size by ~24 MB (from 75 MB to 51 MB)
- Improved logging output format for better readability
- Enhanced test coverage with new formatting tests

### Security
- Fixed HIGH severity OpenSSL vulnerability (CVE-2025-9230)
- Reduced total vulnerabilities by 88% (from 25 to 3)
- Eliminated all HIGH severity vulnerabilities
- Reduced vulnerable packages from 11 to 2

## [1.0.0] - 2025-10-09

### Added
- Production-ready release
- Multi-stage Docker builds (test/production targets)
- End-to-end testing in CI pipeline
- Comprehensive test coverage (71%)
- Docker-based CI/CD running Python 3.12

### Changed
- Python version fixed to 3.12 (matching Docker image)
- CI now runs all tests in Docker containers
- Optimized production Docker image (200MB)
- Updated documentation and badges

### Fixed
- README.md encoding issues (removed Unicode tree characters)
- PLR0912 linting issue in executor.py
- Coverage extraction in CI workflow

## [0.1.0] - 2025-10-09

### Added
- Initial release of Docker-native cronjob scheduler
- RRULE-based scheduling (RFC 5545 recurrence rules)
- Event-driven container monitoring via Docker API
- Concurrent job execution using asyncio
- Support for multiple jobs per container
- Case-insensitive RRULE parsing (uppercase/lowercase/mixed)
- Comprehensive test suite with pytest
- GitHub Actions CI/CD pipeline
- Docker Hub multi-arch publishing (amd64/arm64)
- Complete documentation (README, CONTRIBUTING, SECURITY, QUICKSTART)
- Example configurations and docker-compose files
- Configurable logging levels (DEBUG, INFO, WARNING, ERROR)
- Graceful shutdown handling (SIGTERM/SIGINT)

### Features
- Stateless design - no persistent storage required
- Fire-and-forget job execution
- Automatic schedule anchoring for consistent timing
- Docker socket read-only access
- Minimal dependencies (aiodocker, python-dateutil)

[2.5.0]: https://github.com/qodevai/cronjobs/releases/tag/v2.5.0
[2.4.2]: https://github.com/qodevai/cronjobs/releases/tag/v2.4.2
[2.4.1]: https://github.com/qodevai/cronjobs/releases/tag/v2.4.1
[2.4.0]: https://github.com/qodevai/cronjobs/releases/tag/v2.4.0
[2.3.1]: https://github.com/qodevai/cronjobs/releases/tag/v2.3.1
[2.3.0]: https://github.com/qodevai/cronjobs/releases/tag/v2.3.0
[2.1.0]: https://github.com/qodevai/cronjobs/releases/tag/v2.1.0
[2.0.0]: https://github.com/qodevai/cronjobs/releases/tag/v2.0.0
[1.0.0]: https://github.com/qodevai/cronjobs/releases/tag/v1.0.0
[0.1.0]: https://github.com/qodevai/cronjobs/releases/tag/v0.1.0
