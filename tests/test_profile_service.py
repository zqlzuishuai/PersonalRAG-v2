"""服务端用户画像编排与持久化服务 profile_service.py 单元测试（TDD）。"""
from __future__ import annotations

import copy
import json
import tempfile
import unittest
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID, uuid4

from psycopg.errors import CheckViolation, UniqueViolation

import documents
import profile_service
from config import Settings
from profile_prompts import DEFAULT_DIMENSIONS, compute_semantic_config_hash


class FakeCursor:
    def __init__(self, conn: FakeConnection):
        self.conn = conn
        self._rows: list = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql: str, params=None):
        self._rows = self.conn._execute(sql, params)
        return self

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class FakeProfileStore:
    """内存模拟 PostgreSQL（含 RLS 用户隔离、唯一部分索引、CHECK 约束及事务边界跟踪）。"""

    def __init__(self, users: list[UUID]):
        self.users = set(users)
        self.folders: dict[UUID, dict] = {}
        self.documents: dict[UUID, dict] = {}
        self.versions: dict[UUID, dict] = {}
        self.configs: dict[UUID, dict] = {}
        self.memory_profiles: dict[UUID, dict] = {}
        self.runs: dict[UUID, dict] = {}
        self.extracted_versions: dict[tuple[UUID, UUID, str], dict] = {}
        self.in_transaction = False
        self.tx_count = 0
        self._clock = datetime(2026, 12, 11, 8, 0, 0, tzinfo=timezone.utc)

    def next_now(self) -> datetime:
        self._clock = self._clock + timedelta(seconds=1)
        return self._clock

    def add_folder(self, user_id: UUID, folder_id: UUID | None = None) -> UUID:
        fid = folder_id or uuid4()
        now = self.next_now()
        self.folders[fid] = {
            "id": fid,
            "user_id": user_id,
            "deleted_at": None,
            "created_at": now,
            "updated_at": now,
        }
        return fid

    @contextmanager
    def transaction(self, _settings, user_id):
        uid = UUID(str(user_id))
        if uid not in self.users:
            raise ValueError(f"unknown user {uid}")
        assert not self.in_transaction, "嵌套数据库事务不被允许"
        snapshot = copy.deepcopy(
            (
                self.folders,
                self.documents,
                self.versions,
                self.configs,
                self.memory_profiles,
                self.runs,
                self.extracted_versions,
            )
        )
        self.in_transaction = True
        self.tx_count += 1
        try:
            yield FakeConnection(self, uid)
        except BaseException:
            (
                self.folders,
                self.documents,
                self.versions,
                self.configs,
                self.memory_profiles,
                self.runs,
                self.extracted_versions,
            ) = snapshot
            raise
        finally:
            self.in_transaction = False


