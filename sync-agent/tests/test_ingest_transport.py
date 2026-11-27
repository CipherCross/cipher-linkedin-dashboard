#!/usr/bin/env python3
"""Tests for the agent's transport: the machine ingest gateway.

Run with the agent's own virtualenv, from anywhere:

    sync-agent/.venv/bin/python3 sync-agent/tests/test_ingest_transport.py

`agent.py` imports `requests` and `yaml` at module scope, so the host python
will not do. There is no pytest in that virtualenv and none is added: stdlib
`unittest` is enough, and a notebook's environment is not a place to grow
dependencies.

Three things are checked here that a single-language test could not:

  * The endpoint's caps, key pattern and **field names** are read out of
    `frontend/api/_lib/agent/ingest.ts` and compared against what the agent
    produces. The two halves of this contract are written in different
    languages and deployed independently, so the only thing that keeps them
    honest is a test that reads both.
  * Parity is checked by MUTATION as well as by agreement. A checker that
    reports "ok" on a faithful payload proves nothing until it also reports a
    problem on a payload with a row removed and on one with a value changed.
  * `sync` is checked by what it DOES — requests issued, the process exit —
    not by what it returns.
"""

import argparse
import base64
import contextlib
import copy
import datetime as dt
import hashlib
import io
import json
import os
import py_compile
import re
import sqlite3
import tempfile
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
AGENT_DIR = os.path.dirname(HERE)
REPO_DIR = os.path.dirname(AGENT_DIR)
INGEST_TS = os.path.join(REPO_DIR, "frontend", "api", "_lib", "agent", "ingest.ts")
CREDENTIALS_TS = os.path.join(REPO_DIR, "frontend", "api", "_lib", "agent",
                              "credentials.ts")
PIPELINE_TS = os.path.join(REPO_DIR, "frontend", "api", "pipeline.ts")

sys.path.insert(0, AGENT_DIR)
import agent  # noqa: E402


# The dashboard inbox reports through `cmd_sync` and the two-minute task too. It
# has its own suite (`test_inbox.py`); here it is switched off for the whole
# module, so a test that counts requests or reads their bodies sees only the
# transport it is about, and no test reaches the network through the inbox.
_INBOX_PATCHES = []


def setUpModule():
    for name, replacement in (("run_inbox_cycle", lambda *a, **k: False),
                              ("inbox_flags_for_publish_task", lambda cfg: cfg),
                              ("print_inbox_dry_run", lambda cfg: None)):
        patcher = mock.patch.object(agent, name, replacement)
        patcher.start()
        _INBOX_PATCHES.append(patcher)


def tearDownModule():
    while _INBOX_PATCHES:
        _INBOX_PATCHES.pop().stop()


# --------------------------------------------------------------- helpers

