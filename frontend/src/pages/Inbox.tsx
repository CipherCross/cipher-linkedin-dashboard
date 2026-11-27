import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { CalendarClock, Inbox as InboxIcon, RefreshCw, X } from 'lucide-react'
import { useSearchParams } from 'react-router-dom'
import { InitialsAvatar, LeadAvatar } from '../components/Avatar'
import { InboxThreadPane } from '../components/inbox/InboxThreadPane'
import { RowOpenButton } from '../components/RowOpenButton'
import {
  fetchInboxAccounts, fetchInboxChats, fetchInboxThread, pendingStatus, queueInboxJob, sendReadiness, withdrawInboxJob,
  type InboxAccount, type InboxChat, type InboxJobRequest, type InboxThread, type InboxView,
} from '../lib/inbox'
import { accountLabeller } from '../lib/leads'
import { replyDate, replyDateKey, replyTime, REPLY_TIME_ZONE_LABEL } from '../lib/replyTime'
import { useToast } from '../lib/ToastContext'
import type { Instance } from '../lib/types'
import { useVisibleInterval } from '../lib/useVisibleInterval'
import { Button, EmptyState, IconButton, InlineError, PageHeader, SelectField, Tabs, TextField } from '../ui'
import { UNKNOWN_PERSON_LABEL } from '../ui/Identity'
import { BUSINESS_TIME_ZONE_LABEL, businessTime } from '../ui/datetime'

const VIEWS: { id: InboxView; label: string }[] = [
  { id: 'all', label: 'All' },
  { id: 'needs_reply', label: 'Needs reply' },
  { id: 'scheduled', label: 'Scheduled' },
]
const SEARCH_DEBOUNCE_MS = 300
/** With a change on its way to Linked Helper the thread is re-read often; an
 *  idle one only needs to notice the next sync. */
const THREAD_POLL_ACTIVE_MS = 10_000
const THREAD_POLL_IDLE_MS = 60_000
const LIST_POLL_MS = 60_000

/** Literal class names, so the unknown-class guard can see each one. */
const MARK_CLASS = {
  accent: 'inbox-list-mark inbox-list-mark--accent',
  warning: 'inbox-list-mark inbox-list-mark--warning',
  danger: 'inbox-list-mark inbox-list-mark--danger',
  neutral: 'inbox-list-mark inbox-list-mark--neutral',
} as const

function rowTime(value: string | null): string {
  if (!value) return ''
  return replyDateKey(value) === replyDateKey(new Date()) ? replyTime(value) : replyDate(value)
}
function profileName(profile: string): string { return profile.split('/').filter(Boolean).pop() || profile }
function isView(value: string | null): value is InboxView { return VIEWS.some((view) => view.id === value) }

/**
 * The inbox: one LinkedIn account's conversations, the thread, and a composer
 * whose messages Linked Helper sends at the time picked.
 *
 * The account, the queue and the open conversation live in the URL, so a
 * conversation can be linked to and a reload lands where it left off.
 */
