CREATE TABLE IF NOT EXISTS firms (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  name text NOT NULL,
  last_served_at timestamptz NOT NULL DEFAULT 'epoch',  -- fair scheduling
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS users (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  firm_id uuid NOT NULL REFERENCES firms ON DELETE CASCADE,
  email text NOT NULL UNIQUE,
  name text NOT NULL,
  password_hash text NOT NULL,
  role text NOT NULL CHECK (role IN ('owner','admin','accountant','client')),
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS sessions (
  token_hash text PRIMARY KEY,
  user_id uuid NOT NULL REFERENCES users ON DELETE CASCADE,
  expires_at timestamptz NOT NULL
);
CREATE TABLE IF NOT EXISTS workspaces (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  firm_id uuid NOT NULL REFERENCES firms ON DELETE CASCADE,
  name text NOT NULL,
  index_version integer NOT NULL DEFAULT 0,  -- bumped whenever searchable content changes
  created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (firm_id, name)
);
CREATE TABLE IF NOT EXISTS assignments (
  workspace_id uuid NOT NULL REFERENCES workspaces ON DELETE CASCADE,
  user_id uuid NOT NULL REFERENCES users ON DELETE CASCADE,
  PRIMARY KEY (workspace_id, user_id)
);
CREATE TABLE IF NOT EXISTS invites (
  token_hash text PRIMARY KEY,
  firm_id uuid NOT NULL REFERENCES firms ON DELETE CASCADE,
  email text NOT NULL,
  role text NOT NULL CHECK (role IN ('admin','accountant','client')),
  workspace_id uuid REFERENCES workspaces ON DELETE CASCADE,
  expires_at timestamptz NOT NULL,
  used_at timestamptz
);
CREATE TABLE IF NOT EXISTS documents (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  firm_id uuid NOT NULL REFERENCES firms ON DELETE CASCADE,
  workspace_id uuid NOT NULL REFERENCES workspaces ON DELETE CASCADE,
  uploaded_by uuid REFERENCES users ON DELETE SET NULL,
  filename text NOT NULL,
  mime text NOT NULL,
  size_bytes integer NOT NULL,
  sha256 text NOT NULL,
  page_count integer,
  status text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','processing','ready','failed')),
  failed_stage text CHECK (failed_stage IN ('extraction','indexing')),
  error text,
  doc_type text,
  created_at timestamptz NOT NULL DEFAULT now(),
  ready_at timestamptz,
  UNIQUE (workspace_id, sha256)  -- identity is the bytes, never the filename
);
CREATE TABLE IF NOT EXISTS files (
  document_id uuid PRIMARY KEY REFERENCES documents ON DELETE CASCADE,
  content bytea NOT NULL
);
CREATE TABLE IF NOT EXISTS pages (
  document_id uuid NOT NULL REFERENCES documents ON DELETE CASCADE,
  page_no integer NOT NULL,
  method text NOT NULL,          -- 'text-layer' or 'vision'
  lines jsonb NOT NULL,
  PRIMARY KEY (document_id, page_no)
);
CREATE TABLE IF NOT EXISTS extractions (
  document_id uuid PRIMARY KEY REFERENCES documents ON DELETE CASCADE,
  data jsonb NOT NULL,
  warnings jsonb NOT NULL
);
CREATE TABLE IF NOT EXISTS chunks (
  id bigserial PRIMARY KEY,
  document_id uuid NOT NULL REFERENCES documents ON DELETE CASCADE,
  workspace_id uuid NOT NULL REFERENCES workspaces ON DELETE CASCADE,
  firm_id uuid NOT NULL REFERENCES firms ON DELETE CASCADE,
  page_no integer NOT NULL,
  ord integer NOT NULL,
  section text NOT NULL,
  text text NOT NULL,
  lines jsonb NOT NULL,          -- [{id, text, bbox}] for citation highlighting
  is_key boolean NOT NULL DEFAULT false,  -- holds party / GSTIN / manufacturer evidence
  embedding real[],
  tsv tsvector GENERATED ALWAYS AS (to_tsvector('english', section || ' ' || text)) STORED
);
CREATE INDEX IF NOT EXISTS chunks_scope ON chunks (firm_id, workspace_id, document_id, ord);
CREATE INDEX IF NOT EXISTS chunks_tsv ON chunks USING gin (tsv);
CREATE TABLE IF NOT EXISTS jobs (
  id bigserial PRIMARY KEY,
  document_id uuid NOT NULL UNIQUE REFERENCES documents ON DELETE CASCADE,
  firm_id uuid NOT NULL REFERENCES firms ON DELETE CASCADE,
  stage text NOT NULL DEFAULT 'extraction' CHECK (stage IN ('extraction','indexing')),
  state text NOT NULL DEFAULT 'queued' CHECK (state IN ('queued','running','done','failed')),
  attempts integer NOT NULL DEFAULT 0,
  run_after timestamptz NOT NULL DEFAULT now(),
  lease_token uuid,
  lease_expires_at timestamptz,
  fault text,                    -- demo only: stage in which to fail once
  last_error text,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS jobs_queue ON jobs (state, run_after);
CREATE TABLE IF NOT EXISTS chat_messages (
  id bigserial PRIMARY KEY,
  firm_id uuid NOT NULL REFERENCES firms ON DELETE CASCADE,
  workspace_id uuid NOT NULL REFERENCES workspaces ON DELETE CASCADE,
  user_id uuid NOT NULL REFERENCES users ON DELETE CASCADE,
  question text NOT NULL,
  response jsonb NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS chat_scope ON chat_messages (workspace_id, user_id, id);
