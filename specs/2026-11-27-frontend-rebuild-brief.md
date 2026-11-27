# Frontend rebuild — engineering brief

Status: open. Owner fills in each screen's product spec; this brief fixes the stack,
the design system, the app architecture and where every screen gets its data.

Audience: a Claude Code session that starts the new dashboard from scratch. Read this
file top to bottom before writing code. Where this brief and the code disagree, the
code wins — fix this brief.

---

## 0. Read first, in this order

1. `AGENTS.md` — repo rules, data model, funnel semantics, commit discipline.
2. `specs/2026-11-27-frontend-rebuild-backend-matrix.md` — the full backend matrix
   (Russian). Every read op, write action, contract, table and known bug. This brief
   points into it as **Matrix §N**.
3. This brief.
4. The current SPA in `frontend/src/` — only as a **feature inventory** (what must not
   be lost). Do not copy its structure, its `DataContext` model or its UI kit.

---

## 1. Goal and non-goals

**Goal.** Replace the current SPA with a new, simple dashboard that a sales lead can
use to find anything in two clicks and run the outreach operation. Same backend, same
data, new frontend.

**Non-goals for v1.**
- No backend rewrite. No new server tier, no Next.js server, no BFF.
- No change to funnel semantics, auth, RLS, the sync agent or the ingest contract.
- No Airtable removal (decided: Airtable stays the team's sourcing tool; the dashboard
  reads its Neon mirror).
- No mobile layout (desktop-first, see §5.6), no i18n (English UI only).

Backend changes are allowed only where a screen genuinely needs data that no op
returns (§9). Each such change is a separate, small commit (§4.3).

---

## 2. The platform in one paragraph

LinkedIn outreach runs in Linked Helper 2 (LH2) on several notebooks; each notebook is
one *instance* = one LinkedIn account. A Python sync agent pushes LH2 data every
~30 min to `POST /api/import?op=agent.ingest`, which writes Neon Postgres (RLS on).
Twelve Vercel serverless functions in `frontend/api/` serve the browser. Airtable
(three bases) is mirrored into Neon daily and on demand. Slack gets reply alerts and
briefings. Anthropic models power the chat, coach and briefings. Sign-in is a
self-hosted Better Auth store with an HttpOnly session cookie. Full picture: Matrix §1–3.

---

## 3. Where to look in the backend

| Need | Look at |
|---|---|
| Every read the browser can make | `frontend/api/activity-daily.ts` (dispatcher) → `frontend/api/_lib/data/operations/index.ts` (allowlist) → per-domain files in the same folder (`dashboard.ts`, `leads.ts`, `companies.ts`, `replyReviews.ts`, `routeSnapshots.ts`, …). Matrix §5, §6 |
| Writes: CRM, follow-ups, reply review, instance config | `frontend/api/pipeline.ts`. Matrix §7.1 |
| Writes: Airtable mirror, CSV import, manual conversation import, agent machine API | `frontend/api/import.ts`. Matrix §7.2 |
| Writes: playbook, ICP, hypotheses, saved searches, campaign context, sequences + publishing | `frontend/api/playbook.ts`. Matrix §7.3 |
| Sign-in, password, team, notebook keys | `frontend/api/identity.ts`, `frontend/api/_lib/identity/*`. Matrix §7.4 |
| Coach, coach context, "Our company", coach training | `frontend/api/coach.ts`, `_lib/coachCore.ts`, `_lib/coachTraining.ts`, `_lib/coachContext.ts`. Matrix §7.5, §8.3–8.4 |
| AI chat (streaming) | `frontend/api/chat.ts`, `_lib/tools.ts`, `_lib/aiContext.ts`; current client: `frontend/src/pages/Chat.tsx`. Matrix §8 |
| Briefings, review digest, reclassify, demographics | `frontend/api/briefing.ts`, `review-digest.ts`, `classify.ts`. Matrix §7.6, §9 |
| Error shape and codes | Matrix §4.1 |
| Concurrency contracts the client must honour | Matrix §15 |
| Funnel semantics and metric rules | `AGENTS.md` "Funnel reasoning", Matrix §11 |
| Stage / sub-status dictionaries | Matrix §10.4; source of truth in the baseline SQL |
| Schema | `postgres/tenant-baseline/v1/*.sql`; model-facing summary in `SCHEMA_DOC` (`frontend/api/_lib/core.ts`) |
| How the current client calls things (reference only) | `frontend/src/lib/api.ts`, `dashboardReads.ts`, `identityAuth.ts`, `importApi.ts`, `sequenceBuilderApi.ts`, `replyReview.ts`, `followUps.ts` |
| Known bugs and dead code | Matrix §16 |

