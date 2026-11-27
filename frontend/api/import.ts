// Shared import dispatcher. Vercel Hobby caps this project at 12 top-level
// functions, so conversation history and Airtable CSV imports share one
// route while retaining separate validation and authorization rules.
//
// S21 added the first machine operation to this file, and S23 adds the
// authenticated config/photo/release operations. They are dispatched at the top
// of `handle` — before the body is read and before the admin check runs — so the
// human actions below are untouched, in the same order, behind the same guard,
// with the same error text. The subjects never share a code path; they share a
// serverless slot, which is the whole reason this file has more than one subject.
import { handleCompanyImport } from './_lib/companyImport.js'
import { handleContactImport } from './_lib/contactImport.js'
import { handleConversationImport } from './_lib/conversationImport.js'
import { handleImportStats } from './_lib/importStats.js'
import { AuthorizationError, authorizationResponse } from './_lib/auth.js'
import { unavailableResponse } from './_lib/data/availability.js'
import {
  AGENT_INGEST_OP,
  createAgentIngestHandler,
} from './_lib/agent/ingest.js'
import {
  AGENT_CONFIG_OP,
  AGENT_PHOTO_UPLOAD_OP,
  AGENT_RELEASE_OP,
  AGENT_REFRESH_CANDIDATES_OP,
  AGENT_PUBLISH_PROBE_OP,
  AGENT_PUBLISH_CLAIM_OP,
  AGENT_PUBLISH_HEARTBEAT_OP,
  AGENT_PUBLISH_STATE_OP,
  AGENT_PUBLISH_BRANCH_OP,
  AGENT_PUBLISH_FINISH_OP,
  AGENT_PUBLISH_CANARY_CLAIM_OP,
  AGENT_PUBLISH_CANARY_RESULT_OP,
  createAgentConfigHandler,
  createAgentPhotoUploadHandler,
  createAgentReleaseHandler,
  createAgentRefreshCandidatesHandler,
  createAgentPublishHandler,
  type MachineApiDeps,
} from './_lib/agent/machineOps.js'
import { AGENT_INBOX_OPS, createAgentInboxHandler } from './_lib/agent/inboxOps.js'
import { readDeploymentTenantId } from './_lib/agent/tenant.js'
import { getMachineDataStore } from './_lib/data/machineStore.js'
import { machineStoreConfigured } from './_lib/data/neonConfig.js'
import { neonWriter, type NeonWriter } from './_lib/neonWrites.js'
import {
  AIRTABLE_SYNC_OP,
  COMPANY_LINK_OP,
  handleAirtableSync,
  handleCompanyLink,
} from './_lib/airtableSyncRoute.js'
import { syncAirtable } from './_lib/airtableSync.js'
import { DEFAULT_AIRTABLE_BASE, isAirtableBase } from '../src/lib/airtableBases.js'

export const maxDuration = 60

const MAX_REQUEST_BYTES = 4_000_000
const CONTACT_ACTIONS = new Set([
  'contact_metadata',
  'contact_preview',
  'company_search',
  'contact_commit',
])
const COMPANY_ACTIONS = new Set([
  'company_metadata',
  'company_preview',
  'company_commit',
])
// Read-only Team stats over the same Airtable bases; never writes.
const STATS_ACTIONS = new Set(['import_stats'])
const CONVERSATION_ACTIONS = new Set([
  'conversation_import',
  'delete_message',
  'edit_message',
])

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: {
      'content-type': 'application/json',
      'cache-control': 'no-store',
    },
  })

/**
 * Built once per function instance, and lazily: resolving the machine store
 * needs a credential, and importing this module must not.
 *
 * A deployment with no `NEON_MACHINE_DATABASE_URL` — which is every deployment
 * today — resolves `store: null`, and the handler answers 503 rather than
 * throwing on import and taking the human import actions down with it.
 */
