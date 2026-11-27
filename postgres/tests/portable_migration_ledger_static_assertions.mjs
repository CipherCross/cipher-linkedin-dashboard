#!/usr/bin/env node
// Static assertions for the S08 ledger, dump/restore and reconciliation
// artifacts. Runs without a database.
//
//   node postgres/tests/portable_migration_ledger_static_assertions.mjs
//
// Checks:
//   * the manifest is well formed, declares 001 .. 007 contiguously, pins a
//     SHA-256 for every artifact -- including the additive control-plane
//     role-bootstrap extensions, which are not steps -- and declares no down
//     migration path;
//   * no step uses CREATE INDEX CONCURRENTLY, which the one-step-one-transaction
//     runner cannot apply;
//   * every pinned SHA-256 matches the file on disk;
//   * the four published baseline artifacts still carry the digests S05, S06,
//     S07 and the identity ledger session published, so a later session
//     provably did not edit them;
//   * no provider marker appears in executable SQL, script or manifest content
//     (a provider name inside a comment is documentation, not a dependency, and
//     comments are stripped before the sweep);
//   * no secret, credential, password or connection string appears anywhere;
//   * no already-applied migration and no published baseline artifact changed
//     relative to the current branch's merge base with main.

import { execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { readFileSync, existsSync, statSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const REPO_DIR = resolve(dirname(fileURLToPath(import.meta.url)), '..', '..');
const BASELINE_DIR = join(REPO_DIR, 'postgres', 'tenant-baseline', 'v1');
const MANIFEST_PATH = join(BASELINE_DIR, 'ledger.manifest.json');

// The digests S05, S06, S07, the identity ledger session and S17 published for
// the baseline set. 005 joins the list here, at the digest S17 publishes, so any
// later edit to it fails two independent checks rather than one.
//
// A new artifact is deliberately NOT added to PROTECTED_PATHS in the session that
// introduces it: that list is checked against the diff since the merge base, so a
// session's own new file would flag itself. The session after adds it. S17 is
// that session for 004, which is why 004 appears below *and* in PROTECTED_PATHS.
//
// 005 graduated on that schedule under B2, 006 under S14, 007 under S18, 008
// under S21, and 009 and 010 under S22 — every step 001..010 is now in both
// lists. Promotion happens only once the owner has applied the step, because
// PROTECTED_PATHS means "already applied, never touch again" and an unapplied
// step may still need a correction. 008 spent one session written-but-unapplied
// for exactly that reason, and S21 promotes it in the same edit that applied it.
const IMMUTABLE_BASELINE = {
  '001_portable_business_baseline.sql':
    '4ad64a8c20e05b8c8858e311458d0bc6e421456531ad8e80a414d93e27a05415',
  '002_identity_roles_actor_rls.sql':
    '18a779f3abd99592a1af71430f87b4f93c7beff3fba75924fa0122ae0b3c3d80',
  '003_functions_triggers_ai_guard.sql':
    'a46a8e61f9b890e628b2d22d9fd2659f2ac39a7d01154f1b67a0c046d4448e92',
  '004_identity_write_path_and_store.sql':
    '2ec822cad4067273aac7ead38e1dfdb29dc8dbf3ce5e1ee1765ea0e24ecf7163',
  '005_identity_atomic_invite.sql':
    '229442570c0440d5a6f0d1ae336e9e80924155d9437bab5347855eaed3ee27e8',
  '006_messages_direction_seek_index.sql':
    '87991430eca2ffc22a69a0570d6d4f45e9b852dc4274a4828f84306dfa37bf47',
  '007_ai_system_write_path.sql':
    'cf99c5a2c06b9b1c11305b9d1d6e23880e9d64efe3fddc6e7c299372a9d47e77',
  '008_ai_system_auto_advance_execute.sql':
    'cf3db7c6713ed53489120cdafecaa36154bddf45104e3daa574c7b15988a0796',
  '009_machine_ingest_path.sql':
    'ae8e9fb9ad11aef10e58a773451bafb8aae5b35ec58d438a8047c6d888dd8267',
  '010_machine_schema_usage.sql':
    'b993324b7b741754284cdea213e5f7aa79a842706dfbf32e6a94df67e0f939c2',  // 011..025 joined in the session after 025's apply, together: every one of
  // them was recorded in production's app_ledger.applied_migration on
  // 2026-10-15 (status 25/25, digests below equal to the ledger's), but none
  // had been pinned here, and 014..022 had not reached PROTECTED_PATHS either.
  '011_sequence_builder_workspace.sql':
    'b4612536015860a46f8a46fa9e0b9ecbb3168c0e52587939b180021b5dca8904',
  '012_sequence_publish_jobs.sql':
    '44be8a9bb0876ae79ea81d699925aa0d8a4f98c827e107e3294fef0a4f91af5c',
  '013_sequence_campaign_links.sql':
    '53d14448536e3d27b570150d20b8a16ecee918504f5eaa01c05aca0de70dfe19',
  '014_campaign_runtime_status.sql':
    '91d283f0dfbd199a1850fb66655c08c2e58ee5e9321cb34dd532cf9333626732',
  '015_sequence_publish_compatibility.sql':
    '5e8ae8312695e501d5375752079e50ed42243d94913e7a17e7f6107ef8db84f5',
  '016_sequence_publish_replacement_write.sql':
    '2ad81230278e4dabf98069b66d1cfe7ebcaeb32e2a2fe640bd4a47f7af1a660c',
  '017_manual_reply_review.sql':
    '3c74cc0b1f6a9f9ce115350084dc6d95bd4454b4c82166b6796cf01c42c8e744',
  '018_manual_reply_review_activation_fix.sql':
    'd4a1090213b5f8963c1825561fc1d7962bd9940706c7fa15d231340c1b725cad',
  '019_messages_chat_store_identity.sql':
    '256dff364d2692d0794dc9e58fb26b0d110685878bd2f9617ca657cbe70ba6c3',
  '020_reply_review_machine_invalidation.sql':
    'e30fdf5ad9cf03a1144d2d55f54bf2a806a95cb06dc4cefd77b09f29a7aa4a53',
  '021_follow_up_outcome_resolves_action.sql':
    '39c1121429e5bb21f14af243560eced426a8f9eef5f155ac8621913914db081a',
  '022_conversation_contacts.sql':
    'ee8cd4fb009363c58b41a1924e3400cf1134ef99b5f76637e9b42ac19ab781a5',
  '023_ai_read_sequences_reviews.sql':
    '6e9b12defe6a699d23d29a6d111d4e8f3471bf494941b1a3a7dc6fbbc2dc93bd',
  '024_message_step_attribution.sql':
    'eeec624ea71dfd051fe5639fb6ac98d8c07f236f4437e306244195c11ff1733b',
  '025_pipeline_replied_stage.sql':
    'a9db4be5223dfe7592820d2d4c489b968d29bda9573698fc59ce2d001b589e2e',
  // 026 and 027 joined once production's ledger read 27/27 (2026-10-20).
  '026_pipeline_retired_slugs_check.sql':
    '3e00b2df9ccf8393be7a06527cc6993b639a7af6ca9dd135c637b55c97f88cca',
  '027_coach_prompt_training.sql':
    '80d419180441d2fc7fc8fc25dfff82d544fb80b3bcae909774fa6b3723eb7e41',
};

// Everything the ledger sessions add. Every one of these is swept for markers
// and secrets. A new baseline artifact that is not on this list is never swept,
// so the list grows with the baseline: the identity ledger session's seven files
// are at the end.
const S08_ARTIFACTS = [
  'postgres/tenant-baseline/v1/000_control_plane_role_bootstrap.sql',
  'postgres/tenant-baseline/v1/000_migration_ledger.sql',
  'postgres/tenant-baseline/v1/restore_window_open.sql',
  'postgres/tenant-baseline/v1/restore_window_close.sql',
  'postgres/tenant-baseline/v1/ledger.manifest.json',
  'postgres/tools/portable_migration_ledger.mjs',
  'postgres/tests/portable_schema_inventory_snapshot.sql',
  'postgres/tests/portable_sequence_state.sql',
  'postgres/tests/portable_restore_reconciliation.sql',
  'postgres/tests/portable_restore_behavior_assertions.sql',
  'postgres/tests/portable_restore_ai_guard_assertions.sql',
  'postgres/tests/portable_dump_restore_test_roles.sql',
  'postgres/tests/portable_migration_ledger_tests.sh',
  'postgres/tests/portable_campaign_runtime_status_assertions.sql',
  'postgres/tests/portable_dump_restore_cleanroom.sh',
  'postgres/tests/portable_migration_ledger_static_assertions.mjs',
  'docs/platform-ops/g1-dump-restore-go-no-go.json',
  // Identity ledger session (step 004 and its control-plane prerequisite).
  'postgres/tenant-baseline/v1/000_identity_store_role_bootstrap.sql',
  'postgres/tenant-baseline/v1/004_identity_write_path_and_store.sql',
  'postgres/tests/portable_identity_write_path_catalog_assertions.sql',
  'postgres/tests/portable_identity_write_path_behavior_assertions.sql',
  'postgres/tests/portable_identity_store_isolation_assertions.sql',
  'postgres/tests/portable_identity_write_path_ai_boundary_assertions.sql',
  'postgres/tests/portable_identity_write_path_cleanroom.sh',
  // S17 (step 005, the atomic cross-store invite).
  'postgres/tenant-baseline/v1/005_identity_atomic_invite.sql',
  'postgres/tests/portable_identity_atomic_invite_assertions.sql',
  'postgres/tests/portable_identity_atomic_invite_cleanroom.sh',
  // S13 consolidation (step 006, the message keyset's index).
  'postgres/tenant-baseline/v1/006_messages_direction_seek_index.sql',
  // S15 (the AI execution role bootstrap and step 007, the system write path).
  'postgres/tenant-baseline/v1/000_ai_execution_role_bootstrap.sql',
  'postgres/tenant-baseline/v1/007_ai_system_write_path.sql',
  // S18 (step 008, the auto-advance EXECUTE grant the classify cron waits on).
  'postgres/tenant-baseline/v1/008_ai_system_auto_advance_execute.sql',
  // S21 (the machine ingest role bootstrap, step 009's write path and step 010,
  // the schema grant 009 omitted).
  'postgres/tenant-baseline/v1/000_machine_ingest_role_bootstrap.sql',
  'postgres/tenant-baseline/v1/009_machine_ingest_path.sql',
  'postgres/tenant-baseline/v1/010_machine_schema_usage.sql',
  // Sequence Builder's additive shared drafting workspace (step 011).
  'postgres/tenant-baseline/v1/011_sequence_builder_workspace.sql',
  // Approval-gated Sequence Builder -> Linked Helper publishing queue (step 012).
  'postgres/tenant-baseline/v1/012_sequence_publish_jobs.sql',
  // Explicit campaign-to-sequence links and shared deployment reads (step 013).
  'postgres/tenant-baseline/v1/013_sequence_campaign_links.sql',
  // Last-observed, read-only Linked Helper runtime/archive state (step 014).
  'postgres/tenant-baseline/v1/014_campaign_runtime_status.sql',
  // Measured LH2 compatibility contracts and notebook-1 canaries (step 015).
  'postgres/tenant-baseline/v1/015_sequence_publish_compatibility.sql',
  // Manual reply review additive schema (step 017).
  'postgres/tenant-baseline/v1/017_manual_reply_review.sql',
  // Manual reply review activation correction (step 018).
  'postgres/tenant-baseline/v1/018_manual_reply_review_activation_fix.sql',
  'postgres/tests/portable_manual_reply_review_activation_fix_assertions.mjs',
  // Chat-store message identity (step 019).
  'postgres/tenant-baseline/v1/019_messages_chat_store_identity.sql',
  // Machine-safe reply-review invalidation during message identity adoption (step 020).
  'postgres/tenant-baseline/v1/020_reply_review_machine_invalidation.sql',
  'postgres/tests/portable_reply_review_machine_invalidation_assertions.mjs',
  // Follow-up outcomes resolve a still-'follow_up' action (step 021).
  'postgres/tenant-baseline/v1/021_follow_up_outcome_resolves_action.sql',
  // Names of conversation partners who have no lead (step 022).
  'postgres/tenant-baseline/v1/022_conversation_contacts.sql',
  // AI sandbox reads of reply reviews, contact names and sequence lineage (step 023).
  'postgres/tenant-baseline/v1/023_ai_read_sequences_reviews.sql',
  // Derived message-to-step attribution cache and its performance view (step 024).
  'postgres/tenant-baseline/v1/024_message_step_attribution.sql',
  // The pipeline stops repeating reply sentiment: one 'replied' stage (step 025).
  'postgres/tenant-baseline/v1/025_pipeline_replied_stage.sql',
  // The lead CHECKs stop accepting the slugs 025 retired (step 026).
  'postgres/tenant-baseline/v1/026_pipeline_retired_slugs_check.sql',
  // The coach's versioned prompt and its training workspace (step 027).
  'postgres/tenant-baseline/v1/027_coach_prompt_training.sql',
  // The coach's lead context: profiles, company, website, our company (step 028).
  'postgres/tenant-baseline/v1/028_coach_lead_context.sql',
  // Repeated outbound chat-store copies removed (step 029).
  'postgres/tenant-baseline/v1/029_repeated_outbound_cleanup.sql',
  // Companies from Airtable, the lead <-> company link, and countries (step 030).
  'postgres/tenant-baseline/v1/030_companies_countries.sql',
  // The lead <-> company link refresh as one definer call (step 031).
  'postgres/tenant-baseline/v1/031_lead_company_link_refresh.sql',
];

const EXECUTABLE_SCRIPTS = [
  'postgres/tests/portable_migration_ledger_tests.sh',
  'postgres/tests/portable_dump_restore_cleanroom.sh',
  'postgres/tests/portable_identity_write_path_cleanroom.sh',
  'postgres/tests/portable_identity_atomic_invite_cleanroom.sh',
  // The only harness here whose privileged principal is a NON-SUPERUSER, which
  // is the shape a managed provider actually hands over. It exists because the
  // control plane's bootstrap-state and ledger-presence probes were covered only
  // by mocked rows, and the privileges they really need are what broke S26's
  // step-3 retry.
  'postgres/tests/portable_control_plane_bootstrap_state_cleanroom.sh',
];

// Paths no session may touch, on any branch, for the life of the migration.
//
// This list was originally S08's own blast-radius contract and also carried
// 'frontend/', 'sync-agent/' and 'ops/'. Those three were session scope, not
// invariants: once S08 merged they only ever fired on later branches doing
// exactly the work they were commissioned to do (S11 phase 1 was the first).
// They were removed rather than weakened. What remains is genuinely immutable:
// already-applied migrations, and the published baseline set — the latter also
// enforced, more strongly, by the IMMUTABLE_BASELINE digest checks above.
// supabase/migrations/ and supabase/tenant-baseline/ were protected here until the
// legacy schema was deleted on 2026-09-29 (owner decision: Supabase is retired).
const PROTECTED_PATHS = [
  'postgres/tenant-baseline/v1/001_portable_business_baseline.sql',
  'postgres/tenant-baseline/v1/002_identity_roles_actor_rls.sql',
  'postgres/tenant-baseline/v1/003_functions_triggers_ai_guard.sql',
  // Added by S17, the session after the one that introduced it, exactly as the
  // identity ledger handoff asked. It is applied to the live project, so from
  // here on it is as immutable as 001..003.
  'postgres/tenant-baseline/v1/004_identity_write_path_and_store.sql',
  // Added by B2, the session after S17, for the same reason and on the same
  // schedule: 005 is applied to the live project, so it is now as immutable as
  // 001..004. S17 could not add it, because this list is checked against the
  // diff since the merge base and a session's own new file would flag itself.
  'postgres/tenant-baseline/v1/005_identity_atomic_invite.sql',
  // Added by S14, the session after the S13 consolidation, on the same schedule
  // for the same reason: 006 is applied to the live project (ledger 6/6), so it
  // is now as immutable as 001..005. N-S13-consolidation Known limit 7 explains
  // why the session that wrote it could not promote it itself.
  'postgres/tenant-baseline/v1/006_messages_direction_seek_index.sql',
  // Added by S18, the session after S15, on the same schedule for the same
  // reason: 007 is applied to the live project (ledger 7/7, applied as
  // app_migration under the owner's explicit authorisation), so it is now as
  // immutable as 001..006. S15 could not promote it — it had written the step
  // but the owner had not yet authorised the apply, and PROTECTED_PATHS means
  // "already applied, never touch again".
  'postgres/tenant-baseline/v1/007_ai_system_write_path.sql',
  // Added by S21, the session after S18, on the same schedule for the same
  // reason: 008 is applied to the live project (ledger 8/8, applied as
  // app_migration under the owner's explicit authorisation), so it is now as
  // immutable as 001..007. S18 could not promote it — it wrote the step and the
  // owner declined the apply on 2026-08-06, and PROTECTED_PATHS means "already
  // applied, never touch again" rather than "written".
  'postgres/tenant-baseline/v1/008_ai_system_auto_advance_execute.sql',
  // Added by S22, the session after S21, on the same schedule for the same
  // reason: 009 and 010 are both applied to the live project (ledger 10/10,
  // applied as app_migration under the owner's explicit authorisation), so they
  // are now as immutable as 001..008. S21 could not promote either — this list
  // is checked against the diff since the merge base, so the session that
  // introduces an artifact would have its own new file flagged as a violation.
  //
  // 010 is the correction to 009's omitted schema grant, and it is a separate
  // step precisely because 009 was already applied when the omission surfaced.
  // Both are frozen here for the same reason: an applied step's bytes are pinned
  // in app_ledger.applied_migration on every database that received it.
  'postgres/tenant-baseline/v1/009_machine_ingest_path.sql',
  'postgres/tenant-baseline/v1/010_machine_schema_usage.sql',
  // Added by the LH2 publishing session, on the same schedule for the same
  // reason: 011 backs the Sequence Builder workspace in daily use and 012 backs
  // the publish queue that carried a real job end to end on 2026-08-31 — a
  // machine claimed it, published a campaign and reported a verified result,
  // which is only possible against an applied 012. Neither could be promoted by
  // the session that wrote it: this list is checked against the diff since the
  // merge base, so a session's own new file would flag itself.
  'postgres/tenant-baseline/v1/011_sequence_builder_workspace.sql',
  'postgres/tenant-baseline/v1/012_sequence_publish_jobs.sql',
  // Added by the session that applied it, which is the earliest any session
  // could: 013 was written and merged by the phase-1 session, so that session's
  // own diff would have flagged the file. It is applied to the live project
  // (ledger 13/13, as app_migration under the owner's explicit authorisation)
  // and is now as immutable as 001..012.
  //
  // It was applied a session late, and that gap was an outage: the campaign
  // route snapshot and `sequences.hub` both join `campaign_sequence_links`, so
  // from the moment those reads deployed until the apply, every campaign page
  // answered 500. A read must not ship ahead of the step that creates what it
  // names.
  'postgres/tenant-baseline/v1/013_sequence_campaign_links.sql',
  // 014..025, promoted together by the session after 025's apply. Production's
  // ledger status read 25/25 on 2026-10-15 with every digest matching the
  // manifest, so each is applied and as immutable as 001..013. 014..022 were
  // applied sessions earlier and should have been promoted then; the gap was
  // only noticed here. A correction to any of them is a new step (026 is the
  // first: it narrows the stage CHECK 025 widened).
  'postgres/tenant-baseline/v1/014_campaign_runtime_status.sql',
  'postgres/tenant-baseline/v1/015_sequence_publish_compatibility.sql',
  'postgres/tenant-baseline/v1/016_sequence_publish_replacement_write.sql',
  'postgres/tenant-baseline/v1/017_manual_reply_review.sql',
  'postgres/tenant-baseline/v1/018_manual_reply_review_activation_fix.sql',
  'postgres/tenant-baseline/v1/019_messages_chat_store_identity.sql',
  'postgres/tenant-baseline/v1/020_reply_review_machine_invalidation.sql',
  'postgres/tenant-baseline/v1/021_follow_up_outcome_resolves_action.sql',
  'postgres/tenant-baseline/v1/022_conversation_contacts.sql',
  'postgres/tenant-baseline/v1/023_ai_read_sequences_reviews.sql',
  'postgres/tenant-baseline/v1/024_message_step_attribution.sql',
  'postgres/tenant-baseline/v1/025_pipeline_replied_stage.sql',
  // Applied on production 2026-10-20 (ledger 27/27).
  'postgres/tenant-baseline/v1/026_pipeline_retired_slugs_check.sql',
  'postgres/tenant-baseline/v1/027_coach_prompt_training.sql',
];

// Provider surfaces the portable baseline must not depend on.
const PROVIDER_MARKERS = [
  /\bsupabase\b/i,
  /\bpostgrest\b/i,
  /\bservice_role\b/i,
  /\bauth\.(uid|users|jwt)\b/i,
  /\bstorage\.(objects|buckets)\b/i,
  /\banon\b/i,
  /\bauthenticated\b/i,
  /\bauthenticator\b/i,
  /\bai_sql_runner\b/i,
  /\bneon\b/i,
  /\bvercel\b/i,
  /\bcloudflare\b/i,
];

// Two files necessarily name provider surfaces in executable content, because
// their whole job is to prove those surfaces are absent. Exempting them from the
// marker sweep is explicit and reasoned rather than a silent regex hole; the
// credential sweep still applies to both.
const MARKER_SWEEP_EXEMPT = {
  'postgres/tests/portable_restore_reconciliation.sql':
    'asserts that no provider schema or provider role exists after restore, so it must name them',
  'postgres/tests/portable_migration_ledger_static_assertions.mjs':
    'defines the marker patterns themselves',
  'docs/platform-ops/g1-dump-restore-go-no-go.json':
    'is the owner decision document; naming the provider being adopted and the one being left is its purpose. It is swept for resource IDs and credentials instead.',
};

// Provider RESOURCE identifiers, as opposed to provider names. These must not
// appear anywhere, including in the owner decision document: an evidence file
// that carries a project, endpoint or account identifier stops being safe to
// share and starts being an inventory of live infrastructure.
const RESOURCE_ID_MARKERS = [
  /\bprj_[A-Za-z0-9]{8,}/,
  /\bteam_[A-Za-z0-9]{8,}/,
  /\bacct_[A-Za-z0-9]{8,}/,
  /\barn:aws:/i,
  /\bep-[a-z0-9]+-[a-z0-9]+-\d{5,}/i,
  /[A-Za-z0-9-]+\.neon\.tech/i,
  /[A-Za-z0-9-]+\.vercel\.app/i,
  /[A-Za-z0-9-]+\.supabase\.(co|in)/i,
  /[A-Za-z0-9-]+\.r2\.cloudflarestorage\.com/i,
];

// Secrets and credentials, in any file.
const SECRET_MARKERS = [
  /\bpostgres(ql)?:\/\//i,
  /\bPGPASSWORD\b/,
  /\bpassword\s*[:=]\s*['"][^'"]+['"]/i,
  /\bPASSWORD\s+'[^']+'/i,
  /\bENCRYPTED\s+PASSWORD\b/i,
  /\b(api[_-]?key|secret[_-]?key|access[_-]?token|bearer)\s*[:=]\s*['"][^'"]{8,}/i,
  /-----BEGIN [A-Z ]*PRIVATE KEY-----/,
  /\beyJ[A-Za-z0-9_-]{20,}\./,
];

let failures = 0;
let checks = 0;

function check(label, condition, detail = '') {
  checks += 1;
  if (condition) {
    process.stdout.write(`  ok   ${label}\n`);
  } else {
    failures += 1;
    process.stderr.write(`  FAIL ${label}${detail ? `: ${detail}` : ''}\n`);
  }
}

function sha256(path) {
  return createHash('sha256').update(readFileSync(path)).digest('hex');
}

// Comments are documentation. A provider name inside one is a note about what
// the artifact deliberately does NOT use; a provider name in executable code is
// a dependency. Only the latter is a finding, so comments come out first.
function stripComments(path, text) {
  if (path.endsWith('.sql')) {
    return text
      .replace(/\/\*[\s\S]*?\*\//g, ' ')
      .split('\n')
      .map((line) => line.replace(/--.*$/, ''))
      .join('\n');
  }
  if (path.endsWith('.sh')) {
    return text
      .split('\n')
      .map((line) => (/^\s*#/.test(line) ? '' : line))
      .join('\n');
  }
  if (path.endsWith('.mjs')) {
    return text
      .replace(/\/\*[\s\S]*?\*\//g, ' ')
      .split('\n')
      .map((line) => (/^\s*\/\//.test(line) ? '' : line))
      .join('\n');
  }
  return text;
}

// --- manifest ----------------------------------------------------------------

process.stdout.write('Ledger manifest\n');

const manifest = JSON.parse(readFileSync(MANIFEST_PATH, 'utf8'));

check('manifest declares the portable ledger contract',
  manifest.ledger_contract === 'portable-tenant-baseline-ledger');
check('manifest declares no down migration path',
  manifest.down_migrations?.supported === false);
check('manifest declares idempotent-skip re-apply semantics',
  manifest.reapply_semantics?.mode === 'idempotent-skip');
check('manifest declares the non-superuser apply principal',
  manifest.apply_principal?.session_user === 'app_migration'
  && manifest.apply_principal?.current_user === 'app_owner'
  && manifest.apply_principal?.superuser_forbidden === true);
check('manifest stores the ledger outside the business schema',
  manifest.ledger_store?.schema === 'app_ledger' && manifest.ledger_store?.append_only === true);
// Still seven, and that is the point rather than an oversight. The identity
// ledger session needed an eighth role and did NOT add it here: the digest of
// this artifact is recorded in app_ledger.role_bootstrap, a single-row
// append-only table, so changing its bytes would permanently break the ledger of
// every database already prepared with it. The eighth role arrives as an
// additive extension artifact, asserted separately below.
check('manifest still declares the seven-role bootstrap dependency',
  Array.isArray(manifest.role_bootstrap?.required_roles)
  && manifest.role_bootstrap.required_roles.length === 7
  && manifest.role_bootstrap.is_ledger_step === false);
check('manifest declares thirty-two steps in order 1 -> 2 -> ... -> 32',
  manifest.steps.length === 32 && manifest.steps.every((s, i) => s.step === i + 1));

const contactsStep = manifest.steps.find((s) => s.step === 22);
const contactsSql = readFileSync(join(BASELINE_DIR, '022_conversation_contacts.sql'), 'utf8')
  .replace(/--[^\n]*/g, '');
check('manifest declares step 022 conversation contacts',
  contactsStep?.artifact === '022_conversation_contacts.sql' && contactsStep.owner_role_entered_by === 'artifact');
check('step 022 creates the table as app_owner and returns to the session role',
  /^\s*SET ROLE app_owner;/m.test(contactsSql) && /RESET ROLE;\s*$/.test(contactsSql)
  && /CREATE TABLE public\.conversation_contacts \(/.test(contactsSql));
check('step 022 keys contacts on the messages thread key and enables RLS',
  /PRIMARY KEY \(instance_id, profile_url\)/.test(contactsSql)
  && /ALTER TABLE public\.conversation_contacts ENABLE ROW LEVEL SECURITY;/.test(contactsSql)
  && !/FORCE ROW LEVEL SECURITY/.test(contactsSql));
check('step 022 scopes the machine to its own instance and gives members read only',
  /FOR ALL TO app_machine\s+USING \(instance_id = public\.machine_actor_instance\(\)\)\s+WITH CHECK \(instance_id = public\.machine_actor_instance\(\)\)/.test(contactsSql)
  && /FOR SELECT TO app_runtime, app_readonly\s+USING \(public\.is_active_team_member\(\)\)/.test(contactsSql)
  && /GRANT SELECT, INSERT, UPDATE ON TABLE public\.conversation_contacts TO app_machine;/.test(contactsSql)
  && /GRANT SELECT ON TABLE public\.conversation_contacts TO app_runtime, app_readonly;/.test(contactsSql));
check('step 022 grants no DELETE and no AI sandbox access',
  !/GRANT[^;]*DELETE/.test(contactsSql) && !/app_ai_runner/.test(contactsSql));

// Step 022 was written with no AI access; step 023 is where that changed, so the
// 022 check above still describes 022's own bytes and stays true.
const aiReadStep = manifest.steps.find((s) => s.step === 23);
const aiReadPath = join(BASELINE_DIR, '023_ai_read_sequences_reviews.sql');
const aiReadSql = stripComments('023_ai_read_sequences_reviews.sql', readFileSync(aiReadPath, 'utf8'));
check('manifest declares step 023 AI sandbox reads',
  aiReadStep?.artifact === '023_ai_read_sequences_reviews.sql' && aiReadStep.owner_role_entered_by === 'artifact');
check('step 023 manifest digest matches its artifact',
  aiReadStep?.sha256 === sha256(aiReadPath), `manifest ${aiReadStep?.sha256}, disk ${sha256(aiReadPath)}`);
check('step 023 runs as app_owner and returns to the session role',
  /^\s*SET ROLE app_owner;/m.test(aiReadSql) && /RESET ROLE;\s*$/.test(aiReadSql));
check('step 023 grants the AI sandbox SELECT only, with a read policy per relation',
  ['reply_reviews', 'reply_review_reasons', 'conversation_reply_review_state', 'conversation_contacts',
    'sequence_documents', 'sequence_versions', 'sequence_publish_jobs', 'sequence_publish_branches',
    'campaign_sequence_links'].every((t) =>
    new RegExp(`CREATE POLICY ${t}_ai_read ON public\\.${t} FOR SELECT TO app_ai_runner USING \\(true\\);`).test(aiReadSql))
  && !/\b(INSERT|UPDATE|DELETE|TRUNCATE|DROP|ALTER|REVOKE|FUNCTION|VIEW)\b/i.test(aiReadSql)
  && (aiReadSql.match(/\bGRANT\b/g) ?? []).length === (aiReadSql.match(/\bGRANT SELECT\b/g) ?? []).length
  && /TO app_ai_runner;/.test(aiReadSql) && !/TO (app_runtime|app_readonly|app_system|app_machine|PUBLIC)\b/.test(aiReadSql));
check('step 023 keeps machine plumbing out of the AI view of publish lineage',
  !/\b(target_machine_key|claimed_by_credential_id|idempotency_key|payload_digest|lease_expires_at|verification_summary|target_account_snapshot)\b/.test(aiReadSql)
  && !/GRANT SELECT ON TABLE[^;]*sequence_publish_(jobs|branches)/.test(aiReadSql)
  && !/sequence_comment_|sequence_publish_targets|reply_review_events|reply_review_mutations|legacy_reply_classifications/.test(aiReadSql));

const attributionStep = manifest.steps.find((s) => s.step === 24);
const attributionPath = join(BASELINE_DIR, '024_message_step_attribution.sql');
const attributionSql = stripComments('024_message_step_attribution.sql', readFileSync(attributionPath, 'utf8'));
check('manifest declares step 024 message step attribution',
  attributionStep?.artifact === '024_message_step_attribution.sql' && attributionStep.owner_role_entered_by === 'artifact');
check('step 024 manifest digest matches its artifact',
  attributionStep?.sha256 === sha256(attributionPath), `manifest ${attributionStep?.sha256}, disk ${sha256(attributionPath)}`);
check('step 024 runs as app_owner and returns to the session role',
  /^\s*SET ROLE app_owner;/m.test(attributionSql) && /RESET ROLE;\s*$/.test(attributionSql));
check('step 024 keys attribution on the message and cascades with it',
  /PRIMARY KEY \(message_id\)/.test(attributionSql)
  && /REFERENCES public\.messages\(id\) ON DELETE CASCADE/.test(attributionSql)
  && /ALTER TABLE public\.message_step_attribution ENABLE ROW LEVEL SECURITY;/.test(attributionSql));
check('step 024 grants reads only, and the refresh only to app_system',
  /GRANT SELECT ON TABLE public\.message_step_attribution TO app_ai_runner, app_runtime, app_readonly;/.test(attributionSql)
  && /GRANT EXECUTE ON FUNCTION public\.refresh_message_step_attribution\(text, boolean\) TO app_system;/.test(attributionSql)
  && (attributionSql.match(/\bGRANT EXECUTE\b/g) ?? []).length === 1
  && !/GRANT[^;]*\b(INSERT|UPDATE|DELETE|TRUNCATE)\b/i.test(attributionSql)
  && ['normalize_message_text(text)', 'message_template_pattern(text)', 'refresh_message_step_attribution(text, boolean)']
    .every((f) => attributionSql.includes(`REVOKE ALL ON FUNCTION public.${f} FROM PUBLIC;`)));
check('step 024 never deletes and changes no existing object',
  !/\b(DELETE|TRUNCATE|DROP)\b/i.test(attributionSql.replace(/ON DELETE CASCADE/g, ''))
  && !/ALTER TABLE public\.(messages|leads|campaigns|campaign_steps)\b/.test(attributionSql)
  && !/CREATE OR REPLACE/i.test(attributionSql));
check('step 024 performance view runs with the reader\'s rights',
  /CREATE VIEW public\.step_attribution_performance WITH \(security_invoker='true'\)/.test(attributionSql));

const repliedStageStep = manifest.steps.find((s) => s.step === 25);
const repliedStagePath = join(BASELINE_DIR, '025_pipeline_replied_stage.sql');
const repliedStageSql = stripComments('025_pipeline_replied_stage.sql', readFileSync(repliedStagePath, 'utf8'));
check('manifest declares step 025 pipeline replied stage',
  repliedStageStep?.artifact === '025_pipeline_replied_stage.sql' && repliedStageStep.owner_role_entered_by === 'artifact');
check('step 025 manifest digest matches its artifact',
  repliedStageStep?.sha256 === sha256(repliedStagePath), `manifest ${repliedStageStep?.sha256}, disk ${sha256(repliedStagePath)}`);
check('step 025 runs as app_owner and returns to the session role',
  /^\s*SET ROLE app_owner;/m.test(repliedStageSql) && /RESET ROLE;\s*$/.test(repliedStageSql));
check('step 025 allows replied and keeps the old stages allowed for the rollout window',
  /'replied'::text/.test(repliedStageSql)
  && ['interested', 'neutral', 'negative'].every((s) => new RegExp(`'${s}'::text`).test(repliedStageSql)));
check('step 025 moves interested/neutral to replied and negative to lost',
  /SET pipeline_stage = 'replied'[\s\S]*WHERE pipeline_stage IN \('interested', 'neutral'\)/.test(repliedStageSql)
  && /SET pipeline_stage = 'lost'[\s\S]*WHERE pipeline_stage = 'negative'/.test(repliedStageSql));
check('step 025 auto-advance can only write replied',
  /CREATE OR REPLACE FUNCTION public\.pipeline_auto_advance\(\)/.test(repliedStageSql)
  && !/then 'interested'|then 'negative'|else 'neutral'/.test(repliedStageSql));

const retiredSlugsStep = manifest.steps.find((s) => s.step === 26);
const retiredSlugsPath = join(BASELINE_DIR, '026_pipeline_retired_slugs_check.sql');
const retiredSlugsSql = stripComments('026_pipeline_retired_slugs_check.sql', readFileSync(retiredSlugsPath, 'utf8'));
const retiredSlugsChecks = (name) => retiredSlugsSql
  .match(new RegExp(`ADD CONSTRAINT ${name} CHECK \\(([\\s\\S]*?)\\);`))?.[1] ?? '';
const stageCheck026 = retiredSlugsChecks('leads_pipeline_stage_check');
const substatusCheck026 = retiredSlugsChecks('leads_pipeline_substatus_check');
check('manifest declares step 026 retired pipeline slugs',
  retiredSlugsStep?.artifact === '026_pipeline_retired_slugs_check.sql' && retiredSlugsStep.owner_role_entered_by === 'artifact');
check('step 026 manifest digest matches its artifact',
  retiredSlugsStep?.sha256 === sha256(retiredSlugsPath), `manifest ${retiredSlugsStep?.sha256}, disk ${sha256(retiredSlugsPath)}`);
check('step 026 runs as app_owner and returns to the session role',
  /^\s*SET ROLE app_owner;/m.test(retiredSlugsSql) && /RESET ROLE;\s*$/.test(retiredSlugsSql));
check('step 026 stage CHECK is exactly the live vocabulary, without the retired three',
  ['first_contact', 'replied', 'following_up', 'negotiations_call', 'call_booked', 'call_done',
    'proposal_in_progress', 'proposal_presented', 'client', 'lost']
    .every((slug) => stageCheck026.includes(`'${slug}'::text`))
  && (stageCheck026.match(/'[a-z_]+'::text/g) ?? []).length === 10
  && !/'(interested|neutral|negative)'/.test(stageCheck026));
check('step 026 substatus CHECK drops soft_no, hard_no and lost and keeps the six live ones',
  ['proposal', 'later', 'not_a_fit', 'waiting_decision', 'contract', 'needs_changes']
    .every((slug) => substatusCheck026.includes(`'${slug}'::text`))
  && (substatusCheck026.match(/'[a-z_]+'::text/g) ?? []).length === 6
  && !/'(soft_no|hard_no|lost)'/.test(substatusCheck026));
check('step 026 refuses to run while a lead still holds a retired slug',
  /RAISE EXCEPTION 'step 026:/.test(retiredSlugsSql)
  && /pipeline_stage IN \('interested', 'neutral', 'negative'\)/.test(retiredSlugsSql)
  && /pipeline_substatus IN \('soft_no', 'hard_no', 'lost'\)/.test(retiredSlugsSql));
check('step 026 changes no data, history, grant, policy, function or view',
  !/\b(UPDATE|INSERT|DELETE|TRUNCATE|GRANT|REVOKE|CREATE POLICY|ALTER POLICY|CREATE (OR REPLACE )?(FUNCTION|VIEW))\b/i.test(retiredSlugsSql)
  && !/pipeline_events/.test(retiredSlugsSql));

const coachTrainingStep = manifest.steps.find((s) => s.step === 27);
const coachTrainingPath = join(BASELINE_DIR, '027_coach_prompt_training.sql');
const coachTrainingSql = stripComments('027_coach_prompt_training.sql', readFileSync(coachTrainingPath, 'utf8'));
const COACH_TABLES = ['coach_prompt_versions', 'coach_prompt_state', 'coach_training_cases', 'coach_training_runs', 'coach_training_feedback'];
check('manifest declares step 027 coach prompt training',
  coachTrainingStep?.artifact === '027_coach_prompt_training.sql' && coachTrainingStep.owner_role_entered_by === 'artifact');
check('step 027 manifest digest matches its artifact',
  coachTrainingStep?.sha256 === sha256(coachTrainingPath), `manifest ${coachTrainingStep?.sha256}, disk ${sha256(coachTrainingPath)}`);
check('step 027 runs as app_owner and returns to the session role',
  /^\s*SET ROLE app_owner;/m.test(coachTrainingSql) && /RESET ROLE;\s*$/.test(coachTrainingSql));
check('step 027 enables RLS with an active-member policy on every new table',
  COACH_TABLES.every((t) => new RegExp(`ALTER TABLE public\\.${t} ENABLE ROW LEVEL SECURITY`).test(coachTrainingSql)
    && new RegExp(`CREATE POLICY ${t}_active_member ON public\\.${t}[\\s\\S]*?is_active_team_member\\(\\)`).test(coachTrainingSql)));
check('step 027 keeps versions and runs append-only and grants no DELETE',
  /GRANT INSERT ON TABLE\s+public\.coach_prompt_versions,\s+public\.coach_training_runs\s+TO app_runtime;/.test(coachTrainingSql)
  && !/GRANT[^;]*\b(DELETE|TRUNCATE|UPDATE)\b[^;]*ON TABLE[^;]*coach_(prompt_versions|training_runs)/i.test(coachTrainingSql)
  && !/GRANT[^;]*\b(DELETE|TRUNCATE)\b/i.test(coachTrainingSql));
check('step 027 gives the AI sandbox and the machine no access',
  !/app_ai_runner|app_machine|app_system/.test(coachTrainingSql));
check('step 027 writes no rows and changes no existing object except conversation_coaching',
  !/\bINSERT INTO\b|\bUPDATE public\./i.test(coachTrainingSql)
  && (coachTrainingSql.match(/ALTER TABLE public\.(?!coach_)(\w+)/g) ?? []).every((m) => m.endsWith('conversation_coaching'))
  && /ADD COLUMN prompt_version_id bigint/.test(coachTrainingSql));
check('step 027 allows one active training case per conversation',
  /CREATE UNIQUE INDEX coach_training_cases_thread_key[\s\S]*\(instance_id, profile_url\) WHERE archived_at IS NULL/.test(coachTrainingSql));

const leadContextStep = manifest.steps.find((s) => s.step === 28);
const leadContextPath = join(BASELINE_DIR, '028_coach_lead_context.sql');
const leadContextSql = stripComments('028_coach_lead_context.sql', readFileSync(leadContextPath, 'utf8'));
const CONTEXT_TABLES = ['lead_profiles', 'lh2_schema_reports', 'lead_company_context', 'company_site_snapshots'];
check('manifest declares step 028 coach lead context',
  leadContextStep?.artifact === '028_coach_lead_context.sql' && leadContextStep.owner_role_entered_by === 'artifact');
check('step 028 manifest digest matches its artifact',
  leadContextStep?.sha256 === sha256(leadContextPath), `manifest ${leadContextStep?.sha256}, disk ${sha256(leadContextPath)}`);
check('step 028 runs as app_owner and returns to the session role',
  /^\s*SET ROLE app_owner;/m.test(leadContextSql) && /RESET ROLE;\s*$/.test(leadContextSql));
check('step 028 enables RLS on every new table with an active-member policy',
  CONTEXT_TABLES.every((t) => new RegExp(`ALTER TABLE public\\.${t} ENABLE ROW LEVEL SECURITY`).test(leadContextSql)
    && new RegExp(`CREATE POLICY ${t}_active_member ON public\\.${t}[\\s\\S]*?is_active_team_member\\(\\)`).test(leadContextSql)));
check('step 028 scopes the machine to its own instance on the two tables it writes, and nowhere else',
  ['lead_profiles', 'lh2_schema_reports'].every((t) => new RegExp(`CREATE POLICY ${t}_machine_actor ON public\\.${t}[\\s\\S]*?machine_actor_instance\\(\\)[\\s\\S]*?machine_actor_instance\\(\\)`).test(leadContextSql))
  && (leadContextSql.match(/TO app_machine/g) ?? []).length === 3);
check('step 028 grants no DELETE, no TRUNCATE and nothing to the AI sandbox',
  !/GRANT[^;]*\b(DELETE|TRUNCATE)\b/i.test(leadContextSql) && !/app_ai_runner|app_system/.test(leadContextSql));
check('step 028 writes no rows and only adds columns to playbook',
  !/\bINSERT INTO\b|\bUPDATE public\./i.test(leadContextSql)
  && (leadContextSql.match(/ALTER TABLE public\.(\w+)\s+ADD/g) ?? []).every((m) => m.includes('playbook')));

const cleanupStep = manifest.steps.find((s) => s.step === 29);
const cleanupPath = join(BASELINE_DIR, '029_repeated_outbound_cleanup.sql');
const cleanupSql = stripComments('029_repeated_outbound_cleanup.sql', readFileSync(cleanupPath, 'utf8'));
check('manifest declares step 029 repeated outbound cleanup',
  cleanupStep?.artifact === '029_repeated_outbound_cleanup.sql' && cleanupStep.owner_role_entered_by === 'artifact');
check('step 029 manifest digest matches its artifact',
  cleanupStep?.sha256 === sha256(cleanupPath), `manifest ${cleanupStep?.sha256}, disk ${sha256(cleanupPath)}`);
check('step 029 deletes only later outbound chat-store copies and keeps the earliest',
  /DELETE FROM public\.messages m/.test(cleanupSql)
  && /m\.direction = 'out'/.test(cleanupSql) && /m\.external_id IS NOT NULL/.test(cleanupSql)
  && /PARTITION BY m\.instance_id, m\.profile_url, m\.content_hash\s+ORDER BY m\.sent_at, m\.id/.test(cleanupSql)
  && /r\.copy > 1/.test(cleanupSql));
check('step 029 changes no schema, grant or policy and touches no other table',
  !/\b(CREATE|ALTER|DROP|GRANT|REVOKE|TRUNCATE|UPDATE|INSERT)\b/i.test(cleanupSql.replace(/DO \$\$|\$\$;/g, ''))
  && (cleanupSql.match(/public\.(\w+)/g) ?? []).every((t) => t === 'public.messages'));

const companiesStep = manifest.steps.find((s) => s.step === 30);
const companiesPath = join(BASELINE_DIR, '030_companies_countries.sql');
const companiesSql = stripComments('030_companies_countries.sql', readFileSync(companiesPath, 'utf8'));
const COMPANY_TABLES = ['airtable_companies', 'airtable_contacts', 'lead_company_links', 'airtable_sync_state'];
check('manifest declares step 030 companies and countries',
  companiesStep?.artifact === '030_companies_countries.sql' && companiesStep.owner_role_entered_by === 'artifact');
check('step 030 manifest digest matches its artifact',
  companiesStep?.sha256 === sha256(companiesPath), `manifest ${companiesStep?.sha256}, disk ${sha256(companiesPath)}`);
check('step 030 runs as app_owner and returns to the session role',
  /^\s*SET ROLE app_owner;/m.test(companiesSql) && /RESET ROLE;\s*$/.test(companiesSql));
check('step 030 enables RLS on every new table',
  [...COMPANY_TABLES, 'countries', 'country_aliases'].every((t) => new RegExp(`ALTER TABLE public\\.${t} ENABLE ROW LEVEL SECURITY`).test(companiesSql)));
check('step 030 gives members, the system actor and the AI sandbox a policy on every mirror table',
  COMPANY_TABLES.every((t) => new RegExp(`CREATE POLICY ${t}_active_member ON public\\.${t}[\\s\\S]*?is_active_team_member\\(\\)`).test(companiesSql)
    && new RegExp(`CREATE POLICY ${t}_system_actor ON public\\.${t}[\\s\\S]*?00000000-0000-0000-0000-000000000000`).test(companiesSql)
    && new RegExp(`CREATE POLICY ${t}_ai_read ON public\\.${t} FOR SELECT TO app_ai_runner USING \\(true\\)`).test(companiesSql)));
check('step 030 grants DELETE only on lead_company_links, only to members, and only for manual links',
  (companiesSql.match(/GRANT[^;]*\bDELETE\b[^;]*;/gi) ?? []).join('') === 'GRANT DELETE ON TABLE public.lead_company_links TO app_runtime;'
  && /CREATE POLICY lead_company_links_manual_delete ON public\.lead_company_links\s+AS RESTRICTIVE FOR DELETE TO app_runtime\s+USING \(method = 'manual'\)/.test(companiesSql)
  && !/\bTRUNCATE\b/i.test(companiesSql));
check('step 030 gives the machine only reference reads and the country resolver',
  (companiesSql.match(/GRANT[^;]*app_machine[^;]*;/g) ?? []).every((g) => /countries|geo_country_code/.test(g) && !/INSERT|UPDATE|DELETE/.test(g)));
check('step 030 only adds location and country_code to leads, with the country kept by a trigger',
  /ALTER TABLE public\.leads\s+ADD COLUMN location text,\s+ADD COLUMN country_code character\(2\)/.test(companiesSql)
  && /CREATE TRIGGER refresh_lead_country_code BEFORE INSERT OR UPDATE OF location ON public\.leads/.test(companiesSql)
  && (companiesSql.match(/ALTER TABLE public\.(\w+)\s+ADD/g) ?? []).every((m) => m.includes('leads')));
check('step 030 writes rows only into the country reference tables',
  (companiesSql.match(/INSERT INTO public\.(\w+)/g) ?? []).every((m) => /public\.(countries|country_aliases)$/.test(m))
  && !/\bUPDATE public\./i.test(companiesSql) && !/\bDELETE FROM\b/i.test(companiesSql));

const linkRefreshStep = manifest.steps.find((s) => s.step === 31);
const linkRefreshPath = join(BASELINE_DIR, '031_lead_company_link_refresh.sql');
const linkRefreshSql = stripComments('031_lead_company_link_refresh.sql', readFileSync(linkRefreshPath, 'utf8'));
check('manifest declares step 031 lead company link refresh',
  linkRefreshStep?.artifact === '031_lead_company_link_refresh.sql' && linkRefreshStep.owner_role_entered_by === 'artifact');
check('step 031 manifest digest matches its artifact',
  linkRefreshStep?.sha256 === sha256(linkRefreshPath), `manifest ${linkRefreshStep?.sha256}, disk ${sha256(linkRefreshPath)}`);
check('step 031 runs as app_owner and returns to the session role',
  /^\s*SET ROLE app_owner;/m.test(linkRefreshSql) && /RESET ROLE;\s*$/.test(linkRefreshSql));
check('step 031 authorizes its caller before any work and grants EXECUTE only to the runtime and the system',
  /if not \(coalesce\(public\.is_active_team_member\(\), false\)\s+or coalesce\(pg_catalog\.current_setting\('app\.actor_id', true\), ''\) = '00000000-0000-0000-0000-000000000000'\) then\s+raise exception/.test(linkRefreshSql)
  && /REVOKE ALL ON FUNCTION public\.refresh_lead_company_links\(\) FROM PUBLIC;/.test(linkRefreshSql)
  && (linkRefreshSql.match(/GRANT[^;]*;/g) ?? []).join('') === 'GRANT EXECUTE ON FUNCTION public.refresh_lead_company_links() TO app_runtime, app_system;');
check('step 031 never re-points a manual link and deletes nothing',
  /where link\.method = 'contact_slug'/.test(linkRefreshSql) && !/\bdelete\b/i.test(linkRefreshSql));
check('step 031 changes no table, policy or other grant',
  !/\b(CREATE|ALTER|DROP) (TABLE|POLICY|VIEW|INDEX|TRIGGER)\b/i.test(linkRefreshSql) && !/\bREVOKE\b(?![^;]*refresh_lead_company_links)/.test(linkRefreshSql));

const inboxStep = manifest.steps.find((s) => s.step === 32);
const inboxPath = join(BASELINE_DIR, '032_inbox_scheduled_messages.sql');
const inboxSql = stripComments('032_inbox_scheduled_messages.sql', readFileSync(inboxPath, 'utf8'));
const INBOX_TABLES = ['lh_inbox_state', 'lh_chats', 'lh_pending_messages', 'lh_message_jobs'];
check('manifest declares step 032 inbox and scheduled messages',
  inboxStep?.artifact === '032_inbox_scheduled_messages.sql' && inboxStep.owner_role_entered_by === 'artifact');
check('step 032 manifest digest matches its artifact',
  inboxStep?.sha256 === sha256(inboxPath), `manifest ${inboxStep?.sha256}, disk ${sha256(inboxPath)}`);
check('step 032 runs as app_owner and returns to the session role',
  /^\s*SET ROLE app_owner;/m.test(inboxSql) && /RESET ROLE;\s*$/.test(inboxSql));
check('step 032 enables RLS on every new table',
  INBOX_TABLES.every((t) => new RegExp(`ALTER TABLE public\\.${t} ENABLE ROW LEVEL SECURITY`).test(inboxSql)));
check('step 032 scopes every machine policy to the credential\'s own instance',
  (inboxSql.match(/CREATE POLICY [\s\S]*?;/g) ?? [])
    .filter((policy) => /TO app_machine/.test(policy))
    .every((policy) => /instance_id = public\.machine_actor_instance\(\)/.test(policy))
  && (inboxSql.match(/CREATE POLICY [\s\S]*?;/g) ?? []).filter((policy) => /TO app_machine/.test(policy)).length === 6);
check('step 032 lets a notebook INSERT only an auto-hold unschedule into the queue',
  /CREATE POLICY lh_message_jobs_machine_auto_hold ON public\.lh_message_jobs\s+FOR INSERT TO app_machine[\s\S]*?origin = 'auto_hold'[\s\S]*?action = 'unschedule'[\s\S]*?status = 'queued'\);/.test(inboxSql));
check('step 032 lets a member queue only in their own name and withdraw only a queued job',
  /CREATE POLICY lh_message_jobs_member_insert[\s\S]*?is_active_team_member\(\)[\s\S]*?origin = 'member'[\s\S]*?created_by = CASE[\s\S]*?app\.actor_id/.test(inboxSql)
  && /CREATE POLICY lh_message_jobs_member_withdraw[\s\S]*?USING \(public\.is_active_team_member\(\) AND status = 'queued'\)\s+WITH CHECK \(public\.is_active_team_member\(\) AND status = 'cancelled'\);/.test(inboxSql)
  && /GRANT UPDATE \(status, finished_at\) ON TABLE public\.lh_message_jobs TO app_runtime;/.test(inboxSql));
check('step 032 keeps one open job per chat',
  /CREATE UNIQUE INDEX lh_message_jobs_one_open_per_chat\s+ON public\.lh_message_jobs \(instance_id, chat_id\)\s+WHERE status IN \('queued', 'claimed'\);/.test(inboxSql));
check('step 032 grants no DELETE, no TRUNCATE and nothing to the AI sandbox',
  !/GRANT[^;]*\b(DELETE|TRUNCATE)\b/i.test(inboxSql) && !/app_ai_runner|app_system/.test(inboxSql));
check('step 032 writes no rows and changes no existing table',
  !/\bINSERT INTO\b|\bUPDATE public\.|\bDELETE FROM\b/i.test(inboxSql)
  && (inboxSql.match(/ALTER TABLE public\.(\w+)/g) ?? []).every((m) => INBOX_TABLES.some((t) => m.endsWith(t))));

const activationFixStep = manifest.steps.find((s) => s.step === 18);
const activationFixPath = join(BASELINE_DIR, '018_manual_reply_review_activation_fix.sql');
const activationFixSql = readFileSync(activationFixPath, 'utf8');
check('manifest declares step 018 activation correction',
  activationFixStep?.artifact === '018_manual_reply_review_activation_fix.sql');
check('step 018 manifest digest matches its artifact',
  activationFixStep?.sha256 === sha256(activationFixPath),
  `manifest ${activationFixStep?.sha256}, disk ${sha256(activationFixPath)}`);
check('step 018 preserves the reply-review taxonomy default for legacy rows',
  /COALESCE\(m\.intent_taxonomy_version, 'reply-review-v1'\)/i.test(activationFixSql));
check('step 018 replaces activation without dropping its existing grant',
  /CREATE OR REPLACE FUNCTION public\.activate_manual_reply_review\(/i.test(activationFixSql)
  && !/DROP\s+FUNCTION/i.test(activationFixSql)
  && /REVOKE ALL ON FUNCTION public\.activate_manual_reply_review\(uuid, integer\) FROM PUBLIC/i.test(activationFixSql));

const chatStoreStep = manifest.steps.find((s) => s.step === 19);
const chatStorePath = join(BASELINE_DIR, '019_messages_chat_store_identity.sql');
const chatStoreSql = readFileSync(chatStorePath, 'utf8');
check('manifest declares step 019 chat-store message identity',
  chatStoreStep?.artifact === '019_messages_chat_store_identity.sql');
check('step 019 manifest digest matches its artifact',
  chatStoreStep?.sha256 === sha256(chatStorePath),
  `manifest ${chatStoreStep?.sha256}, disk ${sha256(chatStorePath)}`);
check('step 019 keys the external id per instance and leaves legacy rows out of the index',
  /CREATE UNIQUE INDEX messages_external_id_key[\s\S]*\(instance_id, external_id\)[\s\S]*WHERE external_id IS NOT NULL/i.test(chatStoreSql));
check('step 019 bounds the platform vocabulary and keeps every new column nullable',
  /platform IS NULL OR platform IN \('linkedin', 'sales_navigator', 'recruiter'\)/i.test(chatStoreSql)
  && !/ADD COLUMN (external_id|platform|message_type) text NOT NULL/i.test(chatStoreSql));
check('step 019 changes no grant, policy, view or DELETE capability',
  !/\b(GRANT|REVOKE|CREATE POLICY|ALTER POLICY|CREATE OR REPLACE VIEW|CREATE VIEW|DELETE|TRUNCATE|DROP)\b/i
    .test(stripComments('019_messages_chat_store_identity.sql', chatStoreSql)));

const machineInvalidationStep = manifest.steps.find((s) => s.step === 20);
const machineInvalidationPath = join(BASELINE_DIR, '020_reply_review_machine_invalidation.sql');
const machineInvalidationSql = readFileSync(machineInvalidationPath, 'utf8');
check('manifest declares step 020 machine-safe reply-review invalidation',
  machineInvalidationStep?.artifact === '020_reply_review_machine_invalidation.sql');
check('step 020 manifest digest matches its artifact',
  machineInvalidationStep?.sha256 === sha256(machineInvalidationPath),
  `manifest ${machineInvalidationStep?.sha256}, disk ${sha256(machineInvalidationPath)}`);
check('step 020 distinguishes human, machine and system invalidation',
  /is_active_team_member\(\)/i.test(machineInvalidationSql)
  && /event_provenance := 'machine'/i.test(machineInvalidationSql)
  && /event_provenance := 'system'/i.test(machineInvalidationSql));
check('step 020 preserves existing review provenance for non-human invalidation',
  /ELSE r\.reviewed_by END/i.test(machineInvalidationSql)
  && /ELSE r\.provenance END/i.test(machineInvalidationSql));

const followUpOutcomeStep = manifest.steps.find((s) => s.step === 21);
const followUpOutcomePath = join(BASELINE_DIR, '021_follow_up_outcome_resolves_action.sql');
const followUpOutcomeSql = readFileSync(followUpOutcomePath, 'utf8');
check('manifest declares step 021 follow-up outcome resolution',
  followUpOutcomeStep?.artifact === '021_follow_up_outcome_resolves_action.sql');
check('step 021 manifest digest matches its artifact',
  followUpOutcomeStep?.sha256 === sha256(followUpOutcomePath),
  `manifest ${followUpOutcomeStep?.sha256}, disk ${sha256(followUpOutcomePath)}`);
check('step 021 resolves a cleared date whose action is still follow_up',
  /CREATE OR REPLACE FUNCTION public\.reply_review_state_projection_guard\(\)/i.test(followUpOutcomeSql)
  && /AND \(NEW\.action IS NULL OR NEW\.action = 'follow_up'\) THEN\s+NEW\.action := 'resolved'/i.test(followUpOutcomeSql));
check('step 021 changes no table, policy, view or grant beyond the function it replaces',
  !/\b(GRANT|CREATE POLICY|ALTER POLICY|CREATE VIEW|CREATE OR REPLACE VIEW|ALTER TABLE|DELETE|TRUNCATE|DROP|UPDATE public)\b/i
    .test(stripComments('021_follow_up_outcome_resolves_action.sql', followUpOutcomeSql)));

const compatibilityStep = readFileSync(join(BASELINE_DIR, '015_sequence_publish_compatibility.sql'), 'utf8');
check('step 015 enforces one canary per fingerprint and one replacement per job',
  /contract_fingerprint text NOT NULL UNIQUE/i.test(compatibilityStep)
  && /sequence_publish_jobs_one_replacement UNIQUE \(replaces_job_id\)/i.test(compatibilityStep));
check('step 015 restricts automatic canaries to notebook-1 and keeps unknown contracts closed',
  /instance_id = 'notebook-1'/i.test(compatibilityStep)
  && /compatibility_state IN \('approved','canary_pending','rejected','unknown'\)/i.test(compatibilityStep));

const replacementWriteStep = readFileSync(join(BASELINE_DIR, '016_sequence_publish_replacement_write.sql'), 'utf8');
check('step 016 only permits machine inserts for replacement jobs on its own notebook',
  /FOR INSERT TO app_machine[\s\S]*target_instance_id = public\.machine_actor_instance\(\)[\s\S]*replaces_job_id IS NOT NULL/i.test(replacementWriteStep)
  && /sequence_publish_branches_machine_replacement_insert/i.test(replacementWriteStep));
check('step 016 grants no delete, truncate, or broad table insert capability',
  !/\b(?:DELETE|TRUNCATE)\b/i.test(stripComments('016_sequence_publish_replacement_write.sql', replacementWriteStep))
  && !/GRANT INSERT ON/i.test(replacementWriteStep));

const sequenceLinkStep = readFileSync(join(BASELINE_DIR, '013_sequence_campaign_links.sql'), 'utf8');
check('step 013 makes one campaign link to at most one master sequence',
  /UNIQUE\s*\(campaign_id\)/i.test(sequenceLinkStep));
check('step 013 keeps explicit link writes admin-gated',
  /campaign_sequence_links_admin_write[\s\S]*public\.is_app_admin\(\)/i.test(sequenceLinkStep));
check('step 013 gives active members read-only publishing lineage',
  /sequence_publish_jobs_member_read[\s\S]*FOR SELECT[\s\S]*public\.is_active_team_member\(\)/i.test(sequenceLinkStep));
check('step 013 grants no campaign or publishing DELETE capability',
  !/GRANT[\s\S]{0,120}\bDELETE\b/i.test(stripComments('013_sequence_campaign_links.sql', sequenceLinkStep)));

const runtimeStatusStep = readFileSync(join(BASELINE_DIR, '014_campaign_runtime_status.sql'), 'utf8');
check('step 014 constrains the six Linked Helper runtime values while allowing unknown',
  /runtime_status IS NULL OR runtime_status IN\s*\(\s*'draft',\s*'running',\s*'queued',\s*'sleeping',\s*'stopped',\s*'completed'/i.test(runtimeStatusStep));
check('step 014 keeps archive membership separate from runtime status',
  /ADD COLUMN is_archived boolean/i.test(runtimeStatusStep));
check('step 014 protects newer observations from out-of-order updates',
  /NEW\.status_observed_at < OLD\.status_observed_at/i.test(runtimeStatusStep));
check('step 014 adds no campaign control or DELETE capability',
  !/\b(START|STOP|PAUSE|RESUME|ARCHIVE|UNARCHIVE)\s+CAMPAIGN\b/i.test(stripComments('014_campaign_runtime_status.sql', runtimeStatusStep))
  && !/GRANT[\s\S]{0,120}\bDELETE\b/i.test(stripComments('014_campaign_runtime_status.sql', runtimeStatusStep)));

// Step 006 needs no control-plane prerequisite, and saying so is not noise: 004
// and 005 both do, so "declares none" is the distinguishing fact, and an index
// that silently acquired a role dependency would be a different step entirely.
check('step 006 declares no role-bootstrap prerequisite, because an index needs none',
  manifest.steps.find((s) => s.step === 6)
    ?.requires_role_bootstrap_extension === undefined);

// The runner applies every step inside BEGIN/COMMIT, and CREATE INDEX
// CONCURRENTLY cannot run in a transaction block — it would fail at apply time,
// and special-casing the runner to allow it would trade the ledger's
// commit-together guarantee for a lock. Asserted over every step, not just 006,
// so the next person reaching for it has to change this line first.
for (const step of manifest.steps) {
  const body = readFileSync(join(BASELINE_DIR, step.artifact), 'utf8');
  check(`step ${step.step} contains no CONCURRENTLY, which the one-transaction runner cannot apply`,
    !/\bCONCURRENTLY\b/i.test(stripComments(step.artifact, body)));
}

// Step 005 needs the same control-plane prerequisite as 004 and must say so.
// It writes the identity tables, so a database without the identity_store role
// has no such tables to write and the step could only fail at apply time.
check('step 005 declares the identity_store prerequisite it inherits from 004',
  manifest.steps.find((s) => s.step === 5)
    ?.requires_role_bootstrap_extension === '000_identity_store_role_bootstrap.sql');

// Role-bootstrap extensions: additive control-plane prerequisites, each pinned,
// each declaring the roles it affects and the step that needs them, and none of
// them a ledger step. Two shapes exist, and the distinction is asserted rather
// than trusted: the identity extension CREATES its role (identity_store is not
// in the seven-role contract), while the AI extension only ENABLES LOGIN on a
// role the seven-role bootstrap already created (app_system). An extension that
// claimed a contract role without declaring enables_login would be a stealthy
// re-creation of the pinned seven-role set, so the two lists are checked
// against each other.
//
// S21 adds the third: LOGIN on app_machine, the ingest principal step 009 opens
// a write surface for. That makes "exactly one enables login" false, and the
// assertion below moved rather than being deleted — what it was protecting is
// the CREATE/ENABLE distinction, not the number two. Exactly one extension may
// still create a role; every other one may only enable login on a role the
// seven-role contract already pins.
const extensions = manifest.role_bootstrap_extensions ?? [];
check('every role-bootstrap extension declares its roles and the step that needs them',
  extensions.length === 3
  && extensions.every((e) =>
    Array.isArray(e.required_roles) && e.required_roles.length > 0
    && e.is_ledger_step === false
    && Number.isInteger(e.required_by_step)
    && manifest.steps.some((s) => s.step === e.required_by_step)));
check('no extension role is also claimed by the seven-role bootstrap unless it only enables login',
  extensions.every((e) =>
    e.required_roles.every((r) =>
      manifest.role_bootstrap.required_roles.includes(r)
        ? e.enables_login === true
        : e.enables_login !== true)));
check('exactly one extension creates a role and every other only enables login',
  extensions.filter((e) => e.enables_login !== true).length === 1
  && extensions.filter((e) => e.enables_login === true).length === extensions.length - 1);
check('no extension role is claimed by two extensions',
  extensions.flatMap((e) => e.required_roles).length
    === new Set(extensions.flatMap((e) => e.required_roles)).size);
check('every step needing an extension names the artifact that provides it',
  manifest.steps
    .filter((s) => s.requires_role_bootstrap_extension)
    .every((s) => extensions.some((e) => e.artifact === s.requires_role_bootstrap_extension)));

const pinned = [
  manifest.role_bootstrap,
  manifest.ledger_bootstrap,
  manifest.restore_procedure.window_open,
  manifest.restore_procedure.window_close,
  ...extensions,
  ...manifest.steps,
];

for (const entry of pinned) {
  const path = join(BASELINE_DIR, entry.artifact);
  const actual = existsSync(path) ? sha256(path) : '<missing>';
  check(`pinned digest matches ${entry.artifact}`, actual === entry.sha256,
    `manifest ${entry.sha256}, disk ${actual}`);
}

process.stdout.write('\nImmutable baseline set\n');
for (const [artifact, expected] of Object.entries(IMMUTABLE_BASELINE)) {
  const actual = sha256(join(BASELINE_DIR, artifact));
  check(`${artifact} is unchanged since its own session`, actual === expected,
    `expected ${expected}, found ${actual}`);
  const declared = manifest.steps.find((s) => s.artifact === artifact);
  check(`${artifact} is pinned in the ledger at its published digest`,
    declared?.sha256 === expected);
}

// --- marker and secret sweep -------------------------------------------------

process.stdout.write('\nProvider and credential sweep\n');
for (const relative of S08_ARTIFACTS) {
  const path = join(REPO_DIR, relative);
  if (!existsSync(path)) {
    check(`${relative} exists`, false);
    continue;
  }
  const raw = readFileSync(path, 'utf8');
  const code = stripComments(relative, raw);

  if (MARKER_SWEEP_EXEMPT[relative]) {
    process.stdout.write(`  ok   ${relative} is exempt from the marker sweep (${MARKER_SWEEP_EXEMPT[relative]})\n`);
    checks += 1;
  } else {
    const providerHits = PROVIDER_MARKERS
      .filter((pattern) => pattern.test(code))
      .map((pattern) => pattern.source);
    check(`${relative} has no provider marker in executable content`,
      providerHits.length === 0, providerHits.join(', '));
  }

  const secretHits = SECRET_MARKERS
    .filter((pattern) => pattern.test(raw))
    .map((pattern) => pattern.source);
  check(`${relative} has no secret, credential or connection string`,
    secretHits.length === 0, secretHits.join(', '));

  const resourceHits = RESOURCE_ID_MARKERS
    .filter((pattern) => pattern.test(raw))
    .map((pattern) => pattern.source);
  check(`${relative} has no provider resource identifier`,
    resourceHits.length === 0, resourceHits.join(', '));
}

// --- the live smoke must not borrow a cleanroom's stage-scoped assertions ----
//
// Each portable_*_catalog_assertions.sql belongs to the cleanroom harness that
// applies its own step and asserts EXACT counts for the state right after it:
// the business one requires tables=25 and rls_tables=0, true only after step 001.
// The control plane's live smoke runs against a tenant at baseline 053 plus
// migration 054, where all of them fail by construction, and they additionally
// require provider_roles=0 and provider_schemas=0, which a managed provider's own
// principals break. Importing one into the Worker is therefore a step-11 failure
// waiting to happen, in the same family as the wrong-stage step-3 probe.
process.stdout.write('\nLive smoke staging\n');
{
  const relative = 'ops/src/worker/pinned-postgres.ts';
  const source = readFileSync(join(REPO_DIR, relative), 'utf8');
  // Only the import statements count. The module explains in prose why it no
  // longer uses these artifacts, and naming them there must stay allowed.
  const imported = source
    .split('\n')
    .filter((line) => /^\s*import\s/.test(line))
    .join('\n');
  const stageScoped = [
    'portable_business_catalog_assertions.sql',
    'portable_identity_roles_rls_catalog_assertions.sql',
    'portable_identity_write_path_catalog_assertions.sql',
    'portable_functions_triggers_ai_guard_catalog_assertions.sql',
  ].filter((artifact) => imported.includes(artifact));
  check(`${relative} imports no stage-scoped cleanroom assertion`,
    stageScoped.length === 0, stageScoped.join(', '));
  check(`${relative} runs the live tenant boundary smoke`,
    imported.includes('portable_live_rls_role_boundaries.sql'));
}

process.stdout.write('\nHarness hygiene\n');
for (const relative of EXECUTABLE_SCRIPTS) {
  const path = join(REPO_DIR, relative);
  const mode = statSync(path).mode;
  check(`${relative} is executable`, (mode & 0o111) !== 0);
  check(`${relative} refuses an implicit image pull`,
    readFileSync(path, 'utf8').includes('refusing an implicit network pull'));
  check(`${relative} removes its containers`,
    readFileSync(path, 'utf8').includes('trap cleanup EXIT'));
}

// --- immutability ------------------------------------------------------------

process.stdout.write('\nImmutability\n');
let changed = null;
try {
  const base = execFileSync('git', ['merge-base', 'HEAD', 'main'], { cwd: REPO_DIR, encoding: 'utf8' }).trim();
  changed = execFileSync('git', ['diff', '--name-only', base], { cwd: REPO_DIR, encoding: 'utf8' })
    .split('\n').filter(Boolean);
} catch {
  process.stdout.write('  skip Git is unavailable; scope check not run\n');
}

if (changed) {
  const violations = changed.filter((file) =>
    PROTECTED_PATHS.some((protectedPath) =>
      protectedPath.endsWith('/') ? file.startsWith(protectedPath) : file === protectedPath));
  check('no historical migration or immutable baseline file changed',
    violations.length === 0, violations.join(', '));
}

process.stdout.write(`\nStatic assertions: ${checks - failures} passed, ${failures} failed\n`);
process.exit(failures === 0 ? 0 : 1);