**Live data for exploration.** The repo's `.mcp.json` wires Claude Code to `/api/mcp`
(read tools over the real database) with the bearer from
`LINKEDIN_DASHBOARD_MCP_SECRET`. If it answers 401, ask the owner for a valid secret;
do not work around it.

---

## 4. Hard constraints

### 4.1 Backend and data
1. **Twelve-function cap.** `frontend/api/` has exactly 12 top-level functions (Vercel
   Hobby limit). Never add a top-level file there. A new read is a new `op` in the
   allowlist behind `activity-daily`; a new write is a new `action`/`op` in an existing
   function.
2. **Same origin.** Auth is an HttpOnly cookie on the deployment's own origin, and every
   identity POST checks `Origin == IDENTITY_BASE_URL` (`_lib/identity/origin.ts`). The
   new SPA must be served from the same Vercel deployment as `frontend/api/`. Browser
   code never sends an `Authorization` header and never stores a token.
3. **Concurrency contracts** (Matrix §15) are mandatory: `expected_revision` +
   `mutation_id` on follow-ups; `mutation_id` + `expected_review_revision` (+
   `observed_inbound_revision` in workflow) on reply review; `expected_revision` on
   sequences and coach prompts; `idempotency_key` on sequence publish; loop
   `airtable.sync` until `done:false` stops. On 409 the server returns the current state
   (`state` / `current`) — render it, never blindly retry.
4. **Funnel semantics are not the frontend's to change.** Milestones
   `added_at → invited_at → connected_at → first_message_at → replied_at`; accepted rate
   is over invited, reply rate over accepted; compare rates by **invite-week cohort**,
   flag cohorts younger than 14 days as maturing; never compare this week's invites with
   this week's replies. Prefer server aggregates over client recomputation (§9.1).
5. **Time zones.** Funnel dates and day buckets are UTC (week starts UTC Monday).
   Follow-up dates and reply times are Europe/Madrid. Label which one a control uses.
6. **Thread key** is always `instance_id` + `profile_url`. The same person can be in two
   accounts' threads.
7. **Admin gating is server-side.** Hide admin-only controls for members (role from
   `session.current`), but never treat hiding as security.
8. **Reply sentiment and intent are manual-only.** No auto-labelling UI.
9. Don't loosen `ai_execute_sql` or add any write path to it.

### 4.2 Links the server already sends
These URLs are generated server-side and must keep working after cutover:
- Password reset mail: `/#/reset-password?token=…` (`_lib/identity/resetMail.ts:43`).
- Slack reply alert: `/#/leads?q=<name>` (`frontend/api/notify-replies.ts:394`).

The new app uses path routing, so its `index.html` must translate a legacy `/#/x?y`
URL into `/x?y` before the router boots, and both targets must exist as routes. Better
still, change the two server links to path URLs in the cutover commit.

### 4.3 Repo hygiene
- `frontend/api` imports five modules from the old SPA: `src/lib/airtableBases.ts`,
  `teamStats.ts`, `domain.ts`, `sequencePublish.ts`, `sequenceBuilder.ts`. The test
  suite in `frontend/tests/` imports from `src/` too. Do not delete the old `src/` until
  those modules are moved to a shared location (e.g. `frontend/shared/`) in their own
  commit with `npm run typecheck:api` and `npm test` green.
- `docs/ui-standard.md` and `npm run ui:inventory` govern the **old** SPA only. The new
  app gets its own `web/docs/ui-standard.md` (§5). At cutover, delete the old standard,
  the inventory script and its JSON files, and update `AGENTS.md`.
- Follow `AGENTS.md` commit discipline: logical commits, checks before committing.

---

## 5. Stack

Use the latest stable version of each at setup time and pin exact versions in the lockfile.

