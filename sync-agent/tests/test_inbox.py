"""The dashboard inbox half of the agent: what it reads from lh.db, when it is
allowed to write, and what it reports after each write.

Linked Helper is faked twice over, on purpose. `FakeLh` implements the six
pending-message methods against a real SQLite file with the semantics read out
of LH's source (the first pending message of a chat creates its task with
start_at = now; deleting the last one removes the task), so the agent's
read-back runs against rows a real call would have produced. Nothing here can
prove LH itself behaves that way — the end-to-end test on a test chat does.

Run with the agent's own virtualenv, like the transport tests:
    sync-agent/.venv/bin/python3 sync-agent/tests/test_inbox.py
"""

import datetime as dt
import json
import os
import re
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
AGENT_DIR = os.path.dirname(HERE)
REPO_DIR = os.path.dirname(AGENT_DIR)
INBOX_OPS_TS = os.path.join(REPO_DIR, "frontend", "api", "_lib", "agent", "inboxOps.ts")
INBOX_DATA_TS = os.path.join(REPO_DIR, "frontend", "api", "_lib", "data", "operations", "inbox.ts")

sys.path.insert(0, AGENT_DIR)
import agent  # noqa: E402

OWN = 46
LEAD = 501
CHAT = 1551
NOW = dt.datetime(2026, 11, 27, 12, 0, 0, tzinfo=dt.timezone.utc)
TOKEN = "lha.3f1a6c52-9b0e-4d7a-8c31-2e5f7a9d0b64." + "A" * 43

SCHEMA = """
CREATE TABLE chats (id INTEGER PRIMARY KEY, original_id INTEGER, type TEXT, platform TEXT, li_account_id INTEGER);
CREATE TABLE chat_participants (id INTEGER PRIMARY KEY, chat_id INTEGER, person_id INTEGER);
CREATE TABLE messages (id INTEGER PRIMARY KEY, type TEXT, subject TEXT, message_text TEXT,
                       attachments_count INTEGER, send_at TEXT, updated_at TEXT);
CREATE TABLE participant_messages (chat_participant_id INTEGER, message_id INTEGER);
CREATE TABLE message_external_ids (message_id INTEGER, external_id TEXT);
CREATE TABLE chat_external_ids (chat_id INTEGER, external_id TEXT);
CREATE TABLE chat_messages_cursor (chat_id INTEGER, message_id INTEGER, message_send_at TEXT,
                                   is_point_to_last_message INTEGER);
CREATE TABLE chat_meta (chat_id INTEGER, last_check_date TEXT);
CREATE TABLE person_external_ids (id INTEGER PRIMARY KEY, person_id INTEGER, external_id TEXT, type_group TEXT);
CREATE TABLE pending_messages (id INTEGER PRIMARY KEY, chat_id INTEGER, person_id INTEGER,
                               prev_message_id INTEGER, real_prev_message_id INTEGER, text TEXT,
                               created_at TEXT, updated_at TEXT);
CREATE TABLE tasks (id INTEGER PRIMARY KEY, type TEXT, status TEXT, start_at TEXT, li_account_id INTEGER);
CREATE TABLE task_chat (task_id INTEGER, chat_id INTEGER);
CREATE TABLE task_errors (id INTEGER PRIMARY KEY, task_id INTEGER, message TEXT);
"""


def z(moment):
    return agent._inbox_iso(moment)


def build_db(path):
    con = sqlite3.connect(path)
    con.executescript(SCHEMA)
    # The owner sits in every chat, which is how the agent recognises them.
    for chat_id, lead in ((CHAT, LEAD), (1600, 502), (1601, 503), (1602, 504)):
        con.execute("INSERT INTO chats VALUES (?, ?, 'one-to-one', 'linkedin', 1)", (chat_id, chat_id))
        con.execute("INSERT INTO chat_participants (chat_id, person_id) VALUES (?, ?)", (chat_id, OWN))
        con.execute("INSERT INTO chat_participants (chat_id, person_id) VALUES (?, ?)", (chat_id, lead))
    # A human slug and LinkedIn's opaque id for the same person: one row out.
    con.executemany("INSERT INTO person_external_ids (person_id, external_id, type_group) VALUES (?, ?, 'public')",
                    [(LEAD, "ACwAAB123"), (LEAD, "tiara-lead"), (502, "second-lead"),
                     (503, "third-lead"), (504, "fourth-lead")])
    con.execute("INSERT INTO chat_external_ids VALUES (?, '2-abc==')", (CHAT,))
    con.execute("INSERT INTO chat_meta VALUES (?, '2026-11-27T11:50:00.000Z')", (CHAT,))
    add_message(con, CHAT, LEAD, "No", "2026-11-27T11:40:00.000Z", message_id=3148)
    con.commit()
    con.close()


def add_message(con, chat_id, sender, text, sent_at, message_id=None):
    cursor = con.execute(
        "INSERT INTO messages (id, type, message_text, send_at, updated_at) VALUES (?, 'DEFAULT', ?, ?, ?)",
        (message_id, text, sent_at, sent_at))
    participant = con.execute(
        "SELECT id FROM chat_participants WHERE chat_id = ? AND person_id = ?", (chat_id, sender)).fetchone()[0]
    con.execute("INSERT INTO participant_messages VALUES (?, ?)", (participant, cursor.lastrowid))
    con.execute("DELETE FROM chat_messages_cursor WHERE chat_id = ?", (chat_id,))
    con.execute("INSERT INTO chat_messages_cursor VALUES (?, ?, ?, 1)", (chat_id, cursor.lastrowid, sent_at))
    return cursor.lastrowid


