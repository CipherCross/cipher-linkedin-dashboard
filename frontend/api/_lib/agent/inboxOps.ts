/**
 * The machine half of the dashboard inbox (ledger step 032).
 *
 * Three operations on `/api/import`, all under the notebook's own credential:
 *
 * - `agent.inboxState` — what Linked Helper holds right now: whether this build
 *   can take message jobs, LH's chat per thread, the FULL set of pending
 *   (written, not yet sent) messages, and optionally the recent messages of the
 *   chats in flight so a sent message shows up without waiting for the next
 *   30-minute sync.
 * - `agent.messageClaim` — lease the next queued job for this notebook.
 * - `agent.messageState` — report what the agent did with a claimed job, after
 *   it read the result back from lh.db.
 *
 * Nothing here accepts an instance id from the caller: every statement is
 * scoped to `machine_actor_instance()` by step 032's policies, and the handler
 * passes the authenticated instance where a statement needs it as a value.
 */

import { DataStoreContractError } from '../data/contracts.js'
import { sqlStateOf } from '../data/errorCause.js'
import { MACHINE_COMMANDS } from '../data/operations/agentIngest.js'
import {
  INBOX_AGENT_STATES,
  INBOX_MAX_BODY,
  MACHINE_INBOX_COMMANDS,
  type InboxJobRow,
  type PendingSnapshotResult,
} from '../data/operations/inbox.js'
import { IngestRequestError, parseMessageRow } from './ingest.js'
import { authenticateMachine } from './machineAuth.js'
import type { MachineApiDeps } from './machineOps.js'

export const AGENT_INBOX_STATE_OP = 'agent.inboxState'
export const AGENT_MESSAGE_CLAIM_OP = 'agent.messageClaim'
export const AGENT_MESSAGE_STATE_OP = 'agent.messageState'
export const AGENT_INBOX_OPS: readonly string[] = [
  AGENT_INBOX_STATE_OP, AGENT_MESSAGE_CLAIM_OP, AGENT_MESSAGE_STATE_OP,
]

/** One request's caps. The agent restates them and chunks `chats` under them. */
export const INBOX_STATE_MAX_BYTES = 2_000_000
export const INBOX_STATE_MAX_CHATS = 5_000
export const INBOX_STATE_MAX_PENDING = 2_000
export const INBOX_STATE_MAX_MESSAGES = 2_000
/** Long enough for one CDP round trip and a read-back; short enough that a
 *  crashed agent's job is picked up again within two runs. */
export const INBOX_JOB_LEASE_SECONDS = 180

const json = (body: unknown, status = 200): Response =>
  new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json', 'cache-control': 'no-store' },
  })

function bad(message: string): never {
  throw new IngestRequestError(400, message)
}

function errorLabel(error: unknown): string {
  const label = error instanceof DataStoreContractError ? error.code : error instanceof Error ? error.name : 'unknown'
  const sqlstate = sqlStateOf(error)
  return sqlstate ? `${label}_SQLSTATE_${sqlstate}` : label
}

function rows(value: unknown, field: string, max: number): readonly Record<string, unknown>[] {
  if (value === null || value === undefined) return []
  if (!Array.isArray(value)) bad(`${field} must be an array`)
  if (value.length > max) bad(`${field} must hold at most ${max} rows`)
  return value.map((entry, index) => {
    if (!entry || typeof entry !== 'object' || Array.isArray(entry)) bad(`${field}[${index}] must be an object`)
    return entry as Record<string, unknown>
  })
}

/** LH ids are SQLite rowids: positive, integral, and never trusted as text. */
function id(value: unknown, field: string): number {
  const parsed = typeof value === 'number' ? value : typeof value === 'string' && /^\d+$/.test(value) ? Number(value) : NaN
  if (!Number.isSafeInteger(parsed) || parsed < 1) bad(`${field} must be a positive integer`)
  return parsed
}

function optionalId(value: unknown, field: string): number | null {
  return value === null || value === undefined || value === '' ? null : id(value, field)
}