| Concern | Choice | Why |
|---|---|---|
| Language | TypeScript, `strict` + `noUncheckedIndexedAccess` | |
| UI runtime | **React 19** | |
| Build / dev server | **Vite** (SPA) | See §5.1 for why not Next.js |
| Routing | **TanStack Router** (file-based, via its Vite plugin) | Type-safe routes and **type-safe, validated search params** — every filter, tab, date range and open drawer lives in the URL and is shareable. Route loaders prefetch queries |
| Server state | **TanStack Query v5** | One cache keyed by op + params; data survives navigation; background refetch; optimistic updates; `useInfiniteQuery` for cursor ops. Replaces the old "snapshot replaces everything" model |
| URL state | TanStack Router search params + Zod validation | Filters are state; state belongs in the URL |
| Client UI state | **Zustand** (only if needed) | For the few cross-page UI bits that are not URL-worthy (e.g. sidebar collapsed, last-used inbox view). No Redux, no React Context for data |
| Forms | **React Hook Form** + **Zod** (`@hookform/resolvers`) | Same Zod schemas validate API payloads |
| Tables | **TanStack Table** + **TanStack Virtual** | Server-side sort/filter/paging; virtualised long lists |
| UI components | **shadcn/ui** on **Tailwind CSS v4** | §6 |
| Icons | `lucide-react` | shadcn default |
| Charts | shadcn **Chart** components (Recharts underneath) | Themed by the same tokens |
| Command palette / search | shadcn **Command** (`cmdk`) | §7.3 |
| Toasts | **Sonner** (shadcn) | |
| Drag and drop | **dnd-kit** | Pipeline board, sequence steps |
| Dates | `date-fns` + `@date-fns/tz` | Explicit UTC vs Europe/Madrid |
| Markdown | `react-markdown` + `remark-gfm` | Chat, playbook, coach output |
| AI chat | Vercel AI SDK `@ai-sdk/react` `useChat`, **same major as the server's `ai` package** (see `frontend/package.json`); optional shadcn-based **AI Elements** for message/reasoning UI | `/api/chat` streams AI SDK UI messages |
| CSV parsing (import screens) | `papaparse` | |
| Unit / component tests | **Vitest** + Testing Library + **MSW** | MSW mocks `/api/*` with recorded real responses |
| E2E smoke | **Playwright** | Sign-in, navigation, one write per domain against a preview deployment |
| Lint / format | ESLint (flat config, `typescript-eslint`, `react-hooks`, `@tanstack/eslint-plugin-query`, `@tanstack/eslint-plugin-router`, `jsx-a11y`) + Prettier | The old app has no linter; the new one does, enforced in CI |

### 5.1 Why Vite + React, not Next.js
- The backend is 12 framework-less Vercel functions in `frontend/api/`. A Next.js
  project on Vercel does not serve that root `api/` directory; every function would
  have to be ported into Next route handlers — a backend rewrite, against §1.
- The app is behind sign-in: no SEO, no public pages, nothing that benefits from SSR or
  RSC. All data is per-user and live.
- A Vite SPA deploys as static files next to the existing functions, same origin, same
  cookie, zero backend change.

### 5.2 Desktop-first
Primary target 1440×900; must work without horizontal scroll from 1280 px; must not
break at 1024 px. No phone layout in v1.

---

## 6. Design system

### 6.1 Base
- **shadcn/ui**, initialised with `npx shadcn@latest init` in the new app. Components
  are copied into `web/src/components/ui/` and owned by us.
- Pick **one** primitive library and never mix: **Radix** (recommended — widest
  coverage across shadcn blocks and third-party registries). The old app used Base UI;
  that choice does not carry over.
- Tailwind v4 with CSS-variable tokens (`@theme`). Base colour neutral, one brand accent.
- Light theme is the shipped theme. Define every colour as a semantic token
  (`--background`, `--foreground`, `--muted`, `--primary`, `--destructive`, `--border`,
  plus chart and status tokens) so a dark theme is a token file, not a refactor.
- Font: Geist or Inter (variable). Tabular numerals (`font-variant-numeric: tabular-nums`)
  for every number in tables and KPIs.

### 6.2 Semantic tokens to add on day one
- Funnel stages: `--stage-added`, `--stage-invited`, `--stage-connected`,
  `--stage-messaged`, `--stage-replied` — used identically in every chart and badge.
- Sentiment: positive / neutral / negative / objection / referral / auto.
- Intent: P1 / P2 / P3.
- Status: success / warning / danger / info / maturing (for young cohorts).
- CRM stages (10, Matrix §10.4) map onto a small palette, not 10 unrelated colours.

### 6.3 Building blocks (compose, don't invent)
Use shadcn components as-is where possible: Sidebar, Breadcrumb, Command, Dialog,
AlertDialog, Sheet, Popover, DropdownMenu, Tabs, Table, Badge, Tooltip, Card, Calendar,
Form, Input, Select, Combobox, Checkbox, Switch, Textarea, Skeleton, Sonner, Chart,
Resizable, ScrollArea, Avatar, HoverCard.

Build these app-level components once, in `web/src/components/app/`, and use them
everywhere:

