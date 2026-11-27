/**
 * The dashboard inbox and the scheduled-message queue (ledger step 032).
 *
 * Three vocabularies live here because they describe one feature and must not
 * drift apart:
 *
 * - `INBOX_OPERATIONS` / `INBOX_COMMANDS` — what a signed-in team member reads
 *   and writes. A member never writes Linked Helper state; they queue a job.
 * - `MACHINE_INBOX_COMMANDS` — what a notebook's agent does under its machine
 *   credential: report what Linked Helper holds, and claim, apply and settle
 *   jobs. Registered in the machine registry only (`agentIngest.ts`).
 *
 * The thread itself is `public.messages`, the same rows Replies reads (step
 * 019's chat-store sync). The inbox adds LH's chat id per thread, LH's pending
 * messages, and the queue.
 *
 * ## Why a pending message is keyed by (pending_id, lh_created_at)
 *
 * LH's `pending_messages.id` is a SQLite rowid: once a message is sent its row
 * is deleted and the next message written anywhere can receive the same id. A
 * job that said "cancel pending 5" by id alone could then delete a different
 * message. Every job that names a pending message therefore carries its LH
 * creation time, and the agent refuses to act when the two disagree.
 */

import type { NeonCommandOperation, NeonQueryOperation, NeonRow } from '../neon.js'
import { jsonObject, nullableNumber, nullableText } from './library.js'

export const INBOX_OPERATIONS = {
  accounts: 'inbox.accounts',
  chats: 'inbox.chats',
  thread: 'inbox.thread',
} as const

export const INBOX_COMMANDS = {
  createJob: 'inbox.createJob',
  withdrawJob: 'inbox.withdrawJob',
} as const

export const MACHINE_INBOX_COMMANDS = {
  reportState: 'inbox.reportState',
  recordSnapshotError: 'inbox.recordSnapshotError',
  upsertChats: 'inbox.upsertChats',
  applyPendingSnapshot: 'inbox.applyPendingSnapshot',
  resolveSent: 'inbox.resolveSent',
  autoHold: 'inbox.autoHold',
  claimJob: 'inbox.claimJob',
  setJobState: 'inbox.setJobState',
  settleCancelled: 'inbox.settleCancelled',
} as const

export const INBOX_JOB_ACTIONS = [
  'schedule', 'reschedule', 'unschedule', 'edit', 'cancel_message', 'cancel_chat',
] as const
export type InboxJobAction = (typeof INBOX_JOB_ACTIONS)[number]

/** LinkedIn's own message limit; step 032's CHECK is the same number. */
export const INBOX_MAX_BODY = 8_000
/** A job not applied within this long is failed rather than applied late:
 *  the notebook was off, or Linked Helper stayed busy the whole time. */
export const INBOX_JOB_TTL_HOURS = 12
/** A backstop against a job that bounces forever; the TTL is the real bound. */
export const INBOX_JOB_MAX_ATTEMPTS = 400
/** How long a job handed back as busy waits before it can be claimed again. */
export const INBOX_JOB_RETRY_SECONDS = 120
export const INBOX_VIEWS = ['all', 'needs_reply', 'scheduled'] as const

const array = (value: unknown): Record<string, unknown>[] => Array.isArray(value)
  ? value.filter((item): item is Record<string, unknown> => Boolean(item && typeof item === 'object' && !Array.isArray(item)))
  : []

/** Whitespace- and case-insensitive text identity, bounded: `messages.body` is
 *  stored truncated, so two long texts are compared on their first 1000 chars. */
const normalized = (expression: string) =>
  `left(btrim(regexp_replace(lower(coalesce(${expression}, '')), '\\s+', ' ', 'g')), 1000)`

// ---------------------------------------------------------------------------
// inbox.accounts — one row per notebook
// ---------------------------------------------------------------------------

export interface InboxAccountRow {
  instance_id: string
  label: string
  account_name: string | null
  account_avatar: string | null
  last_sync_at: string | null
  capable: boolean
  error_code: string | null
  runner_status: string | null
  reported_at: string | null
  chats_synced_at: string | null
  chat_count: number
  pending_chats: number
}

export const inboxAccountsOperation: NeonQueryOperation<InboxAccountRow> = {
  build: () => ({
    text: `SELECT i.id AS instance_id, i.label, i.account_name, i.account_avatar, i.last_sync_at,
                  COALESCE(s.capable, false) AS capable, s.error_code, s.runner_status,
                  s.reported_at, s.chats_synced_at,
                  (SELECT count(*) FROM public.lh_chats c WHERE c.instance_id = i.id)::int AS chat_count,
                  (SELECT count(DISTINCT p.chat_id) FROM public.lh_pending_messages p
                    WHERE p.instance_id = i.id AND p.gone_at IS NULL)::int AS pending_chats
             FROM public.instances i
             LEFT JOIN public.lh_inbox_state s ON s.instance_id = i.id
            ORDER BY i.id`,
  }),
  mapRow: (row: NeonRow): InboxAccountRow => ({
    instance_id: String(row.instance_id),
    label: String(row.label ?? ''),
    account_name: nullableText(row.account_name),
    account_avatar: nullableText(row.account_avatar),
    last_sync_at: nullableText(row.last_sync_at),
    capable: row.capable === true,
    error_code: nullableText(row.error_code),
    runner_status: nullableText(row.runner_status),
    reported_at: nullableText(row.reported_at),
    chats_synced_at: nullableText(row.chats_synced_at),
    chat_count: Number(row.chat_count ?? 0),
    pending_chats: Number(row.pending_chats ?? 0),
  }),
}

