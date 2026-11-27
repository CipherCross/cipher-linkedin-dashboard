-- Step 032: the dashboard inbox and scheduled messages through Linked Helper.
--
-- The dashboard already holds every one-to-one conversation (step 019: the
-- chat-store sync into public.messages). This step adds what an inbox needs on
-- top of that, and the queue that lets a team member write to a lead:
--
-- * lh_inbox_state: one row per notebook -- whether its Linked Helper build can
--   take message jobs (the agent measures the LH methods it would call), what
--   the LH runner was doing, and when the agent last reported.
-- * lh_chats: Linked Helper's canonical chat for each thread. A write needs
--   LH's own chat id and the lead's LH person id; both are local to one
--   notebook's lh.db and exist nowhere else.
-- * lh_pending_messages: a mirror of LH's pending_messages (written, not yet
--   sent) with the state of the chat's send task. The agent sends the full
--   set each time; a row it no longer sends gets gone_at (sent or deleted in
--   LH). No DELETE: a gone row is how a sent message is told from a lost one.
--   LH reuses a pending id once its row is sent or deleted, so a message is
--   identified by (pending_id, lh_created_at), never by the id alone.
-- * lh_message_jobs: the leased work queue dashboard -> agent. A member queues
--   one change per chat at a time (schedule, reschedule, unschedule, edit,
--   cancel_message, cancel_chat); the notebook's agent claims it, applies it
--   through Linked Helper's own API and reports what it read back. The agent
--   never writes lh.db.
--
-- Access: active team members read all four tables and may queue a job in
-- their own name or withdraw one that is still queued. A notebook reads and
-- updates only its own instance's rows; the one row it may INSERT into the
-- queue is an 'unschedule' with origin 'auto_hold' -- the server's reaction to
-- a lead replying before a scheduled message goes out. No DELETE or TRUNCATE
-- is granted to anyone, and the AI SQL sandbox gets no access.

SET ROLE app_owner;

CREATE TABLE public.lh_inbox_state (
    instance_id text NOT NULL,
    capable boolean DEFAULT false NOT NULL,
    error_code text,
    capability jsonb DEFAULT '{}'::jsonb NOT NULL,
    runner_status text,
    li_account_id bigint,
    owner_person_id bigint,
    agent_version text,
    reported_at timestamp with time zone DEFAULT now() NOT NULL,
    chats_synced_at timestamp with time zone,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT lh_inbox_state_pkey PRIMARY KEY (instance_id),
    CONSTRAINT lh_inbox_state_instance_id_fkey FOREIGN KEY (instance_id)
        REFERENCES public.instances(id) ON DELETE CASCADE,
    CONSTRAINT lh_inbox_state_capability_check CHECK (jsonb_typeof(capability) = 'object'),
    CONSTRAINT lh_inbox_state_lengths CHECK (
        coalesce(char_length(error_code), 0) <= 120
        AND coalesce(char_length(runner_status), 0) <= 80
        AND coalesce(char_length(agent_version), 0) <= 40)
);

CREATE TABLE public.lh_chats (
    instance_id text NOT NULL,
    chat_id bigint NOT NULL,
    profile_url text NOT NULL,
    lead_person_id bigint NOT NULL,
    platform text,
    li_thread_id text,
    last_message_at timestamp with time zone,
    lh_last_checked_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT lh_chats_pkey PRIMARY KEY (instance_id, chat_id),
    CONSTRAINT lh_chats_instance_id_fkey FOREIGN KEY (instance_id)
        REFERENCES public.instances(id) ON DELETE CASCADE,
    CONSTRAINT lh_chats_lengths CHECK (
        char_length(profile_url) BETWEEN 1 AND 500
        AND coalesce(char_length(platform), 0) <= 40
        AND coalesce(char_length(li_thread_id), 0) <= 300)
);

CREATE INDEX lh_chats_thread_idx ON public.lh_chats (instance_id, profile_url);