| Component | Purpose |
|---|---|
| `AppShell` | Sidebar + top bar + content outlet |
| `PageHeader` | Title, one-line description, primary action(s), optional tabs |
| `FilterBar` | URL-bound filters: account, campaign, owner, date range, search; "Clear all" |
| `DateRangePicker` | One picker with shared presets (Last 7/30/90 days, This/Last week, Custom), states its time zone |
| `DataTable` | TanStack Table wrapper: server paging/sort, column visibility, row click → drawer, sticky header, empty/loading/error states |
| `KpiCard` | Value, delta vs previous period, definition tooltip, maturing flag |
| `FunnelChart` / `CohortTable` | The one way to show the funnel and invite-week cohorts |
| `LeadSheet` | The single lead/conversation drawer (§7.4) |
| `EntityLink` | Consistent link to a lead, company, campaign, account |
| `EmptyState`, `ErrorState`, `LoadingSkeleton` | Every data region has all three |
| `ConfirmAction` | AlertDialog for destructive or outward actions (publish, send to Slack, revoke key) |
| `MetricDefinition` | Tooltip/popover explaining how a number is computed |

### 6.4 UX rules
- **Two clicks to anything.** Global search (⌘K) reaches any lead, company, campaign,
  account or page.
- **Every screen answers one question**, stated in its `PageHeader` description.
- **Filters live in the URL**; back/forward and shared links restore the exact view.
- **No dead ends.** Every entity name is a link; every number links to the list it counts
  where such a list exists.
- **Every number explains itself** (`MetricDefinition`), including denominator and time zone.
- **Loading = skeletons** of the final layout, not spinners. Keep previous data visible
  while refetching (`placeholderData: keepPreviousData`).
- **Optimistic where safe** (stage change, assign, note). Never optimistic where the
  server arbitrates conflicts (reply review, follow-ups): show pending, then server state.
- **Errors**: inline in the region that failed with a Retry; toast only for actions.
  Show the server's `error` text; map known codes (Matrix §4.1) to human copy.
- **Destructive or outward actions** (publish to LH2, send to Slack, revoke a notebook key,
  deactivate a member) always confirm and say exactly what will happen.
- **Keyboard**: ⌘K search; in Inbox `j/k` next/prev, `Enter` open, `e` label, `Esc` close.
- **Accessibility**: WCAG 2.2 AA contrast, visible focus, every control labelled; run
  `jsx-a11y` lint and axe in component tests.
- **Copy**: sentence case, plain English, no internal jargon (`instance` → "Account",
  `profile_url` never shown raw).

### 6.5 Gallery
A dev-only route `/_dev/ui` renders every app component in every state (loading, empty,
error, long text, admin vs member). It is excluded from the production build. This
replaces the old `#/ui-gallery`.

### 6.6 The new UI standard
Write `web/docs/ui-standard.md` in the first phase: tokens, component inventory, page
anatomy, the rules in §6.4. Later sessions follow it.

---

## 7. App architecture

### 7.1 Where the code lives and how it ships
- New app in **`frontend/web/`**, its own `package.json`, `tsconfig`, Vite config.
  Inside the existing Vercel project (root `frontend/`) so it is same-origin with
  `frontend/api/`.
- **Coexistence phase:** the Vercel build also builds `web/` into `frontend/dist/v2/`;
  `vercel.json` rewrites `/v2/(.*)` → `/v2/index.html` (before the catch-all). The new
  app runs with router `basepath: '/v2'` against production data while the old app stays
  at `/`.
- **Cutover:** the new app builds into `dist/` at `/`; legacy hash links translated (§4.2);
  old pages and components deleted (after §4.3 moves).
- **Local dev:** run `vercel dev` in `frontend/` (API + env) and the Vite dev server in
  `frontend/web/` with a `/api` proxy to it. Verify in phase 0 that sign-in works through
  the proxy (Origin check, cookie flags); set `IDENTITY_BASE_URL` for local dev
  accordingly. Document the exact steps in `web/README.md`.

### 7.2 Folder structure (feature-first)
```
frontend/web/src/
  app/            router setup, providers (QueryClient, Theme, Toaster), AppShell
  routes/         TanStack Router file routes (thin: params, loader, layout)
  features/       one folder per domain: overview, pipeline, inbox, follow-ups,
                  leads, companies, chat, icps, hypotheses, campaigns, sequences,
                  manager-review, sentiment, profiles, playbook, coach-trainer,
                  health, team, settings, search
    <feature>/
      api.ts        query/mutation hooks for this domain (uses lib/api)
      components/   feature components
      lib/          pure helpers + their tests
  components/
    ui/           shadcn (generated, owned)
    app/          app-level components (§6.3)
  lib/
    api/          HTTP client, typed op registry, error mapping, query keys
    auth/         session, role, guards
    format/       numbers, dates (UTC / Madrid), names
  styles/         tokens
```
Routes import from features; features never import from each other's internals (share
through `components/app` or `lib`).

