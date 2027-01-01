-- Tenant isolation lives here, not in application code: every tenant table has FORCEd row-level security,
-- and a connection with no tenant set sees nothing.
CREATE TABLE tenants (
  id text PRIMARY KEY CHECK (id ~ '^[a-z0-9-]{1,63}$'),
  name text NOT NULL,
  max_open_jobs integer NOT NULL DEFAULT 1000 CHECK (max_open_jobs > 0),
  last_claimed_at timestamptz
);
CREATE TABLE products (
  tenant_id text NOT NULL REFERENCES tenants(id),
  product_id text NOT NULL,
  version integer NOT NULL CHECK (version > 0),
  definition jsonb NOT NULL,
  published_by text NOT NULL,
  published_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, product_id, version)
);
CREATE TABLE submissions (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id text NOT NULL REFERENCES tenants(id),
  product_id text NOT NULL,
  product_version integer NOT NULL,
  idempotency_key text NOT NULL,
  request_hash text NOT NULL,
  risk jsonb NOT NULL,
  notes text NOT NULL,
  status text NOT NULL DEFAULT 'received'
    CHECK (status IN ('received','referred','deciding','quoted','declined','failed')),
  outcome jsonb,
  submitted_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id, idempotency_key),
  UNIQUE (tenant_id, id),
  FOREIGN KEY (tenant_id, product_id, product_version) REFERENCES products
);
-- Audit trail and integration feed in one: written in the same transaction as the change it describes.
CREATE TABLE events (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  txid xid8 NOT NULL DEFAULT pg_current_xact_id(),
  tenant_id text NOT NULL,
  submission_id uuid NOT NULL,
  type text NOT NULL,
  payload jsonb NOT NULL,
  occurred_at timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (tenant_id, submission_id) REFERENCES submissions (tenant_id, id)
);
CREATE INDEX events_feed ON events (tenant_id, txid, id);
CREATE TABLE jobs (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  tenant_id text NOT NULL,
  submission_id uuid NOT NULL,
  payload jsonb NOT NULL,           -- {} starts the workflow; {"decision": ...} resumes it
  traceparent text,
  state text NOT NULL DEFAULT 'ready' CHECK (state IN ('ready','leased','done','dead')),
  attempts integer NOT NULL DEFAULT 0,
  available_at timestamptz NOT NULL DEFAULT now(),
  lease_token uuid,
  last_error text,
  FOREIGN KEY (tenant_id, submission_id) REFERENCES submissions (tenant_id, id)
);
CREATE INDEX jobs_open ON jobs (tenant_id, available_at) WHERE state IN ('ready','leased');

DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['products','submissions','events','jobs'] LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format('CREATE POLICY tenant_only ON %I USING (tenant_id = current_setting(''app.tenant_id'', true))
                    WITH CHECK (tenant_id = current_setting(''app.tenant_id'', true))', t);
  END LOOP;
  -- LangGraph's own tables hold workflow state, so they need the same wall. thread_id is "<tenant>:<submission>".
  FOREACH t IN ARRAY ARRAY['checkpoints','checkpoint_blobs','checkpoint_writes'] LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format('CREATE POLICY tenant_only ON %I
      USING (split_part(thread_id, '':'', 1) = current_setting(''app.tenant_id'', true))
      WITH CHECK (split_part(thread_id, '':'', 1) = current_setting(''app.tenant_id'', true))', t);
  END LOOP;
END $$;
ALTER TABLE tenants ENABLE ROW LEVEL SECURITY;
CREATE POLICY own_tenant ON tenants FOR SELECT TO coverforge_app
  USING (id = current_setting('app.tenant_id', true));
-- The worker may see the queue of every tenant, and nothing else across tenants.
CREATE POLICY worker_tenants ON tenants TO coverforge_worker USING (true) WITH CHECK (true);
CREATE POLICY worker_queue ON jobs TO coverforge_worker USING (true) WITH CHECK (true);

GRANT SELECT ON tenants TO coverforge_app, coverforge_worker;
GRANT UPDATE (last_claimed_at) ON tenants TO coverforge_worker;
GRANT SELECT, INSERT ON products, events TO coverforge_app;      -- no UPDATE or DELETE: versions and audit are immutable
GRANT SELECT ON products TO coverforge_worker;
GRANT SELECT, INSERT ON events TO coverforge_worker;
GRANT SELECT, INSERT ON submissions TO coverforge_app;
GRANT UPDATE (status, updated_at) ON submissions TO coverforge_app;
GRANT SELECT ON submissions TO coverforge_worker;
GRANT UPDATE (status, outcome, updated_at) ON submissions TO coverforge_worker;
GRANT SELECT, INSERT ON jobs TO coverforge_app;
GRANT SELECT ON jobs TO coverforge_worker;
GRANT UPDATE (state, attempts, available_at, lease_token, last_error) ON jobs TO coverforge_worker;
GRANT SELECT, INSERT, UPDATE ON checkpoints, checkpoint_blobs, checkpoint_writes TO coverforge_worker;
