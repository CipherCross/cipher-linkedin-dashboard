# Dashboard inbox + scheduled messages through Linked Helper: open work

Built 2026-11-27 (ledger step 032, gateway ops, agent 1.32.0, `#/inbox`). How it works
is in `AGENTS.md` → "Dashboard inbox and scheduled messages". This file holds only what
is not done. Delete it when the list is empty.

The write path into Linked Helper has **never run against a real LH**. Everything the
agent calls was read out of LH 2.140.18's source (`ChatPendingMessagesSource`) and is
exercised against a fake with the same semantics. Sending is nevertheless on for all
four notebooks (see section 2), so the first real message is that test.

## 1. End-to-end test on a test chat (before enabling sending anywhere)

Use a chat with a second account of ours or a colleague, never a lead. On the notebook:
set `inbox_send_enabled: true` for that notebook only, confirm `lh2_publish` has
`enable_cdp_adapter` and `cdp_security_ack`, then drive everything from `#/inbox` and
run `python3 agent.py message-once` by hand after each step (or wait two minutes).

1. **Schedule +5 min, runner stopped.** Expect `pending_messages` row, `tasks.status =
   'scheduled'`, `start_at` = the requested time (ISO, `Z`). Start the runner: the
   message must go out at that time, not at once. This also answers whether a `Date`
   passed through `source.*` reaches the main process as a date — if `start_at` is not
   an ISO instant the agent reports `READBACK_TASK_MISMATCH` and pauses the chat.
2. **Time +30 min (so nothing sends):** edit → text and time; pause → `unscheduled`,
   text kept; change time; a second message → chain of two; cancel one (task stays);
   cancel all (no task left, no orphan). The agent's own read-back checks each; compare
   with what LH's Inbox shows after reopening the chat.
3. **Send now with the runner working.** Expect it to go out on the runner's next pass
   and the job to turn `sent` within one cycle.
4. **Reply before the send.** Schedule +30 min, reply from the other account, let LH
   check the chat. Expect an `auto_hold` unschedule job and the chat paused. Separately,
   with "Pause it if the lead replies first" unticked: record what LH itself does with a
   message whose `real_prev_message_id` is no longer the last message (unknown today).
5. **Runner busy while scheduling a first message for later.** Expect the job to wait
   as `LH_RUNNER_BUSY` and apply once the runner is idle. Decide from this whether
   `inbox_schedule_when_busy` should become the default: with a runner that works all
   day, "wait for idle" means a scheduled message is only handed to LH in the evening.
6. **Window title.** Confirm the agent reads `Idle` from the renderer's `document.title`
   (`message-once` prints "sending ready" and the Inbox shows the runner note). If the
   status is not in the title on this build, every guard treats the runner as busy.

## 2. Rollout

Done on 2026-11-27: ledger step 032 applied on production (32/32, verified), `main`
pushed and deployed, the three inbox reads run against production, and agent 1.32.0
published and verified with the notebooks' public key. Every notebook reports chats and
pending messages read-only; sending is off everywhere.

Sending was switched on for all four notebooks on 2026-11-27 (owner's decision, before
the test in section 1): `inbox_send_enabled: true` in each `instances.config`. All four
report capable, with the six LH methods measured present. **None of them reports a runner
status** — the agent does not find `Idle` in the window title on these builds (section 1,
item 6) — so every guard treats the runner as busy. Without more, a chat's first message scheduled
for later would wait as `LH_RUNNER_BUSY` until it expired, so `inbox_schedule_when_busy:
true` was set on all four the same day (owner's decision). The accepted risk: LH gives a
chat's first pending message `start_at = now` before our time is applied in the same
call, so a working runner could send it early. The read-back would not catch that — the
message would simply be gone and reported sent. The other guard still applies: nothing
touches a chat within 60 seconds of its send time. The proper fix is to find where these
LH builds show the runner status and drop the key again. To switch sending off, set
`inbox_send_enabled` to false.

Still to do:

1. Promote 032 into `PROTECTED_PATHS` / `IMMUTABLE_BASELINE` in the next session (the
   convention: the session after the one that applied it).
2. Run section 1 on one notebook with a test chat; it is still the only proof that LH
   sends at the stored time. Sending is already on.
3. uitop: apply ledger steps up to 032 there before it gets this build (it deploys by
   hand).

## 3. Known limits

- A reply reaches the dashboard only after LH itself has checked that chat and the agent
  has run; the thread header shows LH's last check time.
- One send time per chat: every message waiting in a chat goes out together.
- Message bodies in `messages` are stored cut to 2,000 characters, so a longer sent
  message shows cut in the thread (the pending text is kept in full, 8,000).
- Sales Navigator and Recruiter chats are not listed.
- Request volume: with sending enabled a notebook makes one claim every two minutes and
  a snapshot at most every eight (immediately on change).