// ---------------------------------------------------------------------------
// inbox.chats — the conversation list of one notebook
// ---------------------------------------------------------------------------

export interface InboxChatRow {
  instance_id: string
  chat_id: number
  profile_url: string
  li_thread_id: string | null
  lh_last_checked_at: string | null
  name: string | null
  headline: string | null
  company: string | null
  lead_id: string | null
  photo_path: string | null
  latest_body: string | null
  latest_direction: string | null
  sort_at: string | null
  pending_count: number
  task_status: string | null
  task_start_at: string | null
  last_error: string | null
  job_status: string | null
  job_action: string | null
}

export interface InboxChatsParams {
  readonly instanceId: string
  /** A ready LIKE pattern (`%term%`, escaped), or null. */
  readonly search: string | null
  readonly view: string
  readonly [key: string]: string | null
}

/**
 * One row per thread. `DISTINCT ON (profile_url)` is defensive: LH can hold two
 * canonical chats with one person, and the thread key everywhere else in the
 * dashboard is `(instance_id, profile_url)`.
 *
 * `needs_reply` is the plain messenger meaning — the last message is theirs —
 * minus threads where an answer is already written or being applied.
 */
export const inboxChatsOperation: NeonQueryOperation<InboxChatRow, InboxChatsParams> = {
  build: ({ params }) => ({
    text: `WITH chat AS (
             SELECT DISTINCT ON (c.profile_url) c.*
               FROM public.lh_chats c
              WHERE c.instance_id = $1
              ORDER BY c.profile_url, c.last_message_at DESC NULLS LAST, c.chat_id DESC
           ), listed AS (
             SELECT c.instance_id, c.chat_id, c.profile_url, c.li_thread_id, c.lh_last_checked_at,
                    COALESCE(ld.full_name, cc.full_name) AS name,
                    COALESCE(ld.headline, cc.headline) AS headline,
                    ld.company, ld.id::text AS lead_id, ld.photo_path,
                    lm.body AS latest_body, lm.direction AS latest_direction,
                    COALESCE(lm.sent_at, c.last_message_at) AS sort_at,
                    COALESCE(pn.pending_count, 0) AS pending_count,
                    pn.task_status, pn.task_start_at, pn.last_error,
                    jb.status AS job_status, jb.action AS job_action
               FROM chat c
               LEFT JOIN LATERAL (
                 SELECT l.id, l.full_name, l.company, l.headline, l.photo_path FROM public.leads l
                  WHERE l.instance_id = c.instance_id AND l.profile_url = c.profile_url
                  ORDER BY l.updated_at DESC, l.id DESC LIMIT 1
               ) ld ON true
               LEFT JOIN public.conversation_contacts cc
                 ON cc.instance_id = c.instance_id AND cc.profile_url = c.profile_url
               LEFT JOIN LATERAL (
                 SELECT m.body, m.direction, m.sent_at FROM public.messages m
                  WHERE m.instance_id = c.instance_id AND m.profile_url = c.profile_url
                    AND m.body IS NOT NULL AND btrim(m.body) <> ''
                  ORDER BY m.sent_at DESC, m.id DESC LIMIT 1
               ) lm ON true
               LEFT JOIN LATERAL (
                 SELECT count(*)::int AS pending_count, max(p.task_status) AS task_status,
                        min(p.task_start_at) AS task_start_at, max(p.last_error) AS last_error
                   FROM public.lh_pending_messages p
                  WHERE p.instance_id = c.instance_id AND p.chat_id = c.chat_id AND p.gone_at IS NULL
               ) pn ON true
               LEFT JOIN LATERAL (
                 SELECT j.status, j.action FROM public.lh_message_jobs j
                  WHERE j.instance_id = c.instance_id AND j.chat_id = c.chat_id
                    AND j.status IN ('queued', 'claimed')
                  LIMIT 1
               ) jb ON true
           )
           SELECT * FROM listed
            WHERE (sort_at IS NOT NULL OR pending_count > 0)
              AND ($2::text IS NULL
                   OR lower(coalesce(name, '')) LIKE $2 ESCAPE '\\'
                   OR lower(coalesce(company, '')) LIKE $2 ESCAPE '\\'
                   OR lower(profile_url) LIKE $2 ESCAPE '\\')
              AND ($3::text = 'all'
                   OR ($3::text = 'needs_reply' AND latest_direction = 'in'
                       AND pending_count = 0 AND job_status IS NULL)
                   OR ($3::text = 'scheduled' AND (pending_count > 0 OR job_status IS NOT NULL)))
            ORDER BY sort_at DESC NULLS LAST, chat_id DESC`,
    values: [params?.instanceId ?? '', params?.search ?? null, params?.view ?? 'all'],
  }),
  mapRow: (row: NeonRow): InboxChatRow => ({
    instance_id: String(row.instance_id),
    chat_id: Number(row.chat_id),
    profile_url: String(row.profile_url),
    li_thread_id: nullableText(row.li_thread_id),
    lh_last_checked_at: nullableText(row.lh_last_checked_at),
    name: nullableText(row.name),
    headline: nullableText(row.headline),
    company: nullableText(row.company),
    lead_id: nullableText(row.lead_id),
    photo_path: nullableText(row.photo_path),
    latest_body: nullableText(row.latest_body)?.slice(0, 240) ?? null,
    latest_direction: nullableText(row.latest_direction),
    sort_at: nullableText(row.sort_at),
    pending_count: Number(row.pending_count ?? 0),
    task_status: nullableText(row.task_status),
    task_start_at: nullableText(row.task_start_at),
    last_error: nullableText(row.last_error),
    job_status: nullableText(row.job_status),
    job_action: nullableText(row.job_action),
  }),
}

