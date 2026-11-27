/**
 * The dashboard inbox's rules, without a database or a DOM: what a queue
 * request may say, what a notebook's snapshot may say, and what the page
 * decides from the rows it is given. The statements themselves are proved
 * against PostgreSQL in `inbox.neon.test.ts`.
 */
import { describe, expect, it } from 'vitest'

import { READ_OPERATION_NAMES } from '../api/activity-daily.js'
import { AGENT_INBOX_OPS, createAgentInboxHandler, parseInboxStatePayload } from '../api/_lib/agent/inboxOps.js'
import { IngestRequestError } from '../api/_lib/agent/ingest.js'
import {
  APPLICATION_COMMAND_OPERATIONS, APPLICATION_QUERY_OPERATIONS, INBOX_COMMANDS, INBOX_JOB_ACTIONS,
  INBOX_MAX_BODY, INBOX_OPERATIONS, buildApplicationRegistry, buildMachineRegistry,
} from '../api/_lib/data/operations/index.js'
import { MACHINE_INBOX_COMMANDS } from '../api/_lib/data/operations/inbox.js'
import { INBOX_ACTIONS, INBOX_MAX_SCHEDULE_DAYS, validateInboxJob } from '../api/_lib/inboxWrites.js'
import {
  INBOX_MAX_BODY as CLIENT_MAX_BODY, composerError, defaultSendTime, isoToMadridInput, jobLine, linkedInThreadUrl,
  madridInputToIso, pendingLock, pendingStatus, sendReadiness, visibleJobLines, type InboxJob,
} from '../src/lib/inbox'
import { INBOX_READ_OPS } from '../src/lib/dashboardReads'

const NOW = new Date('2026-11-27T12:00:00.000Z')
const base = { instance_id: 'notebook-2', chat_id: 1551 }

describe('a queue request', () => {
  it('accepts each action with exactly the fields it needs', () => {
    expect(validateInboxJob({ ...base, op: 'schedule', text: '  Hello  ' }, NOW)).toEqual({
      ok: true,
      input: { instanceId: 'notebook-2', chatId: 1551, action: 'schedule', body: 'Hello', startAt: '', pendingId: '', holdOnReply: true },
    })
    expect(validateInboxJob({ ...base, op: 'edit', text: 'New', pending_message_id: 7, start_at: '2026-11-28T09:00:00+01:00', hold_on_reply: false }, NOW)).toMatchObject({
      ok: true, input: { action: 'edit', pendingId: '7', startAt: '2026-11-28T08:00:00.000Z', holdOnReply: false },
    })
    for (const op of ['unschedule', 'cancel_chat', 'reschedule'] as const) {
      expect(validateInboxJob({ ...base, op }, NOW).ok, op).toBe(true)
    }
    expect(validateInboxJob({ ...base, op: 'cancel_message', pending_message_id: '9' }, NOW)).toMatchObject({ ok: true, input: { pendingId: '9' } })
  })

  it('refuses text where none belongs, and its absence where it does', () => {
    for (const payload of [
      { ...base, op: 'schedule' }, { ...base, op: 'schedule', text: '   ' }, { ...base, op: 'edit', pending_message_id: 1, text: '' },
      { ...base, op: 'schedule', text: 'x'.repeat(INBOX_MAX_BODY + 1) },
      { ...base, op: 'unschedule', text: 'surprise' }, { ...base, op: 'cancel_chat', start_at: '2026-11-28T09:00:00Z' },
      { ...base, op: 'edit', text: 'x' }, { ...base, op: 'cancel_message' }, { ...base, op: 'schedule', text: 'x', pending_message_id: 1 },
      { ...base, op: 'cancel_message', pending_message_id: -1 }, { ...base, op: 'send_everything', text: 'x' },
      { op: 'schedule', text: 'x', chat_id: 1 }, { ...base, chat_id: 1.5, op: 'schedule', text: 'x' },
      { ...base, op: 'schedule', text: 'x', hold_on_reply: 'yes' }, { ...base, op: 'schedule', text: 'x', start_at: 'tomorrow' },
    ]) {
      expect(validateInboxJob(payload as Record<string, unknown>, NOW).ok, JSON.stringify(payload).slice(0, 80)).toBe(false)
    }
  })

  it('reads a past time as now and refuses one beyond the horizon', () => {
    expect(validateInboxJob({ ...base, op: 'schedule', text: 'x', start_at: '2026-11-27T11:59:00Z' }, NOW)).toMatchObject({
      ok: true, input: { startAt: NOW.toISOString() },
    })
    const far = new Date(NOW.valueOf() + (INBOX_MAX_SCHEDULE_DAYS + 1) * 86_400_000).toISOString()
    expect(validateInboxJob({ ...base, op: 'schedule', text: 'x', start_at: far }, NOW).ok).toBe(false)
  })
})