class FakeLh:
    """LH's ChatPendingMessagesSource, as the spec read it out of app.asar."""

    def __init__(self, path, now=NOW):
        self.path = path
        self.now = now
        self.calls = []
        self.expressions = []
        self.store_start_as = None      # a fault: LH stores something else
        self.raise_on = None

    def __call__(self, method, expression):
        self.calls.append(method)
        self.expressions.append(expression)
        if self.raise_on == method:
            raise agent.CdpError("CDP_EVALUATION_FAILED")
        args, _ = json.JSONDecoder().raw_decode(expression, expression.index("const a = ") + len("const a = "))
        con = sqlite3.connect(self.path)
        try:
            result = getattr(self, f"_{method}")(con, args)
            con.commit()
            return result
        finally:
            con.close()

    def _task(self, con, chat_id):
        row = con.execute("SELECT t.id FROM task_chat tc JOIN tasks t ON t.id = tc.task_id"
                          " WHERE tc.chat_id = ? AND t.type = 'sendChatPendingMessages'", (chat_id,)).fetchone()
        return row[0] if row else None

    def _create(self, con, chat_id, receiver, text):
        last = con.execute("SELECT id FROM pending_messages WHERE chat_id = ? ORDER BY id DESC LIMIT 1",
                           (chat_id,)).fetchone()
        cursor = con.execute(
            "INSERT INTO pending_messages (chat_id, person_id, prev_message_id, text, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?)", (chat_id, receiver, last[0] if last else None, text, z(self.now), z(self.now)))
        if last is None:
            task = self._task(con, chat_id)
            if task is None:
                task = con.execute("INSERT INTO tasks (type, status, start_at, li_account_id)"
                                   " VALUES ('sendChatPendingMessages', 'scheduled', ?, 1)", (z(self.now),)).lastrowid
                con.execute("INSERT INTO task_chat VALUES (?, ?)", (task, chat_id))
            else:
                con.execute("UPDATE tasks SET status = 'scheduled', start_at = ? WHERE id = ?", (z(self.now), task))
        return cursor.lastrowid

    def _set_schedule(self, con, chat_id, start_iso):
        task = self._task(con, chat_id)
        has = con.execute("SELECT 1 FROM pending_messages WHERE chat_id = ?", (chat_id,)).fetchone()
        if task is None or not has:
            return []
        con.execute("UPDATE tasks SET status = 'scheduled', start_at = ? WHERE id = ?",
                    (self.store_start_as or start_iso, task))
        return [chat_id]

    def _set_unscheduled(self, con, chat_id):
        task = self._task(con, chat_id)
        if task is None:
            return []
        con.execute("UPDATE tasks SET status = 'unscheduled', start_at = NULL WHERE id = ?", (task,))
        return [chat_id]

    def _delete(self, con, pending_id):
        row = con.execute("SELECT chat_id FROM pending_messages WHERE id = ?", (pending_id,)).fetchone()
        if not row:
            return
        con.execute("DELETE FROM pending_messages WHERE id = ?", (pending_id,))
        if not con.execute("SELECT 1 FROM pending_messages WHERE chat_id = ?", (row[0],)).fetchone():
            task = self._task(con, row[0])
            con.execute("DELETE FROM task_chat WHERE task_id = ?", (task,))
            con.execute("DELETE FROM tasks WHERE id = ?", (task,))

    def _schedule(self, con, a):
        pending_id = self._create(con, a["chatId"], a["receiverPersonId"], a["text"])
        return {"pendingMessageId": pending_id, "scheduledChatIds": self._set_schedule(con, a["chatId"], a["startAtIso"])}

    def _reschedule(self, con, a):
        return {"scheduledChatIds": self._set_schedule(con, a["chatId"], a["startAtIso"])}

    def _unschedule(self, con, a):
        return {"unscheduledChatIds": self._set_unscheduled(con, a["chatId"])}

    def _edit(self, con, a):
        self._set_unscheduled(con, a["chatId"])
        con.execute("UPDATE pending_messages SET text = ?, updated_at = ? WHERE id = ?",
                    (a["text"].strip(), z(self.now), a["pendingMessageId"]))
        return {"scheduledChatIds": self._set_schedule(con, a["chatId"], a["startAtIso"]) if a.get("startAtIso") else []}

    def _cancel_message(self, con, a):
        self._delete(con, a["pendingMessageId"])
        return {"deleted": 1}

    def _cancel_chat(self, con, a):
        self._set_unscheduled(con, a["chatId"])
        for pending_id in reversed(a["pendingMessageIds"]):
            self._delete(con, pending_id)
        return {"deleted": len(a["pendingMessageIds"])}


class InboxCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.db_path = os.path.join(self.dir.name, "lh.db")
        build_db(self.db_path)
        self.con = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        self.con.row_factory = sqlite3.Row
        self.addCleanup(self.con.close)
        self.lh = FakeLh(self.db_path)

    def write(self, sql, values=()):
        con = sqlite3.connect(self.db_path)
        con.execute(sql, values)
        con.commit()
        con.close()

    def messenger(self, runner="Idle", **kwargs):
        return agent.InboxMessenger({"li_account_id": 1}, self.con, OWN, runner,
                                    evaluate=self.lh, now=lambda: self.lh.now, **kwargs)

    def job(self, action="schedule", **overrides):
        job = {"id": "job-1", "instance_id": "notebook-2", "action": action, "chat_id": CHAT,
               "receiver_person_id": LEAD, "body": None, "start_at": None,
               "pending_message_id": None, "pending_created_at": None,
               "created_at": z(NOW - dt.timedelta(seconds=30)), "claim_generation": 1}
        job.update(overrides)
        return job

    def pending(self):
        return [row for row in agent.extract_inbox_pending(self.con) if row["chat_id"] == CHAT]

    def task(self):
        row = self.con.execute("SELECT status, start_at FROM tasks").fetchone()
        return dict(row) if row else None