// ---------------------------------------------------------------------------
// inbox.thread — one conversation with what is written and what is queued
// ---------------------------------------------------------------------------

export interface InboxThreadRow {
  instance_id: string
  profile_url: string
  name: string | null
  headline: string | null
  company: string | null
  lead_id: string | null
  photo_path: string | null
  /** LH's chat for this thread; null when the notebook has not reported one. */
  chat: Record<string, unknown> | null
  state: Record<string, unknown> | null
  messages: Record<string, unknown>[]
  pending: Record<string, unknown>[]
  jobs: Record<string, unknown>[]
}

export interface InboxThreadParams {
  readonly instanceId: string
  readonly profileUrl: string
  readonly [key: string]: string
}

/** The most recent messages a thread view loads. A conversation is tens of
 *  messages; the cap only stops a pathological thread from being one response. */
export const INBOX_THREAD_MESSAGE_CAP = 400

export const inboxThreadOperation: NeonQueryOperation<InboxThreadRow, InboxThreadParams> = {
  build: ({ params }) => ({
    text: `WITH chat AS (
             SELECT c.chat_id, c.li_thread_id, c.lead_person_id, c.last_message_at, c.lh_last_checked_at
               FROM public.lh_chats c
              WHERE c.instance_id = $1 AND c.profile_url = $2
              ORDER BY c.last_message_at DESC NULLS LAST, c.chat_id DESC LIMIT 1
           )
           SELECT $1::text AS instance_id, $2::text AS profile_url,
                  COALESCE(ld.full_name, cc.full_name) AS name,
                  COALESCE(ld.headline, cc.headline) AS headline,
                  ld.company, ld.id::text AS lead_id, ld.photo_path,
                  (SELECT to_jsonb(c) FROM chat c) AS chat,
                  (SELECT to_jsonb(s) FROM (
                     SELECT st.capable, st.error_code, st.runner_status, st.reported_at
                       FROM public.lh_inbox_state st WHERE st.instance_id = $1) s) AS state,
                  COALESCE((SELECT jsonb_agg(to_jsonb(m) ORDER BY m.sent_at, m.id) FROM (
                     SELECT m0.id, m0.direction, m0.body, m0.sent_at, m0.message_type, m0.source
                       FROM public.messages m0
                      WHERE m0.instance_id = $1 AND m0.profile_url = $2
                      ORDER BY m0.sent_at DESC, m0.id DESC LIMIT ${INBOX_THREAD_MESSAGE_CAP}) m), '[]'::jsonb) AS messages,
                  COALESCE((SELECT jsonb_agg(to_jsonb(p) ORDER BY p.lh_created_at, p.pending_id) FROM (
                     SELECT p0.pending_id, p0.body, p0.prev_pending_id, p0.lh_created_at, p0.lh_updated_at,
                            p0.task_status, p0.task_start_at, p0.last_error
                       FROM public.lh_pending_messages p0
                      WHERE p0.instance_id = $1 AND p0.gone_at IS NULL
                        AND p0.chat_id = (SELECT chat_id FROM chat)) p), '[]'::jsonb) AS pending,
                  COALESCE((SELECT jsonb_agg(to_jsonb(j) ORDER BY j.created_at DESC) FROM (
                     SELECT j0.id::text AS id, j0.action, j0.origin, j0.status, j0.body, j0.start_at,
                            j0.pending_message_id, j0.pending_created_at, j0.hold_on_reply,
                            j0.error_code, j0.error_detail, j0.created_by_name,
                            j0.created_at, j0.applied_at, j0.finished_at,
                            (j0.status = 'applied' AND j0.action = 'schedule' AND EXISTS (
                               SELECT 1 FROM public.lh_pending_messages g
                                WHERE g.instance_id = j0.instance_id AND g.pending_id = j0.pending_message_id
                                  AND g.lh_created_at = j0.pending_created_at AND g.gone_at IS NOT NULL)) AS left_queue
                       FROM public.lh_message_jobs j0
                      WHERE j0.instance_id = $1 AND j0.profile_url = $2
                      ORDER BY j0.created_at DESC LIMIT 20) j), '[]'::jsonb) AS jobs
             FROM (SELECT 1) one
             LEFT JOIN LATERAL (
               SELECT l.id, l.full_name, l.company, l.headline, l.photo_path FROM public.leads l
                WHERE l.instance_id = $1 AND l.profile_url = $2
                ORDER BY l.updated_at DESC, l.id DESC LIMIT 1
             ) ld ON true
             LEFT JOIN public.conversation_contacts cc
               ON cc.instance_id = $1 AND cc.profile_url = $2`,
    values: [params?.instanceId ?? '', params?.profileUrl ?? ''],
  }),
  mapRow: (row: NeonRow): InboxThreadRow => ({
    instance_id: String(row.instance_id),
    profile_url: String(row.profile_url),
    name: nullableText(row.name),
    headline: nullableText(row.headline),
    company: nullableText(row.company),
    lead_id: nullableText(row.lead_id),
    photo_path: nullableText(row.photo_path),
    chat: row.chat ? jsonObject(row.chat) : null,
    state: row.state ? jsonObject(row.state) : null,
    messages: array(row.messages),
    pending: array(row.pending),
    jobs: array(row.jobs),
  }),
}

