-- Device commands and the evidence for each step. Run on the flowsync database after migration_002.sql.
-- Applying this file does not enable any command.
BEGIN;
CREATE TABLE IF NOT EXISTS flowsync_app.device_commands (
 id uuid PRIMARY KEY,
 user_id bigint NOT NULL REFERENCES flowsync_app.users(id),
 device text NOT NULL,
 action text NOT NULL,
 status text NOT NULL CHECK(status IN ('sent','accepted','confirmed','mismatch','unknown','rejected')),
 checks jsonb NOT NULL,
 observed jsonb,
 created_at timestamptz NOT NULL DEFAULT now(),
 deadline_at timestamptz NOT NULL,
 resolved_at timestamptz
);
CREATE INDEX IF NOT EXISTS device_commands_created_idx ON flowsync_app.device_commands(created_at DESC);
CREATE TABLE IF NOT EXISTS flowsync_app.device_command_events (
 id uuid PRIMARY KEY,
 command_id uuid NOT NULL REFERENCES flowsync_app.device_commands(id),
 event text NOT NULL,
 detail jsonb NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now()
);
GRANT SELECT,INSERT ON flowsync_app.device_commands,flowsync_app.device_command_events TO flowsync_api;
GRANT UPDATE(status,observed,resolved_at) ON flowsync_app.device_commands TO flowsync_api;
COMMIT;
