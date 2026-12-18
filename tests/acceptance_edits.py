"""Explicit opt-in: python -m tests.acceptance_edits. Synthetic rows, always rollback."""
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import UUID, uuid4

import psycopg
from starlette.testclient import TestClient

import documents
import processing
import web_app
from config import load_settings


def main():
    owner, other = uuid4(), uuid4()
    origin = "https://edit.example.test"
    with TemporaryDirectory() as temp, ExitStack() as stack:
        settings = replace(load_settings(), raw_storage_dir=Path(temp))
        conn = stack.enter_context(psycopg.connect(settings.app_database_url, connect_timeout=5, autocommit=True))
        with conn.transaction(force_rollback=True):
            conn.execute("SET LOCAL lock_timeout = '3s'")
            conn.execute("SET LOCAL statement_timeout = '10s'")
            if conn.execute("SELECT current_database(), current_user").fetchone() != (
                    "personalrag_v2", "personalrag_v2_app"):
                raise RuntimeError("Unexpected database or role")

            @contextmanager
            def transaction(_, uid):
                assert uid in (owner, other)
                with conn.transaction():
                    conn.execute("SELECT set_config('app.user_id', %s, true)", (str(uid),))
                    yield conn

            for module in ("documents", "processing", "parsing"):
                stack.enter_context(patch(module + ".user_transaction", transaction))
            for uid in (owner, other):
                with transaction(settings, uid):
                    conn.execute("INSERT INTO rag.users(id,login_name,password_hash) VALUES (%s,%s,%s)",
                                 (uid, "edit-test-" + uid.hex, uuid4().hex))

            def published():
                with transaction(settings, owner):
                    return conn.execute("SELECT version_id FROM rag.searchable_chunks WHERE document_id=%s",
                                        (first.document_id,)).fetchall()

            stack.enter_context(patch("web_app.load_settings", return_value=settings))
            stack.enter_context(patch("web_app.required_env", side_effect={
                "PERSONALRAG_WEB_ORIGIN": origin, "PERSONALRAG_WEB_SESSION_SECRET": uuid4().hex,
            }.__getitem__))
            stack.enter_context(patch("web_app.env_bool", side_effect=lambda k, default: default))
            auth = stack.enter_context(patch("web_app.authenticate_password", return_value=owner))
            stack.enter_context(patch("web_app.get_active_user_profile", side_effect=lambda _, uid: {"id": UUID(uid)}))
            embed = stack.enter_context(patch("processing.embed_texts", return_value=[[1.0] + [0.0] * 1023]))
            client = stack.enter_context(TestClient(web_app.create_app(), base_url=origin))
            client.headers["Origin"] = origin

            def login(uid):
                auth.return_value = uid
                res = client.post("/api/auth/login", json={"login_name":"fixture","password":"fixture"})
                assert res.status_code == 200

            login(owner)
            first = documents.upload_bytes(settings, owner, "fixture.md", b"# Alpha")
            path = "/api/documents/" + str(first.document_id)

            def edit(base, text):
                return client.post(path + "/edits", json={"base_version_id":str(base), "content":text})

            def read(version):
                return client.get(f"{path}/versions/{version}/content")

            processing.process_version(settings, owner, first.version_id)
            assert published() == [(first.version_id,)]
            assert edit(first.version_id, "# Alpha").status_code == 200
            response = edit(first.version_id, "# Beta")
            assert response.status_code == 201, response.status_code
            second = UUID(response.json()["version_id"])
            assert read(first.version_id).json()["content"] == "# Alpha"
            assert read(second).json()["content"] == "# Beta"
            assert edit(first.version_id, "# Stale").status_code == 409
            assert published() == [(first.version_id,)]
            login(other)
            assert read(first.version_id).status_code == read(second).status_code == 404
            assert edit(second, "# Wrong owner").status_code == 404
            login(owner)
            processing.process_version(settings, owner, second)
            assert published() == [(second,)]
            third = UUID(edit(second, "# Gamma").json()["version_id"])
            embed.side_effect = RuntimeError("fixture failure")
            try:
                processing.process_version(settings, owner, third)
            except RuntimeError as exc:
                assert str(exc) == "fixture failure"
            assert published() == [(second,)]
            with transaction(settings, owner):
                assert conn.execute("SELECT status FROM rag.processing_runs WHERE version_id=%s",
                                    (third,)).fetchone() == ("failed",)
        with conn.transaction(force_rollback=True):
            for uid in (owner, other):
                with transaction(settings, uid):
                    assert not conn.execute("SELECT 1 FROM rag.users WHERE id=%s", (uid,)).fetchone()
    print("PASS: edits, conflict, history, tenant isolation, publication, failure, rollback")


if __name__ == "__main__":
    main()
