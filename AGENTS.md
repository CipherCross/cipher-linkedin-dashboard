# AGENTS.md

Guidance for AI coding agents (Codex, Claude Code) working in this repo.
`CLAUDE.md` only imports this file — edit here, never there.

## What this is

Team dashboard for LinkedIn outreach run through **Linked Helper 2** (LH2) on
several remote notebooks. Each notebook = one "instance" = one real LinkedIn
account. Data flows one direction:

```
LH2 notebooks → sync-agent (Python, cron) → /api/import gateway → Neon (Postgres+RLS) → React SPA + Vercel serverless /api
```

Three deployable parts, each its own toolchain:
- `sync-agent/` — single-file Python agent (`agent.py`) run on each notebook.
- `postgres/tenant-baseline/v1/` + its append-only ledger — the schema every Neon
  database (production and each tenant) is built from.
- `frontend/` — React 18 + Vite SPA **and** Vercel serverless functions in `frontend/api/`.

`ops/` is the tenant-operations CLI/MCP and Cloudflare Worker (see "Platform tenant
operations contract" below).

**Data layer**: Neon (Postgres + RLS) is the only store, lead photos live in
Cloudflare R2, sign-in is the self-hosted identity store, and notebooks write only
through the authenticated ingest gateway. Supabase was retired on 2026-09-29 and no
code path, dependency or schema for it remains — don't reintroduce one. Where this
file and the code disagree, the code wins; fix this file.

## Documentation map

Read as current: this file and the live code. `README.md` is the setup front door
for humans.

Three directories hold only live material — delete a document once its work ships
(git history keeps it; there is no archive directory):
- `specs/` — open or unbuilt work only.
- `docs/implementation-handoffs/` — only sessions with open work.
- `docs/platform-ops/` — binding contracts, runbooks, and artifacts loaded by code
  or tests at their exact paths. Don't move files out of it without grepping first.

For planning requests, save the resulting implementation plan in `specs/` by
default. A request to keep implementation read-only or to wait for “делай” blocks
changes to code, databases, external systems, and product state; it does not block
creating or updating the requested planning document unless the user explicitly
forbids documentation changes too.

## Commands

Frontend (from `frontend/`):
```bash
npm run dev            # Vite SPA ONLY — does NOT serve api/ functions
vercel dev             # SPA + api/ functions together (needs server env vars)
npm run build          # tsc -b && vite build — typechecks the SPA. Run after TS changes.
npm run typecheck:api  # typechecks frontend/api (not covered by build)
npm test               # vitest unit/component tests (no DB, no network)
npm run test:neon      # live-DB suite; needs Neon credentials, skips what it can't reach
npm run ui:inventory   # UI-standard ratchet (see Frontend below)
```
There is no linter; `eslint-disable` comments in the code are inert.

Schema: `node postgres/tests/portable_migration_ledger_static_assertions.mjs` checks
the baseline and its ledger (append-only; never edit an applied step — add a new one).

Sync agent (from `sync-agent/`, after `pip install -r requirements.txt`):
```bash
python3 agent.py inspect                 # discover LH2 SQLite DBs + table/column names
python3 agent.py sync --dry-run          # extract + print per-campaign counts, push nothing
python3 agent.py sync                     # real sync (self-updates through signed machine API)
python3 agent.py ingest-csv FILE --campaign "Name" --kind successes|replies|queue
python3 agent.py message-once            # report the inbox + apply queued message jobs through LH2
sync-agent/deploy.sh                       # publish signed agent release; notebooks self-update ≤30 min
                                           # (first repoint installer/release.json — see docs/platform-ops/agent-release-channel.md)
sync-agent/.venv/bin/python3 sync-agent/tests/test_ingest_transport.py   # transport tests, no pytest
sync-agent/.venv/bin/python3 sync-agent/tests/test_inbox.py              # dashboard inbox: extraction, guards, job executor
```
Always `sync --dry-run` and compare to LH2's own numbers before a first real sync.
The transport tests need the agent's own virtualenv (`agent.py` imports `requests`
and `yaml` at module scope); they read the endpoint's caps and field names out of
`frontend/api/_lib/agent/ingest.ts`, so they are what stops the two halves of the
ingest contract drifting apart.