### 7.3 API layer
- One `fetch` wrapper: `credentials: 'same-origin'`, JSON in/out, parses `{error, code}`
  into a typed `ApiError` (status, code, message, `current`/`state` payload for 409s),
  reads `x-request-id` for error reports.
- **Typed op registry.** One map from read op name to `{ params: ZodSchema, result: ZodSchema }`
  and one from write action to `{ body, result }`. Call sites use
  `read('leads.searchPage', params)` / `pipeline('set_stage', body)` — never build `?op=`
  strings by hand. Parse results with Zod in development and tests; in production parse
  only the cheap envelope.
- **Query keys** come from one factory per domain (`leadKeys.search(params)`), so
  mutations can invalidate precisely (e.g. `set_stage` invalidates `leads`, `pipeline`,
  the lead sheet, and Overview totals).
- Defaults: `staleTime` 60 s for lists, 5 min for dictionaries (accounts, campaigns,
  team roster, capabilities); refetch on window focus; poll nothing faster than the sync
  cadence unless a screen is explicitly live (Inbox may refetch every 60 s while visible).
- `airtable.sync` and `activate_manual_reply_review` are loop-until-done mutations —
  one helper that loops with progress and a cancel.
- Photos: `leads.photoUrls` batches ≤100 ids, URLs live 5 min — cache per id with that
  TTL; fall back to initials on 503.
- Chat: `useChat` with a transport pointed at `/api/chat`, same-origin cookie.

### 7.4 Global UI
- **Sidebar** grouped exactly as the information architecture in §8; Administration
  group shown to admins only. Collapsible to icons.
- **Top bar**: ⌘K search trigger, sync freshness ("Synced 12 min ago", worst
  `last_sync_at` across accounts, red past a threshold, links to Health), user menu
  (change password, sign out).
- **Lead sheet** (`LeadSheet`): one right-side Sheet, opened from any screen by the
  search param `?lead=<instance_id>|<profile_url>` (URL-encoded), so it is deep-linkable
  and survives refresh. Tabs: Conversation, Context (coach context, company), Notes,
  Follow-up, History. It owns all per-thread writes (stage, assign, note, follow-up,
  reply review, manual message import/edit/delete, coach). It loads the thread **once**
  (`replies.thread`; fall back to `messages.thread` only when reply review is
  unavailable) and reuses cached capabilities — fixing Matrix §16 #12.
- **Auth gate**: `session.current` once, cached; role drives navigation. Roster from
  `team.roster` cached 5 min (fixes Matrix §16 #13). Sign-in, reset-password and
  request-reset are public routes.

### 7.5 Performance and telemetry
- Route-level code splitting (router does this); charts and the sequence builder lazy-loaded.
- Budget: initial JS ≤ 250 KB gzip; Overview interactive < 2 s on a warm API.
- Log slow reads using `Server-Timing` and `x-request-id` from `activity-daily` responses
  (dev overlay is enough for v1).
- Recover from a stale deployment's missing chunk once (the old app's `vite:preloadError`
  handler in `frontend/src/main.tsx` is the reference).

---

## 8. Information architecture and data map

Sidebar groups and routes are the owner's. Each tab's **product spec is TBD by the
owner** and will be added under its heading. The tables say what already exists in the
backend for that tab; "Gap" lists what a full screen would likely need and no op
returns today (decide per screen, §9).

Abbreviations: **R** = `GET /api/activity-daily?op=…`; **S** = route snapshot
`R dashboard.routeSnapshot&route=…`; **P** = `POST /api/pipeline {action}`;
**I** = `/api/import`; **PB** = `POST /api/playbook {action}`; **ID** = `/api/identity?op=…`;
**C** = `POST /api/coach {mode}`.

### Main

#### Search — `/search` + ⌘K everywhere
- Reads: R `dashboard.bootstrap` (accounts, campaigns, team — cache 5 min);
  R `leads.searchPage` (`q`); R `companies.searchPage` (`q`); R `replies.inbox` (`q`; check
  in `replyReviews.ts` which fields it matches).
- Gap: no single cross-entity search op. v1 can fan out the three reads in parallel and
  group results; a server `search.global` op is the clean fix.
- Product spec: _TBD by owner._

#### Overview — `/`
- Reads: R `overview.systemTotals`, `overview.performance`, `overview.accountCampaigns`,
  `overview.leadUploads` (all `from`/`to`, UTC days); R `campaign.preview` for drill-down.