// ---------------------------------------------------------------------------
// Member writes
// ---------------------------------------------------------------------------

export interface CreateInboxJobParams {
  readonly instanceId: string
  readonly chatId: number
  readonly action: string
  /** '' for an action that carries no text. */
  readonly body: string
  /** ISO instant, or '' for "as soon as the runner gets to it". */
  readonly startAt: string
  /** '' when the job is about the whole chat. */
  readonly pendingId: string
  readonly holdOnReply: boolean
  readonly actorName: string
  readonly [key: string]: string | number | boolean
}

export interface CreatedInboxJob {
  readonly id: string
  readonly status: string
  readonly action: string
  readonly created_at: string
}

/**
 * Queue one change for one chat.
 *
 * The statement inserts nothing — and the caller answers 409 — unless the chat
 * belongs to a notebook whose Linked Helper can take jobs, the pending message
 * it names is still live in that chat, and (for anything but a new message)
 * the chat has something pending to act on. Text and receiver are never taken
 * from the caller's idea of the chat: the receiver is LH's own person id from
 * `lh_chats`, and a named pending message's LH creation time is copied from the
 * mirror, so the agent can refuse a reused id.
 *
 * The second open job for a chat is refused by `lh_message_jobs_one_open_per_chat`
 * (SQLSTATE 23505), which the caller also answers 409.
 */
export const createInboxJobOperation: NeonCommandOperation<CreatedInboxJob | null, CreateInboxJobParams> = {
  build: ({ params }) => ({
    text: `INSERT INTO public.lh_message_jobs
             (instance_id, chat_id, profile_url, receiver_person_id, action, body, start_at,
              pending_message_id, pending_created_at, hold_on_reply, created_by, created_by_name)
           SELECT c.instance_id, c.chat_id, c.profile_url, c.lead_person_id, $3::text,
                  NULLIF($4, ''), NULLIF($5, '')::timestamptz,
                  p.pending_id, p.lh_created_at, $7::boolean,
                  pg_catalog.current_setting('app.actor_id', true)::uuid, $8::text
             FROM public.lh_chats c
             JOIN public.lh_inbox_state s ON s.instance_id = c.instance_id AND s.capable
             LEFT JOIN public.lh_pending_messages p
               ON p.instance_id = c.instance_id AND p.chat_id = c.chat_id AND p.gone_at IS NULL
              AND p.pending_id = NULLIF($6, '')::bigint
            WHERE c.instance_id = $1 AND c.chat_id = $2::bigint
              AND (NULLIF($6, '') IS NULL OR p.pending_id IS NOT NULL)
              AND ($3::text = 'schedule' OR EXISTS (
                    SELECT 1 FROM public.lh_pending_messages q
                     WHERE q.instance_id = c.instance_id AND q.chat_id = c.chat_id AND q.gone_at IS NULL))
           RETURNING id::text AS id, status, action, created_at`,
    values: [
      params?.instanceId ?? '', Number(params?.chatId ?? 0), params?.action ?? '',
      params?.body ?? '', params?.startAt ?? '', params?.pendingId ?? '',
      params?.holdOnReply !== false, params?.actorName ?? '',
    ],
  }),
  mapResult: (rows) => rows[0]
    ? { id: String(rows[0].id), status: String(rows[0].status), action: String(rows[0].action), created_at: String(rows[0].created_at) }
    : null,
}

export interface WithdrawInboxJobParams { readonly jobId: string; readonly [key: string]: string }

/** Take back a job the agent has not claimed yet. A claimed job is LH's now. */
export const withdrawInboxJobOperation: NeonCommandOperation<number, WithdrawInboxJobParams> = {
  build: ({ params }) => ({
    text: `UPDATE public.lh_message_jobs SET status = 'cancelled', finished_at = now()
            WHERE id = $1::uuid AND status = 'queued'`,
    values: [params?.jobId ?? ''],
  }),
  mapResult: (_rows, rowCount) => rowCount,
}

