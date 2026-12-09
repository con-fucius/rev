# Revenue agent

An internal revenue assistant with private chats, generated and validated Doris queries, grounded answers, tables and saved-data charts. PostgreSQL retains exact results, content versions and audit evidence.

`Browser → app/Agno → LiteLLM → model or Doris MCP → Doris`

Model calls can instead go directly to a separate MLOps LiteLLM endpoint; MCP calls still use the scoped MCP gateway.

One app image serves UI/API and execution. No direct Doris connection, separate frontend, broker, vector database or bundled monitoring stack.

## Release status

**0.9.0 local qualification release. Production query execution is blocked.** MCP 0.6.1 can replay SQL after connection loss; the app cannot disable that behavior. Do not label production as UAT to bypass the gate. Actual internal identity, model/MCP, approved data, TLS and operational acceptance remain required.

Prepared qualification release: `revenue-agent:0.9.0-58b195b8dc17`, image `sha256:58b195b8dc177b03867e2e38b6d1be9c97fcda1fa4785bb0e199370409a03ae0`. It is not in a container registry or promoted to production; earlier artifacts remain unchanged.

## Start with existing model and MCP services

On Windows, use Docker Desktop and PowerShell. Docker Desktop defaults to Linux containers. On Linux, use Docker Engine with Compose 2.30+. Images target Linux amd64; host Python, Node and Kubernetes are not needed.

This starts the app, MCP gateway and PostgreSQL. Your existing model, MCP and Doris stay where they are.

1. From the cloned repository directory, copy `.env.services.example` to `.env`. Replace its **five example values**: `REVENUE_MODEL_URL`, `REVENUE_MODEL_ALIAS`, `REVENUE_MODEL_KEY`, `REVENUE_MCP_URL` and `REVENUE_TABLE`. Use MLOps' exact model alias.
2. Windows PowerShell: `powershell -File deploy/local/start.ps1 -ExistingServices`. Linux: `bash deploy/local/start.sh --existing-services`.
3. Open `http://127.0.0.1:8080`; sign in with `.local/services/app/login-key.txt`. Admin uses the same sign-in.

`REVENUE_TABLE` accepts a bare table name using MCP's configured database, `database.table` or `catalog.database.table`. It reads the real schema and initializes the agreed revenue rules in PostgreSQL automatically. **No JSON authoring, checksum creation, manual gateway registration or separate PostgreSQL setup.** Existing chats and activated content survive repeat startup.

HTTP transport is the default. Leave `REVENUE_MCP_TOKEN` unset unless the existing MCP requires it; a supplied token is used as bearer authentication and is never retried anonymously. Legacy transport/auth overrides remain supported. Development accepts the endpoint's HTTP or HTTPS scheme; this does not add encryption to HTTP. Public company CA certificates, when needed, go in `.local/trust/*.pem`.

Model effort is omitted unless explicitly set. Request/output budgets default to **64,000 request bytes and 4,096 output tokens**; blank optional overrides use those defaults. These are app limits, not claims about the model's context capacity. `REVENUE_MODEL_MAX_INPUT_TOKENS` can stay unset; actual endpoint capacity and tool behavior still need qualification before promotion.

The supplied column names `id_date` (or `revenue_date`), `net_revenue` and `inserted_at` work without mapping files. An INT reporting date uses the confirmed YYYYMMDD encoding; DATE remains supported. Different column names can use optional `REVENUE_DATE_COLUMN`, `REVENUE_AMOUNT_COLUMN`, `REVENUE_WATERMARK_COLUMN` and `REVENUE_DATE_ENCODING` overrides. Schema and financial validation remain enforced. Bootstrap never imports fictional categories, fixture dates or completeness claims: until load evidence exists, explicitly dated results are labelled completeness-unverified observations.

Use the same startup command to restart. Keep `.local/services` and its PostgreSQL volume together. The launcher pulls missing images; to prepare the dependency versions manually:

```powershell
docker pull postgres:16.15-alpine3.23
docker pull ghcr.io/berriai/litellm-non_root:v1.108.23-lts
```

Optional operator inspection checks the configured table's schema and comments. PowerShell: set `$env:REVENUE_LOCAL_STATE = '../../.local/services'`, then run `docker compose --env-file .env -f deploy/local/compose.yaml -f deploy/local/services.yaml run --rm --no-deps metadata-check`. Linux: prefix the Docker command with `LOCAL_UID=$(id -u) LOCAL_GID=$(id -g) REVENUE_LOCAL_STATE=../../.local/services`. Protected evidence stays under `.local/services/setup`; its credential is never given to chat. EXPLAIN remains outside the app.

