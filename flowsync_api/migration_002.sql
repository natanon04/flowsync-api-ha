BEGIN;
CREATE TABLE IF NOT EXISTS flowsync_app.records (
 id uuid PRIMARY KEY,
 kind text NOT NULL CHECK(kind IN ('work','inspection','batch','receipt','filter_change','calibration','repair','incident','report')),
 user_id bigint NOT NULL REFERENCES flowsync_app.users(id),
 version integer NOT NULL DEFAULT 1,
 payload jsonb NOT NULL,
 actual_at timestamptz NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now(),
 updated_at timestamptz NOT NULL DEFAULT now(),
 request_hash text NOT NULL,
 cancelled boolean NOT NULL DEFAULT false
);
CREATE INDEX IF NOT EXISTS records_created_idx ON flowsync_app.records(created_at DESC);
CREATE TABLE IF NOT EXISTS flowsync_app.audit (
 id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
 actor_id bigint NOT NULL REFERENCES flowsync_app.users(id),
 record_id uuid REFERENCES flowsync_app.records(id),
 action text NOT NULL,
 before_value jsonb,
 after_value jsonb,
 reason text,
 created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS flowsync_app.settings (
 key text PRIMARY KEY,
 value jsonb NOT NULL,
 updated_by bigint NOT NULL REFERENCES flowsync_app.users(id),
 updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS flowsync_app.stock_movements (
 id uuid PRIMARY KEY REFERENCES flowsync_app.records(id),
 chemical text NOT NULL,
 amount numeric NOT NULL,
 unit text NOT NULL,
 uncertain boolean NOT NULL DEFAULT false
);
CREATE TABLE IF NOT EXISTS flowsync_app.resource_locks (
 resource text PRIMARY KEY,
 work_id uuid NOT NULL REFERENCES flowsync_app.records(id),
 acquired_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS flowsync_app.reauth (
 token_hash text PRIMARY KEY,
 user_id bigint NOT NULL REFERENCES flowsync_app.users(id),
 expires_at timestamptz NOT NULL
);
CREATE TABLE IF NOT EXISTS flowsync_app.used_google_proofs(proof_hash text PRIMARY KEY,created_at timestamptz NOT NULL DEFAULT now());
GRANT SELECT,INSERT,DELETE ON flowsync_app.used_google_proofs TO flowsync_api;
CREATE TABLE IF NOT EXISTS flowsync_app.measurement_sessions(id uuid PRIMARY KEY,user_id bigint NOT NULL REFERENCES flowsync_app.users(id),point text NOT NULL,instrument_snapshot jsonb NOT NULL,started_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS flowsync_app.notification_outbox(id uuid PRIMARY KEY,recipient_id bigint NOT NULL REFERENCES flowsync_app.users(id),incident_id uuid NOT NULL REFERENCES flowsync_app.records(id),kind text NOT NULL,payload jsonb NOT NULL,status text NOT NULL DEFAULT 'pending',created_at timestamptz NOT NULL DEFAULT now());
GRANT SELECT,INSERT,UPDATE ON flowsync_app.measurement_sessions,flowsync_app.notification_outbox TO flowsync_api;
GRANT SELECT,INSERT,UPDATE,DELETE ON flowsync_app.records,flowsync_app.settings,flowsync_app.stock_movements,flowsync_app.resource_locks,flowsync_app.reauth TO flowsync_api;
GRANT SELECT,INSERT,UPDATE ON flowsync_app.audit TO flowsync_api;
GRANT USAGE ON SEQUENCE flowsync_app.audit_id_seq TO flowsync_api;
COMMIT;
BEGIN;
CREATE TABLE IF NOT EXISTS flowsync_app.inspection_rounds(id uuid PRIMARY KEY,user_id bigint NOT NULL REFERENCES flowsync_app.users(id),point_group text NOT NULL,required_points jsonb NOT NULL,created_at timestamptz NOT NULL DEFAULT now());
GRANT SELECT,INSERT,UPDATE ON flowsync_app.inspection_rounds TO flowsync_api;
COMMIT;
BEGIN;
CREATE TABLE IF NOT EXISTS flowsync_app.setting_versions(id uuid PRIMARY KEY,key text NOT NULL,value jsonb NOT NULL,updated_by bigint NOT NULL REFERENCES flowsync_app.users(id),created_at timestamptz NOT NULL DEFAULT now());
GRANT SELECT,INSERT ON flowsync_app.setting_versions TO flowsync_api;
COMMIT;
BEGIN;
CREATE TABLE IF NOT EXISTS flowsync_app.push_subscriptions(id uuid PRIMARY KEY,user_id bigint NOT NULL REFERENCES flowsync_app.users(id),endpoint_hash text UNIQUE NOT NULL,subscription jsonb NOT NULL,active boolean NOT NULL DEFAULT true);
CREATE TABLE IF NOT EXISTS flowsync_app.notification_preferences(user_id bigint PRIMARY KEY REFERENCES flowsync_app.users(id),value jsonb NOT NULL);
CREATE TABLE IF NOT EXISTS flowsync_app.incident_snoozes(user_id bigint NOT NULL REFERENCES flowsync_app.users(id),incident_id uuid NOT NULL REFERENCES flowsync_app.records(id),until_at timestamptz NOT NULL,resumed boolean NOT NULL DEFAULT false,PRIMARY KEY(user_id,incident_id));
CREATE TABLE IF NOT EXISTS flowsync_app.notification_deliveries(notification_id uuid NOT NULL REFERENCES flowsync_app.notification_outbox(id),subscription_id uuid NOT NULL REFERENCES flowsync_app.push_subscriptions(id),status text NOT NULL,attempts integer NOT NULL DEFAULT 0,updated_at timestamptz NOT NULL DEFAULT now(),PRIMARY KEY(notification_id,subscription_id));
GRANT SELECT,INSERT,UPDATE,DELETE ON flowsync_app.push_subscriptions,flowsync_app.notification_preferences,flowsync_app.incident_snoozes,flowsync_app.notification_deliveries TO flowsync_api;
COMMIT;
BEGIN;
CREATE TABLE IF NOT EXISTS flowsync_app.calibration_rates(id uuid PRIMARY KEY,record_id uuid NOT NULL REFERENCES flowsync_app.records(id),chemical text NOT NULL,rate_ml_per_second numeric NOT NULL,approved_by bigint NOT NULL REFERENCES flowsync_app.users(id),approved_at timestamptz NOT NULL,valid_until timestamptz NOT NULL,snapshot jsonb NOT NULL,suspended boolean NOT NULL DEFAULT false);
GRANT SELECT,INSERT,UPDATE ON flowsync_app.calibration_rates TO flowsync_api;
COMMIT;
BEGIN;
ALTER TABLE flowsync_app.notification_outbox ADD COLUMN IF NOT EXISTS next_attempt_at timestamptz NOT NULL DEFAULT now();
COMMIT;
BEGIN;
ALTER TABLE flowsync_app.inspection_rounds ADD COLUMN IF NOT EXISTS trigger_keys jsonb NOT NULL DEFAULT '[]';
ALTER TABLE flowsync_app.inspection_rounds ADD COLUMN IF NOT EXISTS reasons jsonb NOT NULL DEFAULT '[]';
COMMIT;
