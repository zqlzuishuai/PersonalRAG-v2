-- Read-only preflight after 05, 06, 08 and 09. No account rows are read.
BEGIN READ ONLY;
DO $check$
DECLARE
    col text;
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_class WHERE oid = 'rag.users'::regclass
          AND relrowsecurity AND relforcerowsecurity
    ) OR NOT EXISTS (
        SELECT 1 FROM pg_policies WHERE schemaname = 'rag' AND tablename = 'users'
          AND policyname = 'users_self' AND 'personalrag_v2_app' = ANY(roles)
    ) THEN
        RAISE EXCEPTION 'Expected forced users RLS and users_self';
    END IF;
    FOREACH col IN ARRAY ARRAY['id','login_name','password_hash'] LOOP
        IF NOT has_column_privilege('personalrag_v2_app','rag.users',col,'INSERT') THEN
            RAISE EXCEPTION 'Missing registration INSERT: %', col;
        END IF;
    END LOOP;
    FOREACH col IN ARRAY ARRAY['display_name','avatar_storage_key','mcp_write_enabled','password_hash','mcp_token_hash'] LOOP
        IF NOT has_column_privilege('personalrag_v2_auth','rag.users',col,'SELECT')
           OR has_column_privilege('personalrag_v2_auth','rag.users',col,'UPDATE')
           OR NOT has_column_privilege('personalrag_v2_app','rag.users',col,'UPDATE') THEN
            RAISE EXCEPTION 'Unexpected account privileges: %', col;
        END IF;
    END LOOP;
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema='rag' AND table_name='users' AND column_name='mcp_write_enabled'
          AND data_type='boolean' AND is_nullable='NO' AND column_default='false'
    ) THEN
        RAISE EXCEPTION 'Expected mcp_write_enabled boolean NOT NULL DEFAULT false';
    END IF;
END $check$;
ROLLBACK;