## Browser test without Docker

Single-user test; the production app is unchanged. Install **Python 3.12**. Copy `.env.services.example` to `.env` and replace the five examples with your model URL/alias/key, MCP URL and table. Add `REVENUE_MCP_TOKEN` only if required.

From the extracted test package or repository directory, run in Windows PowerShell:

```powershell
py -3.12 -m venv .local/browser-test-runtime
.local/browser-test-runtime/Scripts/python.exe -m pip install -r scripts/browser_test.requirements.txt
.local/browser-test-runtime/Scripts/python.exe -m scripts.browser_test
```

Open the printed URL, normally `http://127.0.0.1:8081`. Ask a question with explicit reporting dates. Inspect the answer, paginated table and expandable SQL. `REVENUE_LOCAL_PORT` changes the port; optional `REVENUE_CA_BUNDLE` supplies a trusted PEM CA. Stop with **Ctrl+C**.

No Docker, PostgreSQL, SQLite, local gateway or model download. Up to eight turns remain in memory; stopping clears them. This direct HTTP test uses the MCP 0.6.1 `exec_query` contract, a two-minute turn cap and at most three distinct reads. If execution is uncertain, further questions are blocked: confirm the query has ended before repeating it. It does not qualify company sign-in, gateway policy or production recovery.

Local checks verified real 30-day values, grouped monthly arithmetic, clarification and browser pagination/SQL display against synthetic Doris data. Gemini also returned HTTP503 high-demand errors. Remaining live failure/recovery checks were not completed; company Qwen/MCP qualification is still required.

## Local demo with synthetic data

The demo also runs Doris and MCP containers. Allow about 20 GB free disk and 6 GiB Docker memory for the full stack; no model weights are downloaded.

1. Clone this repository and open its directory.
2. Copy `.env.example` to `.env`; set your Gemini API key. The default model/limits match the qualified development route. Use a free-tier project for synthetic tests.
3. Windows: `powershell -File deploy/local/start.ps1`. Linux: `bash deploy/local/start.sh`.

Open `http://127.0.0.1:8080`. Paste the generated development key from `.local/demo/app/login-key.txt`. Admin uses the same sign-in. Change `REVENUE_LOCAL_PORT` in `.env` if that port is occupied.

The launcher builds app/MCP images before stopping existing processes, pulls missing service images, prepares fictional data and scoped credentials, initializes storage and starts the five components. First startup can take several minutes. Restart with the same command. Stop with `docker compose -f deploy/local/compose.yaml stop`. Keep `.local/demo` and Docker volumes to retain credentials/chats; do not use `down -v` for an ordinary stop. Local setup uses its own services and development sign-in.

Only edit `.env`. Generated per-service files under `.local/demo` are private state, not additional configuration to maintain. Restarts reload app/gateway/MCP configuration and briefly interrupt active work; databases and saved work remain. Optional public telemetry CA certificates go under `.local/trust/*.pem`; never put private keys there.

## Server and Kubernetes prerequisites

Use existing PostgreSQL, LiteLLM and Doris MCP/Doris services; these deployments start only the app. Supply their approved endpoints/keys/model limits, approved revenue content and company sign-in/trust settings. Doris credentials stay with MCP. No host Python/Node or model weights are required.

The full table name identifies the data location. The content package identifies the date, amount and load-time columns. For an internal table with the same six columns and meanings, reuse the demo mappings, set its actual catalog/database/table and confirm the financial/load definitions. No code change is needed.

## Configuration

Use one environment configuration: ignored `.env` for development; platform configuration/secrets for UAT/production. Process values take precedence. UAT/production never read the local `.env`. Endpoint, credential, key or model changes require a controlled restart and fresh qualification.