// ---------------------------------------------------------------------------
// Machine: what Linked Helper holds
// ---------------------------------------------------------------------------

export interface ReportInboxStateParams {
  readonly instanceId: string
  readonly capable: boolean
  readonly errorCode: string
  readonly capabilityJson: string
  readonly runnerStatus: string
  /** '' when the agent could not read it. */
  readonly liAccountId: string
  readonly ownerPersonId: string
  readonly agentVersion: string
  readonly fullChats: boolean
  readonly [key: string]: string | boolean
}

export const reportInboxStateOperation: NeonCommandOperation<number, ReportInboxStateParams> = {
  build: ({ params }) => ({
    text: `INSERT INTO public.lh_inbox_state
             (instance_id, capable, error_code, capability, runner_status, li_account_id,
              owner_person_id, agent_version, reported_at, chats_synced_at)
           VALUES ($1, $2::boolean, NULLIF($3, ''), $4::jsonb, NULLIF($5, ''), NULLIF($6, '')::bigint,
                   NULLIF($7, '')::bigint, NULLIF($8, ''), now(), CASE WHEN $9::boolean THEN now() END)
           ON CONFLICT (instance_id) DO UPDATE SET
             capable = EXCLUDED.capable, error_code = EXCLUDED.error_code,
             capability = EXCLUDED.capability, runner_status = EXCLUDED.runner_status,
             li_account_id = COALESCE(EXCLUDED.li_account_id, public.lh_inbox_state.li_account_id),
             owner_person_id = COALESCE(EXCLUDED.owner_person_id, public.lh_inbox_state.owner_person_id),
             agent_version = EXCLUDED.agent_version, reported_at = now(),
             chats_synced_at = COALESCE(EXCLUDED.chats_synced_at, public.lh_inbox_state.chats_synced_at)`,
    values: [
      params?.instanceId ?? '', params?.capable === true, params?.errorCode ?? '',
      params?.capabilityJson ?? '{}', params?.runnerStatus ?? '', params?.liAccountId ?? '',
      params?.ownerPersonId ?? '', params?.agentVersion ?? '', params?.fullChats === true,
    ],
  }),
  mapResult: (_rows, rowCount) => rowCount,
}

export interface SnapshotErrorParams {
  readonly instanceId: string
  readonly errorCode: string
  readonly [key: string]: string
}

/**
 * A snapshot that was refused leaves a trace.
 *
 * The snapshot's own transaction rolled back, so without this a notebook whose
 * report is rejected looks exactly like one that never reported — and the only
 * record of why is a function log. Written in its own transaction, after the
 * failure: the code (a field path or a store error label, never row data) goes
 * where the dashboard already shows "why this account cannot send", and the
 * next accepted snapshot overwrites it.
 */
export const recordInboxSnapshotErrorOperation: NeonCommandOperation<number, SnapshotErrorParams> = {
  build: ({ params }) => ({
    text: `INSERT INTO public.lh_inbox_state (instance_id, capable, error_code, reported_at)
           VALUES ($1, false, $2, now())
           ON CONFLICT (instance_id) DO UPDATE SET capable = false, error_code = EXCLUDED.error_code`,
    values: [params?.instanceId ?? '', (params?.errorCode ?? '').slice(0, 120)],
  }),
  mapResult: (_rows, rowCount) => rowCount,
}

export interface InboxRowsParams {
  readonly instanceId: string
  readonly rows: string
  readonly [key: string]: string
}

/** LH's chat per thread. A chat no longer reported is left in place: reads
 *  pick the newest chat per profile, and a chat id LH merged away is harmless. */
export const upsertInboxChatsOperation: NeonCommandOperation<number, InboxRowsParams> = {
  build: ({ params }) => ({
    text: `WITH incoming AS (
             SELECT DISTINCT ON (r.chat_id) r.*
               FROM jsonb_to_recordset($2::jsonb)
                 AS r(chat_id bigint, profile_url text, lead_person_id bigint, platform text,
                      li_thread_id text, last_message_at timestamptz, lh_last_checked_at timestamptz)
              ORDER BY r.chat_id
           )
           INSERT INTO public.lh_chats
             (instance_id, chat_id, profile_url, lead_person_id, platform, li_thread_id,
              last_message_at, lh_last_checked_at)
           SELECT $1, i.chat_id, i.profile_url, i.lead_person_id, i.platform, i.li_thread_id,
                  i.last_message_at, i.lh_last_checked_at
             FROM incoming i
           ON CONFLICT (instance_id, chat_id) DO UPDATE SET
             profile_url = EXCLUDED.profile_url, lead_person_id = EXCLUDED.lead_person_id,
             platform = EXCLUDED.platform,
             li_thread_id = COALESCE(EXCLUDED.li_thread_id, public.lh_chats.li_thread_id),
             last_message_at = COALESCE(EXCLUDED.last_message_at, public.lh_chats.last_message_at),
             lh_last_checked_at = COALESCE(EXCLUDED.lh_last_checked_at, public.lh_chats.lh_last_checked_at)
           WHERE (public.lh_chats.profile_url, public.lh_chats.lead_person_id, public.lh_chats.platform,
                  public.lh_chats.li_thread_id, public.lh_chats.last_message_at, public.lh_chats.lh_last_checked_at)
             IS DISTINCT FROM
                 (EXCLUDED.profile_url, EXCLUDED.lead_person_id, EXCLUDED.platform,
                  COALESCE(EXCLUDED.li_thread_id, public.lh_chats.li_thread_id),
                  COALESCE(EXCLUDED.last_message_at, public.lh_chats.last_message_at),
                  COALESCE(EXCLUDED.lh_last_checked_at, public.lh_chats.lh_last_checked_at))`,
    values: [params?.instanceId ?? '', params?.rows ?? '[]'],
  }),
  mapResult: (_rows, rowCount) => rowCount,
}

