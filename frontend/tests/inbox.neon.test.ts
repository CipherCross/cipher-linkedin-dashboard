/**
 * The dashboard inbox (ledger step 032) against a real PostgreSQL.
 *
 * Offline tests can prove the handlers validate; only a database can prove the
 * statements parse, the policies scope a notebook to itself, the open-job index
 * refuses a second change, and a "sent" job really needs both halves of its
 * evidence. This file drives one conversation through its whole life with the
 * real machine handlers and the real application registry.
 *
 * It needs step 032 applied and both `NEON_DATABASE_URL` and
 * `NEON_MACHINE_DATABASE_URL`; without the machine credential it is skipped.
 *
 * Residue: step 032 grants no DELETE, so every run leaves its chats, pending
 * rows and jobs behind under a per-run instance id. Every assertion below is
 * scoped to that id, so a second run on the same database passes like the first.
 */

import pg from 'pg'
import { afterAll, beforeAll, describe, expect, it } from 'vitest'

import { formatAgentToken, generateAgentSecret, hashAgentSecret } from '../api/_lib/agent/credentials.js'
import {
  AGENT_INBOX_STATE_OP,
  AGENT_MESSAGE_CLAIM_OP,
  AGENT_MESSAGE_STATE_OP,
  createAgentInboxHandler,
} from '../api/_lib/agent/inboxOps.js'
import { sqlStateOf } from '../api/_lib/data/errorCause.js'
import { machineActor } from '../api/_lib/data/machineStore.js'
import { NeonDataStore } from '../api/_lib/data/neon.js'
import {
  NEON_MACHINE_DATABASE_URL_ENV,
  readNeonDirectConnectionString,
} from '../api/_lib/data/neonConfig.js'
import {
  INBOX_COMMANDS,
  INBOX_OPERATIONS,
  MACHINE_COMMANDS,
  buildApplicationRegistry,
  buildMachineRegistry,
  type CreatedInboxJob,
  type InboxAccountRow,
  type InboxChatRow,
  type InboxThreadRow,
} from '../api/_lib/data/operations/index.js'
import { CONTRACT_ACTORS } from './support/dataStoreContract'
import { NeonFixtureClient } from './support/neonContractHarness'

const TENANT = 'inbox-tenant'
const RUN = Math.random().toString(36).slice(2, 8)
const INSTANCE = `inbox-${RUN}`
const OTHER_INSTANCE = `inbox-other-${RUN}`
const PROFILE = `https://www.linkedin.com/in/inbox-${RUN}-tiara`
const CHAT_ID = 1551
const LEAD_PERSON_ID = 4711
const TEXT = "Okay. It's because the timing is off…"
const T1 = '2026-11-27T12:40:00.000Z'
const T2 = '2026-11-27T13:10:00.000Z'

const machineUrl = (process.env[NEON_MACHINE_DATABASE_URL_ENV] ?? '').trim()
const hasMachineCredential = Boolean(machineUrl)
const member = CONTRACT_ACTORS.activeMember

const fixtures = new NeonFixtureClient(hasMachineCredential ? readNeonDirectConnectionString() : 'postgres://unused')

let machineStore: NeonDataStore
let appStore: NeonDataStore
let token: string
let otherToken: string
let credentialId: string

async function issueCredential(instanceId: string, secret: string): Promise<string> {
  return fixtures.asActor(CONTRACT_ACTORS.activeAdmin.actorId, async (client) => {
    const result = await client.query(
      'SELECT id::text AS id FROM public.agent_credential_issue($1, $2, $3, $4, $5::timestamptz)',
      [TENANT, instanceId, 'inbox fixture', hashAgentSecret(secret), null],
    )
    return String(result.rows[0].id)
  })
}