CREATE TABLE public.lh_pending_messages (
    instance_id text NOT NULL,
    pending_id bigint NOT NULL,
    chat_id bigint NOT NULL,
    body text NOT NULL,
    prev_pending_id bigint,
    lh_created_at timestamp with time zone NOT NULL,
    lh_updated_at timestamp with time zone,
    task_id bigint,
    task_status text,
    task_start_at timestamp with time zone,
    last_error text,
    first_seen_at timestamp with time zone DEFAULT now() NOT NULL,
    last_seen_at timestamp with time zone DEFAULT now() NOT NULL,
    gone_at timestamp with time zone,
    CONSTRAINT lh_pending_messages_pkey PRIMARY KEY (instance_id, pending_id, lh_created_at),
    CONSTRAINT lh_pending_messages_instance_id_fkey FOREIGN KEY (instance_id)
        REFERENCES public.instances(id) ON DELETE CASCADE,
    CONSTRAINT lh_pending_messages_lengths CHECK (
        char_length(body) <= 8000
        AND coalesce(char_length(task_status), 0) <= 40
        AND coalesce(char_length(last_error), 0) <= 2000)
);

CREATE INDEX lh_pending_messages_live_idx
    ON public.lh_pending_messages (instance_id, chat_id)
    WHERE gone_at IS NULL;

CREATE TABLE public.lh_message_jobs (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    instance_id text NOT NULL,
    chat_id bigint NOT NULL,
    profile_url text NOT NULL,
    receiver_person_id bigint NOT NULL,
    action text NOT NULL,
    body text,
    start_at timestamp with time zone,
    pending_message_id bigint,
    pending_created_at timestamp with time zone,
    hold_on_reply boolean DEFAULT true NOT NULL,
    origin text DEFAULT 'member' NOT NULL,
    status text DEFAULT 'queued' NOT NULL,
    error_code text,
    error_detail text,
    attempt integer DEFAULT 0 NOT NULL,
    claim_generation integer DEFAULT 0 NOT NULL,
    claimed_by_credential_id uuid,
    lease_expires_at timestamp with time zone,
    not_before timestamp with time zone,
    created_by uuid NOT NULL,
    created_by_name text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    claimed_at timestamp with time zone,
    applied_at timestamp with time zone,
    finished_at timestamp with time zone,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT lh_message_jobs_pkey PRIMARY KEY (id),
    CONSTRAINT lh_message_jobs_instance_id_fkey FOREIGN KEY (instance_id)
        REFERENCES public.instances(id),
    CONSTRAINT lh_message_jobs_credential_fkey FOREIGN KEY (claimed_by_credential_id)
        REFERENCES public.agent_credential(id),
    CONSTRAINT lh_message_jobs_created_by_fkey FOREIGN KEY (created_by)
        REFERENCES public.users(id),
    CONSTRAINT lh_message_jobs_action_check CHECK (
        action IN ('schedule', 'reschedule', 'unschedule', 'edit', 'cancel_message', 'cancel_chat')),
    CONSTRAINT lh_message_jobs_origin_check CHECK (origin IN ('member', 'auto_hold')),
    CONSTRAINT lh_message_jobs_status_check CHECK (
        status IN ('queued', 'claimed', 'applied', 'failed', 'sent', 'cancelled')),
    -- A job that writes text carries it; a job that does not, carries none.
    CONSTRAINT lh_message_jobs_body_check CHECK (
        (action IN ('schedule', 'edit')) = (body IS NOT NULL)
        AND (body IS NULL OR char_length(btrim(body)) BETWEEN 1 AND 8000)),
    -- A job about one pending message names it.
    CONSTRAINT lh_message_jobs_pending_check CHECK (
        action NOT IN ('edit', 'cancel_message') OR pending_message_id IS NOT NULL),
    CONSTRAINT lh_message_jobs_counters_check CHECK (attempt >= 0 AND claim_generation >= 0),
    CONSTRAINT lh_message_jobs_lengths CHECK (
        char_length(profile_url) BETWEEN 1 AND 500
        AND char_length(btrim(created_by_name)) BETWEEN 1 AND 120
        AND coalesce(char_length(error_code), 0) <= 120
        AND coalesce(char_length(error_detail), 0) <= 2000)
);

-- One change per chat at a time: a second job waits for the first to be
-- applied, so two edits can never race inside Linked Helper.
CREATE UNIQUE INDEX lh_message_jobs_one_open_per_chat
    ON public.lh_message_jobs (instance_id, chat_id)
    WHERE status IN ('queued', 'claimed');
CREATE INDEX lh_message_jobs_thread_idx
    ON public.lh_message_jobs (instance_id, profile_url, created_at DESC);
CREATE INDEX lh_message_jobs_claim_idx
    ON public.lh_message_jobs (instance_id, status, created_at);

CREATE TRIGGER touch_lh_inbox_state_updated_at BEFORE UPDATE ON public.lh_inbox_state
    FOR EACH ROW EXECUTE FUNCTION public.touch_updated_at();