def read_ts(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def ts_number(source, name):
    """Pull `const NAME = 1_234` out of a TypeScript file."""
    m = re.search(rf"\b{name}\s*=\s*([0-9_]+)", source)
    if not m:
        raise AssertionError(f"{name} not found in the TypeScript source")
    return int(m.group(1).replace("_", ""))


def ts_interface_fields(source, name):
    """Pull the `readonly <field>:` names out of `export interface NAME { … }`."""
    m = re.search(rf"export interface {name} \{{(.*?)\n\}}", source, re.S)
    if not m:
        raise AssertionError(f"interface {name} not found")
    return set(re.findall(r"readonly (\w+)", m.group(1)))


def a_token():
    """A REAL token, minted the way the endpoint mints one.

    S21 lost an hour to a token-format test written against a hand-typed
    literal: the separator was `_`, base64url's alphabet contains `_`, and the
    literal happened not to. A generated secret catches that class in one run."""
    secret = base64.urlsafe_b64encode(os.urandom(32)).decode("ascii").rstrip("=")
    return f"lha.3f1a6c52-9b0e-4d7a-8c31-2e5f7a9d0b64.{secret}"


def extraction(leads=3, messages=2, steps=2, campaigns=1, body="hello",
               contacts=0):
    """A synthetic extraction in the exact row shapes `extract_local` returns."""
    now = "2026-08-07T00:00:00+00:00"
    cs = [{"id": f"nb:{i}", "instance_id": "nb", "lh_campaign_id": str(i),
           "name": f"Campaign {i}", "status": "unknown",
           "runtime_status": "running", "is_archived": False,
           "status_observed_at": now, "status_source": "fixture-v1",
           "status_raw": '{"runtime":"run"}', "updated_at": now}
          for i in range(campaigns)]
    ls = []
    for i in range(leads):
        ls.append({
            "instance_id": "nb", "campaign_id": f"nb:{i % max(campaigns, 1)}",
            "profile_url": f"https://www.linkedin.com/in/person-{i}",
            "full_name": f"Person {i}", "headline": "Head", "company": "Co",
            "status": "invited",
            "invited_at": "2026-07-01T10:00:00+00:00",
            "connected_at": "2026-07-02T10:00:00+00:00" if i % 2 else None,
            "first_message_at": None,
            "replied_at": "2026-07-05T10:00:00+00:00" if i % 3 == 0 else None,
            "last_action_at": now, "added_at": "2026-06-30T10:00:00+00:00",
            "updated_at": now,
        })
    ms = []
    for i in range(messages):
        ms.append({
            "instance_id": "nb", "campaign_id": "nb:0",
            "profile_url": f"https://www.linkedin.com/in/person-{i}",
            "direction": "in" if i % 2 else "out", "body": f"{body} {i}",
            "sent_at": f"2026-07-0{(i % 8) + 1}T11:00:00+00:00",
            "content_hash": agent.content_hash(f"{body} {i}"),
        })
    ss = [{"campaign_id": "nb:0", "step_index": i, "step_label": f"Step {i}",
           "step_type": "InvitePerson", "template_body": "Hi {name}",
           "sent_count": 10 + i, "replied_count": i, "current_count": 2,
           "updated_at": now} for i in range(steps)]
    demo = {
        "edu_map": {ls[0]["profile_url"]: 2010} if ls else {},
        "job_map": {ls[0]["profile_url"]: 2014} if ls else {},
        # Chat-store names for the first `contacts` threads.
        "contacts": [{"instance_id": "nb", "profile_url": m["profile_url"],
                      "full_name": f"Partner {i}", "headline": "Head of Sales"}
                     for i, m in enumerate(ms[:contacts])],
    }
    return cs, ls, ms, ss, demo


def planned(cfg=None, **kwargs):
    """Build + chunk + verify one extraction, the way `cmd_sync` does."""
    cfg = dict({"instance_id": "nb", "instance_label": "Notebook"}, **(cfg or {}))
    cs, ls, ms, ss, demo = extraction(**kwargs)
    sent_messages = agent.dedupe_messages(ms)
    sent_events = agent.dedupe_events(agent.derive_events("nb", ls))
    payload = agent.build_ingest_payload(cfg, cs, ls, sent_messages, sent_events,
                                         ss, demo, "ok", "")
    chunks, problems = agent.plan_ingest(cfg, payload, cs, ls, sent_messages,
                                         sent_events, ss, demo, day="20260807")
    return cfg, payload, chunks, problems, (cs, ls, sent_messages, sent_events,
                                            ss, demo)


class Answer:
    """A stand-in for a `requests` response."""

    def __init__(self, status=200, body=None):
        self.status_code = status
        self._body = body if body is not None else {
            "ok": True, "replayed": False, "batch_id": None,
            "rows_written": 1, "row_counts": {},
        }

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests
            raise requests.exceptions.HTTPError(
                f"{self.status_code}", response=self)


# --------------------------------------------------------------- the tests

class CompileTest(unittest.TestCase):
    def test_agent_compiles(self):
        """The grading criterion, and the one failure that bricks a notebook:
        `sync` self-updates before it runs, and a build that does not parse is
        rejected by the updater — but only if somebody checked before deploy."""
        py_compile.compile(os.path.join(AGENT_DIR, "agent.py"), doraise=True)


class CampaignRuntimeStatusTest(unittest.TestCase):
    PROFILE = {
        "fixture-runtime-v1": {
            "lh_version": "fixture-build",
            "schema_fingerprint_sha256": "0" * 64,
            "table": "campaign_runtime",
            "id_column": "campaign_id",
            "runtime_column": "runtime_value",
            "archive_column": "archive_value",
            "runtime_map": {
                "D": "draft", "R": "running", "Q": "queued",
                "S": "sleeping", "X": "stopped", "C": "completed",
            },
            "archive_map": {"0": False, "1": True},
            "source": "fixture-runtime-v1",
        },
    }

    def database(self, rows):
        con = __import__("sqlite3").connect(":memory:")
        self.addCleanup(con.close)
        con.row_factory = __import__("sqlite3").Row
        con.execute(
            "CREATE TABLE campaign_runtime "
            "(campaign_id integer, runtime_value text, archive_value integer)"
        )
        con.executemany("INSERT INTO campaign_runtime VALUES (?, ?, ?)", rows)
        self.PROFILE["fixture-runtime-v1"]["schema_fingerprint_sha256"] = \
            agent._sqlite_schema_fingerprint(con)
        return con

    def test_unverified_build_is_unknown_and_partial(self):
        warnings = []
        rows, error = agent.extract_campaign_runtime_statuses(
            self.database([(1, "R", 0)]),
            {"lh2_status": {"lh_version": "real", "compatibility_profile": "guessed"}},
            "2026-09-01T12:00:00+00:00", warnings,
            profiles=self.PROFILE,
        )
        self.assertEqual(rows, {})
        self.assertEqual(error, "STATUS_PROFILE_UNVERIFIED")
        self.assertTrue(any("campaign_runtime_status" in warning for warning in warnings))

    def test_verified_profile_maps_all_six_states_and_archive_separately(self):
        con = self.database([
            (1, "D", 0), (2, "R", 0), (3, "Q", 0),
            (4, "S", 0), (5, "X", 0), (6, "C", 1),
        ])
        rows, error = agent.extract_campaign_runtime_statuses(
            con,
            {"lh2_status": {
                "lh_version": "fixture-build",
                "compatibility_profile": "fixture-runtime-v1",
            }},
            "2026-09-01T12:00:00+00:00", [], profiles=self.PROFILE,
        )
        self.assertIsNone(error)
        self.assertEqual(
            [rows[str(i)]["runtime_status"] for i in range(1, 7)],
            list(agent.LH2_RUNTIME_STATUSES),
        )
        self.assertFalse(rows["1"]["is_archived"])
        self.assertTrue(rows["6"]["is_archived"])

    def test_unknown_or_contradictory_values_fail_closed(self):
        warnings = []
        con = self.database([
            (1, "new-state", 0),
            (2, "R", 0), (2, "X", 0), (2, "R", 0),
        ])
        rows, error = agent.extract_campaign_runtime_statuses(
            con,
            {"lh2_status": {
                "lh_version": "fixture-build",
                "compatibility_profile": "fixture-runtime-v1",
            }},
            "2026-09-01T12:00:00+00:00", warnings, profiles=self.PROFILE,
        )
        self.assertEqual(error, "STATUS_VALUE_UNRECOGNIZED_OR_CONTRADICTORY")
        self.assertIsNone(rows["1"]["runtime_status"])
        self.assertFalse(rows["1"]["is_archived"])
        self.assertIsNone(rows["2"]["runtime_status"])
        self.assertFalse(rows["2"]["is_archived"])
        self.assertTrue(warnings)

    def test_runtime_and_archive_fail_closed_independently(self):
        rows, error = agent.extract_campaign_runtime_statuses(
            self.database([(1, "R", 9), (2, "new-state", 1)]),
            {"lh2_status": {
                "lh_version": "fixture-build",
                "compatibility_profile": "fixture-runtime-v1",
            }},
            "2026-09-01T12:00:00+00:00", [], profiles=self.PROFILE,
        )
        self.assertEqual(error, "STATUS_VALUE_UNRECOGNIZED_OR_CONTRADICTORY")
        self.assertEqual(rows["1"]["runtime_status"], "running")
        self.assertIsNone(rows["1"]["is_archived"])
        self.assertIsNone(rows["2"]["runtime_status"])
        self.assertTrue(rows["2"]["is_archived"])

    def test_schema_fingerprint_drift_disables_the_whole_profile(self):
        con = self.database([(1, "R", 0)])
        con.execute("ALTER TABLE campaign_runtime ADD COLUMN changed_in_new_build text")
        rows, error = agent.extract_campaign_runtime_statuses(
            con,
            {"lh2_status": {
                "lh_version": "fixture-build",
                "compatibility_profile": "fixture-runtime-v1",
            }},
            "2026-09-01T12:00:00+00:00", [], profiles=self.PROFILE,
        )
        self.assertEqual(rows, {})
        self.assertEqual(error, "STATUS_PROFILE_SCHEMA_FINGERPRINT_MISMATCH")


class CampaignRuntimeStatusV2Test(unittest.TestCase):
    """Tests for derivation-based (v2) profiles — partial vocabulary is correct."""

    PROFILE = {
        "fixture-derivation-v1": {
            "lh_version": "fixture-build",
            "schema_fingerprint_sha256": "0" * 64,
            "derivation_sql": """
                SELECT
                  c.id          AS campaign_id,
                  CASE
                    WHEN c.is_paused = 1
                     AND COALESCE(h.hc, 0) = 0 THEN 'draft'
                    WHEN c.is_paused = 1        THEN 'stopped'
                    ELSE NULL
                  END           AS runtime_status,
                  c.is_archived AS is_archived_int
                FROM campaigns c
                LEFT JOIN (
                  SELECT campaign_id, COUNT(*) AS hc
                  FROM person_in_campaigns_history
                  GROUP BY campaign_id
                ) h ON h.campaign_id = c.id
            """,
            "derivable_statuses": ("draft", "stopped"),
            "archive_map": {0: False, 1: True},
            "source": "fixture-derivation-v1",
        },
    }

    def database(self, campaigns, history_campaign_ids=None, allow_dupes=False):
        con = __import__("sqlite3").connect(":memory:")
        self.addCleanup(con.close)
        con.row_factory = __import__("sqlite3").Row
        pk = "" if allow_dupes else " PRIMARY KEY"
        con.execute(
            f"CREATE TABLE campaigns "
            f"(id integer{pk}, is_paused integer, is_archived integer)"
        )
        con.execute(
            "CREATE TABLE person_in_campaigns_history "
            "(campaign_id integer, person_id integer)"
        )
        con.executemany(
            "INSERT INTO campaigns VALUES (?, ?, ?)", campaigns,
        )
        for cid in (history_campaign_ids or []):
            con.execute(
                "INSERT INTO person_in_campaigns_history VALUES (?, 1)", (cid,),
            )
        self.PROFILE["fixture-derivation-v1"]["schema_fingerprint_sha256"] = \
            agent._sqlite_schema_fingerprint(con)
        return con

    def test_partial_profile_derives_draft_and_stopped(self):
        con = self.database(
            [(1, 1, 0), (2, 1, 1), (3, 0, 0)],
            history_campaign_ids=[2],
        )
        rows, error = agent.extract_campaign_runtime_statuses(
            con,
            {"lh2_status": {
                "lh_version": "fixture-build",
                "compatibility_profile": "fixture-derivation-v1",
            }},
            "2026-09-01T12:00:00+00:00", [], profiles=self.PROFILE,
        )
        self.assertIsNone(error)
        self.assertEqual(rows["1"]["runtime_status"], "draft")
        self.assertFalse(rows["1"]["is_archived"])
        self.assertEqual(rows["2"]["runtime_status"], "stopped")
        self.assertTrue(rows["2"]["is_archived"])
        self.assertIsNone(rows["3"]["runtime_status"])
        self.assertFalse(rows["3"]["is_archived"])

    def test_active_campaigns_get_null_runtime_not_unknown_source(self):
        con = self.database([(1, 0, 0)], history_campaign_ids=[])
        rows, error = agent.extract_campaign_runtime_statuses(
            con,
            {"lh2_status": {
                "lh_version": "fixture-build",
                "compatibility_profile": "fixture-derivation-v1",
            }},
            "2026-09-01T12:00:00+00:00", [], profiles=self.PROFILE,
        )
        self.assertIsNone(error)
        self.assertIsNone(rows["1"]["runtime_status"])
        self.assertFalse(rows["1"]["is_archived"])
        self.assertEqual(rows["1"]["status_source"], "fixture-derivation-v1")

    def test_archive_contradiction_fails_closed(self):
        con = self.database(
            [(1, 0, 0), (1, 0, 1)], allow_dupes=True,
        )
        warnings = []
        rows, error = agent.extract_campaign_runtime_statuses(
            con,
            {"lh2_status": {
                "lh_version": "fixture-build",
                "compatibility_profile": "fixture-derivation-v1",
            }},
            "2026-09-01T12:00:00+00:00", warnings, profiles=self.PROFILE,
        )
        self.assertEqual(error, "STATUS_VALUE_UNRECOGNIZED_OR_CONTRADICTORY")
        self.assertIsNone(rows["1"]["is_archived"])

    def test_schema_fingerprint_drift_blocks_v2(self):
        con = self.database([(1, 0, 0)])
        con.execute("CREATE TABLE new_table (x integer)")
        rows, error = agent.extract_campaign_runtime_statuses(
            con,
            {"lh2_status": {
                "lh_version": "fixture-build",
                "compatibility_profile": "fixture-derivation-v1",
            }},
            "2026-09-01T12:00:00+00:00", [], profiles=self.PROFILE,
        )
        self.assertEqual(rows, {})
        self.assertEqual(error, "STATUS_PROFILE_SCHEMA_FINGERPRINT_MISMATCH")

    def test_derivable_statuses_must_be_valid(self):
        bad_profile = {
            "bad": {
                **self.PROFILE["fixture-derivation-v1"],
                "derivable_statuses": ("draft", "invalid_state"),
            },
        }
        con = self.database([(1, 0, 0)])
        bad_profile["bad"]["schema_fingerprint_sha256"] = \
            agent._sqlite_schema_fingerprint(con)
        _, error = agent._status_profile(
            {"lh2_status": {
                "lh_version": "fixture-build",
                "compatibility_profile": "bad",
            }},
            profiles=bad_profile,
        )
        self.assertEqual(error, "STATUS_PROFILE_INCOMPLETE_VOCABULARY")


class ReleaseScriptTest(unittest.TestCase):
    def test_the_release_script_parses_under_the_system_shell(self):
        """`deploy.sh` is the last gate before the whole fleet self-updates, and
        nothing checked that it PARSES.

        It shipped with an apostrophe inside a `${VAR:?message}` expansion, which
        bash 3.2 — the bash macOS ships, and the one `/usr/bin/env bash` finds
        here — reads as an opening quote. `bash -n` rejected the entire file. The
        script had never been run, so the defect was invisible until the first
        real release attempt, which ran the tests, passed them, and then died
        before publishing anything.

        Checked with `-n` rather than by running it: this must prove the file
        parses without executing a publish."""
        import shutil
        import subprocess
        bash = shutil.which("bash")
        if not bash:
            self.skipTest("no bash on this machine")
        script = os.path.join(AGENT_DIR, "deploy.sh")
        result = subprocess.run([bash, "-n", script],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0,
                         f"deploy.sh does not parse:\n{result.stderr}")


class ContractPinTest(unittest.TestCase):
    """The agent's constants against the endpoint's own, read from source."""

    def setUp(self):
        self.ingest = read_ts(INGEST_TS)
        self.credentials = read_ts(CREDENTIALS_TS)

    def test_caps_match_the_endpoint(self):
        self.assertEqual(agent.INGEST_MAX_BYTES,
                         ts_number(self.ingest, "MAX_INGEST_BYTES"))
        self.assertEqual(agent.INGEST_MAX_ROWS_PER_COLLECTION,
                         ts_number(self.ingest, "MAX_ROWS_PER_COLLECTION"))
        self.assertEqual(agent.INGEST_MAX_TOTAL_ROWS,
                         ts_number(self.ingest, "MAX_TOTAL_ROWS"))

    def test_chunk_limits_stay_under_the_caps(self):
        self.assertLess(agent.INGEST_CHUNK_ROWS,
                        agent.INGEST_MAX_ROWS_PER_COLLECTION)
        self.assertLess(agent.INGEST_CHUNK_BYTES, agent.INGEST_MAX_BYTES)

    def test_idempotency_key_pattern_matches_the_endpoint(self):
        m = re.search(r"IDEMPOTENCY_KEY_PATTERN = /(.+?)/\n", self.ingest)
        self.assertIsNotNone(m, "the endpoint's key pattern was not found")
        self.assertEqual(agent.INGEST_KEY_RE.pattern, m.group(1))

    def test_token_shape_matches_the_endpoint(self):
        self.assertIn("AGENT_TOKEN_PREFIX = 'lha'", self.credentials)
        self.assertIn("SECRET_PATTERN = /^[A-Za-z0-9_-]{43}$/", self.credentials)

    def test_payload_carries_exactly_the_contract_fields(self):
        _, payload, _, _, _ = planned(contacts=1)
        for collection, interface in (("campaigns", "CampaignRow"),
                                      ("campaign_steps", "CampaignStepRow"),
                                      ("leads", "LeadRow"),
                                      ("messages", "MessageRow"),
                                      ("contacts", "ContactRow")):
            expected = ts_interface_fields(self.ingest, interface)
            self.assertEqual(set(payload[collection][0]), expected,
                             f"{collection} does not match {interface}")
        # `events` is the one collection the agent sends short: `raw` exists on
        # the contract and `derive_events` has nothing to put in it, so the
        # endpoint's `row.raw ?? null` supplies the NULL.
        self.assertEqual(set(payload["events"][0]) | {"raw"},
                         ts_interface_fields(self.ingest, "EventRow"))

    def test_no_internal_columns_leak_into_the_payload(self):
        """`updated_at` and the per-row `instance_id` are PostgREST's needs, not
        the gateway's. A field the endpoint ignores must not be in the payload:
        the idempotency key is a digest of it, so an ignored field changing
        would mint a new key for data nobody stored differently."""
        _, payload, _, _, _ = planned(contacts=1)
        for collection in ("campaigns", "campaign_steps", "leads", "messages",
                           "events", "contacts"):
            for row in payload[collection]:
                self.assertNotIn("updated_at", row)
                self.assertNotIn("instance_id", row)


class PublishProbeTest(unittest.TestCase):
    @staticmethod
    def publishing_schema(path, extra=""):
        con = sqlite3.connect(path)
        con.executescript("""
            CREATE TABLE campaigns (id INTEGER PRIMARY KEY, name TEXT, li_account_id INTEGER, is_paused INTEGER, is_valid INTEGER);
            CREATE TABLE campaign_versions (id INTEGER PRIMARY KEY, campaign_id INTEGER, exclude_list_id INTEGER);
            CREATE TABLE campaign_version_actions (id INTEGER PRIMARY KEY, version_id INTEGER, action_id INTEGER);
            CREATE TABLE actions (id INTEGER PRIMARY KEY, campaign_id INTEGER);
            CREATE TABLE action_versions (id INTEGER PRIMARY KEY, action_id INTEGER, config_id INTEGER, exclude_list_id INTEGER);
            CREATE TABLE action_configs (id INTEGER PRIMARY KEY, actionType TEXT, actionSettings TEXT, coolDown INTEGER, maxActionResultsPerIteration INTEGER);
            CREATE TABLE action_target_people (action_id INTEGER, person_id INTEGER);
            CREATE TABLE collection_people_versions (id INTEGER PRIMARY KEY, collection_id INTEGER);
            CREATE TABLE collection_people (collection_id INTEGER);
        """ + extra)
        con.close()

    def test_publish_schema_fingerprint_ignores_unrelated_schema(self):
        with tempfile.TemporaryDirectory() as directory:
            first = os.path.join(directory, "first.db")
            second = os.path.join(directory, "second.db")
            self.publishing_schema(first)
            self.publishing_schema(second, "CREATE TABLE analytics_cache (value TEXT);")
            evidence_a, digest_a = agent.publishing_schema_evidence(first)
            evidence_b, digest_b = agent.publishing_schema_evidence(second)
        self.assertEqual(digest_a, digest_b)
        self.assertEqual(evidence_a, evidence_b)
        self.assertEqual(evidence_a["missing"], [])

    def test_publish_schema_fingerprint_fails_closed_on_required_drift(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "drift.db")
            self.publishing_schema(path)
            con = sqlite3.connect(path)
            con.execute("ALTER TABLE campaigns RENAME COLUMN is_valid TO legacy_valid")
            con.close()
            evidence, digest = agent.publishing_schema_evidence(path)
            # Evidence itself stays deterministic, but it cannot become a
            # usable overall contract while required facts are absent.
            runtime = {"capability_snapshot": {"create_campaign": True}}
            profile = {"_lh2_db_path": path}
            _, contract, error = agent.publish_contract_evidence(profile, runtime)
        self.assertIn("campaigns.is_valid", evidence["missing"])
        self.assertIsNone(contract)
        self.assertEqual(error, "PUBLISH_SCHEMA_CONTRACT_INCOMPLETE")

    def test_normalizes_gateway_snapshot_for_the_local_publisher(self):
        snapshot = {
            "accountId": "524650", "accountName": "Mykyta Shevchenko",
            "senderName": "Mykyta Shevchenko", "workspaceId": "601896",
            "lhVersion": "2.130.29", "compatibilityProfile": "lh2-2.130.29",
        }
        normalized = agent.normalize_publish_account_snapshot(
            snapshot, "lh2-sequence-v1",
        )
        self.assertIsNotNone(normalized)
        self.assertEqual(normalized["account_id"], "524650")
        self.assertEqual(normalized["account_name"], "Mykyta Shevchenko")
        self.assertEqual(normalized["workspace_id"], "601896")
        self.assertEqual(normalized["compiler_version"], "lh2-sequence-v1")

    def test_rejects_conflicting_snapshot_aliases(self):
        self.assertIsNone(agent.normalize_publish_account_snapshot({
            "accountId": "524650", "account_id": "524178",
            "accountName": "Mykyta Shevchenko", "senderName": "Mykyta",
            "workspaceId": "601896", "lhVersion": "2.130.29",
            "compatibilityProfile": "lh2-2.130.29",
        }))

    def test_missing_profile_fails_closed_without_sensitive_facts(self):
        result = agent.probe_linked_helper({"instance_id": "uitop-1"})
        self.assertFalse(result["compatible"])
        self.assertEqual(result["error_code"], "COMPATIBILITY_PROFILE_MISSING")
        self.assertNotIn("account_snapshot", result)

    def test_non_loopback_profile_is_refused(self):
        result = agent.probe_linked_helper({
            "instance_id": "uitop-1",
            "lh2_publish": {
                "cdp_host": "0.0.0.0", "cdp_port": 9222,
                "lh_version": "x", "account_id": "a", "li_account_id": "1", "account_name": "A",
                "sender_name": "A", "workspace_id": "w", "compatibility_profile": "p",
            },
        })
        self.assertFalse(result["compatible"])
        self.assertEqual(result["error_code"], "CDP_LOOPBACK_REQUIRED")

    def test_unverified_profile_never_enables_adapter(self):
        profile = {
            "cdp_port": 9222, "cdp_host": "127.0.0.1",
            "create_campaign": True, "pause_campaign": True,
            "canonical_readback": True, "zero_target_readback": True,
        }
        ok, code = agent.LinkedHelperPublisher(profile).preflight()
        self.assertFalse(ok)
        self.assertEqual(code, "CDP_ADAPTER_NOT_ENABLED")

    def test_runtime_probe_replaces_declared_capabilities(self):
        profile = {
            "cdp_port": 50454, "cdp_host": "127.0.0.1",
            "cdp_target_url_contains": "li.protechts.net",
            "compatible": True, "create_campaign": False,
            "pause_campaign": False, "canonical_readback": False,
            "zero_target_readback": False,
            "lh_version": "2.130.28", "account_id": "524650", "li_account_id": "1",
            "account_name": "Mykyta Shevchenko", "sender_name": "Mykyta",
            "workspace_id": "601896", "compatibility_profile": "lh2-2.130.28",
        }
        runtime = {
            "browser": "Chrome/142.0.7444.265", "protocol": "1.3",
            "target_host": "li.protechts.net", "target_title": "Linked Helper",
            "location_host": "li.protechts.net", "websocket_path": "/devtools/page/x",
            "capability_snapshot": {
                "create_campaign": True, "pause_campaign": True,
                "validate_campaign": True,
                "canonical_readback": True, "zero_target_readback": True,
                "direct_sql_repair": False,
            },
            "compatible": True, "error_code": None,
        }
        with mock.patch.object(agent, "probe_linked_helper_runtime", return_value=runtime):
            result = agent.probe_linked_helper({"instance_id": "uitop-1", "lh2_publish": profile})
        self.assertFalse(result["compatible"])
        self.assertEqual(result["error_code"], "CDP_ADAPTER_NOT_ENABLED")
        self.assertTrue(result["capability_snapshot"]["create_campaign"])
        self.assertNotIn("websocket_url", result["runtime_snapshot"])

    def test_cdp_discovery_refuses_http_and_antibot_pages(self):
        profile = {"cdp_host": "127.0.0.1", "cdp_port": 50454,
                   "cdp_target_url_contains": "li.protechts.net"}
        targets = [
            {"type": "page", "url": "https://www.linkedin.com/feed",
             "webSocketDebuggerUrl": "ws://127.0.0.1:50454/devtools/page/linkedin"},
            {"type": "page", "url": "https://li.protechts.net/challenge",
             "webSocketDebuggerUrl": "ws://127.0.0.1:50454/devtools/page/antibot"},
        ]
        endpoint = {"port": 50454, "pid": 4242, "executable_path": "", "source": "configured"}
        with mock.patch.object(agent, "resolve_cdp_endpoint", return_value=endpoint), \
             mock.patch.object(agent, "_cdp_http", side_effect=[{}, targets]):
            with self.assertRaises(agent.CdpError) as context:
                agent.discover_cdp_target(profile)
        self.assertEqual(str(context.exception), "CDP_TARGET_NOT_FOUND")

    def test_cdp_discovery_returns_the_resolved_port_on_the_success_path(self):
        # The rejection test above returns before the summary is built, so it
        # never executed the only path a notebook takes. That gap let a name
        # collision on `endpoint` ship: every real discovery raised TypeError.
        profile = {"cdp_host": "127.0.0.1", "cdp_port": 61121,
                   "cdp_target_url_contains": "li.protechts.net"}
        targets = [
            {"type": "page", "url": "https://www.linkedin.com/feed",
             "webSocketDebuggerUrl": "ws://127.0.0.1:51358/devtools/page/linkedin"},
            {"type": "page", "url": "file:///C:/li.protechts.net/index.html",
             "title": "Linked Helper",
             "webSocketDebuggerUrl": "ws://127.0.0.1:51358/devtools/page/lh2"},
        ]
        endpoint = {"port": 51358, "pid": 1688, "source": "scanned",
                    "executable_path": r"C:\Users\DELL\AppData\Local\linked-helper\Instances\2.130.30\linked-helper.exe"}
        with mock.patch.object(agent, "resolve_cdp_endpoint", return_value=endpoint), \
             mock.patch.object(agent, "_cdp_http", side_effect=[{"Browser": "Chrome/142.0.7444.265",
                                                                "Protocol-Version": "1.3"}, targets]):
            result = agent.discover_cdp_target(profile, measure=True)
        # The rotated port wins over the stale configured hint.
        self.assertEqual(result["cdp_port"], 51358)
        self.assertEqual(result["cdp_port_source"], "scanned")
        self.assertEqual(result["lh_version_measured"], "2.130.30")
        self.assertEqual(result["websocket_path"], "/devtools/page/lh2")
        self.assertEqual(result["_websocket_url"], "ws://127.0.0.1:51358/devtools/page/lh2")
        self.assertEqual(result["browser"], "Chrome/142.0.7444.265")

    def test_cdp_discovery_refuses_a_non_loopback_websocket(self):
        profile = {"cdp_host": "127.0.0.1", "cdp_port": 51358,
                   "cdp_target_url_contains": "li.protechts.net"}
        targets = [{"type": "page", "url": "file:///C:/li.protechts.net/index.html",
                    "webSocketDebuggerUrl": "ws://10.0.0.4:51358/devtools/page/lh2"}]
        endpoint = {"port": 51358, "pid": 1688, "source": "configured", "executable_path": ""}
        with mock.patch.object(agent, "resolve_cdp_endpoint", return_value=endpoint), \
             mock.patch.object(agent, "_cdp_http", side_effect=[{}, targets]):
            with self.assertRaises(agent.CdpError) as context:
                agent.discover_cdp_target(profile)
        self.assertEqual(str(context.exception), "CDP_WEBSOCKET_NOT_LOOPBACK")

    NETSTAT = """
Active Connections

  Proto  Local Address          Foreign Address        State           PID
  TCP    0.0.0.0:135            0.0.0.0:0              LISTENING       1084
  TCP    127.0.0.1:51358        0.0.0.0:0              LISTENING       12345
  TCP    127.0.0.1:61121        0.0.0.0:0              LISTENING       999
  TCP    127.0.0.1:7890         0.0.0.0:0              LISTENING       4321
  TCP    127.0.0.1:51358        127.0.0.1:52001        ESTABLISHED     12345
  TCP    [::1]:51358            [::]:0                 LISTENING       12345
"""

    TASKLIST = (
        '"svchost.exe","1084","Services","0","12,345 K"\n'
        '"linked-helper.exe","12345","Console","1","456,789 K"\n'
        '"chrome.exe","4321","Console","1","98,765 K"\n'
    )

    LSOF = """COMMAND      PID             USER   FD   TYPE             DEVICE SIZE/OFF NODE NAME
linked-he  12345 mykytashevchenko   30u  IPv4 0x8703069d0e402099      0t0  TCP 127.0.0.1:51358 (LISTEN)
Python     54321 mykytashevchenko   10u  IPv4 0xbc7607a4eaadf109      0t0  TCP 127.0.0.1:7890 (LISTEN)
"""

    def test_the_windows_listener_scan_keeps_only_loopback_lh2_listeners(self):
        """Pinned against real netstat/tasklist output: a parser that silently
        matches nothing is indistinguishable from "LH2 is not running"."""
        with mock.patch.object(agent, "_run_text", side_effect=lambda cmd, **kw:
                               self.TASKLIST if cmd[0] == "tasklist" else self.NETSTAT), \
             mock.patch.object(agent.sys, "platform", "win32"):
            candidates = agent.lh2_cdp_candidates()
        # 51358 only: 135 is not loopback, 7890 belongs to chrome, 999 has no
        # process row, the ESTABLISHED row is not a listener, and [::1] is not
        # the loopback address this adapter is allowed to use.
        self.assertEqual([port for port, _, _ in candidates], [51358])
        self.assertEqual(candidates[0][1], 12345)

    def test_the_posix_listener_scan_reads_past_the_listen_marker(self):
        """lsof puts a literal "(LISTEN)" after the address, so the port is not
        in the last column."""
        with mock.patch.object(agent, "_run_text", return_value=self.LSOF):
            listeners = agent._listening_loopback_processes_posix()
        self.assertEqual(listeners, [(51358, 12345, "linked-he"),
                                     (7890, 54321, "Python")])
        with mock.patch.object(agent, "_run_text", return_value=self.LSOF), \
             mock.patch.object(agent.sys, "platform", "darwin"):
            self.assertEqual([port for port, _, _ in agent.lh2_cdp_candidates()], [51358])

    def test_a_truncated_process_name_still_identifies_lh2(self):
        self.assertTrue(agent._process_is_lh2("linked-helper.exe"))
        self.assertTrue(agent._process_is_lh2("Linked Helper"))
        self.assertTrue(agent._process_is_lh2("linked-he"))   # lsof truncation
        self.assertFalse(agent._process_is_lh2("linkedin"))
        self.assertFalse(agent._process_is_lh2("chrome.exe"))
        self.assertFalse(agent._process_is_lh2(""))
        self.assertFalse(agent._process_is_lh2(None))

    def test_unavailable_process_tooling_is_an_empty_scan_not_a_crash(self):
        with mock.patch.object(agent, "_run_text", return_value=""):
            self.assertEqual(agent.lh2_cdp_candidates(), [])
        with mock.patch.object(agent.subprocess, "run", side_effect=OSError("no netstat")):
            self.assertEqual(agent._run_text(["netstat"]), "")

    def test_the_lh_version_comes_from_the_running_instance_path(self):
        """A machine holds several builds side by side, so only the running
        instance's path is authoritative."""
        self.assertEqual(agent.lh2_version_from_path(
            r"C:\Users\u\AppData\Local\linked-helper\Instances\2.130.17\linked-helper.exe"),
            "2.130.17")
        # The app- directory is a weaker fallback: it was 2.130.25 on a machine
        # whose running instance was 2.130.17.
        self.assertEqual(agent.lh2_version_from_path(
            r"C:\Users\u\AppData\Local\linked-helper\app-2.130.25\resources\app.asar"),
            "2.130.25")
        self.assertIsNone(agent.lh2_version_from_path(""))
        self.assertIsNone(agent.lh2_version_from_path(r"C:\linked-helper\linked-helper.exe"))

    def test_a_rotated_cdp_port_is_discovered_instead_of_failing(self):
        """The configured port went stale when LH2 auto-updated (61121 →
        51358) and DevToolsActivePort still named the dead one."""
        profile = {"cdp_host": "127.0.0.1", "cdp_port": 61121}
        candidates = [(51358, 4242, r"C:\...\Instances\2.130.17\linked-helper.exe")]
        with mock.patch.object(agent, "lh2_cdp_candidates", return_value=candidates), \
             mock.patch.object(agent, "_cdp_port_answers",
                               side_effect=lambda host, port: {"Browser": "Chrome/142"} if port == 51358 else None):
            endpoint = agent.resolve_cdp_endpoint(profile)
        self.assertEqual(endpoint["port"], 51358)
        self.assertEqual(endpoint["source"], "discovered")
        self.assertEqual(agent.lh2_version_from_path(endpoint["executable_path"]), "2.130.17")

    def test_a_configured_port_that_still_answers_is_kept_without_scanning(self):
        """Discovery is the fallback, not the default: the scan costs several
        local subprocesses and must not run on every CDP connection."""
        profile = {"cdp_host": "127.0.0.1", "cdp_port": 51358}
        with mock.patch.object(agent, "lh2_cdp_candidates") as scan, \
             mock.patch.object(agent, "_cdp_port_answers", return_value={"Browser": "x"}):
            endpoint = agent.resolve_cdp_endpoint(profile)
        self.assertEqual(endpoint["port"], 51358)
        self.assertEqual(endpoint["source"], "configured")
        scan.assert_not_called()

    def test_discovery_falls_back_to_the_configured_port_without_process_tooling(self):
        """A machine whose netstat/tasklist are unavailable must keep working,
        but its endpoint is labelled unverified: ownership was not established."""
        profile = {"cdp_host": "127.0.0.1", "cdp_port": 51358}
        with mock.patch.object(agent, "lh2_cdp_candidates", return_value=[]), \
             mock.patch.object(agent, "_cdp_port_answers", return_value={"Browser": "x"}):
            endpoint = agent.resolve_cdp_endpoint(profile, measure=True)
        self.assertEqual(endpoint["port"], 51358)
        self.assertEqual(endpoint["source"], "configured-unverified")
        self.assertIsNone(endpoint["pid"])

    def test_no_lh2_listener_anywhere_fails_closed(self):
        profile = {"cdp_host": "127.0.0.1", "cdp_port": 51358}
        with mock.patch.object(agent, "lh2_cdp_candidates", return_value=[]), \
             mock.patch.object(agent, "_cdp_port_answers", return_value=None):
            with self.assertRaises(agent.CdpError) as context:
                agent.resolve_cdp_endpoint(profile, measure=True)
        self.assertEqual(str(context.exception), "CDP_ENDPOINT_UNREACHABLE")

    def test_discovery_never_leaves_the_loopback_interface(self):
        with self.assertRaises(agent.CdpError) as context:
            agent.resolve_cdp_endpoint({"cdp_host": "0.0.0.0", "cdp_port": 9222})
        self.assertEqual(str(context.exception), "CDP_LOOPBACK_REQUIRED")

    def test_a_running_patch_build_is_measured_without_trusting_the_pin(self):
        """Version drift is evidence, not the compatibility identity."""
        profile = {
            "cdp_host": "127.0.0.1", "cdp_port": 61121,
            "cdp_target_url_contains": "index.html",
            "lh_version": "2.130.29",
        }
        target = {"lh_version_measured": "2.130.17", "browser": "Chrome/142",
                  "protocol": "1.3", "cdp_port": 51358, "cdp_port_source": "discovered"}
        runtime_value = {
            "locationHost": "", "mainWindowService": "object",
            "peopleCampaigns": "object", "createCampaign": "function",
            "setCampaignPaused": "function", "validate": "function",
            "isCampaignPaused": "function", "getCampaigns": "function",
            "getCampaign": "function", "getCampaignActions": "function",
            "getCampaignPeopleCount": "function",
        }
        client = mock.Mock()
        client.evaluate.return_value = runtime_value
        with mock.patch.object(agent, "discover_cdp_target", return_value=dict(target, _websocket_url="ws://127.0.0.1:51358/x")), \
             mock.patch.object(agent, "CdpClient", return_value=client):
            result = agent.probe_linked_helper_runtime(profile)
        self.assertTrue(result["compatible"])
        self.assertIsNone(result["error_code"])
        self.assertEqual(result["lh_version_measured"], "2.130.17")

    def test_a_matching_build_with_every_capability_is_compatible(self):
        profile = {"cdp_host": "127.0.0.1", "cdp_port": 51358,
                   "cdp_target_url_contains": "index.html",
                   "lh_version": "2.130.17"}
        target = {"lh_version_measured": "2.130.17", "cdp_port": 51358,
                  "cdp_port_source": "configured"}
        runtime_value = {
            "locationHost": "", "mainWindowService": "object",
            "peopleCampaigns": "object", "createCampaign": "function",
            "setCampaignPaused": "function", "validate": "function",
            "isCampaignPaused": "function", "getCampaigns": "function",
            "getCampaign": "function", "getCampaignActions": "function",
            "getCampaignPeopleCount": "function",
        }
        client = mock.Mock()
        client.evaluate.return_value = runtime_value
        with mock.patch.object(agent, "discover_cdp_target", return_value=dict(target, _websocket_url="ws://127.0.0.1:51358/x")), \
             mock.patch.object(agent, "CdpClient", return_value=client):
            result = agent.probe_linked_helper_runtime(profile)
        self.assertTrue(result["compatible"])
        self.assertIsNone(result["error_code"])
        # A build without LH2's validation cannot publish at all.
        client.evaluate.return_value = dict(runtime_value, validate="undefined")
        with mock.patch.object(agent, "discover_cdp_target", return_value=dict(target, _websocket_url="ws://127.0.0.1:51358/x")), \
             mock.patch.object(agent, "CdpClient", return_value=client):
            result = agent.probe_linked_helper_runtime(profile)
        self.assertFalse(result["compatible"])
        self.assertEqual(result["error_code"], "COMPATIBILITY_CAPABILITY_MISSING")

    def test_the_probe_reports_measured_and_configured_values_side_by_side(self):
        profile = {
            "cdp_port": 61121, "cdp_host": "127.0.0.1",
            "cdp_target_url_contains": "index.html",
            "enable_cdp_adapter": True, "cdp_security_ack": agent.CDP_SECURITY_ACK,
            "lh_version": "2.130.29", "account_id": "524650", "li_account_id": "1",
            "account_name": "A", "sender_name": "A", "workspace_id": "601896",
            "compatibility_profile": "lh2-2.130.29",
        }
        runtime = {
            "browser": "Chrome/142", "protocol": "1.3", "target_host": None,
            "target_title": "Linked Helper", "location_host": "", "websocket_path": "/x",
            "cdp_port": 51358, "cdp_port_source": "discovered",
            "lh_version_measured": "2.130.17",
            "capability_snapshot": {}, "compatible": True,
            "error_code": None,
        }
        # No LH2 database on the machine running the test: on an operator Mac with
        # Linked Helper installed, discovery would find a real, complete schema.
        with mock.patch.object(agent, "probe_linked_helper_runtime", return_value=runtime), \
             mock.patch.object(agent, "discover_db_path", side_effect=RuntimeError("no LH2 here")):
            result = agent.probe_linked_helper({"instance_id": "notebook-1",
                                                "lh2_publish": profile})
        snapshot = result["runtime_snapshot"]
        self.assertEqual(snapshot["cdp_port"], 51358)
        self.assertEqual(snapshot["cdp_port_configured"], 61121)
        self.assertEqual(snapshot["lh_version_measured"], "2.130.17")
        self.assertEqual(snapshot["lh_version_configured"], "2.130.29")
        self.assertEqual(result["error_code"], "PUBLISH_SCHEMA_CONTRACT_INCOMPLETE")
        self.assertNotIn("websocket_url", snapshot)

    def test_preflight_requires_explicit_security_ack(self):
        profile = {"enable_cdp_adapter": True}
        ok, code = agent.LinkedHelperPublisher(profile).preflight()
        self.assertFalse(ok)
        self.assertEqual(code, "CDP_SECURITY_ACK_REQUIRED")

    def test_preflight_opens_executor_after_runtime_probe(self):
        profile = {
            "enable_cdp_adapter": True,
            "cdp_security_ack": agent.CDP_SECURITY_ACK,
            "cdp_host": "127.0.0.1", "cdp_port": 50454,
            "cdp_target_url_contains": "li.protechts.net",
        }
        runtime = {"compatible": True, "capability_snapshot": {}}
        with mock.patch.object(agent, "probe_linked_helper_runtime", return_value=runtime):
            ok, code = agent.LinkedHelperPublisher(profile).preflight()
        self.assertTrue(ok)
        self.assertIsNone(code)


class PublishCycleCompatibilityTest(unittest.TestCase):
    def cfg(self, instance="notebook-2"):
        return {
            "instance_id": instance, "machine_key": instance,
            "ingest_url": "https://dashboard.example/api/import?op=agent.ingest",
            "ingest_token": a_token(),
            "lh2_publish": {
                "account_id": "524650", "li_account_id": "1",
                "account_name": "Account", "sender_name": "Sender",
                "workspace_id": "601896", "cdp_host": "127.0.0.1",
                "cdp_port": 50454, "cdp_target_url_contains": "index.html",
                "enable_cdp_adapter": True,
                "cdp_security_ack": agent.CDP_SECURITY_ACK,
            },
        }

    def probe(self):
        return {"compatible": True, "machine_key": "notebook-2",
                "account_snapshot": {}, "capability_snapshot": {},
                "measured_lh_version": "2.130.35",
                "contract_fingerprint": "a" * 64, "contract_evidence": {}}

    def test_unknown_contract_is_reported_before_any_ordinary_claim(self):
        operations = []
        def request(cfg, operation, payload=None, timeout=30):
            operations.append(operation)
            return {"status": "unknown", "effective_compatible": False}
        with mock.patch.object(agent, "load_config", return_value=self.cfg()), \
             mock.patch.object(agent, "self_update", return_value=False), \
             mock.patch.object(agent, "probe_linked_helper", return_value=self.probe()), \
             mock.patch.object(agent, "publish_request", side_effect=request), \
             mock.patch("builtins.print"):
            agent.cmd_publish_once(mock.Mock())
        self.assertEqual(operations, ["agent.publishCompatibility"])

    def test_approved_contract_is_required_before_claim(self):
        operations = []
        def request(cfg, operation, payload=None, timeout=30):
            operations.append(operation)
            if operation == "agent.publishCompatibility":
                return {"status": "approved", "effective_compatible": True}
            return {"job": None}
        with mock.patch.object(agent, "load_config", return_value=self.cfg()), \
             mock.patch.object(agent, "self_update", return_value=False), \
             mock.patch.object(agent, "probe_linked_helper", return_value=self.probe()), \
             mock.patch.object(agent, "publish_request", side_effect=request), \
             mock.patch("builtins.print"):
            agent.cmd_publish_once(mock.Mock())
        self.assertEqual(operations, ["agent.publishCompatibility", "agent.publishClaim"])

    def test_publisher_self_updates_before_measuring_or_claiming(self):
        with mock.patch.object(agent, "load_config", return_value=self.cfg()), \
             mock.patch.object(agent, "self_update", return_value=True), \
             mock.patch.object(agent, "reexec", side_effect=SystemExit(0)) as restarted, \
             mock.patch.object(agent, "probe_linked_helper") as probe:
            with self.assertRaises(SystemExit):
                agent.cmd_publish_once(mock.Mock())
        restarted.assert_called_once_with()
        probe.assert_not_called()

    def test_only_notebook_one_can_claim_an_unknown_contract_canary(self):
        with mock.patch.object(agent, "publish_request") as request:
            handled = agent._run_publish_canary(
                self.cfg("notebook-2"), {}, self.probe(), mock.Mock())
        self.assertFalse(handled)
        request.assert_not_called()

    def test_malformed_canary_is_failed_without_mutating_lh2(self):
        calls = []
        def request(cfg, operation, payload=None, timeout=30):
            calls.append((operation, payload))
            if operation == "agent.publishCanaryClaim":
                return {"canary": {"id": "c-1", "claim_generation": 1,
                                   "contract_fingerprint": "a" * 64,
                                   "fixture_version": "empty-paused-v1",
                                   "target_account_snapshot": {},
                                   "branch": {"campaign_name": "Not a canary",
                                              "compiled_action_chain": [{
                                                  "type": "SendMessageTo1stConnections",
                                                  "settings": {"message": "unsafe"},
                                                  "coolDown": 0,
                                                  "maxActionResultsPerIteration": -1,
                                              }]}}}
            return {}
        publisher = mock.Mock()
        with mock.patch.object(agent, "publish_request", side_effect=request):
            handled = agent._run_publish_canary(
                self.cfg("notebook-1"), {}, self.probe(), publisher)
        self.assertTrue(handled)
        publisher.publish_branch.assert_not_called()
        self.assertEqual(calls[-1][0], "agent.publishCanaryResult")
        self.assertEqual(calls[-1][1]["error_code"], "PUBLISH_CANARY_PAYLOAD_INVALID")


class PublishExecutorTest(unittest.TestCase):
    PROFILE = {
        "enable_cdp_adapter": True,
        "cdp_security_ack": agent.CDP_SECURITY_ACK,
        "cdp_host": "127.0.0.1",
        "cdp_port": 50454,
        "li_account_id": 1,
        "cdp_target_url_contains": "index.html",
    }

    @staticmethod
    def account():
        return {"account_id": "524650", "compiler_version": "lh2-sequence-v1"}

    @staticmethod
    def structural(actions, **overrides):
        """The structural facts a healthy LH2 campaign reads back with."""
        facts = {
            "isValidKnown": True, "isValid": 1,
            "actionVersionCount": len(actions),
            "excludeListsMissing": 0, "excludeListsUnresolved": 0,
            "excludeListPeople": 0,
            "campaignExcludeListKnown": True, "campaignExcludeList": 51,
        }
        facts.update(overrides)
        return facts

    @staticmethod
    def branch(action_settings=None):
        settings = action_settings if action_settings is not None else {"delay": 24}
        action = {
            "type": "Waiter", "settings": settings,
            "coolDown": 0, "maxActionResultsPerIteration": -1,
        }
        fingerprint_input = {
            "compilerVersion": "lh2-sequence-v1", "accountId": "524650",
            "actions": [action],
        }
        fingerprint = hashlib.sha256(
            agent.LinkedHelperPublisher._canonical_json(fingerprint_input).encode("utf-8")
        ).hexdigest()
        return {
            "branch_id": "branch-a", "campaign_name": "Sequence A",
            "compiled_action_chain": [action], "action_fingerprint": fingerprint,
        }

    def test_create_pauses_and_canonically_verifies_empty_campaign(self):
        publisher = agent.LinkedHelperPublisher(self.PROFILE)
        branch = self.branch()
        readback = dict({
            "id": 101, "liAccountId": 1, "name": "Sequence A",
            "actions": branch["compiled_action_chain"],
            "peopleCount": 0, "paused": True,
        }, **self.structural(branch["compiled_action_chain"]))
        with mock.patch.object(publisher, "_evaluate", side_effect=[[], {"outcome": "result", "campaignId": 101}, True]) as evaluate, \
             mock.patch.object(publisher, "readback", return_value=readback):
            verification, status = publisher.publish_branch(branch, self.account())
        self.assertEqual(status, "created")
        self.assertEqual(verification["campaign_id"], 101)
        self.assertTrue(verification["zero_targets"])
        self.assertTrue(verification["paused"])
        self.assertTrue(verification["is_valid"])
        self.assertEqual(verification["action_version_count"], 1)
        self.assertEqual(verification["exclude_lists_present"], 1)
        self.assertEqual(evaluate.call_count, 3)
        create_expression = publisher._call_expression("create", evaluate.call_args_list[1].args[1])
        self.assertIn('"target":[]', create_expression)
        self.assertIn('"liAccount":1', create_expression)
        # LH2 creates its empty exclude-list placeholders only for a TRUTHY
        # excludeList, and the two levels have separate guards, so the key must
        # be present as `[]` on the campaign AND on every action entry.
        # Omitting it either way is what produced LH2 campaigns 7, 8 and 9.
        payload = evaluate.call_args_list[1].args[1]
        self.assertEqual(payload["excludeList"], [])
        self.assertTrue(payload["actions"])
        for entry in payload["actions"]:
            self.assertEqual(entry["excludeList"], [])
        self.assertEqual(create_expression.count('"excludeList":[]'),
                         1 + len(payload["actions"]))
        self.assertNotIn("start", create_expression.lower())
        self.assertNotIn("unpause", create_expression.lower())

    def test_create_reconciles_one_exact_campaign_after_nonplain_result(self):
        publisher = agent.LinkedHelperPublisher(self.PROFILE)
        with mock.patch.object(publisher, "_evaluate", return_value={
            "outcome": "reconciled", "campaignId": 101,
        }):
            self.assertEqual(publisher.create_campaign({"name": "Sequence A"}), 101)

    def test_create_rejection_is_reported_without_raw_cdp_error(self):
        publisher = agent.LinkedHelperPublisher(self.PROFILE)
        with mock.patch.object(publisher, "_evaluate", return_value={"outcome": "rejected"}):
            with self.assertRaises(agent.PublishExecutionError) as context:
                publisher.create_campaign({"name": "Sequence A"})
        self.assertEqual(context.exception.code, "LH_CREATE_REJECTED")
        self.assertEqual(context.exception.details, {"create_outcome": "rejected"})

    def test_create_expression_reconciles_instead_of_retrying_mutation(self):
        expression = agent.LinkedHelperPublisher._call_expression("create", {
            "name": "Sequence A", "liAccount": 1, "actions": [],
        })
        self.assertEqual(expression.count("createCampaign("), 1)
        self.assertIn("getCampaigns", expression)
        self.assertIn("getCampaignName", expression)

    def test_campaign_list_reads_names_through_lh_accessor(self):
        expression = agent.LinkedHelperPublisher._call_expression("list")
        self.assertIn("getCampaignName", expression)
        self.assertIn("Promise.all", expression)

    def test_campaign_list_skips_unusable_legacy_rows(self):
        publisher = agent.LinkedHelperPublisher(self.PROFILE)
        valid = {"id": 6, "liAccountId": 1, "name": "Sequence A"}
        malformed = [
            {"id": 5, "liAccountId": 1, "name": None},
            {"id": "7", "liAccountId": 1, "name": "String id"},
            None,
        ]
        with mock.patch.object(publisher, "_evaluate", return_value=malformed + [valid]):
            self.assertEqual(publisher.list_campaigns(), [valid])

    def test_campaign_list_still_rejects_a_non_list_result(self):
        publisher = agent.LinkedHelperPublisher(self.PROFILE)
        with mock.patch.object(publisher, "_evaluate", return_value={"id": 5}):
            with self.assertRaises(agent.PublishExecutionError) as context:
                publisher.list_campaigns()
        self.assertEqual(context.exception.code, "LH_CAMPAIGN_LIST_INVALID")

    def test_readback_reads_name_through_lh_accessor(self):
        expression = agent.LinkedHelperPublisher._call_expression("readback", {"id": 101})
        self.assertIn("getCampaignName", expression)

    @staticmethod
    def lh_db(directory, *, is_valid=1, exclude_list_id=50, campaign_exclude_id=51,
              with_is_valid=True, with_exclude_column=True,
              with_collection_versions=True, with_campaign_exclude_column=True):
        """Build a minimal LH2 database with one campaign and one action.

        The named keyword arguments reproduce the exact structural states the
        pilot produced: a healthy native campaign, LH2 campaigns 7/8 whose
        action versions carry no exclude list, and campaign 9 which is also
        flagged invalid.
        """
        path = os.path.join(directory, "lh.db")
        con = agent.sqlite3.connect(path)
        con.executescript(f"""
            CREATE TABLE campaigns (id INTEGER, name TEXT, li_account_id INTEGER,
                                    is_paused INTEGER
                                    {', is_valid INTEGER' if with_is_valid else ''});
            CREATE TABLE campaign_versions (id INTEGER, campaign_id INTEGER
                                            {', exclude_list_id INTEGER' if with_campaign_exclude_column else ''});
            CREATE TABLE campaign_version_actions (id INTEGER, version_id INTEGER, action_id INTEGER);
            CREATE TABLE actions (id INTEGER, campaign_id INTEGER);
            CREATE TABLE action_versions (id INTEGER, action_id INTEGER, config_id INTEGER
                                          {', exclude_list_id INTEGER' if with_exclude_column else ''});
            CREATE TABLE action_configs (id INTEGER, actionType TEXT, actionSettings TEXT, coolDown INTEGER, maxActionResultsPerIteration INTEGER);
            CREATE TABLE action_target_people (id INTEGER, action_id INTEGER);
            INSERT INTO campaigns VALUES (7, 'Sequence A', 1, 1
                                          {', ' + ('NULL' if is_valid is None else str(is_valid)) if with_is_valid else ''});
            INSERT INTO campaign_versions VALUES (9, 7
                                                  {', ' + ('NULL' if campaign_exclude_id is None else str(campaign_exclude_id)) if with_campaign_exclude_column else ''});
            INSERT INTO campaign_version_actions VALUES (1, 9, 20);
            INSERT INTO actions VALUES (20, 7);
            INSERT INTO action_versions VALUES (30, 20, 40
                                                {', ' + ('NULL' if exclude_list_id is None else str(exclude_list_id)) if with_exclude_column else ''});
            INSERT INTO action_configs VALUES (40, 'Waiter', '{{"delay":24}}', 0, -1);
        """)
        if with_collection_versions:
            con.executescript("""
                CREATE TABLE collection_people_versions (id INTEGER, collection_id INTEGER,
                                                         version_operation_status TEXT);
                CREATE TABLE collection_people (id INTEGER, collection_id INTEGER, person_id INTEGER);
                INSERT INTO collection_people_versions VALUES (50, 60, 'addToTarget');
                INSERT INTO collection_people_versions VALUES (51, 61, 'addToTarget');
            """)
        con.commit()
        con.close()
        return path

    def test_sqlite_readback_uses_latest_campaign_version_without_writing(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self.lh_db(directory)
            profile = dict(self.PROFILE, _lh2_db_path=path)
            result = agent.LinkedHelperPublisher(profile).readback(7)
        self.assertEqual(result, {
            "id": 7, "liAccountId": 1, "name": "Sequence A",
            "actions": [{"type": "Waiter", "settings": {"delay": 24},
                         "coolDown": 0, "maxActionResultsPerIteration": -1}],
            "peopleCount": 0, "paused": True,
            "isValidKnown": True, "isValid": 1,
            "actionVersionCount": 1,
            "excludeListsMissing": 0, "excludeListsUnresolved": 0,
            "excludeListPeople": 0,
            "campaignExcludeListKnown": True, "campaignExcludeList": 51,
        })

    def _verify_db(self, **kwargs):
        """Run canonical verification against one on-disk LH2 state."""
        branch = dict(self.branch(), lh_campaign_id=7, campaign_name="Sequence A")
        with tempfile.TemporaryDirectory() as directory:
            profile = dict(self.PROFILE, _lh2_db_path=self.lh_db(directory, **kwargs))
            publisher = agent.LinkedHelperPublisher(profile)
            with self.assertRaises(agent.PublishExecutionError) as context:
                publisher._verify(branch, self.account())
        return context.exception

    def test_a_campaign_with_no_action_exclude_lists_is_not_a_success(self):
        """LH2 campaigns 7 and 8: name, actions, zero targets and paused all
        matched, but every action version had a NULL exclude list."""
        error = self._verify_db(exclude_list_id=None)
        self.assertEqual(error.code, "LH_ACTION_EXCLUDE_LIST_MISSING")
        self.assertEqual(error.details, {"missing": 1, "action_versions": 1})

    def test_an_invalid_campaign_is_not_a_success(self):
        """LH2 campaign 9 additionally read back with is_valid = 0."""
        error = self._verify_db(is_valid=0)
        self.assertEqual(error.code, "LH_CAMPAIGN_NOT_VALID")
        self.assertEqual(error.details, {"is_valid": 0})

    def test_an_unknown_validity_column_fails_closed_with_its_own_code(self):
        self.assertEqual(self._verify_db(with_is_valid=False).code,
                         "LH_CAMPAIGN_VALIDITY_UNKNOWN")

    def test_an_unknown_exclude_list_column_fails_closed_with_its_own_code(self):
        self.assertEqual(self._verify_db(with_exclude_column=False).code,
                         "LH_ACTION_EXCLUDE_LIST_UNKNOWN")

    def test_a_campaign_with_no_campaign_level_exclude_list_is_not_a_success(self):
        """LH2 campaign 9: unlike 7 and 8 it also had no campaign-level list,
        because the campaign-level guard's undefined branch inherits from the
        previous version and a new campaign has none."""
        self.assertEqual(self._verify_db(campaign_exclude_id=None).code,
                         "LH_CAMPAIGN_EXCLUDE_LIST_MISSING")

    def test_an_unknown_campaign_exclude_list_column_fails_closed(self):
        self.assertEqual(self._verify_db(with_campaign_exclude_column=False).code,
                         "LH_CAMPAIGN_EXCLUDE_LIST_UNKNOWN")

    def test_an_unvalidated_campaign_is_reported_apart_from_an_invalid_one(self):
        """`is_valid` is a nullable tri-state; NULL means LH2 has not validated
        the campaign, which is not the same defect as an explicit 0."""
        self.assertEqual(self._verify_db(is_valid=None).code,
                         "LH_CAMPAIGN_VALIDITY_PENDING")
        self.assertEqual(self._verify_db(is_valid=0).code, "LH_CAMPAIGN_NOT_VALID")

    def test_a_dangling_exclude_list_reference_is_not_a_success(self):
        error = self._verify_db(exclude_list_id=999)
        self.assertEqual(error.code, "LH_ACTION_EXCLUDE_LIST_UNRESOLVED")
        self.assertEqual(error.details, {"unresolved": 1})

    def test_a_healthy_campaign_still_verifies_against_the_real_schema(self):
        branch = dict(self.branch(), lh_campaign_id=7, campaign_name="Sequence A")
        with tempfile.TemporaryDirectory() as directory:
            profile = dict(self.PROFILE, _lh2_db_path=self.lh_db(directory))
            verification = agent.LinkedHelperPublisher(profile)._verify(branch, self.account())
        self.assertTrue(verification["is_valid"])
        self.assertEqual(verification["exclude_lists_present"], 1)
        self.assertEqual(verification["exclude_lists_unresolved"], 0)
        self.assertEqual(verification["campaign_exclude_list"], 51)
        self.assertEqual(verification["exclude_list_people"], 0)

    @staticmethod
    def _lh_evaluate(path, *, campaign_id=7, validates=True):
        """Stand in for LH2 over CDP, with `validate` doing what LH2 does.

        LH2 writes `campaigns.is_valid` only from its validation, so a fake
        that leaves the column alone would make every publish test agree with
        a publisher that never validates at all.
        """
        def evaluate(method, payload=None):
            if method == "list":
                return []
            if method == "create":
                return {"outcome": "result", "campaignId": campaign_id}
            if method == "validate":
                if validates:
                    con = agent.sqlite3.connect(path)
                    con.execute("UPDATE campaigns SET is_valid = 1 WHERE id = ?",
                                (int(payload["id"]),))
                    con.commit()
                    con.close()
                return True
            return True
        return evaluate

    def test_a_good_campaign_is_validated_after_pause_and_then_verifies(self):
        """LH2 never computes is_valid while creating a campaign, so a correct
        campaign always reads back unvalidated. Requiring is_valid = 1 without
        running LH2's own validation would fail closed on every good publish."""
        branch = self.branch()
        with tempfile.TemporaryDirectory() as directory:
            path = self.lh_db(directory, is_valid=None)
            publisher = agent.LinkedHelperPublisher(dict(self.PROFILE, _lh2_db_path=path))
            with mock.patch.object(publisher, "_evaluate",
                                   side_effect=self._lh_evaluate(path)) as evaluate:
                verification, status = publisher.publish_branch(branch, self.account())
        self.assertEqual(status, "created")
        self.assertTrue(verification["is_valid"])
        # Validation runs after the pause, never before it.
        self.assertEqual([call.args[0] for call in evaluate.call_args_list],
                         ["list", "create", "pause", "validate"])

    def test_validation_that_does_not_help_is_still_not_a_success(self):
        """A campaign LH2 refuses to validate must not be reported as created,
        and validation must be attempted at most once."""
        branch = self.branch()
        with tempfile.TemporaryDirectory() as directory:
            path = self.lh_db(directory, is_valid=None)
            publisher = agent.LinkedHelperPublisher(dict(self.PROFILE, _lh2_db_path=path))
            with mock.patch.object(publisher, "_evaluate",
                                   side_effect=self._lh_evaluate(path, validates=False)) as evaluate:
                with self.assertRaises(agent.PublishExecutionError) as context:
                    publisher.publish_branch(branch, self.account())
        self.assertEqual(context.exception.code, "LH_CAMPAIGN_VALIDITY_PENDING")
        self.assertEqual([call.args[0] for call in evaluate.call_args_list].count("validate"), 1)

    def test_publishing_the_campaign_9_shape_reports_failure_not_completion(self):
        """The regression this closes: publish_branch used to return "created"
        for a campaign LH2 itself cannot open. Validation does not paper over
        the missing exclude lists."""
        branch = self.branch()
        with tempfile.TemporaryDirectory() as directory:
            path = self.lh_db(directory, is_valid=None, exclude_list_id=None,
                              campaign_exclude_id=None)
            publisher = agent.LinkedHelperPublisher(dict(self.PROFILE, _lh2_db_path=path))
            with mock.patch.object(publisher, "_evaluate",
                                   side_effect=self._lh_evaluate(path)):
                with self.assertRaises(agent.PublishExecutionError) as context:
                    publisher.publish_branch(branch, self.account())
        self.assertEqual(context.exception.code, "LH_CAMPAIGN_EXCLUDE_LIST_MISSING")

    def test_a_campaign_that_fails_an_earlier_check_is_never_validated(self):
        """Validation writes to the campaign, so it must not touch one whose
        name, actions or fingerprint did not match this branch."""
        publisher = agent.LinkedHelperPublisher(self.PROFILE)
        branch = self.branch()
        mismatched = dict({
            "id": 77, "liAccountId": 1, "name": "Sequence A",
            "actions": [{"type": "Follow", "settings": {}, "coolDown": 60000,
                         "maxActionResultsPerIteration": 10}],
            "peopleCount": 0, "paused": True,
        }, **self.structural([1], isValid=None))
        with mock.patch.object(publisher, "readback", return_value=mismatched), \
             mock.patch.object(publisher, "validate_campaign") as validate:
            with self.assertRaises(agent.PublishExecutionError):
                publisher._verify_validated(dict(branch, lh_campaign_id=77), self.account())
        validate.assert_not_called()

    def test_a_refused_validation_is_reported_without_a_raw_cdp_error(self):
        publisher = agent.LinkedHelperPublisher(self.PROFILE)
        with mock.patch.object(publisher, "_evaluate", return_value=None):
            with self.assertRaises(agent.PublishExecutionError) as context:
                publisher.validate_campaign(7)
        self.assertEqual(context.exception.code, "LH_VALIDATE_RESULT_INVALID")

    def test_the_validate_expression_only_validates(self):
        expression = agent.LinkedHelperPublisher._call_expression("validate", {"id": 7})
        self.assertIn(".validate(", expression)
        for forbidden in ("start", "unpause", "resume", "delete", "archive", "target"):
            self.assertNotIn(forbidden, expression.lower())

    def test_publishing_the_campaign_7_and_8_shape_reports_failure_too(self):
        """7 and 8 read back is_valid=1 with a campaign-level list; only the
        per-action lists were missing. That must still not be a success."""
        error = self._verify_db(exclude_list_id=None)
        self.assertEqual(error.code, "LH_ACTION_EXCLUDE_LIST_MISSING")

    def test_the_readonly_report_names_every_structural_fact_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self.lh_db(directory, is_valid=None, exclude_list_id=None,
                              campaign_exclude_id=None)
            before = os.path.getmtime(path)
            cfg = {"instance_id": "notebook-1", "lh2_db_path": path}
            buffer = io.StringIO()
            with mock.patch.object(agent, "load_config", return_value=cfg), \
                 mock.patch.object(agent, "set_local_tz"), \
                 contextlib.redirect_stdout(buffer):
                agent.cmd_publish_verify(argparse.Namespace(campaign=[7, 404]))
            self.assertEqual(before, os.path.getmtime(path))
        report = json.loads(buffer.getvalue())
        healthy, missing = report["campaigns"]
        self.assertIsNone(healthy["is_valid"])
        self.assertIsNone(healthy["campaign_exclude_list"])
        self.assertEqual(healthy["action_versions_missing_exclude_list"], 1)
        self.assertEqual(healthy["action_version_count"], 1)
        self.assertEqual(healthy["target_people"], 0)
        self.assertEqual(healthy["action_types"], ["Waiter"])
        self.assertEqual(missing["error_code"], "LH_SQLITE_READBACK_MISSING")
        # The report names which action-level references LH2 populated; that
        # is the comparison that identifies the suppressed placeholder setup.
        self.assertEqual(healthy["references"]["action_version_columns"],
                         ["action_id", "config_id", "exclude_list_id"])
        self.assertEqual(healthy["references"]["action_versions"],
                         [{"version_id": 30, "set": ["action_id", "config_id"],
                           "null": ["exclude_list_id"]}])

    def test_the_readonly_report_shows_a_healthy_campaigns_populated_references(self):
        with tempfile.TemporaryDirectory() as directory:
            links = agent.campaign_reference_links(self.lh_db(directory), 7)
        self.assertEqual(links["action_versions"],
                         [{"version_id": 30,
                           "set": ["action_id", "config_id", "exclude_list_id"],
                           "null": []}])

    def test_existing_exact_name_mismatch_is_conflict_without_mutation(self):
        publisher = agent.LinkedHelperPublisher(self.PROFILE)
        branch = self.branch()
        existing = {
            "id": 77, "liAccountId": 1, "name": "Sequence A",
        }
        mismatched = {
            "id": 77, "liAccountId": 1, "name": "Sequence A",
            "actions": [{"type": "Follow", "settings": {}, "coolDown": 60000,
                          "maxActionResultsPerIteration": 10}],
            "peopleCount": 0, "paused": True,
        }
        with mock.patch.object(publisher, "_evaluate", return_value=[existing]) as evaluate, \
             mock.patch.object(publisher, "readback", return_value=mismatched):
            with self.assertRaises(agent.PublishConflictError) as context:
                publisher.publish_branch(branch, self.account())
        self.assertEqual(context.exception.code, "LH_EXISTING_CAMPAIGN_MISMATCH")
        self.assertEqual(evaluate.call_count, 1)
        self.assertEqual(evaluate.call_args_list[0].args[0], "list")

    def test_readback_rejects_nonzero_targets_or_unpaused_campaign(self):
        publisher = agent.LinkedHelperPublisher(self.PROFILE)
        branch = self.branch()
        readback = dict({
            "id": 101, "liAccountId": 1, "name": "Sequence A",
            "actions": branch["compiled_action_chain"],
            "peopleCount": 1, "paused": False,
        }, **self.structural(branch["compiled_action_chain"]))
        with mock.patch.object(publisher, "readback", return_value=readback):
            with self.assertRaises(agent.PublishExecutionError) as context:
                publisher._verify(dict(branch, lh_campaign_id=101), self.account())
        self.assertEqual(context.exception.code, "LH_NONZERO_TARGET_COUNT")


class TokenTest(unittest.TestCase):
    def test_a_real_token_parses_to_its_credential_id(self):
        token = a_token()
        self.assertEqual(agent.parse_ingest_token(token),
                         "3f1a6c52-9b0e-4d7a-8c31-2e5f7a9d0b64")

    def test_generated_secrets_always_parse(self):
        """The regression S21 recorded: base64url emits `_` and `-`, so a token
        format that split on either refused roughly three tokens in four."""
        for _ in range(200):
            self.assertIsNotNone(agent.parse_ingest_token(a_token()))

    def test_malformed_tokens_are_refused(self):
        good = a_token()
        secret = good.rsplit(".", 1)[1]
        for bad in ("", None, "lha.not-a-uuid." + secret,
                    good.replace("lha.", "lh.", 1),
                    good[:-1],
                    good.replace(".", "_"),
                    f"lha.3f1a6c52-9b0e-4d7a-8c31-2e5f7a9d0b64.{secret}.extra"):
            self.assertIsNone(agent.parse_ingest_token(bad), repr(bad))


# The keys a pre-1.27.0 config.yaml still carries. The agent reads neither.
SUPABASE_CFG = {"supabase_url": "https://sb.example",
                "supabase_service_key": "service-key"}


def machine_cfg(**extra):
    """A notebook with a machine credential."""
    return dict({"instance_id": "nb",
                 "ingest_url": "https://dash.example/api/import?op=agent.ingest",
                 "ingest_token": a_token()}, **extra)


class RemoteConfigTest(unittest.TestCase):
    """The credential is local-only, and that is structural rather than said."""

    def test_the_two_key_sets_disagree_about_nothing_by_accident(self):
        self.assertTrue(agent.LOCAL_ONLY_CONFIG_KEYS & agent.REMOTE_CONFIG_KEYS
                        <= {"ingest_token", "instance_id"})
        self.assertIn("ingest_token", agent.LOCAL_ONLY_CONFIG_KEYS)
        self.assertIn("release_public_key", agent.LOCAL_ONLY_CONFIG_KEYS)
        self.assertIn("instance_id", agent.LOCAL_ONLY_CONFIG_KEYS)

    def test_retired_keys_are_not_remote_keys(self):
        for key in ("ingest_mode", "supabase_url", "supabase_service_key"):
            self.assertNotIn(key, agent.REMOTE_CONFIG_KEYS)
        # Kept, so a remote `sync_photos: true` still reaches the notice.
        self.assertIn("sync_photos", agent.REMOTE_CONFIG_KEYS)

    def test_remote_config_cannot_set_a_credential(self):
        local = {"instance_id": "nb", "ingest_token": "lha.local",
                 "release_public_key": "local-key"}
        hostile = {"ingest_token": "lha.attacker", "release_public_key": "attacker",
                   "instance_id": "someone-else",
                   "ingest_url": "https://gateway"}
        with mock.patch.object(agent, "fetch_remote_config",
                               return_value=hostile), \
                mock.patch("builtins.print"):
            merged = agent.apply_remote_config(dict(local))
        # Refused.
        self.assertEqual(merged["ingest_token"], "lha.local")
        self.assertEqual(merged["release_public_key"], "local-key")
        self.assertEqual(merged["instance_id"], "nb")
        # Honoured — the dashboard may rotate the gateway URL.
        self.assertEqual(merged["ingest_url"], "https://gateway")

    def test_a_remote_ingest_mode_or_leftover_supabase_keys_are_inert(self):
        """instances.config rows written for older agents may still carry
        these. They must neither land in the merged config nor break it."""
        local = {"instance_id": "nb", "ingest_token": "lha.local",
                 "ingest_url": "https://local/api/import?op=agent.ingest"}
        remote = {"ingest_mode": "off", "supabase_url": "https://sb.example",
                  "supabase_service_key": "service-key",
                  "instance_label": "Renamed"}
        with mock.patch.object(agent, "fetch_remote_config",
                               return_value=remote), \
                mock.patch("builtins.print"):
            merged = agent.apply_remote_config(dict(local))
        self.assertEqual(merged, dict(local, instance_label="Renamed"))

    def test_the_dashboard_refuses_to_STORE_a_credential_either(self):
        """The other half of the same rule, in the other language.

        The agent already refuses to read a credential back out of the remote
        blob, so one stored there would be inert — but it would be a machine
        credential at rest in a row every admin can read, put there by somebody
        who believed it was being delivered. The writer strips it on the way in,
        and this is what keeps the two lists from drifting apart."""
        with open(PIPELINE_TS, encoding="utf-8") as f:
            source = f.read()
        m = re.search(r"FORBIDDEN_CONFIG_KEYS = new Set\(\[(.*?)\]\)", source, re.S)
        self.assertIsNotNone(m, "the dashboard's config denylist was not found")
        denied = set(re.findall(r"'([^']+)'", m.group(1)))
        self.assertIn("ingest_token", denied)
        self.assertNotIn("release_public_key", denied)

    def test_the_config_fetch_has_no_fallback_source(self):
        """No credential means no fetch at all; a failed fetch means local
        config only. Either way exactly one place is ever asked."""
        with mock.patch.object(agent.requests, "get") as got, \
                mock.patch("builtins.print"):
            self.assertEqual(agent.fetch_remote_config(
                {"instance_id": "nb", **SUPABASE_CFG}), {})
        got.assert_not_called()
        import requests
        with mock.patch.object(agent.requests, "get",
                               side_effect=requests.ConnectionError("down")) as got, \
                mock.patch("builtins.print"):
            self.assertEqual(agent.fetch_remote_config(
                machine_cfg(**SUPABASE_CFG)), {})
        self.assertEqual(got.call_count, 1)
        self.assertIn("op=agent.config", got.call_args[0][0])

    def test_the_allowlist_subtraction_is_what_refuses_it(self):
        """Not the spelling of the allowlist: even if a later session adds the
        token to REMOTE_CONFIG_KEYS, the subtraction still drops it."""
        with mock.patch.object(agent, "REMOTE_CONFIG_KEYS",
                               agent.REMOTE_CONFIG_KEYS | {"ingest_token"}):
            with mock.patch.object(agent, "fetch_remote_config",
                                   return_value={"ingest_token": "lha.attacker"}):
                merged = agent.apply_remote_config({"instance_id": "nb",
                                                    "ingest_token": "lha.local"})
        self.assertEqual(merged["ingest_token"], "lha.local")


class S23MachineApiTest(unittest.TestCase):
    def test_one_configured_url_selects_each_authenticated_operation(self):
        cfg = {"ingest_url": "https://dash.example/api/import?op=agent.ingest"}
        self.assertEqual(
            agent.machine_api_url(cfg, "agent.config"),
            "https://dash.example/api/import?op=agent.config",
        )
        self.assertEqual(
            agent.machine_api_url(cfg, "agent.release"),
            "https://dash.example/api/import?op=agent.release",
        )

    def test_notify_failure_is_non_fatal_with_the_machine_credential(self):
        cfg = {"instance_id": "notebook-1",
               "notify_url": "https://dash.example/api/notify-replies",
               "ingest_token": a_token()}
        with mock.patch.object(agent.requests, "post",
                               side_effect=RuntimeError("network")):
            agent.notify_new_replies(cfg)


class IdempotencyKeyTest(unittest.TestCase):
    def test_the_same_extraction_produces_the_same_key(self):
        _, _, first, _, _ = planned()
        _, _, second, _, _ = planned()
        self.assertEqual([c["idempotency_key"] for c in first],
                         [c["idempotency_key"] for c in second])

    def test_a_changed_milestone_produces_a_different_key(self):
        _, _, before, _, _ = planned()
        _, payload, _, _, source = planned()
        payload["leads"][0]["replied_at"] = "2026-07-09T10:00:00+00:00"
        after = agent.chunk_ingest_payload(payload, day="20260807")
        self.assertNotEqual(before[0]["idempotency_key"],
                            after[0]["idempotency_key"])

    def test_a_new_lead_produces_a_different_key(self):
        _, _, three, _, _ = planned(leads=3)
        _, _, four, _, _ = planned(leads=4)
        self.assertNotEqual(three[0]["idempotency_key"],
                            four[0]["idempotency_key"])

    def test_the_key_satisfies_the_endpoint_pattern(self):
        _, _, chunks, _, _ = planned(leads=200, messages=200)
        for chunk in chunks:
            self.assertRegex(chunk["idempotency_key"], agent.INGEST_KEY_RE)

    def test_the_date_component_separates_days(self):
        _, payload, _, _, _ = planned()
        self.assertNotEqual(agent.ingest_idempotency_key(payload, "20260807"),
                            agent.ingest_idempotency_key(payload, "20260808"))

    def test_the_key_is_not_part_of_its_own_digest(self):
        _, payload, _, _, _ = planned()
        with_key = dict(payload, idempotency_key="sync.20260807.deadbeef")
        self.assertEqual(agent.ingest_idempotency_key(with_key, "20260807"),
                         agent.ingest_idempotency_key(payload, "20260807"))


class ChunkingTest(unittest.TestCase):
    def test_a_small_extraction_is_one_chunk(self):
        _, _, chunks, problems, _ = planned()
        self.assertEqual(len(chunks), 1)
        self.assertEqual(problems, [])

    def test_an_empty_extraction_still_produces_one_batch(self):
        """A quiet notebook must not look like a dead one: the instance row and
        the sync_run row are written by a batch."""
        _, _, chunks, problems, _ = planned(leads=0, messages=0, steps=0)
        self.assertEqual(len(chunks), 1)
        self.assertEqual(problems, [])
        self.assertEqual(chunks[0]["leads"], [])

    def test_a_large_extraction_splits_and_loses_nothing(self):
        cfg, payload, chunks, problems, source = planned(leads=2500,
                                                         messages=1500,
                                                         campaigns=4)
        self.assertGreater(len(chunks), 1)
        self.assertEqual(problems, [])
        self.assertEqual(sum(len(c["leads"]) for c in chunks), 2500)
        self.assertEqual(sum(len(c["messages"]) for c in chunks), 1500)
        for chunk in chunks:
            self.assertEqual(len(chunk["campaigns"]), 4,
                             "every chunk carries the full campaign list")
            self.assertLessEqual(agent.ingest_chunk_bytes(chunk),
                                 agent.INGEST_MAX_BYTES)
        self.assertEqual(len({c["idempotency_key"] for c in chunks}), len(chunks))

    def test_fat_rows_split_by_bytes_not_only_by_count(self):
        """Two thousand leads are small; two thousand two-kilobyte message
        bodies are not. Row count alone would send a batch the endpoint 413s."""
        cfg, payload, chunks, problems, _ = planned(leads=1, messages=1200,
                                                    body="x" * 1900)
        self.assertEqual(problems, [])
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(agent.ingest_chunk_bytes(chunk),
                                 agent.INGEST_CHUNK_BYTES)

    def test_each_chunk_is_below_the_row_caps(self):
        _, _, chunks, _, _ = planned(leads=4000, messages=4000)
        for chunk in chunks:
            for name in ("campaigns",) + agent.INGEST_CHUNKABLE:
                self.assertLessEqual(len(chunk[name]),
                                     agent.INGEST_MAX_ROWS_PER_COLLECTION)


class ParityTest(unittest.TestCase):
    """Agreement first, then mutation — a checker that only ever says 'ok' is
    indistinguishable from one that says nothing."""

    def test_a_faithful_projection_has_no_problems(self):
        _, _, _, problems, _ = planned(leads=50, messages=40, campaigns=3)
        self.assertEqual(problems, [])

    def _mutate(self, mutate, leads=20, messages=10):
        cfg, payload, chunks, problems, source = planned(leads=leads,
                                                         messages=messages)
        cs, ls, ms, es, ss, demo = source
        self.assertEqual(problems, [], "the baseline must be clean")
        mutate(chunks, cs, ls, ms, es, ss, demo)
        return agent.verify_ingest_parity(chunks, cs, ls, ms, es, ss,
                                          demo["edu_map"], demo["job_map"])

    def test_a_dropped_lead_is_caught(self):
        problems = self._mutate(
            lambda chunks, cs, ls, ms, es, ss, demo: chunks[0]["leads"].pop())
        self.assertTrue(any("leads" in p for p in problems), problems)

    def test_a_dropped_message_is_caught(self):
        problems = self._mutate(
            lambda chunks, cs, ls, ms, es, ss, demo: chunks[0]["messages"].pop())
        self.assertTrue(any("messages" in p for p in problems), problems)

    def test_a_dropped_campaign_is_caught(self):
        problems = self._mutate(
            lambda chunks, cs, ls, ms, es, ss, demo: chunks[0]["campaigns"].pop())
        self.assertTrue(any("campaigns" in p for p in problems), problems)

    def test_a_changed_milestone_is_caught(self):
        def mutate(chunks, cs, ls, ms, es, ss, demo):
            chunks[0]["leads"][0]["replied_at"] = "2099-01-01T00:00:00+00:00"
        problems = self._mutate(mutate)
        self.assertTrue(any("replied_at" in p for p in problems), problems)

    def test_a_changed_step_counter_is_caught(self):
        def mutate(chunks, cs, ls, ms, es, ss, demo):
            chunks[0]["campaign_steps"][0]["sent_count"] += 1
        problems = self._mutate(mutate)
        self.assertTrue(any("sent_count" in p for p in problems), problems)

    def test_a_dropped_start_year_is_caught(self):
        """The years are merged from a separate map, not from the lead row, so
        they are the field most able to drift."""
        def mutate(chunks, cs, ls, ms, es, ss, demo):
            chunks[0]["leads"][0]["education_start_year"] = None
        problems = self._mutate(mutate)
        self.assertTrue(any("education_start_year" in p for p in problems),
                        problems)

    def test_a_duplicated_key_across_chunks_is_caught(self):
        cfg, payload, chunks, problems, source = planned(leads=2500)
        cs, ls, ms, es, ss, demo = source
        chunks[1]["idempotency_key"] = chunks[0]["idempotency_key"]
        problems = agent.verify_ingest_parity(chunks, cs, ls, ms, es, ss,
                                              demo["edu_map"], demo["job_map"])
        self.assertTrue(any("not unique" in p for p in problems), problems)

    def test_an_oversized_collection_is_caught(self):
        cfg, payload, chunks, problems, source = planned(leads=10)
        cs, ls, ms, es, ss, demo = source
        chunks[0]["leads"] = chunks[0]["leads"] * 600  # past the 5000-row cap
        problems = agent.verify_ingest_parity(chunks, cs, ls, ms, es, ss,
                                              demo["edu_map"], demo["job_map"])
        self.assertTrue(any("cap" in p for p in problems), problems)


class DeliveryTest(unittest.TestCase):
    def cfg(self, **extra):
        return dict({"instance_id": "nb", "instance_label": "Notebook",
                     "ingest_url": "https://dash.example/api/import?op=agent.ingest",
                     "ingest_token": a_token()}, **extra)

    def test_a_first_attempt_and_its_replay_present_the_same_key(self):
        """The graded property. The gateway answers 'accepted' then 'replay',
        and what makes the second answer possible is that the agent presented
        the identical key for the identical extraction."""
        cfg = self.cfg()
        _, _, chunks, problems, _ = planned(cfg)
        sent = []

        def post(url, headers=None, data=None, timeout=None):
            body = json.loads(data)
            sent.append(body["idempotency_key"])
            if len(sent) == 1:
                return Answer(200, {"ok": True, "replayed": False,
                                    "batch_id": None, "rows_written": 7})
            return Answer(200, {"ok": True, "replayed": True,
                                "batch_id": "b-1", "rows_written": 7})

        with mock.patch.object(agent.requests, "post", side_effect=post):
            first_ok, _ = agent.push_ingest(cfg, chunks, problems)
            # A second sync over an unchanged notebook: re-planned from scratch,
            # not re-using the object, so the key survives a round trip through
            # the whole build.
            _, _, again, again_problems, _ = planned(cfg)
            second_ok, _ = agent.push_ingest(cfg, again, again_problems)

        self.assertTrue(first_ok)
        self.assertTrue(second_ok)
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[0], sent[1])

    def test_the_credential_travels_as_a_bearer_token_and_nowhere_else(self):
        cfg = self.cfg()
        _, _, chunks, problems, _ = planned(cfg)
        seen = {}

        def post(url, headers=None, data=None, timeout=None):
            seen["headers"] = headers
            seen["body"] = data.decode("utf-8")
            return Answer()

        with mock.patch.object(agent.requests, "post", side_effect=post):
            agent.push_ingest(cfg, chunks, problems)
        self.assertEqual(seen["headers"]["Authorization"],
                         f"Bearer {cfg['ingest_token']}")
        self.assertNotIn(cfg["ingest_token"].rsplit(".", 1)[1], seen["body"])

    def test_a_dark_deployment_answering_503_is_a_note_not_a_crash(self):
        cfg = self.cfg()
        _, _, chunks, problems, _ = planned(cfg)
        with mock.patch.object(agent.requests, "post",
                               return_value=Answer(503, {"error": "not configured"})):
            with mock.patch.object(agent.time, "sleep"):
                ok, note = agent.push_ingest(cfg, chunks, problems)
        self.assertFalse(ok)
        self.assertIn("503", note)

    def test_a_401_is_not_retried(self):
        """A revoked or mistyped credential is an answer, not a blip. Retrying
        it only delays the log line that explains the run."""
        cfg = self.cfg()
        _, _, chunks, problems, _ = planned(cfg)
        with mock.patch.object(agent.requests, "post",
                               return_value=Answer(401, {"error": "Unauthorized"})) as post:
            ok, note = agent.push_ingest(cfg, chunks, problems)
        self.assertFalse(ok)
        self.assertEqual(post.call_count, 1)

    def test_a_500_is_retried_then_reported(self):
        cfg = self.cfg()
        _, _, chunks, problems, _ = planned(cfg)
        with mock.patch.object(agent.requests, "post",
                               return_value=Answer(500, {})) as post:
            with mock.patch.object(agent.time, "sleep"):
                ok, note = agent.push_ingest(cfg, chunks, problems)
        self.assertFalse(ok)
        self.assertEqual(post.call_count, 3)

    def test_a_missing_url_or_token_is_refused_before_any_request(self):
        _, _, chunks, problems, _ = planned()
        for cfg in (self.cfg(ingest_url=""), self.cfg(ingest_token="")):
            with mock.patch.object(agent.requests, "post") as post:
                ok, note = agent.push_ingest(cfg, chunks, problems)
            self.assertFalse(ok)
            self.assertIn("not configured", note)
            post.assert_not_called()

    def test_a_malformed_token_is_refused_before_any_request(self):
        cfg = self.cfg(ingest_token="lha.not-a-uuid.short")
        _, _, chunks, problems, _ = planned(cfg)
        with mock.patch.object(agent.requests, "post") as post:
            ok, note = agent.push_ingest(cfg, chunks, problems)
        self.assertFalse(ok)
        self.assertIn("malformed", note)
        post.assert_not_called()

    def test_a_parity_problem_refuses_the_delivery(self):
        """A batch known to disagree with its own extraction must not reach the
        only store there is: a missing run is visible, a wrong one is not."""
        cfg = self.cfg()
        _, _, chunks, _, _ = planned(cfg)
        with mock.patch.object(agent.requests, "post") as post:
            ok, note = agent.push_ingest(cfg, chunks,
                                         ["leads: 3 sent vs 4 extracted"])
        self.assertFalse(ok)
        self.assertIn("parity", note)
        post.assert_not_called()

    def test_a_partial_failure_reports_where_it_stopped(self):
        cfg = self.cfg()
        _, _, chunks, problems, _ = planned(cfg, leads=2500)
        self.assertGreater(len(chunks), 1)
        calls = []

        def post(url, headers=None, data=None, timeout=None):
            calls.append(1)
            return Answer() if len(calls) == 1 else Answer(400, {"error": "bad"})

        with mock.patch.object(agent.requests, "post", side_effect=post):
            ok, note = agent.push_ingest(cfg, chunks, problems)
        self.assertFalse(ok)
        self.assertIn(f"2/{len(chunks)}", note)

    def test_an_inconsistent_answer_is_flagged(self):
        """`replayed` and a non-NULL `batch_id` must agree — a first attempt's
        own batch row is written last and has no id to report."""
        cfg = self.cfg()
        _, _, chunks, problems, _ = planned(cfg)
        with mock.patch.object(agent.requests, "post",
                               return_value=Answer(200, {"ok": True,
                                                         "replayed": True,
                                                         "batch_id": None})):
            with mock.patch("builtins.print") as printed:
                ok, _ = agent.push_ingest(cfg, chunks, problems)
        self.assertTrue(ok)
        self.assertTrue(any("inconsistent" in str(c) for c in printed.call_args_list))


class DryRunTest(unittest.TestCase):
    def render(self, cfg, chunks, problems):
        lines = []
        with mock.patch("builtins.print", side_effect=lambda *a, **k:
                        lines.append(" ".join(str(x) for x in a))):
            agent.print_ingest_dry_run(cfg, chunks, problems)
        return "\n".join(lines)

    def test_it_prints_the_real_keys_and_sends_nothing(self):
        cfg = {"instance_id": "nb",
               "ingest_url": "https://dash.example/api/import?op=agent.ingest",
               "ingest_token": a_token()}
        _, _, chunks, problems, _ = planned(cfg, leads=2500)
        with mock.patch.object(agent.requests, "post") as post:
            out = self.render(cfg, chunks, problems)
        post.assert_not_called()
        for chunk in chunks:
            self.assertIn(chunk["idempotency_key"], out)
        self.assertIn("nothing sent", out)
        self.assertIn("parity      ok", out)

    def test_it_names_the_credential_and_never_the_secret(self):
        token = a_token()
        cfg = {"instance_id": "nb", "ingest_url": "https://dash.example/x",
               "ingest_token": token}
        _, _, chunks, problems, _ = planned(cfg)
        out = self.render(cfg, chunks, problems)
        self.assertIn("3f1a6c52-9b0e-4d7a-8c31-2e5f7a9d0b64", out)
        self.assertNotIn(token.rsplit(".", 1)[1], out)

    def test_it_says_a_replay_is_not_knowable_from_a_dry_run(self):
        cfg = {"instance_id": "nb", "ingest_url": "https://x",
               "ingest_token": a_token()}
        _, _, chunks, problems, _ = planned(cfg)
        out = self.render(cfg, chunks, problems)
        self.assertIn("replay", out)
        self.assertIn("cannot be", out)

    def test_it_reports_parity_problems_as_a_refusal(self):
        cfg = {"instance_id": "nb", "ingest_url": "https://x",
               "ingest_token": a_token()}
        _, _, chunks, _, _ = planned(cfg)
        out = self.render(cfg, chunks, ["leads: 3 sent vs 4 extracted"])
        self.assertIn("PROBLEM", out)
        self.assertIn("refuse to deliver", out)

    def test_it_prints_the_line_the_installer_matches(self):
        """`installer/install.py` refuses a notebook whose dry run lacks this
        exact line, so it survives the mode it names being retired."""
        cfg = {"instance_id": "nb", "ingest_url": "https://x",
               "ingest_token": a_token()}
        _, _, chunks, problems, _ = planned(cfg)
        out = self.render(cfg, chunks, problems)
        self.assertIn("ingest gateway — mode 'only', nothing sent", out)
        self.assertNotIn("'off'", out)

    def test_an_unset_token_is_named_rather_than_crashed_on(self):
        cfg = {"instance_id": "nb"}
        _, _, chunks, problems, _ = planned(cfg)
        out = self.render(cfg, chunks, problems)
        self.assertIn("ingest_token is not set", out)
        self.assertIn("ingest_url is not set", out)


class SwallowTest(unittest.TestCase):
    """The swallow starts at the projection, not at the POST.

    `push_ingest` never raises, but the build and the chunking that feed it are
    ordinary code — a mapping producing a row shape nobody expected is the
    realistic failure — and an exception escaping THEM would end the run in a
    traceback instead of a line that explains it."""

    def cfg(self):
        return {"instance_id": "nb", "ingest_url": "https://dash.example/x",
                "ingest_token": a_token()}

    def test_a_broken_projection_is_a_note_not_an_exception(self):
        cs, ls, ms, ss, demo = extraction(leads=3)
        del ls[0]["profile_url"]  # the shape the projection assumes
        with mock.patch.object(agent.requests, "post") as post:
            ok, note = agent.run_ingest_transport(self.cfg(), cs, ls, ms,
                                                  [], ss, demo, "ok", "")
        self.assertFalse(ok)
        self.assertIn("transport error", note)
        post.assert_not_called()

    def test_a_broken_projection_fails_the_sync_with_its_note(self):
        """The projection is made to raise directly: the claim is that a fault
        there reaches cron as an explained non-zero exit, never a traceback."""
        cs, ls, ms, ss, demo = extraction(leads=3)
        with mock.patch.object(agent, "load_config", return_value=self.cfg()), \
                mock.patch.object(agent, "apply_remote_config", lambda c: c), \
                mock.patch.object(agent, "self_update", return_value=False), \
                mock.patch.object(agent, "extract_local",
                                  return_value=(cs, ls, ms, ss, {}, demo)), \
                mock.patch.object(agent, "notify_new_replies") as notified, \
                mock.patch.object(agent, "build_ingest_payload",
                                  side_effect=TypeError("row shape changed")), \
                mock.patch.object(agent.requests, "post") as post, \
                mock.patch("builtins.print"), \
                self.assertRaises(SystemExit) as raised:
            agent.cmd_sync(mock.Mock(dry_run=False))
        self.assertIn("transport error", str(raised.exception))
        post.assert_not_called()
        notified.assert_not_called()

    def test_a_broken_preview_does_not_take_the_dry_run_with_it(self):
        cs, ls, ms, ss, demo = extraction(leads=3)
        del ls[0]["profile_url"]
        lines = []
        with mock.patch("builtins.print",
                        side_effect=lambda *a, **k: lines.append(str(a))):
            agent.preview_ingest_transport(self.cfg(), cs, ls, ms, [],
                                           ss, demo, "ok", "")
        self.assertTrue(any("preview failed" in line for line in lines), lines)


class DedupeTest(unittest.TestCase):
    def test_dedupe_collapses_the_unique_keys(self):
        cs, ls, ms, ss, demo = extraction(messages=4)
        doubled = ms + copy.deepcopy(ms)
        self.assertEqual(len(agent.dedupe_messages(doubled)), len(ms))
        events = agent.derive_events("nb", ls)
        self.assertEqual(len(agent.dedupe_events(events + copy.deepcopy(events))),
                         len(agent.dedupe_events(events)))

    def test_the_payload_is_built_from_the_deduped_lists(self):
        """Parity would still pass if the payload and the check deduped
        separately. They must be handed the same list."""
        cs, ls, ms, ss, demo = extraction(messages=4)
        sent = agent.dedupe_messages(ms + copy.deepcopy(ms))
        payload = agent.build_ingest_payload({"instance_id": "nb"}, cs, ls, sent,
                                             [], ss, demo, "ok", "")
        self.assertEqual(len(payload["messages"]), len(sent))


class LoadConfigTest(unittest.TestCase):
    """`load_config` is the first statement of every command, so what it demands
    decides which notebooks can run at all. It demands a machine credential and
    nothing else — and must never refuse a config over a key it no longer reads,
    because every notebook that self-updates into 1.27.0 still has them."""

    def load(self, cfg):
        lines = []
        with mock.patch.object(agent.os.path, "exists", return_value=True), \
                mock.patch("builtins.open", mock.mock_open(read_data="{}")), \
                mock.patch.object(agent.yaml, "safe_load", return_value=cfg), \
                mock.patch("builtins.print",
                           side_effect=lambda *a, **k: lines.append(
                               " ".join(str(part) for part in a))):
            loaded = agent.load_config()
        return loaded, lines

    def test_a_machine_notebook_loads_silently(self):
        loaded, lines = self.load(machine_cfg())
        self.assertEqual(loaded["instance_id"], "nb")
        self.assertEqual(lines, [])

    def test_a_supabase_only_notebook_is_refused(self):
        with self.assertRaises(SystemExit) as raised:
            self.load({"instance_id": "nb", **SUPABASE_CFG})
        message = str(raised.exception)
        self.assertIn("ingest_url", message)
        self.assertIn("lha.", message)
        self.assertNotIn("supabase", message.lower())

    def test_leftover_supabase_keys_beside_a_credential_load_and_are_named(self):
        loaded, lines = self.load(machine_cfg(**SUPABASE_CFG))
        self.assertEqual(loaded["instance_id"], "nb")
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("supabase_url", lines[0])
        self.assertIn("supabase_service_key", lines[0])
        self.assertIn("delete", lines[0])

    def test_ingest_mode_never_refuses_a_config(self):
        """`only` is what the installer writes, so it is silent. Anything else
        reads as a choice the agent no longer honours, so it is named once."""
        loaded, lines = self.load(machine_cfg(ingest_mode="only"))
        self.assertEqual(lines, [])
        for flag in ("off", "shadow", "dual", "typo", " DUAL "):
            loaded, lines = self.load(machine_cfg(ingest_mode=flag))
            self.assertEqual(loaded["instance_id"], "nb")
            self.assertEqual(len(lines), 1, (flag, lines))
            self.assertIn("ignored", lines[0])

    def test_every_retired_key_at_once_is_two_lines_not_a_refusal(self):
        loaded, lines = self.load(machine_cfg(ingest_mode="dual", **SUPABASE_CFG))
        self.assertEqual(loaded["ingest_mode"], "dual")  # left in place, unread
        self.assertEqual(len(lines), 2, lines)

    def test_a_notebook_with_no_credential_is_refused(self):
        with self.assertRaises(SystemExit) as raised:
            self.load({"instance_id": "nb"})
        self.assertIn("no machine ingest credential", str(raised.exception))

    def test_instance_id_is_still_required(self):
        cfg = machine_cfg()
        cfg.pop("instance_id")
        with self.assertRaises(SystemExit) as raised:
            self.load(cfg)
        self.assertIn("instance_id", str(raised.exception))

    def test_an_empty_file_is_refused_legibly(self):
        with self.assertRaises(SystemExit) as raised:
            self.load(None)
        self.assertIn("instance_id", str(raised.exception))

    def test_a_placeholder_token_is_not_a_credential(self):
        """The shape is part of the question. `ingest_token: "paste-it-here"`
        is a notebook that can reach nothing, and accepting it would move the
        failure from a legible exit to a failed request on every run."""
        for extra in ({}, SUPABASE_CFG):
            with self.assertRaises(SystemExit):
                self.load({"instance_id": "nb", "ingest_url": "https://dash/x",
                           "ingest_token": "paste-it-here", **extra})


class MachineOnlyWiringTest(unittest.TestCase):
    """`sync` end to end with the network replaced.

    Asserted on what was observed — whether a request went out, what the
    process exit was — because the claim is about behaviour every notebook
    depends on, not about a return value."""

    def run_sync(self, post=None, extract=None, **extra):
        cfg = machine_cfg(instance_label="Notebook", **extra)
        cs, ls, ms, ss, demo = extraction(leads=5, messages=4)
        owner = {"account_name": "Ivan", "account_avatar": "https://cdn/a.jpg"}
        lines = []
        with mock.patch.object(agent, "load_config", return_value=cfg), \
                mock.patch.object(agent, "apply_remote_config", lambda c: c), \
                mock.patch.object(agent, "self_update", return_value=False), \
                mock.patch.object(
                    agent, "extract_local",
                    side_effect=extract,
                    **({} if extract else
                       {"return_value": (cs, ls, ms, ss, owner, demo)})), \
                mock.patch.object(agent, "notify_new_replies") as notified, \
                mock.patch.object(agent.time, "sleep"), \
                mock.patch.object(agent.requests, "get") as got, \
                mock.patch("builtins.print",
                           side_effect=lambda *a, **k: lines.append(" ".join(
                               str(part) for part in a))), \
                mock.patch.object(
                    agent.requests, "post",
                    side_effect=post or (lambda *a, **k: Answer())) as posted:
            try:
                agent.cmd_sync(mock.Mock(dry_run=False))
                exit_code = None
            except SystemExit as raised:
                exit_code = str(raised.code)
        return got, posted, notified, exit_code, lines

    def test_it_delivers(self):
        got, posted, notified, exit_code, lines = self.run_sync()
        self.assertEqual(posted.call_count, 1)
        self.assertIn("op=agent.ingest", posted.call_args[0][0])
        self.assertIsNone(exit_code)
        self.assertTrue(notified.called)
        self.assertTrue(any("sync ok" in line for line in lines), lines)

    def test_the_batch_carries_the_heartbeat_and_the_extracted_owner(self):
        """There is no `instances` PATCH on this path, so the instance row's
        label, avatar and last_sync_at have to travel inside the payload — the
        gateway's upsert stamps `last_sync_at = now()` and COALESCEs the rest."""
        sent = []
        self.run_sync(post=lambda *a, **k: sent.append(k["data"]) or Answer())
        payload = json.loads(sent[0])
        self.assertEqual(payload["instance_id"], "nb")
        self.assertEqual(payload["instance"]["label"], "Notebook")
        self.assertEqual(payload["instance"]["account_name"], "Ivan")
        self.assertEqual(payload["instance"]["account_avatar"],
                         "https://cdn/a.jpg")
        self.assertEqual(payload["sync_run"]["status"], "ok")
        self.assertEqual(payload["agent_version"], agent.AGENT_VERSION)

    def test_a_delivery_failure_fails_the_run(self):
        """Nothing was written anywhere, so cron must not be told the notebook
        synced."""
        _, posted, notified, exit_code, _ = self.run_sync(
            post=lambda *a, **k: Answer(401, {"error": "revoked"}))
        self.assertTrue(posted.called)
        self.assertIsNotNone(exit_code)
        self.assertIn("sync failed", exit_code)
        notified.assert_not_called()

    def test_a_gateway_that_raises_also_fails_the_run(self):
        def explode(*a, **k):
            raise RuntimeError("gateway is on fire")

        _, _, _, exit_code, _ = self.run_sync(post=explode)
        self.assertIn("sync failed", exit_code or "")

    def test_a_parity_problem_refuses_to_deliver_and_fails_the_run(self):
        with mock.patch.object(agent, "verify_ingest_parity",
                               return_value=["leads: a row went missing"]):
            _, posted, _, exit_code, _ = self.run_sync()
        posted.assert_not_called()
        self.assertIn("parity", exit_code or "")

    def test_an_extraction_failure_fails_the_run_without_sending(self):
        def boom(*a, **k):
            raise sqlite_error()

        _, posted, _, exit_code, _ = self.run_sync(extract=boom)
        posted.assert_not_called()
        self.assertIn("extraction", exit_code or "")

    def test_sync_photos_prints_one_notice_and_touches_no_network(self):
        got, posted, _, exit_code, lines = self.run_sync(sync_photos=True)
        self.assertIsNone(exit_code)
        notices = [line for line in lines if line.startswith("photo sync:")]
        self.assertEqual(len(notices), 1, lines)
        self.assertIn("not available", notices[0])
        got.assert_not_called()
        self.assertEqual(posted.call_count, 1)  # the batch, nothing else

    def test_no_notice_without_sync_photos(self):
        _, _, _, _, lines = self.run_sync()
        self.assertFalse(any(line.startswith("photo sync:") for line in lines))

    def test_retired_keys_do_not_change_the_run(self):
        """A 1.26.0 config.yaml, unedited: whatever `ingest_mode` says and
        whichever Supabase keys linger, the run is one gateway delivery."""
        for flag in ("off", "shadow", "dual", "only", "typo"):
            got, posted, notified, exit_code, lines = self.run_sync(
                ingest_mode=flag, sync_photos=True, **SUPABASE_CFG)
            self.assertIsNone(exit_code, flag)
            self.assertEqual(posted.call_count, 1, flag)
            self.assertIn("op=agent.ingest", posted.call_args[0][0], flag)
            got.assert_not_called()
            self.assertTrue(notified.called, flag)

    def test_the_removed_surface_is_gone(self):
        for name in ("Supabase", "supabase_configured", "resolve_ingest_mode",
                     "INGEST_MODES", "sync_photos", "agent_photo_request",
                     "cmd_annotate", "build_year_updates"):
            self.assertFalse(hasattr(agent, name), name)

    def test_a_dry_run_on_this_path_sends_nothing(self):
        cfg = machine_cfg()
        cs, ls, ms, ss, demo = extraction(leads=3)
        with mock.patch.object(agent, "load_config", return_value=cfg), \
                mock.patch.object(agent, "apply_remote_config", lambda c: c), \
                mock.patch.object(agent, "self_update") as updated, \
                mock.patch.object(agent, "extract_local",
                                  return_value=(cs, ls, ms, ss, {}, demo)), \
                mock.patch.object(agent.requests, "post") as posted, \
                mock.patch("builtins.print"):
            agent.cmd_sync(mock.Mock(dry_run=True))
        posted.assert_not_called()
        updated.assert_not_called()


def sqlite_error():
    import sqlite3
    return sqlite3.DatabaseError("lh.db is locked")


class CommandTest(unittest.TestCase):
    """`ingest-csv` delivers through the gateway; `annotate` is gone, because
    the ingest contract carries no annotations."""

    def test_ingest_csv_delivers_through_the_gateway(self):
        import tempfile
        csv_text = ("Profile Url,Full Name,Company,Invited\n"
                    "https://www.linkedin.com/in/a,Ann,Acme,2026-07-01\n"
                    "https://www.linkedin.com/in/b,Bob,Beta,2026-07-02\n")
        sent = []
        with tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False,
                                         encoding="utf-8") as f:
            f.write(csv_text)
            path = f.name
        try:
            args = mock.Mock(file=path, campaign="SaaS Founders", kind="queue")
            with mock.patch.object(agent, "load_config",
                                   return_value=machine_cfg()), \
                    mock.patch.object(
                        agent.requests, "post",
                        side_effect=lambda *a, **k: sent.append(k["data"])
                        or Answer()), \
                    mock.patch("builtins.print"):
                agent.cmd_ingest_csv(args)
        finally:
            os.unlink(path)
        self.assertEqual(len(sent), 1)
        payload = json.loads(sent[0])
        self.assertEqual(len(payload["leads"]), 2)
        self.assertEqual(len(payload["campaigns"]), 1)
        self.assertEqual(payload["campaigns"][0]["name"], "SaaS Founders")
        # The events derived from the CSV milestones travel with it, and the
        # collections a CSV cannot carry are empty rather than absent.
        self.assertTrue(payload["events"])
        self.assertEqual(payload["messages"], [])
        self.assertEqual(payload["campaign_steps"], [])
        # Same key rule as `sync`, so re-importing the same file is a replay.
        self.assertTrue(payload["idempotency_key"].startswith("sync."))

    def test_ingest_csv_that_cannot_be_delivered_exits_non_zero(self):
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False,
                                         encoding="utf-8") as f:
            f.write("Profile Url\nhttps://www.linkedin.com/in/a\n")
            path = f.name
        try:
            args = mock.Mock(file=path, campaign="X", kind="queue")
            with mock.patch.object(agent, "load_config",
                                   return_value=machine_cfg()), \
                    mock.patch.object(agent.time, "sleep"), \
                    mock.patch.object(agent.requests, "post",
                                      side_effect=lambda *a, **k: Answer(401)), \
                    mock.patch("builtins.print"), \
                    self.assertRaises(SystemExit) as raised:
                agent.cmd_ingest_csv(args)
        finally:
            os.unlink(path)
        self.assertIn("ingest-csv failed", str(raised.exception))

    def test_the_annotate_command_no_longer_exists(self):
        with mock.patch.object(sys, "argv", ["agent.py", "annotate", "Template B"]), \
                mock.patch("sys.stderr", io.StringIO()), \
                self.assertRaises(SystemExit) as raised:
            agent.main()
        self.assertEqual(raised.exception.code, 2)