| Variables | Required contract |
| --- | --- |
| `REVENUE_ENVIRONMENT`, `REVENUE_ORIGIN` | `uat` or `production`; exact internal HTTPS origin. |
| `REVENUE_DATABASE_URL` | Dedicated `postgresql+psycopg` URL, `sslmode=verify-full`; set libpq's trusted root path when needed. |
| `REVENUE_CONTENT_PATH` | Read-only approved package directory; required for internal migration. |
| `REVENUE_IDENTITY_ISSUER`, `REVENUE_IDENTITY_AUDIENCE` | Actual HTTPS issuer and API audience. |
| `REVENUE_IDENTITY_JWKS_PATH`, `REVENUE_IDENTITY_HEADER` | Public JWKS file; header `authorization` (Bearer) or `x-auth-request-access-token`. RS256, unique key IDs, RSA ≥2048 bits. No private keys. |
| `REVENUE_ALLOWED_SUBJECTS` | Explicit comma-separated issuer subjects. Empty denies access. Unsigned identity/role headers are not accepted. |
| `REVENUE_ENABLE_CONVERSATION` | `1` for configured query services; availability still requires qualification and enabled query control. |
| `REVENUE_GATEWAY_URL`, `REVENUE_MODEL_ALIAS`, `REVENUE_MCP_SERVER_ID` | Trusted HTTPS MCP gateway and actual approved alias/server registration. |
| `REVENUE_MODEL_URL` | Optional separate HTTPS model API root or `/v1` base. Empty uses the gateway for both routes. |
| `REVENUE_MODEL_KEY`, `REVENUE_MCP_KEY` | Distinct scoped secrets; approved model/discovery and query-tool access only. |
| `REVENUE_MODEL_MAX_INPUT_TOKENS`, `REVENUE_MODEL_MAX_INPUT_BYTES`, `REVENUE_MODEL_MAX_OUTPUT_TOKENS` | Optional token-capacity metadata and app budget overrides. Defaults: unknown capacity, 64,000 request bytes, 4,096 output tokens. No inferred model context window. |

`deploy/app.env.example` lists every required and optional app variable. Optional settings cover reasoning effort, CA trust, explicit internal hostnames for probes/scrapes, admin/diagnostic readers, metrics and an existing HTTPS OTLP destination. No wildcard hostnames. Sessions default to 3600 s; turns default to 120 s and cannot exceed 120 s.

Development only: `REVENUE_ENVIRONMENT=development`, loopback origin, `REVENUE_DEV_IDENTITY=1`, an operator-generated `REVENUE_DEV_LOGIN_KEY` of at least 32 characters, and `REVENUE_DEV_SUBJECT`. Never expose development identity internally. Secrets are not supplied by the repository.

## Deploy with existing services

Build this checkout (`docker build --platform linux/amd64 -t revenue-agent:source .`), import a supplied image archive, or pull the approved registry digest. Git contains source, not image archives or secrets. Each new build requires qualification before promotion.

A supplied release bundle contains the app image TAR, matching source ZIP, README, release manifest and `SHA256SUMS`. Verify with `sha256sum -c SHA256SUMS` on Linux, or compare PowerShell `Get-FileHash -Algorithm SHA256 <file>` with `SHA256SUMS`. Load the app with `docker load -i revenue-agent-image.tar`; use the source ZIP's matching deployment files and the manifest's image tag. PostgreSQL/gateway images are separate and pulled by the local launcher when missing.

Create one operator-owned directory outside Git:

- `app.env`: copy `deploy/app.env.example`, fill required values and any optional settings. Use Docker `KEY=value`, no `export` or surrounding quotes; restrict file access.
- `content/`: approved `context.json`, `reference_cases.json` and `manifest.json`.
- `trust/`: public `identity.jwks.json` and any CA certificates. Keep an empty directory if unused. Files must be readable by container UID10001.

Set `REVENUE_CONTENT_PATH=/run/revenue/content`, identity JWKS `/run/revenue/trust/identity.jwks.json`, and any gateway/OTLP CA path under `/run/revenue/trust`. PostgreSQL's `sslmode=verify-full` uses libpq's own CA setting in the database connection configuration.

Set `REVENUE_IMAGE` to the actual image reference and `REVENUE_DEPLOY_DIR` to that absolute directory. Then choose one deployment:

| Target | Start command | Access |
| --- | --- | --- |
| Linux Docker server | `docker compose -f deploy/server.yaml up -d --wait --force-recreate` | App binds `127.0.0.1:8080`; connect the host's authenticated HTTPS reverse proxy. |
| Kubernetes | Set `REVENUE_KUBE_CONTEXT` and optionally `REVENUE_NAMESPACE` (default `rev`), then `bash deploy/kubernetes/apply.sh` | Connect the company's authenticated HTTPS ingress to Service `rev:80`. |

