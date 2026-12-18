-- After 10, with Web/MCP stopped. Requires administrator with BYPASSRLS.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
DO $$ BEGIN
    IF current_database()<>'personalrag_v2' THEN
        RAISE EXCEPTION 'Wrong database: %', current_database();
    END IF;
END $$;
SET LOCAL row_security = off;
SET LOCAL ROLE personalrag_v2_owner;

-- Retain failed attempts; only an active or successful attempt is reusable.
CREATE UNIQUE INDEX IF NOT EXISTS processing_reusable_version_config
  ON rag.processing_runs(version_id,config_hash) WHERE status NOT IN ('failed','cancelled');
ALTER TABLE rag.processing_runs DROP CONSTRAINT IF EXISTS processing_runs_version_id_config_hash_key;

-- A successful run may have finished after a newer version was saved.
CREATE TABLE IF NOT EXISTS rag.published_runs (
    run_id uuid PRIMARY KEY,
    user_id uuid NOT NULL,
    document_id uuid NOT NULL,
    FOREIGN KEY(user_id,document_id,run_id)
      REFERENCES rag.processing_runs(user_id,document_id,id) ON DELETE CASCADE
);
ALTER TABLE rag.published_runs ENABLE ROW LEVEL SECURITY;
ALTER TABLE rag.published_runs FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS publication_scope ON rag.published_runs;
CREATE POLICY publication_scope ON rag.published_runs TO personalrag_v2_app
  USING (user_id=rag.current_user_id())
  WITH CHECK (user_id=rag.current_user_id() AND EXISTS (
      SELECT 1 FROM rag.documents d WHERE d.user_id=published_runs.user_id
        AND d.id=published_runs.document_id AND d.active_run_id=published_runs.run_id
  ));
GRANT SELECT, INSERT ON rag.published_runs TO personalrag_v2_app;
CREATE OR REPLACE FUNCTION rag.record_publication() RETURNS trigger
LANGUAGE plpgsql SET search_path=pg_catalog AS $$
BEGIN
    INSERT INTO rag.published_runs(run_id,user_id,document_id)
    VALUES(NEW.active_run_id,NEW.user_id,NEW.id) ON CONFLICT DO NOTHING;
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION rag.record_publication() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION rag.record_publication() TO personalrag_v2_app;
DROP TRIGGER IF EXISTS record_publication ON rag.documents;
CREATE TRIGGER record_publication AFTER UPDATE OF active_run_id ON rag.documents
  FOR EACH ROW WHEN (NEW.active_run_id IS NOT NULL AND NEW.active_run_id IS DISTINCT FROM OLD.active_run_id)
  EXECUTE FUNCTION rag.record_publication();

RESET ROLE;
INSERT INTO rag.published_runs(run_id,user_id,document_id)
SELECT active_run_id,user_id,id FROM rag.documents WHERE active_run_id IS NOT NULL
ON CONFLICT DO NOTHING;

-- Legacy drafts cannot be safely rebased. Retain their contents and audit trail.
UPDATE rag.profile_extraction_runs
SET status=CASE WHEN status='running' THEN 'failed' ELSE 'discarded' END,
    finished_at=COALESCE(finished_at,now()),
    reviewed_at=CASE WHEN status='pending_review' THEN now() END,
    error_code='stale_draft', error_summary='旧草稿缺少正式画像版本，请重新提取'
WHERE status IN ('running','pending_review') AND NOT (config_snapshot ? 'base_profile_revision');
SET LOCAL ROLE personalrag_v2_owner;
CREATE UNIQUE INDEX IF NOT EXISTS profile_one_active_or_pending
 ON rag.profile_extraction_runs(user_id) WHERE status IN ('running','pending_review');
COMMIT;