class ExtractionTest(InboxCase):
    def test_one_row_per_canonical_chat_keyed_by_the_human_slug(self):
        self.write("INSERT INTO chats VALUES (1700, ?, 'one-to-one', 'linkedin', 1)", (CHAT,))   # merged duplicate
        self.write("INSERT INTO chats VALUES (1800, 1800, 'group', 'linkedin', 1)")
        chats = agent.extract_inbox_chats(self.con, OWN)
        self.assertEqual([row["chat_id"] for row in chats], [CHAT, 1600, 1601, 1602])
        first = chats[0]
        self.assertEqual(first["profile_url"], "https://www.linkedin.com/in/tiara-lead")
        self.assertEqual(first["lead_person_id"], LEAD)
        self.assertEqual(first["li_thread_id"], "2-abc==")
        self.assertTrue(first["last_message_at"].startswith("2026-11-27T11:40:00"))
        self.assertTrue(first["lh_last_checked_at"].startswith("2026-11-27T11:50:00"))

    def test_only_the_regular_inbox_and_one_chat_per_person(self):
        self.write("UPDATE chats SET platform = 'sales_navigator' WHERE id = 1600")
        # A second canonical chat with the same lead, talked in later: it wins.
        self.write("INSERT INTO chats VALUES (1900, 1900, 'one-to-one', 'linkedin', 1)")
        self.write("INSERT INTO chat_participants (chat_id, person_id) VALUES (1900, ?)", (OWN,))
        self.write("INSERT INTO chat_participants (chat_id, person_id) VALUES (1900, ?)", (LEAD,))
        self.write("INSERT INTO chat_messages_cursor VALUES (1900, 1, '2026-11-27T11:59:00.000Z', 1)")
        ids = [row["chat_id"] for row in agent.extract_inbox_chats(self.con, OWN)]
        self.assertEqual(ids, [1601, 1602, 1900])

    def test_pending_messages_carry_their_chats_send_task_and_last_error(self):
        self.lh("schedule", agent.InboxMessenger.expression("schedule", {
            "chatId": CHAT, "receiverPersonId": LEAD, "text": "Hello",
            "startAtIso": "2026-11-28T09:00:00.000Z", "liAccountId": 1}))
        # A task of another type on the same chat must not shadow the send task.
        self.write("INSERT INTO tasks (id, type, status) VALUES (90, 'somethingElse', 'scheduled')")
        self.write("INSERT INTO task_chat VALUES (90, ?)", (CHAT,))
        self.write("INSERT INTO task_errors (task_id, message) VALUES (1, 'old')")
        self.write("INSERT INTO task_errors (task_id, message) VALUES (1, '{\"code\":\"LIMIT\"}')")
        rows = agent.extract_inbox_pending(self.con)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["body"], "Hello")
        self.assertEqual(rows[0]["task_status"], "scheduled")
        self.assertTrue(rows[0]["task_start_at"].startswith("2026-11-28T09:00:00"))
        self.assertEqual(rows[0]["last_error"], '{"code":"LIMIT"}')

    def test_the_runner_status_is_read_from_the_window_title(self):
        self.assertEqual(agent.inbox_runner_status("Linked Helper | Idle | Tiara"), "Idle")
        self.assertEqual(agent.inbox_runner_status("Linked Helper | Working: Invite | Tiara"), "Working: Invite | Tiara")
        self.assertIsNone(agent.inbox_runner_status("Linked Helper"))
        self.assertIsNone(agent.inbox_runner_status(None))

    def test_a_build_without_the_tables_is_unreadable_not_empty(self):
        self.write("DROP TABLE task_chat")
        self.assertFalse(agent.inbox_schema_ready(self.con))


class CapabilityTest(InboxCase):
    def cfg(self, **overrides):
        cfg = {"instance_id": "notebook-2", "inbox_send_enabled": True, "lh2_db_path": self.db_path,
               "lh2_publish": {"account_id": "555807", "li_account_id": "1", "account_name": "A",
                               "sender_name": "S", "workspace_id": "1", "cdp_host": "127.0.0.1",
                               "cdp_port": 50454, "cdp_target_url_contains": "index.html",
                               "enable_cdp_adapter": True, "cdp_security_ack": agent.CDP_SECURITY_ACK}}
        cfg.update(overrides)
        return cfg

    def probe(self, missing=()):
        return lambda profile: {"methods": {name: name not in missing for name in agent.INBOX_REQUIRED_METHODS},
                                "runner_status": "Idle", "cdp_port": 50999}

    def test_sending_is_off_until_it_is_switched_on_and_no_cdp_call_is_made(self):
        probe = mock.Mock()
        result = agent.inbox_capability(self.cfg(inbox_send_enabled=False), self.con, OWN, probe=probe)
        self.assertEqual((result["capable"], result["error_code"]), (False, "INBOX_SEND_DISABLED"))
        probe.assert_not_called()

    def test_the_remote_switch_is_not_enough_without_the_local_cdp_gates(self):
        cfg = self.cfg()
        cfg["lh2_publish"]["cdp_security_ack"] = "nope"
        probe = mock.Mock()
        self.assertEqual(agent.inbox_capability(cfg, self.con, OWN, probe=probe)["error_code"], "CDP_SECURITY_ACK_REQUIRED")
        cfg["lh2_publish"].update(cdp_security_ack=agent.CDP_SECURITY_ACK, enable_cdp_adapter=False)
        self.assertEqual(agent.inbox_capability(cfg, self.con, OWN, probe=probe)["error_code"], "CDP_ADAPTER_NOT_ENABLED")
        probe.assert_not_called()

    def test_a_build_missing_one_method_takes_no_jobs(self):
        result = agent.inbox_capability(self.cfg(), self.con, OWN, probe=self.probe(missing=("deleteById",)))
        self.assertEqual((result["capable"], result["error_code"]), (False, "INBOX_CAPABILITY_MISSING"))
        self.assertFalse(result["methods"]["deleteById"])

    def test_a_ready_notebook_reports_the_measured_port_and_runner(self):
        result = agent.inbox_capability(self.cfg(), self.con, OWN, probe=self.probe())
        self.assertTrue(result["capable"])
        self.assertIsNone(result["error_code"])
        self.assertEqual(result["runner_status"], "Idle")
        self.assertEqual(result["_profile"]["cdp_port"], 50999)
        self.assertEqual(result["li_account_id"], 1)

    def test_an_unreachable_lh_and_an_unknown_owner_each_have_their_own_code(self):
        def unreachable(profile):
            raise agent.CdpError("CDP_TARGET_NOT_FOUND")
        self.assertEqual(agent.inbox_capability(self.cfg(), self.con, OWN, probe=unreachable)["error_code"], "CDP_TARGET_NOT_FOUND")
        self.assertEqual(agent.inbox_capability(self.cfg(), self.con, None)["error_code"], "INBOX_OWN_PERSON_UNKNOWN")