The Kubernetes wrapper applies and validates configuration, runs a bounded migration Job and starts one app replica. Updates stop the previous owned replica first; overlapping app replicas are unsupported. The Deployment uses `Recreate`, UID 10001, read-only root, dropped capabilities, no service-account token, bounded resources, health probes and 45 s shutdown grace. Platform supplies internal ingress/SSO.

Before updating either target, preserve the previous image/config/content and a verified PostgreSQL backup. Stop the standalone app before changing image/config: `docker compose -f deploy/server.yaml stop app`. A failed Kubernetes migration leaves the app stopped; restore the previous reviewed configuration/image and a compatible database before restarting. Do not delete persistent volumes or silently retry uncertain financial execution.

Use a fresh dedicated PostgreSQL database for the first internal deployment. Explicit migration prepares schema 3/native tables; app startup does not migrate. Allow up to 240 s for cold startup/migration. Readiness 200 can mean saved-work access only. Verify query qualification in admin and enable queries after acceptance.

Executor qualification requires Doris reader properties `query_timeout=10`, `exec_mem_limit=268435456`, `max_user_connections=5`, `default_workload_group=revenue_agent`; that group's concurrency 2, queue 0 and memory 35%; approved schema visibility and clock agreement within 1 s. The database owner must approve these settings. Qualify any different contract before changing the checks. Gateway HTTPS does not prove encryption on its MCP/Doris legs.

## Business content and internal acceptance

The approved package has two parts:

| Part | Purpose |
| --- | --- |
| Structured JSON: `context` and `reference_cases` | Approved table/columns, metric and reporting rules, load evidence and independent reference calculations. |
| `supporting_text`, imported from Markdown/TXT or edited in Package JSON | Business knowledge such as terminology, revenue-category explanations and reporting guidance. The model receives activated text alongside the approved schema and definitions when answering. |

Markdown/TXT becomes versioned business knowledge supplied to the model. Headings/lists remain text; the app does not render or execute Markdown/HTML. Import cannot change table bindings, permissions, arithmetic or reference cases.

Internal bootstrap packages use `environment: internal`, `synthetic: false`, an approved table binding, DECIMAL revenue/KES semantics and independent reference values. The manifest records checksums for exactly `context.json` and `reference_cases.json`. Bind actual date/amount/watermark columns; live MCP `DESCRIBE` must match the approved projection.

The core prompt reads `catalog.database.table`, physical columns and semantic bindings from each run's accepted package. Different table/column names do not require a prompt edit; a real renamed-table/column integration passed. Daily-chart aliases `revenue_date`/`net_revenue` are output names. Types, date encoding, grain and metric semantics still require qualification; column count alone is insufficient. Rebinding is a reviewed deployment, not an unrestricted admin edit.

`context.date_encoding` defaults to `date` for a Doris DATE column. Set `yyyymmdd` for an INT column such as `20261028`; the binding names remain configurable. The app applies integer range predicates to the physical column, then exposes a SQL DATE to generated queries. Invalid encoded dates within the requested range fail verification. NULL/unassignable dates do not establish a reporting day; completeness still requires approved load evidence. No business dates or internal table names are compiled into the prompt.

**Admin workflow:** open `/admin` → “Replace supporting text from Markdown/TXT” → review Package JSON → save a version → activate it. Import replaces only `supporting_text` in the unsaved editor draft; other JSON fields stay unchanged. Saving does not change active content. Activation applies to new requests; existing runs retain their accepted version and saved answers are not rewritten. Select an earlier version and activate it to roll back.

Only UTF-8 `.md`/`.txt` are accepted, with an optional UTF-8 BOM; no DOCX. Limits: **32,000 file bytes, 12,000 Unicode characters and 32,000 bytes for the complete validated package**. Blank files, malformed UTF-8, binary controls, oversized content and invalid editor JSON are rejected without truncating content or replacing the draft. PostgreSQL stores versioned text, not the original file.

Admin uses the same sign-in plus `REVENUE_CONTENT_ADMINS` authorization, not a second key. Core system-prompt logic is code-controlled; the app loads no separate Agno skill bundle and has no skill-file editor. Changes to those surfaces require code review, tests and a release. Secrets and endpoints remain deployment-managed.

Snapshot mode requires approved completeness dates, watermark and expected rows/day. Observed mode permits explicitly dated, clearly qualified observations without claiming complete totals. Complete-day defaults require trusted load evidence. Never copy the fixture's watermark or 12-rows/day assumption internally.