# ------------------------------------------------- LH2 chat store extraction

# The legacy action-log tables, created EMPTY. Present so a fallback test proves
# the fallback ran (source "legacy action_results", zero rows) rather than proving
# the legacy query also blew up on a database that never had its tables.
LEGACY_MESSAGE_TABLES = """
CREATE TABLE action_result_messages (action_result_id INTEGER, message_id INTEGER, type TEXT);
CREATE TABLE action_results (id INTEGER PRIMARY KEY, action_version_id INTEGER, person_id INTEGER, created_at TEXT);
CREATE TABLE action_versions (id INTEGER PRIMARY KEY, action_id INTEGER, config_id INTEGER);
CREATE TABLE action_configs (id INTEGER PRIMARY KEY, actionType TEXT);
"""

OWN = 231          # the SDR's own person, in every chat
ALICE, BOB = 501, 502


def chat_db(participant_fk="chat_participant_id", message_fk="message_id",
            chat_tables=True, own_in_every_chat=True, link_extra=""):
    """An in-memory lh.db with the 2.130.x chat store as probed on a notebook.

    The link table's FK column names are parameters, because they are exactly
    what varies between builds and what `chat_store_profile` has to resolve."""
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.executescript(LEGACY_MESSAGE_TABLES + """
        CREATE TABLE person_external_ids (person_id INTEGER, external_id TEXT, type_group TEXT);
        CREATE TABLE actions (id INTEGER PRIMARY KEY, campaign_id INTEGER);
        CREATE TABLE action_target_people (action_id INTEGER, person_id INTEGER, created_at TEXT);
        CREATE TABLE messages (id INTEGER PRIMARY KEY, type TEXT, subject TEXT,
                               message_text TEXT, attachments_count INTEGER,
                               send_at TEXT, original_message_id INTEGER, created_at TEXT);
        CREATE TABLE message_external_ids (message_id INTEGER, external_id TEXT);
    """)
    con.executemany("INSERT INTO person_external_ids VALUES (?,?,?)", [
        (OWN, "me-sdr", "public"),
        # The human slug is inserted first and the opaque AC id second, so a
        # query that lost the one-slug-per-person dedup shows up as the AC id.
        (ALICE, "alice-a", "public"), (ALICE, "ACfake001", "public"),
        (BOB, "bob-b", "public"),
    ])
    con.executemany("INSERT INTO actions VALUES (?,?)", [(1, 7), (2, 9), (3, 11)])
    con.executemany("INSERT INTO action_target_people VALUES (?,?,?)", [
        (1, ALICE, "2026-08-01T00:00:00Z"),   # older campaign 7
        (2, ALICE, "2026-08-20T00:00:00Z"),   # latest campaign 9
        (3, BOB, "2026-08-05T00:00:00Z"),     # campaign 11
    ])
    con.executemany(
        "INSERT INTO messages (id, type, message_text, send_at, created_at) "
        "VALUES (?,?,?,?,?)", [
            (100, "DEFAULT", "Hi Alice", "2026-09-01T10:00:00Z", "2026-09-07T00:00:00Z"),
            (101, "MEMBER_TO_MEMBER", "Hello back", "2026-09-02T10:00:00Z", "2026-09-07T00:00:00Z"),
            (102, "RECALLED", "unsent text", "2026-09-03T10:00:00Z", "2026-09-07T00:00:00Z"),
            (103, "DEFAULT", "Hi Bob", "2026-09-04T10:00:00Z", "2026-09-07T00:00:00Z"),
        ])
    con.execute("INSERT INTO message_external_ids VALUES (?,?)",
                (101, "2-abc=="))
    if not chat_tables:
        return con
    con.executescript(f"""
        CREATE TABLE chats (id INTEGER PRIMARY KEY, type TEXT, platform TEXT);
        CREATE TABLE chat_participants (id INTEGER PRIMARY KEY, chat_id INTEGER, person_id INTEGER);
        CREATE TABLE participant_messages (id INTEGER PRIMARY KEY,
            {participant_fk} INTEGER, {message_fk} INTEGER{link_extra});
        CREATE TABLE chat_meta (chat_id INTEGER, unread INTEGER);
    """)
    con.executemany("INSERT INTO chats VALUES (?,?,?)", [
        (1, "one-to-one", "linkedin"), (2, "one-to-one", "linkedin")])
    second_owner = OWN if own_in_every_chat else 999
    con.executemany("INSERT INTO chat_participants VALUES (?,?,?)", [
        (10, 1, OWN), (11, 1, ALICE),
        (12, 2, second_owner), (13, 2, BOB)])
    con.executemany(
        f"INSERT INTO participant_messages (id, {participant_fk}, {message_fk}) "
        "VALUES (?,?,?)", [
            (1000, 10, 100),   # own -> Alice
            (1001, 11, 101),   # Alice -> own, has a LinkedIn id
            (1002, 11, 102),   # Alice -> own, recalled
            (1003, 12, 103),   # own -> Bob
        ])
    return con


