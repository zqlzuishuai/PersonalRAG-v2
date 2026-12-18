import copy
import tempfile
import unittest
from contextlib import contextmanager
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch
from uuid import UUID, uuid4

import documents
from config import Settings


class FakeIngestCursor:
    def __init__(self, conn):
        self.conn = conn
        self._rows = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=None):
        self._rows = self.conn._execute(sql, params)
        return self

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class FakeIngestStore:
    """最小内存模拟库：验证 upsert_source_document、status 查询与 source_type 筛选。"""

    def __init__(self, user_id: UUID):
        self.user_id = user_id
        self.folders: dict[UUID, dict] = {}
        self.documents: dict[UUID, dict] = {}
        self.versions: dict[UUID, dict] = {}
        self.conflict_once = False
        self.conflict_deleted = False
        self.fail_on_version_insert = False
        self.document_update_count = 0

    def add_folder(self, folder_id: UUID, *, deleted: bool = False):
        self.folders[folder_id] = {
            "id": folder_id,
            "user_id": self.user_id,
            "deleted_at": datetime.now(timezone.utc) if deleted else None,
        }

    @contextmanager
    def transaction(self, _settings, user_id):
        assert UUID(str(user_id)) == self.user_id
        snapshot = copy.deepcopy((self.folders, self.documents, self.versions))
        try:
            yield FakeIngestConnection(self)
        except BaseException:
            self.folders, self.documents, self.versions = snapshot
            raise


