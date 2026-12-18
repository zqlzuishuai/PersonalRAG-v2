"""Opt-in isolated PGlite regression. Never uses application database credentials."""
import os
import subprocess
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import psycopg

import answer_runs
import chat_service
import conversations
import documents
import knowledge_service
import processing
import profile_service
from tests.test_profile_service import FakeChatModel


class ConsistencyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        server = subprocess.Popen(["node", "--input-type=module", "-e", """
            import { PGlite } from '@electric-sql/pglite'
            import { pg_trgm } from '@electric-sql/pglite/contrib/pg_trgm'
            import { vector } from '@electric-sql/pglite-pgvector'
            import { PGLiteSocketServer } from '@electric-sql/pglite-socket'
            const db = await PGlite.create({extensions:{vector,pg_trgm}})
            const server = new PGLiteSocketServer({db,host:'127.0.0.1',port:57793})
            await server.start()
            console.log('READY')
            process.stdin.resume()
            process.stdin.on('end',()=>process.exit())
        """], cwd=os.environ["RAG_PGLITE_DIR"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        cls.addClassCleanup(server.stdout.close)
        cls.addClassCleanup(server.wait, timeout=8)
        cls.addClassCleanup(server.stdin.close)
        for line in server.stdout:
            if line.strip() == "READY":
                break
        else:
            raise RuntimeError("Embedded database startup failed")
        db = cls.db = psycopg.connect("host=127.0.0.1 port=57793 user=postgres dbname=postgres sslmode=disable",
                                      autocommit=True, prepare_threshold=None)
        cls.addClassCleanup(db.close)
        if "PGlite" not in db.execute("select version()").fetchone()[0]:
            raise RuntimeError("Requires an empty embedded PGlite instance")
        db.execute("CREATE ROLE personalrag_v2_owner; CREATE ROLE personalrag_v2_app; CREATE ROLE personalrag_v2_auth")
        for n in ["01", "10", "11"]:
            file, = Path("init_sql").glob(n + "_*.sql")
            sql = "\n".join(line for line in file.read_text(encoding="utf8").splitlines()
                            if not line.startswith(chr(92)))
            sql = sql.replace("current_database()<>'personalrag_v2'", "current_database()<>'postgres'")
            if n == "11":
                cls.migration = sql
                cls.legacy = uuid4()
                db.execute("INSERT INTO rag.users(id,login_name,password_hash) VALUES (%s,'legacy',repeat('x',32))",
                           (cls.legacy,))
                db.execute("""INSERT INTO rag.profile_extraction_runs
                    (user_id,status,config_hash,config_snapshot,finished_at)
                    SELECT %s,'pending_review','old','{}',now() FROM generate_series(1,2)""", (cls.legacy,))
                # Verify transactional rollback before applying and re-running the migration.
                db.execute(sql.replace("COMMIT;", "ROLLBACK;"))
                if db.execute("SELECT to_regclass('rag.published_runs')").fetchone()[0] is not None:
                    raise AssertionError("migration failed to roll back")
                db.execute(sql)
            db.execute(sql)

    def setUp(self):
        self.user = uuid4()
        self.db.execute("INSERT INTO rag.users(id,login_name,password_hash) VALUES (%s,%s,repeat('x',32))",
                        (self.user, str(self.user)))
        self.settings = SimpleNamespace(raw_storage_dir=Path(self.enterContext(tempfile.TemporaryDirectory())),
            app_database_url="embedded", embedding_provider="test", embedding_model="test",
            embedding_dimensions=1024, embedding_chunk_size=800, embedding_chunk_overlap=120,
            chat_model_name="test", chat_model_provider="test")

        @contextmanager
        def local(url, **kwargs):
            self.assertEqual(url, "embedded")
            with self.db.transaction():
                self.db.execute("SET LOCAL ROLE personalrag_v2_app")
                yield self.db
        self.enterContext(patch("db.psycopg.connect", local))
        self.enterContext(patch("processing.embed_texts", side_effect=lambda texts, _: [[1.] * 1024 for _ in texts]))

    def save(self, text):
        return documents.upsert_source_document(self.settings, self.user,
            source_type="conversation", source_key="dsh:test", title="demo", content=text)

    def test_legacy_drafts_archived(self):
        self.assertEqual(self.db.execute("""SELECT count(*) FROM rag.profile_extraction_runs
            WHERE user_id=%s AND status='discarded' AND error_code='stale_draft'""", (self.legacy,)).fetchone()[0], 2)

    def test_publication_and_lease(self):
        args = self.settings, self.user
        first = self.save("first")
        self.assertTrue(processing.process_version(*args, first.version_id)["is_published"])
        old = self.db.execute("SELECT id FROM rag.searchable_chunks WHERE user_id=%s", (self.user,)).fetchone()[0]
        # Simulate a pre-migration active run: re-run the backfill with no ledger entry.
        self.db.execute("DELETE FROM rag.published_runs WHERE user_id=%s", (self.user,))
        self.db.execute(self.migration)
        second = self.save("second")
        def status():
            return documents.get_source_documents_status(*args, source_type="conversation",
                                                          source_keys=["dsh:test"])[0]["is_published"]
        self.assertFalse(status())
        self.assertFalse(self.save("second").is_published)
        run = processing.create_processing_run(*args, second.version_id, processing.build_processing_config(self.settings))
        self.db.execute("""UPDATE rag.processing_runs SET status='running',started_at=now(),worker_id='gone',
            lease_expires_at=now()-interval '1 minute' WHERE id=%s""", (run,))
        self.assertEqual(processing.get_processing_run(*args, run)["status"], "failed")
        self.assertTrue(knowledge_service.fetch_knowledge(*args, old)["is_currently_published"])
        self.assertTrue(processing.process_version(*args, second.version_id)["is_published"])
        self.assertEqual(processing.get_processing_run(*args, run)["status"], "failed")
        self.assertFalse(knowledge_service.fetch_knowledge(*args, old)["is_currently_published"])
        self.assertTrue(self.save("second").is_published)
        self.assertTrue(status())
        self.assertEqual(self.db.execute("SELECT version_id FROM rag.searchable_chunks WHERE user_id=%s",
                                         (self.user,)).fetchall(), [(second.version_id,)])
        with self.assertRaises(ValueError):
            knowledge_service.fetch_knowledge(self.settings, uuid4(), old)
        self.db.execute("UPDATE rag.documents SET deleted_at=now() WHERE id=%s", (first.document_id,))
        with self.assertRaises(ValueError):
            knowledge_service.fetch_knowledge(*args, old)

    def test_web_dsh_to_mcp(self):
        import asyncio
        from mcp.server import MCPServer
        from starlette.testclient import TestClient
        import mcp_server
        import web_app
        from tests.test_web_dsh_api import WebDshApiTests

        env = WebDshApiTests()
        env.USER_ID = self.user
        for auth_patch in env._logged_in_client():
            self.enterContext(auth_patch)
        app = web_app.create_app()
        app.state.settings = self.settings
        client = self.enterContext(TestClient(app, base_url=env.ORIGIN))
        headers = {"Origin": env.ORIGIN}
        client.post("/api/auth/login", headers=headers, json={"login_name":"alice","password":"test"})
        self.settings.mcp_port = 8000
        with patch.object(MCPServer, "streamable_http_app", autospec=True,
                          side_effect=MCPServer.streamable_http_app) as http:
            mcp_server.create_app(self.settings)
            mcp = http.call_args.args[0]

        def submit(text):
            response = client.post("/api/dsh/confirm", headers=headers, json={
                "source_key":"dsh:bridge", "title":"bridge", "content":text})
            self.assertIn(response.status_code, (200, 201), response.text)
            return response.json()

        def current_chunk():
            return self.db.execute("SELECT id FROM rag.searchable_chunks WHERE user_id=%s",
                                   (self.user,)).fetchone()[0]

        def fetch(chunk):
            with patch("mcp_server.get_current_user_id", return_value=self.user):
                return asyncio.run(mcp.call_tool("rag_fetch", {"chunk_id":str(chunk)})).structured_content

        self.assertTrue(submit("first")["is_published"])
        old = current_chunk()
        with patch("processing.embed_texts", side_effect=RuntimeError("offline")), self.assertLogs("web_app"):
            failed = submit("second")
        self.assertFalse(failed["is_published"])
        self.assertEqual(old, current_chunk())
        self.assertTrue(fetch(old)["is_currently_published"])
        retry = submit("second")
        self.assertTrue(retry["is_published"])
        self.assertEqual(retry["version_id"], failed["version_id"])
        self.assertFalse(fetch(old)["is_currently_published"])
        self.assertEqual(fetch(old)["content"], "first")
        self.assertEqual(fetch(current_chunk())["content"], "second")
        self.assertEqual(fetch(current_chunk())["version_no"], 2)

    def test_expired_worker_cannot_replace_manual_retry(self):
        args = self.settings, self.user
        version = self.save("retry").version_id
        run = processing.create_processing_run(*args, version, processing.build_processing_config(self.settings))

        def complete_after_retry(texts, _):
            self.db.execute("""UPDATE rag.processing_runs SET lease_expires_at=now()-interval '1 second'
                               WHERE id=%s""", (run,))
            with patch("processing.embed_texts", return_value=[[1.] * 1024 for _ in texts]):
                retry = processing.process_version(*args, version)
                self.assertTrue(retry["is_published"])
            return [[2.] * 1024 for _ in texts]

        with patch("processing.embed_texts", side_effect=complete_after_retry), self.assertRaises(ValueError):
            processing.execute_processing_run(*args, run)
        failed = processing.get_processing_run(*args, run)
        self.assertEqual(failed["error_code"], "timeout")
        self.assertFalse(failed["is_published"])
        self.assertEqual(self.db.execute("SELECT count(*) FROM rag.chunks WHERE version_id=%s",
                                         (version,)).fetchone()[0], 1)

    def test_never_published(self):
        first = self.save("unpublished")
        self.save("latest")
        args = self.settings, self.user
        self.assertFalse(processing.process_version(*args, first.version_id)["is_published"])
        old = self.db.execute("SELECT id FROM rag.chunks WHERE version_id=%s", (first.version_id,)).fetchone()[0]
        with self.assertRaises(ValueError):
            knowledge_service.fetch_knowledge(*args, old)

    def test_answer_timeout(self):
        args = self.settings, self.user
        cid = conversations.create_conversation(*args, "demo")
        run = answer_runs.perpare_answer_run(*args, cid, "old", uuid4())["run_id"]
        self.db.execute("UPDATE rag.answer_runs SET started_at=now()-interval '11 minutes' WHERE id=%s", (run,))
        from langchain_core.messages import AIMessage
        late = SimpleNamespace(ai_message=AIMessage(content="迟到的回答"), sources=[])
        with self.assertRaises(RuntimeError):
            answer_runs.finish_answer_run(*args, cid, run, late)
        self.assertEqual(len(conversations.list_messages(*args, cid)), 1)
        self.assertEqual(chat_service.get_answer_run_result(*args, run)["status"], "failed")
        self.assertTrue(answer_runs.perpare_answer_run(*args, cid, "new", uuid4())["created"])

    def test_profile_timeout_and_review(self):
        args = self.settings, self.user
        self.save("old")
        latest = self.save("latest")
        profile_service.save_profile_config(*args, {"enabled": True})
        model = FakeChatModel(SimpleNamespace(in_transaction=False), lambda *_: {
            "general":"test","hardware":[],"software":[],"skill":[],"preference":""})
        def expire(*_):
            self.db.execute("""UPDATE rag.profile_extraction_runs SET started_at=now()-interval '31 minutes'
                               WHERE user_id=%s AND status='running'""", (self.user,))
            self.assertEqual(profile_service.list_profile_extractions(*args)[0]["status"], "failed")
            return {"general":"old","hardware":[],"software":[],"skill":[],"preference":""}
        with self.assertRaises(profile_service.ProfileRunStateError):
            profile_service.run_profile_extraction(*args, chat_model=FakeChatModel(model.store, expire))
        draft = profile_service.run_profile_extraction(*args, chat_model=model)["run"]
        self.assertEqual(draft["source_version_ids"], [latest.version_id])
        profile_service.save_profile_config(*args, {"tag_filters":["new"]})
        self.assertFalse(profile_service.get_user_memory_profile(*args)["pending_review_run"])
        with self.assertRaises(profile_service.ProfileRunStateError):
            profile_service.apply_profile_extraction(*args, draft["id"], expected_revision=1)
        profile_service.save_profile_config(*args, {"tag_filters":[]})
        fresh = profile_service.run_profile_extraction(*args, chat_model=model)["run"]
        profile_service.apply_profile_extraction(*args, fresh["id"], expected_revision=1)
        profile_service.save_profile_config(*args, {"enabled": False})
        self.assertEqual(profile_service.get_published_user_profile(*args)["profile_data"]["general"], "test")
        profile_service.save_profile_config(*args, {"enabled": True})
        self.assertEqual(profile_service.run_profile_extraction(*args, chat_model=model)["status"], "noop")