def with_mini_profiles(con, rows):
    con.execute("CREATE TABLE person_original_mini_profile "
                "(person_id INTEGER, full_name TEXT, headline TEXT)")
    con.executemany("INSERT INTO person_original_mini_profile VALUES (?,?,?)", rows)
    return con


class ChatContactsTest(unittest.TestCase):
    """Names for threads whose person has no lead (gateway step 022). The chat
    store has no names of its own; the mini profile LH2 keeps per person does."""

    ALICE_URL = agent.LINKEDIN_IN_PREFIX + "alice-a"
    BOB_URL = agent.LINKEDIN_IN_PREFIX + "bob-b"

    def test_names_the_partner_of_every_synced_thread_by_its_one_slug(self):
        con = with_mini_profiles(chat_db(), [
            (ALICE, "Alice Old", "Old title"), (ALICE, "Alice Able", "  CTO  "),
            (BOB, "Bob Baker", None), (OWN, "Me Myself", "SDR")])
        rows = agent.extract_chat_contacts(con, "nb", OWN, {self.ALICE_URL, self.BOB_URL})
        by_url = {r["profile_url"]: r for r in rows}
        # Keyed on the human slug, never the opaque AC id; the newest mini
        # profile wins; the SDR is never their own contact.
        self.assertEqual(set(by_url), {self.ALICE_URL, self.BOB_URL})
        self.assertEqual(by_url[self.ALICE_URL]["full_name"], "Alice Able")
        self.assertEqual(by_url[self.ALICE_URL]["headline"], "CTO")
        self.assertIsNone(by_url[self.BOB_URL]["headline"])

    def test_only_threads_this_sync_delivers_and_only_real_names(self):
        con = with_mini_profiles(chat_db(), [(ALICE, "Alice Able", "CTO"), (BOB, "   ", "x")])
        self.assertEqual([r["profile_url"] for r in
                          agent.extract_chat_contacts(con, "nb", OWN, {self.ALICE_URL})],
                         [self.ALICE_URL])
        self.assertEqual(agent.extract_chat_contacts(con, "nb", OWN, {self.BOB_URL}), [])
        self.assertEqual(agent.extract_chat_contacts(con, "nb", None, {self.ALICE_URL}), [])

    def test_a_build_without_mini_profiles_syncs_with_no_names(self):
        # chat_db() has no person_original_mini_profile table.
        with contextlib.redirect_stdout(io.StringIO()) as out:
            rows = agent.extract_chat_contacts(chat_db(), "nb", OWN, {self.ALICE_URL})
        self.assertEqual(rows, [])
        self.assertIn("contact names skipped", out.getvalue())

    def test_contacts_are_delivered_and_checked_for_parity(self):
        _, payload, chunks, problems, (cs, ls, ms, es, ss, demo) = planned(contacts=2)
        self.assertEqual(problems, [])
        self.assertEqual([c["full_name"] for c in payload["contacts"]], ["Partner 0", "Partner 1"])
        sent = [row for chunk in chunks for row in chunk["contacts"]]
        self.assertEqual(len(sent), 2)
        # A contact lost between projection and chunks refuses the delivery.
        chunks[0]["contacts"] = chunks[0]["contacts"][:1]
        lost = agent.verify_ingest_parity(chunks, cs, ls, ms, es, ss, demo["edu_map"],
                                          demo["job_map"], demo["contacts"])
        self.assertTrue(any("contacts" in p for p in lost), lost)
        # And a changed name is caught as a value difference.
        chunks[0]["contacts"] = [dict(payload["contacts"][0], full_name="Someone else")]
        changed = agent.verify_ingest_parity(chunks, cs, ls, ms, es, ss, demo["edu_map"],
                                             demo["job_map"], demo["contacts"])
        self.assertTrue(any("full_name" in p for p in changed), changed)


