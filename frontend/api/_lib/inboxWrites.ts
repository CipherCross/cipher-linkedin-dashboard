/**
 * A team member's two inbox writes, served as `/api/pipeline` actions because
 * the deployment is at its function limit.
 *
 * - `inbox_queue_job`: queue ONE change for one Linked Helper chat — a new
 *   message (optionally with a send time), a new time, a pause, an edit, or a
 *   cancellation. Nothing is sent from here. The notebook's agent claims the
 *   job and applies it through Linked Helper; the thread shows where it stands.
 * - `inbox_withdraw_job`: take back a job the agent has not claimed yet.
 *
 * Any active member may write: answering leads is the SDR's job, not an admin
 * task. The database re-checks the actor (step 032's policies): a job is
 * inserted in the member's own name or not at all.
 */

import { AuthorizationError, authorizationResponse } from './auth.js'
import { sqlStateOf } from './data/errorCause.js'
import { DataStoreContractError, type DataStoreTransaction } from './data/contracts.js'
import {
  INBOX_COMMANDS,
  INBOX_JOB_ACTIONS,
  INBOX_MAX_BODY,
  PIPELINE_WRITE_OPERATIONS,
  type CreatedInboxJob,
  type InboxJobAction,
} from './data/operations/index.js'
import { neonWriter, type NeonWriteDeps, type NeonWriter } from './neonWrites.js'

export const INBOX_ACTIONS = new Set(['inbox_queue_job', 'inbox_withdraw_job'])

/** A send time further out than this is a typo, not a plan. */
export const INBOX_MAX_SCHEDULE_DAYS = 90

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json', 'cache-control': 'no-store' },
  })

function safeErrorLabel(error: unknown): string {
  const sqlState = sqlStateOf(error)
  const suffix = sqlState ? ` sqlstate=${sqlState}` : ''
  if (error instanceof DataStoreContractError) return `${error.name}(${error.code})${suffix}`
  if (error instanceof Error) return `${error.name}${suffix}`
  return 'UnknownError'
}

function storeFailure(error: unknown, what: string): Response {
  const denial = authorizationResponse(error)
  if (denial) return denial
  console.error(`Inbox write failed (${what}):`, safeErrorLabel(error))
  return json({ error: `Could not ${what}` }, 500)
}

async function actorName(transaction: DataStoreTransaction): Promise<string> {
  const page = await transaction.query<{ name: string | null }>({
    operation: PIPELINE_WRITE_OPERATIONS.actorDisplayName,
    params: { actorId: transaction.actor.actorId },
    page: { limit: 1 },
  })
  const name = page.items[0]?.name
  if (!name) throw new AuthorizationError(403, 'Your account is not an active team member')
  return name
}

export interface InboxJobInput {
  readonly instanceId: string
  readonly chatId: number
  readonly action: InboxJobAction
  readonly body: string
  readonly startAt: string
  readonly pendingId: string
  readonly holdOnReply: boolean
}

export type InboxJobValidation =
  | { readonly ok: true; readonly input: InboxJobInput }
  | { readonly ok: false; readonly error: string }

function positiveInteger(value: unknown): number | null {
  const parsed = typeof value === 'number' ? value : typeof value === 'string' && /^\d+$/.test(value) ? Number(value) : NaN
  return Number.isSafeInteger(parsed) && parsed > 0 ? parsed : null
}

/**
 * Validate one queue request. Pure, so the rules are testable without a store.
 *
 * `now` is a parameter because two of the rules are about time: a send time in
 * the past means "now" (an SDR who picked 14:00 at 14:01 wants it sent, not
 * refused), and one beyond `INBOX_MAX_SCHEDULE_DAYS` is refused.
 */