describe('a notebook snapshot', () => {
  const capability = { capable: true, error_code: null, methods: { scheduleChats: true, evil: 'yes' }, runner_status: 'Idle', li_account_id: 1, owner_person_id: 46 }

  it('keeps "could not read pending" apart from "nothing is pending"', () => {
    expect(parseInboxStatePayload({ capability }).pending).toBeNull()
    expect(parseInboxStatePayload({ capability, pending: null }).pending).toBeNull()
    expect(parseInboxStatePayload({ capability, pending: [] }).pending).toEqual([])
  })

  it('normalizes instants and stores method flags as booleans only', () => {
    const parsed = parseInboxStatePayload({
      agent_version: '1.31.0', capability, full_chats: true,
      chats: [{ chat_id: '1551', profile_url: ' https://www.linkedin.com/in/tiara ', lead_person_id: 9, platform: null, li_thread_id: '2-abc==', last_message_at: '2026-11-27T12:30:00+01:00' }],
      pending: [{ pending_id: 1, chat_id: 1551, body: 'x'.repeat(INBOX_MAX_BODY + 50), lh_created_at: '2026-11-27T12:40:00Z', task_status: 'scheduled' }],
      messages: [{ campaign_id: 'notebook-2:77', profile_url: 'https://www.linkedin.com/in/tiara', direction: 'out', body: 'Hi', sent_at: '2026-11-27T12:41:00Z', external_id: 'li:1' }],
    })
    expect(parsed.capabilityJson).toBe('{"scheduleChats":true,"evil":false}')
    expect(parsed.chats[0]).toMatchObject({ chat_id: 1551, profile_url: 'https://www.linkedin.com/in/tiara', last_message_at: '2026-11-27T11:30:00.000Z', lh_last_checked_at: null })
    expect((parsed.pending![0] as { body: string }).body).toHaveLength(INBOX_MAX_BODY)
    expect(parsed.messages).toHaveLength(1)
    expect(parsed.messages[0]).toMatchObject({ campaign_id: null, external_id: 'li:1' })
    expect([parsed.liAccountId, parsed.ownerPersonId, parsed.fullChats]).toEqual(['1', '46', true])
  })

  it('refuses a row it could not store rather than writing part of it', () => {
    for (const body of [
      {}, { capability: { capable: 'yes' } }, { capability, chats: {} }, { capability, chats: [{ chat_id: 0, profile_url: 'x', lead_person_id: 1 }] },
      { capability, pending: [{ pending_id: 1, chat_id: 1, body: 'x' }] }, { capability, pending: [{ pending_id: 1, chat_id: 1, body: 5, lh_created_at: '2026-11-27T12:40:00Z' }] },
      { capability, messages: [{ profile_url: 'x', direction: 'sideways', sent_at: '2026-11-27T12:41:00Z' }] },
      { capability, chats: [{ chat_id: 1, profile_url: 'x', lead_person_id: 1, last_message_at: 'yesterday' }] },
    ]) {
      expect(() => parseInboxStatePayload(body as Record<string, unknown>), JSON.stringify(body).slice(0, 90)).toThrow(IngestRequestError)
    }
  })

  it('answers before any work when there is no credential, and never to a GET', async () => {
    for (const operation of AGENT_INBOX_OPS) {
      const handler = createAgentInboxHandler({ store: null, tenantId: null }, operation)
      expect((await handler(new Request('https://x.invalid/api/import', { method: 'GET' }))).status).toBe(405)
      expect((await handler(new Request('https://x.invalid/api/import', { method: 'POST', body: '{}' }))).status).toBe(401)
      const unconfigured = await handler(new Request('https://x.invalid/api/import', {
        method: 'POST', body: '{}', headers: { authorization: `Bearer lha.3f1a6c52-9b0e-4d7a-8c31-2e5f7a9d0b64.${'A'.repeat(43)}` },
      }))
      expect(unconfigured.status).toBe(503)
    }
  })
})