## Architecture

### Data model = milestone timestamps on `leads`
The funnel is **not** discrete stages. Each lead carries milestone timestamps
`invited_at → connected_at → first_message_at → replied_at`; NULL = never happened.
Downstream derivations of the SAME funnel — **change funnel semantics in all of them**:
- `campaign_metrics` / `daily_activity` — SQL views in
  `postgres/tenant-baseline/v1/001_portable_business_baseline.sql`, the topline.
- `frontend/api/_lib/data/operations/dashboard.ts` — server-side Overview/account SQL.
- `frontend/src/lib/leads.ts` — client recompute for date ranges/subsets the views
  can't express (`rangeTotals`, `rangedCampaigns`, `stageOf`, `riskOf`).
- agent's `derive_events` — feeds append-only `events` (backs daily-activity charts only).

**Import history**: LH2 stops capturing a thread once the SDR takes it over by hand.
ConversationDrawer flow: paste thread → `src/lib/parseLinkedInThread.ts` → preview/edit
→ `/api/import` (`conversation_import`) writes `messages` with `source='manual'` and backfills NULL
milestones. Manual rows carry real message times, agent rows carry LH2 action-run times —
**dedup by normalized body + direction, never the messages unique key**. Trigger
`leads_keep_milestones` (baseline step 003) stops re-sync regressing a non-NULL milestone to NULL.

### ID / key conventions
- Campaign id = `"<instance_id>:<lh_campaign_id>"` (e.g. `notebook-1:42`).
- Thread key = `leadKey(instance_id, profile_url)` = `"instance_id|profile_url"`. Always
  scope by instance — the same person can be reached from two accounts.
- All timestamps `timestamptz`/UTC; client date math in UTC to match view day slices
  (`weekStart`, `presetRanges` in `leads.ts`).

### Funnel reasoning (any metric/AI change)
Replies **lag** invites by days/weeks. Never compare raw invites-this-week vs
replies-this-week — build cohorts by invite week, compare rates, note recent cohorts
still maturing. Baked into `WEEKLY_FUNNEL_SQL` and `SCHEMA_DOC` in `core.ts`; preserve it.