class FakeIngestConnection:
    def __init__(self, store: FakeIngestStore):
        self.store = store

    def cursor(self, row_factory=None):
        return FakeIngestCursor(self)

    def execute(self, sql, params=None):
        cur = FakeIngestCursor(self)
        cur.execute(sql, params)
        return cur

    @staticmethod
    def _project_doc_columns(compact: str, doc: dict) -> dict:
        before_from = compact.split(" FROM rag.documents", 1)[0]
        select_clause = before_from.rsplit("SELECT ", 1)[1]
        projected = {}
        for item in select_clause.split(","):
            expr = item.strip()
            if expr.startswith("d."):
                expr = expr[2:]
            projected[expr] = copy.deepcopy(doc[expr])
        return projected

    def _execute(self, sql, params):
        compact = " ".join(sql.split())
        if compact.startswith("SELECT pg_advisory_xact_lock"):
            return [(None,)]

        if "FROM rag.folders" in compact and "deleted_at IS NULL" in compact:
            folder_id, user_id = params
            folder = self.store.folders.get(folder_id)
            if folder and folder["user_id"] == user_id and folder["deleted_at"] is None:
                return [(folder_id,)]
            return []

        if (
            "FROM rag.documents WHERE user_id = %s AND source_type = %s AND source_key = %s"
            in compact
        ):
            user_id, source_type, source_key = params
            for doc in self.store.documents.values():
                if (
                    doc["user_id"] == user_id
                    and doc["source_type"] == source_type
                    and doc["source_key"] == source_key
                ):
                    return [self._project_doc_columns(compact, doc)]
            return []

        if compact.startswith("INSERT INTO rag.documents") and "ON CONFLICT" in compact:
            doc_id, folder_id, user_id, title, source_type, source_key, tags, metadata = params
            meta_dict = metadata.obj if hasattr(metadata, "obj") else metadata
            if self.store.conflict_once:
                self.store.conflict_once = False
                existing_id = uuid4()
                self.store.documents[existing_id] = {
                    "id": existing_id,
                    "folder_id": None,
                    "user_id": user_id,
                    "title": "concurrent",
                    "source_type": source_type,
                    "source_key": source_key,
                    "tags": [],
                    "metadata": {},
                    "latest_version_id": None,
                    "active_run_id": None,
                    "deleted_at": datetime.now(timezone.utc) if self.store.conflict_deleted else None,
                    "created_at": datetime.now(timezone.utc),
                    "updated_at": datetime.now(timezone.utc),
                }
                self.store.conflict_deleted = False
                return []
            self.store.documents[doc_id] = {
                "id": doc_id,
                "folder_id": folder_id,
                "user_id": user_id,
                "title": title,
                "source_type": source_type,
                "source_key": source_key,
                "tags": list(tags),
                "metadata": dict(meta_dict),
                "latest_version_id": None,
                "active_run_id": None,
                "deleted_at": None,
                "created_at": datetime.now(timezone.utc),
                "updated_at": datetime.now(timezone.utc),
            }
            return [{"id": doc_id}]

        if compact.startswith("SELECT 1 FROM rag.processing_runs"):
            run, version, uid = params
            return [(1,) for d in self.store.documents.values()
                    if d["user_id"] == uid and d["active_run_id"] == run
                    and d.get("published_version_id") == version]

        if compact.startswith("SELECT id, version_no, raw_sha256, storage_key FROM rag.document_versions"):
            doc_id, user_id = params
            versions = [
                v for v in self.store.versions.values()
                if v["document_id"] == doc_id and v["user_id"] == user_id
            ]
            versions.sort(key=lambda v: v["version_no"], reverse=True)
            if not versions:
                return []
            v = versions[0]
            return [{
                "id": v["id"],
                "version_no": v["version_no"],
                "raw_sha256": v["raw_sha256"],
                "storage_key": v["storage_key"],
            }]

        if compact.startswith("INSERT INTO rag.document_versions"):
            if self.store.fail_on_version_insert:
                raise RuntimeError("simulated sql failure")
            (
                version_id,
                user_id,
                doc_id,
                version_no,
                raw_sha256,
                storage_key,
                media_type,
                byte_size,
                source_modified_at,
                metadata,
            ) = params
            meta_dict = metadata.obj if hasattr(metadata, "obj") else metadata
            self.store.versions[version_id] = {
                "id": version_id,
                "user_id": user_id,
                "document_id": doc_id,
                "version_no": version_no,
                "raw_sha256": raw_sha256,
                "storage_key": storage_key,
                "media_type": media_type,
                "byte_size": byte_size,
                "source_modified_at": source_modified_at,
                "metadata": dict(meta_dict),
            }
            return []

        if compact.startswith("UPDATE rag.documents SET"):
            self.store.document_update_count += 1
            doc_id = params[-2]
            doc = self.store.documents[doc_id]
            set_part = compact.split("SET ", 1)[1].split(" WHERE ", 1)[0]
            cols = [item.split("=")[0].strip() for item in set_part.split(",")]
            for col, val in zip(cols, params[:-2]):
                doc[col] = copy.deepcopy(val.obj if hasattr(val, "obj") else val)
            doc["updated_at"] = datetime.now(timezone.utc)
            return []

        if "FROM rag.documents AS d LEFT JOIN rag.document_versions AS v" in compact:
            user_id, source_type, source_keys = params
            rows = []
            for doc in self.store.documents.values():
                if (
                    doc["user_id"] == user_id
                    and doc["source_type"] == source_type
                    and doc["source_key"] in source_keys
                ):
                    ver = self.store.versions.get(doc["latest_version_id"])
                    rows.append({
                        "source_key": doc["source_key"],
                        "document_id": doc["id"],
                        "deleted_at": doc["deleted_at"],
                        "latest_version_id": doc["latest_version_id"],
                        "latest_version_no": ver["version_no"] if ver else None,
                        "raw_sha256": ver["raw_sha256"] if ver else None,
                        "source_modified_at": ver["source_modified_at"] if ver else None,
                        "is_published": doc.get("published_version_id") == doc["latest_version_id"] and not doc["deleted_at"],
                    })
            return rows

        if "FROM rag.documents AS d WHERE" in compact:
            rows = []
            for doc in self.store.documents.values():
                if doc["user_id"] != params["user_id"] or doc["deleted_at"] is not None:
                    continue
                if "source_type" in params and doc["source_type"] != params["source_type"]:
                    continue
                rows.append(self._project_doc_columns(compact, doc))
            return rows

        if "FROM rag.documents WHERE user_id=%s AND id=%s AND deleted_at IS NULL" in compact:
            user_id, doc_id = params
            doc = self.store.documents.get(doc_id)
            if doc and doc["user_id"] == user_id and doc["deleted_at"] is None:
                return [self._project_doc_columns(compact, doc)]
            return []

        raise AssertionError(f"Unexpected SQL in fake store: {compact}")


class IngestServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.settings = Settings(
            app_database_url="unused",
            auth_database_url="unused",
            raw_storage_dir=self.root / "raw",
            chat_model_api_key="unused",
            chat_model_base_url="https://example.invalid/v1",
            chat_model_provider="openai",
            chat_model_name="test-chat",
            embedding_provider="dashscope",
            embedding_model="test-embed",
            embedding_dimensions=1024,
            embedding_chunk_size=800,
            embedding_chunk_overlap=120,
            embedding_api_key="unused",
            rerank_provider="dashscope",
            rerank_model="test-rerank",
            rerank_api_key="unused",
        )
        self.user = uuid4()
        self.store = FakeIngestStore(self.user)
        p = patch.object(documents, "user_transaction", self.store.transaction)
        p.start()
        self.addCleanup(p.stop)

    def test_upsert_creates_conversation_reuses_identical_and_versions_on_change(self):
        ts = datetime(2026, 12, 11, 7, 30, tzinfo=timezone.utc)
        body_v1 = "# 调试会话\n\n## Turn 1\n你好"
        first = documents.upsert_source_document(
            self.settings,
            self.user,
            source_type="conversation",
            source_key="dsh:--home--/session-1",
            title="调试会话",
            content=body_v1,
            tags=["dsh", "debug", "dsh"],
            metadata={"provider": "dsh", "turn_count": 1},
            source_modified_at=ts,
        )
        self.assertTrue(first.created_document)
        self.assertTrue(first.created_version)
        self.assertEqual(first.version_no, 1)
        self.assertEqual(first.source_type, "conversation")
        self.assertEqual(first.source_key, "dsh:--home--/session-1")
        self.assertFalse(first.is_published)
        self.assertTrue(first.storage_key.endswith(".md"))
        self.assertEqual(first.raw_sha256, sha256(body_v1.encode("utf-8")).hexdigest())
        v1_path = self.settings.raw_storage_dir / first.storage_key
        self.assertTrue(v1_path.is_file())
        self.assertEqual(v1_path.read_text(encoding="utf-8"), body_v1)
        self.assertEqual(self.store.documents[first.document_id]["tags"], ["dsh", "debug"])

        # 内容不变：复用版本并更新元数据，未传 tags 时保留既有 tags
        second = documents.upsert_source_document(
            self.settings,
            self.user,
            source_type="conversation",
            source_key="dsh:--home--/session-1",
            title="调试会话（更新标题）",
            content=body_v1,
            metadata={"provider": "dsh", "turn_count": 1, "model": "deepseek"},
        )
        self.assertFalse(second.created_document)
        self.assertFalse(second.created_version)
        self.assertEqual(second.document_id, first.document_id)
        self.assertEqual(second.version_id, first.version_id)
        self.assertEqual(self.store.documents[first.document_id]["title"], "调试会话（更新标题）")
        self.assertEqual(self.store.documents[first.document_id]["tags"], ["dsh", "debug"])
        self.assertEqual(
            self.store.documents[first.document_id]["metadata"],
            {"provider": "dsh", "turn_count": 1, "model": "deepseek"},
        )

        # 内容变化：追加 v2 且保持历史文件及 active_run_id 不变
        active_run = uuid4()
        self.store.documents[first.document_id]["active_run_id"] = active_run
        body_v2 = "# 调试会话\n\n## Turn 1\n你好\n\n## Turn 2\n继续"
        third = documents.upsert_source_document(
            self.settings,
            self.user,
            source_type="conversation",
            source_key="dsh:--home--/session-1",
            title="调试会话（v2）",
            content=body_v2,
        )
        self.assertFalse(third.created_document)
        self.assertTrue(third.created_version)
        self.assertEqual(third.version_no, 2)
        self.assertFalse(third.is_published)
        self.assertEqual(self.store.documents[first.document_id]["active_run_id"], active_run)
        self.assertEqual(self.store.documents[first.document_id]["title"], "调试会话（v2）")
        self.assertEqual(len(self.store.versions), 2)
        self.assertEqual(v1_path.read_text(encoding="utf-8"), body_v1)

    def test_upsert_folder_validation_and_plain_text_extension(self):
        valid_folder = uuid4()
        deleted_folder = uuid4()
        self.store.add_folder(valid_folder, deleted=False)
        self.store.add_folder(deleted_folder, deleted=True)

        with self.assertRaises(documents.FolderNotFoundError):
            documents.upsert_source_document(
                self.settings,
                self.user,
                source_type="web",
                source_key="https://example.com/a",
                title="缺失目录",
                content="hello",
                folder_id=uuid4(),
            )
        with self.assertRaises(documents.FolderNotFoundError):
            documents.upsert_source_document(
                self.settings,
                self.user,
                source_type="web",
                source_key="https://example.com/b",
                title="已删目录",
                content="hello",
                folder_id=deleted_folder,
            )
        self.assertFalse(self.settings.raw_storage_dir.exists())

        res = documents.upsert_source_document(
            self.settings,
            self.user,
            source_type="web",
            source_key="https://example.com/c",
            title="纯文本网页",
            content="plain text body",
            media_type="text/plain",
            folder_id=valid_folder,
        )
        self.assertTrue(res.storage_key.endswith(".txt"))
        self.assertEqual(self.store.documents[res.document_id]["folder_id"], valid_folder)

    def test_upsert_rejects_deleted_document_with_conflict_error(self):
        first = documents.upsert_source_document(
            self.settings,
            self.user,
            source_type="conversation",
            source_key="dsh:--home--/session-del",
            title="待删会话",
            content="hello",
        )
        self.store.documents[first.document_id]["deleted_at"] = datetime.now(timezone.utc)
        with self.assertRaises(documents.SourceDocumentDeletedError) as ctx:
            documents.upsert_source_document(
                self.settings,
                self.user,
                source_type="conversation",
                source_key="dsh:--home--/session-del",
                title="待删会话",
                content="hello updated",
            )
        self.assertEqual(ctx.exception.document_id, first.document_id)
        self.assertEqual(len(self.store.versions), 1)

    def test_upsert_handles_concurrent_insert_conflict_idempotently(self):
        self.store.conflict_once = True
        res = documents.upsert_source_document(
            self.settings,
            self.user,
            source_type="conversation",
            source_key="dsh:--home--/race",
            title="并发会话",
            content="race content",
        )
        self.assertFalse(res.created_document)
        self.assertTrue(res.created_version)
        self.assertEqual(res.version_no, 1)

        self.store.conflict_once = True
        self.store.conflict_deleted = True
        with self.assertRaises(documents.SourceDocumentDeletedError):
            documents.upsert_source_document(
                self.settings,
                self.user,
                source_type="conversation",
                source_key="dsh:--home--/race-del",
                title="并发已删会话",
                content="race content",
            )

    def test_upsert_cleans_up_snapshot_when_sql_fails(self):
        self.store.fail_on_version_insert = True
        with self.assertRaises(RuntimeError):
            documents.upsert_source_document(
                self.settings,
                self.user,
                source_type="conversation",
                source_key="dsh:--home--/fail",
                title="失败会话",
                content="cleanup me",
            )
        files = list(self.settings.raw_storage_dir.rglob("*.md")) if self.settings.raw_storage_dir.exists() else []
        self.assertEqual(files, [])
        self.assertEqual(self.store.documents, {})

    def test_upsert_repairs_latest_pointer_and_checks_snapshot_integrity(self):
        first = documents.upsert_source_document(
            self.settings,
            self.user,
            source_type="file",
            source_key="local:doc-1",
            title="本地文档",
            content="same content",
        )
        self.store.documents[first.document_id]["latest_version_id"] = None
        repaired = documents.upsert_source_document(
            self.settings,
            self.user,
            source_type="file",
            source_key="local:doc-1",
            title="本地文档",
            content="same content",
        )
        self.assertEqual(repaired.version_id, first.version_id)
        self.assertEqual(self.store.documents[first.document_id]["latest_version_id"], first.version_id)

        snapshot = self.settings.raw_storage_dir / first.storage_key
        snapshot.write_text("tampered", encoding="utf-8")
        with self.assertRaises(documents.DocumentContentUnavailableError):
            documents.upsert_source_document(
                self.settings,
                self.user,
                source_type="file",
                source_key="local:doc-1",
                title="本地文档",
                content="same content",
            )

        snapshot.unlink()
        with self.assertRaises(documents.DocumentContentUnavailableError):
            documents.upsert_source_document(
                self.settings,
                self.user,
                source_type="file",
                source_key="local:doc-1",
                title="本地文档",
                content="same content",
            )

    def test_upsert_input_validation(self):
        base_kwargs = dict(
            source_type="conversation",
            source_key="dsh:valid/1",
            title="有效标题",
            content="valid body",
        )

        with self.assertRaises(TypeError):
            documents.upsert_source_document(self.settings, self.user, **{**base_kwargs, "source_type": 123})
        with self.assertRaises(ValueError):
            documents.upsert_source_document(self.settings, self.user, **{**base_kwargs, "source_type": "email"})

        for bad_key in ("", "   ", "a" * 256, "bad\x00key", "bad\nkey", "bad\tkey"):
            with self.assertRaises(ValueError):
                documents.upsert_source_document(self.settings, self.user, **{**base_kwargs, "source_key": bad_key})
        with self.assertRaises(TypeError):
            documents.upsert_source_document(self.settings, self.user, **{**base_kwargs, "source_key": 123})

        for bad_title in ("", "   ", "t" * 201, "bad\x00title"):
            with self.assertRaises(ValueError):
                documents.upsert_source_document(self.settings, self.user, **{**base_kwargs, "title": bad_title})

        for bad_content in ("has\x00null", "\ud800"):
            with self.assertRaises(ValueError):
                documents.upsert_source_document(self.settings, self.user, **{**base_kwargs, "content": bad_content})
        with patch.object(documents, "MAX_INGEST_BYTES", 8):
            with self.assertRaises(ValueError):
                documents.upsert_source_document(self.settings, self.user, **{**base_kwargs, "content": "123456789"})

        with self.assertRaises(ValueError):
            documents.upsert_source_document(self.settings, self.user, **{**base_kwargs, "media_type": "text/html"})

        with self.assertRaises(TypeError):
            documents.upsert_source_document(self.settings, self.user, **{**base_kwargs, "tags": "tag"})
        with self.assertRaises(ValueError):
            documents.upsert_source_document(self.settings, self.user, **{**base_kwargs, "tags": [""]})
        with self.assertRaises(ValueError):
            documents.upsert_source_document(self.settings, self.user, **{**base_kwargs, "tags": ["x" * 51]})
        with self.assertRaises(ValueError):
            documents.upsert_source_document(
                self.settings,
                self.user,
                **{**base_kwargs, "tags": [f"t{i}" for i in range(51)]},
            )

        with self.assertRaises(TypeError):
            documents.upsert_source_document(self.settings, self.user, **{**base_kwargs, "metadata": ["not", "dict"]})
        with self.assertRaises(ValueError):
            documents.upsert_source_document(
                self.settings,
                self.user,
                **{**base_kwargs, "metadata": {"bad": "x\x00y"}},
            )
        with self.assertRaises(ValueError):
            documents.upsert_source_document(
                self.settings,
                self.user,
                **{**base_kwargs, "metadata": {"nan": float("nan")}},
            )
        with self.assertRaises(ValueError):
            documents.upsert_source_document(
                self.settings,
                self.user,
                **{**base_kwargs, "metadata": {"surrogate": "\ud800"}},
            )
        with patch.object(documents, "MAX_METADATA_BYTES", 16):
            with self.assertRaises(ValueError):
                documents.upsert_source_document(
                    self.settings,
                    self.user,
                    **{**base_kwargs, "metadata": {"long": "a" * 30}},
                )

        with self.assertRaises(TypeError):
            documents.upsert_source_document(
                self.settings,
                self.user,
                **{**base_kwargs, "source_modified_at": "2026-12-11T00:00:00Z"},
            )
        with self.assertRaises(ValueError):
            documents.upsert_source_document(
                self.settings,
                self.user,
                **{**base_kwargs, "source_modified_at": datetime(2026, 12, 11, 0, 0)},
            )

    def test_status_and_list_documents_source_type_filter(self):
        ts = datetime(2026, 12, 11, 7, 30, tzinfo=timezone.utc)
        c = documents.upsert_source_document(
            self.settings,
            self.user,
            source_type="conversation",
            source_key="dsh:a/1",
            title="会话 A",
            content="body",
            metadata={"provider": "dsh"},
            source_modified_at=ts,
        )
        deleted_doc = documents.upsert_source_document(
            self.settings,
            self.user,
            source_type="conversation",
            source_key="dsh:a/deleted",
            title="已删会话",
            content="body",
        )
        self.store.documents[deleted_doc.document_id]["deleted_at"] = datetime.now(timezone.utc)
        documents.upsert_source_document(
            self.settings,
            self.user,
            source_type="file",
            source_key="file:b/1",
            title="资料 B",
            content="body",
        )
        statuses = documents.get_source_documents_status(
            self.settings,
            self.user,
            source_type="conversation",
            source_keys=["dsh:a/1", "dsh:missing", "dsh:a/deleted", "dsh:a/1"],
        )
        self.assertEqual(len(statuses), 3)
        self.assertTrue(statuses[0]["exists"])
        self.assertFalse(statuses[0]["deleted"])
        self.assertEqual(statuses[0]["document_id"], c.document_id)
        self.assertEqual(statuses[0]["latest_version_no"], 1)
        self.assertEqual(statuses[0]["source_modified_at"], ts)
        self.assertFalse(statuses[1]["exists"])
        self.assertIsNone(statuses[1]["document_id"])
        self.assertTrue(statuses[2]["exists"])
        self.assertTrue(statuses[2]["deleted"])

        with self.assertRaises(ValueError):
            documents.get_source_documents_status(
                self.settings,
                self.user,
                source_type="conversation",
                source_keys=[],
            )
        with self.assertRaises(ValueError):
            documents.get_source_documents_status(
                self.settings,
                self.user,
                source_type="conversation",
                source_keys=[f"k:{i}" for i in range(101)],
            )
        with self.assertRaises(ValueError):
            documents.get_source_documents_status(
                self.settings,
                self.user,
                source_type="conversation",
                source_keys=["k:dup"] * 101,
            )

        convs = documents.list_documents(
            self.settings,
            self.user,
            scope="all",
            source_type="conversation",
        )
        self.assertEqual([d["title"] for d in convs], ["会话 A"])
        self.assertEqual(convs[0]["metadata"], {"provider": "dsh"})
        self.assertNotIn("source_key", convs[0])

        all_docs = documents.list_documents(
            self.settings,
            self.user,
            scope="all",
            source_type="",
        )
        self.assertEqual({d["title"] for d in all_docs}, {"会话 A", "资料 B"})

        with self.assertRaises(ValueError):
            documents.list_documents(
                self.settings,
                self.user,
                scope="all",
                source_type="invalid",
            )

        detail = documents.get_document(self.settings, self.user, c.document_id)
        self.assertEqual(detail["source_key"], "dsh:a/1")
        self.assertEqual(detail["source_type"], "conversation")
        self.assertEqual(detail["metadata"], {"provider": "dsh"})

    def test_upsert_identical_retry_skips_document_update_and_preserves_updated_at(self):
        first = documents.upsert_source_document(
            self.settings,
            self.user,
            source_type="conversation",
            source_key="dsh:--home--/noop",
            title="幂等会话",
            content="same body",
            tags=["a", "b"],
            metadata={"provider": "dsh", "turn_count": 2},
        )
        initial_updated_at = self.store.documents[first.document_id]["updated_at"]
        self.store.document_update_count = 0

        # 完全相同的重复同步（包含未传 tags/metadata 以及显式传入相同 tags/metadata）
        retry_omitted = documents.upsert_source_document(
            self.settings,
            self.user,
            source_type="conversation",
            source_key="dsh:--home--/noop",
            title="幂等会话",
            content="same body",
        )
        retry_exact = documents.upsert_source_document(
            self.settings,
            self.user,
            source_type="conversation",
            source_key="dsh:--home--/noop",
            title="幂等会话",
            content="same body",
            tags=["a", "b"],
            metadata={"provider": "dsh", "turn_count": 2},
        )
        self.assertFalse(retry_omitted.created_version)
        self.assertFalse(retry_exact.created_version)
        self.assertEqual(self.store.document_update_count, 0)
        self.assertEqual(self.store.documents[first.document_id]["updated_at"], initial_updated_at)

        # 内容不变但仅 metadata 变化时应触发更新
        documents.upsert_source_document(
            self.settings,
            self.user,
            source_type="conversation",
            source_key="dsh:--home--/noop",
            title="幂等会话",
            content="same body",
            metadata={"provider": "dsh", "turn_count": 3},
        )
        self.assertEqual(self.store.document_update_count, 1)
        self.assertEqual(
            self.store.documents[first.document_id]["metadata"],
            {"provider": "dsh", "turn_count": 3},
        )
