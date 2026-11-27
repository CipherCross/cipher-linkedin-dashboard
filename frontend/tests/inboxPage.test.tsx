// @vitest-environment jsdom
/**
 * The Inbox page against a mocked transport: what it asks for, what it shows
 * of Linked Helper's pending messages, and exactly what a click queues.
 *
 * `../src/lib/api` is the only seam mocked — every read goes through
 * `authFetch` and every write through `authPost`, so the assertions are about
 * real URLs and real request bodies.
 */
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { authFetch, authPost } from '../src/lib/api'
import { InboxThreadPane } from '../src/components/inbox/InboxThreadPane'
import type { InboxAccount, InboxChat, InboxJob, InboxPending, InboxThread } from '../src/lib/inbox'
import { Inbox } from '../src/pages/Inbox'

vi.mock('../src/lib/api', () => ({ authFetch: vi.fn(), authPost: vi.fn() }))

const NOW = new Date('2026-11-27T12:00:00.000Z')
const PROFILE = 'https://www.linkedin.com/in/tiara-lead'

const account = (overrides: Partial<InboxAccount> = {}): InboxAccount => ({
  instance_id: 'notebook-2', label: 'Notebook 2', account_name: 'Sam Seller', account_avatar: null,
  last_sync_at: '2026-11-27T11:50:00.000Z', capable: true, error_code: null, runner_status: 'Working',
  reported_at: new Date().toISOString(), chats_synced_at: '2026-11-27T11:50:00.000Z', chat_count: 2, pending_chats: 1, ...overrides,
})
const chat = (overrides: Partial<InboxChat> = {}): InboxChat => ({
  instance_id: 'notebook-2', chat_id: 1551, profile_url: PROFILE, li_thread_id: '2-abc==', lh_last_checked_at: '2026-11-27T11:55:00.000Z',
  name: 'Tiara Lead', headline: 'COO at Acme', company: 'Acme', lead_id: null, photo_path: null,
  latest_body: 'No', latest_direction: 'in', sort_at: '2026-11-27T11:40:00.000Z',
  pending_count: 0, task_status: null, task_start_at: null, last_error: null, job_status: null, job_action: null, ...overrides,
})
const pending = (overrides: Partial<InboxPending> = {}): InboxPending => ({
  pending_id: 1, body: 'Okay. The timing is off…', prev_pending_id: null, lh_created_at: '2026-11-27T11:45:00.000Z',
  lh_updated_at: null, task_status: 'scheduled', task_start_at: '2026-11-28T09:00:00.000Z', last_error: null, ...overrides,
})
const job = (overrides: Partial<InboxJob> = {}): InboxJob => ({
  id: '11111111-1111-4111-8111-111111111111', action: 'schedule', origin: 'member', status: 'queued', body: 'Hi', start_at: null,
  pending_message_id: null, pending_created_at: null, hold_on_reply: true, error_code: null, error_detail: null,
  created_by_name: 'Ann', created_at: '2026-11-27T11:59:00.000Z', applied_at: null, finished_at: null, left_queue: false, ...overrides,
})
const thread = (overrides: Partial<InboxThread> = {}): InboxThread => ({
  instance_id: 'notebook-2', profile_url: PROFILE, name: 'Tiara Lead', headline: 'COO at Acme', company: 'Acme', lead_id: null, photo_path: null,
  chat: { chat_id: 1551, li_thread_id: '2-abc==', lead_person_id: 501, last_message_at: '2026-11-27T11:40:00.000Z', lh_last_checked_at: '2026-11-27T11:55:00.000Z' },
  state: { capable: true, error_code: null, runner_status: 'Working', reported_at: '2026-11-27T11:58:00.000Z' },
  messages: [
    { id: 1, direction: 'out', body: 'Hello Tiara', sent_at: '2026-11-27T10:00:00.000Z', message_type: 'DEFAULT', source: 'sync' },
    { id: 2, direction: 'in', body: 'No', sent_at: '2026-11-27T11:40:00.000Z', message_type: 'DEFAULT', source: 'sync' },
  ],
  pending: [], jobs: [], ...overrides,
})

const page = (items: unknown[]) => new Response(JSON.stringify({ items, nextCursor: null, hasMore: false }), { status: 200 })

/** The page reads the real clock, so a thread it is to send from must have
 *  been reported just now — not at the fixed minute the pane tests stand at. */
const liveThread = (overrides: Partial<InboxThread> = {}) => thread({
  state: { capable: true, error_code: null, runner_status: 'Working', reported_at: new Date().toISOString() }, ...overrides,
})