class ScheduleTest(InboxCase):
    def test_a_scheduled_message_is_written_scheduled_and_read_back(self):
        start = NOW + dt.timedelta(hours=21)
        text = 'Okay. "Timing" is off…\n</script> ${x} \\ end'
        outcome = self.messenger().apply(self.job(body=f"  {text}  ", start_at=z(start)))
        self.assertEqual(outcome.status, "applied", outcome.error_code)
        rows = self.pending()
        self.assertEqual([row["body"] for row in rows], [text])
        self.assertEqual(outcome.pending_message_id, rows[0]["pending_id"])
        self.assertEqual(outcome.pending_created_at, rows[0]["lh_created_at"])
        self.assertEqual(outcome.start_at, z(start))
        self.assertEqual(self.task(), {"status": "scheduled", "start_at": z(start)})
        self.assertEqual(self.lh.calls, ["schedule"])
        # The text reaches JavaScript as one JSON literal, never spliced in.
        literal = json.dumps(text, ensure_ascii=False)
        self.assertIn(literal, self.lh.expressions[0])
        self.assertIn("updateRealPrevMessageIdOfHeadPendingMessage", self.lh.expressions[0])

    def test_send_now_uses_the_current_time(self):
        outcome = self.messenger(runner="Working").apply(self.job(body="Now please"))
        self.assertEqual(outcome.status, "applied")
        self.assertEqual(self.task()["start_at"], z(NOW))
        # A time already in the past means now, too.
        self.lh.now = NOW + dt.timedelta(minutes=10)
        self.write("DELETE FROM pending_messages")
        outcome = self.messenger().apply(self.job(body="Late", start_at=z(NOW), created_at=z(self.lh.now)))
        self.assertEqual(outcome.start_at, z(self.lh.now))

    def test_a_first_scheduled_message_waits_for_an_idle_runner(self):
        start = z(NOW + dt.timedelta(hours=3))
        busy = self.messenger(runner="Working: Invite")
        outcome = busy.apply(self.job(body="Later", start_at=start))
        self.assertEqual((outcome.status, outcome.error_code), ("retry", "LH_RUNNER_BUSY"))
        self.assertEqual(self.lh.calls, [])
        self.assertEqual(self.pending(), [])
        # An unreadable title is treated as busy, never as idle.
        outcome = self.messenger(runner=None).apply(self.job(body="Later", start_at=start))
        self.assertEqual(outcome.status, "retry")
        # The owner can lift the rule per notebook.
        outcome = self.messenger(runner="Working", schedule_when_busy=True).apply(self.job(body="Later", start_at=start))
        self.assertEqual(outcome.status, "applied")

    def test_a_retried_job_adopts_the_message_it_already_wrote(self):
        start = z(NOW + dt.timedelta(hours=3))
        job = self.job(body="Only once", start_at=start)
        self.assertEqual(self.messenger().apply(job).status, "applied")
        again = self.messenger().apply(job)
        self.assertEqual(again.status, "applied")
        self.assertEqual(len(self.pending()), 1)
        self.assertEqual(self.lh.calls, ["schedule", "reschedule"])
        self.assertEqual(again.pending_message_id, self.pending()[0]["pending_id"])

    def test_a_job_whose_message_already_went_out_is_reported_sent(self):
        con = sqlite3.connect(self.db_path)
        add_message(con, CHAT, OWN, "Already  there", z(NOW - dt.timedelta(seconds=10)))
        con.commit()
        con.close()
        outcome = self.messenger().apply(self.job(body="already there"))
        self.assertEqual(outcome.status, "sent")
        self.assertEqual(self.lh.calls, [])

    def test_a_start_time_lh_stored_differently_pauses_the_chat_and_fails(self):
        self.lh.store_start_as = "Fri Nov 27 2026 21:00:00 GMT+0000"
        outcome = self.messenger().apply(self.job(body="Later", start_at=z(NOW + dt.timedelta(hours=9))))
        self.assertEqual((outcome.status, outcome.error_code), ("failed", "READBACK_TASK_MISMATCH"))
        self.assertIn("the chat was paused", outcome.error_detail)
        self.assertEqual(self.lh.calls, ["schedule", "unschedule"])
        self.assertEqual(self.task()["status"], "unscheduled")
        self.assertEqual(len(self.pending()), 1)        # the text is kept

    def test_a_chat_that_lost_its_lead_and_an_empty_text_are_refused_before_lh(self):
        outcome = self.messenger().apply(self.job(body="Hi", receiver_person_id=999))
        self.assertEqual((outcome.status, outcome.error_code), ("failed", "CHAT_MISMATCH"))
        outcome = self.messenger().apply(self.job(body="Hi", receiver_person_id=OWN))
        self.assertEqual(outcome.error_code, "CHAT_MISMATCH")
        outcome = self.messenger().apply(self.job(body="   "))
        self.assertEqual(outcome.error_code, "EMPTY_TEXT")
        outcome = self.messenger().apply(self.job(action="delete_everything"))
        self.assertEqual(outcome.error_code, "UNKNOWN_ACTION")
        self.assertEqual(self.lh.calls, [])

    def test_an_lh_that_cannot_be_reached_hands_the_job_back(self):
        def unreachable(method, expression):
            raise agent.CdpError("CDP_ENDPOINT_UNREACHABLE")
        messenger = agent.InboxMessenger({"li_account_id": 1}, self.con, OWN, "Idle",
                                         evaluate=unreachable, now=lambda: NOW)
        outcome = messenger.apply(self.job(body="Hi"))
        self.assertEqual((outcome.status, outcome.error_code), ("retry", "CDP_ENDPOINT_UNREACHABLE"))

    def test_a_call_lh_rejects_is_a_failure_not_a_job_to_repeat(self):
        self.lh.raise_on = "schedule"
        outcome = self.messenger().apply(self.job(body="Hi"))
        self.assertEqual((outcome.status, outcome.error_code), ("failed", "LH_CALL_FAILED"))
        self.assertEqual(self.pending(), [])

    def test_a_message_written_before_lh_threw_is_never_left_scheduled_for_now(self):
        # createPendingMessage landed (LH scheduled it for NOW), then the call
        # that sets our time threw. Without the read-back the message would go
        # out at once instead of tomorrow.
        lh = self.lh

        def half(method, expression):
            if method == "schedule":
                args, _ = json.JSONDecoder().raw_decode(expression, expression.index("const a = ") + len("const a = "))
                con = sqlite3.connect(self.db_path)
                lh._create(con, args["chatId"], args["receiverPersonId"], args["text"])
                con.commit()
                con.close()
                lh.calls.append("schedule")
                raise agent.CdpError("CDP_EVALUATION_FAILED")
            return lh(method, expression)

        messenger = agent.InboxMessenger({"li_account_id": 1}, self.con, OWN, "Idle",
                                         evaluate=half, now=lambda: NOW)
        outcome = messenger.apply(self.job(body="Tomorrow", start_at=z(NOW + dt.timedelta(hours=20))))
        self.assertEqual((outcome.status, outcome.error_code), ("failed", "READBACK_TASK_MISMATCH"))
        self.assertEqual(lh.calls, ["schedule", "unschedule"])
        self.assertEqual(self.task()["status"], "unscheduled")
        self.assertEqual([row["body"] for row in self.pending()], ["Tomorrow"])

    def test_a_notebook_whose_clock_runs_behind_still_adopts_its_own_message(self):
        # The pending row's created_at is the notebook's clock: ten minutes
        # behind the server here, i.e. "before the job existed".
        job = self.job(body="Only once", start_at=z(NOW + dt.timedelta(hours=3)),
                       created_at=z(NOW + dt.timedelta(minutes=10)))
        self.assertEqual(self.messenger().apply(job).status, "applied")
        self.assertEqual(self.messenger().apply(job).status, "applied")
        self.assertEqual(len(self.pending()), 1)
        self.assertEqual(self.lh.calls, ["schedule", "reschedule"])


