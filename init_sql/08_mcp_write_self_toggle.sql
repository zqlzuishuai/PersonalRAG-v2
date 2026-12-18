-- Run as database administrator after 06_mcp_write_permissions.sql.
-- Tenant RLS (users_self) remains in force, so personalrag_v2_app can only
-- toggle mcp_write_enabled on the currently authenticated user's own row.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
GRANT UPDATE(mcp_write_enabled) ON rag.users TO personalrag_v2_app;
COMMIT;
