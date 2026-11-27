/*
 * Local-only browser fixture API. This module is intentionally outside
 * frontend/api: ui-fixture-dev.mjs exposes it only from an ephemeral Vercel
 * project root and never changes the product functions.
 */

import { readFile, writeFile } from 'node:fs/promises'

const ACTOR_IDS = {
  admin: 'fixture-admin-00000000-0000-0000-0000-000000000001',
  member: 'fixture-member-00000000-0000-0000-0000-000000000002',
}

const DEFAULT_SCENARIO = process.env.UI_FIXTURE_SCENARIO || 'populated-admin'

async function currentScenario() {
  try {
    return (await readFile(process.env.UI_FIXTURE_STATE_FILE, 'utf8')).trim() || DEFAULT_SCENARIO
  } catch {
    return DEFAULT_SCENARIO
  }
}

const json = (body, status = 200, headers = {}) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json; charset=utf-8', ...headers },
  })

const page = (items) => ({ items, nextCursor: null, hasMore: false })

const instance = {
  id: 'fixture-instance',
  label: 'Fixture notebook',
  last_sync_at: '2026-09-22T08:00:00.000Z',
  agent_version: 'fixture',
  account_name: 'Fixture account',
  account_url: 'https://example.test/fixture-account',
  account_avatar: null,
  config: null,
  config_updated_at: null,
}

const campaign = {
  campaign_id: 'fixture-instance:1',
  instance_id: 'fixture-instance',
  campaign_name: 'Fixture outreach',
  status: 'active',
  runtime_status: 'running',
  is_archived: false,
  status_observed_at: '2026-09-22T08:00:00.000Z',
  status_source: 'fixture',
  status_raw: 'running',
  total_leads: 1,
  invites_sent: 1,
  connected: 1,
  first_messages: 1,
  accepted: 1,
  replies: 1,
  acceptance_rate: 100,
  reply_rate: 100,
  lifetime_acceptance_rate: 100,
  lifetime_reply_rate: 100,
  leads_added: 1,
  last_activity_at: '2026-09-21T12:00:00.000Z',
}

const member = (role) => ({
  id: role === 'admin' ? 1 : 2,
  userId: ACTOR_IDS[role],
  name: role === 'admin' ? 'Fixture Admin' : 'Fixture Member',
  email: `${role}@fixture.test`,
  role,
  active: true,
  createdAt: '2026-01-01T00:00:00.000Z',
})

const teamMember = (role) => ({
  id: role === 'admin' ? 1 : 2,
  name: role === 'admin' ? 'Fixture Admin' : 'Fixture Member',
  active: true,
  created_at: '2026-01-01T00:00:00.000Z',
  email: `${role}@fixture.test`,
  role,
})

function activeRole(scenario) {
  if (scenario === 'populated-member' || scenario === 'empty-member') return 'member'
  return 'admin'
}

function isEmpty(scenario) {
  return scenario === 'empty-admin' || scenario === 'empty-member'
}

function leadRows(scenario) {
  if (isEmpty(scenario)) return []
  return [{
    id: 'fixture-lead-00000000-0000-0000-0000-000000000001',
    instance_id: instance.id,
    campaign_id: campaign.campaign_id,
    profile_url: 'https://example.test/fixture-lead',
    full_name: 'Alex Fixture',
    headline: 'Product leader',
    company: 'Fixture Labs',
    added_at: '2026-09-20T09:00:00.000Z',
    invited_at: '2026-09-20T09:00:00.000Z',
    connected_at: '2026-09-20T10:00:00.000Z',
    first_message_at: '2026-09-20T11:00:00.000Z',
    replied_at: '2026-09-21T12:00:00.000Z',
    last_action_at: '2026-09-21T12:00:00.000Z',
    pipeline_stage: 'replied',
    pipeline_substatus: null,
    lost_reason: null,
    pipeline_stage_changed_at: '2026-09-21T12:00:00.000Z',
    assigned_to: null,
    gender: null,
    gender_confidence: null,
    gender_inferred_at: null,
    gender_model_version: null,
    demo_inferred_at: null,
    demo_model: null,
    photo_path: null,
    photo_synced_at: null,
  }]
}

/* Companies (ledger step 030): the fixture lead is linked to one Airtable
 * company by its contact slug; a second company has no linked people. */
const FIXTURE_COMPANY_LINK = { base_key: 'web2mob', record_id: 'recFixture0000001', name: 'Fixture Labs', method: 'contact_slug' }

function companyRows(scenario) {
  if (isEmpty(scenario)) return []
  return [{
    base_key: 'web2mob', record_id: 'recFixture0000001', name: 'Fixture Labs', website: 'https://fixture.test',
    domain: 'fixture.test', linkedin_url: 'https://www.linkedin.com/company/fixture-labs', hq_country: 'Portugal',
    country_code: 'PT', country_name: 'Portugal', industry: 'Software', employees: 42, ai_niche: 'Sales tooling',
    approve_status: 'Approve', leads: 1, invited: 1, connected: 1, accepted_of_invited: 1, first_message: 1,
    replied: 1, p3: 0, last_activity: '2026-09-21T12:00:00.000Z', accounts: 1, accept_rate: 1,
  }, {
    base_key: 'healthcare_services', record_id: 'recFixture0000002', name: 'Quill Care', website: 'https://quill.test',
    domain: 'quill.test', linkedin_url: null, hq_country: 'Somewhere Remote', country_code: null, country_name: null,
    industry: 'Healthcare', employees: null, ai_niche: null, approve_status: 'New', leads: 0, invited: 0,
    connected: 0, accepted_of_invited: 0, first_message: 0, replied: 0, p3: 0, last_activity: null, accounts: 0,
    accept_rate: null,
  }]
}

function companiesPage(scenario, search) {
  const scope = search.get('scope') ?? 'linked'
  const q = (search.get('q') ?? '').toLowerCase()
  const country = search.get('country')
  const scoped = companyRows(scenario).filter((row) => scope === 'all' || row.leads > 0)
  const items = scoped.filter((row) =>
    (!q || `${row.name} ${row.domain}`.toLowerCase().includes(q)) &&
    (!country || (country === 'unknown' ? row.country_code === null : row.country_code === country)))
  const facet = (key, label = (row) => row[key]) => [...new Map(scoped.filter((row) => row[key] != null)
    .map((row) => [row[key], { value: row[key], label: label(row), count: scoped.filter((r) => r[key] === row[key]).length }])).values()]
  return {
    items, total: items.length, allTotal: scoped.length,
    facets: {
      countries: facet('country_code', (row) => row.country_name),
      industries: facet('industry'), bases: facet('base_key'), approveStatuses: facet('approve_status'),
    },
  }
}

function companyDetail(scenario, base, recordId) {
  const row = companyRows(scenario).find((company) => company.base_key === base && company.record_id === recordId)
  if (!row) return null
  return {
    ...row, founded_year: 2019, description: 'Fixture Labs builds synthetic data for dashboards. '.repeat(8).trim(),
    summary: null, keywords: 'fixtures, testing', web_app_link: null, airtable_created: '2026-01-01T00:00:00.000Z',
    airtable_modified: '2026-09-01T00:00:00.000Z', synced_at: '2026-09-22T08:00:00.000Z', maturing: 0,
    fields: {
      'Company Name': row.name, Website: row.website, 'HQ country': row.hq_country, Industry: row.industry,
      '# Employees': row.employees, 'AI niche': row.ai_niche, 'Approve status': row.approve_status,
      Keywords: ['fixtures', 'testing'], Verified: true,
      Logo: [{ url: 'https://fixture.test/logo.png', filename: 'logo.png' }],
      Description: 'Fixture Labs builds synthetic data for dashboards. '.repeat(8).trim(),
    },
  }
}

function countriesFunnel(scenario, search) {
  const axis = search.get('axis') === 'company' ? 'company' : 'lead'
  const placed = isEmpty(scenario) ? [] : [
    { iso2: 'PT', name: 'Portugal', region: 'Europe', people: 1, invited: 1, accepted: 1, replied: 1, p3: 0, companies: 1, maturing: 0, accept_rate: 1, reply_rate: 1, p3_rate: 0, maturing_share: 0, maturing_flag: false },
    { iso2: null, name: 'Unknown', region: null, people: 1, invited: 1, accepted: 0, replied: 0, p3: 0, companies: 0, maturing: 1, accept_rate: 0, reply_rate: 0, p3_rate: 0, maturing_share: 1, maturing_flag: true },
  ]
  return {
    axis, rows: placed, unresolved: isEmpty(scenario) ? [] : [{ value: 'Somewhere Remote', people: 1, companies: 1 }],
    totals: { people: placed.length, invited: placed.length, accepted: 1, replied: 1, p3: 0, maturing: 1 },
    unlinked_people: axis === 'company' && !isEmpty(scenario) ? 1 : 0,
  }
}

function unlinkedPage(scenario) {
  const items = isEmpty(scenario) ? [] : [{
    instance_id: instance.id, profile_url: 'https://example.test/unlinked-lead', full_name: 'Robin Unlinked',
    headline: 'Head of Operations', company: 'Harbor Analytics', country_code: 'GB', location: 'London, United Kingdom',
    invited: true, replied: false, last_action_at: '2026-09-19T12:00:00.000Z', campaigns: [campaign.campaign_name],
  }]
  return { items, total: items.length, allTotal: items.length }
}

function messageRows(scenario) {
  if (isEmpty(scenario)) return []
  return [{
    id: 1,
    instance_id: instance.id,
    campaign_id: campaign.campaign_id,
    profile_url: 'https://example.test/fixture-lead',
    direction: 'in',
    body: 'Thanks for reaching out — happy to chat.',
    sent_at: '2026-09-21T12:00:00.000Z',
    sentiment: 'positive',
    reason: null,
    classified_at: null,
    classified_model: null,
    intent_level: 'p2',
    intent_reason: null,
    intent_classified_at: null,
    intent_classified_model: null,
    intent_taxonomy_version: null,
    source: 'fixture',
  }]
}

/* One overdue follow-up on the fixture lead, owned by the admin, so the
 * Follow-ups queue and the Leads "Next follow-up" column render populated. */
