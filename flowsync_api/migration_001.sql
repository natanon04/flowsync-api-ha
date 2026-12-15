-- Run with the database owner in Query Tool on the flowsync database.
BEGIN;

DO $$
BEGIN
    IF current_database() <> 'flowsync' THEN
        RAISE EXCEPTION 'Open Query Tool on the flowsync database';
    END IF;
END
$$;

CREATE SCHEMA IF NOT EXISTS flowsync_app;

CREATE TABLE IF NOT EXISTS flowsync_app.users (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    email text NOT NULL UNIQUE,
    google_sub text UNIQUE,
    role text NOT NULL CHECK (role IN ('admin', 'member')),
    active boolean NOT NULL DEFAULT true
);

CREATE TABLE IF NOT EXISTS flowsync_app.sessions (
    token_hash text PRIMARY KEY,
    user_id bigint NOT NULL REFERENCES flowsync_app.users (id),
    expires_at timestamptz NOT NULL
);

CREATE INDEX IF NOT EXISTS flowsync_sessions_expires_idx
    ON flowsync_app.sessions (expires_at);

CREATE TABLE IF NOT EXISTS flowsync_app.commands (
    user_id bigint NOT NULL REFERENCES flowsync_app.users (id),
    request_id uuid NOT NULL,
    entity_id text NOT NULL,
    requested_state text NOT NULL CHECK (requested_state IN ('on', 'off')),
    outcome text NOT NULL DEFAULT 'pending'
        CHECK (outcome IN ('pending', 'accepted', 'unconfirmed')),
    observed_state text,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, request_id)
);

GRANT CONNECT ON DATABASE flowsync TO flowsync_api;
GRANT USAGE ON SCHEMA flowsync_app TO flowsync_api;
GRANT SELECT, INSERT ON flowsync_app.users TO flowsync_api;
GRANT UPDATE (google_sub, role, active) ON flowsync_app.users TO flowsync_api;
GRANT USAGE ON SEQUENCE flowsync_app.users_id_seq TO flowsync_api;
GRANT SELECT, INSERT, DELETE ON flowsync_app.sessions TO flowsync_api;
GRANT SELECT, INSERT ON flowsync_app.commands TO flowsync_api;
GRANT UPDATE (outcome, observed_state) ON flowsync_app.commands TO flowsync_api;

COMMIT;
