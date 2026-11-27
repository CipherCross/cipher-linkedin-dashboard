import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { CalendarClock, Clock, ExternalLink, MessageCircle, Pause, Pencil, Send, Trash2, TriangleAlert } from 'lucide-react'
import { InitialsAvatar, LeadAvatar } from '../Avatar'
import { MessageBubble } from '../conversation/MessageBubble'
import { groupMessages } from '../../lib/messageGroups'
import { replyDayHeading, replyTime, REPLY_TIME_ZONE_LABEL } from '../../lib/replyTime'
import {
  INBOX_MAX_BODY, composerError, defaultSendTime, isoToMadridInput, linkedInThreadUrl, madridInputToIso,
  pendingLock, pendingStatus, sendReadiness, visibleJobLines,
  type InboxJobRequest, type InboxPending, type InboxThread,
} from '../../lib/inbox'
import {
  Badge, Button, Checkbox, Dialog, ExternalLinkButton, SegmentedControl, StatusText, TextField, TextareaField,
} from '../../ui'
import { UNKNOWN_PERSON_LABEL } from '../../ui/Identity'
import { BUSINESS_TIME_ZONE_LABEL, businessTime } from '../../ui/datetime'

function profileName(profile: string): string { return profile.split('/').filter(Boolean).pop() || profile }

type Mode = 'now' | 'later'
type Editing =
  | { kind: 'edit'; pending: InboxPending }
  | { kind: 'time' }
  | { kind: 'cancel'; pending: InboxPending }
  | { kind: 'cancel-all' }

export interface InboxThreadPaneProps {
  thread: InboxThread
  accountLabel: string
  /** Queue one change. Resolves when the server accepted it; rejects with a message. */
  onQueue: (request: Omit<InboxJobRequest, 'instance_id' | 'chat_id'>) => Promise<void>
  onWithdraw: (jobId: string) => Promise<void>
  /** Injectable clock, so a test can stand at a fixed minute. */
  now?: () => Date
}

/**
 * One conversation: the synced thread, what Linked Helper is holding for it,
 * and the composer.
 *
 * Pending messages are drawn from LH's own list, never from what was typed
 * here — a message shows as waiting only once the notebook has read it back
 * from Linked Helper. Until then the request is a line of status, not a bubble.
 */