- Per-account view (old `#/account/:id`): S `account`. Decide whether it becomes an
  Overview filter or its own page.
- Unused but available: R `sync.recentRuns`, `instances.overview`, `activity.dailySeries`.
- Rules: 200 leads/week/account add limit (`WEEKLY_ADD_LIMIT`); cohort rules §4.1.
- Product spec: _TBD by owner._

#### Pipeline — `/pipeline`
- Reads: S `pipeline` (leads with a reply or a stage, follow-ups, latest messages).
- Writes: P `set_stage` (`stage`, `substatus`, `lost_reason` ≤500 for `lost`), P `assign`.
- Dictionaries: 10 stages + "Intake" (replied, no stage) column; 6 sub-statuses (Matrix §10.4).
- Product spec: _TBD by owner._

#### Inbox — `/inbox`
- Reads: R `replies.capabilities` (cache), `replies.inbox` (cursor; filters scope, view,
  account, campaign, owner, sentiment, reason, action, unacknowledged, unowned, overdue,
  my, date), `replies.facets`, `replies.thread`, `replies.reviewHistory`.
- Writes: P `save_reply_review`, P `set_reply_workflow`; I `conversation_import`,
  `edit_message`, `delete_message` (manual messages only); C (coach, per thread).
- All `replies.*` except `capabilities` answer 503 `REPLY_REVIEW_UNAVAILABLE` until manual
  review is activated — show a clear state, not an error.
- Contracts: §4.1 item 3; `needs_action_confirmation` means ask the user.
- Product spec: _TBD by owner._

#### Follow-ups — `/follow-ups`
- Reads: S `follow-ups`; R `conversations.followUpState`, `conversations.followUpHistory`.
- Writes: P `schedule_follow_up`, `reschedule_follow_up`, `reassign_follow_up`,
  `complete_follow_up`, `skip_follow_up` (reason required), `cancel_follow_up` — each with
  `expected_revision` + `mutation_id`; 409 returns `state`.
- Dates are Europe/Madrid calendar days.
- Product spec: _TBD by owner._

#### Leads + import — `/leads`, `/leads/import`
- Reads: R `leads.searchPage` (requires `today`; many filters incl. `country`,
  `company_base`, `company_record_id`, `gender`, `agebucket`, `sentiment`, `intent`;
  `page_size` ≤1000), R `countries.funnel`, R `leads.photoUrls`, R `coaching.digests`.
