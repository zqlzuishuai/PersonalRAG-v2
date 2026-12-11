import json
import re
import unittest
from pathlib import Path


SQL_PATH = Path(__file__).resolve().parent.parent / "init_sql" / "10_user_profile_extraction.sql"


class ProfileSchemaSqlTests(unittest.TestCase):
    def test_migration_defines_four_tables_rls_grants_and_constraints(self):
        self.assertTrue(SQL_PATH.is_file(), "缺少 init_sql/10_user_profile_extraction.sql")
        sql = SQL_PATH.read_text(encoding="utf-8")
        for table in (
            "rag.profile_extraction_configs",
            "rag.user_memory_profiles",
            "rag.profile_extraction_runs",
            "rag.profile_extracted_versions",
        ):
            self.assertIn(f"CREATE TABLE IF NOT EXISTS {table}", sql)
            self.assertIn(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY", sql)
            self.assertIn(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY", sql)
            self.assertIn(f"DROP POLICY IF EXISTS tenant_scope ON {table}", sql)
            self.assertIn(f"CREATE POLICY tenant_scope ON {table}", sql)
        self.assertIn("SET LOCAL ROLE personalrag_v2_owner", sql)
        self.assertIn("profile_runs_one_running_per_user", sql)
        self.assertIn("WHERE status = 'running'", sql)
        self.assertIn("max_input_tokens BETWEEN 4000 AND 128000", sql)
        self.assertIn("REFERENCES rag.document_versions(user_id, document_id, id)", sql)
        self.assertIn("GRANT SELECT, INSERT, UPDATE, DELETE ON", sql)
        self.assertIn("TO personalrag_v2_app", sql)
        self.assertNotIn("personalrag_v2_auth", sql)
        self.assertIn("z_touch_updated_at", sql)
        self.assertIn("identity_guard", sql)
        self.assertRegex(sql, r"ON_ERROR_STOP\s+on")

    def test_migration_idempotency_defaults_and_constraints(self):
        self.assertTrue(SQL_PATH.is_file(), "缺少 init_sql/10_user_profile_extraction.sql")
        sql = SQL_PATH.read_text(encoding="utf-8")

        self.assertIn("BEGIN;", sql)
        self.assertIn("SET LOCAL lock_timeout = '5s';", sql)
        self.assertIn("RESET ROLE;", sql)
        self.assertIn("REVOKE ALL ON", sql)
        self.assertIn("FROM PUBLIC;", sql)
        self.assertIn("COMMIT;", sql)

        # Idempotent triggers and indexes
        self.assertIn("DROP TRIGGER IF EXISTS identity_guard ON rag.profile_extraction_configs;", sql)
        self.assertIn("DROP TRIGGER IF EXISTS z_touch_updated_at ON rag.profile_extraction_configs;", sql)
        self.assertIn("DROP TRIGGER IF EXISTS identity_guard ON rag.user_memory_profiles;", sql)
        self.assertIn("DROP TRIGGER IF EXISTS z_touch_updated_at ON rag.user_memory_profiles;", sql)
        self.assertIn("DROP TRIGGER IF EXISTS identity_guard ON rag.profile_extraction_runs;", sql)
        self.assertIn("DROP TRIGGER IF EXISTS z_touch_updated_at ON rag.profile_extraction_runs;", sql)
        self.assertIn("DROP TRIGGER IF EXISTS identity_guard ON rag.profile_extracted_versions;", sql)
        self.assertIn("CREATE UNIQUE INDEX IF NOT EXISTS profile_runs_one_running_per_user", sql)
        self.assertIn("CREATE INDEX IF NOT EXISTS profile_runs_user_recent_idx", sql)
        self.assertIn("CREATE INDEX IF NOT EXISTS profile_extracted_versions_doc_idx", sql)

        # source_types and dimensions checks
        self.assertIn("cardinality(source_types) > 0", sql)
        self.assertIn("source_types <@ ARRAY['conversation','file','web']::text[]", sql)
        self.assertIn("array_position(source_types, NULL) IS NULL", sql)
        self.assertIn("jsonb_typeof(dimensions) = 'array'", sql)
        self.assertIn("char_length(extra_instructions) <= 2000", sql)

        # Default 5 builtin dimensions valid JSON
        match = re.search(r"dimensions\s+jsonb\s+NOT\s+NULL\s+DEFAULT\s+'(\[.*?\])'::jsonb", sql, re.DOTALL)
        self.assertIsNotNone(match, "dimensions 默认 JSONB 应使用单引号字符串转 ::jsonb")
        dims = json.loads(match.group(1))
        self.assertEqual([d["key"] for d in dims], ["general", "hardware", "software", "skill", "preference"])
        for d in dims:
            self.assertTrue(d["enabled"])
            self.assertTrue(d["builtin"])
            self.assertIn(d["value_type"], ("text", "list"))

        # Run lifecycle and version PK checks
        self.assertIn("status IN ('queued', 'running', 'pending_review', 'applied', 'discarded', 'failed')", sql)
        self.assertIn("(status IN ('pending_review', 'applied', 'discarded', 'failed')) = (finished_at IS NOT NULL)", sql)
        self.assertIn("(status IN ('applied', 'discarded')) = (reviewed_at IS NOT NULL)", sql)
        self.assertIn("PRIMARY KEY (user_id, version_id, config_hash)", sql)
        self.assertIn("revision integer NOT NULL DEFAULT 1 CHECK (revision > 0)", sql)
        self.assertIn("rag.current_user_id()", sql)


if __name__ == "__main__":
    unittest.main()