export function validateInboxJob(payload: Record<string, unknown>, now: Date = new Date()): InboxJobValidation {
  const instanceId = typeof payload.instance_id === 'string' ? payload.instance_id.trim() : ''
  if (!instanceId || instanceId.length > 200) return { ok: false, error: 'instance_id (string) is required' }
  const chatId = positiveInteger(payload.chat_id)
  if (chatId === null) return { ok: false, error: 'chat_id must be a positive integer' }
  const action = payload.op
  if (typeof action !== 'string' || !(INBOX_JOB_ACTIONS as readonly string[]).includes(action)) {
    return { ok: false, error: `op must be one of ${INBOX_JOB_ACTIONS.join(', ')}` }
  }
  const op = action as InboxJobAction

  const writesText = op === 'schedule' || op === 'edit'
  let body = ''
  if (writesText) {
    if (typeof payload.text !== 'string' || payload.text.trim() === '') {
      return { ok: false, error: 'text is required and must not be empty' }
    }
    body = payload.text.trim()
    if (body.length > INBOX_MAX_BODY) {
      return { ok: false, error: `text must be at most ${INBOX_MAX_BODY} characters` }
    }
  } else if (payload.text !== undefined && payload.text !== null && payload.text !== '') {
    return { ok: false, error: `${op} does not accept text` }
  }

  const takesTime = op === 'schedule' || op === 'reschedule' || op === 'edit'
  let startAt = ''
  if (payload.start_at !== undefined && payload.start_at !== null && payload.start_at !== '') {
    if (!takesTime) return { ok: false, error: `${op} does not accept start_at` }
    if (typeof payload.start_at !== 'string') return { ok: false, error: 'start_at must be an ISO-8601 instant' }
    const parsed = new Date(payload.start_at)
    if (Number.isNaN(parsed.valueOf())) return { ok: false, error: 'start_at must be an ISO-8601 instant' }
    if (parsed.valueOf() > now.valueOf() + INBOX_MAX_SCHEDULE_DAYS * 86_400_000) {
      return { ok: false, error: `start_at must be within ${INBOX_MAX_SCHEDULE_DAYS} days` }
    }
    startAt = (parsed.valueOf() < now.valueOf() ? now : parsed).toISOString()
  }

  const needsPending = op === 'edit' || op === 'cancel_message'
  let pendingId = ''
  if (payload.pending_message_id !== undefined && payload.pending_message_id !== null && payload.pending_message_id !== '') {
    if (!needsPending) return { ok: false, error: `${op} does not accept pending_message_id` }
    const parsed = positiveInteger(payload.pending_message_id)
    if (parsed === null) return { ok: false, error: 'pending_message_id must be a positive integer' }
    pendingId = String(parsed)
  } else if (needsPending) {
    return { ok: false, error: `${op} requires pending_message_id` }
  }

  if (payload.hold_on_reply !== undefined && typeof payload.hold_on_reply !== 'boolean') {
    return { ok: false, error: 'hold_on_reply must be a boolean' }
  }

  return {
    ok: true,
    input: { instanceId, chatId, action: op, body, startAt, pendingId, holdOnReply: payload.hold_on_reply !== false },
  }
}

export async function handleInboxAction(
  request: Request,
  payload: Record<string, unknown>,
  deps: NeonWriteDeps = {},
): Promise<Response> {
  if (payload.action === 'inbox_withdraw_job') {
    const jobId = typeof payload.job_id === 'string' ? payload.job_id.trim() : ''
    if (!UUID.test(jobId)) return json({ error: 'job_id (uuid) is required' }, 400)
    let writer: NeonWriter
    try {
      writer = await neonWriter(request, deps)
    } catch (error) {
      return storeFailure(error, 'verify team access')
    }
    try {
      const count = await writer.store.transaction(writer.actor, (transaction) =>
        transaction.execute<number>({ operation: INBOX_COMMANDS.withdrawJob, params: { jobId } }))
      if (count !== 1) {
        return json({ error: 'The notebook has already picked this change up, so it cannot be withdrawn.', code: 'JOB_NOT_QUEUED' }, 409)
      }
      return json({ ok: true, job_id: jobId })
    } catch (error) {
      return storeFailure(error, 'withdraw the change')
    }
  }

  const validation = validateInboxJob(payload)
  if (!validation.ok) return json({ error: validation.error }, 400)
  const { input } = validation

  let writer: NeonWriter
  try {
    writer = await neonWriter(request, deps)
  } catch (error) {
    return storeFailure(error, 'verify team access')
  }

  try {
    return await writer.store.transaction(writer.actor, async (transaction) => {
      const author = await actorName(transaction)
      const job = await transaction.execute<CreatedInboxJob | null>({
        operation: INBOX_COMMANDS.createJob,
        params: { ...input, actorName: author.slice(0, 120) },
      })
      if (!job) {
        return json({
          error: 'This chat cannot take that change right now: the notebook is not ready to send, or the message is no longer waiting in Linked Helper.',
          code: 'CHAT_NOT_READY',
        }, 409)
      }
      return json({ ok: true, job })
    })
  } catch (error) {
    // `lh_message_jobs_one_open_per_chat`: a previous change for this chat is
    // still queued or being applied.
    if (sqlStateOf(error) === '23505') {
      return json({
        error: 'A previous change for this chat is still being applied. Try again in a minute.',
        code: 'CHAT_BUSY',
      }, 409)
    }
    return storeFailure(error, 'queue the message')
  }
}