describe('the vocabulary', () => {
  it('gives members three reads and two writes, and the notebook its own nine', () => {
    expect(Object.values(INBOX_READ_OPS).sort()).toEqual(Object.values(INBOX_OPERATIONS).sort())
    for (const name of Object.values(INBOX_OPERATIONS)) {
      expect(READ_OPERATION_NAMES).toContain(name)
      expect(APPLICATION_QUERY_OPERATIONS).toContain(name)
    }
    for (const name of Object.values(INBOX_COMMANDS)) expect(APPLICATION_COMMAND_OPERATIONS).toContain(name)
    // A notebook's commands are in the machine registry and nowhere a member reaches.
    const machine = buildMachineRegistry()
    const application = buildApplicationRegistry()
    const has = (registry: typeof machine, name: string) => {
      try { registry.lookupCommand(name); return true } catch { return false }
    }
    for (const name of Object.values(MACHINE_INBOX_COMMANDS)) {
      expect(has(machine, name), name).toBe(true)
      expect(has(application, name), name).toBe(false)
      expect(APPLICATION_COMMAND_OPERATIONS as readonly string[]).not.toContain(name)
    }
    for (const name of Object.values(INBOX_COMMANDS)) {
      expect(has(machine, name), name).toBe(false)
      expect(has(application, name), name).toBe(true)
    }
    expect([...INBOX_ACTIONS].sort()).toEqual(['inbox_queue_job', 'inbox_withdraw_job'])
    expect(CLIENT_MAX_BODY).toBe(INBOX_MAX_BODY)
    expect(INBOX_JOB_ACTIONS).toHaveLength(6)
  })
})