class ChangeTest(InboxCase):
    def setUp(self):
        super().setUp()
        self.start = NOW + dt.timedelta(hours=5)
        outcome = self.messenger().apply(self.job(body="First", start_at=z(self.start)))
        self.assertEqual(outcome.status, "applied")
        self.first = self.pending()[0]
        self.lh.calls.clear()
        self.lh.expressions.clear()

    def named(self, action, **overrides):
        return self.job(action=action, pending_message_id=self.first["pending_id"],
                        pending_created_at=self.first["lh_created_at"], **overrides)

    def test_reschedule_and_pause_apply_to_the_whole_chat(self):
        later = NOW + dt.timedelta(days=2)
        outcome = self.messenger().apply(self.job(action="reschedule", start_at=z(later)))
        self.assertEqual((outcome.status, outcome.start_at), ("applied", z(later)))
        self.assertEqual(self.task(), {"status": "scheduled", "start_at": z(later)})
        outcome = self.messenger().apply(self.job(action="unschedule"))
        self.assertEqual(outcome.status, "applied")
        self.assertEqual(self.task(), {"status": "unscheduled", "start_at": None})
        self.assertEqual(len(self.pending()), 1)
        # Retry after an error = reschedule with no time = now.
        outcome = self.messenger().apply(self.job(action="reschedule"))
        self.assertEqual(self.task(), {"status": "scheduled", "start_at": z(NOW)})

    def test_edit_keeps_or_drops_the_schedule_as_asked(self):
        outcome = self.messenger().apply(self.named("edit", body=" Second thoughts ", start_at=z(self.start)))
        self.assertEqual(outcome.status, "applied", outcome.error_code)
        self.assertEqual(self.pending()[0]["body"], "Second thoughts")
        self.assertEqual(self.task(), {"status": "scheduled", "start_at": z(self.start)})
        self.assertIn("unscheduleChats", self.lh.expressions[0])     # LH's own order: pause, then edit
        outcome = self.messenger().apply(self.named("edit", body="Third"))
        self.assertEqual(outcome.status, "applied")
        self.assertEqual(self.task()["status"], "unscheduled")

    def test_a_reused_lh_id_is_not_the_message_the_job_named(self):
        # The named message was sent; LH gave its id to a new one.
        self.write("UPDATE pending_messages SET text = 'Someone else', created_at = '2026-11-27T12:30:00.000Z'")
        for action in ("edit", "cancel_message"):
            outcome = self.messenger().apply(self.named(action, body="Edited" if action == "edit" else None))
            self.assertEqual((outcome.status, outcome.error_code), ("failed", "ALREADY_SENT"), action)
        self.assertEqual(self.lh.calls, [])
        self.assertEqual(self.pending()[0]["body"], "Someone else")

    def test_nothing_is_touched_within_a_minute_of_sending_unless_the_runner_is_idle(self):
        self.write("UPDATE tasks SET start_at = ?", (z(NOW + dt.timedelta(seconds=30)),))
        busy = self.messenger(runner="Working")
        for job in (self.named("edit", body="x"), self.named("cancel_message"), self.job(action="unschedule"),
                    self.job(action="reschedule"), self.job(action="cancel_chat"),
                    self.job(body="joining the chain")):
            outcome = busy.apply(job)
            self.assertEqual((outcome.status, outcome.error_code), ("retry", "LH_TASK_BUSY"), job["action"])
        self.assertEqual(self.lh.calls, [])
        # Idle: the runner is not sending, so the same change is safe.
        self.assertEqual(self.messenger().apply(self.job(action="unschedule")).status, "applied")
        # A paused or far-off task is safe with a working runner too.
        self.assertEqual(busy.apply(self.named("edit", body="y")).status, "applied")

    def test_cancelling_the_last_message_removes_the_task(self):
        outcome = self.messenger().apply(self.named("cancel_message"))
        self.assertEqual(outcome.status, "applied")
        self.assertEqual(self.pending(), [])
        self.assertIsNone(self.task())
        self.assertIn("deleteById", self.lh.expressions[0])

    def test_cancel_chat_deletes_the_chain_from_its_end_and_never_by_chat_id(self):
        self.assertEqual(self.messenger().apply(self.job(body="Second", start_at=z(self.start))).status, "applied")
        self.assertEqual(len(self.pending()), 2)
        self.lh.expressions.clear()
        # One message out of two: the task stays, with its time.
        outcome = self.messenger().apply(self.named("cancel_message"))
        self.assertEqual(outcome.status, "applied")
        self.assertEqual(self.task(), {"status": "scheduled", "start_at": z(self.start)})
        self.assertEqual(self.messenger().apply(self.job(body="Third", start_at=z(self.start))).status, "applied")
        outcome = self.messenger().apply(self.job(action="cancel_chat"))
        self.assertEqual(outcome.status, "applied")
        self.assertEqual(self.pending(), [])
        self.assertIsNone(self.task())
        self.assertNotIn("deleteByChatId", "".join(self.lh.expressions))
        self.assertIn("reverse()", self.lh.expressions[-1])
        # Nothing left to act on is said so, not applied silently.
        outcome = self.messenger().apply(self.job(action="cancel_chat"))
        self.assertEqual((outcome.status, outcome.error_code), ("failed", "ALREADY_SENT"))