Charts can show saved observed values, with a completeness warning. This does not establish complete reporting days or remove the warning from the answer.

**Context capacity and warnings — required UAT check:** request bytes are enforced before inference; local token capacity may be unknown (`0`), not inferred from the app defaults. Configured token capacity is metadata, not an exact provider tokenizer. Qualify each endpoint with instructions, tools/schema, history, largest supported result context, output/reasoning allowance and long-chat follow-ups. Test the smallest approved window and over-limit failure path. An alias change does not establish 16K/262K/1M compatibility. Oversize input fails safely; its current user-facing explanation is generic.

Before production approval, verify company sign-in/refresh/logout and cross-user denial; actual model tool calling and limits; approved MCP permissions/timeout/replay behavior; independently expected totals, MoM, grouped revenue, 30-day charts, clarification and follow-ups; freshness; TLS/routing/residency; platform load/security, audit retention, alerts, restore and ownership. Local synthetic success is not internal acceptance. The deferred OS image scan still requires an explicit disposition.

## Visibility

Open `/admin` → Service diagnostics. It shows identity, PostgreSQL, model/MCP discovery, the Doris permission/schema/deadline contract, trace delivery, the latest 20 run summaries and 30 useful stage timings. Successful polling does not displace query timings. Status is the last observed check; discovery is not inference. Recent timings reset on restart; run/audit evidence remains durable.

Set `REVENUE_OTLP_ENDPOINT`, optional `REVENUE_OTLP_AUTH` and CA trust to send app spans to existing monitoring. Run IDs and trace IDs join queue, model, query and recovery stages. The local launcher also configures native gateway tracing when this endpoint is set.

For an existing **LiteLLM 1.108.23** gateway, place `deploy/observability/gateway_telemetry.py` beside its config and include `gateway_telemetry.callback` in `litellm_settings.callbacks`. Set `OTEL_EXPORTER=otlp_http`, `OTEL_ENDPOINT` to the complete HTTPS `/v1/traces` URL, `OTEL_EXPORTER_OTLP_CERTIFICATE` to its trusted public CA bundle, and optional `REVENUE_OTLP_AUTH`. Keep `turn_off_message_logging: true`, disable spend/error payload logs and do not also enable the unfiltered `otel` callback. This small adapter retains native tracing and strips free-form attributes, events and exception text before export. It is pinned to that gateway release; qualify other releases separately.

Merge `deploy/observability/prometheus.yaml` into existing Prometheus, changing targets and private credential/CA mounts for that environment. It scrapes app, native gateway, Doris FE and BE; restrict native Doris metrics to the monitoring network. Gateway configuration needs `callbacks: [prometheus, gateway_telemetry.callback]` and `require_auth_for_metrics_endpoint: true` under `litellm_settings` when tracing is enabled. Use separate app/gateway metrics credentials; the gateway credential needs only `/metrics`. Local key files and public CA are generated under `.local/demo/setup/` for an operator to mount privately.

Monitor scrape failures, failed query/model stages, 5xx responses, trace failures/drops and sustained gateway created-versus-exported/failed span gaps after its queue drains. The gateway's queue is bounded at 256 spans; export timeout is 2 s. Alert thresholds and destinations belong to the platform's existing monitoring. No collector, Prometheus or Grafana server is bundled.

Compose rotates container stdout/stderr logs at 10 MB per file, keeping three files per container. This takes effect when containers are recreated, without rebuilding images. These are local diagnostic logs, not durable audit storage; protect their access. Platform may replace this logging policy with its central collector. Kubernetes log rotation and collection are configured by platform on the nodes.

Gateway MCP spans cover the call boundary. Unchanged MCP 0.6.1 does not provide a verified Doris execution-ID/cancellation/replay trace; native Doris metrics are aggregate. Investigate selected runs through scoped diagnostic evidence and protected database audit/profile access. Do not ship raw service logs into general telemetry or infer cancellation from a completed trace.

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

For a failed first deployment, stop the candidate and preserve evidence before restoring predeployment state. Later rollback requires compatible old code/schema or restoration of its matching backup into a separate target. Content rollback is not code/schema rollback. One replica provides recovery, not uninterrupted availability.

## Known findings and version boundaries

These findings remain part of the handoff; successful HTTP/discovery alone is never query qualification.