### Sync agent (`sync-agent/agent.py`)
Single-file, mapping-driven (LH2 has no API; its SQLite schema varies by version).
- **Mapping-driven extraction**: `config.yaml` `mapping:` maps LH2 tables/columns (found
  via `inspect`) to the normalized schema. `leads`/`campaigns`/`owner` use per-notebook
  mapping; `steps`/`messages` use **built-in queries** baked into `agent.py`
  (`STEP_*_SQL`, `MESSAGES_SQL`, `FIRST_MESSAGE_SQL`), shipped via `deploy.sh`, fail safe
  to empty on schema drift. `ADDED_AT_SQL` fills a lead's `added_at` (LH2's
  `add_to_target_date`, the upload date the Overview tracker counts) when the mapping
  gives none; the earliest milestone is only the last resort. `extract_locations` does
  the same for `leads.location` (LH2's `person_location → locations.name`, falling back
  to the default/open position's location) for **every** lead since 1.31.0; a DB trigger
  derives `leads.country_code` from it (`geo_country_code`, aliases in `country_aliases`).
- **`person_external_ids` dedup pitfall**: LH2 stores ~2 'public' rows/person (human slug +
  opaque `AC…` id). Raw join double-counts → inflates aggregates ~1.6×. Every query dedupes
  to one slug/person (`PEI_ONE_SLUG_SQL`, `row_number()` window in leads mapping). Suspect a
  mapping that lost this dedup when over-counting appears. The one exception is a lookup
  keyed by profile (`ADDED_AT_SQL`), which keys every slug so it matches whichever one the
  mapping picked.
- **Idempotent delivery**: the gateway upserts on unique keys, and each batch carries an
  idempotency key (below), so a retried sync never duplicates rows.
- **Self-update**: `sync` asks the machine API (`agent.release`) for the current release,
  verifies its Ed25519 signature against the local `release_public_key`, checks size and
  SHA-256, then atomically swaps + re-execs. All update/config failures are non-fatal — a
  bad update must never break a scheduled sync.
- **Remote config**: `apply_remote_config` merges `instances.config` (edited on the Health
  page via `/api/pipeline` `set_instance_config`, admin-only) over local `config.yaml`;
  **remote wins** for allowlisted `REMOTE_CONFIG_KEYS`. `instance_id`, the machine
  credential `ingest_token` and the release trust anchor `release_public_key` are
  local-only. Known gap: `ingest_url` and `notify_url` are remote keys, so an admin config
  edit can point the agent (and its token) at another host — pin them before relying on
  remote config as a trust boundary.
- **Post-sync notify ping**: after a successful push, `notify_new_replies` POSTs to the
  `notify_url` config key (usually set remotely) so `/api/notify-replies` announces fresh
  inbound replies to Slack. Current agents authenticate with their local-only `ingest_token`;
  the old `notify_secret` is compatibility-only. All failures are swallowed and never break a sync.
- **Lead profiles for the coach**: `extract_lead_profiles` DISCOVERS LH2's person tables by column
  name (positions, about/summary, location, skills) — they vary by build — for people with an inbound
  message only, and sends them as `lead_profiles`; `lh2_schema` carries the table and column NAMES
  (never data) into `lh2_schema_reports`, so the extraction can be checked against each notebook.
- **Transport**: the only destination is `POST /api/import?op=agent.ingest`, authenticated
  by the notebook's machine credential (`ingest_url` + `lha.` `ingest_token` in
  `config.yaml`; `load_config` refuses without them and ignores leftover `supabase_*` /
  `ingest_mode` keys from older configs). A delivery failure fails the run. The
  idempotency key is `sync.<UTC date>.<digest of the batch's own content>`, so a retry
  repeats a key and a changed extraction does not. Big notebooks are chunked (each chunk
  carries the full campaign list and its own key); `verify_ingest_parity` refuses to
  deliver chunks that are not a faithful projection of the extraction. There is no
  photo mirroring and no `annotate` on this path (tracked in `specs/open-follow-ups.md`).

### Dashboard inbox and scheduled messages (ledger step 032)
`#/inbox` shows one account's conversations and lets any active member write to a lead and
pick when it goes out. **Linked Helper sends it**, through its own "pending message" feature;
nothing is sent from the browser or the server. Open work (the end-to-end test on a real LH)
is in `specs/2026-11-27-inbox-scheduled-messages.md`.
- **Three things, never blurred**: the thread is `public.messages` (the chat-store sync);
  `lh_pending_messages` mirrors what LH holds written-but-unsent, with the chat's send task;
  `lh_message_jobs` is what somebody asked for from the dashboard. A message shows as waiting
  only once the notebook has read it back from LH. `lh_chats` maps a thread to LH's chat id and
  the lead's LH person id; `lh_inbox_state` says whether a notebook can send, and why not.
- **A pending message is `(pending_id, lh_created_at)`**, never the id alone: LH reuses the id
  once a row is sent, so every job naming one carries its creation time and the agent refuses
  a mismatch (`ALREADY_SENT`).
- **Human API**: reads `inbox.accounts|chats|thread` on `/api/activity-daily`; writes
  `inbox_queue_job` / `inbox_withdraw_job` on `/api/pipeline` (`_lib/inboxWrites.ts`). One open
  job per chat (unique index → 409). Jobs: schedule, reschedule, unschedule, edit,
  cancel_message, cancel_chat. A job not applied in 12 h fails instead of sending late.