export function Inbox() {
  const toast = useToast()
  const [params, setParams] = useSearchParams()
  const [accounts, setAccounts] = useState<InboxAccount[] | null>(null)
  const [accountsError, setAccountsError] = useState<string | null>(null)
  const [chats, setChats] = useState<InboxChat[]>([])
  const [nextCursor, setNextCursor] = useState<string | null>(null)
  const [listLoading, setListLoading] = useState(false)
  const [listError, setListError] = useState<string | null>(null)
  const [thread, setThread] = useState<InboxThread | null>(null)
  const [threadLoading, setThreadLoading] = useState(false)
  const [threadError, setThreadError] = useState<string | null>(null)
  const [search, setSearch] = useState(params.get('q') ?? '')
  const [query, setQuery] = useState(params.get('q') ?? '')
  const listRequest = useRef(0)
  const threadRequest = useRef(0)

  const view: InboxView = isView(params.get('view')) ? (params.get('view') as InboxView) : 'all'
  const requestedAccount = params.get('account')
  const profileUrl = params.get('chat')
  const account = useMemo(
    () => accounts?.find((item) => item.instance_id === requestedAccount)
      ?? accounts?.find((item) => item.chat_count > 0) ?? accounts?.[0] ?? null,
    [accounts, requestedAccount],
  )
  const instanceId = account?.instance_id ?? null
  const label = useMemo(
    () => accountLabeller((accounts ?? []).map((item) => ({ id: item.instance_id, label: item.label, account_name: item.account_name }) as Instance)),
    [accounts],
  )

  const patchParams = useCallback((patch: Record<string, string | null>) => {
    setParams((current) => {
      const next = new URLSearchParams(current)
      for (const [key, value] of Object.entries(patch)) {
        if (value === null || value === '') next.delete(key)
        else next.set(key, value)
      }
      return next
    }, { replace: true })
  }, [setParams])

  const loadAccounts = useCallback(() => {
    fetchInboxAccounts().then(
      (items) => { setAccounts(items); setAccountsError(null) },
      (error: unknown) => setAccountsError(error instanceof Error ? error.message : 'Could not load the accounts.'),
    )
  }, [])
  useEffect(loadAccounts, [loadAccounts])

  useEffect(() => {
    const timer = window.setTimeout(() => setQuery(search.trim()), SEARCH_DEBOUNCE_MS)
    return () => window.clearTimeout(timer)
  }, [search])
  useEffect(() => { patchParams({ q: query || null }) }, [query, patchParams])

  const loadChats = useCallback((quiet = false) => {
    if (!instanceId) return
    const request = ++listRequest.current
    if (!quiet) setListLoading(true)
    fetchInboxChats({ instanceId, view, query }).then(
      (page) => {
        if (request !== listRequest.current) return
        setChats(page.items); setNextCursor(page.nextCursor); setListError(null); setListLoading(false)
      },
      (error: unknown) => {
        if (request !== listRequest.current) return
        setListLoading(false)
        // A background refresh that fails keeps the list that is on screen.
        if (!quiet) { setChats([]); setNextCursor(null) }
        setListError(error instanceof Error ? error.message : 'Could not load the conversations.')
      },
    )
  }, [instanceId, view, query])
  useEffect(() => { setChats([]); setNextCursor(null); loadChats() }, [loadChats])

  const loadMore = () => {
    if (!instanceId || !nextCursor) return
    const request = listRequest.current
    setListLoading(true)
    fetchInboxChats({ instanceId, view, query, cursor: nextCursor }).then(
      (page) => {
        if (request !== listRequest.current) return
        setChats((current) => [...current, ...page.items]); setNextCursor(page.nextCursor); setListLoading(false)
      },
      (error: unknown) => {
        if (request !== listRequest.current) return
        setListLoading(false)
        setListError(error instanceof Error ? error.message : 'Could not load more conversations.')
      },
    )
  }

  const loadThread = useCallback((quiet = false) => {
    if (!instanceId || !profileUrl) { threadRequest.current += 1; setThread(null); setThreadError(null); return }
    const request = ++threadRequest.current
    if (!quiet) { setThreadLoading(true); setThread(null) }
    fetchInboxThread({ instanceId, profileUrl }).then(
      (value) => {
        if (request !== threadRequest.current) return
        setThread(value); setThreadError(null); setThreadLoading(false)
      },
      (error: unknown) => {
        if (request !== threadRequest.current) return
        setThreadLoading(false)
        setThreadError(error instanceof Error ? error.message : 'Could not load the conversation.')
      },
    )
  }, [instanceId, profileUrl])
  useEffect(() => { loadThread() }, [loadThread])

  const threadActive = Boolean(thread && (thread.pending.length > 0
    || thread.jobs.some((job) => job.status === 'queued' || job.status === 'claimed' || job.left_queue)))
  const refreshThread = useCallback(() => loadThread(true), [loadThread])
  const refreshList = useCallback(() => { loadChats(true); loadAccounts() }, [loadChats, loadAccounts])
  useVisibleInterval(refreshThread, thread ? (threadActive ? THREAD_POLL_ACTIVE_MS : THREAD_POLL_IDLE_MS) : null)
  useVisibleInterval(refreshList, instanceId ? LIST_POLL_MS : null)

  const queue = async (request: Omit<InboxJobRequest, 'instance_id' | 'chat_id'>) => {
    if (!thread?.chat) throw new Error('Linked Helper has no chat for this conversation yet.')
    try {
      await queueInboxJob({ instance_id: thread.instance_id, chat_id: thread.chat.chat_id, ...request })
    } finally {
      // Refused or accepted, what is on screen is now out of date.
      loadThread(true); loadChats(true)
    }
    toast.success(request.op === 'schedule'
      ? (request.start_at ? 'Message queued. It shows as scheduled once Linked Helper has it.' : 'Message queued for Linked Helper.')
      : 'Change queued for Linked Helper.')
  }
  const withdraw = async (jobId: string) => {
    try { await withdrawInboxJob(jobId) } finally { loadThread(true); loadChats(true) }
    toast.info('The change was withdrawn before it reached Linked Helper.')
  }

  const readiness = account ? sendReadiness(account) : null
  const selectedChat = chats.find((chat) => chat.profile_url === profileUrl) ?? null

  if (accountsError && !accounts) {
    return <div className="inbox-page"><PageHeader title="Inbox" /><InlineError title="Could not load the inbox." message={accountsError} onRetry={loadAccounts} /></div>
  }

  return <div className="inbox-page">
    <div className="inbox-head">
      <PageHeader title="Inbox" />
      <Tabs
        className="inbox-head-tabs"
        label="Conversations to show"
        value={view}
        onChange={(next) => patchParams({ view: next === 'all' ? null : next })}
        items={VIEWS}
      />
      <div className="inbox-head-tools">
        {account?.reported_at && <span className="inbox-fresh" title="When this account's notebook last reported what Linked Helper holds.">
          Data as of {businessTime(account.reported_at, true)} · {BUSINESS_TIME_ZONE_LABEL}
        </span>}
        {accounts && accounts.length > 1 && <SelectField
          label="Account"
          labelHidden
          value={instanceId ?? ''}
          onChange={(event) => patchParams({ account: event.target.value, chat: null })}
        >
          {accounts.map((item) => <option key={item.instance_id} value={item.instance_id}>{label(item.instance_id)}{item.pending_chats ? ` · ${item.pending_chats} scheduled` : ''}</option>)}
        </SelectField>}
        <IconButton label="Refresh the inbox" icon={<RefreshCw aria-hidden="true" />} onClick={() => { loadChats(); loadThread(true); loadAccounts() }} />
      </div>
    </div>

    {readiness && !readiness.ready && <div className="inbox-notice" role="status">
      <span>You can read this account's conversations. {readiness.reason}</span>
    </div>}

    <div className="inbox-workspace">
      <aside className="inbox-list-pane" aria-label="Conversations">
        <div className="inbox-list-head">
          <TextField
            className="inbox-list-search"
            label="Search conversations"
            labelHidden
            type="search"
            maxLength={200}
            placeholder="Search by name or company"
            value={search}
            onChange={(event) => setSearch(event.target.value)}
          />
          {search && <IconButton label="Clear the search" icon={<X aria-hidden="true" />} onClick={() => setSearch('')} />}
        </div>
        {!accounts || (listLoading && !chats.length) ? <div className="inbox-empty" role="status" aria-busy="true">Loading conversations…</div>
          : listError && !chats.length ? <InlineError title="Could not load the conversations." message={listError} onRetry={() => loadChats()} />
            : !chats.length ? <EmptyState
              icon={InboxIcon}
              kind={query || view !== 'all' ? 'no-match' : 'empty'}
              title={query || view !== 'all' ? 'No conversations match' : 'No conversations yet'}
              hint={query || view !== 'all' ? 'Try another queue or a different search.' : account?.reported_at ? 'Conversations appear after the next sync of this account.' : 'This account\'s notebook has not reported its inbox yet.'}
            />
              : <ul className="inbox-list-scroll">
                {chats.map((chat) => {
                  const selected = chat.profile_url === profileUrl
                  const name = chat.name || UNKNOWN_PERSON_LABEL
                  const identifier = chat.name ? null : profileName(chat.profile_url)
                  const status = chat.pending_count > 0 ? pendingStatus(chat) : null
                  const open = () => patchParams({ chat: chat.profile_url, account: chat.instance_id })
                  return <li key={chat.chat_id} className="inbox-list-item" aria-current={selected ? 'true' : undefined} onClick={open}>
                    <RowOpenButton label={`Open the conversation with ${name}${identifier ? ` (${identifier})` : ''}`} onOpen={open} />
                    <span className="inbox-list-avatar">
                      {chat.lead_id && chat.photo_path
                        ? <LeadAvatar lead={{ id: chat.lead_id, photo_path: chat.photo_path, full_name: chat.name, profile_url: chat.profile_url }} />
                        : <InitialsAvatar name={chat.name || profileName(chat.profile_url)} />}
                    </span>
                    <span className="inbox-list-text">
                      <span className="inbox-list-line">
                        <span className="inbox-list-name"><strong>{name}</strong>{identifier && <span>{identifier}</span>}</span>
                        <time dateTime={chat.sort_at ?? undefined} title={chat.sort_at ? `${replyTime(chat.sort_at, true)} · ${REPLY_TIME_ZONE_LABEL}` : undefined}>{rowTime(chat.sort_at)}</time>
                      </span>
                      <span className="inbox-list-line inbox-list-line--meta">
                        <span className="inbox-list-snippet">{chat.latest_direction === 'out' ? 'You: ' : ''}{chat.latest_body || 'No text'}</span>
                        {status
                          ? <span className={MARK_CLASS[status.tone]} title={chat.task_start_at ? `${status.label} · ${businessTime(chat.task_start_at, true)} · ${BUSINESS_TIME_ZONE_LABEL}` : status.label}>
                            <CalendarClock size={14} aria-hidden="true" />
                            {status.label === 'Scheduled' && chat.task_start_at ? businessTime(chat.task_start_at, replyDateKey(chat.task_start_at) !== replyDateKey(new Date())) : status.label}
                          </span>
                          : chat.job_status ? <span className="inbox-list-mark inbox-list-mark--neutral">Sending to LH</span>
                            : chat.latest_direction === 'in' ? <span className="inbox-list-mark inbox-list-mark--accent">Reply</span> : null}
                      </span>
                    </span>
                  </li>
                })}
                {nextCursor && <li className="inbox-list-more">
                  <Button variant="ghost" size="sm" block loading={listLoading} onClick={loadMore}>Load more</Button>
                </li>}
              </ul>}
      </aside>

      <main className="inbox-thread-pane">
        {thread && account
          ? <InboxThreadPane thread={thread} accountLabel={label(thread.instance_id)} onQueue={queue} onWithdraw={withdraw} />
          : threadLoading ? <div className="inbox-empty inbox-empty--fill" role="status" aria-busy="true">Loading the conversation…</div>
            : threadError ? <InlineError title="Could not load the conversation." message={threadError} onRetry={() => loadThread()} />
              : <div className="inbox-empty inbox-empty--fill">
                <InboxIcon size={32} aria-hidden="true" />
                <h2>{profileUrl && !selectedChat && !thread ? 'Conversation not found' : 'Select a conversation'}</h2>
                <p>The thread opens here, with what Linked Helper is waiting to send.</p>
              </div>}
      </main>
    </div>
  </div>
}