CREATE TRIGGER touch_lh_chats_updated_at BEFORE UPDATE ON public.lh_chats
    FOR EACH ROW EXECUTE FUNCTION public.touch_updated_at();
CREATE TRIGGER touch_lh_message_jobs_updated_at BEFORE UPDATE ON public.lh_message_jobs
    FOR EACH ROW EXECUTE FUNCTION public.touch_updated_at();

ALTER TABLE public.lh_inbox_state ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.lh_chats ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.lh_pending_messages ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.lh_message_jobs ENABLE ROW LEVEL SECURITY;

CREATE POLICY lh_inbox_state_machine_actor ON public.lh_inbox_state
    FOR ALL TO app_machine
    USING (instance_id = public.machine_actor_instance())
    WITH CHECK (instance_id = public.machine_actor_instance());
CREATE POLICY lh_inbox_state_active_member ON public.lh_inbox_state
    FOR SELECT TO app_runtime, app_readonly
    USING (public.is_active_team_member());

CREATE POLICY lh_chats_machine_actor ON public.lh_chats
    FOR ALL TO app_machine
    USING (instance_id = public.machine_actor_instance())
    WITH CHECK (instance_id = public.machine_actor_instance());
CREATE POLICY lh_chats_active_member ON public.lh_chats
    FOR SELECT TO app_runtime, app_readonly
    USING (public.is_active_team_member());

CREATE POLICY lh_pending_messages_machine_actor ON public.lh_pending_messages
    FOR ALL TO app_machine
    USING (instance_id = public.machine_actor_instance())
    WITH CHECK (instance_id = public.machine_actor_instance());
CREATE POLICY lh_pending_messages_active_member ON public.lh_pending_messages
    FOR SELECT TO app_runtime, app_readonly
    USING (public.is_active_team_member());

CREATE POLICY lh_message_jobs_member_read ON public.lh_message_jobs
    FOR SELECT TO app_runtime, app_readonly
    USING (public.is_active_team_member());
-- A member queues a job in their own name, and nobody else's.
CREATE POLICY lh_message_jobs_member_insert ON public.lh_message_jobs
    FOR INSERT TO app_runtime
    WITH CHECK (
        public.is_active_team_member()
        AND origin = 'member'
        AND status = 'queued'
        AND created_by = CASE
            WHEN pg_catalog.current_setting('app.actor_id', true) ~* '^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$'
              THEN pg_catalog.current_setting('app.actor_id', true)::uuid
            ELSE NULL::uuid
          END);
-- Withdrawing is the only member update: a job still queued becomes cancelled.
CREATE POLICY lh_message_jobs_member_withdraw ON public.lh_message_jobs
    FOR UPDATE TO app_runtime
    USING (public.is_active_team_member() AND status = 'queued')
    WITH CHECK (public.is_active_team_member() AND status = 'cancelled');

CREATE POLICY lh_message_jobs_machine_read ON public.lh_message_jobs
    FOR SELECT TO app_machine
    USING (instance_id = public.machine_actor_instance());
CREATE POLICY lh_message_jobs_machine_update ON public.lh_message_jobs
    FOR UPDATE TO app_machine
    USING (instance_id = public.machine_actor_instance())
    WITH CHECK (instance_id = public.machine_actor_instance());
-- The server's reaction to a reply, written under the notebook's credential:
-- it can only pause sending in its own instance, never queue text.
CREATE POLICY lh_message_jobs_machine_auto_hold ON public.lh_message_jobs
    FOR INSERT TO app_machine
    WITH CHECK (
        instance_id = public.machine_actor_instance()
        AND origin = 'auto_hold'
        AND action = 'unschedule'
        AND status = 'queued');

REVOKE ALL ON TABLE
    public.lh_inbox_state,
    public.lh_chats,
    public.lh_pending_messages,
    public.lh_message_jobs
    FROM PUBLIC;

GRANT SELECT ON TABLE
    public.lh_inbox_state,
    public.lh_chats,
    public.lh_pending_messages,
    public.lh_message_jobs
    TO app_runtime, app_readonly;
GRANT INSERT ON TABLE public.lh_message_jobs TO app_runtime;
GRANT UPDATE (status, finished_at) ON TABLE public.lh_message_jobs TO app_runtime;

GRANT SELECT, INSERT, UPDATE ON TABLE
    public.lh_inbox_state,
    public.lh_chats,
    public.lh_pending_messages,
    public.lh_message_jobs
    TO app_machine;

RESET ROLE;
