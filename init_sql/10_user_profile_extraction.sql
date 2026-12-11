-- PersonalRAG v2: user profile extraction configuration, memory profile, runs, and version deduplication.
-- Idempotent migration after 01_schema.sql. Run as database administrator able to SET ROLE.
-- psql -X -v ON_ERROR_STOP=1 -d personalrag_v2 -f 10_user_profile_extraction.sql
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL search_path = rag, public, pg_catalog;

DO $preflight$
BEGIN
    IF to_regclass('rag.users') IS NULL OR to_regclass('rag.document_versions') IS NULL THEN
        RAISE EXCEPTION 'Base schema missing: run 01_schema.sql first';
    END IF;
END
$preflight$;

SET LOCAL ROLE personalrag_v2_owner;

CREATE TABLE IF NOT EXISTS rag.profile_extraction_configs (
    user_id uuid PRIMARY KEY REFERENCES rag.users(id) ON DELETE CASCADE,
    enabled boolean NOT NULL DEFAULT false,
    source_types text[] NOT NULL DEFAULT ARRAY['conversation']::text[]
        CHECK (
            cardinality(source_types) > 0
            AND source_types <@ ARRAY['conversation','file','web']::text[]
            AND array_position(source_types, NULL) IS NULL
        ),
    provider_filters text[] NOT NULL DEFAULT '{}'
        CHECK (array_position(provider_filters, NULL) IS NULL),
    folder_ids uuid[] NOT NULL DEFAULT '{}'
        CHECK (array_position(folder_ids, NULL) IS NULL),
    tag_filters text[] NOT NULL DEFAULT '{}'
        CHECK (array_position(tag_filters, NULL) IS NULL),
    dimensions jsonb NOT NULL DEFAULT '[
      {"key": "general", "label": "总体概览", "value_type": "text", "enabled": true, "builtin": true, "description": "概括用户近期关注的主要话题、项目背景与整体技术方向，只写明确依据。"},
      {"key": "hardware", "label": "硬件设备", "value_type": "list", "enabled": true, "builtin": true, "description": "对话中明确提到的硬件设备、型号、显卡、开发板或服务器配置。"},
      {"key": "software", "label": "软件与工具", "value_type": "list", "enabled": true, "builtin": true, "description": "明确使用或提到的操作系统、软件、框架、数据库、命令行工具或云服务。"},
      {"key": "skill", "label": "技术栈与技能", "value_type": "list", "enabled": true, "builtin": true, "description": "明确体现的编程语言、协议、架构方法、运维或开发领域能力。"},
      {"key": "preference", "label": "使用与工程偏好", "value_type": "text", "enabled": true, "builtin": true, "description": "明确体现的编码习惯、交互风格、工具倾向或架构偏好。"}
    ]'::jsonb
        CHECK (jsonb_typeof(dimensions) = 'array')
        CHECK (CASE WHEN jsonb_typeof(dimensions) = 'array' THEN jsonb_array_length(dimensions) <= 20 ELSE false END),
    extra_instructions text NOT NULL DEFAULT ''
        CHECK (char_length(extra_instructions) <= 2000),
    max_input_tokens integer NOT NULL DEFAULT 32000
        CHECK (max_input_tokens BETWEEN 4000 AND 128000),
    collapse_long_blocks boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS rag.user_memory_profiles (
    user_id uuid PRIMARY KEY REFERENCES rag.users(id) ON DELETE CASCADE,
    profile_data jsonb NOT NULL DEFAULT '{}'::jsonb
        CHECK (jsonb_typeof(profile_data) = 'object'),
    locked_keys text[] NOT NULL DEFAULT '{}'
        CHECK (array_position(locked_keys, NULL) IS NULL),
    rejected_items jsonb NOT NULL DEFAULT '{}'::jsonb
        CHECK (jsonb_typeof(rejected_items) = 'object'),
    revision integer NOT NULL DEFAULT 1 CHECK (revision > 0),
    last_extracted_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS rag.profile_extraction_runs (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id uuid NOT NULL REFERENCES rag.users(id) ON DELETE CASCADE,
    status text NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'running', 'pending_review', 'applied', 'discarded', 'failed')),
    config_hash text NOT NULL
        CHECK (length(btrim(config_hash)) > 0),
    config_snapshot jsonb NOT NULL
        CHECK (jsonb_typeof(config_snapshot) = 'object'),
    model_config jsonb NOT NULL DEFAULT '{}'::jsonb
        CHECK (jsonb_typeof(model_config) = 'object'),
    source_version_ids uuid[] NOT NULL DEFAULT '{}'
        CHECK (array_position(source_version_ids, NULL) IS NULL),
    source_summaries jsonb NOT NULL DEFAULT '[]'::jsonb
        CHECK (jsonb_typeof(source_summaries) = 'array'),
    extracted_delta jsonb NOT NULL DEFAULT '{}'::jsonb
        CHECK (jsonb_typeof(extracted_delta) = 'object'),
    proposed_profile jsonb NOT NULL DEFAULT '{}'::jsonb
        CHECK (jsonb_typeof(proposed_profile) = 'object'),
    error_code text,
    error_summary text,
    started_at timestamptz,
    finished_at timestamptz,
    reviewed_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (user_id, id),
    CHECK (status <> 'running' OR started_at IS NOT NULL),
    CHECK ((status IN ('pending_review', 'applied', 'discarded', 'failed')) = (finished_at IS NOT NULL)),
    CHECK ((status IN ('applied', 'discarded')) = (reviewed_at IS NOT NULL))
);

