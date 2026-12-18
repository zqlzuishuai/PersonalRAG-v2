-- Run as database administrator after 01_schema.sql.
-- Adds optional user nickname (display_name) and local avatar relative path
-- (avatar_storage_key, validated by rag.safe_storage_key).
-- Forced tenant RLS (users_self) remains unchanged so each user can only
-- update their own profile fields.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

ALTER TABLE rag.users
    ADD COLUMN IF NOT EXISTS display_name text
        CHECK (display_name IS NULL OR length(btrim(display_name)) BETWEEN 1 AND 50),
    ADD COLUMN IF NOT EXISTS avatar_storage_key text
        CHECK (avatar_storage_key IS NULL OR rag.safe_storage_key(avatar_storage_key));

GRANT SELECT (display_name, avatar_storage_key) ON rag.users TO personalrag_v2_auth;
GRANT UPDATE (display_name, avatar_storage_key) ON rag.users TO personalrag_v2_app;
COMMIT;
