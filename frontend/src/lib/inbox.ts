/**
 * The dashboard inbox: types, the three reads, the two writes, and the rules
 * the page decides from — kept here, pure, so they are testable without a DOM.
 *
 * What the page shows is three different things, and it never blurs them:
 *
 *   - **messages** — the thread, as Linked Helper synced it from LinkedIn;
 *   - **pending** — what LH holds right now, written and not yet sent, with the
 *     state of the chat's send task. This is LH's truth, mirrored;
 *   - **jobs** — what somebody asked for from here and where that request
 *     stands on its way into LH.
 *
 * Nothing is sent from the browser. A write queues one job; the notebook's
 * agent applies it through Linked Helper and reports what it read back.
 */

import { authFetch, authPost } from './api'
import { INBOX_READ_OPS, readPage, type ApiFetch } from './dashboardReads'
import { BUSINESS_TIME_ZONE } from '../ui/datetime'

export type InboxView = 'all' | 'needs_reply' | 'scheduled'

export interface InboxAccount {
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

export interface InboxChat {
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
  latest_direction: 'in' | 'out' | null
  sort_at: string | null
  pending_count: number
  task_status: string | null
  task_start_at: string | null
  last_error: string | null
  job_status: string | null
  job_action: string | null
}

export interface InboxMessage {
  id: number
  direction: 'in' | 'out'
  body: string | null
  sent_at: string
  message_type: string | null
  source: string | null
}

export interface InboxPending {
  pending_id: number
  body: string
  prev_pending_id: number | null
  lh_created_at: string
  lh_updated_at: string | null
  task_status: string | null
  task_start_at: string | null
  last_error: string | null
}

export type InboxJobAction = 'schedule' | 'reschedule' | 'unschedule' | 'edit' | 'cancel_message' | 'cancel_chat'
export type InboxJobStatus = 'queued' | 'claimed' | 'applied' | 'failed' | 'sent' | 'cancelled'

export interface InboxJob {
  id: string
  action: InboxJobAction
  origin: 'member' | 'auto_hold'
  status: InboxJobStatus
  body: string | null
  start_at: string | null
  pending_message_id: number | null
  pending_created_at: string | null
  hold_on_reply: boolean
  error_code: string | null
  error_detail: string | null
  created_by_name: string
  created_at: string
  applied_at: string | null
  finished_at: string | null
  /** A new message LH no longer holds, not yet seen in the thread. */
  left_queue: boolean
}

export interface InboxThread {
  instance_id: string
  profile_url: string
  name: string | null
  headline: string | null
  company: string | null
  lead_id: string | null
  photo_path: string | null
  chat: { chat_id: number; li_thread_id: string | null; lead_person_id: number; last_message_at: string | null; lh_last_checked_at: string | null } | null
  state: { capable: boolean; error_code: string | null; runner_status: string | null; reported_at: string | null } | null
  messages: InboxMessage[]
  pending: InboxPending[]
  jobs: InboxJob[]
}

export const INBOX_MAX_BODY = 8_000
/** Mirrors the agent's guard: LH may already be sending this chat. */
export const INBOX_BUSY_GUARD_SECONDS = 60
/** The agent reports at least every eight minutes; past this it is not running. */
export const INBOX_STALE_REPORT_MINUTES = 15
export const INBOX_PAGE_SIZE = 60

// ---------------------------------------------------------------------------
// Reads and writes
// ---------------------------------------------------------------------------

export async function fetchInboxAccounts(fetchImpl: ApiFetch = authFetch): Promise<InboxAccount[]> {
  return [...(await readPage<InboxAccount>(INBOX_READ_OPS.accounts, { limit: 200 }, fetchImpl)).items]
}

export interface InboxChatsPage { items: InboxChat[]; nextCursor: string | null }

export async function fetchInboxChats(
  scope: { instanceId: string; view: InboxView; query: string; cursor?: string | null },
  fetchImpl: ApiFetch = authFetch,
  signal?: AbortSignal,
): Promise<InboxChatsPage> {
  const page = await readPage<InboxChat>(INBOX_READ_OPS.chats, {
    instance_id: scope.instanceId, view: scope.view, q: scope.query.trim() || null,
    limit: INBOX_PAGE_SIZE, cursor: scope.cursor ?? null,
  }, fetchImpl, signal)
  return { items: [...page.items], nextCursor: page.hasMore ? page.nextCursor : null }
}

export async function fetchInboxThread(
  key: { instanceId: string; profileUrl: string },
  fetchImpl: ApiFetch = authFetch,
  signal?: AbortSignal,
): Promise<InboxThread | null> {
  const page = await readPage<InboxThread>(INBOX_READ_OPS.thread, {
    instance_id: key.instanceId, profile_url: key.profileUrl, limit: 1,
  }, fetchImpl, signal)
  return page.items[0] ?? null
}

export interface InboxJobRequest {
  instance_id: string
  chat_id: number
  op: InboxJobAction
  text?: string
  /** ISO instant; omitted or null = as soon as Linked Helper gets to it. */
  start_at?: string | null
  pending_message_id?: number
  hold_on_reply?: boolean
}

export class InboxWriteError extends Error {
  readonly code: string | null
  constructor(message: string, code: string | null) {
    super(message)
    this.name = 'InboxWriteError'
    this.code = code
  }
}

async function write(body: Record<string, unknown>, post: typeof authPost): Promise<void> {
  const response = await post('/api/pipeline', body)
  if (response.ok) return
  const answer = (await response.json().catch(() => null)) as { error?: string; code?: string } | null
  throw new InboxWriteError(answer?.error ?? `The change could not be saved (${response.status}).`, answer?.code ?? null)
}

export function queueInboxJob(request: InboxJobRequest, post: typeof authPost = authPost): Promise<void> {
  return write({ action: 'inbox_queue_job', ...request }, post)
}

export function withdrawInboxJob(jobId: string, post: typeof authPost = authPost): Promise<void> {
  return write({ action: 'inbox_withdraw_job', job_id: jobId }, post)
}

// ---------------------------------------------------------------------------
// What the page decides from
// ---------------------------------------------------------------------------

/** Why a notebook cannot send, in words an SDR can act on. */
const CAPABILITY_REASONS: Record<string, string> = {
  INBOX_SEND_DISABLED: 'Sending from the dashboard is not switched on for this account. An admin can enable it on the Health page (inbox_send_enabled).',
  INBOX_SCHEMA_UNREADABLE: 'This Linked Helper version does not expose its pending messages, so the dashboard cannot send through it.',
  INBOX_OWN_PERSON_UNKNOWN: 'The agent could not tell which participant is the account owner, so it will not send.',
  INBOX_CAPABILITY_MISSING: 'This Linked Helper version changed the functions the dashboard relies on. Sending is off until the agent is updated.',
  CDP_ADAPTER_NOT_ENABLED: 'The notebook has not enabled the Linked Helper connection (enable_cdp_adapter).',
  CDP_SECURITY_ACK_REQUIRED: 'The notebook has not confirmed the Linked Helper connection (cdp_security_ack).',
  COMPATIBILITY_PROFILE_MISSING: 'The notebook has no Linked Helper connection profile (lh2_publish).',
  COMPATIBILITY_PROFILE_INCOMPLETE: 'The notebook\'s Linked Helper connection profile (lh2_publish) is incomplete.',
  CDP_ENDPOINT_UNREACHABLE: 'Linked Helper is not running on the notebook, or its debugging port is closed.',
  CDP_TARGET_NOT_FOUND: 'Linked Helper is not open on the notebook.',
}

export type SendReadiness =
  | { ready: true; note: string | null }
  | { ready: false; reason: string }

/**
 * Can a message be queued for this account right now.
 *
 * Not ready is one of three different facts — never reported, cannot send, or
 * stopped reporting — and the sentence says which, because each has a different
 * person who can fix it. Ready carries a note when the runner is not idle:
 * the message is accepted, and LH sends it when the runner allows.
 */
export function sendReadiness(
  state: { capable: boolean; error_code: string | null; runner_status: string | null; reported_at: string | null } | null,
  now: Date = new Date(),
): SendReadiness {
  if (!state || !state.reported_at) {
    return { ready: false, reason: 'This account\'s notebook has not reported its inbox yet. It needs agent 1.32.0 or newer.' }
  }
  if (!state.capable) {
    const known = state.error_code ? CAPABILITY_REASONS[state.error_code] : null
    return { ready: false, reason: known ?? `Sending is unavailable on this notebook${state.error_code ? ` (${state.error_code})` : ''}.` }
  }
  const age = (now.valueOf() - new Date(state.reported_at).valueOf()) / 60_000
  if (age > INBOX_STALE_REPORT_MINUTES) {
    return { ready: false, reason: `The notebook last reported ${Math.round(age)} minutes ago. Messages are accepted again once it is back online.` }
  }
  return {
    ready: true,
    note: state.runner_status === 'Idle'
      ? 'Linked Helper\'s runner is idle: a message goes out only while the runner is running.'
      : null,
  }
}

export type PendingTone = 'accent' | 'warning' | 'danger' | 'neutral'
export interface PendingStatus { label: string; tone: PendingTone; overdue: boolean }

/** The state of a chat's pending messages, from LH's own task row. */
export function pendingStatus(
  pending: { task_status: string | null; task_start_at: string | null; last_error: string | null },
  now: Date = new Date(),
): PendingStatus {
  if (pending.task_status === 'failed') return { label: 'Sending failed', tone: 'danger', overdue: false }
  if (pending.task_status === 'unscheduled') return { label: 'Paused', tone: 'neutral', overdue: false }
  if (pending.task_status === 'scheduled') {
    if (!pending.task_start_at) return { label: 'Scheduled', tone: 'accent', overdue: false }
    const overdue = new Date(pending.task_start_at).valueOf() < now.valueOf() - 5 * 60_000
    return overdue
      ? { label: 'Overdue', tone: 'warning', overdue: true }
      : { label: 'Scheduled', tone: 'accent', overdue: false }
  }
  return { label: 'Waiting in Linked Helper', tone: 'neutral', overdue: false }
}

/**
 * Whether a pending message may be changed from here.
 *
 * Locked while a change for the chat is still on its way to LH (one at a
 * time), and inside the last minute before a scheduled send — LH may already
 * be typing it. The agent enforces the same minute; this only saves the click.
 */
export function pendingLock(
  pending: { task_status: string | null; task_start_at: string | null },
  jobs: readonly Pick<InboxJob, 'status'>[],
  now: Date = new Date(),
): string | null {
  if (jobs.some((job) => job.status === 'queued' || job.status === 'claimed')) {
    return 'A change for this chat is being applied in Linked Helper.'
  }
  if (pending.task_status === 'scheduled' && pending.task_start_at) {
    const seconds = (new Date(pending.task_start_at).valueOf() - now.valueOf()) / 1000
    if (seconds > 0 && seconds <= INBOX_BUSY_GUARD_SECONDS) return 'This message is about to be sent.'
  }
  return null
}

const JOB_VERBS: Record<InboxJobAction, string> = {
  schedule: 'New message',
  reschedule: 'Change of time',
  unschedule: 'Pause',
  edit: 'Edit',
  cancel_message: 'Cancellation',
  cancel_chat: 'Cancellation of all messages',
}

const JOB_ERRORS: Record<string, string> = {
  ALREADY_SENT: 'the message had already been sent or removed',
  NOT_APPLIED_IN_TIME: 'the notebook was offline or Linked Helper stayed busy for 12 hours',
  LH_TASK_BUSY: 'Linked Helper is sending this chat',
  LH_RUNNER_BUSY: 'Linked Helper\'s runner is busy; the message is scheduled once it is idle',
  CHAT_MISMATCH: 'the chat no longer matches this lead in Linked Helper',
  READBACK_TASK_MISMATCH: 'Linked Helper did not store the send time as asked',
  READBACK_PENDING_MISSING: 'Linked Helper did not keep the message',
  READBACK_TEXT_MISMATCH: 'Linked Helper stored a different text',
  CDP_ENDPOINT_UNREACHABLE: 'Linked Helper is not running on the notebook',
  LH_CALL_FAILED: 'Linked Helper rejected the change; check the chat in Linked Helper',
  READBACK_PENDING_REMAINS: 'Linked Helper still holds the message',
  EMPTY_TEXT: 'the message was empty',
}

export interface JobLine { text: string; tone: PendingTone; open: boolean }

/** One job as one line of plain status. Returns null for a job that needs no
 *  line of its own — a new message that is now simply pending or sent shows as
 *  the pending bubble or the message itself. */
export function jobLine(job: InboxJob): JobLine | null {
  const verb = job.origin === 'auto_hold' ? 'Paused because the lead replied' : JOB_VERBS[job.action]
  const reason = job.error_code ? (JOB_ERRORS[job.error_code] ?? job.error_code) : null
  if (job.status === 'queued') {
    return { text: `${verb} · waiting for the notebook${reason ? ` (${reason})` : ''}`, tone: 'neutral', open: true }
  }
  if (job.status === 'claimed') return { text: `${verb} · being applied in Linked Helper`, tone: 'neutral', open: true }
  if (job.status === 'failed') return { text: `${verb} was not applied: ${reason ?? 'unknown error'}`, tone: 'danger', open: false }
  if (job.status === 'applied' && job.action === 'schedule' && job.left_queue) {
    return { text: 'Message left Linked Helper\'s queue · not seen in the thread yet', tone: 'warning', open: false }
  }
  if (job.status === 'applied' && job.origin === 'auto_hold') {
    return { text: 'Sending was paused because the lead replied first', tone: 'warning', open: false }
  }
  return null
}

/** Jobs worth a line, newest first, at most `limit`: every open or failed one,
 *  and recent warnings. Failures older than a day stop being news. */
export function visibleJobLines(jobs: readonly InboxJob[], now: Date = new Date(), limit = 4): { job: InboxJob; line: JobLine }[] {
  const out: { job: InboxJob; line: JobLine }[] = []
  for (const job of jobs) {
    const line = jobLine(job)
    if (!line) continue
    const age = now.valueOf() - new Date(job.finished_at ?? job.created_at).valueOf()
    if (!line.open && age > 24 * 3_600_000) continue
    out.push({ job, line })
    if (out.length >= limit) break
  }
  return out
}

// ---------------------------------------------------------------------------
// The send time, on the team's working clock
// ---------------------------------------------------------------------------

function zoneOffsetMs(instant: number): number {
  const parts = Object.fromEntries(new Intl.DateTimeFormat('en-GB', {
    timeZone: BUSINESS_TIME_ZONE, hourCycle: 'h23',
    year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit',
  }).formatToParts(new Date(instant)).map((part) => [part.type, part.value]))
  const wall = Date.UTC(Number(parts.year), Number(parts.month) - 1, Number(parts.day), Number(parts.hour), Number(parts.minute), Number(parts.second))
  return wall - Math.floor(instant / 1000) * 1000
}

/**
 * A `datetime-local` value read as Madrid wall-clock time → a UTC ISO instant.
 *
 * The field is labelled Madrid, like every operational time in the dashboard,
 * so the value must not be read on the browser's own clock. The offset is
 * resolved twice so a time just after a DST change lands on the right side.
 */
export function madridInputToIso(value: string): string | null {
  const match = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})$/.exec(value)
  if (!match) return null
  const wall = Date.UTC(Number(match[1]), Number(match[2]) - 1, Number(match[3]), Number(match[4]), Number(match[5]))
  let instant = wall - zoneOffsetMs(wall)
  instant = wall - zoneOffsetMs(instant)
  return Number.isNaN(instant) ? null : new Date(instant).toISOString()
}