function text(value: unknown, field: string, max: number, required = false): string | null {
  if (value === null || value === undefined || value === '') {
    if (required) bad(`${field} is required`)
    return null
  }
  if (typeof value !== 'string') bad(`${field} must be a string`)
  const trimmed = value.trim()
  if (!trimmed) {
    if (required) bad(`${field} is required`)
    return null
  }
  return trimmed.length > max ? trimmed.slice(0, max) : trimmed
}

function instant(value: unknown, field: string, required = false): string | null {
  if (value === null || value === undefined || value === '') {
    if (required) bad(`${field} is required`)
    return null
  }
  if (typeof value !== 'string') bad(`${field} must be an ISO-8601 instant`)
  const parsed = new Date(value)
  if (Number.isNaN(parsed.valueOf())) bad(`${field} must be an ISO-8601 instant`)
  return parsed.toISOString()
}

export interface InboxStatePayload {
  readonly capable: boolean
  readonly errorCode: string
  readonly capabilityJson: string
  readonly runnerStatus: string
  readonly liAccountId: string
  readonly ownerPersonId: string
  readonly agentVersion: string
  readonly fullChats: boolean
  readonly chats: readonly Record<string, unknown>[]
  /** `null` = the agent could not read LH's pending messages; keep the mirror. */
  readonly pending: readonly Record<string, unknown>[] | null
  readonly messages: readonly unknown[]
}

/**
 * Validate one `agent.inboxState` body, or throw `IngestRequestError(400)`.
 *
 * `pending` is the one field where absent and empty mean different things, so
 * it is the one field that is not defaulted: `[]` says "LH holds no pending
 * message" and marks every mirrored row gone; a missing or null `pending` says
 * "I could not read them" and changes nothing.
 */
export function parseInboxStatePayload(body: Record<string, unknown>): InboxStatePayload {
  const capability = body.capability && typeof body.capability === 'object' && !Array.isArray(body.capability)
    ? body.capability as Record<string, unknown> : bad('capability must be an object')
  if (typeof capability.capable !== 'boolean') bad('capability.capable must be a boolean')
  const methods = capability.methods && typeof capability.methods === 'object' && !Array.isArray(capability.methods)
    ? capability.methods as Record<string, unknown> : {}
  const capabilityJson = JSON.stringify(Object.fromEntries(
    Object.entries(methods).slice(0, 40).map(([name, value]) => [name.slice(0, 80), value === true]),
  ))

  const chats = rows(body.chats, 'chats', INBOX_STATE_MAX_CHATS).map((row, index) => ({
    chat_id: id(row.chat_id, `chats[${index}].chat_id`),
    profile_url: text(row.profile_url, `chats[${index}].profile_url`, 500, true),
    lead_person_id: id(row.lead_person_id, `chats[${index}].lead_person_id`),
    platform: text(row.platform, `chats[${index}].platform`, 40),
    li_thread_id: text(row.li_thread_id, `chats[${index}].li_thread_id`, 300),
    last_message_at: instant(row.last_message_at, `chats[${index}].last_message_at`),
    lh_last_checked_at: instant(row.lh_last_checked_at, `chats[${index}].lh_last_checked_at`),
  }))

  const pending = body.pending === null || body.pending === undefined
    ? null
    : rows(body.pending, 'pending', INBOX_STATE_MAX_PENDING).map((row, index) => ({
        pending_id: id(row.pending_id, `pending[${index}].pending_id`),
        chat_id: id(row.chat_id, `pending[${index}].chat_id`),
        body: (typeof row.body === 'string' ? row.body : bad(`pending[${index}].body must be a string`)).slice(0, INBOX_MAX_BODY),
        prev_pending_id: optionalId(row.prev_pending_id, `pending[${index}].prev_pending_id`),
        lh_created_at: instant(row.lh_created_at, `pending[${index}].lh_created_at`, true),
        lh_updated_at: instant(row.lh_updated_at, `pending[${index}].lh_updated_at`),
        task_id: optionalId(row.task_id, `pending[${index}].task_id`),
        task_status: text(row.task_status, `pending[${index}].task_status`, 40),
        task_start_at: instant(row.task_start_at, `pending[${index}].task_start_at`),
        last_error: text(row.last_error, `pending[${index}].last_error`, 2_000),
      }))

  const rawMessages = body.messages === null || body.messages === undefined ? [] : body.messages
  if (!Array.isArray(rawMessages)) bad('messages must be an array')
  if (rawMessages.length > INBOX_STATE_MAX_MESSAGES) bad(`messages must hold at most ${INBOX_STATE_MAX_MESSAGES} rows`)

  return {
    capable: capability.capable as boolean,
    errorCode: text(capability.error_code, 'capability.error_code', 120) ?? '',
    capabilityJson,
    runnerStatus: text(capability.runner_status, 'capability.runner_status', 80) ?? '',
    liAccountId: String(optionalId(capability.li_account_id, 'capability.li_account_id') ?? ''),
    ownerPersonId: String(optionalId(capability.owner_person_id, 'capability.owner_person_id') ?? ''),
    agentVersion: text(body.agent_version, 'agent_version', 40) ?? '',
    fullChats: body.full_chats === true,
    chats,
    pending,
    // No campaign attribution on this path. The agent's chat-to-campaign guess
    // can name a campaign the dashboard never received (one the sync excludes,
    // such as the conversation tracker's), and `messages.campaign_id` is a
    // foreign key: one such row failed notebook-1's whole snapshot. The upsert
    // COALESCEs the column, so NULL here never erases what a sync attributed.
    messages: rawMessages.map(parseMessageRow).map((row) => ({ ...row, campaign_id: null })),
  }
}