class ChatStoreExtractionTest(unittest.TestCase):
    """The chat store is the real conversation source; the action log was only
    ever a shadow of it. These tests pin the three things a wrong extraction
    would get wrong SILENTLY: who sent a message, whose thread it is, and which
    message it is."""

    def rows_by_body(self, rows):
        return {r["body"]: r for r in rows}

    def extract(self, con, excluded=()):
        profile = agent.chat_store_profile(con)
        self.assertIsNotNone(profile)
        own = agent.own_person_id(con)
        return agent.extract_chat_messages(con, "nb", profile, own, excluded)

    def test_profile_resolves_the_link_columns_by_name(self):
        for participant_fk, message_fk in (("chat_participant_id", "message_id"),
                                           ("participant_id", "msg_message_id")):
            con = chat_db(participant_fk=participant_fk, message_fk=message_fk)
            self.assertEqual(agent.chat_store_profile(con),
                             {"participant_fk": participant_fk,
                              "message_fk": message_fk})
            con.close()

    def test_profile_is_none_when_the_link_columns_are_ambiguous(self):
        """Two plausible participant columns is not a guess we are entitled to
        make: the fallback source is correct, a wrong FK is not."""
        con = chat_db(link_extra=", reply_to_participant_id INTEGER")
        self.assertIsNone(agent.chat_store_profile(con))
        con.close()

    def test_direction_follows_the_owning_participant(self):
        con = chat_db()
        rows = self.rows_by_body(self.extract(con))
        self.assertEqual(rows["Hi Alice"]["direction"], "out")
        self.assertEqual(rows["Hello back"]["direction"], "in")
        self.assertEqual(rows["Hi Bob"]["direction"], "out")
        con.close()

    def test_thread_is_the_other_participants_deduped_slug(self):
        con = chat_db()
        rows = self.rows_by_body(self.extract(con))
        # Never the SDR's own slug, and never the opaque AC id.
        self.assertEqual(rows["Hi Alice"]["profile_url"],
                         "https://www.linkedin.com/in/alice-a")
        self.assertEqual(rows["Hello back"]["profile_url"],
                         "https://www.linkedin.com/in/alice-a")
        self.assertEqual(rows["Hi Bob"]["profile_url"],
                         "https://www.linkedin.com/in/bob-b")
        con.close()

    def test_external_id_prefers_the_linkedin_id_over_the_local_one(self):
        con = chat_db()
        rows = self.rows_by_body(self.extract(con))
        self.assertEqual(rows["Hello back"]["external_id"], "li:2-abc==")
        self.assertEqual(rows["Hi Alice"]["external_id"], "lh:100")
        con.close()

    def test_recalled_message_keeps_the_row_and_drops_the_body(self):
        con = chat_db()
        recalled = [r for r in self.extract(con) if r["message_type"] == "RECALLED"]
        self.assertEqual(len(recalled), 1)
        self.assertIsNone(recalled[0]["body"])
        self.assertEqual(recalled[0]["content_hash"], agent.content_hash(None))
        self.assertEqual(recalled[0]["sent_at"], agent.iso("2026-09-03T10:00:00Z"))
        con.close()

    def test_real_send_time_and_platform_are_carried(self):
        con = chat_db()
        rows = self.rows_by_body(self.extract(con))
        # The real LinkedIn send time, not LH2's created_at (2026-09-07).
        self.assertTrue(rows["Hi Alice"]["sent_at"].startswith("2026-09-01T10:00"))
        self.assertEqual(rows["Hi Alice"]["platform"], "linkedin")
        con.close()

    def test_unknown_platform_is_sent_as_null(self):
        con = chat_db()
        con.execute("UPDATE chats SET platform = 'whatsapp' WHERE id = 1")
        rows = self.rows_by_body(self.extract(con))
        self.assertIsNone(rows["Hi Alice"]["platform"])
        self.assertEqual(rows["Hi Bob"]["platform"], "linkedin")
        con.close()

    def test_campaign_attribution_takes_the_latest_campaign(self):
        con = chat_db()
        rows = self.rows_by_body(self.extract(con))
        self.assertEqual(rows["Hi Alice"]["campaign_id"], "nb:9")
        self.assertEqual(rows["Hi Bob"]["campaign_id"], "nb:11")
        con.close()

    def test_an_excluded_campaign_is_never_assigned_but_keeps_the_message(self):
        """Attribution is a heuristic, so an exclusion must cost the label, not
        the conversation: the row falls back to the next-latest allowed campaign,
        and a person with nothing left simply carries no campaign."""
        con = chat_db()
        rows = self.rows_by_body(self.extract(con, excluded=("9",)))
        self.assertEqual(rows["Hi Alice"]["campaign_id"], "nb:7")
        rows = self.rows_by_body(self.extract(con, excluded=("9", "7", "11")))
        self.assertIsNone(rows["Hi Alice"]["campaign_id"])
        self.assertIsNone(rows["Hi Bob"]["campaign_id"])
        self.assertEqual(len(rows), 4)
        con.close()

    def test_own_person_is_the_participant_in_every_chat(self):
        con = chat_db()
        self.assertEqual(agent.own_person_id(con), OWN)
        con.close()

    def test_own_person_is_none_when_nobody_dominates(self):
        con = chat_db(own_in_every_chat=False)
        self.assertIsNone(agent.own_person_id(con))
        con.close()