describe('what the page decides', () => {
  const fresh = { capable: true, error_code: null, runner_status: 'Working', reported_at: '2026-11-27T11:58:00.000Z' }

  it('says which of the three reasons a notebook cannot send', () => {
    expect(sendReadiness(null, NOW)).toMatchObject({ ready: false })
    expect(sendReadiness({ ...fresh, capable: false, error_code: 'INBOX_SEND_DISABLED' }, NOW)).toMatchObject({ ready: false, reason: expect.stringContaining('Health page') })
    expect(sendReadiness({ ...fresh, capable: false, error_code: 'SOMETHING_NEW' }, NOW)).toMatchObject({ ready: false, reason: expect.stringContaining('SOMETHING_NEW') })
    expect(sendReadiness({ ...fresh, reported_at: '2026-11-27T11:30:00.000Z' }, NOW)).toMatchObject({ ready: false, reason: expect.stringContaining('30 minutes ago') })
    expect(sendReadiness(fresh, NOW)).toEqual({ ready: true, note: null })
    expect(sendReadiness({ ...fresh, runner_status: 'Idle' }, NOW)).toMatchObject({ ready: true, note: expect.stringContaining('runner is idle') })
  })

  it('reads LH\'s task row as scheduled, overdue, paused or failed', () => {
    const at = (task_status: string | null, task_start_at: string | null) => pendingStatus({ task_status, task_start_at, last_error: null }, NOW)
    expect(at('scheduled', '2026-11-27T13:00:00.000Z')).toMatchObject({ label: 'Scheduled', overdue: false })
    expect(at('scheduled', '2026-11-27T11:58:00.000Z')).toMatchObject({ label: 'Scheduled', overdue: false })
    expect(at('scheduled', '2026-11-27T11:00:00.000Z')).toMatchObject({ label: 'Overdue', tone: 'warning', overdue: true })
    expect(at('unscheduled', null)).toMatchObject({ label: 'Paused' })
    expect(at('failed', null)).toMatchObject({ label: 'Sending failed', tone: 'danger' })
    expect(at(null, null).label).toBe('Waiting in Linked Helper')
  })

  it('locks a pending message in its last minute and while a change is in flight', () => {
    const pending = { task_status: 'scheduled', task_start_at: '2026-11-27T12:00:40.000Z' }
    expect(pendingLock(pending, [], NOW)).toMatch(/about to be sent/)
    expect(pendingLock({ ...pending, task_start_at: '2026-11-27T12:05:00.000Z' }, [], NOW)).toBeNull()
    expect(pendingLock({ ...pending, task_start_at: '2026-11-27T12:05:00.000Z' }, [{ status: 'claimed' }], NOW)).toMatch(/being applied/)
    expect(pendingLock({ task_status: 'unscheduled', task_start_at: null }, [{ status: 'sent' }], NOW)).toBeNull()
    // Overdue is not "about to be sent": the runner is not running, so it can still be changed.
    expect(pendingLock({ ...pending, task_start_at: '2026-11-27T11:00:00.000Z' }, [], NOW)).toBeNull()
  })

  const job = (overrides: Partial<InboxJob>): InboxJob => ({
    id: 'j', action: 'schedule', origin: 'member', status: 'queued', body: 'Hi', start_at: null, pending_message_id: null,
    pending_created_at: null, hold_on_reply: true, error_code: null, error_detail: null, created_by_name: 'Ann',
    created_at: '2026-11-27T11:59:00.000Z', applied_at: null, finished_at: null, left_queue: false, ...overrides,
  })

  it('gives a job a line only while it is news', () => {
    expect(jobLine(job({}))).toMatchObject({ open: true, text: expect.stringContaining('waiting for the notebook') })
    expect(jobLine(job({ error_code: 'LH_RUNNER_BUSY' }))?.text).toContain('runner is busy')
    expect(jobLine(job({ status: 'claimed' }))?.open).toBe(true)
    expect(jobLine(job({ status: 'failed', error_code: 'ALREADY_SENT', action: 'edit' }))).toMatchObject({ tone: 'danger', text: expect.stringContaining('already been sent') })
    expect(jobLine(job({ status: 'applied' }))).toBeNull()      // it is the pending bubble now
    expect(jobLine(job({ status: 'sent' }))).toBeNull()         // it is a message now
    expect(jobLine(job({ status: 'applied', left_queue: true }))?.tone).toBe('warning')
    expect(jobLine(job({ status: 'applied', action: 'unschedule', origin: 'auto_hold' }))?.text).toContain('lead replied')
    const old = job({ id: 'old', status: 'failed', error_code: 'X', finished_at: '2026-11-25T12:00:00.000Z' })
    expect(visibleJobLines([job({ id: 'open' }), old, job({ id: 'done', status: 'sent' })], NOW).map(({ job: j }) => j.id)).toEqual(['open'])
  })

  it('reads and writes the send time on the Madrid clock, across a DST change', () => {
    expect(madridInputToIso('2026-11-27T13:00')).toBe('2026-11-27T12:00:00.000Z')        // CET, UTC+1
    expect(madridInputToIso('2026-07-01T13:00')).toBe('2026-07-01T11:00:00.000Z')        // CEST, UTC+2
    expect(madridInputToIso('2026-10-25T12:00')).toBe('2026-10-25T11:00:00.000Z')        // the day the clocks go back
    expect(madridInputToIso('2026-03-29T12:00')).toBe('2026-03-29T10:00:00.000Z')        // the day they go forward
    expect(madridInputToIso('next tuesday')).toBeNull()
    for (const iso of ['2026-11-27T12:00:00.000Z', '2026-07-01T11:00:00.000Z', '2026-10-25T03:30:00.000Z', '2026-03-29T01:30:00.000Z']) {
      expect(madridInputToIso(isoToMadridInput(iso)), iso).toBe(iso)
    }
    expect(defaultSendTime(NOW)).toBe('2026-11-27T14:00')                                 // 13:00Z = next full hour ≥ 30 min away
    expect(defaultSendTime(new Date('2026-11-27T12:40:00.000Z'))).toBe('2026-11-27T15:00')
  })

  it('refuses an empty, an oversized and a past-dated message before any request', () => {
    expect(composerError('   ', null, NOW)).toMatch(/Write a message/)
    expect(composerError('x'.repeat(INBOX_MAX_BODY + 1), null, NOW)).toMatch(/8,000 characters/)
    expect(composerError('Hi', '2026-11-27T12:59', NOW)).toMatch(/in the future/)     // 11:59Z
    expect(composerError('Hi', '', NOW)).toMatch(/Pick a date/)
    expect(composerError('Hi', '2026-11-27T13:30', NOW)).toBeNull()
    expect(composerError('Hi', null, NOW)).toBeNull()
    expect(linkedInThreadUrl('2-abc==')).toBe('https://www.linkedin.com/messaging/thread/2-abc%3D%3D/')
    expect(linkedInThreadUrl(null)).toBeNull()
  })
})