async function readBody(request: Request, maxBytes: number): Promise<Record<string, unknown> | Response> {
  const declared = Number(request.headers.get('content-length') ?? 0)
  if (Number.isFinite(declared) && declared > maxBytes) return json({ error: 'request body is too large' }, 413)
  let raw: string
  try {
    raw = await request.text()
  } catch {
    return json({ error: 'request body could not be read' }, 400)
  }
  if (raw.length > maxBytes) return json({ error: 'request body is too large' }, 413)
  try {
    const parsed: unknown = raw === '' ? {} : JSON.parse(raw)
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return json({ error: 'JSON body must be an object' }, 400)
    return parsed as Record<string, unknown>
  } catch {
    return json({ error: 'invalid JSON body' }, 400)
  }
}

export function createAgentInboxHandler(
  deps: MachineApiDeps,
  operation: string,
): (request: Request) => Promise<Response> {
  return async (request) => {
    if (request.method.toUpperCase() !== 'POST') return json({ error: `${request.method} is not allowed` }, 405)
    let authenticated
    try {
      authenticated = await authenticateMachine(request, deps, operation)
    } catch (error) {
      console.error(`machine ${operation} authentication failed`, errorLabel(error))
      return json({ error: 'machine authentication failed' }, 500)
    }
    if (authenticated.response) return authenticated.response
    const { principal } = authenticated

    const body = await readBody(request, operation === AGENT_INBOX_STATE_OP ? INBOX_STATE_MAX_BYTES : 64_000)
    if (body instanceof Response) return body

    try {
      if (operation === AGENT_INBOX_STATE_OP) {
        const payload = parseInboxStatePayload(body)
        const result = await principal.store.transaction(principal.actor, async (transaction) => {
          await transaction.execute<number>({
            operation: MACHINE_INBOX_COMMANDS.reportState,
            params: {
              instanceId: principal.instanceId, capable: payload.capable, errorCode: payload.errorCode,
              capabilityJson: payload.capabilityJson, runnerStatus: payload.runnerStatus,
              liAccountId: payload.liAccountId, ownerPersonId: payload.ownerPersonId,
              agentVersion: payload.agentVersion, fullChats: payload.fullChats,
            },
          })
          const chats = payload.chats.length
            ? await transaction.execute<number>({
                operation: MACHINE_INBOX_COMMANDS.upsertChats,
                params: { instanceId: principal.instanceId, rows: JSON.stringify(payload.chats) },
              })
            : 0
          const pending = payload.pending === null
            ? null
            : await transaction.execute<PendingSnapshotResult>({
                operation: MACHINE_INBOX_COMMANDS.applyPendingSnapshot,
                params: { instanceId: principal.instanceId, rows: JSON.stringify(payload.pending) },
              })
          const messages = payload.messages.length
            ? await transaction.execute<number>({
                operation: MACHINE_COMMANDS.upsertMessages,
                params: { instanceId: principal.instanceId, rows: JSON.stringify(payload.messages) },
              })
            : 0
          // After the snapshot and the messages, in that order: both statements
          // below decide from what the two above just wrote.
          const sent = await transaction.execute<number>({ operation: MACHINE_INBOX_COMMANDS.resolveSent })
          const held = await transaction.execute<number>({ operation: MACHINE_INBOX_COMMANDS.autoHold })
          return { chats, pending, messages, sent, held }
        })
        return json({ ok: true, instance_id: principal.instanceId, ...result })
      }

      if (operation === AGENT_MESSAGE_CLAIM_OP) {
        const job = await principal.store.transaction(principal.actor, (transaction) =>
          transaction.execute<InboxJobRow | null>({
            operation: MACHINE_INBOX_COMMANDS.claimJob,
            params: { credentialId: principal.credentialId, leaseSeconds: INBOX_JOB_LEASE_SECONDS },
          }))
        return json({ ok: true, job })
      }

      if (operation === AGENT_MESSAGE_STATE_OP) {
        const jobId = text(body.job_id, 'job_id', 80, true) ?? ''
        const generation = Number(body.claim_generation)
        const status = text(body.status, 'status', 20, true) ?? ''
        if (!/^[0-9a-f-]{36}$/i.test(jobId) || !Number.isInteger(generation) || generation < 1) {
          return json({ error: 'job_id and claim_generation are required' }, 400)
        }
        if (!(INBOX_AGENT_STATES as readonly string[]).includes(status)) {
          return json({ error: `status must be one of ${INBOX_AGENT_STATES.join(', ')}` }, 400)
        }
        const params = {
          jobId, generation, status,
          errorCode: text(body.error_code, 'error_code', 120) ?? '',
          errorDetail: text(body.error_detail, 'error_detail', 2_000) ?? '',
          pendingId: String(optionalId(body.pending_message_id, 'pending_message_id') ?? ''),
          pendingCreatedAt: instant(body.pending_created_at, 'pending_created_at') ?? '',
          startAt: instant(body.start_at, 'start_at') ?? '',
        }
        const count = await principal.store.transaction(principal.actor, async (transaction) => {
          const updated = await transaction.execute<number>({ operation: MACHINE_INBOX_COMMANDS.setJobState, params })
          if (updated === 1) {
            await transaction.execute<number>({ operation: MACHINE_INBOX_COMMANDS.settleCancelled, params: { jobId } })
          }
          return updated
        })
        return count === 1 ? json({ ok: true }) : json({ error: 'stale or expired message claim' }, 409)
      }

      return json({ error: 'unknown inbox operation' }, 400)
    } catch (error) {
      const refused = error instanceof IngestRequestError
      if (!refused) console.error(`machine ${operation} failed`, errorLabel(error))
      if (operation === AGENT_INBOX_STATE_OP) {
        // The snapshot rolled back whole. Leave the reason where it can be
        // read: a validation message names a field, never a value, and a store
        // failure is its code and SQLSTATE.
        const code = `SNAPSHOT_${refused ? `REJECTED: ${error.message}` : `FAILED: ${errorLabel(error)}`}`
        await principal.store.transaction(principal.actor, (transaction) =>
          transaction.execute<number>({
            operation: MACHINE_INBOX_COMMANDS.recordSnapshotError,
            params: { instanceId: principal.instanceId, errorCode: code },
          })).catch(() => undefined)
      }
      if (refused) return json({ error: error.message }, 400)
      return json({ error: 'the inbox operation failed' }, 502)
    }
  }
}