function mockReads(data: { accounts?: InboxAccount[]; chats?: InboxChat[]; thread?: InboxThread | null }) {
  const calls: URL[] = []
  vi.mocked(authFetch).mockImplementation(async (input) => {
    const url = new URL(String(input), 'https://dashboard.invalid')
    calls.push(url)
    const op = url.searchParams.get('op')
    if (op === 'inbox.accounts') return page(data.accounts ?? [account()])
    if (op === 'inbox.chats') return page(data.chats ?? [chat(), chat({ chat_id: 1600, profile_url: 'https://www.linkedin.com/in/second', name: null, latest_direction: 'out', latest_body: 'Following up' })])
    if (op === 'inbox.thread') return page(data.thread === null ? [] : [data.thread ?? liveThread()])
    return new Response('{}', { status: 404 })
  })
  return calls
}

function renderInbox(entry = '/inbox') {
  return render(<MemoryRouter initialEntries={[entry]}><Inbox /></MemoryRouter>)
}

beforeEach(() => {
  vi.mocked(authPost).mockResolvedValue(new Response(JSON.stringify({ ok: true }), { status: 200 }))
})
afterEach(() => { cleanup(); vi.clearAllMocks() })

describe('the Inbox page', () => {
  it('lists one account\'s conversations and opens a thread from the list', async () => {
    const calls = mockReads({})
    renderInbox()
    const row = await screen.findByRole('button', { name: 'Open the conversation with Tiara Lead' })
    expect(screen.getByRole('button', { name: /Open the conversation with LinkedIn contact \(second\)/ })).toBeTruthy()
    const list = calls.find((url) => url.searchParams.get('op') === 'inbox.chats')!
    expect([list.searchParams.get('instance_id'), list.searchParams.get('view')]).toEqual(['notebook-2', 'all'])
    expect(screen.getByText('Select a conversation')).toBeTruthy()

    fireEvent.click(row)
    expect(await screen.findByText('Hello Tiara')).toBeTruthy()
    const read = calls.find((url) => url.searchParams.get('op') === 'inbox.thread')!
    expect([read.searchParams.get('instance_id'), read.searchParams.get('profile_url')]).toEqual(['notebook-2', PROFILE])
    expect(row.closest('li')?.getAttribute('aria-current')).toBe('true')
    expect(screen.getByRole('link', { name: 'Thread' }).getAttribute('href')).toBe('https://www.linkedin.com/messaging/thread/2-abc%3D%3D/')
  })

  it('asks for the queue and the search the URL names', async () => {
    const calls = mockReads({})
    renderInbox('/inbox?view=needs_reply&q=acme')
    await screen.findByRole('button', { name: 'Open the conversation with Tiara Lead' })
    const list = calls.find((url) => url.searchParams.get('op') === 'inbox.chats')!
    expect([list.searchParams.get('view'), list.searchParams.get('q')]).toEqual(['needs_reply', 'acme'])
    expect(screen.getByRole('tab', { name: 'Needs reply' }).getAttribute('aria-selected')).toBe('true')
    expect((screen.getByRole('searchbox', { name: 'Search conversations' }) as HTMLInputElement).value).toBe('acme')
  })

  it('queues a message for the open chat and re-reads the thread', async () => {
    const calls = mockReads({})
    renderInbox(`/inbox?chat=${encodeURIComponent(PROFILE)}`)
    const box = await screen.findByRole('textbox', { name: 'Message' })
    const send = screen.getByRole('button', { name: 'Send now' })
    expect((send as HTMLButtonElement).disabled).toBe(true)
    fireEvent.change(box, { target: { value: '  Thanks, Tiara  ' } })
    const before = calls.filter((url) => url.searchParams.get('op') === 'inbox.thread').length
    fireEvent.click(send)
    await waitFor(() => expect(authPost).toHaveBeenCalledTimes(1))
    expect(vi.mocked(authPost).mock.calls[0]).toEqual(['/api/pipeline', {
      action: 'inbox_queue_job', instance_id: 'notebook-2', chat_id: 1551, op: 'schedule',
      text: 'Thanks, Tiara', start_at: null, hold_on_reply: true,
    }])
    await waitFor(() => expect((box as HTMLTextAreaElement).value).toBe(''))
    await waitFor(() => expect(calls.filter((url) => url.searchParams.get('op') === 'inbox.thread').length).toBeGreaterThan(before))
  })

  it('keeps the text and says why when the server refuses', async () => {
    mockReads({})
    vi.mocked(authPost).mockResolvedValue(new Response(JSON.stringify({ error: 'A previous change for this chat is still being applied. Try again in a minute.', code: 'CHAT_BUSY' }), { status: 409 }))
    renderInbox(`/inbox?chat=${encodeURIComponent(PROFILE)}`)
    const box = await screen.findByRole('textbox', { name: 'Message' })
    fireEvent.change(box, { target: { value: 'Hello again' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send now' }))
    expect((await screen.findByRole('alert')).textContent).toContain('still being applied')
    expect((box as HTMLTextAreaElement).value).toBe('Hello again')
  })

  it('lets an account that cannot send be read, with the reason, and no composer to type in', async () => {
    const off = { capable: false, error_code: 'INBOX_SEND_DISABLED', runner_status: null, reported_at: new Date().toISOString() }
    mockReads({ accounts: [account(off)], thread: thread({ state: off }) })
    renderInbox(`/inbox?chat=${encodeURIComponent(PROFILE)}`)
    expect(await screen.findByText('Hello Tiara')).toBeTruthy()
    expect((screen.getByRole('textbox', { name: 'Message' }) as HTMLTextAreaElement).disabled).toBe(true)
    expect(screen.getAllByText(/not switched on for this account/).length).toBeGreaterThan(0)
    expect(authPost).not.toHaveBeenCalled()
  })

  it('offers the account switch only when there is more than one account', async () => {
    mockReads({ accounts: [account(), account({ instance_id: 'notebook-1', label: 'Notebook 1', account_name: 'Ann Seller', chat_count: 0 })] })
    renderInbox()
    const select = await screen.findByRole('combobox', { name: 'Account' }) as HTMLSelectElement
    // The first account with conversations is opened, not the first in the list.
    expect(select.value).toBe('notebook-2')
    cleanup()
    mockReads({})
    renderInbox()
    await screen.findByRole('button', { name: 'Open the conversation with Tiara Lead' })
    expect(screen.queryByRole('combobox', { name: 'Account' })).toBeNull()
  })
})

describe('the thread pane', () => {
  const noop = () => Promise.resolve()
  const pane = (value: InboxThread, onQueue = vi.fn(noop), onWithdraw = vi.fn(noop)) => {
    render(<InboxThreadPane thread={value} accountLabel="Sam Seller" onQueue={onQueue} onWithdraw={onWithdraw} now={() => NOW} />)
    return { onQueue, onWithdraw }
  }

  it('draws what Linked Helper holds apart from what was said, with its time and state', () => {
    pane(thread({ pending: [pending()] }))
    const waiting = screen.getByRole('region', { name: 'Waiting in Linked Helper' })
    expect(within(waiting).getByText('Scheduled')).toBeTruthy()
    expect(within(waiting).getByText(/Goes out 28 Nov, 10:00 · Madrid/)).toBeTruthy()
    expect(within(waiting).getByText('Okay. The timing is off…')).toBeTruthy()
    expect(within(waiting).queryByText('Hello Tiara')).toBeNull()
    // The composer says a new message joins the one already waiting.
    expect(screen.getByText(/already has a message waiting/)).toBeTruthy()
  })

  it('queues a scheduled message with its Madrid time as a UTC instant', async () => {
    const { onQueue } = pane(thread())
    fireEvent.change(screen.getByRole('textbox', { name: 'Message' }), { target: { value: 'See you Monday' } })
    fireEvent.click(screen.getByRole('radio', { name: 'Send later' }))
    const time = screen.getByLabelText('Send at (Madrid time)') as HTMLInputElement
    expect(time.value).toBe('2026-11-27T14:00')
    fireEvent.change(time, { target: { value: '2026-11-30T09:30' } })
    fireEvent.click(screen.getByRole('checkbox', { name: 'Pause it if the lead replies first' }))
    fireEvent.click(screen.getByRole('button', { name: 'Schedule' }))
    await waitFor(() => expect(onQueue).toHaveBeenCalledWith({
      op: 'schedule', text: 'See you Monday', start_at: '2026-11-30T08:30:00.000Z', hold_on_reply: false,
    }))
  })

  it('refuses a time in the past before asking the server', () => {
    const { onQueue } = pane(thread())
    fireEvent.change(screen.getByRole('textbox', { name: 'Message' }), { target: { value: 'Hi' } })
    fireEvent.click(screen.getByRole('radio', { name: 'Send later' }))
    fireEvent.change(screen.getByLabelText('Send at (Madrid time)'), { target: { value: '2026-11-27T09:00' } })
    fireEvent.click(screen.getByRole('button', { name: 'Schedule' }))
    expect(screen.getByRole('alert').textContent).toMatch(/in the future/)
    expect(onQueue).not.toHaveBeenCalled()
  })

  it('pauses, reschedules, edits and cancels through the matching job', async () => {
    const { onQueue } = pane(thread({ pending: [pending(), pending({ pending_id: 2, body: 'And one more thing', prev_pending_id: 1 })] }))
    fireEvent.click(screen.getByRole('button', { name: 'Pause' }))
    await waitFor(() => expect(onQueue).toHaveBeenLastCalledWith({ op: 'unschedule' }))

    fireEvent.click(screen.getByRole('button', { name: 'Change time' }))
    let dialog = await screen.findByRole('dialog', { name: 'When to send' })
    expect(within(dialog).getByText('Applies to all 2 messages waiting in this chat.')).toBeTruthy()
    fireEvent.change(within(dialog).getByLabelText('Send at (Madrid time)'), { target: { value: '2026-12-01T08:00' } })
    fireEvent.click(within(dialog).getByRole('button', { name: 'Schedule' }))
    await waitFor(() => expect(onQueue).toHaveBeenLastCalledWith({ op: 'reschedule', start_at: '2026-12-01T07:00:00.000Z' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())

    fireEvent.click(screen.getAllByRole('button', { name: 'Edit' })[1])
    dialog = await screen.findByRole('dialog', { name: 'Edit the message' })
    fireEvent.change(within(dialog).getByRole('textbox', { name: 'Message' }), { target: { value: ' Edited ' } })
    fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }))
    // The previous send time is kept unless it is changed.
    await waitFor(() => expect(onQueue).toHaveBeenLastCalledWith({ op: 'edit', pending_message_id: 2, text: 'Edited', start_at: '2026-11-28T09:00:00.000Z' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())

    fireEvent.click(screen.getAllByRole('button', { name: 'Cancel' })[0])
    dialog = await screen.findByRole('dialog', { name: 'Cancel this message?' })
    expect(within(dialog).getByText(/cannot be undone/)).toBeTruthy()
    fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel message' }))
    await waitFor(() => expect(onQueue).toHaveBeenLastCalledWith({ op: 'cancel_message', pending_message_id: 1 }))
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())

    fireEvent.click(screen.getByRole('button', { name: 'Cancel all' }))
    dialog = await screen.findByRole('dialog', { name: 'Cancel all 2 messages?' })
    fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel all' }))
    await waitFor(() => expect(onQueue).toHaveBeenLastCalledWith({ op: 'cancel_chat' }))
  })

  it('locks every control in the last minute before a send, and while a change is in flight', () => {
    pane(thread({ pending: [pending({ task_start_at: '2026-11-27T12:00:30.000Z' })] }))
    for (const name of ['Edit', 'Cancel', 'Change time', 'Pause']) {
      expect((screen.getByRole('button', { name }) as HTMLButtonElement).disabled, name).toBe(true)
    }
    expect(screen.getByText('This message is about to be sent.')).toBeTruthy()
    cleanup()
    const { onWithdraw } = pane(thread({ pending: [pending()], jobs: [job()] }))
    expect((screen.getByRole('button', { name: 'Edit' }) as HTMLButtonElement).disabled).toBe(true)
    expect((screen.getByRole('textbox', { name: 'Message' }) as HTMLTextAreaElement).disabled).toBe(true)
    // A change the notebook has not picked up can still be taken back.
    fireEvent.click(screen.getByRole('button', { name: 'Withdraw' }))
    expect(onWithdraw).toHaveBeenCalledWith('11111111-1111-4111-8111-111111111111')
  })

  it('says overdue, failed and deleted in words', () => {
    pane(thread({
      pending: [pending({ task_start_at: '2026-11-27T10:00:00.000Z' })],
      messages: [{ id: 5, direction: 'in', body: null, sent_at: '2026-11-27T11:00:00.000Z', message_type: 'RECALLED', source: 'sync' }],
      jobs: [job({ status: 'failed', action: 'edit', error_code: 'ALREADY_SENT', finished_at: '2026-11-27T11:30:00.000Z' })],
    }))
    expect(screen.getByText('Overdue')).toBeTruthy()
    expect(screen.getByText(/once its runner is running/)).toBeTruthy()
    expect(screen.getByText('Message deleted')).toBeTruthy()
    expect(screen.getByText(/Edit was not applied: the message had already been sent or removed/)).toBeTruthy()
    cleanup()
    pane(thread({ pending: [pending({ task_status: 'failed', task_start_at: null, last_error: '{"code":"LIMIT"}' })] }))
    expect(screen.getByText('Sending failed')).toBeTruthy()
    expect(screen.getByText('{"code":"LIMIT"}')).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Retry' })).toBeTruthy()
  })

  it('has no composer to send from when Linked Helper has no chat for the thread', () => {
    pane(thread({ chat: null }))
    expect((screen.getByRole('textbox', { name: 'Message' }) as HTMLTextAreaElement).disabled).toBe(true)
    expect(screen.getByText(/has no chat for this conversation yet/)).toBeTruthy()
  })
})