CREATE TABLE IF NOT EXISTS rag.profile_extracted_versions (
    user_id uuid NOT NULL,
    document_id uuid NOT NULL,
    version_id uuid NOT NULL,
    config_hash text NOT NULL
        CHECK (length(btrim(config_hash)) > 0),
    run_id uuid NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, version_id, config_hash),
    FOREIGN KEY (user_id, document_id, version_id)
        REFERENCES rag.document_versions(user_id, document_id, id) ON DELETE CASCADE,
    FOREIGN KEY (user_id, run_id)
        REFERENCES rag.profile_extraction_runs(user_id, id) ON DELETE CASCADE
);

CREATE UNIQUE INDEX IF NOT EXISTS profile_runs_one_running_per_user
    ON rag.profile_extraction_runs(user_id)
    WHERE status = 'running';

CREATE INDEX IF NOT EXISTS profile_runs_user_recent_idx
    ON rag.profile_extraction_runs(user_id, created_at DESC);

CREATE INDEX IF NOT EXISTS profile_extracted_versions_doc_idx
    ON rag.profile_extracted_versions(user_id, document_id, version_id);

DROP TRIGGER IF EXISTS identity_guard ON rag.profile_extraction_configs;
CREATE TRIGGER identity_guard
    BEFORE UPDATE ON rag.profile_extraction_configs
    FOR EACH ROW EXECUTE FUNCTION rag.guard_identity('user_id');

DROP TRIGGER IF EXISTS z_touch_updated_at ON rag.profile_extraction_configs;
CREATE TRIGGER z_touch_updated_at
    BEFORE UPDATE ON rag.profile_extraction_configs
    FOR EACH ROW EXECUTE FUNCTION rag.touch_updated_at();

DROP TRIGGER IF EXISTS identity_guard ON rag.user_memory_profiles;
CREATE TRIGGER identity_guard
    BEFORE UPDATE ON rag.user_memory_profiles
    FOR EACH ROW EXECUTE FUNCTION rag.guard_identity('user_id');

DROP TRIGGER IF EXISTS z_touch_updated_at ON rag.user_memory_profiles;
CREATE TRIGGER z_touch_updated_at
    BEFORE UPDATE ON rag.user_memory_profiles
    FOR EACH ROW EXECUTE FUNCTION rag.touch_updated_at();

DROP TRIGGER IF EXISTS identity_guard ON rag.profile_extraction_runs;
CREATE TRIGGER identity_guard
    BEFORE UPDATE ON rag.profile_extraction_runs
    FOR EACH ROW EXECUTE FUNCTION rag.guard_identity('id', 'user_id');

DROP TRIGGER IF EXISTS z_touch_updated_at ON rag.profile_extraction_runs;
CREATE TRIGGER z_touch_updated_at
    BEFORE UPDATE ON rag.profile_extraction_runs
    FOR EACH ROW EXECUTE FUNCTION rag.touch_updated_at();

DROP TRIGGER IF EXISTS identity_guard ON rag.profile_extracted_versions;
CREATE TRIGGER identity_guard
    BEFORE UPDATE ON rag.profile_extracted_versions
    FOR EACH ROW EXECUTE FUNCTION rag.guard_identity('user_id', 'document_id', 'version_id', 'config_hash');

ALTER TABLE rag.profile_extraction_configs ENABLE ROW LEVEL SECURITY;
ALTER TABLE rag.profile_extraction_configs FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_scope ON rag.profile_extraction_configs;
CREATE POLICY tenant_scope ON rag.profile_extraction_configs
    TO personalrag_v2_app
    USING (user_id = rag.current_user_id())
    WITH CHECK (user_id = rag.current_user_id());

ALTER TABLE rag.user_memory_profiles ENABLE ROW LEVEL SECURITY;
ALTER TABLE rag.user_memory_profiles FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_scope ON rag.user_memory_profiles;
CREATE POLICY tenant_scope ON rag.user_memory_profiles
    TO personalrag_v2_app
    USING (user_id = rag.current_user_id())
    WITH CHECK (user_id = rag.current_user_id());

ALTER TABLE rag.profile_extraction_runs ENABLE ROW LEVEL SECURITY;
ALTER TABLE rag.profile_extraction_runs FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_scope ON rag.profile_extraction_runs;
CREATE POLICY tenant_scope ON rag.profile_extraction_runs
    TO personalrag_v2_app
    USING (user_id = rag.current_user_id())
    WITH CHECK (user_id = rag.current_user_id());

ALTER TABLE rag.profile_extracted_versions ENABLE ROW LEVEL SECURITY;
ALTER TABLE rag.profile_extracted_versions FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_scope ON rag.profile_extracted_versions;
CREATE POLICY tenant_scope ON rag.profile_extracted_versions
    TO personalrag_v2_app
    USING (user_id = rag.current_user_id())
    WITH CHECK (user_id = rag.current_user_id());

RESET ROLE;
REVOKE ALL ON
    rag.profile_extraction_configs,
    rag.user_memory_profiles,
    rag.profile_extraction_runs,
    rag.profile_extracted_versions
    FROM PUBLIC;
GRANT SELECT, INSERT, UPDATE, DELETE ON
    rag.profile_extraction_configs,
    rag.user_memory_profiles,
    rag.profile_extraction_runs,
    rag.profile_extracted_versions
    TO personalrag_v2_app;

COMMIT;