async function call(op: string, bearer: string, body: unknown): Promise<{ status: number; body: Record<string, unknown> }> {
  const handler = createAgentInboxHandler({ store: machineStore, tenantId: TENANT }, op)
  const response = await handler(new Request(`https://dashboard.invalid/api/import?op=${op}`, {
    method: 'POST',
    headers: { authorization: `Bearer ${bearer}`, 'content-type': 'application/json' },
    body: JSON.stringify(body),
  }))
  return { status: response.status, body: await response.json() as Record<string, unknown> }
}

const CAPABLE = { capable: true, error_code: null, methods: { scheduleChats: true }, runner_status: 'Idle', li_account_id: 1, owner_person_id: 46 }
const CHAT = {
  chat_id: CHAT_ID, profile_url: PROFILE, lead_person_id: LEAD_PERSON_ID, platform: 'linkedin',
  li_thread_id: '2-abc==', last_message_at: '2026-11-27T12:30:00Z', lh_last_checked_at: '2026-11-27T12:35:00Z',
}
const message = (direction: 'in' | 'out', body: string, sentAt: string, id: string) => ({
  // A campaign the dashboard never received: the snapshot must not fail on it.
  campaign_id: `${INSTANCE}:999`, profile_url: PROFILE, direction, body, sent_at: sentAt,
  content_hash: `hash-${id}`, external_id: `li:${RUN}-${id}`, platform: 'linkedin', message_type: 'DEFAULT',
})
const pendingRow = (createdAt: string, overrides: Record<string, unknown> = {}) => ({
  pending_id: 1, chat_id: CHAT_ID, body: TEXT, prev_pending_id: null, lh_created_at: createdAt,
  lh_updated_at: createdAt, task_id: 2, task_status: 'scheduled', task_start_at: '2026-11-28T09:00:00Z',
  last_error: null, ...overrides,
})

function state(overrides: Record<string, unknown> = {}) {
  return call(AGENT_INBOX_STATE_OP, token, { agent_version: '9.9.9', capability: CAPABLE, ...overrides })
}

async function thread(): Promise<InboxThreadRow> {
  const page = await appStore.query<InboxThreadRow>(member, {
    operation: INBOX_OPERATIONS.thread, params: { instanceId: INSTANCE, profileUrl: PROFILE }, page: { limit: 1 },
  })
  return page.items[0]
}

function queue(params: Record<string, string | number | boolean>): Promise<CreatedInboxJob | null> {
  return appStore.transaction(member, (transaction) => transaction.execute<CreatedInboxJob | null>({
    operation: INBOX_COMMANDS.createJob,
    params: {
      instanceId: INSTANCE, chatId: CHAT_ID, action: 'schedule', body: '', startAt: '', pendingId: '',
      holdOnReply: true, actorName: 'Active One', ...params,
    },
  }))
}

async function claim(bearer = token): Promise<Record<string, unknown> | null> {
  const answer = await call(AGENT_MESSAGE_CLAIM_OP, bearer, {})
  expect(answer.status).toBe(200)
  return (answer.body.job as Record<string, unknown> | null) ?? null
}

async function jobStatus(id: string): Promise<string | undefined> {
  return (await thread()).jobs.find((job) => job.id === id)?.status as string | undefined
}