function followUpStateRows(scenario) {
  if (isEmpty(scenario)) return []
  return [{
    instance_id: instance.id,
    profile_url: 'https://example.test/fixture-lead',
    next_follow_up_date: '2026-09-20',
    owner_id: 1,
    revision: 1,
    last_event_id: null,
    last_mutation_id: null,
    created_at: '2026-09-19T09:00:00.000Z',
    updated_at: '2026-09-19T09:00:00.000Z',
    updated_by: 'Fixture Admin',
    archived_at: null,
  }]
}

function latestMessageRows(scenario) {
  if (isEmpty(scenario)) return []
  return [{
    instance_id: instance.id,
    profile_url: 'https://example.test/fixture-lead',
    message_id: 1,
    direction: 'in',
    body: 'Thanks for reaching out — happy to chat.',
    sent_at: '2026-09-21T12:00:00.000Z',
    source: 'fixture',
  }]
}

/* The drawer's thread for the fixture lead: our first message, their reply,
 * and one imported message so the edit/delete controls render. */
/* The preview shows the real fixture lead first, then four synthetic replies so
 * the five-row limit, a long unbroken reply and multi-line copy are all visible. */
function campaignPreview(scenario) {
  const [lead] = leadRows(scenario)
  const extra = [
    ['Jordan Sample', 'Sample Systems', 'Not right now, maybe next quarter.', 'neutral', null],
    ['Casey Example', 'Example Group', 'Could you send more detail on pricing and how onboarding works for a 40-person sales team?\nWe are evaluating two other vendors this month.', 'positive', 'p3'],
    ['Riley Demo', 'Demo & Co', 'Please remove me from your list.', 'negative', null],
    ['Morgan Placeholder', 'Placeholder Inc', 'Sure — here is our deck: https://example.test/a-very-long-unbroken-link-that-should-wrap-inside-the-dialog-instead-of-widening-it', 'positive', 'p2'],
  ].map(([name, company, body, sentiment, intent], i) => ({
    lead: { ...lead, id: `fixture-preview-lead-${i}`, full_name: name, company, profile_url: `https://example.test/preview-${i}` },
    reply: { body, sent_at: `2026-09-2${Math.max(0, 1 - i) || 0}T0${8 - i}:15:00.000Z`, sentiment, reason: null },
    highestIntent: intent,
  }))
  return {
    campaign: { campaign_id: campaign.campaign_id, campaign_name: campaign.campaign_name, instance_id: instance.id },
    leads: [
      { lead, reply: { body: 'Thanks for reaching out — happy to chat.', sent_at: '2026-09-21T12:00:00.000Z', sentiment: 'positive', reason: null }, highestIntent: 'p2' },
      ...extra,
    ],
    steps: [
      { step_index: 0, step_label: 'Invite', step_type: 'InvitePerson', template_body: 'Hi {firstName} — saw your work at {companyName}. Would love to connect.' },
      { step_index: 2, step_label: 'Message', step_type: 'MessageToPerson', template_body: 'Thanks for connecting, {firstName}.\n\nQuick question: how does your team run follow-ups today?' },
      { step_index: 4, step_label: 'Message', step_type: 'MessageToPerson', template_body: 'Following up — worth a 15-minute call next week?' },
    ],
  }
}

function threadRows(scenario) {
  if (isEmpty(scenario)) return []
  const base = { sentiment: null, reason: null, classified_model: null, intent_level: null, intent_reason: null, intent_classified_model: null }
  return [
    { ...base, id: 11, direction: 'out', body: 'Hi Alex — saw Fixture Labs is hiring for payouts. Worth a quick chat?', sent_at: '2026-09-20T11:00:00.000Z', source: 'fixture' },
    { ...base, id: 1, direction: 'in', body: 'Thanks for reaching out — happy to chat.', sent_at: '2026-09-21T12:00:00.000Z', source: 'fixture', sentiment: 'positive', intent_level: 'p2' },
    { ...base, id: 12, direction: 'out', body: 'Great — does Tuesday 10:00 work?', sent_at: '2026-09-21T12:30:00.000Z', source: 'manual' },
  ]
}

/* Manual review is switched on for the fixture tenant, with one conversation
 * in the queue: the fixture lead's positive reply, not yet reviewed. Saving a
 * review is a write and is refused by the pipeline endpoint like every other. */
function replyCapabilities(role) {
  return {
    available: true, active: true, manual_ready: true, mode: 'manual',
    members: [{ id: role === 'admin' ? 1 : 2, name: role === 'admin' ? 'Fixture Admin' : 'Fixture Member', active: true }],
    instances: [{ id: instance.id, label: instance.account_name || instance.label }],
    campaigns: [{ id: campaign.campaign_id, name: campaign.campaign_name, instance_id: instance.id }],
  }
}

/* The review queue: the fixture lead first, then enough synthetic
 * conversations to scroll, page (REPLY_PAGE_SIZE per page) and show every row
 * shape — a name or the unknown-contact identifier, inbound or outbound last,
 * pending or reviewed. Only the fixture lead has a `leads` row. */
const REPLY_PAGE_SIZE = 10
const FIXTURE_LEAD_PROFILE = 'https://example.test/fixture-lead'
const QUEUE_PEOPLE = [
  ['Jordan Sample', 'Sample Systems', 'Not right now, maybe next quarter.', 'in', 1],
  [null, null, 'Thanks, it is a pleasure to have you in my network', 'in', 1],
  ['Casey Example', 'Example Group', 'Could you send more detail on pricing and onboarding for a 40-person team?', 'in', 2],
  ['Riley Demo', 'Demo & Co', 'Following up — worth a 15-minute call next week?', 'out', 0],
  [null, null, 'Likewise :)', 'in', 1],
  ['Morgan Placeholder', 'Placeholder Inc', 'Sure — here is our deck.', 'in', 0],
  ['Taylor Specimen', 'Specimen Labs', 'Who handles regression testing before a release?', 'out', 0],
  ['Avery Mock', 'Mockingbird', 'Please remove me from your list.', 'in', 1],
  ['Quinn Stub', 'Stub Studio', 'Interesting — what does it cost?', 'in', 1],
  [null, null, 'Hi!', 'in', 1],
  ['Drew Dummy', 'Dummy Data', 'Happy to connect.', 'in', 0],
  ['Sam Proxy', 'Proxy Partners', 'Let me check with my CTO and come back.', 'in', 1],
  ['Charlie Double', 'Double Take', 'Thanks for connecting, Charlie.', 'out', 0],
  ['Jamie Sketch', 'Sketchworks', 'Not interested, thanks.', 'in', 0],
  ['Robin Draft', 'Draft House', 'Can we talk on Thursday?', 'in', 2],
  ['Parker Trial', 'Trial & Error', 'Sounds good.', 'in', 1],
  ['Kendall Pilot', 'Pilot Point', 'What integrations do you support?', 'in', 1],
]
const UNKNOWN_SLUGS = ['david-glauber-1b1961191', 'marina-fernandez-21443776', 'ACoAABkq3xYBmP0-fixture']

/* Named rows have a `leads` row and a synced photo; unknown contacts have
 * neither. Photos are only served in the `photos-admin` scenario. */
const queueLeadId = (index) => `fixture-queue-lead-00000000-0000-4000-8000-${String(index).padStart(12, '0')}`
/* One lead's photo is a broken image, to prove the initials fallback. */
const BROKEN_PHOTO_INDEX = 3

function queueRow(profile_url, name, company, snippet, direction, pending, index) {
  const sent = new Date(Date.UTC(2026, 8, 21, 12, 0) - index * 47 * 60 * 1000).toISOString()
  return {
    instance_id: instance.id, profile_url,
    name, company, headline: name ? `${company} · Head of Sales` : null, campaign_id: campaign.campaign_id,
    lead_id: name ? queueLeadId(index) : null, photo_path: name ? `${instance.id}/queue-${index}.jpg` : null,
    latest_snippet: snippet, latest_direction: direction,
    latest_sent_at: sent, selected_message_id: 100 + index * 10 + 3, pending_count: pending,
    owner_id: null, action: pending ? null : 'needs_reply', next_follow_up_date: null, do_not_contact: false,
    review_revision: 0, workflow_revision: 0, revision: 0, inbound_revision: 1, acknowledged_inbound_revision: pending ? 0 : 1,
  }
}

function replyQueue(scenario) {
  if (isEmpty(scenario)) return []
  let unknown = 0
  return [
    {
      ...queueRow(FIXTURE_LEAD_PROFILE, 'Alex Fixture', 'Fixture Labs', 'Thanks for reaching out — happy to chat.', 'in', 1, 0),
      headline: 'Product leader', selected_message_id: 1,
      lead_id: leadRows(scenario)[0]?.id ?? null,
    },
    ...QUEUE_PEOPLE.map(([name, company, snippet, direction, pending], i) => {
      const slug = name ? name.toLowerCase().replace(/\s+/g, '-') : UNKNOWN_SLUGS[unknown++ % UNKNOWN_SLUGS.length]
      return queueRow(`https://www.linkedin.com/in/${slug}`, name, company, snippet, direction, pending, i + 1)
    }),
  ]
}