/** A UTC instant as the `datetime-local` value for Madrid wall-clock time. */
export function isoToMadridInput(value: string | Date): string {
  const instant = typeof value === 'string' ? new Date(value).valueOf() : value.valueOf()
  return new Date(instant + zoneOffsetMs(instant)).toISOString().slice(0, 16)
}

/** The picker's default: the next full hour at least 30 minutes away. */
export function defaultSendTime(now: Date = new Date()): string {
  const next = new Date(Math.ceil((now.valueOf() + 30 * 60_000) / 3_600_000) * 3_600_000)
  return isoToMadridInput(next)
}

/** Validate what the composer is about to queue. Returns the error, or null. */
export function composerError(text: string, sendAt: string | null, now: Date = new Date()): string | null {
  const body = text.trim()
  if (!body) return 'Write a message first.'
  if (body.length > INBOX_MAX_BODY) return `A LinkedIn message can hold ${INBOX_MAX_BODY.toLocaleString('en-GB')} characters; this one has ${body.length.toLocaleString('en-GB')}.`
  if (sendAt !== null) {
    const iso = madridInputToIso(sendAt)
    if (!iso) return 'Pick a date and time.'
    if (new Date(iso).valueOf() <= now.valueOf()) return 'Pick a time in the future, or send now.'
  }
  return null
}

export function linkedInThreadUrl(threadId: string | null): string | null {
  return threadId ? `https://www.linkedin.com/messaging/thread/${encodeURIComponent(threadId)}/` : null
}