- **Machine API** (`_lib/agent/inboxOps.ts`, on `/api/import`): `agent.inboxState` (capability,
  chats, the FULL pending set — `null` means "could not read", `[]` means "none" — plus recent
  messages of chats in flight), `agent.messageClaim` (leased; needs a capable report inside
  10 minutes), `agent.messageState`. The snapshot transaction also marks a job `sent` (pending
  gone **and** the same text arrived outbound) and queues an `auto_hold` unschedule when the
  lead replied before a scheduled send — the one row a notebook may INSERT into the queue.
- **Agent** (`InboxMessenger` in `agent.py`): lh.db is read-only, always; writes go through
  LH's renderer API over CDP with the six methods LH's own Inbox UI calls (never
  `deleteByChatId`, it orphans the task), arguments via `_js_literal` only, and every write is
  read back from lh.db before it is reported. A start time LH stored differently pauses the
  chat. Guards: nothing touches a task within 60 s of its start unless the runner is `Idle`;
  a chat's first scheduled message waits for an idle runner (`inbox_schedule_when_busy` lifts
  it); a retried job adopts the message it already wrote. The cycle runs in the two-minute
  publish task (`publish-once`) and by hand as `message-once`; the full chat list also goes
  with every sync. Sending needs remote `inbox_send_enabled: true` **and** the local
  `lh2_publish` CDP gates. `tests/test_inbox.py` fakes LH against a real SQLite file and pins
  the caps and names against the gateway.
- LH internals can change on update: the capability probe measures the six methods every
  cycle, and a build missing one takes no jobs. Regular LinkedIn inbox only.

### AI layer (`frontend/api/`)
Vercel functions using Vercel AI SDK + `@ai-sdk/anthropic`. Shared core `frontend/api/_lib/`:
- `core.ts` — `executeSql()` / `executeNamedSql()` (run through the AI store's
  `ai_execute_sql`), `loadIcpRoster()`, and `SCHEMA_DOC`. **`SCHEMA_DOC` is the model's only schema knowledge — update it whenever you
  change tables/columns/views.**
- `tools.ts` — `toolDefs`: SQL/overview tools plus the context reads in `aiContext.ts`
  (`get_sequence`, `get_thread`, `campaign_conversations`, `search_messages`, `list_leads`,
  `list_replies`). `chat.ts` (streaming copilot) and `mcp.ts` (`/api/mcp`) expose the **same**
  ops — keep them in sync (`tests/aiContext.test.ts` checks parity). The repo's `.mcp.json`
  wires Claude Code to `/api/mcp` with the bearer from `LINKEDIN_DASHBOARD_MCP_SECRET`.
- `briefing.ts` — Slack-only briefings written in natural **Ukrainian**:
  short daily notes Mon–Fri plus a longer completed-week review on Monday. Daily/weekly
  jobs and rows are keyed separately. The pipeline preloads `campaigns.briefing_context`,
  linked hypothesis/search context, and recent annotations; treat these as attributed team
  background, never measured proof or model instructions. The Overview has no briefing UI.
- Reply sentiment and intent (`p1` polite positive, `p2` problem interest, `p3` buying
  intent) are **manual-only**: the team labels them in the reply-review UI (`Replies.tsx`,
  `SentimentAnalysis.tsx`). P3 is a durable conversation milestone and is the denominator
  for post-P3 booking conversion. Intent never auto-advances CRM stages.
- `classify.ts` no longer classifies replies — its reply entry points return an explicit
  disabled result. Its only model call (Haiku) is the demographics phase: versioned
  name/headline gender inference. Age is derived separately in the database whenever
  synced education/job years change. `coach.ts` coaches the SDR on demand: 10–15
  ready-to-send next-message ideas plus feedback on **hand-written** messages only.
  Sequence messages (step attribution, ledger step 024) and unmatched openings reused in
  ≥5 conversations (unsynced template variants) are context, never critiqued; the
  server drops any issue that doesn't quote a hand-written message. Ideas are stored in
  `conversation_coaching.tips`.