export interface PendingSnapshotResult { readonly live: number; readonly gone: number }

/**
 * Replace the notebook's set of pending messages with the one it just sent.
 *
 * A full snapshot, in one statement: every row sent is upserted and marked
 * live; every live row that was NOT sent gets `gone_at`. The two halves touch
 * disjoint rows, so sharing one snapshot is safe. A reused LH id arrives with a
 * different `lh_created_at`, which makes it a new row — the old one goes gone
 * in the same statement.
 */
export const applyPendingSnapshotOperation: NeonCommandOperation<PendingSnapshotResult, InboxRowsParams> = {
  build: ({ params }) => ({
    text: `WITH incoming AS (
             SELECT DISTINCT ON (r.pending_id) r.*
               FROM jsonb_to_recordset($2::jsonb)
                 AS r(pending_id bigint, chat_id bigint, body text, prev_pending_id bigint,
                      lh_created_at timestamptz, lh_updated_at timestamptz, task_id bigint,
                      task_status text, task_start_at timestamptz, last_error text)
              ORDER BY r.pending_id
           ), live AS (
             INSERT INTO public.lh_pending_messages
               (instance_id, pending_id, chat_id, body, prev_pending_id, lh_created_at, lh_updated_at,
                task_id, task_status, task_start_at, last_error)
             SELECT $1, i.pending_id, i.chat_id, i.body, i.prev_pending_id, i.lh_created_at,
                    i.lh_updated_at, i.task_id, i.task_status, i.task_start_at, i.last_error
               FROM incoming i
             ON CONFLICT (instance_id, pending_id, lh_created_at) DO UPDATE SET
               chat_id = EXCLUDED.chat_id, body = EXCLUDED.body,
               prev_pending_id = EXCLUDED.prev_pending_id, lh_updated_at = EXCLUDED.lh_updated_at,
               task_id = EXCLUDED.task_id, task_status = EXCLUDED.task_status,
               task_start_at = EXCLUDED.task_start_at, last_error = EXCLUDED.last_error,
               last_seen_at = now(), gone_at = NULL
             RETURNING 1
           ), gone AS (
             UPDATE public.lh_pending_messages p SET gone_at = now()
              WHERE p.instance_id = $1 AND p.gone_at IS NULL
                AND NOT EXISTS (SELECT 1 FROM incoming i
                                 WHERE i.pending_id = p.pending_id AND i.lh_created_at = p.lh_created_at)
             RETURNING 1
           )
           SELECT (SELECT count(*) FROM live)::int AS live, (SELECT count(*) FROM gone)::int AS gone`,
    values: [params?.instanceId ?? '', params?.rows ?? '[]'],
  }),
  mapResult: (rows) => ({ live: Number(rows[0]?.live ?? 0), gone: Number(rows[0]?.gone ?? 0) }),
}

/**
 * A scheduled message is `sent` once LH no longer holds it AND the same text
 * has arrived in the thread as an outbound message. Either half alone proves
 * nothing: a row can leave LH's queue because somebody deleted it there.
 */
export const resolveSentInboxJobsOperation: NeonCommandOperation<number> = {
  build: () => ({
    text: `UPDATE public.lh_message_jobs j SET status = 'sent', finished_at = now()
             FROM public.lh_pending_messages p
            WHERE j.instance_id = public.machine_actor_instance()
              AND j.action = 'schedule' AND j.status = 'applied'
              AND p.instance_id = j.instance_id AND p.pending_id = j.pending_message_id
              AND p.lh_created_at = j.pending_created_at AND p.gone_at IS NOT NULL
              AND EXISTS (
                SELECT 1 FROM public.messages m
                 WHERE m.instance_id = j.instance_id AND m.profile_url = j.profile_url
                   AND m.direction = 'out' AND m.sent_at >= j.created_at - interval '1 minute'
                   AND ${normalized('m.body')} = ${normalized('p.body')})`,
  }),
  mapResult: (_rows, rowCount) => rowCount,
}