const PHOTO_COLOURS = ['#7c9cbf', '#b58f6e', '#8fae8b', '#a58bb8', '#c28f8f', '#6fa3a8']
/* A local, generated portrait: a flat head-and-shoulders silhouette. */
function fixturePhoto(index) {
  const colour = PHOTO_COLOURS[index % PHOTO_COLOURS.length]
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><rect width="64" height="64" fill="${colour}"/><circle cx="32" cy="25" r="12" fill="#f3e3d3"/><path d="M10 64c2-14 11-22 22-22s20 8 22 22z" fill="#f3e3d3"/></svg>`
  return `data:image/svg+xml;base64,${Buffer.from(svg).toString('base64')}`
}

function leadPhotoUrls(scenario, ids) {
  if (scenario !== 'photos-admin') return []
  const expiresAt = new Date(Date.now() + 5 * 60 * 1000).toISOString()
  return ids.flatMap((leadId) => {
    const match = /-(\d{12})$/.exec(leadId)
    if (!leadId.startsWith('fixture-queue-lead-') || !match) return []
    const index = Number(match[1])
    return [{ leadId, url: index === BROKEN_PHOTO_INDEX ? 'data:image/png;base64,broken' : fixturePhoto(index), expiresAt }]
  })
}

function replyInboxPage(scenario, search) {
  const query = (search.get('query') ?? '').toLowerCase()
  const rows = replyQueue(scenario).filter((row) => !query || `${row.name ?? ''} ${row.company ?? ''} ${row.profile_url}`.toLowerCase().includes(query))
  const offset = Math.max(0, Number(search.get('cursor') ?? 0) || 0)
  const next = offset + REPLY_PAGE_SIZE
  return { items: rows.slice(offset, next), next_cursor: next < rows.length ? String(next) : null }
}

/* A synthetic thread for every queued conversation: grouped runs on both
 * sides, a run that crosses Madrid midnight (21:55Z and 22:10Z are 23:55 and
 * 00:10 in CEST) and one imported message. */
function syntheticThread(row, index) {
  const base = 100 + index * 10
  const message = (offset, direction, body, sent_at, source = 'fixture') => ({
    id: base + offset, instance_id: instance.id, profile_url: row.profile_url, campaign_id: campaign.campaign_id,
    direction, body, sent_at, source, review: null,
  })
  return [
    message(0, 'out', 'Hi — saw your team is hiring for sales. Glad to connect!', '2026-09-19T15:52:00.000Z'),
    message(1, 'out', 'Quick question: how do you run follow-ups today?', '2026-09-19T15:53:00.000Z'),
    message(2, 'in', 'Hey, thanks for the note.', '2026-09-20T21:55:00.000Z'),
    message(3, 'in', row.latest_direction === 'in' ? row.latest_snippet : 'Let me think about it.', '2026-09-20T22:10:00.000Z'),
    message(4, 'out', 'Imported from LinkedIn by hand: sure, Tuesday works.', '2026-09-21T09:00:00.000Z', 'manual'),
  ]
}

function replyThread(scenario, profileUrl) {
  if (!profileUrl || profileUrl === FIXTURE_LEAD_PROFILE) return replyThreadRows(scenario)
  const queue = replyQueue(scenario)
  const index = queue.findIndex((row) => row.profile_url === profileUrl)
  return index > 0 ? syntheticThread(queue[index], index) : null
}

function replyThreadRows(scenario) {
  return threadRows(scenario).map((message) => ({
    id: message.id, instance_id: instance.id, profile_url: FIXTURE_LEAD_PROFILE,
    campaign_id: campaign.campaign_id, direction: message.direction, body: message.body,
    sent_at: message.sent_at, source: message.source, review: null,
  }))
}

/* The dashboard inbox (ledger step 030). The conversations are the reply
 * queue's; on top of them: one chat with a message scheduled in Linked Helper,
 * one whose send time has passed, one with a change still on its way to the
 * notebook. Times are relative to now so "scheduled" stays in the future.
 * Writes stay refused like every other fixture mutation. */
const inboxAt = (minutes) => new Date(Date.now() + minutes * 60_000).toISOString()
const INBOX_STATE = () => ({ capable: true, error_code: null, runner_status: 'Idle', reported_at: inboxAt(-2) })

function inboxPendingFor(index) {
  if (index === 0) return [{ pending_id: 1, body: 'Thanks, Alex. Would Tuesday 10:00 work for a short call?', prev_pending_id: null, lh_created_at: inboxAt(-30), lh_updated_at: null, task_status: 'scheduled', task_start_at: inboxAt(60 * 20), last_error: null }]
  if (index === 2) return [
    { pending_id: 2, body: 'Following up on my note from last week.', prev_pending_id: null, lh_created_at: inboxAt(-300), lh_updated_at: null, task_status: 'scheduled', task_start_at: inboxAt(-90), last_error: null },
    { pending_id: 3, body: 'Happy to send the two-page overview if that is easier.', prev_pending_id: 2, lh_created_at: inboxAt(-299), lh_updated_at: null, task_status: 'scheduled', task_start_at: inboxAt(-90), last_error: null },
  ]
  return []
}

function inboxJobsFor(index) {
  if (index !== 4) return []
  return [{ id: '00000000-0000-4000-8000-00000000j004', action: 'schedule', origin: 'member', status: 'queued', body: 'Sounds good, sending details now.', start_at: null, pending_message_id: null, pending_created_at: null, hold_on_reply: true, error_code: null, error_detail: null, created_by_name: 'Fixture Admin', created_at: inboxAt(-1), applied_at: null, finished_at: null, left_queue: false }]
}

function inboxChats(scenario, search) {
  const view = search.get('view') ?? 'all'
  const term = (search.get('q') ?? '').trim().toLowerCase()
  return replyQueue(scenario).map((row, index) => {
    const pending = inboxPendingFor(index)
    const jobs = inboxJobsFor(index)
    return {
      instance_id: row.instance_id, chat_id: 1500 + index, profile_url: row.profile_url, li_thread_id: `2-fixture-${index}`,
      lh_last_checked_at: inboxAt(-45), name: row.name, headline: row.headline, company: row.company,
      lead_id: row.lead_id, photo_path: row.photo_path, latest_body: row.latest_snippet, latest_direction: row.latest_direction,
      sort_at: row.latest_sent_at, pending_count: pending.length, task_status: pending[0]?.task_status ?? null,
      task_start_at: pending[0]?.task_start_at ?? null, last_error: null,
      job_status: jobs[0]?.status ?? null, job_action: jobs[0]?.action ?? null,
    }
  }).filter((chat) => (!term || `${chat.name ?? ''} ${chat.company ?? ''} ${chat.profile_url}`.toLowerCase().includes(term))
    && (view === 'all'
      || (view === 'needs_reply' && chat.latest_direction === 'in' && !chat.pending_count && !chat.job_status)
      || (view === 'scheduled' && (chat.pending_count > 0 || chat.job_status))))
}

function inboxThread(scenario, profileUrl) {
  const rows = replyQueue(scenario)
  const index = rows.findIndex((row) => row.profile_url === profileUrl)
  if (index < 0) return null
  const row = rows[index]
  const messages = (replyThread(scenario, profileUrl) ?? []).map((message) => ({
    id: message.id, direction: message.direction, body: message.body, sent_at: message.sent_at, message_type: 'DEFAULT', source: 'sync',
  }))
  return {
    instance_id: row.instance_id, profile_url: row.profile_url, name: row.name, headline: row.headline, company: row.company,
    lead_id: row.lead_id, photo_path: row.photo_path,
    chat: { chat_id: 1500 + index, li_thread_id: `2-fixture-${index}`, lead_person_id: 9000 + index, last_message_at: row.latest_sent_at, lh_last_checked_at: inboxAt(-45) },
    state: INBOX_STATE(), messages, pending: inboxPendingFor(index), jobs: inboxJobsFor(index),
  }
}

function inboxAccounts(scenario) {
  const chats = isEmpty(scenario) ? [] : inboxChats(scenario, new URLSearchParams())
  return [{
    instance_id: instance.id, label: instance.label, account_name: instance.account_name, account_avatar: null,
    last_sync_at: inboxAt(-20), ...INBOX_STATE(), chats_synced_at: inboxAt(-20),
    chat_count: chats.length, pending_chats: chats.filter((chat) => chat.pending_count > 0).length,
  }]
}

function savedSearchRows(scenario) {
  if (isEmpty(scenario)) return []
  const row = (id, name, platform, extra = {}) => ({
    id, name, platform, description: null, include_keywords: [], exclude_keywords: [], boolean_query: null,
    filters: {}, notes: null, author: 'Fixture Admin', archived: false, hypothesis_id: null,
    created_at: '2026-09-01T00:00:00.000Z', updated_at: '2026-09-20T00:00:00.000Z', ...extra,
  })
  return [
    row(1, 'Fintech VPs, US, 200–1000', 'Apollo', {
      description: 'Revenue leaders at growth-stage fintechs.',
      include_keywords: ['fintech', 'payments'], exclude_keywords: ['intern'],
      boolean_query: '("VP Sales" OR "Head of Sales") NOT intern', filters: { seniority: ['vp', 'head'], employees: 200 },
    }),
    row(2, 'Operations leaders in logistics and freight forwarding — wave 4 of the long-running outbound programme', 'Sales Navigator', {
      notes: 'Long name on purpose: card titles must wrap.',
    }),
    row(3, 'Retired list', 'Apollo', { archived: true }),
  ]
}

const STAMP = { created_at: '2026-09-01T00:00:00.000Z', updated_at: '2026-09-20T00:00:00.000Z' }

function strategyRows(scenario) {
  if (isEmpty(scenario)) return { icps: [], icpPersonas: [], icpIndustries: [], hypotheses: [], hypothesisCampaigns: [] }
  return {
    icps: [{
      id: 1, name: 'Growth-stage fintech', airtable_url: null, main_product: 'Payments API', core_sphere: 'Fintech',
      secondary_sphere: 'B2B SaaS', product_stage: 'Scale-up', monetization: 'Usage-based', features_note: null,
      purchase_triggers: ['New funding round'], features: ['Instant payouts'], company_countries: ['US', 'DE'],
      company_headcount: '200–1000', company_age: '3–8 years', apollo_industries: ['Financial Services'], funding: 'Series B+',
      dev_team_availability: null, dev_team_location: null, exclude_keywords: ['crypto'], archived: false, ...STAMP,
    }],
    icpPersonas: [{
      id: 1, icp_id: 1, kind: 'Head of Revenue', job_titles: ['VP Sales', 'CRO'], age_range: null, location: 'US',
      background: null, profile_status: null, connections_note: null, followers_note: null, sort: 0, ...STAMP,
    }],
    icpIndustries: [{ id: 1, icp_id: 1, name: 'Payments', include_keywords: ['payments', 'acquiring'], ...STAMP }],
    hypotheses: [
      { id: 1, name: 'Founders respond to payout-speed pain', icp_id: 1, description: 'Lead with instant payouts.', archived: false, ...STAMP },
      { id: 2, name: 'Unassigned idea', icp_id: null, description: null, archived: false, ...STAMP },
    ],
    hypothesisCampaigns: [{ hypothesis_id: 1, campaign_id: campaign.campaign_id, created_at: STAMP.created_at }],
  }
}

function snapshot(scenario) {
  return {
    instances: isEmpty(scenario) ? [] : [instance],
    campaigns: isEmpty(scenario) ? [] : [campaign],
    leads: leadRows(scenario),
    messages: messageRows(scenario),
    pipelineEvents: [],
    conversationReplyIntents: [],
    annotations: [],
    steps: [],
    syncRuns: [],
    followUpStates: followUpStateRows(scenario),
    latestConversationMessages: latestMessageRows(scenario),
    followUpsAvailable: true,
    savedSearches: savedSearchRows(scenario),
    ...strategyRows(scenario),
    campaignSequenceContext: null,
  }
}

function inRange(timestamp, search) {
  if (!timestamp) return false
  const from = search.get('from')
  const to = search.get('to')
  const day = timestamp.slice(0, 10)
  return (!from || day >= from) && (!to || day <= to)
}

function overviewCohort(scenario, search) {
  const leads = leadRows(scenario)
  const invited = leads.filter((lead) => inRange(lead.invited_at, search))
  return {
    leads: invited.length,
    invited: invited.length,
    connected: invited.filter((lead) => lead.connected_at).length,
    messaged: invited.filter((lead) => lead.connected_at && lead.first_message_at).length,
    replied: invited.filter((lead) => lead.connected_at && lead.replied_at).length,
  }
}

function overviewSystemTotals(scenario, search) {
  const cohort = overviewCohort(scenario, search)
  return {
    leads: leadRows(scenario).filter((lead) => inRange(lead.added_at, search)).length,
    invited: cohort.invited,
    connected: cohort.connected,
    messaged: cohort.messaged,
    replied: cohort.replied,
  }
}

function eventTotals(scenario, search) {
  const leads = leadRows(scenario)
  const count = (field) => leads.filter((lead) => inRange(lead[field], search)).length
  return { invited: count('invited_at'), connected: count('connected_at'), replied: count('replied_at') }
}

function analyticsTotals(scenario, search) {
  const leads = leadRows(scenario)
  const count = (field) => leads.filter((lead) => inRange(lead[field], search)).length
  return {
    leads: count('added_at'), invited: count('invited_at'), connected: count('connected_at'),
    messaged: count('first_message_at'), replied: count('replied_at'),
    acceptedOfInvited: leads.filter((lead) => lead.invited_at && inRange(lead.connected_at, search)).length,
    repliedOfConnected: leads.filter((lead) => lead.connected_at && inRange(lead.replied_at, search)).length,
  }
}

/* Sentiment analysis (op=replies.analytics): every message in the fixture is
 * the one positive, reviewed reply, so the page renders its populated path —
 * metrics, the weekly trend and the account/campaign comparison all non-zero —
 * on `populated-*` scenarios, and its `!hasDialogues` empty state on
 * `empty-*` ones. Real accuracy against `filters.from`/`to` is not the point;
 * this only has to satisfy `parseAnalytics`'s shape. */
function repliesAnalytics(scenario) {
  const messages = messageRows(scenario)
  const total = messages.length
  const positive = messages.filter((m) => m.sentiment === 'positive').length
  const met = (numerator, denominator = total) => ({ numerator, denominator, rate: denominator ? numerator / denominator : null })
  const zero = met(0, total)
  return {
    coverage: {
      dialogues: met(total), messages: met(total), full_dialogues: met(total),
      unreviewed_dialogues: zero, latest_unreviewed: zero, only_auto: zero,
      weekly_volume: met(total), unreviewed_intent: zero, legacy_ai: zero,
    },
    sentiment: {
      positive: met(positive), neutral: zero, negative: zero, objection: zero, referral: zero, auto: zero,
      business_rate: zero,
    },
    reasons: {},
    weekly_trend: total === 0 ? [] : [{
      week: messages[0].sent_at.slice(0, 10),
      messages: total,
      reviewed: total,
      coverage: met(total),
      volume: met(total),
      sentiment: { positive, neutral: 0, negative: 0, objection: 0, referral: 0, auto: 0 },
    }],
    workflow: { needs_confirmation: zero, resolved: met(positive) },
    comparison: isEmpty(scenario) ? [] : [
      { kind: 'account', id: instance.id, name: instance.label, volume: total, coverage: met(total), neg_objection: zero },
      { kind: 'campaign', id: campaign.campaign_id, name: campaign.campaign_name, volume: total, coverage: met(total), neg_objection: zero },
    ],
    dataset_at: '2026-09-22T08:00:00.000Z',
  }
}

const deployment = (over = {}) => ({
  key: 'fixture-deployment-1', lineage: 'publish', campaign_id: campaign.campaign_id,
  campaign_name: campaign.campaign_name, campaign_status: 'active', runtime_status: 'running',
  is_archived: false, status_observed_at: campaign.status_observed_at, status_source: 'fixture',
  status_raw: 'running', instance_id: instance.id, account_name: instance.account_name,
  account_avatar: null, last_sync_at: instance.last_sync_at, sequence_revision: 3, branch_id: null,
  branch_letter: null, publish_status: 'success', awaiting_sync: false, leads: 1, replies: 1, p3: 0,
  latest_reply: null, ...over,
})

function sequenceHub(scenario) {
  if (isEmpty(scenario)) return { items: [], newestReplies: [] }
  const item = (over) => ({
    revision: null, archived: false, branch_count: 0, updated_at: STAMP.updated_at,
    deployment_count: 1, account_count: 1, leads: 1, replies: 1, p3: 0, latest_reply: null, ...over,
  })
  return {
    items: [
      item({
        id: 'managed:fixture-sequence', kind: 'managed', source: 'builder',
        sequence_document_id: 'fixture-sequence', name: 'Fixture founder sequence', revision: 3,
        deployments: [deployment(), deployment({
          key: 'fixture-deployment-2', campaign_id: null, campaign_name: 'Fixture follow-up wave',
          runtime_status: 'paused', status_raw: 'paused', publish_status: 'publishing', awaiting_sync: true, leads: 0, replies: 0,
        })],
        deployment_count: 2,
      }),
      item({
        id: 'external:fixture-lh', kind: 'external', source: 'linked_helper', sequence_document_id: null,
        name: 'Hand-built Linked Helper flow',
        deployments: [deployment({
          key: 'fixture-deployment-3', lineage: 'external', campaign_id: null, campaign_name: 'Old manual campaign',
          runtime_status: 'completed', status_raw: 'completed', is_archived: null, publish_status: null, leads: 4, replies: 0,
        })],
      }),
    ],
    newestReplies: [],
  }
}

function sequenceRecords(scenario) {
  if (isEmpty(scenario)) return []
  const document = {
    version: 1,
    steps: [
      { id: 'step-connection', kind: 'connection', variations: [{ id: 'v1', label: 'Variation 1', text: 'Hi {firstName} — saw your work at {companyName}.' }] },
      { id: 'step-1', kind: 'message', variations: [{ id: 'v2', label: 'Variation 1', text: 'Thanks for connecting. One question about your outreach.' }, { id: 'v3', label: 'Variation 2', text: 'Quick one: how do you run follow-ups today?' }] },
      { id: 'step-2', kind: 'message', variations: [{ id: 'v4', label: 'Variation 1', text: 'Following up, {firstName} — worth a 15-minute call?' }] },
    ],
    branches: [
      { id: 'branch-a', name: 'A', selections: { 'step-connection': 'v1', 'step-1': 'v2', 'step-2': 'v4' } },
      { id: 'branch-b', name: 'B', selections: { 'step-connection': 'v1', 'step-1': 'v3', 'step-2': 'v4' } },
    ],
    sampleData: { firstName: 'Alex', companyName: 'Northstar Labs', jobTitle: 'VP of Product', senderName: 'You' },
  }
  const base = {
    document, created_by: 'fixture-member', created_by_name: 'Fixture Admin', updated_by: 'fixture-member',
    updated_by_name: 'Fixture Admin', ...STAMP,
  }
  return [
    { ...base, id: 'fixture-sequence', name: 'Fixture founder sequence', revision: 3, archived: false },
    { ...base, id: 'fixture-sequence-old', name: 'Retired intro test', revision: 1, archived: true },
  ]
}

/** `/api/playbook` is the Sequence Builder's POST endpoint. Listing is a read,
 *  so the fixture answers it; every other action is still refused. */
export async function playbookFixture(request) {
  const scenario = await currentScenario()
  let action = null
  try { action = (await request.clone().json())?.action ?? null } catch { /* not JSON */ }
  if (request.method === 'POST' && action === 'list_sequences') {
    if (scenario === 'error' || scenario === 'read-error') return json({ error: 'Fixture read failure' }, 503)
    return json({ sequences: sequenceRecords(scenario) })
  }
  if (request.method === 'POST' && READ_ACTIONS.has(action)) {
    if (scenario === 'error' || scenario === 'read-error') return json({ error: 'Fixture read failure' }, 503)
    if (action === 'get_sequence') {
      let id = null
      try { id = (await request.clone().json())?.id ?? null } catch { /* not JSON */ }
      const detail = sequenceDetail(scenario, id)
      return detail ? json(detail) : json({ error: 'Sequence not found' }, 404)
    }
    if (action === 'list_sequence_publish_targets') return json({ targets: isEmpty(scenario) ? [] : publishTargets() })
    return json({ jobs: [] })
  }
  return mutationRefusal()
}

/* Reads the editor makes on open and in the publish wizard. Save, comment and
 * publish stay refused, so the editor's error branches are what render. */
const READ_ACTIONS = new Set(['get_sequence', 'list_sequence_publish_targets', 'list_sequence_publish_jobs'])

function sequenceDetail(scenario, id) {
  const sequence = sequenceRecords(scenario).find((record) => record.id === id)
  if (!sequence) return null
  const version = (revision, name) => ({
    id: revision, sequence_id: sequence.id, revision, name, document: sequence.document,
    saved_by: 'fixture-member', saved_by_name: 'Fixture Admin', saved_at: STAMP.updated_at,
  })
  const thread = (id, extra) => ({
    id, sequence_id: sequence.id, created_by: 'fixture-member', created_by_name: 'Fixture Admin',
    resolved_at: null, resolved_by: null, resolved_by_name: null, ...STAMP, ...extra,
  })
  const message = (id, body) => ({ id, author_id: 'fixture-member', author_name: 'Fixture Admin', body, created_at: STAMP.updated_at })
  return {
    sequence,
    versions: [version(sequence.revision, sequence.name), version(sequence.revision - 1, `${sequence.name} (draft)`)],
    comments: [
      thread('fixture-thread-1', {
        step_id: 'step-1', variation_id: 'v2', anchor: { start: 0, end: 20, quote: 'Thanks for connecting' },
        messages: [message(1, 'Open with something specific to them instead.')],
      }),
      thread('fixture-thread-2', {
        step_id: null, variation_id: null, anchor: null,
        resolved_at: STAMP.updated_at, resolved_by: 'fixture-member', resolved_by_name: 'Fixture Admin',
        messages: [message(2, 'Three steps is the right length.')],
      }),
    ],
  }
}

function publishTargets() {
  const target = (instance, machine, compatible, extra = {}) => ({
    instance_id: instance, machine_key: machine,
    account_snapshot: compatible ? {
      account_id: `${instance}-account`, account_name: 'Fixture Sender', sender_name: 'Fixture Sender',
      workspace_id: 'fixture-workspace', lh_version: '5.14', compatibility_profile: 'linked-helper-v1',
    } : {},
    capability_snapshot: {}, compatible, compatibility_error_code: compatible ? null : 'version_not_supported',
    probed_at: STAMP.updated_at, measured_lh_version: '5.14', compatibility_state: compatible ? 'approved' : 'rejected',
    ...extra,
  })
  return [target('notebook-1', 'fixture-notebook-1', true), target('notebook-2', 'fixture-notebook-2', false)]
}

export async function setFixtureScenario(next) {
  const allowed = new Set(['populated-admin', 'populated-member', 'empty-admin', 'empty-member', 'error', 'read-error', 'photos-admin'])
  if (!allowed.has(next)) return false
  await writeFile(process.env.UI_FIXTURE_STATE_FILE, `${next}\n`)
  return true
}

export async function getFixtureScenario() {
  return currentScenario()
}

export async function identityFixture(request) {
  const scenario = await currentScenario()
  const op = new URL(request.url).searchParams.get('op')
  if (request.method !== 'GET') return mutationRefusal()
  if (scenario === 'error') return json({ error: 'Fixture auth failure' }, 503)
  if (op === 'session.current') {
    const role = activeRole(scenario)
    return json({ subject: ACTOR_IDS[role], provider: 'fixture', actor: { actorId: ACTOR_IDS[role], role } })
  }
  if (op === 'team.roster') {
    const role = activeRole(scenario)
    return json({ members: [member(role)], hasMore: false })
  }
  if (op === 'session.signOut' || op === 'session.signIn') return mutationRefusal()
  return json({ error: 'Local fixture operation is unsupported', operation: op }, 501)
}

export async function activityFixture(request) {
  const scenario = await currentScenario()
  const url = new URL(request.url)
  const op = url.searchParams.get('op')
  if (request.method !== 'GET') return mutationRefusal()
  if (op === 'config.readPath') return json({ readPath: 'neon', photoPath: scenario === 'photos-admin' ? 'neon' : 'disabled' })
  if (op === 'leads.photoUrls') {
    const ids = (url.searchParams.get('lead_ids') ?? '').split(',').filter(Boolean)
    return json({ photos: leadPhotoUrls(scenario, ids) })
  }
  if (scenario === 'error' || scenario === 'read-error') return json({ error: 'Fixture read failure', operation: op }, 503)
  // Neon Activity's daily series is the one read with no `op`: it is keyed by instance.
  if (!op && url.searchParams.get('instance_id')) {
    const instanceId = url.searchParams.get('instance_id')
    const activity = isEmpty(scenario) ? [] : [
      { day: '2026-09-20', instance_id: instanceId, event_type: 'invite', cnt: 12 },
      { day: '2026-09-20', instance_id: instanceId, event_type: 'reply', cnt: 2 },
      { day: '2026-09-21', instance_id: instanceId, event_type: 'invite', cnt: 9 },
    ]
    return json({ activity, nextCursor: null, hasMore: false })
  }
  if (!op) return json({ error: 'Missing fixture operation' }, 400)
  const role = activeRole(scenario)
  if (op === 'dashboard.bootstrap') {
    return json(page([{ instances: isEmpty(scenario) ? [] : [instance], campaigns: isEmpty(scenario) ? [] : [campaign], teamMembers: [teamMember(role)] }]))
  }
  if (op === 'dashboard.routeSnapshot') return json(page([snapshot(scenario)]))
  if (op === 'overview.systemTotals') return json(page([{ totals: overviewSystemTotals(scenario, url.searchParams) }]))
  if (op === 'overview.performance') {
    const current = eventTotals(scenario, url.searchParams)
    const cohort = overviewCohort(scenario, url.searchParams)
    const lifetime = overviewCohort(scenario, new URLSearchParams())
    return json(page([{
      current, previous: null, cohort, previousCohort: null, lifetime,
      accounts: isEmpty(scenario) ? [] : [{ instance_id: instance.id, current, previous: null, cohort, previousCohort: null, lifetime }],
      activity: [],
    }]))
  }
  if (op === 'overview.accountCampaigns') {
    const totals = analyticsTotals(scenario, url.searchParams)
    const lifetime = analyticsTotals(scenario, new URLSearchParams())
    const cohort = overviewCohort(scenario, url.searchParams)
    return json(page([{
      accounts: isEmpty(scenario) ? [] : [{ instance_id: instance.id, totals, previous: null, lifetime, cohort, previousCohort: null }],
      campaigns: isEmpty(scenario) ? [] : [{
        ...campaign, leads_added: totals.leads, invites_sent: totals.invited,
        connected: totals.connected, first_messages: totals.messaged,
        accepted: totals.connected, replies: totals.replied,
        acceptance_rate: totals.invited ? 100 * totals.acceptedOfInvited / totals.invited : null,
        reply_rate: totals.connected ? 100 * totals.repliedOfConnected / totals.connected : null,
        lifetime_acceptance_rate: 100, lifetime_reply_rate: 100,
      }],
    }]))
  }
  if (op === 'overview.leadUploads') {
    // Synthetic and relative to the requested window, so the tracker always has
    // something to draw: two upload days and a gap, on the one fixture account.
    const to = url.searchParams.get('to')
    if (isEmpty(scenario) || !to) return json(page([{ days: [] }]))
    const dayBefore = (n) => new Date(new Date(`${to}T00:00:00Z`).getTime() - n * 86_400_000).toISOString().slice(0, 10)
    return json(page([{ days: [
      { instance_id: instance.id, day: dayBefore(4), leads: 40 },
      { instance_id: instance.id, day: dayBefore(1), leads: 25 },
    ] }]))
  }
  if (op === 'campaign.preview') {
    if (url.searchParams.get('campaign_id') !== campaign.campaign_id || isEmpty(scenario)) return json(page([{ campaign: null, leads: [], steps: [] }]))
    return json(page([campaignPreview(scenario)]))
  }
  if (op === 'leads.searchPage') {
    // Keep this first list smoke exact and small. Other filter semantics remain
    // unsupported until a matching synthetic projection is implemented.
    const supported = new Set(['op', 'limit', 'instance_id', 'camp', 'q', 'sort', 'dir', 'today', 'page', 'page_size', 'country', 'company_base', 'company_record_id'])
    if ([...url.searchParams.keys()].some((key) => !supported.has(key))) {
      return json({ error: 'Fixture lead filter is unsupported', operation: op }, 501)
    }
    const query = (url.searchParams.get('q') ?? '').toLowerCase()
    const rows = leadRows(scenario).filter((lead) =>
      (!url.searchParams.get('instance_id') || lead.instance_id === url.searchParams.get('instance_id')) &&
      (!url.searchParams.get('camp') || lead.campaign_id === url.searchParams.get('camp')) &&
      (!query || `${lead.full_name} ${lead.headline} ${lead.company}`.toLowerCase().includes(query)) &&
      (!url.searchParams.get('country') || url.searchParams.get('country') === 'PT') &&
      (!url.searchParams.get('company_record_id') || url.searchParams.get('company_record_id') === FIXTURE_COMPANY_LINK.record_id),
    ).map((lead) => ({ ...lead, location: 'Lisbon, Portugal', country_code: 'PT' }))
    const offset = Math.max(0, Number(url.searchParams.get('page') ?? 0)) * Math.max(1, Number(url.searchParams.get('page_size') ?? 50))
    const size = Math.max(1, Number(url.searchParams.get('page_size') ?? 50))
    const items = rows.slice(offset, offset + size).map((lead) => ({
      lead,
      reply: {
        body: messageRows(scenario)[0].body, sentiment: 'positive', reason: null,
        intent_level: 'p2', intent_reason: null, highest_intent: 'p2',
        sent_at: messageRows(scenario)[0].sent_at,
      },
      highestIntent: 'p2', followUp: null, company_link: FIXTURE_COMPANY_LINK,
    }))
    return json(page([{
      items, total: rows.length, allTotal: leadRows(scenario).length,
      replyCounts: { total: rows.length, c: rows.length ? { positive: rows.length } : {} },
    }]))
  }
  if (op === 'companies.searchPage') return json(page([companiesPage(scenario, url.searchParams)]))
  if (op === 'companies.detail') {
    const row = companyDetail(scenario, url.searchParams.get('base'), url.searchParams.get('record_id'))
    return json(page(row ? [row] : []))
  }
  if (op === 'companies.unlinked') return json(page([unlinkedPage(scenario)]))
  if (op === 'companies.leadLink') {
    const lead = leadRows(scenario).find((row) => row.profile_url === url.searchParams.get('profile_url'))
    return json(page(lead ? [{ location: 'Lisbon, Portugal', country_code: 'PT', country_name: 'Portugal', company_link: FIXTURE_COMPANY_LINK }] : []))
  }
  if (op === 'countries.funnel') return json(page([countriesFunnel(scenario, url.searchParams)]))
  if (op === 'activity.dailySeries') return json(page([]))
  if (op === 'sequences.hub') return json(page([sequenceHub(scenario)]))
  if (op === 'replies.analytics') return json(page([repliesAnalytics(scenario)]))
  if (op === 'coaching.digests') return json(page([]))
  if (op === 'coach.playbook') {
    return json(page(isEmpty(scenario) ? [] : [{
      content: '# Outreach playbook\n\n## Tone\n\n- Short, specific, no pitch in the first message.\n- Ask one question.\n',
      updated_at: '2026-09-20T09:00:00.000Z',
    }]))
  }
  if (op === 'identity.teamRoster') return json(page([member(role)]))
  if (op === 'messages.thread') return json(page(threadRows(scenario)))
  if (op === 'conversations.followUpHistory') return json(page([]))
  if (op === 'leads.notes') {
    // One note on the fixture lead; adding or deleting is a refused write.
    const lead = leadRows(scenario)[0]
    return json(page(lead && url.searchParams.get('lead_id') === lead.id ? [{
      id: 1, lead_id: lead.id, author: 'Fixture Admin',
      body: 'Next follow-up: mention the Q4 roadmap they asked about.',
      created_at: '2026-09-22T09:00:00.000Z',
    }] : []))
  }
  if (op === 'conversations.followUpState') {
    // The drawer's one-conversation read (Leads carries no follow-up data).
    const instanceId = url.searchParams.get('instance_id')
    const profileUrl = url.searchParams.get('profile_url')
    return json(page(followUpStateRows(scenario).filter((row) =>
      !instanceId || (row.instance_id === instanceId && row.profile_url === profileUrl))))
  }
  if (op === 'inbox.accounts') return json(page(inboxAccounts(scenario)))
  if (op === 'inbox.chats') return json(page(inboxChats(scenario, url.searchParams)))
  if (op === 'inbox.thread') {
    const thread = inboxThread(scenario, url.searchParams.get('profile_url'))
    return json(page(thread ? [thread] : []))
  }
  if (op === 'replies.capabilities') return json(replyCapabilities(role))
  if (op === 'replies.inbox') return json(replyInboxPage(scenario, url.searchParams))
  if (op === 'replies.facets') return json({ facets: {} })
  if (op === 'replies.thread') {
    // Production answers 404 for a conversation with no messages at all.
    const messages = replyThread(scenario, url.searchParams.get('profile_url'))
    if (!messages) return json({ error: 'The requested thread was not found', code: 'REPLY_REVIEW_NOT_FOUND' }, 404)
    return json({ messages, older_cursor: null, newer_cursor: null, inbound_revision: 1, workflow: null, next_focus_message_id: null })
  }
  if (op === 'replies.reviewHistory') return json({ items: [], next_cursor: null })
  return json({ error: 'Local fixture operation is unsupported', operation: op }, 501)
}

export async function fixtureControl(request) {
  const scenario = await currentScenario()
  const url = new URL(request.url)
  const next = url.searchParams.get('scenario')
  if (request.method !== 'GET' || !next) return json({ scenario, allowed: ['populated-admin', 'populated-member', 'empty-admin', 'empty-member', 'error', 'read-error', 'photos-admin'] })
  if (!(await setFixtureScenario(next))) return json({ error: 'Unknown fixture scenario', scenario }, 400)
  return json({ ok: true, scenario: next })
}

const FIXTURE_COMPANY = { id: 'recFixture0000001', name: 'Fixture Labs', website: 'https://fixture.test', linkedin: '', approveStatus: 'Approved' }
const HEADLINE_COMPANIES = [
  FIXTURE_COMPANY,
  { id: 'recFixture0000002', name: 'Harbor Analytics', website: 'https://harbor.test', linkedin: '', approveStatus: 'Approved' },
  { id: 'recFixture0000003', name: 'Quill Care', website: 'https://quill.test', linkedin: '', approveStatus: 'Approved' },
]

/**
 * CSV import endpoint: metadata, previews and company search are reads and get
 * synthetic answers; both commit actions are writes and are refused, so the
 * browser can walk both tabs up to the commit without any path to Airtable.
 */
/* Team stats: deterministic synthetic counts for Web 2 Mob; every other base
 * answers "not configured", so both states show without a real base. */
const STATS_PEOPLE = ['Daria Krut', 'David Gamanuk', 'Fixture Admin']
const STATS_STATUSES = [
  { name: 'New', group: 'new' }, { name: 'Manual review', group: 'new' }, { name: 'Manual approve', group: 'approve' },
  { name: 'Approve', group: 'approve' }, { name: 'Rejected', group: 'reject' }, { name: 'Old', group: 'excluded' },
]
function fixtureImportStats(body) {
  const { base = 'web2mob', from, to } = body
  if (base !== 'web2mob') return { ok: true, base, configured: false, from, to }
  const buckets = []
  const groups = ['new', 'approve', 'reject']
  for (let day = from, n = 0; day <= to; n++, day = new Date(Date.parse(`${day}T00:00:00Z`) + 86400000).toISOString().slice(0, 10)) {
    const weekday = new Date(`${day}T00:00:00Z`).getUTCDay()
    if (weekday === 0 || weekday === 6) continue
    // Daria uploads daily, David on alternate days, Fixture Admin never.
    for (const [index, addedBy] of ['Daria Krut', 'David Gamanuk', ''].entries()) {
      if (index === 1 && n % 2) continue
      if (index === 2 && n % 5) continue
      for (const [g, group] of groups.entries()) {
        const count = (n * 7 + index * 5 + g * 3) % (g === 0 ? 9 : 5)
        if (count) {
          buckets.push({ table: 'db', day, addedBy, group, count: count * 2 })
          buckets.push({ table: 'contacts', day, addedBy, group, count: count * 3 })
          if (group === 'approve') buckets.push({ table: 'companies', day, addedBy, group: 'approve', count })
        }
      }
    }
  }
  const table = { people: STATS_PEOPLE, statuses: STATS_STATUSES }
  return {
    ok: true, base, configured: true, from, to, fetchedAt: new Date().toISOString(),
    tables: { db: table, companies: table, contacts: table }, buckets,
  }
}

export async function importFixture(request) {
  const scenario = await currentScenario()
  if (request.method !== 'POST') return json({ error: 'Method not allowed' }, 405)
  // The Airtable sync and the manual company link both write; like every
  // fixture write they are refused, so the Companies page shows its error path.
  const importOp = new URL(request.url).searchParams.get('op')
  if (importOp === 'airtable.sync' || importOp === 'company.link') return mutationRefusal()
  if (scenario === 'error' || scenario === 'read-error') return json({ error: 'Fixture import read failure' }, 503)
  const body = await request.json().catch(() => ({}))
  const metadata = { target: body.action === 'company_metadata' ? 'db' : 'contacts', base: body.base ?? 'web2mob', addedBy: ['Fixture Admin'], limits: { maxRows: 500, maxFileBytes: 5000000 } }
  if (body.action === 'contact_metadata' || body.action === 'company_metadata') return json(metadata)
  if (body.action === 'company_search') return json({ companies: [FIXTURE_COMPANY] })
  if (body.action === 'import_stats') return json(fixtureImportStats(body))
  if (body.action === 'company_preview') {
    const rows = Array.isArray(body.rows) ? body.rows : []
    const results = rows.map((row, index) => index === 0
      ? { rowNumber: row.rowNumber, status: 'duplicate', domain: 'fixture.test', reason: 'This domain is already in Airtable', matches: [{ table: 'DB', name: FIXTURE_COMPANY.name, website: FIXTURE_COMPANY.website, status: 'New' }] }
      : { rowNumber: row.rowNumber, status: 'ready', domain: `row-${row.rowNumber}.fixture.test` })
    return json({ results, counts: {} })
  }
  if (body.action === 'contact_preview') {
    // The first CSV company is suggested; every other one is "not uploaded",
    // and a headline naming a fixture company carries it as a headline match.
    const rows = Array.isArray(body.rows) ? body.rows : []
    const byCompany = new Map()
    for (const row of rows) {
      const name = String(row.companyName || 'Unnamed')
      byCompany.set(name, [...(byCompany.get(name) ?? []), row.rowNumber])
    }
    const keyOf = (name) => `name:${name.toLowerCase()}`
    const headlineMatches = (row) => HEADLINE_COMPANIES.filter((company) =>
      company.name.toLowerCase() !== String(row.companyName).toLowerCase() &&
      String(row.headline || '').toLowerCase().includes(company.name.toLowerCase()))
    return json({
      rows: rows.map((row) => {
        const matches = headlineMatches(row)
        return { rowNumber: row.rowNumber, status: 'ready', groupKey: keyOf(String(row.companyName || 'Unnamed')), ...(matches.length ? { headlineMatches: matches } : {}) }
      }),
      groups: [...byCompany].map(([name, rowNumbers], index) => index === 0
        ? {
            key: keyOf(name), companyName: name, domain: 'fixture.test', linkedin: '', rowNumbers,
            status: 'suggested', method: 'domain', suggestion: FIXTURE_COMPANY, candidates: [FIXTURE_COMPANY], rejected: [], db: [],
            reason: 'One Companies record has this domain',
          }
        : {
            key: keyOf(name), companyName: name, domain: '', linkedin: '', rowNumbers,
            status: 'not_uploaded', candidates: [], rejected: [], db: [],
            reason: 'This company is in neither DB nor Companies; upload it in the Companies tab first',
          }),
      counts: {},
    })
  }
  return mutationRefusal()
}

/* Coach training, in memory for the life of the fixture process: enough of
 * every training.* mode to drive the page. Runs return canned output; an
 * improve round appends a sentence to the prompt so the version changes. */
// Every request may run in a fresh function process, so the store lives in a
// JSON file beside the scenario file and is read and written per request.
let trainingDb = null
const trainingFile = () => `${process.env.UI_FIXTURE_STATE_FILE ?? '/tmp/ui-fixture'}.coach-training.json`
async function trainingLoad() {
  try { trainingDb = JSON.parse(await readFile(trainingFile(), 'utf8')) } catch {
    trainingDb = { versions: [], state: null, cases: [], runs: [], feedback: [], ids: { v: 0, c: 0, r: 0, f: 0 } }
  }
}
async function trainingSave() { await writeFile(trainingFile(), JSON.stringify(trainingDb)) }
const FIXTURE_COACH_PROMPT = 'You are an elite LinkedIn outreach coach for an SDR.\n\n## Ideas for the next message\n- Give the SDR a real choice.\n- Answer open questions before asking for anything.'
function trainingConversations() {
  const ada = threadRows('populated-admin').map((m, index) => ({
    id: m.id, direction: m.direction, body: m.body, sent_at: m.sent_at, source: m.source,
    origin: m.direction === 'in' ? null : index === 0 ? 'sequence' : 'manual',
    step_type: m.direction === 'in' ? null : index === 0 ? 'MessageToPerson' : null,
    message_ordinal: m.direction === 'in' ? null : index === 0 ? 1 : null,
  }))
  const casey = [
    { id: 901, direction: 'out', body: 'Thanks for connecting, Casey.\n\nQuick question: how does your team run follow-ups today?', sent_at: '2026-09-18T09:00:00.000Z', source: 'sync', origin: 'sequence', step_type: 'MessageToPerson', message_ordinal: 1 },
    { id: 902, direction: 'in', body: 'Could you send more detail on pricing and onboarding for a 40-person team?', sent_at: '2026-09-19T10:00:00.000Z', source: 'sync', origin: null, step_type: null, message_ordinal: null },
  ]
  return [
    { instance_id: instance.id, profile_url: FIXTURE_LEAD_PROFILE, campaign_id: campaign.campaign_id, full_name: 'Alex Fixture', headline: 'Product leader · Fixture Labs', thread: ada },
    { instance_id: instance.id, profile_url: 'https://example.test/casey', campaign_id: campaign.campaign_id, full_name: 'Casey Example', headline: 'Ops lead · Example Group', thread: casey },
  ]
}
function trainingNow() { return new Date().toISOString() }
function trainingVersion(v, full = false) {
  const parent = trainingDb.versions.find((x) => x.id === v.parent_id)
  return { ...v, prompt: full ? v.prompt : null, parent_prompt: full ? parent?.prompt ?? null : null }
}
function trainingEnsure() {
  if (trainingDb.state) return
  const v = { id: ++trainingDb.ids.v, n: 1, source: 'seed', parent_id: null, changelog: ['Seeded from the built-in coach prompt'], unaddressed: [], note: null, created_by_name: 'Fixture Admin', created_at: trainingNow(), prompt: FIXTURE_COACH_PROMPT }
  trainingDb.versions.push(v)
  trainingDb.state = { revision: 1, working_version_id: v.id, published: null }
}
function trainingNewVersion(source, prompt, changelog, unaddressed = [], note = null) {
  const parent = trainingDb.versions.find((x) => x.id === trainingDb.state.working_version_id)
  const v = { id: ++trainingDb.ids.v, n: trainingDb.versions.length + 1, source, parent_id: parent.id, changelog, unaddressed, note, created_by_name: 'Fixture Admin', created_at: trainingNow(), prompt }
  trainingDb.versions.push(v)
  trainingDb.state.working_version_id = v.id
  trainingDb.state.revision += 1
  return { version_id: v.id, n: v.n, revision: trainingDb.state.revision, changelog, unaddressed }
}
function trainingConversation(c) {
  return trainingConversations().find((x) => x.instance_id === c.instance_id && x.profile_url === c.profile_url)
}
function trainingMarker(thread, cut) {
  const index = cut == null ? thread.length - 1 : thread.findIndex((m) => m.id === cut)
  const last = thread[index] ?? thread[thread.length - 1]
  return `${last?.sent_at}|${index + 1}`
}
function trainingCaseRow(c) {
  const conv = trainingConversation(c)
  const working = trainingDb.state.working_version_id
  const run = trainingDb.runs.filter((r) => r.case_id === c.id && r.version_id === working).at(-1)
  return {
    id: c.id, instance_id: c.instance_id, profile_url: c.profile_url, campaign_id: c.campaign_id, cut_after_message_id: c.cut_after_message_id,
    note: null, created_at: c.created_at, full_name: conv?.full_name ?? null, headline: conv?.headline ?? null,
    message_count: conv?.thread.length ?? 0, last_in_at: conv?.thread.filter((m) => m.direction === 'in').at(-1)?.sent_at ?? null,
    run_id: run?.id ?? null, run_at: run?.created_at ?? null, run_error: run?.error ?? null, run_cut_after_message_id: run?.cut_after_message_id ?? null,
    pending_feedback: trainingDb.feedback.filter((f) => f.case_id === c.id && !f.consumed_by_version_id && (f.verdict || f.comment)).length,
  }
}
function trainingOutput(version) {
  const ideas = [
    ['Answer the open question', 'Happy to — onboarding for 40 people takes about [timeframe], and pricing is [price range]. Want me to walk you through it on a 15-minute call?'],
    ['Clarifying question', 'Good question. To give you a real number: is it the whole 40-person team, or a pilot group first?'],
    ['Low-friction resource', 'Here is a one-page overview of pricing tiers and the onboarding plan: [link]. Happy to answer anything after you skim it.'],
    ['Propose a slot', 'Easier to show than write — would Thursday at 11:00 work for 15 minutes?'],
    ['Short and direct', 'Pricing starts at [price range]; onboarding is guided. Shall I send the detail?'],
    ['Relevant proof', '[similar company] onboarded a team of 35 in two weeks — I can share how they rolled it out.'],
    ['Soft nudge', 'No rush — when would be a good time to go through it together?'],
    ['Two options', 'I can send a written breakdown, or we take 15 minutes — which do you prefer?'],
    ['Rapport', 'Thanks for the clear question, Casey — 40 people is exactly the size we work best with.'],
    ['Graceful flex', 'If now is not the right moment, I can follow up next quarter instead.'],
    ['Logistics', 'Who else would be involved in choosing the tool? Happy to include them.'],
    ['Value preview', 'The main thing teams your size get is [key outcome] in the first month.'],
  ]
  return {
    next_action: 'reply',
    summary: `Prompt v${version.n}: the prospect asked a concrete question about pricing and onboarding; answer it first, then offer a short call.`,
    issues: [],
    ideas: ideas.map(([angle, message], i) => ({ angle, message, why: i === 0 ? 'Best when the question is concrete.' : 'A different way to keep momentum.' })),
    scope: { hand_written: 0, sequence: 1, message_count: 2, last_sent_at: null },
  }
}
async function trainingFixture(body) {
  // The model "thinks" before the store is read, so parallel runs don't
  // overwrite each other's rows.
  if (body.mode === 'training.run') await new Promise((resolve) => setTimeout(resolve, 600 + Math.random() * 400))
  if (body.mode === 'training.improve') await new Promise((resolve) => setTimeout(resolve, 900))
  await trainingLoad()
  trainingEnsure()
  try {
    return await trainingMode(body)
  } finally {
    await trainingSave()
  }
}
async function trainingMode(body) {
  const mode = body.mode
  const st = trainingDb.state
  const working = () => trainingDb.versions.find((v) => v.id === st.working_version_id)
  const staleRev = () => json({ error: 'The prompt changed meanwhile.', code: 'STALE_REVISION' }, 409)
  const active = () => trainingDb.cases.filter((c) => !c.archived_at)
  switch (mode) {
    case 'training.state': {
      const pending = trainingDb.feedback.filter((f) => !f.consumed_by_version_id && (f.verdict || f.comment))
      const pub = trainingDb.versions.find((v) => v.id === st.published)
      return json({
        scope: 'global', revision: st.revision, working: trainingVersion(working(), true),
        published: pub ? { id: pub.id, n: pub.n, published_at: st.published_at, published_by_name: 'Fixture Admin' } : null,
        versions: [...trainingDb.versions].reverse().map((v) => trainingVersion(v)),
        cases: active().reverse().map(trainingCaseRow),
        pending: { feedback: pending.length, comments: pending.filter((f) => f.comment).length, good: pending.filter((f) => f.verdict === 'good').length, bad: pending.filter((f) => f.verdict === 'bad').length, cases: new Set(pending.map((f) => f.case_id)).size },
        leaks: [], max_cases: 25,
      })
    }
    case 'training.version': {
      const v = trainingDb.versions.find((x) => x.id === body.version_id)
      return v ? json({ version: trainingVersion(v, true) }) : json({ error: 'Version not found' }, 404)
    }
    case 'training.search': {
      const q = String(body.query ?? '').toLowerCase()
      return json({ results: trainingConversations().filter((c) => !q || `${c.full_name} ${c.headline}`.toLowerCase().includes(q)).map((c) => ({
        instance_id: c.instance_id, profile_url: c.profile_url, campaign_id: c.campaign_id, full_name: c.full_name, headline: c.headline,
        message_count: c.thread.length, hand_written: c.thread.filter((m) => m.origin === 'manual').length,
        last_in_at: c.thread.filter((m) => m.direction === 'in').at(-1)?.sent_at ?? null,
        in_training: active().some((x) => x.profile_url === c.profile_url),
      })) })
    }
    case 'training.addCase': {
      const existing = active().find((c) => c.profile_url === body.profile_url)
      if (existing) return json({ case_id: existing.id })
      const c = { id: ++trainingDb.ids.c, instance_id: body.instance_id, profile_url: body.profile_url, campaign_id: body.campaign_id ?? null, cut_after_message_id: null, archived_at: null, created_at: trainingNow() }
      trainingDb.cases.push(c)
      return json({ case_id: c.id })
    }
    case 'training.archiveCase': {
      const c = active().find((x) => x.id === body.case_id)
      if (!c) return json({ error: 'Case not found' }, 404)
      c.archived_at = trainingNow()
      return json({ ok: true })
    }
    case 'training.setCut': {
      const c = active().find((x) => x.id === body.case_id)
      if (!c) return json({ error: 'Case not found' }, 404)
      c.cut_after_message_id = body.cut_after_message_id ?? null
      return json({ ok: true })
    }
    case 'training.case': {
      const c = active().find((x) => x.id === body.case_id)
      if (!c) return json({ error: 'Case not found' }, 404)
      const thread = trainingConversation(c)?.thread ?? []
      return json({
        case: trainingCaseRow(c), thread,
        runs: trainingDb.runs.filter((r) => r.case_id === c.id).slice().reverse().map((r) => ({ ...r, stale: trainingMarker(thread, r.cut_after_message_id) !== r.thread_marker })),
        feedback: trainingDb.feedback.filter((f) => f.case_id === c.id && (f.verdict || f.comment)),
      })
    }
    case 'training.run': {
      const c = active().find((x) => x.id === body.case_id)
      const v = trainingDb.versions.find((x) => x.id === (body.version_id ?? st.working_version_id))
      if (!c || !v) return json({ error: 'Case or version not found' }, 404)
      const thread = trainingConversation(c)?.thread ?? []
      const base = { case_id: c.id, version_id: v.id, version_n: v.n, cut_after_message_id: c.cut_after_message_id, thread_marker: trainingMarker(thread, c.cut_after_message_id), model: 'fixture', error: null, created_at: trainingNow() }
      if (body.critic) {
        const pair = `pair-${trainingDb.ids.r + 1}`
        const first = trainingOutput(v)
        const draftIdeas = first.ideas.map((idea, i) => i < 3 ? { ...idea, message: `I hope this message finds you well! ${idea.message} Looking forward to hearing from you!` } : idea)
        const draft = { ...base, id: ++trainingDb.ids.r, output: { ...first, ideas: draftIdeas, loop: { pair, role: 'draft' } } }
        const final = { ...base, id: ++trainingDb.ids.r, output: { ...first, loop: { pair, role: 'final', agreed: true, stopped: null, revised: true, rounds: [
          { critique: { approve: false, summary: 'Three openers read like a template; the answer to the price question comes too late.', points: [
            { target: 'idea', index: 0, criterion: 'sounds_ai', severity: 'blocking', problem: 'Opens with "I hope this message finds you well!" — a stock phrase nobody types on LinkedIn.', suggestion: 'Start with the answer to their question.' },
            { target: 'idea', index: 1, criterion: 'too_long', severity: 'minor', problem: 'Two sentences of pleasantries before the point.', suggestion: 'Cut to one line plus the ask.' },
          ] }, error: null, ideas: draftIdeas, notes_to_reviewer: [] },
          { critique: { approve: true, summary: 'Openers fixed; every idea answers the question first. Good to send.', points: [] }, error: null, ideas: first.ideas, notes_to_reviewer: ['Kept [price range] as a placeholder: the price is not in the context.'] },
        ] } }, model: 'fixture + critic' }
        trainingDb.runs.push(draft, final)
        return json({ run: { ...final, stale: false }, draft: { ...draft, stale: false } })
      }
      const r = { ...base, id: ++trainingDb.ids.r, output: trainingOutput(v) }
      trainingDb.runs.push(r)
      return json({ run: { ...r, stale: false } })
    }
    case 'training.feedback': {
      const run = trainingDb.runs.find((r) => r.id === body.run_id)
      if (!run) return json({ error: 'Run not found' }, 404)
      const index = body.target === 'take' ? null : body.target_index
      let f = trainingDb.feedback.find((x) => x.run_id === run.id && x.target === body.target && x.target_index === index)
      if (f?.consumed_by_version_id) return json({ error: 'Already used.', code: 'CONSUMED' }, 409)
      if (!f) { f = { id: ++trainingDb.ids.f, run_id: run.id, case_id: run.case_id, version_id: run.version_id, target: body.target, target_index: index, consumed_by_version_id: null, created_by_name: 'Fixture Admin' }; trainingDb.feedback.push(f) }
      f.verdict = body.verdict ?? null
      f.comment = typeof body.comment === 'string' && body.comment.trim() ? body.comment.trim() : null
      f.updated_at = trainingNow()
      return json({ feedback: f })
    }
    case 'training.improve': {
      if (body.expected_revision !== st.revision) return staleRev()
      const pending = trainingDb.feedback.filter((f) => !f.consumed_by_version_id && (f.verdict || f.comment))
      const moved = trainingNewVersion('feedback', `${working().prompt}\n- When the prospect asks a concrete question, answer it in the first sentence.`,
        ['Comment on answering first → "answer a concrete question in the first sentence"'], [], body.general || null)
      for (const f of pending) f.consumed_by_version_id = moved.version_id
      return json(moved)
    }
    case 'training.instruct': {
      if (body.expected_revision !== st.revision) return staleRev()
      return json(trainingNewVersion('instruction', `${working().prompt}\n- ${body.instruction}`, [`Applied: ${body.instruction}`], [], body.instruction))
    }
    case 'training.saveManual': {
      if (body.expected_revision !== st.revision) return staleRev()
      if (String(body.prompt).trim() === working().prompt.trim()) return json({ version_id: st.working_version_id, n: working().n, revision: st.revision, unchanged: true })
      return json(trainingNewVersion('manual', String(body.prompt).trim(), ['Edited by hand']))
    }
    case 'training.revert': {
      if (body.expected_revision !== st.revision) return staleRev()
      const old = trainingDb.versions.find((v) => v.id === body.version_id)
      return old ? json(trainingNewVersion('revert', old.prompt, [`Restored v${old.n}`])) : json({ error: 'Version not found' }, 404)
    }
    case 'training.publish': {
      if (body.expected_revision !== st.revision) return staleRev()
      st.published = body.version_id
      st.published_at = trainingNow()
      st.revision += 1
      const v = trainingDb.versions.find((x) => x.id === body.version_id)
      return json({ version_id: v.id, n: v.n, revision: st.revision })
    }
    default:
      return json({ error: 'Unknown training mode' }, 400)
  }
}

/** `/api/coach` writes a cache row in production; here it only answers, so the
 *  coach panel's populated state can be checked. A digest request is refused. */
export async function coachFixture(request) {
  const scenario = await currentScenario()
  let body = null
  try { body = await request.clone().json() } catch { /* not JSON */ }
  if (request.method === 'POST' && body?.mode === 'context') {
    if (scenario === 'error' || scenario === 'read-error') return json({ error: 'Fixture context failure' }, 503)
    const known = body.profile_url === FIXTURE_LEAD_PROFILE
    return json({
      profile: known ? {
        about: 'Product leader building payout tooling for marketplaces. Previously scaled onboarding at two fintechs.\n\nInterested in automation, reliability and fast feedback loops.',
        location: 'Lisbon, Portugal', current_title: 'Head of Product', current_company: 'Fixture Labs',
        positions: [
          { title: 'Head of Product', company: 'Fixture Labs', start_year: 2022, end_year: null },
          { title: 'Senior PM', company: 'Example Pay', start_year: 2018, end_year: 2022 },
        ],
        skills: ['Product strategy', 'Payments', 'B2B SaaS'], synced_at: '2026-10-19T09:00:00.000Z',
      } : null,
      company: known ? {
        company_name: 'Fixture Labs', website: 'https://fixture-labs.example', industry: 'Financial services', employees: '85',
        founded_year: '2019', country: 'Portugal', keywords: 'payouts, marketplaces',
        description: 'Fixture Labs builds payout infrastructure for online marketplaces, handling KYC, split payments and reconciliation.',
        fetched_at: '2026-10-19T09:00:00.000Z',
      } : null,
      company_checked_at: '2026-10-19T09:00:00.000Z',
      website: known ? { url: 'https://fixture-labs.example/', title: 'Fixture Labs', usable: true, error: null, fetched_at: '2026-10-19T09:00:00.000Z', excerpt: 'Get paid faster.' } : null,
      our_company_configured: false,
      as_the_coach_sees_it: known ? '<lead_profile source="LinkedIn profile as Linked Helper scraped it" synced="Sun, 19 Oct 2026">\nCurrent role: Head of Product at Fixture Labs\n…\n</lead_profile>\n\n<company source="Apollo data in our CRM">\nName: Fixture Labs\nIndustry: Financial services\n…\n</company>' : '',
    })
  }
  if (request.method === 'POST' && typeof body?.mode === 'string' && body.mode.startsWith('ourCompany.')) {
    if (body.mode === 'ourCompany.get') return json({ our_company: '', our_website: 'https://ciphercross.com', updated_at: null })
    if (body.mode === 'ourCompany.fetch') return json({ url: 'https://ciphercross.com/', title: 'CipherCross', text: 'CipherCross — QA and test automation teams for fintech.\nWe embed senior QA engineers within two weeks.', thin: false })
    return mutationRefusal()
  }
  if (request.method === 'POST' && typeof body?.mode === 'string' && body.mode.startsWith('training.')) {
    if (scenario === 'error' || scenario === 'read-error') return json({ error: 'Fixture training failure' }, 503)
    return trainingFixture(body)
  }
  if (request.method !== 'POST' || !body?.profile_url || body.mode === 'digest') return mutationRefusal()
  if (scenario === 'error' || scenario === 'read-error') return json({ error: 'Fixture coaching failure' }, 503)
  const angles = [
    ['Confirm the slot', 'Great — Tuesday 10:00 it is. I\'ll send a calendar invite with a short agenda so we use the 20 minutes well.'],
    ['Agenda question', 'Looking forward to it. Anything specific you\'d like me to prepare — pricing, the integration, or a case from your industry?'],
    ['Low-friction resource', 'Before Tuesday, here\'s a 2-minute overview of how [case study client] cut onboarding time: [link]. Happy to go deeper on the call.'],
    ['Bring a colleague', 'Would it help to bring whoever owns [team/process] on your side? Then we can answer the technical questions in one go.'],
    ['Short confirmation', 'Perfect, see you Tuesday at 10:00.'],
    ['Offer an alternative', 'Tuesday 10:00 works. If anything moves, Wednesday afternoon is open too — just say.'],
    ['Value preview', 'Ahead of Tuesday: the main thing teams like yours get out of this is [key outcome]. I\'ll show exactly how in the first five minutes.'],
    ['Personal touch', 'Saw your post on [topic] — would love to hear how that\'s going on Tuesday too.'],
    ['Set expectations', 'Tuesday 10:00 is booked. Plan: 5 min on your current setup, 10 min demo, 5 min questions. Sound right?'],
    ['Graceful flex', 'If Tuesday gets busy, no stress — reply with a better time and I\'ll move it.'],
    ['Social proof', 'Great. Fun fact: [similar company] started with the same question you asked — I\'ll share what they found.'],
    ['Logistics', 'Do you prefer Google Meet or Zoom for Tuesday?'],
  ]
  return json({
    next_action: 'book_call',
    summary: 'The prospect agreed to a call; lock in the time and set a clear agenda so it actually happens.',
    issues: [
      { kind: 'no_cta', severity: 'low', quote: 'Great — does Tuesday 10:00 work?', fix: 'Good ask — next time add a fallback slot so a "no" still moves forward.' },
    ],
    ideas: angles.map(([angle, message], index) => ({
      angle, message, why: index === 0 ? 'Best when the time is already agreed.' : 'A different way to keep momentum toward the call.',
    })),
    last_msg_marker: 'v2|fixture',
    coached_at: new Date(Date.now() - 2 * 60 * 1000).toISOString(),
    model: 'fixture',
    cached: false,
    scope: (() => {
      const rows = threadRows(scenario)
      return {
        hand_written: rows.filter((m) => m.direction === 'out' && m.source === 'manual').length,
        sequence: rows.filter((m) => m.direction === 'out' && m.source !== 'manual').length,
        message_count: rows.length,
        last_sent_at: rows.at(-1)?.sent_at ?? null,
      }
    })(),
  })
}

export function mutationRefusal() {
  return json({ error: 'Local fixture is read-only; mutation was refused' }, 403)
}