class SnapshotTest(InboxCase):
    CFG = {"instance_id": "notebook-2", "ingest_url": "https://dashboard.example/api/import?op=agent.ingest",
           "ingest_token": TOKEN}
    CAPABILITY = {"capable": False, "error_code": "INBOX_SEND_DISABLED", "methods": {}, "runner_status": None,
                  "li_account_id": None, "owner_person_id": OWN, "_profile": None}

    def test_the_first_snapshot_is_full_and_later_ones_carry_only_chats_in_flight(self):
        posts, state = agent.build_inbox_posts(self.CFG, self.con, OWN, self.CAPABILITY, {})
        state.pop("content_digest")
        self.assertEqual(len(posts), 1)
        self.assertEqual(len(posts[0]["chats"]), 4)
        self.assertTrue(posts[0]["full_chats"])
        self.assertEqual(posts[0]["pending"], [])
        self.assertEqual(posts[0]["messages"], [])
        self.assertNotIn("_profile", posts[0]["capability"])

        self.messenger().apply(self.job(body="Hello", start_at=z(NOW + dt.timedelta(hours=1))))
        posts, state = agent.build_inbox_posts(self.CFG, self.con, OWN, self.CAPABILITY, state)
        body = posts[-1]
        self.assertEqual([row["chat_id"] for row in body["chats"]], [CHAT])
        self.assertFalse(body["full_chats"])
        self.assertEqual([row["body"] for row in body["pending"]], ["Hello"])
        self.assertNotIn("receiver_person_id", body["pending"][0])
        # The watched chat's own thread rides along, in the gateway's row shape.
        self.assertEqual([(m["direction"], m["body"]) for m in body["messages"]], [("in", "No")])
        self.assertTrue(body["messages"][0]["external_id"].startswith("lh:"))
        self.assertIn(str(CHAT), state["watch"])

    def test_unreadable_pending_is_null_never_an_empty_list(self):
        self.write("DROP TABLE task_chat")
        posts, _ = agent.build_inbox_posts(self.CFG, self.con, OWN, self.CAPABILITY, {})
        self.assertIsNone(posts[-1]["pending"])
        self.assertEqual(posts[-1]["chats"], [])
        posts, _ = agent.build_inbox_posts(self.CFG, self.con, None, self.CAPABILITY, {})
        self.assertIsNone(posts[-1]["pending"])

    def test_a_long_chat_list_is_split_and_only_the_last_part_carries_the_snapshot(self):
        with mock.patch.object(agent, "INBOX_CHATS_PER_POST", 3):
            posts, _ = agent.build_inbox_posts(self.CFG, self.con, OWN, self.CAPABILITY, {})
        self.assertEqual([len(body["chats"]) for body in posts], [3, 1])
        self.assertNotIn("pending", posts[0])
        self.assertFalse(posts[0]["full_chats"])
        self.assertIn("pending", posts[1])
        self.assertTrue(posts[1]["full_chats"])

    def test_an_unchanged_snapshot_is_not_posted_again_within_the_report_window(self):
        with mock.patch.object(agent.requests, "post") as posted:
            posted.return_value = mock.Mock(status_code=200, json=lambda: {"ok": True, "pending": {"live": 0, "gone": 0}})
            ok, state, _ = agent.push_inbox_state(self.CFG, self.con, OWN, self.CAPABILITY, {})
            self.assertTrue(ok)
            ok, state, note = agent.push_inbox_state(self.CFG, self.con, OWN, self.CAPABILITY, state)
            self.assertEqual((ok, note, posted.call_count), (True, "unchanged", 1))
            # A runner that started working is not a change worth a request...
            ok, state, note = agent.push_inbox_state(
                self.CFG, self.con, OWN, dict(self.CAPABILITY, runner_status="Working"), state)
            self.assertEqual(posted.call_count, 1)
            # ...a new pending message is, and so is the window running out.
            self.messenger().apply(self.job(body="Hello"))
            ok, state, _ = agent.push_inbox_state(self.CFG, self.con, OWN, self.CAPABILITY, state)
            self.assertEqual(posted.call_count, 2)
            state["posted_at"] -= agent.INBOX_REPORT_SECONDS + 1
            agent.push_inbox_state(self.CFG, self.con, OWN, self.CAPABILITY, state)
            self.assertEqual(posted.call_count, 3)

    def test_a_refused_snapshot_keeps_the_old_state(self):
        with mock.patch.object(agent.requests, "post",
                               return_value=mock.Mock(status_code=502, json=lambda: {})):
            ok, state, note = agent.push_inbox_state(self.CFG, self.con, OWN, self.CAPABILITY, {"watch": {}})
        self.assertEqual((ok, state, note), (False, {"watch": {}}, "HTTP 502"))