let machineDeps: MachineApiDeps | null = null
let agentIngest: ((request: Request) => Promise<Response>) | null = null
let agentConfig: ((request: Request) => Promise<Response>) | null = null
let agentPhotoUpload: ((request: Request) => Promise<Response>) | null = null
let agentRelease: ((request: Request) => Promise<Response>) | null = null
let agentRefreshCandidates: ((request: Request) => Promise<Response>) | null = null
const publishHandlers = new Map<string, (request: Request) => Promise<Response>>()
const inboxHandlers = new Map<string, (request: Request) => Promise<Response>>()

function getMachineDeps(): MachineApiDeps {
  if (!machineDeps) {
    machineDeps = {
      store: machineStoreConfigured() ? getMachineDataStore() : null,
      tenantId: readDeploymentTenantId(),
    }
  }
  return machineDeps
}

function agentIngestHandler(): (request: Request) => Promise<Response> {
  if (!agentIngest) agentIngest = createAgentIngestHandler(getMachineDeps())
  return agentIngest
}

function agentConfigHandler(): (request: Request) => Promise<Response> {
  if (!agentConfig) agentConfig = createAgentConfigHandler(getMachineDeps())
  return agentConfig
}

function agentPhotoUploadHandler(): (request: Request) => Promise<Response> {
  if (!agentPhotoUpload) {
    agentPhotoUpload = createAgentPhotoUploadHandler(getMachineDeps())
  }
  return agentPhotoUpload
}

function agentReleaseHandler(): (request: Request) => Promise<Response> {
  if (!agentRelease) agentRelease = createAgentReleaseHandler(getMachineDeps())
  return agentRelease
}

function agentRefreshCandidatesHandler(): (request: Request) => Promise<Response> {
  if (!agentRefreshCandidates) {
    agentRefreshCandidates = createAgentRefreshCandidatesHandler(getMachineDeps())
  }
  return agentRefreshCandidates
}

function agentPublishHandler(operation: string): (request: Request) => Promise<Response> {
  const existing = publishHandlers.get(operation)
  if (existing) return existing
  const handler = createAgentPublishHandler(getMachineDeps(), operation)
  publishHandlers.set(operation, handler)
  return handler
}

function agentInboxHandler(operation: string): (request: Request) => Promise<Response> {
  const existing = inboxHandlers.get(operation)
  if (existing) return existing
  const handler = createAgentInboxHandler(getMachineDeps(), operation)
  inboxHandlers.set(operation, handler)
  return handler
}