class ConversationSourceTest(unittest.TestCase):
    """Which source `extract_local` ends up on, and how loudly."""

    def select(self, con, cfg=None):
        warnings = []
        with mock.patch("builtins.print"):
            messages, info = agent.extract_conversations(
                con, cfg or {}, "nb", warnings)
        return messages, info, warnings

    def test_chat_store_is_preferred_and_reported(self):
        con = chat_db()
        messages, info, warnings = self.select(con)
        self.assertEqual(info["source"], "chat-store")
        self.assertEqual(info["own_person_id"], OWN)
        self.assertIsNone(info["fallback_reason"])
        self.assertEqual(warnings, [])
        self.assertEqual(len(messages), 4)
        con.close()

    def test_missing_chat_tables_fall_back_silently(self):
        """An older LH2 build is a fact about the build, not a defect: falling
        back must not make the run read 'partial'."""
        con = chat_db(chat_tables=False)
        messages, info, warnings = self.select(con)
        self.assertEqual(info["source"], "legacy action_results")
        self.assertEqual(warnings, [])
        self.assertEqual(messages, [])
        con.close()

    def test_unidentifiable_own_person_falls_back_with_a_warning(self):
        """Here the source EXISTS and cannot be read correctly — direction would
        be a coin flip — so the run must not report a clean 'ok'."""
        con = chat_db(own_in_every_chat=False)
        messages, info, warnings = self.select(con)
        self.assertEqual(info["source"], "legacy action_results")
        self.assertEqual(len(warnings), 1)
        self.assertIn("own person", warnings[0])
        self.assertIn("own person", info["fallback_reason"])
        con.close()

    def test_a_chat_store_failure_never_breaks_the_sync(self):
        con = chat_db()
        with mock.patch.object(agent, "extract_chat_messages",
                               side_effect=sqlite3.OperationalError("boom")):
            messages, info, warnings = self.select(con)
        self.assertEqual(info["source"], "legacy action_results")
        self.assertIn("boom", info["fallback_reason"])
        self.assertEqual(len(warnings), 1)
        self.assertEqual(messages, [])
        con.close()

    def test_legacy_rows_carry_the_new_keys_as_none(self):
        """One row shape whatever the source: the payload's key set must not
        depend on which LH2 build a notebook happens to run."""
        con = chat_db(chat_tables=False)
        con.executemany(
            "INSERT INTO action_results (id, action_version_id, person_id, created_at) "
            "VALUES (?,?,?,?)", [(1, 1, ALICE, "2026-09-01T10:00:00Z")])
        con.execute("INSERT INTO action_versions VALUES (1, 1, 1)")
        con.execute("INSERT INTO action_configs VALUES (1, 'MessageToPerson')")
        con.execute("INSERT INTO action_result_messages VALUES (1, 100, 'Sent')")
        rows = agent.extract_messages(con, "nb")
        self.assertEqual(len(rows), 1)
        for field in agent.CHAT_MESSAGE_FIELDS:
            self.assertIsNone(rows[0][field])
        con.close()


class MessageContractPlumbingTest(unittest.TestCase):
    def test_ingest_messages_emits_the_full_key_set(self):
        con = chat_db()
        profile = agent.chat_store_profile(con)
        rows = agent.extract_chat_messages(
            con, "nb", profile, agent.own_person_id(con))
        con.close()
        payload = agent._ingest_messages(rows)
        self.assertEqual(set(payload[0]), {
            "campaign_id", "profile_url", "direction", "body", "sent_at",
            "content_hash", "external_id", "platform", "message_type"})

    def test_dedupe_prefers_the_stable_message_id(self):
        """Two observations of ONE LinkedIn message — the text edited, the
        timestamp moved — share no legacy key and would both be sent."""
        base = {"instance_id": "nb", "campaign_id": "nb:1",
                "profile_url": "https://www.linkedin.com/in/alice-a",
                "direction": "in", "platform": "linkedin",
                "message_type": "DEFAULT"}
        rows = [dict(base, body="first", sent_at="2026-09-01T10:00:00+00:00",
                     content_hash=agent.content_hash("first"),
                     external_id="li:2-abc=="),
                dict(base, body="edited", sent_at="2026-09-01T10:05:00+00:00",
                     content_hash=agent.content_hash("edited"),
                     external_id="li:2-abc==")]
        deduped = agent.dedupe_messages(rows)
        self.assertEqual(len(deduped), 1)
        self.assertEqual(deduped[0]["body"], "first")  # earliest kept
        # A pair with no external id still collapses on the legacy key only.
        legacy = [dict(base, body="hi", sent_at="2026-09-01T10:00:00+00:00",
                       content_hash=agent.content_hash("hi"), external_id=None)]
        self.assertEqual(len(agent.dedupe_messages(legacy * 2)), 1)

    def test_parity_notices_a_changed_message_id(self):
        """The parity check is only worth its refusal if it compares the new
        fields too — a mutation test, not an agreement test."""
        _, _, chunks, _, lists = planned()
        cs, ls, ms, events, ss, demo = lists
        if not ms:
            self.skipTest("fixture has no messages")
        for chunk in chunks:
            for row in chunk["messages"]:
                row["external_id"] = "li:tampered"
        problems = agent.verify_ingest_parity(
            chunks, cs, ls, ms, events, ss, demo["edu_map"], demo["job_map"])
        self.assertTrue(any("messages" in p for p in problems), problems)


# ------------------------------------------- the LH2 conversation tracker

TRACKER_SCHEMA = """
CREATE TABLE campaigns (id INTEGER PRIMARY KEY, name TEXT, li_account_id INTEGER,
                        is_paused INTEGER, is_valid INTEGER);
CREATE TABLE campaign_versions (id INTEGER PRIMARY KEY, campaign_id INTEGER,
                               exclude_list_id INTEGER);
CREATE TABLE campaign_version_actions (id INTEGER PRIMARY KEY, version_id INTEGER,
                                      action_id INTEGER);
CREATE TABLE actions (id INTEGER PRIMARY KEY, campaign_id INTEGER);
CREATE TABLE action_versions (id INTEGER PRIMARY KEY, action_id INTEGER,
                             config_id INTEGER, exclude_list_id INTEGER);
CREATE TABLE action_configs (id INTEGER PRIMARY KEY, actionType TEXT,
                            actionSettings TEXT, coolDown INTEGER,
                            maxActionResultsPerIteration INTEGER);
CREATE TABLE action_target_people (action_id INTEGER, person_id INTEGER, state INTEGER);
CREATE TABLE working_intervals (id INTEGER PRIMARY KEY, action_id INTEGER,
                               working_week_day INTEGER, day_and_night INTEGER,
                               started_at INTEGER, ended_at INTEGER);
CREATE TABLE person_external_ids (person_id INTEGER, external_id TEXT, type_group TEXT);
"""

TRACKER_NAME = agent.TRACKER_DEFAULT_NAME
TRACKER_CAMPAIGN_ID = 77
TRACKER_ACTION_ID = 501
TRACKER_VERSION_ID = 901


def tracker_db(path, campaign=True, name=TRACKER_NAME, li_account_id=1,
               is_valid=1, action_type=agent.TRACKER_ACTION_TYPE, intervals=7,
               targets=(), people=(), campaign_id=TRACKER_CAMPAIGN_ID,
               extra_campaigns=()):
    """A minimal lh.db holding exactly the tables the tracker reads."""
    if os.path.exists(path):
        os.remove(path)
    con = sqlite3.connect(path)
    con.executescript(TRACKER_SCHEMA)
    if campaign:
        con.execute("INSERT INTO campaigns VALUES (?,?,?,?,?)",
                    (campaign_id, name, li_account_id, 1, is_valid))
        con.execute("INSERT INTO campaign_versions VALUES (?,?,?)",
                    (11, campaign_id, 5))
        con.execute("INSERT INTO actions VALUES (?,?)",
                    (TRACKER_ACTION_ID, campaign_id))
        con.execute("INSERT INTO campaign_version_actions VALUES (?,?,?)",
                    (21, 11, TRACKER_ACTION_ID))
        con.execute("INSERT INTO action_configs VALUES (?,?,?,?,?)",
                    (350, action_type, "{}", 60000, 10))
        con.execute("INSERT INTO action_versions VALUES (?,?,?,?)",
                    (TRACKER_VERSION_ID, TRACKER_ACTION_ID, 350, 6))
        for day in range(intervals):
            con.execute("INSERT INTO working_intervals VALUES (?,?,?,?,?,?)",
                        (day + 1, TRACKER_ACTION_ID, day, 0, 540, 1080))
    for extra_id, extra_name in extra_campaigns:
        con.execute("INSERT INTO campaigns VALUES (?,?,?,?,?)",
                    (extra_id, extra_name, li_account_id, 1, 1))
    for person_id, state in targets:
        con.execute("INSERT INTO action_target_people VALUES (?,?,?)",
                    (TRACKER_ACTION_ID, person_id, state))
    for person_id, external_id in people:
        con.execute("INSERT INTO person_external_ids VALUES (?,?,?)",
                    (person_id, external_id, "public"))
    con.commit()
    con.close()
    return path


class FakeLh2:
    """The CDP layer, recorded.

    `_evaluate` is what is replaced, not the publisher, so every call still goes
    through the real `_call_expression` (proving the JS builds and that the
    payload is JSON-encodable) and the real result validation on the way back.
    """

    def __init__(self, campaign_id=TRACKER_CAMPAIGN_ID, paused=True,
                 import_successful=None, db_path=None, enqueue_writes=True):
        self.calls = []
        self.campaign_id = campaign_id
        self.paused = paused
        self.import_successful = import_successful
        # When it knows the database, the fake QUEUES what it was asked to
        # queue, so the tracker's own verification query reads a real result
        # instead of a number the test handed it.
        self.db_path = db_path
        self.enqueue_writes = enqueue_writes

    def _queue(self, person_ids):
        if not self.db_path or not self.enqueue_writes:
            return
        con = sqlite3.connect(self.db_path)
        for person_id in person_ids:
            if con.execute("SELECT 1 FROM action_target_people "
                           "WHERE action_id = ? AND person_id = ?",
                           (TRACKER_ACTION_ID, person_id)).fetchone():
                con.execute("UPDATE action_target_people SET state = 1 "
                            "WHERE action_id = ? AND person_id = ?",
                            (TRACKER_ACTION_ID, person_id))
            else:
                con.execute("INSERT INTO action_target_people VALUES (?,?,1)",
                            (TRACKER_ACTION_ID, person_id))
        con.commit()
        con.close()

    def _person_ids_for(self, urls):
        con = sqlite3.connect(self.db_path)
        slugs = [agent.slug_from_profile_url(u) for u in urls]
        rows = con.execute(
            "SELECT person_id FROM person_external_ids WHERE external_id IN "
            f"({','.join('?' * len(slugs))})", slugs).fetchall()
        con.close()
        return [row[0] for row in rows]

    @property
    def methods(self):
        return [method for method, _ in self.calls]

    def __call__(self, publisher, method, payload=None):
        # Build the expression the real call would send; a malformed payload or
        # an unknown method fails here exactly as it would on a notebook.
        agent.LinkedHelperPublisher._call_expression(method, payload)
        self.calls.append((method, payload))
        if method == "create":
            return {"outcome": "result", "campaignId": self.campaign_id}
        if method in ("validate", "save_working_hours"):
            return True
        if method == "retry_people":
            self._queue(payload["personIds"])
            return True
        if method == "pause":
            self.paused = True
            return True
        if method == "unpause":
            self.paused = False
            return True
        if method == "is_paused":
            return self.paused
        if method == "import_people":
            urls = [u for u in payload["urls"].split("\n") if u]
            if self.db_path:
                self._queue(self._person_ids_for(urls))
            successful = (len(urls) if self.import_successful is None
                          else self.import_successful)
            return {"successful": successful, "alreadyProcessed": 0,
                    "alreadyInQueue": 0, "inExcludeList": 0}
        raise AssertionError(f"unexpected LH2 call {method}")


def candidate(slug, priority="p3"):
    return {"profile_url": f"https://www.linkedin.com/in/{slug}",
            "priority": priority, "last_inbound_at": "2026-09-01T00:00:00+00:00",
            "last_message_at": "2026-09-01T00:00:00+00:00",
            "last_requested_at": None}