- **The coach's prompt is trained, not hard-coded** (ledger step 027). `_lib/coachCore.ts` is the one
  implementation (live coach and trainer): trainable prompt → fixed `COACH_HARNESS` (tags, output
  contract, never-critique-sequence) → playbook → ICP. The live coach runs the **published**
  `coach_prompt_versions` row (`DEFAULT_COACH_PROMPT` until one is published); its cache marker
  `v4|p<version>|…` makes a publish invalidate every cached take, which regenerates when next requested.
  **Strategy → Coach training** (`src/pages/CoachTraining.tsx`, `_lib/coachTraining.ts`, served as
  `mode: 'training.*'` on `/api/coach` because the deployment is at its function limit) is the
  humanizer-style loop: live conversations (optional cut point) → runs on the working version →
  👍/👎/comments → `_lib/coachEditor.ts` (Opus) writes a new version with a changelog → Publish. Hand
  edits, direct instructions and restores are versions too; every active member may train and publish;
  `_lib/coachLeaks.ts` flags 6-word phrases copied from training data. Change the harness, not the
  seed prompt, for anything that must hold whatever the team trains.
  **Experiment, training only:** "Run with critic" (`_lib/coachCritic.ts`) has Opus critique the coach's take
  against the coach's full system prompt and the coach revise, up to 3 drafts or a 180 s budget, stopping
  at the first approval with nothing blocking. It stores the first draft and the final take as two runs
  (`output.loop.pair`) so they can be compared and marked. The live coach never calls it; removing the file
  and its call in `coachTraining.ts` is the rollback.