describe.skipIf(!hasMachineCredential)('the dashboard inbox against PostgreSQL (step 032)', () => {
  beforeAll(async () => {
    const secret = generateAgentSecret()
    const otherSecret = generateAgentSecret()
    credentialId = await issueCredential(INSTANCE, secret)
    token = formatAgentToken(credentialId, secret)
    const otherCredentialId = await issueCredential(OTHER_INSTANCE, otherSecret)
    otherToken = formatAgentToken(otherCredentialId, otherSecret)
    machineStore = new NeonDataStore({
      connectionString: machineUrl, operations: buildMachineRegistry(), localRole: 'app_machine',
      statementTimeoutMs: 25_000, maxConnections: 2, applicationName: 'lh2-inbox-suite-machine',
    })
    appStore = new NeonDataStore({
      connectionString: readNeonDirectConnectionString(), operations: buildApplicationRegistry(),
      statementTimeoutMs: 25_000, maxConnections: 2, applicationName: 'lh2-inbox-suite-app',
    })
    for (const [id, cred] of [[INSTANCE, credentialId], [OTHER_INSTANCE, otherCredentialId]] as const) {
      await machineStore.transaction(machineActor(cred, TENANT), (transaction) => transaction.execute<number>({
        operation: MACHINE_COMMANDS.upsertInstance,
        params: { instanceId: id, label: 'Inbox fixture', agentVersion: '9.9.9', accountName: '', accountUrl: '', accountAvatar: '' },
      }))
    }
  })

  afterAll(async () => {
    await fixtures.asActor(CONTRACT_ACTORS.activeAdmin.actorId, (client) =>
      client.query('DELETE FROM public.messages WHERE instance_id = ANY($1)', [[INSTANCE, OTHER_INSTANCE]])).catch(() => undefined)
    await machineStore?.close()
    await appStore?.close()
    await fixtures.end()
  })

  it('takes a snapshot and shows the thread as needing a reply', async () => {
    const answer = await state({
      full_chats: true, chats: [CHAT], pending: [],
      messages: [message('in', 'No', '2026-11-27T12:30:00Z', 'in-1')],
    })
    expect(answer.status).toBe(200)
    expect(answer.body).toMatchObject({ chats: 1, pending: { live: 0, gone: 0 }, messages: 1, sent: 0, held: 0 })

    const accounts = await appStore.query<InboxAccountRow>(member, { operation: INBOX_OPERATIONS.accounts, page: { limit: 100 } })
    expect(accounts.items.find((row) => row.instance_id === INSTANCE)).toMatchObject({
      capable: true, runner_status: 'Idle', chat_count: 1, pending_chats: 0,
    })

    for (const [view, expected] of [['all', 1], ['needs_reply', 1], ['scheduled', 0]] as const) {
      const page = await appStore.query<InboxChatRow>(member, {
        operation: INBOX_OPERATIONS.chats, params: { instanceId: INSTANCE, search: null, view }, page: { limit: 50 },
      })
      expect(page.items.length, view).toBe(expected)
    }
    const searched = await appStore.query<InboxChatRow>(member, {
      operation: INBOX_OPERATIONS.chats, params: { instanceId: INSTANCE, search: `%${RUN}-tiara%`, view: 'all' }, page: { limit: 50 },
    })
    expect(searched.items[0]).toMatchObject({ chat_id: CHAT_ID, latest_direction: 'in', latest_body: 'No', pending_count: 0 })

    const read = await thread()
    expect(read.chat).toMatchObject({ chat_id: CHAT_ID, lead_person_id: LEAD_PERSON_ID })
    expect(read.messages.map((row) => row.body)).toEqual(['No'])
    expect(read.pending).toEqual([])
  })

  it('refuses a malformed snapshot and keeps the mirror when pending is absent', async () => {
    expect((await state({ chats: [{ ...CHAT, chat_id: 'x' }] })).status).toBe(400)
    expect((await state({ pending: [{ pending_id: 1, chat_id: CHAT_ID, body: 'x' }] })).status).toBe(400)
    // A refused snapshot rolled back whole, and says why where it can be read.
    const refused = await appStore.query<InboxAccountRow>(member, { operation: INBOX_OPERATIONS.accounts, page: { limit: 100 } })
    expect(refused.items.find((row) => row.instance_id === INSTANCE)).toMatchObject({
      capable: false, error_code: 'SNAPSHOT_REJECTED: pending[0].lh_created_at is required', chat_count: 1,
    })
    const untouched = await state({})
    expect(untouched.status).toBe(200)
    expect(untouched.body.pending).toBeNull()
    const cleared = await appStore.query<InboxAccountRow>(member, { operation: INBOX_OPERATIONS.accounts, page: { limit: 100 } })
    expect(cleared.items.find((row) => row.instance_id === INSTANCE)).toMatchObject({ capable: true, error_code: null })
  })

  let scheduleJobId = ''

  it('queues one change per chat, and only in the member\'s own name', async () => {
    const job = await queue({ body: TEXT, startAt: '2026-11-28T09:00:00.000Z' })
    expect(job).toMatchObject({ status: 'queued', action: 'schedule' })
    scheduleJobId = job!.id

    const second = await queue({ body: 'second' }).then(() => null, (error: unknown) => sqlStateOf(error))
    expect(second).toBe('23505')

    // A change to the chain needs a live pending message; this chat has none
    // yet, so the statement inserts nothing rather than reaching the index.
    expect(await queue({ action: 'unschedule' })).toBeNull()

    const forged = await fixtures.asActor(member.actorId, (client) => client.query(
      `INSERT INTO public.lh_message_jobs (instance_id, chat_id, profile_url, receiver_person_id, action, body, created_by, created_by_name)
       VALUES ($1, 99, $2, 1, 'schedule', 'x', $3::uuid, 'Somebody else')`,
      [INSTANCE, PROFILE, CONTRACT_ACTORS.activeAdmin.actorId],
    )).then(() => 'inserted', (error: { code?: string }) => error.code)
    expect(forged).toBe('42501')
  })

  it('leases the job to its own notebook only, and records what the agent read back', async () => {
    expect(await claim(otherToken)).toBeNull()
    const job = await claim()
    expect(job).toMatchObject({
      id: scheduleJobId, action: 'schedule', body: TEXT, chat_id: CHAT_ID,
      receiver_person_id: LEAD_PERSON_ID, claim_generation: 1, attempt: 1,
    })
    expect(await claim()).toBeNull()

    const stale = await call(AGENT_MESSAGE_STATE_OP, token, { job_id: scheduleJobId, claim_generation: 7, status: 'applied' })
    expect(stale.status).toBe(409)
    const foreign = await call(AGENT_MESSAGE_STATE_OP, otherToken, { job_id: scheduleJobId, claim_generation: 1, status: 'failed' })
    expect(foreign.status).toBe(409)

    const applied = await call(AGENT_MESSAGE_STATE_OP, token, {
      job_id: scheduleJobId, claim_generation: 1, status: 'applied',
      pending_message_id: 1, pending_created_at: T1, start_at: '2026-11-28T09:00:00.000Z',
    })
    expect(applied.status).toBe(200)

    expect((await state({ pending: [pendingRow(T1)] })).body.pending).toEqual({ live: 1, gone: 0 })
    const read = await thread()
    expect(read.pending).toHaveLength(1)
    expect(read.pending[0]).toMatchObject({ pending_id: 1, task_status: 'scheduled', body: TEXT })
    expect(read.jobs.find((row) => row.id === scheduleJobId)).toMatchObject({ status: 'applied', left_queue: false })
  })

  it('pauses the chat once when the lead replies first', async () => {
    const reply = message('in', 'Actually, tell me more', new Date().toISOString(), 'in-2')
    const first = await state({ pending: [pendingRow(T1)], messages: [reply] })
    expect(first.body.held).toBe(1)
    const hold = await claim()
    expect(hold).toMatchObject({ action: 'unschedule', chat_id: CHAT_ID })
    const applied = await call(AGENT_MESSAGE_STATE_OP, token, { job_id: hold!.id, claim_generation: hold!.claim_generation, status: 'applied' })
    expect(applied.status).toBe(200)
    // LH still reports the task as scheduled until the next snapshot; the hold
    // must not be queued a second time for the same message.
    expect((await state({ pending: [pendingRow(T1)] })).body.held).toBe(0)
    expect((await thread()).jobs.find((row) => row.id === hold!.id)).toMatchObject({ origin: 'auto_hold', status: 'applied' })
  })

  it('calls a message sent only when it left LH and arrived in the thread', async () => {
    // Left LH's queue, not in the thread yet: still applied, flagged as left.
    expect((await state({ pending: [] })).body).toMatchObject({ pending: { live: 0, gone: 1 }, sent: 0 })
    expect((await thread()).jobs.find((row) => row.id === scheduleJobId)).toMatchObject({ status: 'applied', left_queue: true })

    const sent = await state({ pending: [], messages: [message('out', `  ${TEXT.toUpperCase()}  `, new Date().toISOString(), 'out-1')] })
    expect(sent.body.sent).toBe(1)
    expect(await jobStatus(scheduleJobId)).toBe('sent')
  })

  it('treats a reused LH id as a new message, and a cancel closes the job it cancels', async () => {
    const job = await queue({ body: 'Second message' })
    const leased = await claim()
    expect(leased!.id).toBe(job!.id)
    await call(AGENT_MESSAGE_STATE_OP, token, {
      job_id: job!.id, claim_generation: leased!.claim_generation, status: 'applied', pending_message_id: 1, pending_created_at: T2,
    })
    // Same LH id as the message sent above, a different creation time.
    expect((await state({ pending: [pendingRow(T2, { body: 'Second message' })] })).body.pending).toEqual({ live: 1, gone: 0 })
    const read = await thread()
    expect(read.pending.map((row) => row.body)).toEqual(['Second message'])
    expect(await jobStatus(scheduleJobId)).toBe('sent')

    const cancel = await queue({ action: 'cancel_message', pendingId: '1' })
    expect(cancel).toMatchObject({ action: 'cancel_message' })
    const cancelLease = await claim()
    expect(cancelLease).toMatchObject({ pending_message_id: 1 })
    expect(new Date(String(cancelLease!.pending_created_at)).toISOString()).toBe(T2)
    await call(AGENT_MESSAGE_STATE_OP, token, { job_id: cancel!.id, claim_generation: cancelLease!.claim_generation, status: 'applied' })
    expect(await jobStatus(job!.id)).toBe('cancelled')
    expect((await state({ pending: [] })).body.pending).toEqual({ live: 0, gone: 1 })
  })

  it('hands a busy job back, lets a member withdraw a queued one, and refuses an incapable notebook', async () => {
    const job = await queue({ body: 'Third' })
    const leased = await claim()
    const retry = await call(AGENT_MESSAGE_STATE_OP, token, {
      job_id: job!.id, claim_generation: leased!.claim_generation, status: 'retry', error_code: 'LH_TASK_BUSY',
    })
    expect(retry.status).toBe(200)
    expect(await jobStatus(job!.id)).toBe('queued')
    // Held before it can be claimed again: not claimable right away.
    expect(await claim()).toBeNull()

    const withdrawn = await appStore.transaction(member, (transaction) =>
      transaction.execute<number>({ operation: INBOX_COMMANDS.withdrawJob, params: { jobId: job!.id } }))
    expect(withdrawn).toBe(1)
    expect(await jobStatus(job!.id)).toBe('cancelled')

    await state({ capability: { ...CAPABLE, capable: false, error_code: 'INBOX_CAPABILITY_MISSING' } })
    expect(await queue({ body: 'Fourth' })).toBeNull()
    await state({})
  })

  it('lets a notebook queue nothing but an auto-hold', async () => {
    const pool = new pg.Pool({ connectionString: machineUrl, max: 1 })
    try {
      const client = await pool.connect()
      try {
        await client.query('BEGIN')
        await client.query('SET LOCAL ROLE app_machine')
        await client.query("SELECT set_config('app.actor_id', $1, true)", [credentialId])
        const code = await client.query(
          `INSERT INTO public.lh_message_jobs (instance_id, chat_id, profile_url, receiver_person_id, action, body, origin, created_by, created_by_name)
           VALUES ($1, $2, $3, $4, 'schedule', 'from the notebook', 'auto_hold', $5::uuid, 'x')`,
          [INSTANCE, CHAT_ID, PROFILE, LEAD_PERSON_ID, member.actorId],
        ).then(() => 'inserted', (error: { code?: string }) => error.code)
        expect(code).toBe('42501')
        await client.query('ROLLBACK')
      } finally {
        client.release()
      }
    } finally {
      await pool.end()
    }
  })
})