class TrackerTestCase(unittest.TestCase):
    """Shared fixture: a temp lh.db, a temp state file and a recorded CDP layer."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = os.path.join(self.tmp.name, "lh.db")
        self.state_path = os.path.join(self.tmp.name, "tracker_state.json")
        self.lh2 = FakeLh2(db_path=self.db_path)
        patch = mock.patch.object(agent.LinkedHelperPublisher, "_evaluate",
                                  autospec=True, side_effect=self.lh2)
        patch.start()
        self.addCleanup(patch.stop)
        preflight = mock.patch.object(agent.LinkedHelperPublisher, "preflight",
                                      autospec=True,
                                      side_effect=lambda self: (True, None))
        preflight.start()
        self.addCleanup(preflight.stop)
        printer = mock.patch("builtins.print")
        printer.start()
        self.addCleanup(printer.stop)

    def cfg(self, **extra):
        return dict({
            "instance_id": "nb",
            "ingest_url": "https://dash.example/api/import?op=agent.ingest",
            "ingest_token": a_token(),
            "lh2_db_path": self.db_path,
            "tracker_enabled": True,
            "lh2_publish": {
                "li_account_id": "1", "account_id": "5", "account_name": "A",
                "sender_name": "B", "workspace_id": "7",
                "cdp_host": "127.0.0.1", "cdp_port": 50454,
                "enable_cdp_adapter": True,
                "cdp_security_ack": agent.CDP_SECURITY_ACK,
            },
        }, **extra)

    def tracker(self, cfg=None, warnings=None, state=None, **extra):
        if state is not None:
            with open(self.state_path, "w", encoding="utf-8") as f:
                json.dump(state, f)
        return agent.ConversationTracker(
            cfg if cfg is not None else self.cfg(**extra), "nb",
            warnings if warnings is not None else [],
            state_path=self.state_path)

    def state(self):
        return agent.load_tracker_state(self.state_path)

    def get(self, *candidates, status=200, body=None, boom=None):
        """Patch the candidates GET with a recorded stand-in."""
        answer = Answer(status, body if body is not None else {
            "instance_id": "nb", "refresh_after_days": 3,
            "candidates": list(candidates)})

        def fake(url, **kwargs):
            fake.calls.append((url, kwargs))
            if boom is not None:
                raise boom
            return answer

        fake.calls = []
        return mock.patch.object(agent.requests, "get", side_effect=fake), fake


class TrackerSettingsTest(unittest.TestCase):
    """The five config keys, including what a Health-page typo does to them."""

    def test_defaults(self):
        s = agent.tracker_settings({})
        self.assertEqual(s["enabled"], False)
        self.assertEqual(s["refresh_after_days"], 3)
        self.assertEqual(s["max_per_day"], 10)
        self.assertEqual(s["name"], agent.TRACKER_DEFAULT_NAME)
        self.assertEqual(s["hours"], {"days": [1, 2, 3, 4, 5],
                                      "start": [9, 0], "end": [18, 0]})

    def test_the_daily_cap_is_hard(self):
        self.assertEqual(agent.tracker_settings({"tracker_max_per_day": 5000})
                         ["max_per_day"], agent.TRACKER_MAX_PER_DAY_CAP)

    def test_malformed_values_fall_back_rather_than_failing(self):
        s = agent.tracker_settings({"tracker_max_per_day": "lots",
                                    "tracker_hours": "09:00-18:00",
                                    "tracker_campaign_name": "   ",
                                    "tracker_enabled": "yes"})
        self.assertEqual(s["max_per_day"], 10)
        self.assertEqual(s["hours"]["days"], [1, 2, 3, 4, 5])
        self.assertEqual(s["name"], agent.TRACKER_DEFAULT_NAME)
        # Only a real boolean enables it: a truthy string from a form does not.
        self.assertFalse(s["enabled"])

    def test_the_schedule_is_keyed_by_lh2_weekday_with_sunday_zero(self):
        schedule = agent.tracker_schedule(
            agent.tracker_settings({})["hours"])
        self.assertEqual(schedule["0"], False)   # Sunday
        self.assertEqual(schedule["6"], False)   # Saturday
        self.assertEqual(schedule["1"], [{"start": [9, 0], "end": [18, 0]}])

    def test_the_five_keys_are_remote_overridable(self):
        for key in ("tracker_enabled", "tracker_refresh_after_days",
                    "tracker_max_per_day", "tracker_hours",
                    "tracker_campaign_name"):
            self.assertIn(key, agent.REMOTE_CONFIG_KEYS)
            self.assertNotIn(key, agent.LOCAL_ONLY_CONFIG_KEYS)


class TrackerEnsureTest(TrackerTestCase):
    """Resolving, recovering and creating the one tracker campaign."""

    def test_disabled_does_nothing_and_touches_no_cdp(self):
        tracker_db(self.db_path)
        tracker = self.tracker(tracker_enabled=False)
        tracker.ensure()
        tracker.refresh()
        self.assertEqual(self.lh2.calls, [])
        self.assertFalse(os.path.exists(self.state_path))

    def test_a_notebook_with_no_machine_credential_never_runs_it(self):
        tracker_db(self.db_path)
        cfg = self.cfg()
        cfg.pop("ingest_url")
        cfg.pop("ingest_token")
        warnings = []
        tracker = self.tracker(cfg=cfg, warnings=warnings)
        tracker.ensure()
        tracker.refresh()
        self.assertEqual(self.lh2.calls, [])
        self.assertFalse(tracker.ready)

    def test_it_recovers_the_campaign_by_name_without_a_state_file(self):
        tracker_db(self.db_path)
        tracker = self.tracker()
        tracker.ensure()
        self.assertTrue(tracker.ready)
        self.assertEqual(tracker.campaign_id, TRACKER_CAMPAIGN_ID)
        self.assertEqual(tracker.action_id, TRACKER_ACTION_ID)
        self.assertEqual(tracker.action_version_id, TRACKER_VERSION_ID)
        # Recovery is a READ: nothing was created and nothing was re-scheduled.
        self.assertEqual(self.lh2.calls, [])
        self.assertEqual(self.state()["campaign_id"], TRACKER_CAMPAIGN_ID)

    def test_two_campaigns_with_the_name_are_refused_not_resolved(self):
        tracker_db(self.db_path, extra_campaigns=[(78, TRACKER_NAME)])
        warnings = []
        tracker = self.tracker(warnings=warnings)
        tracker.ensure()
        self.assertFalse(tracker.ready)
        self.assertEqual(self.lh2.calls, [])
        self.assertTrue(any("TRACKER_DUPLICATE_CAMPAIGN_NAME" in w
                            for w in warnings), warnings)

    def test_the_create_path_is_create_validate_pause_then_working_hours(self):
        tracker_db(self.db_path, campaign=False)

        def create_then_exist(publisher, method, payload=None):
            if method == "create":
                # LH2 has written the campaign by the time create returns.
                tracker_db(self.db_path + ".new")
                os.replace(self.db_path + ".new", self.db_path)
            return FakeLh2.__call__(self.lh2, publisher, method, payload)

        with mock.patch.object(agent.LinkedHelperPublisher, "_evaluate",
                               create_then_exist):
            tracker = self.tracker()
            tracker.ensure()
        self.assertTrue(tracker.ready)
        self.assertEqual(self.lh2.methods,
                         ["create", "validate", "pause", "save_working_hours"])
        payload = dict(self.lh2.calls)["create"]
        self.assertEqual(payload["excludeList"], [])
        action = payload["actions"][0]
        self.assertEqual(action["target"], [])
        self.assertEqual(action["excludeList"], [])
        self.assertEqual(action["config"], {
            "actionType": "ScrapeMessagingHistory", "actionSettings": {},
            "coolDown": 60000, "maxActionResultsPerIteration": 10,
            "overridePlatform": "linkedin"})
        hours = dict(self.lh2.calls)["save_working_hours"]
        self.assertEqual(hours["campaignId"], TRACKER_CAMPAIGN_ID)
        self.assertEqual(hours["actionId"], TRACKER_ACTION_ID)
        self.assertEqual(hours["schedule"]["1"], [{"start": [9, 0], "end": [18, 0]}])
        self.assertEqual(self.state()["action_id"], TRACKER_ACTION_ID)
        self.assertIn("created_at", self.state())

    def test_an_unvalidated_campaign_is_refused(self):
        tracker_db(self.db_path, is_valid=None)
        warnings = []
        tracker = self.tracker(warnings=warnings)
        tracker.ensure()
        self.assertFalse(tracker.ready)
        self.assertTrue(any("TRACKER_CAMPAIGN_NOT_VALID" in w for w in warnings))

    def test_a_campaign_whose_action_is_not_the_scraper_is_refused(self):
        tracker_db(self.db_path, action_type="InvitePerson")
        warnings = []
        tracker = self.tracker(warnings=warnings)
        tracker.ensure()
        self.assertFalse(tracker.ready)
        self.assertTrue(any("TRACKER_ACTION_TYPE" in w for w in warnings))

    def test_missing_working_intervals_are_refused(self):
        tracker_db(self.db_path, intervals=3)
        warnings = []
        tracker = self.tracker(warnings=warnings)
        tracker.ensure()
        self.assertFalse(tracker.ready)
        self.assertTrue(any("TRACKER_WORKING_HOURS_MISMATCH" in w for w in warnings))

    def test_a_tracker_failure_is_a_warning_and_never_an_exception(self):
        # No database at all: every step below it must still be survivable.
        warnings = []
        tracker = self.tracker(warnings=warnings, lh2_db_path=
                               os.path.join(self.tmp.name, "missing.db"))
        tracker.ensure()
        tracker.refresh()
        self.assertFalse(tracker.ready)
        self.assertTrue(any("tracker" in w for w in warnings), warnings)


class TrackerExcludeTest(TrackerTestCase):
    """The tracker never reaches the dashboard."""

    def test_the_resolved_campaign_is_excluded_for_the_run(self):
        tracker_db(self.db_path)
        cfg = self.cfg(exclude_campaigns=[4])
        tracker = self.tracker(cfg=cfg)
        tracker.ensure()
        tracker.apply_exclude()
        self.assertEqual(cfg["exclude_campaigns"], [4, TRACKER_CAMPAIGN_ID])
        campaigns = [{"id": "nb:4"}, {"id": f"nb:{TRACKER_CAMPAIGN_ID}"},
                     {"id": "nb:9"}]
        kept, _, _, _ = agent.apply_campaign_excludes(
            cfg, campaigns, [{"campaign_id": f"nb:{TRACKER_CAMPAIGN_ID}"}], [], [])
        self.assertEqual([c["id"] for c in kept], ["nb:9"])

    def test_a_known_campaign_is_excluded_even_when_the_tracker_is_off(self):
        cfg = self.cfg(tracker_enabled=False)
        tracker = self.tracker(cfg=cfg, state={"campaign_id": TRACKER_CAMPAIGN_ID})
        tracker.ensure()
        tracker.apply_exclude()
        self.assertEqual(cfg["exclude_campaigns"], [TRACKER_CAMPAIGN_ID])

    def test_it_is_not_added_twice(self):
        tracker_db(self.db_path)
        cfg = self.cfg(exclude_campaigns=[TRACKER_CAMPAIGN_ID])
        tracker = self.tracker(cfg=cfg)
        tracker.ensure()
        tracker.apply_exclude()
        self.assertEqual(cfg["exclude_campaigns"], [TRACKER_CAMPAIGN_ID])


class TrackerRefreshTest(TrackerTestCase):
    """The enqueue cycle: queue -> budget -> candidates -> retry/import -> verify."""

    def ready_tracker(self, targets=(), people=(), **extra):
        tracker_db(self.db_path, targets=targets, people=people)
        tracker = self.tracker(**extra)
        tracker.ensure()
        self.assertTrue(tracker.ready)
        self.lh2.calls.clear()
        return tracker

    def test_a_non_empty_queue_only_unpauses(self):
        tracker = self.ready_tracker(targets=[(1, 1), (2, 1), (3, 2)])
        patch, fake = self.get(candidate("alice"))
        with patch:
            tracker.refresh()
        self.assertEqual(fake.calls, [])
        self.assertEqual(self.lh2.methods, ["is_paused", "unpause"])
        self.assertFalse(self.lh2.paused)

    def test_an_exhausted_budget_never_asks_for_candidates(self):
        today = dt.datetime.now(dt.timezone.utc).date().isoformat()
        tracker = self.ready_tracker(state={"requested_on": {today: 10}})
        patch, fake = self.get(candidate("alice"))
        with patch:
            tracker.refresh()
        self.assertEqual(fake.calls, [])
        # The campaign is parked paused; nothing else happened.
        self.assertEqual(self.lh2.methods, ["is_paused"])

    def test_the_limit_asked_for_is_the_budget_left(self):
        today = dt.datetime.now(dt.timezone.utc).date().isoformat()
        tracker = self.ready_tracker(state={"requested_on": {today: 7}})
        patch, fake = self.get()
        with patch:
            tracker.refresh()
        url, kwargs = fake.calls[0]
        self.assertIn("op=agent.refreshCandidates", url)
        self.assertEqual(kwargs["params"], {"limit": 3})
        self.assertEqual(kwargs["headers"],
                         agent.machine_api_headers(tracker.cfg))

    def test_retry_and_import_are_partitioned_by_the_action_queue(self):
        tracker = self.ready_tracker(
            targets=[(11, 2), (12, -1)],
            people=[(11, "processed-one"), (12, "invalidated-one"),
                    (13, "never-seen")])
        patch, fake = self.get(candidate("processed-one"),
                               candidate("invalidated-one", "p2"),
                               candidate("never-seen", "p1"))
        with patch:
            tracker.refresh()
        calls = dict(self.lh2.calls)
        self.assertIn("retry_people", self.lh2.methods)
        self.assertIn("import_people", self.lh2.methods)
        self.assertEqual(sorted(calls["retry_people"]["personIds"]), [11, 12])
        self.assertEqual(calls["retry_people"]["actionId"], TRACKER_ACTION_ID)
        self.assertEqual(calls["import_people"]["urls"],
                         "https://www.linkedin.com/in/never-seen")
        # Verified, so the campaign is released to run.
        self.assertEqual(self.lh2.methods[-1], "unpause")
        self.assertFalse(self.lh2.paused)

    def test_an_ac_slug_resolves_and_an_unknown_one_is_skipped(self):
        tracker = self.ready_tracker(
            targets=[(11, 2), (12, 2)],
            people=[(11, "ACoAAB1234"), (12, "human-slug")])
        patch, fake = self.get(candidate("ACoAAB1234"), candidate("human-slug"),
                               candidate("nobody-here"))
        with patch:
            tracker.refresh()
        calls = dict(self.lh2.calls)
        self.assertEqual(sorted(calls["retry_people"]["personIds"]), [11, 12])
        self.assertNotIn("import_people", self.lh2.methods)
        # The unresolved slug was dropped, not imported blind — but it is still
        # REPORTED, so the server stops offering it as a candidate every run.
        events = self.state()["pending_events"]
        self.assertEqual(sorted(e["raw"]["method"] for e in events),
                         ["retry", "retry", "unresolved"])
        self.assertEqual(
            [e["profile_url"] for e in events if e["raw"]["method"] == "unresolved"],
            ["https://www.linkedin.com/in/nobody-here"])
        # Only the two real enqueues cost budget.
        today = dt.datetime.now(dt.timezone.utc).date().isoformat()
        self.assertEqual(self.state()["requested_on"][today], 2)

    def test_an_enqueue_that_does_not_show_up_warns_and_stays_paused(self):
        warnings = []
        tracker = self.ready_tracker(targets=[(11, 2)],
                                     people=[(11, "processed-one")],
                                     warnings=warnings)
        self.lh2.enqueue_writes = False   # LH2 answers yes and queues nothing
        patch, fake = self.get(candidate("processed-one"))
        with patch:
            tracker.refresh()
        self.assertTrue(any("TRACKER_ENQUEUE_MISMATCH" in w for w in warnings),
                        warnings)
        self.assertNotIn("unpause", self.lh2.methods)
        self.assertTrue(self.lh2.paused)

    def test_a_candidates_failure_is_a_note_not_an_exception(self):
        for kwargs in ({"status": 503},
                       {"body": {"nope": True}},
                       {"boom": agent.requests.RequestException("down")}):
            with self.subTest(**kwargs):
                warnings = []
                tracker = self.ready_tracker(warnings=warnings)
                patch, fake = self.get(candidate("alice"), **kwargs)
                with patch:
                    tracker.refresh()
                self.assertEqual(warnings, [])
                self.assertNotIn("retry_people", self.lh2.methods)
                self.assertNotIn("import_people", self.lh2.methods)

    def test_the_requests_ledger_counts_per_lead(self):
        tracker = self.ready_tracker(targets=[(11, 2)],
                                     people=[(11, "processed-one")],
                                     state={"requests": {"processed-one":
                                                         {"last_requested_at":
                                                          "2026-09-01T00:00:00+00:00",
                                                          "count": 2}}})
        patch, fake = self.get(candidate("processed-one"))
        with patch:
            tracker.refresh()
        state = self.state()
        self.assertEqual(state["requests"]["processed-one"]["count"], 3)
        self.assertEqual(state["pending_events"][0]["raw"]["count"], 3)
        self.assertEqual(state["pending_events"][0]["raw"]["method"], "retry")
        today = dt.datetime.now(dt.timezone.utc).date().isoformat()
        self.assertEqual(state["requested_on"][today], 1)


    def test_someone_queued_in_another_campaign_is_left_alone(self):
        """LH2 is already about to act on this person for an outreach campaign;
        the tracker must not race it, and must not import them either."""
        tracker = self.ready_tracker(
            targets=[(11, 2), (12, 2)],
            people=[(11, "busy-elsewhere"), (12, "free-one"),
                    (13, "never-seen-busy")])
        con = sqlite3.connect(self.db_path)
        con.execute("INSERT INTO action_target_people VALUES (999, 11, 1)")
        # Also busy, and not in the tracker at all: the guard must beat the
        # import branch as well as the retry branch.
        con.execute("INSERT INTO action_target_people VALUES (999, 13, 1)")
        con.commit()
        con.close()
        patch, fake = self.get(candidate("busy-elsewhere"), candidate("free-one"),
                               candidate("never-seen-busy"))
        with patch:
            tracker.refresh()
        calls = dict(self.lh2.calls)
        self.assertEqual(calls["retry_people"]["personIds"], [12])
        self.assertNotIn("import_people", self.lh2.methods)
        events = {e["profile_url"].rsplit("/", 1)[-1]: e["raw"]["method"]
                  for e in self.state()["pending_events"]}
        self.assertEqual(events["busy-elsewhere"], "busy")
        self.assertEqual(events["never-seen-busy"], "busy")
        self.assertEqual(events["free-one"], "retry")
        self.assertIn("queued in another campaign", "\n".join(tracker.lines))

    def test_a_batch_with_nothing_enqueueable_leaves_the_campaign_paused(self):
        """The bug this guards: `queued_now(0) == len(requested)(0)` passes the
        verification, so an all-unresolved batch used to set an empty campaign
        running."""
        tracker = self.ready_tracker()
        patch, fake = self.get(candidate("ghost-one"), candidate("ghost-two"))
        with patch:
            tracker.refresh()
        self.assertEqual(self.lh2.methods, ["is_paused"])   # the initial pause check
        self.assertNotIn("unpause", self.lh2.methods)
        self.assertTrue(self.lh2.paused)
        self.assertIn("campaign stays paused", "\n".join(tracker.lines))

    def test_an_unenqueueable_candidate_is_reported_but_costs_no_budget(self):
        tracker = self.ready_tracker()
        patch, fake = self.get(candidate("ghost-one"))
        with patch:
            tracker.refresh()
        state = self.state()
        self.assertEqual([e["raw"]["method"] for e in state["pending_events"]],
                         ["unresolved"])
        self.assertEqual(state["requests"]["ghost-one"]["count"], 1)
        today = dt.datetime.now(dt.timezone.utc).date().isoformat()
        self.assertEqual(state["requested_on"].get(today, 0), 0)
        # The next run therefore still has its whole budget to spend.
        self.assertEqual(tracker._requested_today(today), 0)

    def test_a_tracker_sub_list_state_it_will_not_requeue_is_reported_too(self):
        tracker = self.ready_tracker(targets=[(11, 7)],
                                     people=[(11, "already-replied")])
        patch, fake = self.get(candidate("already-replied"))
        with patch:
            tracker.refresh()
        self.assertEqual([e["raw"]["method"]
                          for e in self.state()["pending_events"]], ["skipped"])
        self.assertNotIn("retry_people", self.lh2.methods)


class TrackerEventTest(TrackerTestCase):
    """The refresh runs after the push, so its events ride the NEXT batch."""

    def pending(self, *slugs):
        now = "2026-09-13T08:00:00+00:00"
        return {"pending_events": [
            {"profile_url": f"https://www.linkedin.com/in/{slug}",
             "occurred_at": now,
             "raw": {"last_requested_at": now, "count": 1, "method": "retry"}}
            for slug in slugs]}

    def test_pending_events_are_drained_in_the_agents_event_shape(self):
        tracker = self.tracker(state=self.pending("alice", "bob"))
        events = tracker.pending_events()
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0]["event_type"], "conversation_refresh")
        self.assertIsNone(events[0]["campaign_id"])
        self.assertEqual(events[0]["instance_id"], "nb")
        self.assertEqual(events[0]["raw"]["method"], "retry")

    def test_they_reach_the_gateway_with_raw_and_parity_still_passes(self):
        tracker = self.tracker(state=self.pending("alice"))
        cfg, _, _, _, _ = planned()
        cs, ls, ms, ss, demo = extraction(leads=3, messages=2)
        sent_messages = agent.dedupe_messages(ms)
        sent_events = agent.dedupe_events(
            agent.derive_events("nb", ls) + tracker.pending_events())
        payload = agent.build_ingest_payload(cfg, cs, ls, sent_messages,
                                             sent_events, ss, demo, "ok", "")
        chunks, problems = agent.plan_ingest(cfg, payload, cs, ls, sent_messages,
                                             sent_events, ss, demo, day="20260807")
        self.assertEqual(problems, [])
        rows = [row for chunk in chunks for row in chunk["events"]]
        refresh = [r for r in rows if r["event_type"] == "conversation_refresh"]
        self.assertEqual(len(refresh), 1)
        self.assertEqual(refresh[0]["raw"],
                         {"last_requested_at": "2026-09-13T08:00:00+00:00",
                          "count": 1, "method": "retry"})
        self.assertIsNone(refresh[0]["campaign_id"])
        # Milestone events keep the key, so every event row has one shape.
        self.assertTrue(all("raw" in r for r in rows))

    def test_delivered_events_are_cleared_and_nothing_else_is(self):
        tracker = self.tracker(state=self.pending("alice", "bob"))
        drained = tracker.pending_events()
        tracker.state["pending_events"].append(
            {"profile_url": "https://www.linkedin.com/in/carol",
             "occurred_at": "2026-09-14T08:00:00+00:00", "raw": {}})
        tracker.mark_pending_delivered(drained)
        left = self.state()["pending_events"]
        self.assertEqual([r["profile_url"] for r in left],
                         ["https://www.linkedin.com/in/carol"])

    def test_a_deduped_pair_is_still_fully_cleared(self):
        """`dedupe_events` collapses two refreshes of one lead into one row.
        Clearing on the DRAINED list rather than the sent one is what stops the
        older row living in the state file forever."""
        tracker = self.tracker(state={"pending_events": [
            {"profile_url": "https://www.linkedin.com/in/alice",
             "occurred_at": "2026-09-12T08:00:00+00:00", "raw": {"count": 1}},
            {"profile_url": "https://www.linkedin.com/in/alice",
             "occurred_at": "2026-09-13T08:00:00+00:00", "raw": {"count": 2}}]})
        drained = tracker.pending_events()
        self.assertEqual(len(agent.dedupe_events(drained)), 1)
        tracker.mark_pending_delivered(drained)
        self.assertEqual(self.state()["pending_events"], [])


class TrackerDryRunTest(TrackerTestCase):
    """A dry run reads, reports, and touches nothing."""

    def test_it_makes_no_cdp_call_and_no_state_change(self):
        tracker_db(self.db_path, targets=[(11, 2)], people=[(11, "processed-one")])
        tracker = self.tracker()
        patch, fake = self.get(candidate("processed-one"), candidate("nobody"))
        with patch:
            tracker.ensure(dry_run=True)
            tracker.apply_exclude()
            tracker.refresh(dry_run=True)
        self.assertEqual(self.lh2.calls, [])
        self.assertFalse(os.path.exists(self.state_path))
        # Reading the candidate list IS allowed — the split is the point.
        self.assertEqual(len(fake.calls), 1)
        report = "\n".join(tracker.lines)
        self.assertIn("would enqueue 1 (retry 1, import 0)", report)
        self.assertIn("unresolved slug 'nobody'", report)

    def test_it_says_it_would_create_a_missing_campaign(self):
        tracker_db(self.db_path, campaign=False)
        tracker = self.tracker()
        patch, fake = self.get()
        with patch:
            tracker.ensure(dry_run=True)
        self.assertEqual(self.lh2.calls, [])
        self.assertFalse(tracker.ready)
        self.assertIn("would create", "\n".join(tracker.lines))

    def test_cmd_sync_dry_run_reaches_no_cdp_and_writes_no_state(self):
        tracker_db(self.db_path)
        cfg = self.cfg()
        cs, ls, ms, ss, demo = extraction(leads=2, messages=1)
        patch, fake = self.get()
        with patch, \
                mock.patch.object(agent, "load_config", return_value=cfg), \
                mock.patch.object(agent, "apply_remote_config", lambda c: c), \
                mock.patch.object(agent, "self_update") as updated, \
                mock.patch.object(agent, "tracker_state_path",
                                  return_value=self.state_path), \
                mock.patch.object(agent, "extract_local",
                                  return_value=(cs, ls, ms, ss, {}, demo)), \
                mock.patch.object(agent.requests, "post") as posted:
            agent.cmd_sync(mock.Mock(dry_run=True))
        posted.assert_not_called()
        updated.assert_not_called()
        self.assertEqual(self.lh2.calls, [])
        self.assertFalse(os.path.exists(self.state_path))
        # The tracker campaign was excluded before extraction was projected.
        self.assertIn(TRACKER_CAMPAIGN_ID, cfg["exclude_campaigns"])


class TrackerSyncWiringTest(TrackerTestCase):
    """Where the two entry points sit inside a real run."""

    def test_the_refresh_runs_after_the_gateway_push(self):
        tracker_db(self.db_path, targets=[(11, 2)], people=[(11, "processed-one")])
        cfg = self.cfg()
        cs, ls, ms, ss, demo = extraction(leads=2, messages=1)
        order = []

        def post(*a, **k):
            order.append("push")
            return Answer()

        def evaluate(publisher, method, payload=None):
            order.append(f"lh2:{method}")
            return FakeLh2.__call__(self.lh2, publisher, method, payload)

        patch, fake = self.get(candidate("processed-one"))
        with patch, \
                mock.patch.object(agent.LinkedHelperPublisher, "_evaluate",
                                  evaluate), \
                mock.patch.object(agent, "load_config", return_value=cfg), \
                mock.patch.object(agent, "apply_remote_config", lambda c: c), \
                mock.patch.object(agent, "self_update", return_value=False), \
                mock.patch.object(agent, "tracker_state_path",
                                  return_value=self.state_path), \
                mock.patch.object(agent, "extract_local",
                                  return_value=(cs, ls, ms, ss, {}, demo)), \
                mock.patch.object(agent, "notify_new_replies"), \
                mock.patch.object(agent.requests, "post", side_effect=post):
            agent.cmd_sync(mock.Mock(dry_run=False))
        self.assertIn("push", order)
        self.assertLess(order.index("push"), order.index("lh2:retry_people"))
        self.assertIn(TRACKER_CAMPAIGN_ID, cfg["exclude_campaigns"])
        self.assertEqual(len(self.state()["pending_events"]), 1)

    def test_last_runs_events_go_out_with_this_runs_batch(self):
        tracker_db(self.db_path)
        cfg = self.cfg()
        cs, ls, ms, ss, demo = extraction(leads=2, messages=1)
        now = "2026-09-13T08:00:00+00:00"
        state = {"campaign_id": TRACKER_CAMPAIGN_ID, "action_id": TRACKER_ACTION_ID,
                 "action_version_id": TRACKER_VERSION_ID, "li_account_id": 1,
                 "pending_events": [{
                     "profile_url": "https://www.linkedin.com/in/alice",
                     "occurred_at": now,
                     "raw": {"last_requested_at": now, "count": 1,
                             "method": "import"}}]}
        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump(state, f)
        sent = []

        def post(url, **kwargs):
            sent.append(json.loads(kwargs["data"]) if "data" in kwargs
                        else kwargs["json"])
            return Answer()

        patch, fake = self.get()
        with patch, \
                mock.patch.object(agent, "load_config", return_value=cfg), \
                mock.patch.object(agent, "apply_remote_config", lambda c: c), \
                mock.patch.object(agent, "self_update", return_value=False), \
                mock.patch.object(agent, "tracker_state_path",
                                  return_value=self.state_path), \
                mock.patch.object(agent, "extract_local",
                                  return_value=(cs, ls, ms, ss, {}, demo)), \
                mock.patch.object(agent, "notify_new_replies"), \
                mock.patch.object(agent.requests, "post", side_effect=post):
            agent.cmd_sync(mock.Mock(dry_run=False))
        rows = [row for batch in sent for row in batch["events"]]
        refresh = [r for r in rows if r["event_type"] == "conversation_refresh"]
        self.assertEqual(len(refresh), 1)
        self.assertEqual(refresh[0]["raw"]["method"], "import")
        # Delivered, so it is gone from the file rather than sent forever.
        self.assertEqual(self.state()["pending_events"], [])


# A leads mapping in the shape the live notebooks run: it selects no added_at of
# its own except for one person, and it picks each person's slug with min(), which
# is NOT the slug PEI_ONE_SLUG_SQL would pick — exactly the drift that makes a
# one-slug lookup miss.
ADDED_AT_MAPPING = {
    "query": """
        SELECT m.campaign_id AS campaign_id,
               'https://www.linkedin.com/in/' ||
                 (SELECT min(external_id) FROM person_external_ids p
                   WHERE p.person_id = m.person_id AND p.type_group = 'public')
                 AS profile_url,
               i.invited_at AS invited_at,
               CASE WHEN m.person_id = 14 THEN '2026-09-30T08:00:00Z' END AS added_at
        FROM (SELECT DISTINCT campaign_id, person_id
                FROM person_in_campaigns_history) m
        LEFT JOIN invites i
          ON i.campaign_id = m.campaign_id AND i.person_id = m.person_id
    """,
    "campaign_id": "campaign_id",
    "profile_url": "profile_url",
    "invited_at": "invited_at",
    "added_at": "added_at",
}


def added_at_db(path=":memory:"):
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.executescript("""
        CREATE TABLE person_in_campaigns_history (
          campaign_id INTEGER, person_id INTEGER, add_to_target_date
        );
        CREATE TABLE person_external_ids (
          person_id INTEGER, external_id TEXT, type_group TEXT
        );
        CREATE TABLE invites (campaign_id INTEGER, person_id INTEGER, invited_at TEXT);
        INSERT INTO person_external_ids VALUES
          (11, 'alice-a', 'public'), (11, 'ACalice', 'public'),
          (12, 'bob-b', 'public'), (12, 'robert-b', 'public'),
          (12, 'bob-private', 'private'),
          (13, 'carol-c', 'public'), (14, 'dan-d', 'public'), (15, 'eve-e', 'public');
        INSERT INTO person_in_campaigns_history VALUES
          -- Alice, removed and re-added: the re-add is written in a format that
          -- sorts BEFORE the first add as text, so only a parsed MIN keeps 1 Oct.
          (7, 11, '2026-10-01T09:00:00Z'),
          (7, 11, '05.10.2026 09:00'),
          -- The same person in a second campaign is a second upload.
          (9, 11, '2026-10-08T07:30:00Z'),
          (7, 12, '2026-10-02T10:00:00Z'),
          -- Carol was queued on a build that left the date empty.
          (7, 13, NULL),
          (7, 14, '2026-10-06T12:00:00Z'),
          (7, 15, '');
        INSERT INTO invites VALUES
          (7, 11, '2026-10-03T11:00:00Z'),
          (7, 12, '2026-10-04T11:00:00Z'),
          (7, 13, '2026-10-04T12:00:00Z'),
          (7, 14, '2026-10-07T12:00:00Z');
    """)
    return con


class AddedAtTest(unittest.TestCase):
    """A lead's added_at is the day it was uploaded into the campaign. The
    Overview lead-upload tracker counts exactly this column, and until 1.29.0 it
    held the invite time on every notebook, so the tracker showed invites."""

    def setUp(self):
        patcher = mock.patch.object(agent, "LOCAL_TZ", dt.timezone.utc)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_lookup_keeps_the_earliest_parsed_add_per_campaign_and_slug(self):
        con = added_at_db()
        out = agent.extract_added_dates(con, "nb")
        con.close()
        first = "2026-10-01T09:00:00+00:00"
        self.assertEqual(out[("nb:7", "https://www.linkedin.com/in/alice-a")], first)
        # Every public slug is a key, the opaque one too; a private one is not.
        self.assertEqual(out[("nb:7", "https://www.linkedin.com/in/ACalice")], first)
        self.assertEqual(out[("nb:9", "https://www.linkedin.com/in/alice-a")],
                         "2026-10-08T07:30:00+00:00")
        self.assertEqual(out[("nb:7", "https://www.linkedin.com/in/bob-b")],
                         "2026-10-02T10:00:00+00:00")
        self.assertEqual(out[("nb:7", "https://www.linkedin.com/in/robert-b")],
                         "2026-10-02T10:00:00+00:00")
        self.assertNotIn(("nb:7", "https://www.linkedin.com/in/bob-private"), out)
        # NULL and empty dates are no date, never a key with None.
        self.assertNotIn(("nb:7", "https://www.linkedin.com/in/carol-c"), out)
        self.assertNotIn(("nb:7", "https://www.linkedin.com/in/eve-e"), out)

    def test_a_build_without_the_table_fails_safe_and_says_so(self):
        con = sqlite3.connect(":memory:")
        con.row_factory = sqlite3.Row
        warnings = []
        with mock.patch("builtins.print"):
            out = agent.extract_added_dates(con, "nb", warnings)
        con.close()
        self.assertEqual(out, {})
        self.assertEqual(len(warnings), 1)
        self.assertTrue(warnings[0].startswith("added_at:"))

    def extract(self, **cfg_extra):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "lh.db")
            con = added_at_db(path)
            con.commit()
            con.close()
            cfg = {"instance_id": "nb", "lh2_db_path": path,
                   "mapping": {"leads": ADDED_AT_MAPPING},
                   "sync_steps": False, "sync_messages": False, **cfg_extra}
            with mock.patch("builtins.print"):
                _, leads, _, _, _, demo = agent.extract_local(cfg, [])
        return {(l["campaign_id"], agent.slug_from_profile_url(l["profile_url"])): l
                for l in leads}, demo

    def test_extraction_prefers_mapping_then_lh2_then_the_milestone(self):
        leads, demo = self.extract()
        added = {key: lead["added_at"] for key, lead in leads.items()}
        self.assertEqual(added, {
            # LH2's date, not the 3 Oct invite.
            ("nb:7", "ACalice"): "2026-10-01T09:00:00+00:00",
            ("nb:9", "ACalice"): "2026-10-08T07:30:00+00:00",
            # The mapping picked bob-b; PEI_ONE_SLUG_SQL would pick robert-b.
            ("nb:7", "bob-b"): "2026-10-02T10:00:00+00:00",
            # No LH2 date: the invite is the only date there is.
            ("nb:7", "carol-c"): "2026-10-04T12:00:00+00:00",
            # The mapping's own value wins over LH2's 6 Oct.
            ("nb:7", "dan-d"): "2026-09-30T08:00:00+00:00",
            ("nb:7", "eve-e"): None,
        })
        self.assertEqual(demo["added_sources"],
                         {"mapping": 1, "lh2": 3, "milestone": 1, "none": 1})

    def test_excluded_campaigns_are_not_counted(self):
        leads, demo = self.extract(exclude_campaigns=[9])
        self.assertEqual(len(leads), 5)
        self.assertEqual(sum(demo["added_sources"].values()), 5)
        self.assertEqual(demo["added_sources"]["lh2"], 2)

    def test_dry_run_prints_the_sources_and_the_trackers_grid(self):
        now = dt.datetime.now(dt.timezone.utc)
        today = now.date()
        leads = [
            {"campaign_id": "nb:7", "profile_url": f"https://www.linkedin.com/in/p{n}",
             "invited_at": None, "connected_at": None, "replied_at": None,
             "added_at": added.isoformat() if added else None}
            for n, added in enumerate([now, now, now - dt.timedelta(days=2),
                                       now - dt.timedelta(days=30), None])
        ]
        demo = {"edu_map": {}, "job_map": {}, "conversations": {}, "contacts": [],
                "added_sources": {"mapping": 0, "lh2": 3, "milestone": 1, "none": 1}}
        lines = []
        with mock.patch("builtins.print", side_effect=lambda *a, **k:
                        lines.append(" ".join(str(x) for x in a))):
            agent.print_dry_run("nb", [], leads, [], [], None, demo)
        out = "\n".join(lines)
        self.assertIn("3 of 5 leads from LH2's add-to-campaign date", out)
        self.assertIn("1 fall back to the earliest milestone, 1 have none", out)
        grid = next(line for line in lines if "added per UTC day" in line)
        self.assertIn(f"{today:%a %d %b} 2", grid)
        self.assertIn(f"{today - dt.timedelta(days=2):%a %d %b} 1", grid)
        self.assertIn(f"{today - dt.timedelta(days=1):%a %d %b} 0", grid)
        # Seven days, today included; the 30-day-old upload is outside it.
        self.assertEqual(len(grid.split(": ", 1)[1].split(", ")), 7)



class LeadProfilesTest(unittest.TestCase):
    """The coach's profile context (gateway step 028). LH2's person tables vary
    by build, so the extraction discovers columns by name; the schema report
    carries names only, never data."""

    def lh(self):
        con = sqlite3.connect(":memory:")
        con.executescript("""
            CREATE TABLE person_external_ids (person_id INTEGER, external_id TEXT, type_group TEXT);
            INSERT INTO person_external_ids VALUES (1, 'ada', 'public'), (1, 'ACoAAA1', 'public'),
                                                   (2, 'bob', 'public'), (3, 'cy', 'public');
            CREATE TABLE person_positions (person_id INTEGER, title TEXT, company_name TEXT,
                                           description TEXT, start_year INTEGER, end_year INTEGER);
            INSERT INTO person_positions VALUES
              (1, 'Engineer', 'Old Co', NULL, 2012, 2018),
              (1, 'CTO', 'Engines', 'Leads   payout platform', 2019, NULL),
              (1, NULL, NULL, 'no title or company', 2005, 2006),
              (2, 'Head of Ops', 'Bob Corp', NULL, 1900, NULL);
            CREATE TABLE persons (id INTEGER, summary TEXT, location_name TEXT, secret_note TEXT);
            INSERT INTO persons VALUES (1, 'Builds payout infrastructure.', 'Madrid, Spain', 'x');
            CREATE TABLE person_skills (person_id INTEGER, name TEXT);
            INSERT INTO person_skills VALUES (1, 'Payments'), (1, 'Go'), (1, 'Payments');
            CREATE TABLE unrelated (person_id INTEGER, summary TEXT);
        """)
        return con

    def test_reports_person_table_and_column_names_only(self):
        schema = agent.lh2_person_schema(self.lh())
        self.assertEqual(sorted(schema), ["person_external_ids", "person_positions", "person_skills", "persons"])
        self.assertIn("summary", schema["persons"])
        self.assertNotIn("unrelated", schema)
        self.assertNotIn("Builds", json.dumps(schema))

    def test_extracts_profiles_for_the_people_asked_about(self):
        con = self.lh()
        urls = {"https://www.linkedin.com/in/ada", "https://www.linkedin.com/in/bob"}
        profiles = agent.extract_lead_profiles(con, agent.lh2_person_schema(con), urls)
        self.assertEqual([p["profile_url"] for p in profiles], sorted(urls))
        ada = profiles[0]
        self.assertEqual(ada["about"], "Builds payout infrastructure.")
        self.assertEqual(ada["location"], "Madrid, Spain")
        self.assertEqual((ada["current_title"], ada["current_company"]), ("CTO", "Engines"))
        # Current job first, then newest; a row with neither title nor company is dropped.
        self.assertEqual([p["title"] for p in ada["positions"]], ["CTO", "Engineer"])
        self.assertEqual(ada["positions"][0]["description"], "Leads payout platform")
        self.assertEqual(ada["skills"], ["Payments", "Go"])
        bob = profiles[1]
        self.assertIsNone(bob["positions"][0]["start_year"])  # 1900 is a placeholder
        self.assertIsNone(bob["about"])

    def test_reads_the_real_lh2_layout_and_never_the_team_notes(self):
        # The layout notebook-1 reported on 2026-10-21 through lh2_schema_reports.
        con = sqlite3.connect(":memory:")
        con.executescript("""
            CREATE TABLE person_external_ids (person_id INTEGER, external_id TEXT, type_group TEXT);
            INSERT INTO person_external_ids VALUES (1, 'eg', 'public');
            CREATE TABLE person_positions (id INTEGER, person_id INTEGER, title TEXT, company_name TEXT, start_year INTEGER,
                                           end_year INTEGER, location_name TEXT, description TEXT, is_default INTEGER);
            INSERT INTO person_positions VALUES (1, 1, 'Director of Engineering', 'Peak Medical', 2022, NULL, 'Yerevan', NULL, 1);
            CREATE TABLE person_note (id INTEGER, person_id INTEGER, text TEXT);
            INSERT INTO person_note VALUES (1, 1, 'PRIVATE: call her after Friday');
            CREATE TABLE person_summary (id INTEGER, person_id INTEGER, text TEXT);
            INSERT INTO person_summary VALUES (1, 1, 'Engineering leader in medtech.');
            CREATE TABLE person_location (id INTEGER, person_id INTEGER, location_id INTEGER);
            INSERT INTO person_location VALUES (1, 1, 7);
            CREATE TABLE locations (id INTEGER, name TEXT);
            INSERT INTO locations VALUES (7, 'Berlin, Germany');
            CREATE TABLE person_skill (id INTEGER, person_id INTEGER, skill_id INTEGER, endorsements_count INTEGER);
            INSERT INTO person_skill VALUES (1, 1, 3, 9), (2, 1, 4, 2);
            CREATE TABLE skills (id INTEGER, name TEXT);
            INSERT INTO skills VALUES (3, 'Team Leadership'), (4, 'Medical Devices');
        """)
        schema = agent.lh2_person_schema(con)
        self.assertIn("locations", schema)  # lookup tables are reported too, names only
        self.assertIn("skills", schema)
        [profile] = agent.extract_lead_profiles(con, schema, {"https://www.linkedin.com/in/eg"})
        self.assertEqual(profile["about"], "Engineering leader in medtech.")
        self.assertEqual(profile["location"], "Berlin, Germany")
        self.assertEqual(profile["skills"], ["Team Leadership", "Medical Devices"])
        self.assertNotIn("PRIVATE", json.dumps(profile))
        self.assertNotIn("location", profile["positions"][0])  # job locations stay internal

    def test_falls_back_to_the_current_job_location(self):
        con = sqlite3.connect(":memory:")
        con.executescript("""
            CREATE TABLE person_external_ids (person_id INTEGER, external_id TEXT, type_group TEXT);
            INSERT INTO person_external_ids VALUES (1, 'eg', 'public');
            CREATE TABLE person_positions (person_id INTEGER, title TEXT, company_name TEXT, start_year INTEGER,
                                           end_year INTEGER, location_name TEXT);
            INSERT INTO person_positions VALUES (1, 'CTO', 'Acme', 2021, NULL, 'Yerevan, Armenia'), (1, 'Dev', 'Old', 2015, 2020, 'Paris');
        """)
        [profile] = agent.extract_lead_profiles(con, agent.lh2_person_schema(con), {"https://www.linkedin.com/in/eg"})
        self.assertEqual(profile["location"], "Yerevan, Armenia")

    def test_fails_safe_on_a_build_without_the_tables(self):
        con = sqlite3.connect(":memory:")
        self.assertEqual(agent.lh2_person_schema(con), {})
        self.assertEqual(agent.extract_lead_profiles(con, {}, {"https://www.linkedin.com/in/ada"}), [])
        con.execute("CREATE TABLE person_positions (person_id INTEGER, title TEXT)")
        # No person_external_ids: skipped with a print, never raised.
        self.assertEqual(agent.extract_lead_profiles(
            con, agent.lh2_person_schema(con), {"https://www.linkedin.com/in/ada"}), [])

    def test_profiles_travel_in_the_batch_and_parity_catches_a_lost_one(self):
        cfg, payload, chunks, problems, (cs, ls, ms, es, ss, demo) = planned()
        self.assertEqual(problems, [])
        self.assertEqual(payload["lead_profiles"], [])
        self.assertNotIn("lh2_schema", payload)
        demo = dict(demo, profiles=[{"profile_url": ls[0]["profile_url"], "about": "A", "location": None,
                                     "current_title": "CTO", "current_company": "Engines",
                                     "positions": [], "skills": ["Go"]}],
                    lh2_schema={"person_positions": ["person_id", "title"]})
        payload = agent.build_ingest_payload(cfg, cs, ls, ms, es, ss, demo, "ok", "")
        self.assertEqual(payload["lh2_schema"], {"person_positions": ["person_id", "title"]})
        chunks, problems = agent.plan_ingest(cfg, payload, cs, ls, ms, es, ss, demo, day="20260807")
        self.assertEqual(problems, [])
        self.assertEqual(sum(len(c["lead_profiles"]) for c in chunks), 1)
        for chunk in chunks:
            chunk["lead_profiles"] = []
        lost = agent.verify_ingest_parity(chunks, cs, ls, ms, es, ss, demo["edu_map"], demo["job_map"],
                                          demo.get("contacts") or [], demo["profiles"])
        self.assertTrue(any("lead_profiles" in p for p in lost))

    def test_the_gateway_caps_match_the_agent_caps(self):
        source = open(INGEST_TS, encoding="utf-8").read()
        self.assertEqual(int(re.search(r"MAX_PROFILE_POSITIONS = (\d+)", source).group(1)), agent.MAX_PROFILE_POSITIONS)
        self.assertEqual(int(re.search(r"MAX_PROFILE_SKILLS = (\d+)", source).group(1)), agent.MAX_PROFILE_SKILLS)
        body = re.search(r"export interface LeadProfileRow \{(.*?)\n\}", source, re.S).group(1)
        fields = set(re.findall(r"readonly (\w+):", body))
        row = agent._ingest_lead_profiles([{"profile_url": "u"}])[0]
        self.assertEqual(set(row), fields)


class LeadLocationTest(unittest.TestCase):
    """Every lead's LinkedIn location (gateway step 030), not only the people
    who replied. Discovered by name like the profiles, keyed by every public
    slug like ADDED_AT_SQL, and fail safe to empty."""

    def lh(self):
        con = sqlite3.connect(":memory:")
        con.row_factory = sqlite3.Row
        con.executescript("""
            CREATE TABLE person_external_ids (person_id INTEGER, external_id TEXT, type_group TEXT);
            INSERT INTO person_external_ids VALUES
              (1, 'ada', 'public'), (1, 'ACoAAA1', 'public'), (1, 'ada-private', 'private'),
              (2, 'bob', 'public'), (3, 'cy', 'public'), (4, 'dee', 'public'), (5, 'eve', 'public');
            CREATE TABLE person_location (id INTEGER, person_id INTEGER, location_id INTEGER);
            INSERT INTO person_location VALUES (1, 1, 7), (2, 5, 8);
            CREATE TABLE locations (id INTEGER, name TEXT);
            INSERT INTO locations VALUES (7, '  Berlin,   Germany '), (8, '   ');
            CREATE TABLE person_positions (person_id INTEGER, title TEXT, start_year INTEGER,
                                           end_year INTEGER, location_name TEXT, is_default INTEGER);
            INSERT INTO person_positions VALUES
              (1, 'CTO', 2020, NULL, 'Paris, France', 1),
              (2, 'Dev', 2015, 2019, 'Old Town', 0),
              (2, 'Lead', 2019, 2022, 'Yerevan, Armenia', 1),
              (3, 'Past', 2010, 2015, 'Nowhere', 0),
              (3, 'Now', 2021, NULL, 'Lisbon, Portugal', 0),
              (5, 'Ops', 2018, NULL, 'Kyiv, Ukraine', 0);
        """)
        return con

    def test_keys_every_public_slug_and_prefers_person_location(self):
        out = agent.extract_locations(self.lh())
        url = "https://www.linkedin.com/in/"
        # person_location -> locations wins over the default job; whitespace collapses.
        self.assertEqual(out[url + "ada"], "Berlin, Germany")
        self.assertEqual(out[url + "ACoAAA1"], "Berlin, Germany")
        self.assertNotIn(url + "ada-private", out)
        # The default position, even with an end year, over a non-default one.
        self.assertEqual(out[url + "bob"], "Yerevan, Armenia")
        # No default: the open position; a closed one never counts.
        self.assertEqual(out[url + "cy"], "Lisbon, Portugal")
        # A blank person_location falls through to the job.
        self.assertEqual(out[url + "eve"], "Kyiv, Ukraine")
        self.assertNotIn(url + "dee", out)

    def test_reads_a_location_column_and_caps_it(self):
        con = sqlite3.connect(":memory:")
        con.executescript("""
            CREATE TABLE person_external_ids (person_id INTEGER, external_id TEXT, type_group TEXT);
            INSERT INTO person_external_ids VALUES (1, 'ada', 'public');
            CREATE TABLE person_location (person_id INTEGER, location_name TEXT);
        """)
        con.execute("INSERT INTO person_location VALUES (1, ?)", ("x" * 500,))
        out = agent.extract_locations(con)
        self.assertEqual(out["https://www.linkedin.com/in/ada"], "x" * agent.MAX_LEAD_LOCATION)

    def test_fails_safe_on_a_build_without_the_tables(self):
        con = sqlite3.connect(":memory:")
        with mock.patch("builtins.print"):
            self.assertEqual(agent.extract_locations(con), {})
        con.execute("CREATE TABLE person_external_ids (person_id INTEGER, external_id TEXT, type_group TEXT)")
        con.execute("INSERT INTO person_external_ids VALUES (1, 'ada', 'public')")
        con.execute("CREATE TABLE person_location (person_id INTEGER, location_id INTEGER)")
        con.execute("CREATE TABLE person_positions (person_id INTEGER, title TEXT)")
        self.assertEqual(agent.extract_locations(con), {})

    def test_extraction_fills_every_lead_and_keeps_the_mappings_value(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "lh.db")
            con = added_at_db(path)
            con.executescript("""
                CREATE TABLE person_location (person_id INTEGER, location_id INTEGER);
                INSERT INTO person_location VALUES (11, 1), (12, 2), (14, 1);
                CREATE TABLE locations (id INTEGER, name TEXT);
                INSERT INTO locations VALUES (1, 'Berlin, Germany'), (2, 'Madrid, Spain');
            """)
            con.commit()
            con.close()
            mapping = dict(ADDED_AT_MAPPING, location="location")
            mapping["query"] = mapping["query"].replace(
                "AS added_at", "AS added_at, CASE WHEN m.person_id = 14 THEN ' Own  value ' END AS location")
            cfg = {"instance_id": "nb", "lh2_db_path": path, "mapping": {"leads": mapping},
                   "sync_steps": False, "sync_messages": False}
            with mock.patch("builtins.print"):
                _, leads, _, _, _, demo = agent.extract_local(cfg, [])
        located = {(l["campaign_id"], agent.slug_from_profile_url(l["profile_url"])): l["location"]
                   for l in leads}
        self.assertEqual(located, {
            # The mapping picked the opaque slug for Alice; it matches all the same.
            ("nb:7", "ACalice"): "Berlin, Germany",
            ("nb:9", "ACalice"): "Berlin, Germany",
            # The mapping picked bob-b; PEI_ONE_SLUG_SQL would pick robert-b.
            ("nb:7", "bob-b"): "Madrid, Spain",
            ("nb:7", "carol-c"): None,
            ("nb:7", "dan-d"): "Own value",
            ("nb:7", "eve-e"): None,
        })
        self.assertEqual(demo["location_sources"], {"mapping": 1, "lh2": 3, "none": 2})

    def test_location_travels_on_the_lead_and_parity_catches_a_change(self):
        cfg = {"instance_id": "nb", "instance_label": "Notebook"}
        cs, ls, ms, ss, demo = extraction()
        ls[0]["location"] = "Berlin, Germany"
        ms = agent.dedupe_messages(ms)
        es = agent.dedupe_events(agent.derive_events("nb", ls))
        payload = agent.build_ingest_payload(cfg, cs, ls, ms, es, ss, demo, "ok", "")
        self.assertEqual(payload["leads"][0]["location"], "Berlin, Germany")
        self.assertIsNone(payload["leads"][1]["location"])
        chunks, problems = agent.plan_ingest(cfg, payload, cs, ls, ms, es, ss, demo, day="20260807")
        self.assertEqual(problems, [])
        chunks[0]["leads"][0]["location"] = "Paris, France"
        changed = agent.verify_ingest_parity(chunks, cs, ls, ms, es, ss, demo["edu_map"], demo["job_map"])
        self.assertTrue(any("location" in p for p in changed))

    def test_the_gateway_cap_matches_the_agent_cap(self):
        self.assertEqual(ts_number(read_ts(INGEST_TS), "MAX_LEAD_LOCATION"), agent.MAX_LEAD_LOCATION)


class RepeatedOutboundTest(unittest.TestCase):
    """A connection-request note appears twice in LinkedIn's thread (sent, then
    again on acceptance); the agent sends it once, at its real send time."""

    def row(self, ext, sent_at, body, direction="out", profile="https://www.linkedin.com/in/eg"):
        return {"instance_id": "nb", "profile_url": profile, "direction": direction, "body": body,
                "sent_at": sent_at, "content_hash": agent.content_hash(body), "external_id": ext,
                "campaign_id": "nb:20", "source": "sync"}

    def test_keeps_the_first_copy_of_a_repeated_note_only(self):
        note = "Hi Ekaterina, saw you in suggestions"
        rows = [self.row("li:2", "2026-10-20T22:13:37Z", note), self.row("li:1", "2026-10-20T16:47:01Z", note),
                self.row("li:3", "2026-10-20T22:14:58Z", "Thanks", direction="in")]
        kept = agent.dedupe_messages(rows)
        self.assertEqual([r["external_id"] for r in kept], ["li:1", "li:3"])

    def test_leaves_inbound_repeats_other_threads_and_legacy_rows_alone(self):
        rows = [self.row("li:1", "2026-10-20T10:00:00Z", "Thanks", direction="in"),
                self.row("li:2", "2026-10-21T10:00:00Z", "Thanks", direction="in"),
                self.row("li:3", "2026-10-20T10:00:00Z", "Hi", profile="https://www.linkedin.com/in/a"),
                self.row("li:4", "2026-10-20T11:00:00Z", "Hi", profile="https://www.linkedin.com/in/b"),
                self.row(None, "2026-10-20T12:00:00Z", "Hello again"),
                self.row(None, "2026-10-20T13:00:00Z", "Hello again")]
        self.assertEqual(len(agent.dedupe_messages(rows)), 6)

if __name__ == "__main__":
    unittest.main(verbosity=2)
