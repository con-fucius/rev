# Revenue agent

An internal revenue assistant with private chats, generated and validated Doris queries, grounded answers, tables and saved-data charts. PostgreSQL retains exact results, content versions and audit evidence.

`Browser → app/Agno → LiteLLM → model or Doris MCP → Doris`

One app image serves UI/API and execution. No direct Doris connection, separate frontend, broker, vector database or bundled monitoring stack.

## Release status

**0.6.0 final baseline: locally qualified, conditional internal UAT candidate. Production query execution is blocked.** MCP 0.6.1 can replay SQL after connection loss; the app cannot disable that behavior. Do not label production as UAT to bypass the gate. Actual internal identity, model/MCP, approved data, TLS and operational acceptance remain required.

Published Linux amd64 image: `revenue-agent:0.6.0-80b671d0877e`, OCI index `sha256:80b671d0877ee1ce35e4f425110a12b5de75e92da55500906faa865a3a8c5c25`. Installed size is about 447 MiB; exported archive about 97 MiB. No model weights are downloaded.

## Prerequisites

- Linux amd64 host with [Docker Engine](https://docs.docker.com/engine/install/), Bash and access to the supplied bundle or platform registry. No host Python/Node is needed to run the image. Building also needs the pinned base image and Python package index.
- Dedicated PostgreSQL database and least-privilege app principal; internal connections require `sslmode=verify-full` and trusted certificates. Local qualification used PostgreSQL 16.15; the platform's actual version still needs acceptance.
- Reachable HTTPS LiteLLM model and MCP interfaces, separate scoped keys, registered Doris MCP, and a least-privilege Doris reader. No gateway admin/provider/Doris key belongs in the app. These are platform services, not assumed containers on this PC.
- Approved business package, company identity contract, public signing keys and any private CAs. Platform owns interactive sign-in/logout, ingress, service provisioning and credentials.

Provision these services before deploying. The ignored workstation Compose/helpers are not a platform deployment.

## Configuration

Use one environment configuration: ignored `.env` for development; platform configuration/secrets for UAT/production. Process values take precedence. UAT/production never read the local `.env`. Endpoint, credential, key or model changes require a controlled restart and fresh qualification.

| Variables | Required contract |
| --- | --- |
| `REVENUE_ENVIRONMENT`, `REVENUE_ORIGIN` | `uat` or `production`; exact internal HTTPS origin. Production execution remains blocked. |
| `REVENUE_DATABASE_URL` | Dedicated `postgresql+psycopg` URL, `sslmode=verify-full`; set libpq's trusted root path when needed. |
| `REVENUE_CONTENT_PATH` | Read-only approved package directory; required for internal migration. |
| `REVENUE_IDENTITY_ISSUER`, `REVENUE_IDENTITY_AUDIENCE` | Actual HTTPS issuer and API audience. |
| `REVENUE_IDENTITY_JWKS_PATH`, `REVENUE_IDENTITY_HEADER` | Public JWKS file; header `authorization` (Bearer) or `x-auth-request-access-token`. RS256, unique key IDs, RSA ≥2048 bits. No private keys. |
| `REVENUE_ALLOWED_SUBJECTS` | Explicit comma-separated issuer subjects. Empty denies access. Unsigned identity/role headers are not accepted. |
| `REVENUE_ENABLE_CONVERSATION` | `1` for configured query services; availability still requires qualification and enabled query control. |
| `REVENUE_GATEWAY_URL`, `REVENUE_MODEL_ALIAS`, `REVENUE_MCP_SERVER_ID` | Trusted HTTPS gateway and actual approved alias/server registration. |
| `REVENUE_MODEL_KEY`, `REVENUE_MCP_KEY` | Distinct scoped secrets; approved model/discovery and query-tool access only. |
| `REVENUE_MODEL_MAX_INPUT_TOKENS`, `REVENUE_MODEL_MAX_INPUT_BYTES`, `REVENUE_MODEL_MAX_OUTPUT_TOKENS` | Explicit endpoint capacity, separately qualified request-byte envelope and output budget. No inferred context window. |

Optional: `REVENUE_MODEL_REASONING_EFFORT` if supported; `REVENUE_CA_BUNDLE` for gateway/OTLP private CA; `REVENUE_CONTENT_ADMINS` for publishers/tool control; `REVENUE_DIAGNOSTIC_USERS` for restricted evidence readers; `REVENUE_METRICS_KEY` for protected scraping; `REVENUE_OTLP_ENDPOINT` (HTTPS traces endpoint) and `REVENUE_OTLP_AUTH` for an existing telemetry destination. `REVENUE_SESSION_SECONDS` defaults to 3600; `REVENUE_TURN_TIMEOUT_SECONDS` defaults to 120 and cannot exceed it.

Development only: `REVENUE_ENVIRONMENT=development`, loopback origin, `REVENUE_DEV_IDENTITY=1`, an operator-generated `REVENUE_DEV_LOGIN_KEY` of at least 32 characters, and `REVENUE_DEV_SUBJECT`. Never expose development identity internally. Secrets are not supplied by the repository.

## Container setup and startup

The commands below run on the receiving **Linux host**, not this workstation. No `.local` files are required.

**Acquire the application image using one route:**

1. Supplied release bundle: from its directory run `sha256sum -c SHA256SUMS`, then `docker load --input revenue-agent-image.tar`. Set `REVENUE_IMAGE=revenue-agent:0.6.0-80b671d0877e`.
2. Platform registry: set `REVENUE_IMAGE` to its approved fully qualified digest reference, then run the following. The local release tag is not published on Docker Hub.

   ```bash
   : "${REVENUE_IMAGE:?Set the approved registry image digest}"
   docker image inspect "$REVENUE_IMAGE" >/dev/null 2>&1 || docker pull --platform linux/amd64 "$REVENUE_IMAGE"
   ```

3. Source build: run `docker build --platform linux/amd64 --pull -t revenue-agent:source .`, then set `REVENUE_IMAGE=revenue-agent:source`. Docker pulls the pinned base if missing. A rebuild is a new candidate; do not treat it as the frozen qualified artifact.

Platform imports/pushes the supplied image to its registry and records the returned digest. The release manifest distinguishes the OCI index, platform manifest and config digests; all referenced archive blobs were verified.

**Prepare configuration outside the checkout.** Set `REVENUE_DEPLOY_DIR` to an absolute operator-owned directory containing:

- `app.env`: actual Docker `KEY=value` entries, with no `export` or surrounding quotes; restrict the file to its operator. No example credentials or guessed endpoints.
- `content/`: reviewed `context.json`, `reference_cases.json` and `manifest.json`.
- `identity.jwks.json`: reviewed public signing keys.
- `certs/`: approved CA files if needed; create an empty directory when unused.

Set container paths in `app.env`: content `/run/revenue/content`, JWKS `/run/revenue/identity.jwks.json`, and certificates beneath `/run/revenue/certs`. Mounted files must be readable by UID/GID 10001. The gateway CA setting does not configure PostgreSQL's libpq trust; supply its certificate path separately in the database URL/configuration. Do not print resolved configuration or place secrets in command arguments.

**Migrate explicitly, then start one instance:**

```bash
set -euo pipefail
: "${REVENUE_IMAGE:?Acquire the application image first}"
: "${REVENUE_DEPLOY_DIR:?Set the absolute deployment configuration directory}"
test -f "$REVENUE_DEPLOY_DIR/app.env"
test -f "$REVENUE_DEPLOY_DIR/content/manifest.json"
test -f "$REVENUE_DEPLOY_DIR/identity.jwks.json"
test -d "$REVENUE_DEPLOY_DIR/certs"
docker network inspect revenue-app >/dev/null 2>&1 || docker network create revenue-app
common=(
  --network revenue-app --read-only --cap-drop ALL --security-opt no-new-privileges
  --memory 512m --cpus 1 --tmpfs /tmp:rw,nosuid,noexec,size=32m,mode=1777
  --env-file "$REVENUE_DEPLOY_DIR/app.env"
  --mount "type=bind,src=$REVENUE_DEPLOY_DIR/content,dst=/run/revenue/content,readonly"
  --mount "type=bind,src=$REVENUE_DEPLOY_DIR/identity.jwks.json,dst=/run/revenue/identity.jwks.json,readonly"
  --mount "type=bind,src=$REVENUE_DEPLOY_DIR/certs,dst=/run/revenue/certs,readonly"
)
docker run --rm "${common[@]}" "$REVENUE_IMAGE" python manage.py migrate
docker run --detach --name revenue-agent --restart unless-stopped --stop-timeout 45 \
  --publish 127.0.0.1:8080:8080 "${common[@]}" "$REVENUE_IMAGE"
```

Migration creates app schema 3/native tables; web startup never migrates. Use a fresh dedicated database for the first internal deployment. Do not start this source against schema 2.

The loopback publication requires an ingress/reverse proxy on the host. A containerized ingress must share the chosen network and route to `revenue-agent:8080`. Kubernetes uses the platform's normal manifests, one replica with `Recreate`, UID10001, read-only root, dropped capabilities, no service-account token, bounded temporary storage and at least 45s termination grace. No overlapping replicas are qualified. The 512MiB/1CPU bounds passed local tests; internal capacity is not established.

Check `/health/live` and `/health/ready` using the configured origin/Host. Allow at least 120 s for cold startup; a constrained import took about 91 s. Readiness 200 can mean **saved-work access only**. Verify query capability in admin and enable after acceptance. Failed qualification needs explicit recheck; blocked requests never execute automatically.

Executor qualification requires Doris reader properties `query_timeout=10`, `exec_mem_limit=268435456`, `max_user_connections=5`, `default_workload_group=revenue_agent`; that group's concurrency 2, queue 0 and memory 35%; approved schema visibility and clock agreement within 1 s. The database owner must approve these settings. Qualify any different contract before changing the checks. Gateway HTTPS does not prove encryption on its MCP/Doris legs.

## Business content and internal acceptance

The approved package has two parts:

| Part | Purpose |
| --- | --- |
| Structured JSON: `context` and `reference_cases` | Approved table/columns, metric and reporting rules, load evidence and independent reference calculations. |
| `supporting_text`, imported from Markdown/TXT or edited in Package JSON | Business knowledge such as terminology, revenue-category explanations and reporting guidance. The model receives activated text alongside the approved schema and definitions when answering. |

**Markdown/TXT is functional agent knowledge, not a visual theme.** Its text is stored in the versioned package and supplied as reference context. Markdown headings/lists remain text for the model; the app does not render or execute Markdown/HTML. Import does not modify table bindings, permissions, metric rules or reference cases; the document is reference material, not configuration.

Internal bootstrap packages use `environment: internal`, `synthetic: false`, an approved table binding, DECIMAL revenue/KES semantics and independent reference values. Their manifest checksums exactly `context.json` and `reference_cases.json`. Bind actual date/amount/watermark columns; live MCP `DESCRIBE` must match the approved projection. The fictional Kenya fixture is not an internal schema or definition source.

The core prompt reads `catalog.database.table`, physical columns and semantic bindings from each run's accepted package. Different table/column names do not require a prompt edit; a real renamed-table/column integration passed. Daily-chart aliases `revenue_date`/`net_revenue` are output names. Types, date encoding, grain and metric semantics still require qualification; column count alone is insufficient. Rebinding is a reviewed deployment, not an unrestricted admin edit.

**Admin workflow:** open `/admin` → “Replace supporting text from Markdown/TXT” → review Package JSON → save a version → activate it. Import replaces only `supporting_text` in the unsaved editor draft; other JSON fields stay unchanged. Saving does not change active content. Activation applies to new requests; existing runs retain their accepted version and saved answers are not rewritten. Select an earlier version and activate it to roll back.

Only UTF-8 `.md`/`.txt` are accepted, with an optional UTF-8 BOM; no DOCX. Limits: **32,000 file bytes, 12,000 Unicode characters and 32,000 bytes for the complete validated package**. Blank files, malformed UTF-8, binary controls, oversized content and invalid editor JSON are rejected without truncating content or replacing the draft. PostgreSQL stores the versioned text, not the original file. No additional dependency, service or schema migration is required.

Admin uses the same sign-in plus `REVENUE_CONTENT_ADMINS` authorization, not a second key. Core system-prompt logic is code-controlled; the app loads no separate Agno skill bundle and has no skill-file editor. Changes to those surfaces require code review, tests and a release. Secrets and endpoints remain deployment-managed.

Snapshot mode requires approved completeness dates, watermark and expected rows/day. Observed mode permits explicitly dated, clearly qualified observations without claiming complete totals. Complete-day defaults require trusted load evidence. Never copy the fixture's watermark or 12-rows/day assumption internally.

**Context capacity and warnings — required UAT check:** request bytes are enforced before inference; token capacity is metadata, not an exact provider tokenizer. Qualify each endpoint with instructions, tools/schema, history, largest supported result context, output/reasoning allowance and long-chat follow-ups. Test the smallest approved window and over-limit failure path. An alias change does not establish 16K/262K/1M compatibility. Oversize input fails safely; its current user-facing explanation is generic.

Before production approval, verify company sign-in/refresh/logout and cross-user denial; actual model tool calling and limits; approved MCP permissions/timeout/replay behavior; independently expected totals, MoM, grouped revenue, 30-day charts, clarification and follow-ups; freshness; TLS/routing/residency; platform load/security, audit retention, alerts, restore and ownership. Local synthetic success is not internal acceptance. The deferred OS image scan still requires an explicit disposition.

## Operation and recovery

- Overall deadline: 120 s including queue wait; accepted clarification starts a fresh 120 s. Model requests: 60 s; Doris/MCP/client: 10/12/40 s. At most three distinct financial reads; eight total tool calls include validation, clarification and reply. One native attempt, concurrency 2, queue depth 8. Limit changes require measurement and qualification.
- App SQL replay is disabled. Only safe model/discovery transport/502/503/504 failures permit one bounded retry; no auth/config/429 retry or automatic secondary-model failover. An uncertain query blocks its chat until recorded reconciliation; elapsed time alone does not unlock it. Other chats remain usable.
- Stop and connection loss do not prove database cancellation. Saved results survive narration failure/restart. Charts use complete saved results, one measure/unit at a time and no extra SQL. Table pages default to 10 with 10/30/100 choices.
- Admin content publication cannot widen the seeded data contract. Query disable is immediate/audited; enable requalifies and detects concurrent changes. Neither cancels running SQL.
- General telemetry contains metadata, not raw prompts, SQL or financial results. Existing OTLP/Prometheus/Grafana are optional; no monitoring service is bundled. Export failure is bounded/fail-open and counted; mandatory database audit remains durable. Content-admin status alone cannot read other users' evidence.

Operator commands run from the same image/configuration as the app:

| Command | Purpose |
| --- | --- |
| `python manage.py disable-queries` | Stop new dispatch; retain history/results. |
| `python manage.py content-list` | List available versions. |
| `python manage.py content-import PACKAGE_PATH` | Validate/import inactive content. |
| `python manage.py content-export --output OUTPUT_PATH` | Export protected content to an operator-controlled file. |
| `python manage.py content-activate VERSION --expected-active CURRENT_VERSION` | Activate or roll back with conflict protection. |
| `python manage.py diagnostic-grant RUN_UUID --subject SUBJECT --minutes 5 --reason REASON` | Audit and grant one-run evidence access to an already allowlisted diagnostic reader, at most 30 min. |
| `python manage.py diagnostic-revoke RUN_UUID --subject SUBJECT --reason REASON` | Revoke that access. |

Identifiers/paths above are operator arguments, not supplied credentials. Diagnostic reads use authenticated `/api/diagnostics/runs/RUN_UUID`; `/metrics` uses its separate bearer key. Protect evidence access and backups; define retention/tamper protection with the audit owner.

Before upgrading, retain the previous registry digest/config/content and a verified PostgreSQL backup. Drain one instance (`docker stop --time 45 revenue-agent` for standalone Docker). Failed first deployment: stop the candidate, preserve evidence and restore predeployment state if needed; no prior internal app is assumed. Later rollback requires compatible old code/schema or restoration of its matching backup into a separate target. Content rollback is not code/schema rollback. One replica provides recovery, not uninterrupted availability.

## Known findings and version boundaries

These findings remain part of the handoff; successful HTTP/discovery alone is never query qualification.

| Component | Finding and disposition |
| --- | --- |
| **Doris MCP 0.6.1** — unmodified commit `81305ffbf97482e29abf70dc0ba9be928ed39df5` | Hardcoded two retries/three possible executions after connection loss. A real kill observed `retry_count=1` (~8.422s); ordinary 2 s DB timeout returned retry_count0 (~2.594s). App attempt 1, read-only access, expiry/resource limits and uncertainty blocking cannot suppress server replay. **Production gate.** |
| MCP 0.6.1 result contract | `exec_query` uses `sql`, `max_rows`, `timeout` in seconds. Omit legacy catalog/database arguments that synthesize `USE` batches; use validated fully qualified SQL. No reliable truncation flag: bounded extra-row detection is required. Preserve Decimal strings and NULL; HTTP200 may contain a tool failure. `/health` is liveness only. |
| MCP 0.6.1 masking | Phone/mobile-sensitive numeric aliases can corrupt financial values. Typed fixed transport aliases are rebound after validation; text masking stays enabled. No MCP patch. Internal schema/PII policy needs qualification. |
| MCP 0.6.1 auth/dependencies | Missing/invalid/public-default tokens were denied; configured token worked; token administration remained disabled. Stateful SDK sessions expire after 30 min; do not assume indefinite stream continuity. The initial 154-package environment had 28 advisory entries. The isolated active 76-distribution runtime had zero known Python advisories, with 37 server files unchanged. This is not an OS scan or a guarantee for another build. |
| **Doris MCP 1.0.0** — commit `953c3b6c5bbabb297f3ca625a42912c93dc06471` | Discovery passed; execution rejected official `doris version doris-4.1.5-release-917b20be838` as `CHILD_CAPABILITY_UNAVAILABLE / DORIS_VERSION_UNKNOWN`. Release and reviewed upstream `37f26e542ea476b6da81ae66e48d41dd2284d8f4` rejected `-release-`. Wrong database selection is not the cause; renaming DB/image/container cannot change read-only build metadata. No qualified upstream fix/patch/spoof adopted. Another build still needs real execution qualification. |
| MCP 1.0.0 contract/TLS | Hierarchical tools differ from 0.6.1; flat formal query tool is `doris_query_execute_query`, with catalog/database/parameters, `timeout_ms` and structured status/warnings/truncation. Formal Decimal values are strings; the legacy float helper is not a proven formal-route defect. Reviewed pool/probe code lacked supported DB TLS wiring; client timeout/connection close did not prove cancellation or verified status/result recovery. Newer does not establish replay/TLS fixes. Keep its SDK/dependencies/diagnostics separate. |
| LiteLLM | Windows 1.112.1 failed Prisma import; Windows 1.108.23 failed database-backed work. Official Linux nonroot 1.108.23 LTS passed scoped model/MCP controls without a patch/extra gateway. A route is not a free model; free-tier RPM429 is not automatically retried. |
| Doris 4.1.5 | Full FE+BE image passed reads, permission denials, persistence and query deadlines. An MCP-only image is not a database. Constrained startup needed bounded JVM/thread pools; smaller images remain unqualified. No external VeloDB integration was established. |
| Agno 3.2.1 | Native queue/history are used, with four recent runs/four historical tool calls. Summaries and LLM result compression stay off: summaries add inference and may lose detail; enabling summaries does not replace history automatically. Checkpoints/stream resume do not establish external SQL execution certainty. Native API upgrades require requalification. |
| App/telemetry fixes | SDK trace flags `03` rejected by ledger: fixed/tested. Unsolicited prior-year period from comparison wording: fixed/exact scope reverified. Stale admin “Checking”: fixed. Narration feedback shortened after measured failures, retaining saved-cell grounding. |
| Packaging/availability | A local containerd image ID may identify the OCI index rather than config. Archive descriptors/blobs and all 22 runtime files were verified. Readiness can preserve saved work during inference/MCP outage; it is not proof of query access. Cold startup, schema migration and content rollback are distinct from HTTP/request deadlines and binary rollback. |

To check an internal Doris build, its SQL operator can run `SELECT @@version_comment AS doris_build, DATABASE() AS selected_database;` and `SHOW DATABASES;`. Share only the full build string and approved database name, never host credentials. Changing database selection does not repair the1.0.0 parser.

Qualified development pins: Python 3.12 base (digest in Dockerfile), Agno 3.2.1, PostgreSQL 16.15, LiteLLM 1.108.23 LTS, Doris 4.1.5 and unchanged MCP 0.6.1. MCP source remains untouched. Production service owners must qualify their actual releases/configuration; these are not blanket endorsements of older versions.

## Verification and repository boundary

Source layout: `rev/` contains the application, `static/` its UI, `content/` the synthetic seed, `tests/` the test suite, and `scripts/` development utilities. `manage.py` is the operator entry point. Private workstation provisioning, notes, generated data and evidence stay under ignored `.local/`.

The published image predates this repository reorganization. Source builds use `rev.revenue_app:configured_app`; `python manage.py ...` commands are unchanged. The reorganized source passed the suites below, plus 22 actual-service clarification/content-publication checks.

The final baseline passed **85 Python tests without skips, five JavaScript import tests and 25 Linux-image checks**. Image checks cover a real model→gateway→MCP→Doris 30-day report, independent Decimal values, migration, image restrictions, SIGTERM/restart without redispatch and PostgreSQL dump/restore. Browser checks cover Markdown/TXT import, exact persistence, activation/rollback and invalid-file draft preservation. Retained baseline evidence covers renamed-table binding, MoM/clarification/publication, chart/layout/exports, outages, active-query shutdown and control races. These are local synthetic checks, not internal acceptance. All 63 image distributions matched constraints with zero known Python advisories at qualification. The OS scan remains deferred after Docker Scout required sign-in.

For source checks use Python 3.12 and a virtual environment; install `python -m pip install -r requirements-dev.txt`. Configure a **dedicated development PostgreSQL database** with `REVENUE_DATABASE_URL`; tests create/drop isolated schemas and require schema-creation permission. Run:

```bash
python -m unittest discover -s tests -t . -v
ruff check .
node --check static/app.js
node --check static/admin.js
node --test tests/test_supporting_import.cjs
```

Node is needed only for development checks. A skipped PostgreSQL test is not a passed integration. `python -m scripts.qualify_model` is a development provider probe, not a complete system or internal acceptance test. `python -m scripts.generate_telecom_fixture` writes reproducible synthetic data under `.local/fixtures/`; neither utility enters the app image.

README is the only versioned documentation. Commit source, pins, synthetic content, utilities and tests. Keep private configuration, notes, generated data, evidence, backups, environments and release archives ignored. Review explicit paths before staging.

Official references: [MCP 0.6.1](https://github.com/apache/doris-mcp-server/tree/0.6.1), [MCP 1.0.0](https://github.com/apache/doris-mcp-server/releases/tag/1.0.0), [Agno 3.2.1 source](https://github.com/agno-agi/agno/tree/v3.2.1), [session summaries](https://docs.agno.com/sessions/session-summaries), [LiteLLM deployment](https://docs.litellm.ai/docs/proxy/deploy), [Docker image loading](https://docs.docker.com/reference/cli/docker/image/load/) and [container security options](https://docs.docker.com/engine/containers/run/). Recorded behavior is qualified against pinned artifacts; moving documentation is not a substitute for integration testing.