export function InboxThreadPane({ thread, accountLabel, onQueue, onWithdraw, now = () => new Date() }: InboxThreadPaneProps) {
  const [text, setText] = useState('')
  const [mode, setMode] = useState<Mode>('now')
  const [sendAt, setSendAt] = useState(() => defaultSendTime(now()))
  const [hold, setHold] = useState(true)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [editing, setEditing] = useState<Editing | null>(null)
  const scrollRef = useRef<HTMLDivElement>(null)

  const key = `${thread.instance_id}|${thread.profile_url}`
  useEffect(() => {
    setText(''); setMode('now'); setSendAt(defaultSendTime(now())); setError(null); setEditing(null)
    // A different conversation is a different draft; `now` is a clock, not a dependency.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key])

  const tailKey = `${thread.messages.length}:${thread.pending.length}:${thread.jobs[0]?.id ?? ''}:${thread.jobs[0]?.status ?? ''}`
  useLayoutEffect(() => {
    const box = scrollRef.current
    if (box) box.scrollTop = box.scrollHeight
  }, [key, tailKey])

  const current = now()
  const readiness = sendReadiness(thread.state, current)
  const openJob = thread.jobs.find((job) => job.status === 'queued' || job.status === 'claimed') ?? null
  const chain = thread.pending
  const chainStatus = chain[0] ? pendingStatus(chain[0], current) : null
  const lock = chain[0] ? pendingLock(chain[0], thread.jobs, current) : null
  const jobLines = useMemo(() => visibleJobLines(thread.jobs, current), [thread.jobs, current])
  const groups = useMemo(() => groupMessages(thread.messages), [thread.messages])
  const name = thread.name || UNKNOWN_PERSON_LABEL
  const canWrite = Boolean(thread.chat) && readiness.ready && !openJob
  const threadUrl = linkedInThreadUrl(thread.chat?.li_thread_id ?? null)

  const run = async (request: Omit<InboxJobRequest, 'instance_id' | 'chat_id'>, done?: () => void) => {
    setBusy(true); setError(null)
    try {
      await onQueue(request)
      done?.()
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'The change could not be saved.')
    } finally {
      setBusy(false)
    }
  }

  const submit = () => {
    const problem = composerError(text, mode === 'later' ? sendAt : null, now())
    if (problem) { setError(problem); return }
    void run({
      op: 'schedule', text: text.trim(),
      start_at: mode === 'later' ? madridInputToIso(sendAt) : null,
      hold_on_reply: hold,
    }, () => setText(''))
  }

  const person = { profile_url: thread.profile_url, name: thread.name, lead_id: thread.lead_id, photo_path: thread.photo_path }

  return <>
    <div className="inbox-thread-head">
      <div className="inbox-thread-identity">
        {person.lead_id && person.photo_path
          ? <LeadAvatar lead={{ id: person.lead_id, photo_path: person.photo_path, full_name: person.name, profile_url: person.profile_url }} />
          : <InitialsAvatar name={person.name || profileName(person.profile_url)} />}
        <div>
          <div className="inbox-thread-title">
            <h2>{name}</h2>
            <span className="inbox-via" title={`Conversation of ${accountLabel}`}>via {accountLabel}</span>
          </div>
          <p>{thread.name ? thread.headline || thread.company || '' : profileName(thread.profile_url)}</p>
        </div>
      </div>
      <div className="inbox-thread-links">
        {thread.chat?.lh_last_checked_at && <span className="inbox-fresh" title="When Linked Helper last read this chat from LinkedIn. A newer reply shows up here after its next check.">
          Checked {businessTime(thread.chat.lh_last_checked_at, true)} · {BUSINESS_TIME_ZONE_LABEL}
        </span>}
        {threadUrl && <ExternalLinkButton variant="ghost" size="sm" icon={<MessageCircle aria-hidden="true" />} href={threadUrl} target="_blank" rel="noreferrer">Thread</ExternalLinkButton>}
        <ExternalLinkButton variant="ghost" size="sm" icon={<ExternalLink aria-hidden="true" />} href={thread.profile_url} target="_blank" rel="noreferrer">Profile</ExternalLinkButton>
      </div>
    </div>

    <div className="inbox-thread-scroll" aria-label="Conversation" ref={scrollRef}>
      {!thread.messages.length && !chain.length && <div className="inbox-empty"><MessageCircle size={20} aria-hidden="true" /> No messages synced for this conversation yet.</div>}
      {groups.map((group) => {
        const last = group.messages[group.messages.length - 1]
        return <div key={group.key} className={group.direction === 'in' ? 'inbox-group inbox-group--in' : 'inbox-group inbox-group--out'}>
          {group.startsDay && <div className="inbox-day">{replyDayHeading(last.sent_at, current)}</div>}
          {group.messages.map((message, index) => {
            const recalled = message.message_type === 'RECALLED'
            return <div key={message.id} className="inbox-group-item" data-message-id={message.id}>
              <MessageBubble
                direction={group.direction}
                tail={index === group.messages.length - 1}
                title={`${replyTime(message.sent_at, true)} · ${REPLY_TIME_ZONE_LABEL}`}
                body={recalled ? 'Message deleted' : message.body}
                className={recalled ? 'inbox-bubble-recalled' : ''}
              />
            </div>
          })}
          <time className="inbox-group-time" dateTime={last.sent_at} title={REPLY_TIME_ZONE_LABEL}>{replyTime(last.sent_at)}</time>
        </div>
      })}

      {chain.length > 0 && chainStatus && <section className="inbox-pending" aria-label="Waiting in Linked Helper">
        <div className="inbox-pending-head">
          <Badge tone={chainStatus.tone} icon={chainStatus.overdue ? <TriangleAlert size={14} aria-hidden="true" /> : <Clock size={14} aria-hidden="true" />}>{chainStatus.label}</Badge>
          <span>
            {chain[0].task_status === 'scheduled' && chain[0].task_start_at
              ? <>{chainStatus.overdue
                ? (chain.length > 1 ? `${chain.length} messages were due` : 'Was due')
                : (chain.length > 1 ? `${chain.length} messages go out together` : 'Goes out')} {businessTime(chain[0].task_start_at, true)} · {BUSINESS_TIME_ZONE_LABEL}</>
              : chain[0].task_status === 'unscheduled' ? 'Not scheduled. Nothing is sent until you set a time.'
                : chain[0].task_status === 'failed' ? 'Linked Helper could not send this.'
                  : 'Linked Helper has not scheduled this yet.'}
          </span>
        </div>
        {chainStatus.overdue && <p className="inbox-pending-note">The send time has passed. Linked Helper sends it once its runner is running on the notebook.</p>}
        {chain[0].last_error && chain[0].task_status === 'failed' && <p className="inbox-pending-note inbox-pending-note--danger">{chain[0].last_error}</p>}
        {chain.map((pending, index) => <div key={`${pending.pending_id}:${pending.lh_created_at}`} className="inbox-pending-item">
          <MessageBubble direction="out" tail={index === chain.length - 1} body={pending.body} className="inbox-bubble-pending" title={`Written ${businessTime(pending.lh_created_at, true)} · ${BUSINESS_TIME_ZONE_LABEL}`} />
          <div className="inbox-pending-actions">
            <Button variant="ghost" size="sm" icon={<Pencil aria-hidden="true" />} disabled={!readiness.ready || Boolean(lock) || busy} onClick={() => setEditing({ kind: 'edit', pending })}>Edit</Button>
            <Button variant="ghost" size="sm" icon={<Trash2 aria-hidden="true" />} disabled={!readiness.ready || Boolean(lock) || busy} onClick={() => setEditing({ kind: 'cancel', pending })}>Cancel</Button>
          </div>
        </div>)}
        <div className="inbox-pending-chat">
          {chain.length > 1 && <span className="inbox-pending-note">The time is shared by every message waiting in this chat.</span>}
          <Button variant="secondary" size="sm" icon={<CalendarClock aria-hidden="true" />} disabled={!readiness.ready || Boolean(lock) || busy} onClick={() => setEditing({ kind: 'time' })}>
            {chain[0].task_status === 'failed' ? 'Retry' : chain[0].task_status === 'unscheduled' ? 'Schedule' : 'Change time'}
          </Button>
          {chain[0].task_status === 'scheduled' && <Button variant="secondary" size="sm" icon={<Pause aria-hidden="true" />} disabled={!readiness.ready || Boolean(lock) || busy} onClick={() => void run({ op: 'unschedule' })}>Pause</Button>}
          {chain.length > 1 && <Button variant="ghost" size="sm" disabled={!readiness.ready || Boolean(lock) || busy} onClick={() => setEditing({ kind: 'cancel-all' })}>Cancel all</Button>}
        </div>
        {lock && <p className="inbox-pending-note" role="status">{lock}</p>}
      </section>}

      {jobLines.length > 0 && <ul className="inbox-jobs" aria-label="Changes sent to Linked Helper">
        {jobLines.map(({ job, line }) => <li key={job.id}>
          <StatusText tone={line.tone}>{line.text}</StatusText>
          <span className="inbox-job-meta">{job.created_by_name} · {businessTime(job.created_at, true)}</span>
          {job.status === 'queued' && job.origin === 'member' && <Button variant="ghost" size="sm" disabled={busy} onClick={() => { setBusy(true); setError(null); onWithdraw(job.id).catch((cause: unknown) => setError(cause instanceof Error ? cause.message : 'The change could not be withdrawn.')).finally(() => setBusy(false)) }}>Withdraw</Button>}
        </li>)}
      </ul>}
    </div>

    <form className="inbox-composer" noValidate onSubmit={(event) => { event.preventDefault(); submit() }} aria-label="Write a message">
      {!thread.chat
        ? <p className="inbox-composer-note" role="status">Linked Helper has no chat for this conversation yet, so a message cannot be sent from here.</p>
        : !readiness.ready ? <p className="inbox-composer-note" role="status">{readiness.reason}</p>
          : openJob ? <p className="inbox-composer-note" role="status">A change for this chat is on its way to Linked Helper. You can write again once it is applied.</p>
            : null}
      <TextareaField
        label="Message"
        labelHidden
        rows={3}
        maxLength={INBOX_MAX_BODY}
        placeholder={`Write to ${thread.name ?? 'this lead'}…`}
        value={text}
        disabled={!canWrite || busy}
        onChange={(event) => { setText(event.target.value); if (error) setError(null) }}
        onKeyDown={(event) => { if (event.key === 'Enter' && (event.metaKey || event.ctrlKey)) { event.preventDefault(); submit() } }}
      />
      <div className="inbox-composer-row">
        <SegmentedControl<Mode>
          label="When to send"
          value={mode}
          onChange={setMode}
          items={[{ id: 'now', label: 'Send now' }, { id: 'later', label: 'Send later' }]}
        />
        {mode === 'later' && <TextField
          className="inbox-composer-time"
          label={`Send at (${BUSINESS_TIME_ZONE_LABEL} time)`}
          labelHidden
          type="datetime-local"
          value={sendAt}
          min={isoToMadridInput(current)}
          disabled={!canWrite || busy}
          onChange={(event) => { setSendAt(event.target.value); if (error) setError(null) }}
        />}
        {mode === 'later' && <span className="inbox-composer-zone">{BUSINESS_TIME_ZONE_LABEL} time</span>}
        <span className="inbox-composer-count" aria-hidden={text.length < INBOX_MAX_BODY * 0.9}>{text.length > INBOX_MAX_BODY * 0.9 ? `${text.length.toLocaleString('en-GB')} / ${INBOX_MAX_BODY.toLocaleString('en-GB')}` : ''}</span>
        <Button variant="primary" type="submit" icon={mode === 'later' ? <CalendarClock aria-hidden="true" /> : <Send aria-hidden="true" />} disabled={!canWrite || !text.trim()} loading={busy}>
          {mode === 'later' ? 'Schedule' : 'Send now'}
        </Button>
      </div>
      {mode === 'later' && <Checkbox label="Pause it if the lead replies first" checked={hold} disabled={!canWrite || busy} onChange={(event) => setHold(event.target.checked)} />}
      {chain.length > 0 && canWrite && <p className="inbox-composer-note">This chat already has {chain.length === 1 ? 'a message' : `${chain.length} messages`} waiting. A new one joins {chain.length === 1 ? 'it' : 'them'}, and they all go out at the time you choose here.</p>}
      {canWrite && readiness.ready && readiness.note && <p className="inbox-composer-note">{readiness.note}</p>}
      {error && <p className="inbox-composer-error" role="alert">{error}</p>}
    </form>

    {editing?.kind === 'edit' && <EditDialog
      pending={editing.pending} now={now} busy={busy} error={error}
      onClose={() => { setEditing(null); setError(null) }}
      onSave={(body, startAt) => void run({ op: 'edit', pending_message_id: editing.pending.pending_id, text: body, start_at: startAt }, () => setEditing(null))}
    />}
    {editing?.kind === 'time' && chain[0] && <TimeDialog
      pending={chain[0]} count={chain.length} now={now} busy={busy} error={error}
      onClose={() => { setEditing(null); setError(null) }}
      onSave={(startAt) => void run({ op: 'reschedule', start_at: startAt }, () => setEditing(null))}
    />}
    {(editing?.kind === 'cancel' || editing?.kind === 'cancel-all') && <Dialog
      title={editing.kind === 'cancel-all' ? `Cancel all ${chain.length} messages?` : 'Cancel this message?'}
      size="sm"
      busy={busy}
      onRequestClose={() => { setEditing(null); setError(null) }}
      footer={<>
        <Button variant="secondary" disabled={busy} onClick={() => { setEditing(null); setError(null) }}>Keep</Button>
        <Button variant="danger" loading={busy} onClick={() => void run(
          editing.kind === 'cancel-all' ? { op: 'cancel_chat' } : { op: 'cancel_message', pending_message_id: editing.pending.pending_id },
          () => setEditing(null),
        )}>{editing.kind === 'cancel-all' ? 'Cancel all' : 'Cancel message'}</Button>
      </>}
    >
      <p className="inbox-dialog-text">{editing.kind === 'cancel-all' ? 'Every message waiting in this chat is deleted from Linked Helper.' : 'The message is deleted from Linked Helper.'} This cannot be undone.</p>
      {editing.kind === 'cancel' && <MessageBubble direction="out" body={editing.pending.body} className="inbox-bubble-pending" />}
      {error && <p className="inbox-composer-error" role="alert">{error}</p>}
    </Dialog>}
  </>
}

function futureStart(pending: InboxPending, now: Date): string | null {
  return pending.task_status === 'scheduled' && pending.task_start_at && new Date(pending.task_start_at).valueOf() > now.valueOf()
    ? pending.task_start_at : null
}

function EditDialog({ pending, now, busy, error, onClose, onSave }: {
  pending: InboxPending; now: () => Date; busy: boolean; error: string | null
  onClose: () => void; onSave: (body: string, startAt: string | null) => void
}) {
  const scheduled = futureStart(pending, now())
  const [body, setBody] = useState(pending.body)
  const [keep, setKeep] = useState(Boolean(scheduled))
  const [sendAt, setSendAt] = useState(scheduled ? isoToMadridInput(scheduled) : defaultSendTime(now()))
  const [problem, setProblem] = useState<string | null>(null)
  const save = () => {
    const invalid = composerError(body, keep ? sendAt : null, now())
    if (invalid) { setProblem(invalid); return }
    onSave(body.trim(), keep ? madridInputToIso(sendAt) : null)
  }
  return <Dialog
    title="Edit the message"
    description="Linked Helper pauses the chat while a message is edited."
    size="md"
    busy={busy}
    onRequestClose={onClose}
    footer={<>
      <Button variant="secondary" disabled={busy} onClick={onClose}>Close</Button>
      <Button variant="primary" loading={busy} onClick={save}>Save</Button>
    </>}
  >
    <div className="inbox-dialog-form">
      <TextareaField label="Message" rows={6} maxLength={INBOX_MAX_BODY} value={body} onChange={(event) => { setBody(event.target.value); setProblem(null) }} />
      <Checkbox label="Schedule it after the edit" hint={keep ? undefined : 'Left unchecked, the message stays paused until you set a time.'} checked={keep} onChange={(event) => setKeep(event.target.checked)} />
      {keep && <TextField label={`Send at (${BUSINESS_TIME_ZONE_LABEL} time)`} type="datetime-local" value={sendAt} min={isoToMadridInput(now())} onChange={(event) => { setSendAt(event.target.value); setProblem(null) }} />}
      {(problem || error) && <p className="inbox-composer-error" role="alert">{problem || error}</p>}
    </div>
  </Dialog>
}

function TimeDialog({ pending, count, now, busy, error, onClose, onSave }: {
  pending: InboxPending; count: number; now: () => Date; busy: boolean; error: string | null
  onClose: () => void; onSave: (startAt: string | null) => void
}) {
  const scheduled = futureStart(pending, now())
  const [sendAt, setSendAt] = useState(scheduled ? isoToMadridInput(scheduled) : defaultSendTime(now()))
  const [problem, setProblem] = useState<string | null>(null)
  const save = () => {
    const iso = madridInputToIso(sendAt)
    if (!iso || new Date(iso).valueOf() <= now().valueOf()) { setProblem('Pick a time in the future, or send now.'); return }
    onSave(iso)
  }
  return <Dialog
    title={pending.task_status === 'failed' ? 'Send again' : 'When to send'}
    description={count > 1 ? `Applies to all ${count} messages waiting in this chat.` : undefined}
    size="sm"
    busy={busy}
    onRequestClose={onClose}
    footer={<>
      <Button variant="secondary" disabled={busy} onClick={() => onSave(null)}>Send now</Button>
      <Button variant="primary" loading={busy} onClick={save}>Schedule</Button>
    </>}
  >
    <div className="inbox-dialog-form">
      <TextField label={`Send at (${BUSINESS_TIME_ZONE_LABEL} time)`} type="datetime-local" value={sendAt} min={isoToMadridInput(now())} onChange={(event) => { setSendAt(event.target.value); setProblem(null) }} />
      {(problem || error) && <p className="inbox-composer-error" role="alert">{problem || error}</p>}
    </div>
  </Dialog>
}