- Writes: P `set_stage`; P `set_gender` (admin); `POST /api/classify?mode=demographics`
  (admin); C `digest` — **broken today** (Matrix §16 #1), do not ship its button until fixed.
- Import (admin; writes **Airtable Contacts**, not Neon): I `contact_metadata`,
  `contact_preview`, `company_search`, `contact_commit` (≤500 rows, every action names a
  `base`). Team stats: I `import_stats` (read-only).
- Export: today the client pages `leads.searchPage` by 1000 to build CSV. Acceptable for
  v1; a server export op is the better fix.
- Product spec: _TBD by owner._

#### Companies + import — `/companies`, `/companies/:base/:recordId`, `/companies/import`
- Reads: R `companies.searchPage` (facets included), `companies.detail`,
  `companies.unlinked`, `companies.leadLink`, `countries.funnel` (axis lead|company).
- Writes: I `airtable.sync` (loop until done), I `company.link` (only manual links deletable).
- Import (admin; writes **Airtable DB table**): I `company_metadata`, `company_preview`,
  `company_commit`. A commit triggers a mirror sync of that base.
- Product spec: _TBD by owner._

#### AI Chat — `/chat`
- `POST /api/chat`, AI SDK UI message stream with reasoning parts. The model's tools are
  the 13 in `_lib/tools.ts` (SQL over the sandbox, threads, sequences, leads, replies).
- No server-side chat history: persistence, if wanted, is a gap.
- Product spec: _TBD by owner._

### Management

#### ICPs — `/icps`
- Reads: S `icp` (ICPs, personas, industries, hypotheses) or R `icp.profiles`,
  `icp.personas`, `icp.industries`.
- Writes (admin): PB `save_icp`, `delete_icp`, `save_icp_persona`, `delete_icp_persona`,
  `save_icp_industry`, `delete_icp_industry`.
- Product spec: _TBD by owner._

#### Hypotheses — `/hypotheses`
- Reads: S `hypotheses` or R `hypotheses.list`, `hypotheses.campaigns`.
- Writes (admin): PB `save_hypothesis`, `delete_hypothesis`, `set_hypothesis_campaigns`
  (a campaign belongs to at most one hypothesis).
- Gap: hypothesis results are computed in the browser today (dedupe per person by earliest
  milestone). Prefer a server aggregate.
- Product spec: _TBD by owner._

#### Campaigns — `/campaigns`, `/campaigns/:id`
- Reads: R `dashboard.bootstrap` (list), S `campaign` (`route_id`, `compare_ids` ≤8),
  R `campaign.preview`; available: R `campaigns.performance`, `campaigns.sequenceSteps`,
  `annotations.timeline`.
- Writes (admin): PB `save_campaign_context` (`briefing_context` ≤4000 — background for
  briefings).
- Saved LinkedIn searches (old `#/searches`): S `searches`, PB `save_search`,
  `delete_search`, `assign_search` — not placed in the new IA yet; owner to decide
  (Campaigns or ICPs are natural homes).
- Gap: campaign metrics are recomputed in the browser from the snapshot; prefer a server
  aggregate. Step performance (`step_attribution_performance`) has no screen yet.
- Product spec: _TBD by owner._

#### Sequences — `/sequences`, `/sequences/:id`
- Reads: R `sequences.hub`; PB `list_sequences`, `get_sequence`,
  `list_sequence_publish_targets`, `list_sequence_publish_jobs` (admin for publish lists).
- Writes: PB `create_sequence`, `save_sequence` (`expected_revision`, document ≤250 KB,
  1–30 steps), `archive_sequence`, `create_sequence_comment`, `reply_sequence_comment`,
  `set_sequence_comment_resolved`; publish (admin) `create_sequence_publish_job`
  (`idempotency_key`; replay → `replay:true`). LH2 action compilation lives in the shared
  `sequencePublish.ts` — reuse it, don't reimplement.
- Product spec: _TBD by owner._

### Review

#### Manager review — `/review`
- Reads: S `review` (all campaigns, light leads all-time, inbound 16 weeks, pipeline
  events 16 weeks, intents, steps). **`profile_url` is replaced by `md5(profile_url)`** in
  this snapshot — never join it with other data.
- Writes (admin): `POST /api/review-digest` (posts the weekly review to Slack; the review
  is computed client-side today).
- Gap: Slack briefings (`briefings` table) have no read op — they are visible only in
  Slack. Showing them here needs a new read op.
- Product spec: _TBD by owner._

#### Sentiment analysis — `/sentiment`
- Reads: R `replies.analytics` (`from`/`to` required; account, campaign, owner,
  `metric_base`) — coverage, sentiment, reasons, weekly trend, workflow, comparison.
- Requires manual review active (see Inbox).
- Product spec: _TBD by owner._

#### Profiles analysis — `/profiles`
- Existing inputs: lead demographics (gender, age bucket) as filters on R
  `leads.searchPage`; R `countries.funnel`; synced LH2 profiles (`lead_profiles`) are read
  only by the coach context.
- Gap: no aggregate op for demographics or profile attributes. This screen almost
  certainly needs new server reads; define the questions first.
- Product spec: _TBD by owner._

### Administration (admin-only group)

#### Playbook — `/playbook`
- Reads: R `coach.playbook`; C `ourCompany.get`.
- Writes (admin): PB (no action) `{content ≤100 KB}`; C `ourCompany.save`, `ourCompany.fetch`.
- Note: editing the playbook does not invalidate cached coach takes (Matrix §16 #11).
- Product spec: _TBD by owner._

#### Coach trainer — `/coach-trainer`
- C `training.state`, `version`, `search`, `case`, `addCase`, `setCut`, `archiveCase`,
  `run` (`critic?`), `feedback`, `improve`, `instruct`, `saveManual`, `revert`, `publish`
  (`expected_revision`, 409 `STALE_REVISION`). Every active member may train and publish
  today. Long calls (critic up to 180 s) need progress UI.
- Product spec: _TBD by owner._

#### Health — `/health`
- Reads: S `health` (accounts with `config`, last 200 `sync_runs`);
  PB `list_sequence_publish_targets`; available R `sync.recentRuns`, `instances.overview`.
- Writes (admin): P `set_instance_config` (≤64 KB; local-only keys are stripped
  server-side); `POST /api/briefing?kind=daily|weekly {full?, send_slack?}`;
  `POST /api/classify?mode=demographics`.
- Gap (worth showing, no read op yet): `lh2_schema_reports`, `airtable_sync_state`,
  publish compatibility alerts, failed/partial sync detail.
- Product spec: _TBD by owner._

#### Team — `/team`
- ID `team.roster` (GET); admin: `admin.invite`, `admin.setRole`, `admin.setActive`
  (cannot remove the last admin; deactivation revokes sessions). No member deletion.
- Product spec: _TBD by owner._

#### Settings — `/settings`
- Personal (every member): ID `password.change`, `session.signOut`.
- Workspace (admin): notebook keys — ID `admin.agentCredentials`,
  `admin.agentCredentialIssue` (**token shown once** — copy-once UI),
  `admin.agentCredentialRevoke`; reply-review activation — P
  `activate_manual_reply_review` (loop until `complete:true`); Airtable mirror — I
  `airtable.sync`.
- Most integrations (Slack webhooks, Airtable bases, Anthropic) are env vars, not editable
  from the UI — show their status read-only only if a read op is added.
- Product spec: _TBD by owner._

### Not carried over
`#/neon-activity` (diagnostic, drop), `#/ui-gallery` (replaced by `/_dev/ui`). Old routes
`#/replies` → Inbox, `#/sentiment-analysis` → Sentiment, `#/csv-import` → the two import
pages, `#/searches` → see Campaigns.

---

## 9. Backend gaps and how to close them

### 9.1 Policy
1. First build every screen on existing ops. Add a backend op only when a screen spec
   needs data no op returns, or when the client would have to recompute funnel metrics.
2. Server aggregates over client recomputation. The funnel is computed in four places
   today (Matrix §11.2); the new client must not become a fifth. Port nothing from
   `frontend/src/lib/leads.ts` into the new app without first checking whether a server
   op should own it.
3. A new read = new entry in `_lib/data/operations/` + allowlist in `index.ts` +
   Zod contract in the new client + a test. A new write = new `action` in an existing
   function. Schema change = new ledger step (never edit an applied one) + `SCHEMA_DOC`.
4. Each backend change is its own commit, with `npm run typecheck:api` and `npm test` green.

### 9.2 Known gaps (from §8)
Global search op; demographics/profile aggregates; briefings read; server-side campaign,
account, hypothesis and review aggregates; health extras (schema reports, Airtable sync
state, publish alerts); lead CSV export; chat history (if wanted).

### 9.3 Known bugs that affect screens (Matrix §16)
- Coach digest save fails (`aiWrites.ts:449`) — fix before shipping any digest UI.
- New lead photos are not synced — avatars fall back to initials for new leads.

---

## 10. Delivery plan

**Phase 0 — spike (one session).** Scaffold `frontend/web/` with the stack; serve it at
`/v2` on a preview deployment; sign in through the real identity API; render one real
read (`overview.systemTotals`) through the typed API layer; prove local dev with the
`/api` proxy. Write `web/README.md`. Stop and report if any of these fail.

**Phase 1 — foundation.** Tokens and theme; shadcn components; app components (§6.3) with
gallery; AppShell, sidebar, top bar, ⌘K skeleton; auth gate and role; API layer with
error mapping, query-key factories, MSW fixtures; ESLint/Prettier/Vitest/Playwright in CI;
`web/docs/ui-standard.md`.

**Phase 2 — screens.** One screen per session, in the order the owner fills in specs.
Each session: read the screen spec + this brief, build, test, verify in the browser
against `/v2`, commit. The `LeadSheet` ships with the first screen that opens a lead.

**Phase 3 — cutover.** Move shared modules (§4.3); serve the new app at `/`; translate
legacy hash links; delete the old SPA, its UI standard and inventory; update `AGENTS.md`
and `README.md`; delete this brief and the matrix's now-stale §14 once done.

---

## 11. Definition of done (every screen)

- Matches its product spec; answers the question in its header.
- All filters in the URL; refresh and back/forward restore the view.
- Loading, empty and error states designed, not defaulted.
- Admin-only controls hidden for members; server 403 handled gracefully anyway.
- Conflict contracts honoured; 409 shows the server's current state.
- Numbers carry definitions; time zone visible where dates matter.
- Keyboard reachable; axe clean; no console errors.
- Unit/component tests for logic and states (MSW); Playwright smoke updated.
- `npm run build`, lint, tests green in `frontend/web/`; backend checks green if touched.
- Verified in the browser against real data on `/v2`, with a screenshot in the handoff.
- Committed per `AGENTS.md`.

---

## 12. Open decisions for the owner

1. Per-account page: Overview filter or its own page?
2. Where saved LinkedIn searches live (Campaigns or ICPs)?
3. Is Administration admin-only as a whole, or are Playbook / Coach trainer visible to members?
   (Today every member can train and publish coach prompts.)
4. Profiles analysis: which questions should it answer? Drives the new server reads.
5. Show Slack briefings in Manager review (needs a read op)?
6. Dark theme in v1, or tokens only?