| Component | Finding and disposition |
| --- | --- |
| **Doris MCP 0.6.1** — unmodified commit `81305ffbf97482e29abf70dc0ba9be928ed39df5` | Hardcoded two retries/three possible executions after connection loss. A real kill observed `retry_count=1` (~8.422s); ordinary 2 s DB timeout returned retry_count0 (~2.594s). App attempt 1, read-only access, expiry/resource limits and uncertainty blocking cannot suppress server replay. **Production gate.** |
| MCP 0.6.1 result contract | `exec_query` uses `sql`, `max_rows`, `timeout` in seconds. Omit legacy catalog/database arguments that synthesize `USE` batches; use validated fully qualified SQL. No reliable truncation flag: bounded extra-row detection is required. Preserve Decimal strings and NULL; HTTP200 may contain a tool failure. `/health` is liveness only. Its keyword scan rejected `exec_mem_limit` in a query hint as blocked `EXEC`; the standalone test uses only the verified `query_timeout` hint. |
| MCP 0.6.1 masking | Phone/mobile-sensitive numeric aliases can corrupt financial values. Typed fixed transport aliases are rebound after validation; text masking stays enabled. No MCP patch. Internal schema/PII policy needs qualification. |
| MCP 0.6.1 auth/dependencies | Missing/invalid/public-default tokens were denied; configured token worked; token administration remained disabled. Stateful SDK sessions expire after 30 min; do not assume indefinite stream continuity. The initial 154-package environment had 28 advisory entries. The isolated active 76-distribution runtime had zero known Python advisories, with 37 server files unchanged. This is not an OS scan or a guarantee for another build. |
| MCP 0.6.1 optional metadata | The three operator schema/comment tools passed isolated-table evaluation. Comments can hide upstream errors behind empty responses; empty text alone does not prove success. EXPLAIN was evaluated but excluded: it needs writable temporary storage and a response limit above its default 4 KiB for ordinary plans. No MCP source changes or wider grants were used. |
| **Doris MCP 1.0.0** — commit `953c3b6c5bbabb297f3ca625a42912c93dc06471` | Discovery passed; execution rejected official `doris version doris-4.1.5-release-917b20be838` as `CHILD_CAPABILITY_UNAVAILABLE / DORIS_VERSION_UNKNOWN`. Release and reviewed upstream `37f26e542ea476b6da81ae66e48d41dd2284d8f4` rejected `-release-`. Wrong database selection is not the cause; renaming DB/image/container cannot change read-only build metadata. No qualified upstream fix/patch/spoof adopted. Another build still needs real execution qualification. |
| MCP 1.0.0 contract/TLS | Hierarchical tools differ from 0.6.1; flat formal query tool is `doris_query_execute_query`, with catalog/database/parameters, `timeout_ms` and structured status/warnings/truncation. Formal Decimal values are strings; the legacy float helper is not a proven formal-route defect. Reviewed pool/probe code lacked supported DB TLS wiring; client timeout/connection close did not prove cancellation or verified status/result recovery. Newer does not establish replay/TLS fixes. Keep its SDK/dependencies/diagnostics separate. |
| LiteLLM | Windows 1.112.1 failed Prisma import; Windows 1.108.23 failed database-backed work. Official Linux nonroot 1.108.23 LTS passed scoped model/MCP controls without a patch/extra gateway. A route is not a free model; free-tier RPM429 is not automatically retried. |
| LiteLLM 1.108.23 tracing | Native `turn_off_message_logging` still exported SQL under `metadata.mcp_tool_call_metadata`. The supplied metadata-only exporter removed it in real joined traces and error-canary tests. Native OTLP header parsing does not percent-decode Bearer spaces; the adapter supplies structured headers. `/metrics` redirects to authenticated `/metrics/`; the scrape uses the latter. |
| Doris 4.1.5 | Full FE+BE image passed reads, permission denials, persistence and query deadlines. An MCP-only image is not a database. Constrained startup needed bounded JVM/thread pools; smaller images remain unqualified. No external VeloDB integration was established. |
| Agno 3.2.1 | Native queue/history are used, with four recent runs/four historical tool calls. Summaries and LLM result compression stay off: summaries add inference and may lose detail; enabling summaries does not replace history automatically. Checkpoints/stream resume do not establish external SQL execution certainty. Native API upgrades require requalification. |
| App/telemetry fixes | SDK trace flags `03` rejected by ledger: fixed/tested. Unsolicited prior-year period from comparison wording: fixed/exact scope reverified. Stale admin “Checking”: fixed. Narration feedback shortened after measured failures, retaining saved-cell grounding. |
| Packaging/availability | A local containerd image ID may identify the OCI index rather than config. Published archive descriptors/blobs were verified; the candidate's 23 runtime files match source. Readiness can preserve saved work during inference/MCP outage; it is not proof of query access. Cold startup, schema migration and content rollback are distinct from HTTP/request deadlines and binary rollback. |
| Deployment | Python3.13 gateway TLS required CA key usage/SKI/AKI and leaf AKI; no verification bypass. Docker development login needs its explicit private NAT peer, never forwarded identity. Kubernetes content uses individual read-only file mounts because projected ConfigMap symlinks correctly fail the reviewed-directory check. Local Kubernetes 1.36 testing needed a cgroup-v1 compatibility setting; production manifests contain no such override. |