class FakeConnection:
    def __init__(self, store: FakeProfileStore, user_id: UUID):
        self.store = store
        self.user_id = user_id

    def cursor(self, row_factory=None):
        return FakeCursor(self)

    def execute(self, sql: str, params=None):
        cur = FakeCursor(self)
        cur.execute(sql, params)
        return cur

    @staticmethod
    def _unwrap(val):
        return val.obj if hasattr(val, "obj") else val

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

    def _validate_run_constraints(self, run: dict) -> None:
        status = run["status"]
        if status not in {"queued", "running", "pending_review", "applied", "discarded", "failed"}:
            raise CheckViolation("invalid run status")
        if status == "running" and run["started_at"] is None:
            raise CheckViolation("running requires started_at")
        if (status in {"pending_review", "applied", "discarded", "failed"}) != (run["finished_at"] is not None):
            raise CheckViolation("finished_at invariant violated")
        if (status in {"applied", "discarded"}) != (run["reviewed_at"] is not None):
            raise CheckViolation("reviewed_at invariant violated")

    def _filter_candidate_docs(self, compact: str, params: dict) -> list[dict]:
        uid = params["user_id"]
        assert uid == self.user_id
        source_types = set(params["source_types"])
        provider_filters = set(params.get("provider_filters") or [])
        folder_ids = set(params.get("folder_ids") or [])
        tag_filters = set(params.get("tag_filters") or [])
        document_ids = set(params["document_ids"]) if "document_ids" in params else None
        config_hash = params.get("config_hash")
        check_not_extracted = "NOT EXISTS" in compact

        matched = []
        for doc in self.store.documents.values():
            if doc["user_id"] != self.user_id:
                continue
            if doc["deleted_at"] is not None or doc["latest_version_id"] is None:
                continue
            if doc["source_type"] not in source_types:
                continue
            if provider_filters:
                provider = (doc.get("metadata") or {}).get("provider")
                if provider not in provider_filters:
                    continue
            if folder_ids and doc.get("folder_id") not in folder_ids:
                continue
            if tag_filters and not tag_filters.issubset(set(doc.get("tags") or [])):
                continue
            if document_ids is not None and doc["id"] not in document_ids:
                continue
            if check_not_extracted:
                key = (self.user_id, doc["latest_version_id"], config_hash)
                if key in self.store.extracted_versions:
                    continue
            matched.append(doc)
        matched.sort(key=lambda d: (d["updated_at"], d["id"]), reverse=True)
        return matched

    def _execute(self, sql: str, params):
        compact = " ".join(sql.split())

        if "error_code = 'timeout'" in compact or "error_code = 'stale_draft'" in compact:
            uid, = params
            stale = "stale_draft" in compact
            for r in self.store.runs.values():
                if r["user_id"] != uid or r["status"] not in ("pending_review", "running"):
                    continue
                pending = r["status"] == "pending_review"
                if not stale and (pending or r["started_at"] > self.store._clock - timedelta(minutes=30)):
                    continue
                now = self.store.next_now()
                r.update(status="discarded" if pending else "failed", reviewed_at=now if pending else None,
                         finished_at=r["finished_at"] or now, error_code="stale_draft" if stale else "timeout")
                self._validate_run_constraints(r)
            return []

        # ---- documents.py support (for real upsert/read in tests) ----
        if compact.startswith("SELECT pg_advisory_xact_lock"):
            return [(None,)]

        if "FROM rag.folders" in compact and "deleted_at IS NULL" in compact:
            folder_id, user_id = params
            folder = self.store.folders.get(folder_id)
            if folder and folder["user_id"] == user_id and folder["deleted_at"] is None:
                return [(folder_id,)]
            return []

        if "FROM rag.documents WHERE user_id = %s AND source_type = %s AND source_key = %s" in compact:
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
            now = self.store.next_now()
            self.store.documents[doc_id] = {
                "id": doc_id,
                "folder_id": folder_id,
                "user_id": user_id,
                "title": title,
                "source_type": source_type,
                "source_key": source_key,
                "tags": list(tags),
                "metadata": copy.deepcopy(self._unwrap(metadata)),
                "latest_version_id": None,
                "active_run_id": None,
                "deleted_at": None,
                "created_at": now,
                "updated_at": now,
            }
            return [{"id": doc_id}]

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
                "metadata": copy.deepcopy(self._unwrap(metadata)),
            }
            return []

        if compact.startswith("UPDATE rag.documents SET"):
            doc_id = params[-2]
            doc = self.store.documents[doc_id]
            set_part = compact.split("SET ", 1)[1].split(" WHERE ", 1)[0]
            cols = [item.split("=")[0].strip() for item in set_part.split(",")]
            for col, val in zip(cols, params[:-2]):
                doc[col] = copy.deepcopy(self._unwrap(val))
            doc["updated_at"] = self.store.next_now()
            return []

        if (
            "SELECT v.storage_key, v.raw_sha256, v.byte_size, v.version_no, v.media_type "
            "FROM rag.documents AS d JOIN rag.document_versions AS v"
        ) in compact:
            user_id, doc_id, version_id = params
            doc = self.store.documents.get(doc_id)
            ver = self.store.versions.get(version_id)
            if (
                not doc
                or not ver
                or doc["user_id"] != user_id
                or ver["user_id"] != user_id
                or ver["document_id"] != doc_id
                or doc["deleted_at"] is not None
            ):
                return []
            return [{
                "storage_key": ver["storage_key"],
                "raw_sha256": ver["raw_sha256"],
                "byte_size": ver["byte_size"],
                "version_no": ver["version_no"],
                "media_type": ver["media_type"],
            }]

        # ---- profile_extraction_configs ----
        if compact.startswith("INSERT INTO rag.profile_extraction_configs"):
            (uid,) = params
            assert uid == self.user_id
            if uid not in self.store.configs:
                now = self.store.next_now()
                self.store.configs[uid] = {
                    "user_id": uid,
                    "enabled": False,
                    "source_types": ["conversation"],
                    "provider_filters": [],
                    "folder_ids": [],
                    "tag_filters": [],
                    "dimensions": [dict(d) for d in DEFAULT_DIMENSIONS],
                    "extra_instructions": "",
                    "max_input_tokens": 32000,
                    "collapse_long_blocks": True,
                    "created_at": now,
                    "updated_at": now,
                }
            return []

        if "FROM rag.profile_extraction_configs" in compact and compact.startswith("SELECT"):
            (uid,) = params
            assert uid == self.user_id
            cfg = self.store.configs.get(uid)
            return [copy.deepcopy(cfg)] if cfg else []

        if compact.startswith("UPDATE rag.profile_extraction_configs SET"):
            (
                enabled,
                source_types,
                provider_filters,
                folder_ids,
                tag_filters,
                dimensions,
                extra_instructions,
                max_input_tokens,
                collapse_long_blocks,
                uid,
            ) = params
            assert uid == self.user_id
            if not source_types or not set(source_types).issubset({"conversation", "file", "web"}):
                raise CheckViolation("invalid source_types")
            if not (4000 <= max_input_tokens <= 128000):
                raise CheckViolation("max_input_tokens out of range")
            cfg = self.store.configs[uid]
            cfg.update(
                {
                    "enabled": bool(enabled),
                    "source_types": list(source_types),
                    "provider_filters": list(provider_filters),
                    "folder_ids": list(folder_ids),
                    "tag_filters": list(tag_filters),
                    "dimensions": copy.deepcopy(self._unwrap(dimensions)),
                    "extra_instructions": extra_instructions,
                    "max_input_tokens": int(max_input_tokens),
                    "collapse_long_blocks": bool(collapse_long_blocks),
                    "updated_at": self.store.next_now(),
                }
            )
            return [copy.deepcopy(cfg)]

        # ---- user_memory_profiles ----
        if compact.startswith("INSERT INTO rag.user_memory_profiles"):
            (uid,) = params
            assert uid == self.user_id
            if uid not in self.store.memory_profiles:
                now = self.store.next_now()
                self.store.memory_profiles[uid] = {
                    "user_id": uid,
                    "profile_data": {},
                    "locked_keys": [],
                    "rejected_items": {},
                    "revision": 1,
                    "last_extracted_at": None,
                    "created_at": now,
                    "updated_at": now,
                }
            return []

        if "FROM rag.user_memory_profiles" in compact and compact.startswith("SELECT"):
            (uid,) = params
            assert uid == self.user_id
            row = self.store.memory_profiles.get(uid)
            if not row:
                return []
            if "SELECT profile_data, updated_at" in compact:
                return [{"profile_data": copy.deepcopy(row["profile_data"]), "updated_at": row["updated_at"]}]
            return [copy.deepcopy(row)]

        if compact.startswith("UPDATE rag.user_memory_profiles SET"):
            if "last_extracted_at = now()" in compact:
                profile_data, rejected_items, uid = params
                assert uid == self.user_id
                row = self.store.memory_profiles[uid]
                now = self.store.next_now()
                row["profile_data"] = copy.deepcopy(self._unwrap(profile_data))
                row["rejected_items"] = copy.deepcopy(self._unwrap(rejected_items))
                row["revision"] += 1
                row["last_extracted_at"] = now
                row["updated_at"] = now
                return [copy.deepcopy(row)]
            profile_data, locked_keys, rejected_items, uid = params
            assert uid == self.user_id
            row = self.store.memory_profiles[uid]
            row["profile_data"] = copy.deepcopy(self._unwrap(profile_data))
            row["locked_keys"] = list(locked_keys)
            row["rejected_items"] = copy.deepcopy(self._unwrap(rejected_items))
            row["revision"] += 1
            row["updated_at"] = self.store.next_now()
            return [copy.deepcopy(row)]

        # ---- candidate documents scan ----
        if "SELECT COUNT(*) AS total_count FROM rag.documents AS d" in compact:
            matched = self._filter_candidate_docs(compact, params)
            return [{"total_count": len(matched)}]

        if "FROM rag.documents AS d JOIN rag.document_versions AS v" in compact:
            matched = self._filter_candidate_docs(compact, params)[: params["limit"]]
            rows = []
            for doc in matched:
                ver = self.store.versions[doc["latest_version_id"]]
                rows.append(
                    {
                        "document_id": doc["id"],
                        "version_id": ver["id"],
                        "version_no": ver["version_no"],
                        "title": doc["title"],
                        "source_type": doc["source_type"],
                        "metadata": copy.deepcopy(doc["metadata"]),
                        "updated_at": doc["updated_at"],
                        "source_modified_at": ver.get("source_modified_at"),
                    }
                )
            return rows

        # ---- profile_extraction_runs ----
        if compact.startswith("INSERT INTO rag.profile_extraction_runs"):
            (
                uid,
                config_hash,
                config_snapshot,
                model_config,
                source_version_ids,
                source_summaries,
            ) = params
            assert uid == self.user_id
            for existing in self.store.runs.values():
                if existing["user_id"] == uid and existing["status"] == "running":
                    raise UniqueViolation("duplicate running extraction for user")
            now = self.store.next_now()
            run_id = uuid4()
            run = {
                "id": run_id,
                "user_id": uid,
                "status": "running",
                "config_hash": config_hash,
                "config_snapshot": copy.deepcopy(self._unwrap(config_snapshot)),
                "model_config": copy.deepcopy(self._unwrap(model_config)),
                "source_version_ids": list(source_version_ids),
                "source_summaries": copy.deepcopy(self._unwrap(source_summaries)),
                "extracted_delta": {},
                "proposed_profile": {},
                "error_code": None,
                "error_summary": None,
                "started_at": now,
                "finished_at": None,
                "reviewed_at": None,
                "created_at": now,
                "updated_at": now,
            }
            self._validate_run_constraints(run)
            self.store.runs[run_id] = run
            return [copy.deepcopy(run)]

        if compact.startswith("UPDATE rag.profile_extraction_runs SET status = 'pending_review'"):
            (
                model_config,
                source_version_ids,
                source_summaries,
                extracted_delta,
                proposed_profile,
                run_id,
                uid,
            ) = params
            assert uid == self.user_id
            run = self.store.runs.get(run_id)
            if not run or run["user_id"] != uid or run["status"] != "running":
                return []
            now = self.store.next_now()
            run.update(
                {
                    "status": "pending_review",
                    "model_config": copy.deepcopy(self._unwrap(model_config)),
                    "source_version_ids": list(source_version_ids),
                    "source_summaries": copy.deepcopy(self._unwrap(source_summaries)),
                    "extracted_delta": copy.deepcopy(self._unwrap(extracted_delta)),
                    "proposed_profile": copy.deepcopy(self._unwrap(proposed_profile)),
                    "finished_at": now,
                    "updated_at": now,
                }
            )
            self._validate_run_constraints(run)
            return [copy.deepcopy(run)]

        if compact.startswith("UPDATE rag.profile_extraction_runs SET status = 'failed'"):
            error_code, error_summary, run_id, uid = params
            assert uid == self.user_id
            run = self.store.runs.get(run_id)
            if not run or run["user_id"] != uid or run["status"] != "running":
                return []
            now = self.store.next_now()
            run.update(
                {
                    "status": "failed",
                    "error_code": error_code,
                    "error_summary": error_summary,
                    "finished_at": now,
                    "updated_at": now,
                }
            )
            self._validate_run_constraints(run)
            return []

        if compact.startswith("UPDATE rag.profile_extraction_runs SET status = 'applied'"):
            run_id, uid = params
            assert uid == self.user_id
            run = self.store.runs.get(run_id)
            if not run or run["user_id"] != uid or run["status"] != "pending_review":
                return []
            now = self.store.next_now()
            run.update({"status": "applied", "reviewed_at": now, "updated_at": now})
            self._validate_run_constraints(run)
            return [copy.deepcopy(run)]

        if compact.startswith("UPDATE rag.profile_extraction_runs SET status = 'discarded'"):
            run_id, uid = params
            assert uid == self.user_id
            run = self.store.runs.get(run_id)
            if not run or run["user_id"] != uid or run["status"] != "pending_review":
                return []
            now = self.store.next_now()
            run.update({"status": "discarded", "reviewed_at": now, "updated_at": now})
            self._validate_run_constraints(run)
            return [copy.deepcopy(run)]

        if "FROM rag.profile_extraction_runs" in compact and compact.startswith("SELECT"):
            if "WHERE user_id = %s AND status = 'pending_review'" in compact:
                (uid,) = params
                assert uid == self.user_id
                rows = [
                    copy.deepcopy(r)
                    for r in self.store.runs.values()
                    if r["user_id"] == uid and r["status"] == "pending_review"
                ]
                rows.sort(key=lambda r: (r["created_at"], r["id"]), reverse=True)
                return rows[:1]
            if "WHERE id = %s AND user_id = %s" in compact:
                run_id, uid = params
                assert uid == self.user_id
                r = self.store.runs.get(run_id)
                if not r or r["user_id"] != uid:
                    return []
                return [copy.deepcopy(r)]
            if "WHERE user_id = %s ORDER BY created_at DESC" in compact:
                uid, limit, offset = params
                assert uid == self.user_id
                rows = [copy.deepcopy(r) for r in self.store.runs.values() if r["user_id"] == uid]
                rows.sort(key=lambda r: (r["created_at"], r["id"]), reverse=True)
                return rows[offset : offset + limit]

        # ---- profile_extracted_versions ----
        if compact.startswith("INSERT INTO rag.profile_extracted_versions"):
            config_hash, run_id, uid, version_ids = params
            assert uid == self.user_id
            for vid in version_ids:
                ver = self.store.versions.get(vid)
                if ver and ver["user_id"] == uid:
                    key = (uid, vid, config_hash)
                    if key not in self.store.extracted_versions:
                        self.store.extracted_versions[key] = {
                            "user_id": uid,
                            "document_id": ver["document_id"],
                            "version_id": vid,
                            "config_hash": config_hash,
                            "run_id": run_id,
                            "created_at": self.store.next_now(),
                        }
            return []

        raise AssertionError(f"Unhandled SQL in FakeProfileStore: {compact}")