/**
 * The lead answered before a scheduled message went out: pause the chat.
 *
 * Pause, not delete — the text stays in LH and the member decides. One hold
 * per scheduled message (`NOT EXISTS` on a later auto-hold), so a member who
 * reads the reply and schedules again is not overruled a second time. The open
 * job index makes this a no-op while a member's own change is in flight.
 */
export const autoHoldInboxJobsOperation: NeonCommandOperation<number> = {
  build: () => ({
    text: `INSERT INTO public.lh_message_jobs
             (instance_id, chat_id, profile_url, receiver_person_id, action, origin,
              created_by, created_by_name)
           SELECT DISTINCT ON (j.chat_id)
                  j.instance_id, j.chat_id, j.profile_url, j.receiver_person_id,
                  'unschedule', 'auto_hold', j.created_by, j.created_by_name
             FROM public.lh_message_jobs j
             JOIN public.lh_pending_messages p
               ON p.instance_id = j.instance_id AND p.pending_id = j.pending_message_id
              AND p.lh_created_at = j.pending_created_at
              AND p.gone_at IS NULL AND p.task_status = 'scheduled'
            WHERE j.instance_id = public.machine_actor_instance()
              AND j.action = 'schedule' AND j.status = 'applied' AND j.hold_on_reply
              AND EXISTS (
                SELECT 1 FROM public.messages m
                 WHERE m.instance_id = j.instance_id AND m.profile_url = j.profile_url
                   AND m.direction = 'in' AND m.sent_at > j.created_at)
              AND NOT EXISTS (
                SELECT 1 FROM public.lh_message_jobs h
                 WHERE h.instance_id = j.instance_id AND h.chat_id = j.chat_id
                   AND h.origin = 'auto_hold' AND h.created_at > j.created_at)
            ORDER BY j.chat_id, j.created_at DESC
           ON CONFLICT (instance_id, chat_id) WHERE status IN ('queued', 'claimed') DO NOTHING`,
  }),
  mapResult: (_rows, rowCount) => rowCount,
}

// ---------------------------------------------------------------------------
// Machine: the job lease
// ---------------------------------------------------------------------------

export interface InboxJobRow {
  id: string
  instance_id: string
  chat_id: number
  receiver_person_id: number
  action: string
  body: string | null
  start_at: string | null
  pending_message_id: number | null
  pending_created_at: string | null
  attempt: number
  claim_generation: number
  created_at: string
}

export interface ClaimInboxJobParams {
  readonly credentialId: string
  readonly leaseSeconds: number
  readonly [key: string]: string | number
}

/**
 * Claim the oldest job this notebook may work on.
 *
 * Refused entirely unless the notebook reported a capable Linked Helper within
 * the last ten minutes — the same freshness rule the publish queue uses, for
 * the same reason: a capability measured against a build that has since
 * updated is not a capability.
 *
 * A queued job older than the TTL is failed here rather than claimed: a
 * "send now" that waited half a day for a notebook to wake up must not go out
 * as a surprise. A claim whose lease ran out is taken again — the agent's
 * apply is idempotent (it adopts a pending message it already created).
 */
export const claimInboxJobOperation: NeonCommandOperation<InboxJobRow | null, ClaimInboxJobParams> = {
  build: ({ params }) => ({
    text: `WITH expired AS (
             UPDATE public.lh_message_jobs e
                SET status = 'failed', error_detail = e.error_code,
                    error_code = 'NOT_APPLIED_IN_TIME', finished_at = now()
              WHERE e.instance_id = public.machine_actor_instance() AND e.status = 'queued'
                AND e.created_at < now() - interval '${INBOX_JOB_TTL_HOURS} hours'
             RETURNING 1
           ), candidate AS (
             SELECT j.id FROM public.lh_message_jobs j
              WHERE j.instance_id = public.machine_actor_instance()
                AND j.created_at >= now() - interval '${INBOX_JOB_TTL_HOURS} hours'
                AND EXISTS (SELECT 1 FROM public.lh_inbox_state s
                             WHERE s.instance_id = j.instance_id AND s.capable
                               AND s.reported_at >= now() - interval '10 minutes')
                AND ((j.status = 'queued' AND (j.not_before IS NULL OR j.not_before <= now()))
                     OR (j.status = 'claimed' AND j.lease_expires_at < now()))
              ORDER BY j.created_at, j.id FOR UPDATE SKIP LOCKED LIMIT 1
           ), claimed AS (
             UPDATE public.lh_message_jobs j
                SET status = 'claimed', attempt = j.attempt + 1,
                    claimed_by_credential_id = $1::uuid, claim_generation = j.claim_generation + 1,
                    claimed_at = now(), lease_expires_at = now() + make_interval(secs => $2::integer),
                    not_before = NULL
               FROM candidate WHERE j.id = candidate.id
             RETURNING j.*
           )
           SELECT c.id::text AS id, c.instance_id, c.chat_id, c.receiver_person_id, c.action, c.body,
                  c.start_at, c.pending_message_id, c.pending_created_at, c.attempt,
                  c.claim_generation, c.created_at,
                  (SELECT count(*) FROM expired) AS expired
             FROM claimed c`,
    values: [params?.credentialId ?? '', Number(params?.leaseSeconds ?? 120)],
  }),
  mapResult: (rows) => rows[0] ? {
    id: String(rows[0].id),
    instance_id: String(rows[0].instance_id),
    chat_id: Number(rows[0].chat_id),
    receiver_person_id: Number(rows[0].receiver_person_id),
    action: String(rows[0].action),
    body: nullableText(rows[0].body),
    start_at: nullableText(rows[0].start_at),
    pending_message_id: nullableNumber(rows[0].pending_message_id),
    pending_created_at: nullableText(rows[0].pending_created_at),
    attempt: Number(rows[0].attempt),
    claim_generation: Number(rows[0].claim_generation),
    created_at: String(rows[0].created_at),
  } : null,
}