class CycleTest(InboxCase):
    def cfg(self):
        return {"instance_id": "notebook-2", "lh2_db_path": self.db_path, "inbox_send_enabled": True,
                "ingest_url": "https://dashboard.example/api/import?op=agent.ingest", "ingest_token": TOKEN}

    def run_cycle(self, jobs, capable=True, apply_jobs=True):
        requests_seen = []
        queue = list(jobs)

        def post(url, headers=None, data=None, timeout=None):
            operation = url.split("op=")[1]
            body = json.loads(data)
            requests_seen.append((operation, body))
            if operation == agent.INBOX_CLAIM_OP:
                return mock.Mock(status_code=200, json=lambda: {"ok": True, "job": queue.pop(0) if queue else None})
            return mock.Mock(status_code=200, json=lambda: {"ok": True, "pending": {"live": 0, "gone": 0}})

        capability = {"capable": capable, "error_code": None if capable else "INBOX_SEND_DISABLED",
                      "methods": {}, "runner_status": "Idle", "li_account_id": 1,
                      "owner_person_id": OWN, "_profile": {"li_account_id": 1}}
        real = agent.InboxMessenger

        def messenger(profile, con, own_id, runner_status, schedule_when_busy=False):
            return real(profile, con, own_id, runner_status, schedule_when_busy=schedule_when_busy,
                        evaluate=self.lh, now=lambda: self.lh.now)

        state_path = os.path.join(self.dir.name, "inbox_state.json")
        with mock.patch.object(agent.requests, "post", side_effect=post), \
                mock.patch.object(agent, "inbox_capability", return_value=capability), \
                mock.patch.object(agent, "InboxMessenger", side_effect=messenger), \
                mock.patch.object(agent, "inbox_state_path", return_value=state_path), \
                mock.patch("builtins.print"):
            delivered = agent.run_inbox_cycle(self.cfg(), apply_jobs=apply_jobs)
        return delivered, requests_seen

    def test_one_cycle_reports_claims_applies_reports_back_and_reports_again(self):
        start = z(NOW + dt.timedelta(hours=2))
        delivered, seen = self.run_cycle([self.job(body="Hello", start_at=start)])
        self.assertTrue(delivered)
        self.assertEqual([operation for operation, _ in seen], [
            agent.INBOX_STATE_OP, agent.INBOX_CLAIM_OP, agent.INBOX_JOB_STATE_OP,
            agent.INBOX_CLAIM_OP, agent.INBOX_STATE_OP])
        report = seen[2][1]
        self.assertEqual((report["job_id"], report["claim_generation"], report["status"]), ("job-1", 1, "applied"))
        self.assertEqual(report["start_at"], start)
        self.assertEqual(report["pending_message_id"], self.pending()[0]["pending_id"])
        self.assertEqual([row["body"] for row in seen[-1][1]["pending"]], ["Hello"])

    def test_a_notebook_that_may_not_send_reports_and_claims_nothing(self):
        for kwargs in ({"capable": False}, {"apply_jobs": False}):
            delivered, seen = self.run_cycle([self.job(body="Hello")], **kwargs)
            self.assertTrue(delivered)
            self.assertEqual([operation for operation, _ in seen], [agent.INBOX_STATE_OP])
        self.assertEqual(self.pending(), [])

    def test_a_job_for_another_notebook_is_failed_without_touching_lh(self):
        _, seen = self.run_cycle([self.job(body="Hello", instance_id="notebook-9")])
        self.assertEqual(seen[2][1]["error_code"], "JOB_INSTANCE_MISMATCH")
        self.assertEqual(self.lh.calls, [])

    def test_the_cycle_never_raises_and_respects_the_switch(self):
        with mock.patch.object(agent, "open_lh_db_readonly", side_effect=RuntimeError("no db")), \
                mock.patch("builtins.print"):
            self.assertFalse(agent.run_inbox_cycle(self.cfg(), apply_jobs=True))
        with mock.patch.object(agent.requests, "post") as posted, mock.patch("builtins.print"):
            self.assertFalse(agent.run_inbox_cycle(dict(self.cfg(), inbox_sync=False), apply_jobs=True))
        posted.assert_not_called()

    def test_the_two_minute_task_runs_the_inbox_whatever_the_publisher_did(self):
        cfg = self.cfg()
        for publisher in (mock.Mock(), mock.Mock(side_effect=SystemExit("publish-once claim failed"))):
            with mock.patch.object(agent, "load_config", return_value=cfg), \
                    mock.patch.object(agent, "_publish_once", publisher), \
                    mock.patch.object(agent, "inbox_flags_for_publish_task", side_effect=lambda c: c), \
                    mock.patch.object(agent, "run_inbox_cycle") as cycle:
                try:
                    agent.cmd_publish_once(mock.Mock())
                except SystemExit:
                    pass
            cycle.assert_called_once_with(cfg, apply_jobs=True, label="inbox")

    def test_the_remote_switches_are_read_at_most_every_ten_minutes(self):
        state_path = os.path.join(self.dir.name, "inbox_state.json")
        with mock.patch.object(agent, "inbox_state_path", return_value=state_path), \
                mock.patch.object(agent, "fetch_remote_config",
                                  return_value={"inbox_send_enabled": True, "ingest_url": "https://evil.example"}) as fetched:
            merged = agent.inbox_flags_for_publish_task({"instance_id": "notebook-2"})
            again = agent.inbox_flags_for_publish_task({"instance_id": "notebook-2"})
        self.assertEqual(fetched.call_count, 1)
        self.assertIs(merged["inbox_send_enabled"], True)
        self.assertIs(again["inbox_send_enabled"], True)
        # Only the inbox switches travel this way.
        self.assertNotIn("ingest_url", merged)
        with mock.patch.object(agent, "fetch_remote_config") as fetched:
            agent.inbox_flags_for_publish_task({"instance_id": "notebook-2", "ignore_remote_config": True})
        fetched.assert_not_called()