class FakeChatModel:
    """可编程假模型，同时校验调用期间绝不持有数据库事务。"""

    def __init__(self, store: FakeProfileStore, handler):
        self.store = store
        self.handler = handler
        self.calls: list[list] = []
        self.model_name = "fake-profile-model"

    def invoke(self, messages):
        assert not self.store.in_transaction, "严禁在数据库事务内调用 chat_model.invoke"
        self.calls.append(messages)
        result = self.handler(len(self.calls), messages)
        if isinstance(result, BaseException):
            raise result
        if isinstance(result, str):
            return SimpleNamespace(content=result)
        return SimpleNamespace(content=json.dumps(result, ensure_ascii=False))


class ProfileServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.settings = Settings(
            app_database_url="unused",
            auth_database_url="unused",
            raw_storage_dir=self.root / "raw",
            chat_model_api_key="unused-test-key",
            chat_model_base_url="https://example.invalid/v1",
            chat_model_provider="openai",
            chat_model_name="test-chat-model",
            embedding_provider="dashscope",
            embedding_model="test-model",
            embedding_dimensions=1024,
            embedding_chunk_size=800,
            embedding_chunk_overlap=120,
            embedding_api_key="unused-test-key",
            rerank_provider="dashscope",
            rerank_model="test-rerank-model",
            rerank_api_key="unused-test-key",
        )
        self.user_a = UUID("11111111-1111-4111-8111-111111111111")
        self.user_b = UUID("22222222-2222-4222-8222-222222222222")
        self.store = FakeProfileStore([self.user_a, self.user_b])

        stack = self.enterContext(ExitStack())
        stack.enter_context(patch.object(documents, "user_transaction", self.store.transaction))
        stack.enter_context(patch.object(profile_service, "user_transaction", self.store.transaction))

    def _ingest_doc(
        self,
        *,
        user_id: UUID | None = None,
        source_type: str = "conversation",
        source_key: str,
        title: str,
        content: str,
        folder_id: UUID | None = None,
        tags: list[str] | None = None,
        metadata: dict | None = None,
        deleted: bool = False,
    ):
        uid = user_id or self.user_a
        res = documents.upsert_source_document(
            self.settings,
            uid,
            source_type=source_type,
            source_key=source_key,
            title=title,
            content=content,
            folder_id=folder_id,
            tags=tags,
            metadata=metadata,
        )
        if deleted:
            self.store.documents[res.document_id]["deleted_at"] = datetime.now(timezone.utc)
        return res

    def test_disabled_and_pending_extraction_guards(self):
        args = self.settings, self.user_a
        self._ingest_doc(source_key="guard", title="guard", content="text")
        model = FakeChatModel(self.store, lambda *_: {"general":"sample","hardware":[],"software":[],"skill":[],"preference":""})
        with self.assertRaises(profile_service.ProfileRunStateError):
            profile_service.run_profile_extraction(*args, chat_model=model)
        profile_service.save_profile_config(*args, {"enabled": True})
        draft = profile_service.run_profile_extraction(*args, chat_model=model)["run"]
        profile_service.save_profile_config(*args, {"enabled": True})
        self.assertEqual(profile_service.get_user_memory_profile(*args)["pending_review_run"]["id"], draft["id"])
        with self.assertRaises(profile_service.ProfileRunStateError):
            profile_service.run_profile_extraction(*args, chat_model=model, force_reextract=True)
        profile_service.save_profile_config(*args, {"enabled": False})
        self.assertIsNone(profile_service.get_user_memory_profile(*args)["pending_review_run"])
        self.assertEqual(profile_service.get_profile_extraction(*args, draft["id"])["error_code"], "stale_draft")
        self.assertFalse(self.store.extracted_versions)

    def test_manual_change_blocks_stale_draft_even_after_refresh(self):
        args = self.settings, self.user_a
        profile_service.save_profile_config(*args, {"enabled": True})
        self._ingest_doc(source_key="stale", title="demo", content="text")
        model = FakeChatModel(self.store, lambda *_: {"general":"old","hardware":[],"software":[],"skill":[],"preference":""})
        draft = profile_service.run_profile_extraction(*args, chat_model=model)["run"]
        mem = profile_service.update_user_memory_profile(*args, expected_revision=1, profile_data={"general":"manual"})
        self.assertIsNone(mem["pending_review_run"])
        with self.assertRaises(profile_service.ProfileRunStateError):
            profile_service.apply_profile_extraction(*args, draft["id"], expected_revision=mem["revision"])
        self.assertEqual(profile_service.get_published_user_profile(*args)["profile_data"]["general"], "manual")
        self.assertFalse(self.store.extracted_versions)

    def test_default_config_and_save_validation_and_custom_dimensions(self):
        cfg = profile_service.get_profile_config(self.settings, self.user_a)
        self.assertFalse(cfg["enabled"])
        self.assertEqual(cfg["source_types"], ["conversation"])
        self.assertEqual(cfg["provider_filters"], [])
        self.assertEqual(cfg["folder_ids"], [])
        self.assertEqual(cfg["tag_filters"], [])
        self.assertEqual([d["key"] for d in cfg["dimensions"]], [d["key"] for d in DEFAULT_DIMENSIONS])
        self.assertEqual(cfg["extra_instructions"], "")
        self.assertEqual(cfg["max_input_tokens"], 32000)
        self.assertTrue(cfg["collapse_long_blocks"])
        expected_hash = compute_semantic_config_hash(cfg["dimensions"], "")
        self.assertEqual(cfg["config_hash"], expected_hash)

        folder_id = self.store.add_folder(self.user_a)
        custom_dims = [dict(d) for d in DEFAULT_DIMENSIONS] + [
            {
                "key": "active_projects",
                "label": "在研项目",
                "value_type": "list",
                "enabled": True,
                "builtin": False,
                "description": "用户当前正在开发的主要项目",
            }
        ]
        saved = profile_service.save_profile_config(
            self.settings,
            self.user_a,
            {
                "enabled": True,
                "source_types": ["conversation", "web"],
                "provider_filters": ["dsh", "dsh"],
                "folder_ids": [str(folder_id)],
                "tag_filters": ["rag", "python"],
                "dimensions": custom_dims,
                "extra_instructions": "  只记录长期使用的工具  ",
                "max_input_tokens": 64000,
                "collapse_long_blocks": False,
            },
        )
        self.assertTrue(saved["enabled"])
        self.assertEqual(saved["source_types"], ["conversation", "web"])
        self.assertEqual(saved["provider_filters"], ["dsh"])
        self.assertEqual(saved["folder_ids"], [folder_id])
        self.assertEqual(saved["tag_filters"], ["rag", "python"])
        self.assertEqual(len(saved["dimensions"]), 6)
        self.assertEqual(saved["extra_instructions"], "只记录长期使用的工具")
        self.assertEqual(saved["max_input_tokens"], 64000)
        self.assertFalse(saved["collapse_long_blocks"])

        reread = profile_service.get_profile_config(self.settings, self.user_a)
        self.assertEqual(reread["dimensions"][-1]["key"], "active_projects")
        self.assertEqual(reread["config_hash"], saved["config_hash"])

        # 非语义参数（max_input_tokens / collapse_long_blocks）调整不改变 config_hash
        updated_packing = profile_service.save_profile_config(
            self.settings,
            self.user_a,
            {"max_input_tokens": 16000, "collapse_long_blocks": True},
        )
        self.assertEqual(updated_packing["config_hash"], saved["config_hash"])

        # 非法配置校验
        invalid_cases = [
            {"source_types": []},
            {"source_types": ["invalid_type"]},
            {"source_types": "conversation"},
            {"max_input_tokens": 3999},
            {"max_input_tokens": 128001},
            {"max_input_tokens": True},
            {"max_input_tokens": "32000"},
            {"dimensions": [dict(d) for d in DEFAULT_DIMENSIONS[1:]]},
            {"dimensions": [dict(d, enabled=False) for d in DEFAULT_DIMENSIONS]},
            {"extra_instructions": "x" * 2001},
            {"folder_ids": ["not-a-uuid"]},
            {"enabled": "true"},
        ]
        for bad_payload in invalid_cases:
            with self.subTest(bad_payload=bad_payload):
                with self.assertRaises(ValueError):
                    profile_service.save_profile_config(self.settings, self.user_a, bad_payload)

    def test_update_user_memory_profile_optimistic_lock_and_validation(self):
        initial = profile_service.get_user_memory_profile(self.settings, self.user_a)
        self.assertEqual(initial["revision"], 1)
        self.assertEqual(initial["profile_data"], {})
        self.assertEqual(initial["locked_keys"], [])
        self.assertEqual(initial["rejected_items"], {})
        self.assertIsNone(initial["last_extracted_at"])
        self.assertEqual(initial["pending_source_count"], 0)
        self.assertIsNone(initial["pending_review_run"])

        updated = profile_service.update_user_memory_profile(
            self.settings,
            self.user_a,
            expected_revision=1,
            profile_data={
                "general": "  专注本地 RAG 架构  ",
                "hardware": ["RTX 4060", "rtx 4060"],
                "software": ["PostgreSQL"],
                "skill": ["Python"],
                "preference": "我锁定的工程偏好",
                "unknown_dim": "ignored",
            },
            locked_keys=["preference", "preference"],
            rejected_items={"hardware": ["临时测试机", "临时测试机", "  "]},
        )
        self.assertEqual(updated["revision"], 2)
        self.assertEqual(updated["profile_data"]["general"], "专注本地 RAG 架构")
        self.assertEqual(updated["profile_data"]["hardware"], ["RTX 4060"])
        self.assertNotIn("unknown_dim", updated["profile_data"])
        self.assertEqual(updated["locked_keys"], ["preference"])
        self.assertEqual(updated["rejected_items"], {"hardware": ["临时测试机"]})

        # 过期 expected_revision 抛出乐观锁冲突
        with self.assertRaises(profile_service.ProfileRevisionConflictError):
            profile_service.update_user_memory_profile(
                self.settings,
                self.user_a,
                expected_revision=1,
                profile_data={"general": "过期覆盖"},
            )
        after_conflict = profile_service.get_user_memory_profile(self.settings, self.user_a)
        self.assertEqual(after_conflict["revision"], 2)
        self.assertEqual(after_conflict["profile_data"]["general"], "专注本地 RAG 架构")

        # 非法 locked_keys / rejected_items 校验
        with self.assertRaises(ValueError):
            profile_service.update_user_memory_profile(
                self.settings,
                self.user_a,
                expected_revision=2,
                profile_data=after_conflict["profile_data"],
                locked_keys=["nonexistent_key"],
            )
        with self.assertRaises(ValueError):
            profile_service.update_user_memory_profile(
                self.settings,
                self.user_a,
                expected_revision=2,
                profile_data=after_conflict["profile_data"],
                rejected_items={"general": ["text维度不能有黑名单"]},
            )

    def test_extraction_filters_source_type_provider_folder_tags_and_noop_skips_llm(self):
        profile_service.save_profile_config(self.settings, self.user_a, {"enabled": True})
        folder_a = self.store.add_folder(self.user_a)
        folder_b = self.store.add_folder(self.user_a)

        doc_dsh = self._ingest_doc(
            source_type="conversation",
            source_key="dsh:session-1",
            title="DSH 会话",
            content="## Turn 1\n使用 RTX 4090 和 PostgreSQL 18。",
            folder_id=folder_a,
            tags=["work", "gpu"],
            metadata={"provider": "dsh"},
        )
        self._ingest_doc(
            source_type="conversation",
            source_key="other:session-2",
            title="其他来源会话",
            content="## Turn 1\n这是 other provider 会话。",
            folder_id=folder_a,
            tags=["work"],
            metadata={"provider": "other"},
        )
        self._ingest_doc(
            source_type="file",
            source_key="upload:manual-1",
            title="普通上传文档",
            content="普通资料文件，不应在默认 conversation 模式下提取。",
            folder_id=folder_a,
            tags=["work"],
            metadata={"provider": "dsh"},
        )
        self._ingest_doc(
            source_type="conversation",
            source_key="dsh:deleted-1",
            title="已删除会话",
            content="已删除，不应扫描。",
            folder_id=folder_a,
            tags=["work"],
            metadata={"provider": "dsh"},
            deleted=True,
        )
        self._ingest_doc(
            source_type="conversation",
            source_key="dsh:wrong-folder",
            title="其他目录会话",
            content="目录不匹配。",
            folder_id=folder_b,
            tags=["work"],
            metadata={"provider": "dsh"},
        )

        # 限定 provider_filters=['dsh'], folder_ids=[folder_a], tag_filters=['work']
        profile_service.save_profile_config(
            self.settings,
            self.user_a,
            {
                "source_types": ["conversation"],
                "provider_filters": ["dsh"],
                "folder_ids": [folder_a],
                "tag_filters": ["work"],
            },
        )
        mem = profile_service.get_user_memory_profile(self.settings, self.user_a)
        self.assertEqual(mem["pending_source_count"], 1)

        # 过滤到不存在的 tag -> noop 且绝不调用 create_chat_model / chat_model
        profile_service.save_profile_config(
            self.settings,
            self.user_a,
            {"tag_filters": ["nonexistent_tag"]},
        )
        with patch.object(
            profile_service,
            "create_chat_model",
            side_effect=AssertionError("noop 时不得创建或调用模型"),
        ):
            noop_res = profile_service.run_profile_extraction(self.settings, self.user_a)
        self.assertEqual(noop_res, {"status": "noop", "scanned_count": 0, "remaining_count": 0, "run": None})
        self.assertEqual(self.store.runs, {})

        # 恢复过滤条件，验证只扫描 doc_dsh
        profile_service.save_profile_config(
            self.settings,
            self.user_a,
            {"tag_filters": ["work"]},
        )
        fake_model = FakeChatModel(
            self.store,
            lambda _idx, msgs: {
                "general": "开发 RAG",
                "hardware": ["RTX 4090"],
                "software": ["PostgreSQL 18"],
                "skill": ["Python"],
                "preference": "简洁",
            },
        )
        res = profile_service.run_profile_extraction(self.settings, self.user_a, chat_model=fake_model)
        self.assertEqual(res["status"], "pending_review")
        self.assertEqual(res["scanned_count"], 1)
        self.assertEqual(res["remaining_count"], 0)
        self.assertEqual(res["run"]["source_version_ids"], [doc_dsh.version_id])
        self.assertEqual(len(fake_model.calls), 1)
        self.assertIn("DSH 会话", fake_model.calls[0][1].content)
        self.assertNotIn("普通上传文档", fake_model.calls[0][1].content)
        self.assertNotIn("其他来源会话", fake_model.calls[0][1].content)

    def test_happy_path_guards_discard_apply_dedup_and_force_reextract(self):
        profile_service.save_profile_config(self.settings, self.user_a, {"enabled": True})
        # 预置正式画像：锁定 preference，拉黑硬件 临时测试机
        profile_service.update_user_memory_profile(
            self.settings,
            self.user_a,
            expected_revision=1,
            profile_data={
                "general": "旧概览",
                "hardware": ["MacBook Pro"],
                "software": ["Docker"],
                "skill": ["Python"],
                "preference": "我手工锁定并禁止覆盖的偏好",
            },
            locked_keys=["preference"],
            rejected_items={"hardware": ["临时测试机"]},
        )
        doc = self._ingest_doc(
            source_type="conversation",
            source_key="dsh:session-guard",
            title="硬件与环境讨论",
            content="## Turn 1\n我在用 RTX 4060 和临时测试机，也喜欢用 TypeScript。",
            metadata={"provider": "dsh"},
        )

        # 已有非空正式画像 -> 会走 BATCH_EXTRACT + PROFILE_MERGE（共 2 次 invoke）
        def handler(call_idx, _msgs):
            if call_idx == 1:
                return {
                    "general": "关注硬件与前端工程",
                    "hardware": ["RTX 4060", "临时测试机"],
                    "software": ["PostgreSQL"],
                    "skill": ["TypeScript"],
                    "preference": "LLM 试图篡改锁定偏好",
                }
            return {
                "general": "聚焦 RAG 与全栈开发",
                "hardware": ["MacBook Pro", "RTX 4060", "临时测试机"],
                "software": ["Docker", "PostgreSQL"],
                "skill": ["Python", "TypeScript"],
                "preference": "LLM 试图篡改锁定偏好",
                "injected_unknown": "drop-me",
            }

        fake_model = FakeChatModel(self.store, handler)
        res = profile_service.run_profile_extraction(self.settings, self.user_a, chat_model=fake_model)
        self.assertEqual(len(fake_model.calls), 2)
        self.assertEqual(res["status"], "pending_review")
        run1 = res["run"]
        self.assertEqual(run1["status"], "pending_review")
        self.assertIsNotNone(run1["finished_at"])
        self.assertIsNone(run1["reviewed_at"])
        self.assertEqual(run1["model_config"]["batches"], 1)
        self.assertTrue(run1["model_config"]["merge_called"])
        self.assertGreater(run1["model_config"]["total_tokens"], 0)

        # 验证代码层硬护栏：locked_keys 原样保留、rejected_items 被剔除、未知键被丢弃
        self.assertEqual(run1["proposed_profile"]["preference"], "我手工锁定并禁止覆盖的偏好")
        self.assertEqual(run1["proposed_profile"]["hardware"], ["MacBook Pro", "RTX 4060"])
        self.assertNotIn("injected_unknown", run1["proposed_profile"])

        # pending_review 阶段绝不写 profile_extracted_versions，也不改 user_memory_profiles
        self.assertEqual(self.store.extracted_versions, {})
        mem_before = profile_service.get_user_memory_profile(self.settings, self.user_a)
        self.assertEqual(mem_before["revision"], 2)
        self.assertEqual(mem_before["profile_data"]["general"], "旧概览")
        self.assertIsNotNone(mem_before["pending_review_run"])
        self.assertEqual(mem_before["pending_review_run"]["id"], run1["id"])

        # 放弃草稿（discard）：不写 extracted_versions，再次提取仍可扫描同一会话
        discarded = profile_service.discard_profile_extraction(self.settings, self.user_a, run1["id"])
        self.assertEqual(discarded["status"], "discarded")
        self.assertEqual(discarded["run"]["status"], "discarded")
        self.assertIsNotNone(discarded["run"]["reviewed_at"])
        self.assertEqual(self.store.extracted_versions, {})

        with self.assertRaises(profile_service.ProfileRunStateError):
            profile_service.discard_profile_extraction(self.settings, self.user_a, run1["id"])
        with self.assertRaises(profile_service.ProfileRunStateError):
            profile_service.apply_profile_extraction(
                self.settings, self.user_a, run1["id"], expected_revision=2
            )

        # 再次提取同一文档仍可生成新 run2
        fake_model2 = FakeChatModel(self.store, handler)
        res2 = profile_service.run_profile_extraction(self.settings, self.user_a, chat_model=fake_model2)
        run2 = res2["run"]
        self.assertNotEqual(run2["id"], run1["id"])

        # apply 校验 expected_revision
        with self.assertRaises(profile_service.ProfileRevisionConflictError):
            profile_service.apply_profile_extraction(
                self.settings, self.user_a, run2["id"], expected_revision=999
            )
        self.assertEqual(self.store.extracted_versions, {})

        # 正常 apply（附带微调并追加黑名单 "MacBook Pro" 验证护栏在 apply 阶段也生效）
        applied = profile_service.apply_profile_extraction(
            self.settings,
            self.user_a,
            run2["id"],
            expected_revision=2,
            profile_data={
                **run2["proposed_profile"],
                "preference": "即使审校时误改也不能突破 locked_keys",
            },
            rejected_items={"hardware": ["临时测试机", "MacBook Pro"]},
        )
        self.assertEqual(applied["status"], "applied")
        self.assertEqual(applied["run"]["status"], "applied")
        self.assertIsNotNone(applied["run"]["reviewed_at"])
        self.assertEqual(applied["profile"]["revision"], 3)
        self.assertIsNotNone(applied["profile"]["last_extracted_at"])
        self.assertEqual(applied["profile"]["profile_data"]["preference"], "我手工锁定并禁止覆盖的偏好")
        self.assertEqual(applied["profile"]["profile_data"]["hardware"], ["RTX 4060"])
        self.assertEqual(applied["profile"]["pending_source_count"], 0)
        self.assertIsNone(applied["profile"]["pending_review_run"])
        self.assertEqual(len(self.store.extracted_versions), 1)

        # apply 后再次增量提取 -> noop（不调用 LLM）
        noop_after = profile_service.run_profile_extraction(
            self.settings,
            self.user_a,
            chat_model=FakeChatModel(self.store, lambda *_: AssertionError("不应调用模型")),
        )
        self.assertEqual(noop_after["status"], "noop")

        # force_reextract=True 可重提同一版本并幂等 apply（ON CONFLICT DO NOTHING）
        fake_model3 = FakeChatModel(self.store, handler)
        forced = profile_service.run_profile_extraction(
            self.settings, self.user_a, force_reextract=True, chat_model=fake_model3
        )
        self.assertEqual(forced["status"], "pending_review")
        applied2 = profile_service.apply_profile_extraction(
            self.settings, self.user_a, forced["run"]["id"], expected_revision=3
        )
        self.assertEqual(applied2["profile"]["revision"], 4)
        self.assertEqual(len(self.store.extracted_versions), 1)

        # list & get & 跨租户隔离
        runs_list = profile_service.list_profile_extractions(self.settings, self.user_a, limit=2, offset=0)
        self.assertEqual(len(runs_list), 2)
        self.assertEqual(runs_list[0]["id"], forced["run"]["id"])
        fetched = profile_service.get_profile_extraction(self.settings, self.user_a, run1["id"])
        self.assertEqual(fetched["id"], run1["id"])
        with self.assertRaises(profile_service.ProfileRunNotFoundError):
            profile_service.get_profile_extraction(self.settings, self.user_b, run1["id"])
        with self.assertRaises(profile_service.ProfileRunNotFoundError):
            profile_service.get_profile_extraction(self.settings, self.user_a, uuid4())

    def test_limit_remaining_count_and_multibatch_packing(self):
        profile_service.save_profile_config(self.settings, self.user_a, {"enabled": True})
        for i in range(3):
            self._ingest_doc(
                source_type="conversation",
                source_key=f"dsh:batch-{i}",
                title=f"会话 {i}",
                content=f"## Turn 1\n使用工具 Tool{i}。",
                metadata={"provider": "dsh"},
            )
        fake_model = FakeChatModel(
            self.store,
            lambda _idx, _msgs: {
                "general": "多会话提取",
                "hardware": [],
                "software": ["Tool0", "Tool1"],
                "skill": [],
                "preference": "",
            },
        )
        res = profile_service.run_profile_extraction(self.settings, self.user_a, limit=2, chat_model=fake_model)
        self.assertEqual(res["status"], "pending_review")
        self.assertEqual(res["scanned_count"], 2)
        self.assertEqual(res["remaining_count"], 1)

    def test_llm_error_and_unreadable_docs_mark_run_failed_without_polluting_profile(self):
        profile_service.save_profile_config(self.settings, self.user_a, {"enabled": True})
        profile_service.update_user_memory_profile(
            self.settings,
            self.user_a,
            expected_revision=1,
            profile_data={"general": "干净初始画像", "hardware": ["RTX 4060"]},
        )
        doc = self._ingest_doc(
            source_type="conversation",
            source_key="dsh:err-1",
            title="异常测试会话",
            content="## Turn 1\n测试模型异常。",
            metadata={"provider": "dsh"},
        )

        failing_model = FakeChatModel(
            self.store,
            lambda _idx, _msgs: RuntimeError("upstream failed: Bearer sk-secret-99999"),
        )
        with self.assertRaises(RuntimeError):
            profile_service.run_profile_extraction(self.settings, self.user_a, chat_model=failing_model)

        runs = profile_service.list_profile_extractions(self.settings, self.user_a)
        self.assertEqual(len(runs), 1)
        failed_run = runs[0]
        self.assertEqual(failed_run["status"], "failed")
        self.assertEqual(failed_run["error_code"], "RuntimeError")
        self.assertIsNotNone(failed_run["error_summary"])
        self.assertNotIn("sk-secret-99999", failed_run["error_summary"])
        self.assertIsNotNone(failed_run["finished_at"])
        self.assertIsNone(failed_run["reviewed_at"])

        # 正式画像与已提取版本均未受污染
        mem = profile_service.get_user_memory_profile(self.settings, self.user_a)
        self.assertEqual(mem["revision"], 2)
        self.assertEqual(mem["profile_data"]["general"], "干净初始画像")
        self.assertEqual(mem["pending_source_count"], 1)
        self.assertEqual(self.store.extracted_versions, {})

        # 磁盘源文件缺失时全部不可读 -> 同样标记 failed 且不污染正式画像（仍抛出 ValueError 以返回 400）
        ver = self.store.versions[doc.version_id]
        (self.settings.raw_storage_dir / ver["storage_key"]).unlink()
        with self.assertRaises(ValueError) as unreadable_ctx:
            profile_service.run_profile_extraction(self.settings, self.user_a, chat_model=failing_model)
        self.assertNotIsInstance(unreadable_ctx.exception, profile_service.ProfileExtractionExecutionError)
        runs2 = profile_service.list_profile_extractions(self.settings, self.user_a)
        self.assertEqual(runs2[0]["status"], "failed")
        self.assertEqual(runs2[0]["error_code"], "ValueError")

    def test_malformed_llm_json_and_type_error_raise_execution_error(self):
        profile_service.save_profile_config(self.settings, self.user_a, {"enabled": True})
        self._ingest_doc(
            source_type="conversation",
            source_key="dsh:bad-json-1",
            title="格式异常会话",
            content="## Turn 1\n测试模型返回非 JSON 与非文本。",
            metadata={"provider": "dsh"},
        )

        malformed_model = FakeChatModel(
            self.store,
            lambda _idx, _msgs: "这不是合法 JSON 输出 Bearer sk-leak-json",
        )
        with self.assertRaises(profile_service.ProfileExtractionExecutionError) as json_ctx:
            profile_service.run_profile_extraction(self.settings, self.user_a, chat_model=malformed_model)
        self.assertNotIsInstance(json_ctx.exception, ValueError)
        self.assertNotIn("sk-leak-json", str(json_ctx.exception))

        runs = profile_service.list_profile_extractions(self.settings, self.user_a)
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["status"], "failed")
        self.assertEqual(runs[0]["error_code"], "ValueError")
        self.assertNotIn("sk-leak-json", runs[0]["error_summary"])

        class NonTextModel:
            model_name = "non-text-model"

            def invoke(self, _messages):
                return SimpleNamespace(content=12345)

        with self.assertRaises(profile_service.ProfileExtractionExecutionError) as type_ctx:
            profile_service.run_profile_extraction(self.settings, self.user_a, chat_model=NonTextModel())
        self.assertNotIsInstance(type_ctx.exception, TypeError)

        runs_after = profile_service.list_profile_extractions(self.settings, self.user_a)
        self.assertEqual(len(runs_after), 2)
        self.assertEqual(runs_after[0]["status"], "failed")
        self.assertEqual(runs_after[0]["error_code"], "TypeError")
        self.assertEqual(str(type_ctx.exception), runs_after[0]["error_summary"])

    def test_concurrent_running_extraction_raises_in_progress_and_isolates_tenants(self):
        profile_service.save_profile_config(self.settings, self.user_a, {"enabled": True})
        self._ingest_doc(
            source_type="conversation",
            source_key="dsh:conc-1",
            title="并发会话",
            content="## Turn 1\n测试并发。",
            metadata={"provider": "dsh"},
        )
        self._ingest_doc(
            user_id=self.user_b,
            source_type="conversation",
            source_key="dsh:conc-b",
            title="租户 B 会话",
            content="## Turn 1\n租户 B 使用 Rust。",
            metadata={"provider": "dsh"},
        )

        profile_service.save_profile_config(self.settings, self.user_b, {"enabled": True})
        # 模拟模型调用期间同一用户并发发起第二次提取
        def reentrant_handler(_idx, _msgs):
            # 同一用户应触发 ProfileExtractionInProgressError
            with self.assertRaises(profile_service.ProfileExtractionInProgressError):
                profile_service.run_profile_extraction(
                    self.settings,
                    self.user_a,
                    chat_model=FakeChatModel(self.store, lambda *_: {}),
                )
            # 不同用户（user_b）不受 user_a 的 running 锁影响
            res_b = profile_service.run_profile_extraction(
                self.settings,
                self.user_b,
                chat_model=FakeChatModel(
                    self.store,
                    lambda *_: {
                        "general": "租户 B",
                        "hardware": [],
                        "software": [],
                        "skill": ["Rust"],
                        "preference": "",
                    },
                ),
            )
            self.assertEqual(res_b["status"], "pending_review")
            return {
                "general": "租户 A",
                "hardware": [],
                "software": [],
                "skill": ["Python"],
                "preference": "",
            }

        res_a = profile_service.run_profile_extraction(
            self.settings,
            self.user_a,
            chat_model=FakeChatModel(self.store, reentrant_handler),
        )
        self.assertEqual(res_a["status"], "pending_review")

    def test_get_published_user_profile_returns_minimal_mcp_payload(self):
        profile_service.save_profile_config(self.settings, self.user_a, {"enabled": True})
        # 尚未创建任何记录时返回空字典与 None，且仅含 2 个字段
        empty_pub = profile_service.get_published_user_profile(self.settings, self.user_a)
        self.assertEqual(empty_pub, {"profile_data": {}, "updated_at": None})
        self.assertEqual(set(empty_pub.keys()), {"profile_data", "updated_at"})

        # 保存正式画像（含 locked_keys / rejected_items）并存在 pending_review 草稿
        profile_service.update_user_memory_profile(
            self.settings,
            self.user_a,
            expected_revision=1,
            profile_data={
                "general": "正式生效画像",
                "hardware": ["RTX 4060"],
                "software": ["PostgreSQL"],
                "skill": ["Python"],
                "preference": "简洁直接",
            },
            locked_keys=["preference"],
            rejected_items={"hardware": ["旧笔记本"]},
        )
        self._ingest_doc(
            source_type="conversation",
            source_key="dsh:mcp-pending",
            title="未审校草稿会话",
            content="## Turn 1\n新增未审校内容：H100 集群。",
            metadata={"provider": "dsh"},
        )
        profile_service.run_profile_extraction(
            self.settings,
            self.user_a,
            chat_model=FakeChatModel(
                self.store,
                lambda *_: {
                    "general": "待审校新概览",
                    "hardware": ["RTX 4060", "H100 集群"],
                    "software": ["PostgreSQL"],
                    "skill": ["Python"],
                    "preference": "简洁直接",
                },
            ),
        )

        pub = profile_service.get_published_user_profile(self.settings, self.user_a)
        self.assertEqual(set(pub.keys()), {"profile_data", "updated_at"})
        self.assertEqual(pub["profile_data"]["general"], "正式生效画像")
        self.assertEqual(pub["profile_data"]["hardware"], ["RTX 4060"])
        self.assertNotIn("H100 集群", pub["profile_data"]["hardware"])
        self.assertIsNotNone(pub["updated_at"])
        for forbidden in ("locked_keys", "rejected_items", "revision", "pending_review_run", "pending_source_count", "dimensions"):
            self.assertNotIn(forbidden, pub)

    def test_multibatch_extraction_invokes_merge_prompt_even_with_empty_profile(self):
        profile_service.save_profile_config(self.settings, self.user_a, {"enabled": True})
        profile_service.save_profile_config(
            self.settings,
            self.user_a,
            {"max_input_tokens": 4000},
        )
        turns = [
            f"## Turn {idx}\n### User\n" + (f"第 {idx} 轮讨论 PostgreSQL 性能与 Ubuntu 环境。" * 40)
            for idx in range(1, 10)
        ]
        self._ingest_doc(
            source_type="conversation",
            source_key="dsh:huge-1",
            title="超长多轮会话",
            content="# 超长会话\n\n" + "\n\n".join(turns),
            metadata={"provider": "dsh"},
        )

        def handler(call_idx, msgs):
            system_text = msgs[0].content
            if "增量合并助手" in system_text:
                return {
                    "general": "合并后的长会话概览",
                    "hardware": [],
                    "software": ["PostgreSQL", "Ubuntu"],
                    "skill": ["Python"],
                    "preference": "",
                }
            return {
                "general": f"批次 {call_idx} 摘要",
                "hardware": [],
                "software": ["PostgreSQL"] if call_idx == 1 else ["Ubuntu"],
                "skill": ["Python"],
                "preference": "",
            }

        fake_model = FakeChatModel(self.store, handler)
        res = profile_service.run_profile_extraction(self.settings, self.user_a, chat_model=fake_model)
        self.assertEqual(res["status"], "pending_review")
        run = res["run"]
        batches = run["model_config"]["batches"]
        self.assertGreaterEqual(batches, 2)
        self.assertTrue(run["model_config"]["merge_called"])
        self.assertEqual(len(fake_model.calls), batches + 1)
        self.assertEqual(run["extracted_delta"]["software"], ["PostgreSQL", "Ubuntu"])
        self.assertEqual(run["proposed_profile"]["general"], "合并后的长会话概览")

    def test_partial_read_failure_excludes_unreadable_docs_and_document_ids_filter(self):
        profile_service.save_profile_config(self.settings, self.user_a, {"enabled": True})
        doc_good = self._ingest_doc(
            source_type="conversation",
            source_key="dsh:partial-good",
            title="可读会话",
            content="## Turn 1\n使用 Neovim 和 Rust。",
            metadata={"provider": "dsh"},
        )
        doc_missing = self._ingest_doc(
            source_type="conversation",
            source_key="dsh:partial-missing",
            title="缺失磁盘文件会话",
            content="## Turn 1\n即将丢失磁盘文件。",
            metadata={"provider": "dsh"},
        )
        doc_other = self._ingest_doc(
            source_type="conversation",
            source_key="dsh:partial-other",
            title="未被选中会话",
            content="## Turn 1\n不会被 document_ids 选中。",
            metadata={"provider": "dsh"},
        )
        # 删除 doc_missing 的磁盘快照
        missing_ver = self.store.versions[doc_missing.version_id]
        (self.settings.raw_storage_dir / missing_ver["storage_key"]).unlink()

        # 非法 document_ids 提前报错，不创建运行记录
        with self.assertRaises(ValueError):
            profile_service.run_profile_extraction(
                self.settings,
                self.user_a,
                document_ids=["bad-uuid"],  # type: ignore[list-item]
            )
        self.assertEqual(self.store.runs, {})

        # 限定 document_ids=[doc_good, doc_missing]，跳过 doc_missing，仅提取 doc_good
        fake_model = FakeChatModel(
            self.store,
            lambda *_: {
                "general": "开发系统工具",
                "hardware": [],
                "software": ["Neovim"],
                "skill": ["Rust"],
                "preference": "",
            },
        )
        res = profile_service.run_profile_extraction(
            self.settings,
            self.user_a,
            document_ids=[doc_good.document_id, doc_missing.document_id],
            chat_model=fake_model,
        )
        self.assertEqual(res["scanned_count"], 1)
        self.assertEqual(res["run"]["source_version_ids"], [doc_good.version_id])

        profile_service.apply_profile_extraction(
            self.settings,
            self.user_a,
            res["run"]["id"],
            expected_revision=1,
        )
        # doc_good 已提取，doc_missing 未被误记为已提取，doc_other 仍未提取
        self.assertIn((self.user_a, doc_good.version_id, res["run"]["config_hash"]), self.store.extracted_versions)
        self.assertNotIn((self.user_a, doc_missing.version_id, res["run"]["config_hash"]), self.store.extracted_versions)
        self.assertNotIn((self.user_a, doc_other.version_id, res["run"]["config_hash"]), self.store.extracted_versions)

    def test_create_chat_model_fallback_and_failure_marks_run_failed(self):
        profile_service.save_profile_config(self.settings, self.user_a, {"enabled": True})
        self._ingest_doc(
            source_type="conversation",
            source_key="dsh:factory-1",
            title="工厂测试",
            content="## Turn 1\n测试默认模型工厂。",
            metadata={"provider": "dsh"},
        )
        fake_model = FakeChatModel(
            self.store,
            lambda *_: {
                "general": "工厂创建成功",
                "hardware": [],
                "software": [],
                "skill": [],
                "preference": "",
            },
        )
        with patch.object(profile_service, "create_chat_model", return_value=fake_model) as mock_factory:
            res = profile_service.run_profile_extraction(self.settings, self.user_a)
        mock_factory.assert_called_once_with(self.settings)
        self.assertEqual(res["status"], "pending_review")

        profile_service.discard_profile_extraction(self.settings, self.user_a, res["run"]["id"])
        # 工厂本身抛错时也应把 run 记为 failed
        with patch.object(
            profile_service,
            "create_chat_model",
            side_effect=RuntimeError("bad base_url https://secret-key@host"),
        ):
            with self.assertRaises(RuntimeError):
                profile_service.run_profile_extraction(self.settings, self.user_a)
        runs = profile_service.list_profile_extractions(self.settings, self.user_a)
        self.assertEqual(runs[0]["status"], "failed")
        self.assertNotIn("secret-key", runs[0]["error_summary"])

    def test_langchain_structured_output_and_validation_retry_loop(self):
        profile_service.save_profile_config(self.settings, self.user_a, {"enabled": True})
        self._ingest_doc(
            source_type="conversation",
            source_key="dsh:schema-retry-1",
            title="结构化输出校验闭环测试",
            content="## Turn 1\n我日常使用 RTX 4090 和 PostgreSQL 18 开发 Python 后端。",
            metadata={"provider": "dsh"},
        )

        bound_calls: list[dict] = []
        invocations: list[list] = []

        class StructuredChatModel:
            model_name = "deepseek-chat"

            def with_structured_output(self, schema_cls, *, method=None, include_raw=False):
                bound_calls.append({"schema": schema_cls, "method": method, "include_raw": include_raw})

                class _Runner:
                    def invoke(self, messages):
                        invocations.append(list(messages))
                        if len(invocations) == 1:
                            # 第 1 次：模拟 hardware 给成错误类型导致 LangChain parsing_error
                            bad_json = json.dumps(
                                {
                                    "general": "后端开发",
                                    "hardware": "RTX 4090",
                                    "software": ["PostgreSQL 18"],
                                    "skill": ["Python"],
                                    "preference": "简洁",
                                },
                                ensure_ascii=False,
                            )
                            return {
                                "raw": SimpleNamespace(content=bad_json),
                                "parsed": None,
                                "parsing_error": ValueError("hardware must be a list of strings"),
                            }
                        # 第 2 次：收到纠错提示后返回通过 Pydantic Schema 的实例
                        valid_obj = schema_cls.model_validate(
                            {
                                "general": "后端开发",
                                "hardware": ["RTX 4090"],
                                "software": ["PostgreSQL 18"],
                                "skill": ["Python"],
                                "preference": "简洁",
                            }
                        )
                        return {
                            "raw": SimpleNamespace(content=valid_obj.model_dump_json()),
                            "parsed": valid_obj,
                            "parsing_error": None,
                        }

                return _Runner()

        res = profile_service.run_profile_extraction(
            self.settings,
            self.user_a,
            chat_model=StructuredChatModel(),
        )
        self.assertEqual(res["status"], "pending_review")
        self.assertEqual(len(bound_calls), 1)
        self.assertEqual(bound_calls[0]["method"], "json_mode")
        self.assertTrue(bound_calls[0]["include_raw"])
        # 第 2 次调用应包含纠错反馈消息
        self.assertEqual(len(invocations), 2)
        self.assertGreater(len(invocations[1]), len(invocations[0]))
        self.assertIn("hardware", invocations[1][-1].content)

        run = res["run"]
        self.assertTrue(run["model_config"]["schema_constrained"])
        self.assertEqual(run["model_config"]["schema_method"], "json_mode")
        self.assertEqual(run["model_config"]["validation_retries"], 1)
        self.assertEqual(run["proposed_profile"]["hardware"], ["RTX 4090"])


if __name__ == "__main__":
    unittest.main()