To check an internal Doris build, its SQL operator can run `SELECT @@version_comment AS doris_build, DATABASE() AS selected_database;` and `SHOW DATABASES;`. Share only the full build string and approved database name, never host credentials. Changing database selection does not repair the 1.0.0 parser.

Qualified development pins: Python 3.12 base (digest in Dockerfile), Agno 3.2.1, PostgreSQL 16.15, LiteLLM 1.108.23 LTS, Doris 4.1.5 and unchanged MCP 0.6.1. MCP source remains untouched. Production service owners must qualify their actual releases/configuration; these are not blanket endorsements of older versions.

## Verification and repository boundary

Source layout: `rev/` contains the application, `static/` its UI, `content/` the synthetic seed, `tests/` the test suite, and `scripts/` development utilities. `manage.py` is the operator entry point. Private workstation provisioning, notes, generated data and evidence stay under ignored `.local/`.

Source builds use `rev.revenue_app:configured_app`; `python manage.py ...` commands are unchanged.

The current candidate passed **95 Python tests without skips, five JavaScript import tests and 25 Linux-image checks**. The image checks cover real model→gateway→MCP→Doris results against an independent Decimal calculation, migration, exact 23-file/63-distribution inventory, restrictions, SIGTERM/restart without redispatch and PostgreSQL backup/restore. All pinned app distributions matched constraints; prior advisory qualification found zero known Python advisories. The OS scan remains user-deferred.

Environment-only startup passed the actual Windows PowerShell launcher with five inputs, a bare table name and no manual content files, effort or model-capacity settings. A separate real HTTP MCP was tested both without authentication and with an automatically selected bearer token. Every value in a 30-day INT-date report matched an independent Decimal calculation; pagination and the full saved-series chart passed. Repeat startup preserved credentials, generated schema content, activated admin knowledge and saved results. These checks used local synthetic Doris data and Gemini, not the company Qwen/MCP services.

Split-endpoint qualification used separate real HTTPS LiteLLM/Gemini and MCP services with local PostgreSQL and a renamed INT-date Doris table. All 30 daily values, pagination, full-series chart, malformed-date rejection, leap day, cross-year bounds and the three operator metadata tools passed. This does not qualify the supplied company Qwen/MCP endpoints.

Release retry passed four independent 30-day reports: every amount matched, narration completed, saved results survived restart without redispatch, and backup/restore passed. One Gemini HTTP503 recovered through the single allowed retry. Earlier high-demand errors exhausted that retry; results remained saved and new queries required operator requalification. An earlier daily-shape miss was not reproduced; its original raw result was not retained, so its cause remains unconfirmed. Qualify the internal model with repeated exact-period/grouping/row-count checks: valid SQL and grounded amounts alone do not prove the requested scope was answered.

Actual deployment checks cover fresh local startup/repeat startup with preserved credentials, server Compose startup/restart and Kubernetes migration, real 30-day report and redeployment with preserved saved results/dispatch counts. Real HTTPS/authenticated telemetry checks joined app/gateway/MCP traces, excluded SQL/secrets/financial payloads and exercised all four metrics targets. Stopping the collector preserved saved-result access and service qualification while both app and gateway counted export failures. These are local synthetic integrations, not company identity or internal-service acceptance.

Retained baseline evidence covers renamed-table binding, MoM/clarification/content publication, chart/layout/exports, outages, active-query shutdown, control races and browser Markdown/TXT import/persistence/activation/rollback/error handling. Those browser checks were not rerun wholesale for this deployment task.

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