async function handle(req: Request): Promise<Response> {
  const op = (new URL(req.url).searchParams.get('op') ?? '').trim()
  if (op === AGENT_INGEST_OP) return agentIngestHandler()(req)
  if (op === AGENT_CONFIG_OP) return agentConfigHandler()(req)
  if (op === AGENT_PHOTO_UPLOAD_OP) return agentPhotoUploadHandler()(req)
  if (op === AGENT_RELEASE_OP) return agentReleaseHandler()(req)
  if (op === AGENT_REFRESH_CANDIDATES_OP) return agentRefreshCandidatesHandler()(req)
  if ([AGENT_PUBLISH_PROBE_OP, AGENT_PUBLISH_CLAIM_OP, AGENT_PUBLISH_HEARTBEAT_OP, AGENT_PUBLISH_STATE_OP, AGENT_PUBLISH_BRANCH_OP, AGENT_PUBLISH_FINISH_OP, AGENT_PUBLISH_CANARY_CLAIM_OP, AGENT_PUBLISH_CANARY_RESULT_OP].includes(op)) return agentPublishHandler(op)(req)
  if (AGENT_INBOX_OPS.includes(op)) return agentInboxHandler(op)(req)
  // The Airtable mirror (ledger step 030): any active member, not admin-only.
  if (op === AIRTABLE_SYNC_OP) return handleAirtableSync(req)
  if (op === COMPANY_LINK_OP) return handleCompanyLink(req)
  if (op !== '') {
    return json({ error: `operation is not allowlisted: ${op}` }, 400)
  }

  // Everything below is the human import surface, and it is POST-only. This
  // route exports GET as well now, because two of the four machine operations
  // above are GETs and a route that exports only POST never runs for them —
  // the platform answers 405 before `handle` is entered, which is why
  // `agent.config` and `agent.release` were unreachable in every deployment
  // while their handlers looked correct in isolation. Refusing here keeps that
  // widening confined to the four ops: a GET that falls through must not enter
  // a flow that reads a body, or an authenticated GET would be answered
  // `invalid JSON body` by an action that was never meant to see it.
  if (req.method.toUpperCase() !== 'POST') {
    return json({ error: `${req.method} is not allowed` }, 405)
  }

  let writer: NeonWriter
  try {
    writer = await neonWriter(req)
    if (writer.actor.role !== 'admin') {
      throw new AuthorizationError(403, 'Admin access required')
    }
  } catch (error) {
    const denial = authorizationResponse(error)
    if (denial) return denial
    // The database was not reached, so no membership decision was taken and
    // the answer below would be a claim about one. Named cause, honest status.
    const unavailable = unavailableResponse(error)
    if (unavailable) return unavailable
    console.error(
      'Import authorization failed:',
      error instanceof Error ? error.name : 'UnknownError',
    )
    return json({ error: 'Could not verify team access' }, 500)
  }

  const contentLength = Number(req.headers.get('content-length') ?? 0)
  if (Number.isFinite(contentLength) && contentLength > MAX_REQUEST_BYTES) {
    return json({ error: 'request body is too large' }, 413)
  }

  let payload: Record<string, unknown>
  try {
    const parsed = await req.json()
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      return json({ error: 'JSON body must be an object' }, 400)
    }
    payload = parsed as Record<string, unknown>
  } catch {
    return json({ error: 'invalid JSON body' }, 400)
  }

  const action = typeof payload.action === 'string' ? payload.action : ''
  if (CONTACT_ACTIONS.has(action)) {
    return afterCommit(action, payload, writer, await handleContactImport(action, payload))
  }

  if (COMPANY_ACTIONS.has(action)) {
    return afterCommit(action, payload, writer, await handleCompanyImport(action, payload))
  }

  if (STATS_ACTIONS.has(action)) {
    return handleImportStats(payload)
  }

  if (CONVERSATION_ACTIONS.has(action)) {
    return handleConversationImport(payload, req)
  }

  return json({ error: 'unknown import action' }, 400)
}

/** Budget for the mirror refresh that follows a CSV commit. */
const COMMIT_SYNC_BUDGET_MS = 15_000

/**
 * A committed CSV import refreshes the Airtable mirror of its base so the new
 * contacts link to their leads without waiting for the daily cron. Best effort:
 * the import already succeeded, and its response is returned unchanged.
 */
async function afterCommit(
  action: string,
  payload: Record<string, unknown>,
  writer: NeonWriter,
  response: Response,
): Promise<Response> {
  if ((action !== 'contact_commit' && action !== 'company_commit') || !response.ok) return response
  const base = isAirtableBase(payload.base) ? payload.base : DEFAULT_AIRTABLE_BASE
  try {
    await syncAirtable(
      { store: writer.store, actor: writer.actor },
      { budgetMs: COMMIT_SYNC_BUDGET_MS, bases: [base] },
    )
  } catch (error) {
    console.error('Airtable mirror refresh after import failed:', error instanceof Error ? error.name : 'UnknownError')
  }
  return response
}

// Both verbs, one dispatcher. `agent.config` and `agent.release` are GETs (the
// agent calls them with `requests.get`), and a route that exports only POST is
// answered 405 by the platform before `handle` runs — so the two operations
// were unreachable in every deployment while their handlers were correct in
// isolation. `notify-replies.ts` and `identity.ts` already export both for the
// same reason. `tests/importRoute.test.ts` exercises these symbols, rather than
// the handler factories, because the defect was in the export list.
export const GET = (req: Request) => handle(req)
export const POST = (req: Request) => handle(req)