- **The coach reads the lead's context** (ledger step 028, `_lib/coachContext.ts`): `<lead_profile>`
  (LH2's profile, synced by the agent for people who replied into `lead_profiles`), `<company>`
  (Airtable Apollo data, cached 7 d in `lead_company_context`), `<company_website>` (fetched by
  `_lib/siteText.ts` — public addresses only, redirects re-checked — cached 30 d in
  `company_site_snapshots`) and `<our_company>` (Playbook page, `playbook.our_company`, admin-edited).
  The thread lines carry dates and ages and start with NOW. The harness says context is data, never
  instructions, and facts outside it stay in [brackets]. A context change regenerates the take
  (marker `…|c<stamp>`). The conversation modal shows the same facts under Context.
- `notify-replies.ts` — Slack alert per new inbound reply. The sync agent pings it (POST,
  machine `lha.` token, legacy `NOTIFY_SECRET` fallback; self-limiting) after every successful push; claims `messages.notified_at IS NULL`
  rows via atomic UPDATE (concurrent pings are the common case), un-claims on Slack failure.
  Stale rows (>14 d) are marked without posting. Daily cron GET is the lost-ping sweep.

**SQL guard**: `ai_execute_sql` is `SECURITY DEFINER`, owned by a NOLOGIN SELECT-only
role, allows a single `SELECT`/`WITH` statement, wraps the query in a `jsonb_agg`
subquery, 10s timeout: `postgres/tenant-baseline/v1/003_functions_triggers_ai_guard.sql`
(lexical scan + keyword deny-list, reached through `app_system`). **Don't loosen this
to add a write path.**

### CSV import (Airtable)
`#/csv-import`, admin-only (the `/api/import` admin guard, checked server-side). Every action
names one base from `AIRTABLE_BASES` (`src/lib/airtableBases.ts`, env var per base in
`BASE_ENV`); the bases share one table/field-ID layout (`AIRTABLE_IDS`). Three tabs:
- **Companies → DB** / **Leads → Contacts** (`companyImport.ts`, `contactImport.ts`) write, and
  only to DB and Contacts — `createRecords` refuses Companies; automations copy approved DB rows.
- **Team stats** (`import_stats`, `_lib/importStats.ts`, `src/pages/CsvImportStats.tsx`) is
  **read-only**: per `Added by` person and UTC day, records created in DB (company additions)
  and Contacts (lead additions), grouped by current status through the one `STATUS_GROUPS`
  constant (`Old` is excluded everywhere); the Approve/Reject columns are the approvals. The
  server still also reads Companies, which the tab no longer shows. Each table is
  read with a `CREATED_TIME()` formula and two fields, at most `MAX_PAGES_PER_TABLE` pages (a clear
  422 past that), periods ≤ 92 days, cached 5 min per (base, table, period). The server answers
  daily buckets; columns, weeks and the All bases sum are computed in `src/lib/teamStats.ts`. A
  base without its env var answers `configured: false`.

### Companies & countries (Airtable mirror, ledger step 030)
`leads.company` is LH2's *current* company, not the one we write for. The company comes
from Airtable: lead → Contact (by LinkedIn slug, `linkedin_slug()` in SQL on both sides) →
linked Company. `_lib/airtableSync.ts` mirrors every base's Companies and Contacts into
`airtable_companies` / `airtable_contacts` (typed columns + `fields` jsonb = every field by
name), incremental by `LAST_MODIFIED_TIME()` with a per-(base, table) cursor and a
resumable offset in `airtable_sync_state`, then re-derives `lead_company_links`
(`contact_slug`; two bases → newest contact). **Manual links are never overwritten**; a
member may delete only a manual link. Deletions in Airtable are not mirrored. Runs from the
daily `/api/classify` cron (app_system), `POST /api/import?op=airtable.sync` (any active
member; answers `done:false` to be called again) and after a CSV commit; manual links via
`POST /api/import?op=company.link`. Country analytics live in the Companies tab
(`#/companies`); rates are by invite cohort and young cohorts are flagged maturing.

### Frontend
React 18 + Vite + React Router (`HashRouter`), Recharts, `react-markdown`. `AuthContext.tsx`
gates startup and resolves the signed-in team member; only then does `DataContext.tsx`
load. It fetches a bootstrap once, then a per-route snapshot, and refreshes every
5 min; routes without a snapshot read their own data. Pages in `src/pages/`,
presentational pieces in `src/components/`, metric logic in `src/lib/leads.ts`.
Deliberate fetch asymmetry: **inbound** messages fetched in full (sentiment/intent and
durable P3 counts sit beside all-time totals); outbound windowed to 90 days.

**UI: read `docs/ui-standard.md` before touching anything visual.** One light
theme (no dark mode, no toggle), PC-only, English-only. Tokens live in
`src/styles/`, shared primitives in `src/ui/` — use `Button`, `PageHeader`,
`Field`, `Tabs`, `Dialog`, `TableFrame` rather than a new class. There is no
legacy sheet: `npm run ui:inventory` fails on any raw control, legacy class or
hand-built modal outside the named exceptions. `#/ui-gallery` in `vite dev` shows
every primitive in every state.

### Visual verification
For frontend and UI work, an agent may open and visibly display the local app in a
browser for visual QA without asking first. This covers local preview navigation,
viewport checks, screenshots, and read-only interaction; it does not authorize
entering credentials or making data-changing actions.

### Security posture
- Invite-only accounts in the self-hosted identity store (Better Auth, `/api/identity`,
  HttpOnly session cookie; invites and resets go through `/reset-password`). The user
  must map to an active `team_members` row. All active users can read the full dashboard;
  `team_members.role='admin'` gates sensitive API actions, enforced server-side.
- Browser API calls carry the user's session. Cron, sync notification, and MCP use
  separate fail-closed `CRON_SECRET`, `NOTIFY_SECRET`, and `MCP_SECRET`. Notebooks
  use per-instance machine credentials (stored hashed, scoped by RLS to their instance).
- Handlers resolve the actor before any database call; the database re-checks the
  actor through RLS and definer functions.
- Lead photos are private and served through short-lived signed URLs. Signed agent
  releases use read-only server credentials and an operator-only signing key.

## Environment variables
- Browser: none required. `VITE_AUTH_PATH=identity` is still bound by the ops tenant
  contract and is inert.
- Server-only (Vercel settings, **never** `VITE_`): `ANTHROPIC_API_KEY`, `CRON_SECRET` (guards GET cron paths of `/api/classify` +
  `/api/notify-replies` + `/api/briefing`), `NOTIFY_SECRET` (sync-agent ping),
  `MCP_SECRET` (all MCP tools),
  `AIRTABLE_TOKEN` + `AIRTABLE_BASE_ID` (Web 2 Mob) + `AIRTABLE_FINTECH_ARABIC_BASE_ID`
  + `AIRTABLE_HEALTHCARE_SERVICES_BASE_ID`
  (server-only Airtable access for Apollo CSV Contact and Company imports; the CSV import page
  switches between the bases, which share one table/field-ID layout (`src/lib/airtableBases.ts`);
  an unset base ID disables only that base; restrict the PAT to the target bases and
  schema-read/record read-write scopes),
  `SLACK_WEBHOOK_URL`,
  `SLACK_REPLIES_WEBHOOK_URL` (optional; new-reply alerts channel, falls back to
  `SLACK_WEBHOOK_URL`), `DASHBOARD_URL` (optional; deep links in reply alerts).
  Neon: `NEON_DATABASE_URL` (+ `_UNPOOLED`), `NEON_AI_DATABASE_URL`,
  `NEON_MACHINE_DATABASE_URL`. Identity store: `IDENTITY_STORE_DATABASE_URL`,
  `IDENTITY_SESSION_SECRET`, `IDENTITY_BASE_URL`; invite/reset mail: `RESEND_API_KEY`,
  `RESEND_FROM_IDENTITY`. Lead photos (R2):
  `OBJECT_STORAGE_ENDPOINT`, `_BUCKET`, `_REGION`, `_ACCESS_KEY_ID`,
  `_SECRET_ACCESS_KEY`, `_TENANT_ID` (absent → photos fall back to initials). A missing Neon
  or identity credential fails with a named 500. `NEON_*_DEFAULT` flags from the tenant
  contract are inert, except `NEON_PHOTOS_DEFAULT=disabled`. `frontend/.env.example`
  lists every name.

Crons (`frontend/vercel.json`): `/api/classify` 06:00 UTC (also the Airtable mirror), `/api/notify-replies` 06:30 UTC
(sweep for pings lost to outages — the primary trigger is the agent's post-sync ping via the
`notify_url` remote-config key), weekly `/api/briefing?kind=weekly` Monday 07:00 UTC,
and short `/api/briefing?kind=daily` Monday–Friday 07:30 UTC. Both schedules reuse
the same function to remain within the Vercel Hobby cap. Monday's daily run uses
the weekly output as an anti-duplication reference.

## Platform tenant operations contract

Future owner operations must follow
`docs/platform-ops/operations-contract-v1.md` and its strict JSON Schemas. The
required flow is `preflight → plan → owner approval → apply/resume → verify`.
Planning is read-only; apply requires the exact unexpired plan digest, expected
registry version, and a caller-stable idempotency key.

Do not bypass the operations core with raw provider, SQL, shell, HTTP, DNS, env, or
secret commands for tenant lifecycle work. Unknown region/tier/price/backup/release
catalog entries block planning. Physical provider deletion and down migrations are
manual break-glass-only actions and must never be exposed through the owner MCP or fallback CLI.

## Commit discipline

At the end of every completed implementation session, create one or more logical
Git commits unless the user explicitly asks not to commit. Keep unrelated changes
in separate commits, preserve pre-existing user edits, run the relevant checks
before committing, and report the commit hashes in the handoff.