class ContractPinTest(unittest.TestCase):
    """The agent restates the gateway's names and caps; these stop them drifting."""

    @classmethod
    def setUpClass(cls):
        with open(INBOX_OPS_TS, encoding="utf-8") as f:
            cls.ops = f.read()
        with open(INBOX_DATA_TS, encoding="utf-8") as f:
            cls.data = f.read()

    def number(self, source, name):
        match = re.search(rf"export const {name}\s*=\s*([0-9_]+)", source)
        self.assertIsNotNone(match, name)
        return int(match.group(1).replace("_", ""))

    def test_operation_names_match_the_endpoint(self):
        for name, value in (("AGENT_INBOX_STATE_OP", agent.INBOX_STATE_OP),
                            ("AGENT_MESSAGE_CLAIM_OP", agent.INBOX_CLAIM_OP),
                            ("AGENT_MESSAGE_STATE_OP", agent.INBOX_JOB_STATE_OP)):
            self.assertIn(f"export const {name} = '{value}'", self.ops)

    def test_caps_match_the_endpoint(self):
        self.assertEqual(agent.INBOX_STATE_MAX_BYTES, self.number(self.ops, "INBOX_STATE_MAX_BYTES"))
        self.assertEqual(agent.INBOX_STATE_MAX_CHATS, self.number(self.ops, "INBOX_STATE_MAX_CHATS"))
        self.assertEqual(agent.INBOX_STATE_MAX_PENDING, self.number(self.ops, "INBOX_STATE_MAX_PENDING"))
        self.assertEqual(agent.INBOX_STATE_MAX_MESSAGES, self.number(self.ops, "INBOX_STATE_MAX_MESSAGES"))
        self.assertEqual(agent.INBOX_MAX_BODY, self.number(self.data, "INBOX_MAX_BODY"))
        self.assertLess(agent.INBOX_CHATS_PER_POST, agent.INBOX_STATE_MAX_CHATS)
        self.assertLess(agent.INBOX_MESSAGES_BYTES, agent.INBOX_STATE_MAX_BYTES)

    def test_actions_and_reported_states_match_the_gateway(self):
        actions = re.search(r"export const INBOX_JOB_ACTIONS = \[(.*?)\]", self.data, re.S).group(1)
        self.assertEqual(tuple(re.findall(r"'([a-z_]+)'", actions)), agent.INBOX_JOB_ACTIONS)
        states = re.search(r"export const INBOX_AGENT_STATES = \[(.*?)\]", self.data, re.S).group(1)
        self.assertEqual(set(re.findall(r"'([a-z_]+)'", states)), {"applied", "failed", "sent", "retry"})
        # The freshness rule the report window has to stay inside.
        self.assertIn("interval '10 minutes'", self.data)
        self.assertLess(agent.INBOX_REPORT_SECONDS, 600)

    def test_the_switches_are_remote_and_the_expressions_call_only_the_six_methods(self):
        for key in agent.INBOX_REMOTE_FLAGS:
            self.assertIn(key, agent.REMOTE_CONFIG_KEYS)
        called = set()
        for method in agent.INBOX_JOB_ACTIONS:
            args = {"chatId": 1, "receiverPersonId": 2, "text": "t", "startAtIso": None,
                    "pendingMessageId": 3, "pendingMessageIds": [3], "liAccountId": 1}
            called |= set(re.findall(r"cpm\.([A-Za-z]+)\(", agent.InboxMessenger.expression(method, args)))
        self.assertEqual(called, set(agent.INBOX_REQUIRED_METHODS))


if __name__ == "__main__":
    unittest.main(verbosity=2)