export const INBOX_AGENT_STATES = ['applied', 'failed', 'sent', 'retry'] as const

export interface SetInboxJobStateParams {
  readonly jobId: string
  readonly generation: number
  /** applied | failed | sent | retry */
  readonly status: string
  readonly errorCode: string
  readonly errorDetail: string
  readonly pendingId: string
  readonly pendingCreatedAt: string
  readonly startAt: string
  readonly [key: string]: string | number
}

/**
 * Record what the agent did, under the claim it holds.
 *
 * `retry` hands the job back (LH was busy) with a short hold; the claim's TTL
 * is what finally fails a job LH never had room for. `applied` is
 * terminal for everything except a new message, which stays open until
 * `resolveSent` sees it in the thread. `start_at` is overwritten with the time
 * the agent read back from LH, so the dashboard shows what LH will do rather
 * than what was asked.
 */
export const setInboxJobStateOperation: NeonCommandOperation<number, SetInboxJobStateParams> = {
  build: ({ params }) => ({
    text: `UPDATE public.lh_message_jobs j SET
             status = CASE WHEN $3::text = 'retry'
                           THEN CASE WHEN j.attempt >= ${INBOX_JOB_MAX_ATTEMPTS} THEN 'failed' ELSE 'queued' END
                           ELSE $3::text END,
             error_code = CASE WHEN $3::text = 'retry' AND j.attempt >= ${INBOX_JOB_MAX_ATTEMPTS}
                               THEN 'LH_BUSY_TIMEOUT' ELSE NULLIF($4, '') END,
             error_detail = NULLIF($5, ''),
             pending_message_id = COALESCE(NULLIF($6, '')::bigint, j.pending_message_id),
             pending_created_at = COALESCE(NULLIF($7, '')::timestamptz, j.pending_created_at),
             start_at = CASE WHEN $3::text = 'applied' AND NULLIF($8, '') IS NOT NULL
                             THEN $8::timestamptz ELSE j.start_at END,
             applied_at = CASE WHEN $3::text IN ('applied', 'sent') THEN now() ELSE j.applied_at END,
             finished_at = CASE
               WHEN $3::text IN ('failed', 'sent') THEN now()
               WHEN $3::text = 'applied' AND j.action <> 'schedule' THEN now()
               WHEN $3::text = 'retry' AND j.attempt >= ${INBOX_JOB_MAX_ATTEMPTS} THEN now()
             END,
             not_before = CASE WHEN $3::text = 'retry' THEN now() + interval '${INBOX_JOB_RETRY_SECONDS} seconds' END,
             lease_expires_at = NULL
           WHERE j.id = $1::uuid AND j.claim_generation = $2::integer
             AND j.claimed_by_credential_id = pg_catalog.current_setting('app.actor_id', true)::uuid
             AND j.status = 'claimed'`,
    values: [
      params?.jobId ?? '', Number(params?.generation ?? 0), params?.status ?? '',
      params?.errorCode ?? '', params?.errorDetail ?? '', params?.pendingId ?? '',
      params?.pendingCreatedAt ?? '', params?.startAt ?? '',
    ],
  }),
  mapResult: (_rows, rowCount) => rowCount,
}

export interface SettleCancelledParams { readonly jobId: string; readonly [key: string]: string }

/**
 * A cancel that was applied closes the message job(s) it cancelled, so a
 * deleted message does not sit in the thread as "scheduled" forever. A no-op
 * for every other job.
 */
export const settleCancelledInboxJobsOperation: NeonCommandOperation<number, SettleCancelledParams> = {
  build: ({ params }) => ({
    text: `UPDATE public.lh_message_jobs s SET status = 'cancelled', finished_at = now()
             FROM public.lh_message_jobs c
            WHERE c.id = $1::uuid AND c.status = 'applied'
              AND c.action IN ('cancel_message', 'cancel_chat')
              AND s.instance_id = c.instance_id AND s.chat_id = c.chat_id
              AND s.action = 'schedule' AND s.status = 'applied'
              AND (c.action = 'cancel_chat'
                   OR (s.pending_message_id = c.pending_message_id
                       AND s.pending_created_at IS NOT DISTINCT FROM c.pending_created_at))`,
    values: [params?.jobId ?? ''],
  }),
  mapResult: (_rows, rowCount) => rowCount,
}
