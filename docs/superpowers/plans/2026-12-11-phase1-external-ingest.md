# 阶段一：模块 A（外部源同步接入层与 `source_type` 区分）实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 为 PersonalRAG v2 留出面向外部采集插件（包括未来 DSH 插件）的 Bearer 鉴权通用外部源同步 HTTP 接口，并在现有 Web API 与 Vue 资料库/详情/账号页透出 `source_type` 区分能力，且零数据库 Schema 变更。

**Architecture:** 复用 `rag.documents` 既有的 `source_type`（`'conversation' | 'file' | 'web'`）、`UNIQUE(user_id, source_type, source_key)` 与 `metadata`，在 `documents.py` 新增幂等 Upsert 与批量状态查询服务；在 `web_app.py` 增加独立于浏览器 Cookie/Origin 的 Bearer Token 鉴权路径 `/api/ingest/*`（复用个人 `prk_...` 令牌与 `mcp_write_enabled` 权限）；前端新增 `sourceType.js` 并在资料库、详情页和账号页暴露来源筛选、角标、元数据摘要及同步接入地址。

**Tech Stack:** Python 3.11+、Starlette、psycopg 3、PostgreSQL 18（RLS）、unittest、Vue 3、Naive UI、Node `node --test`、Vite 8。

## Global Constraints

- 严格遵守 [设计文档](../specs/2026-12-11-external-ingest-and-user-profile-design.md) 第 3、5.1、6、7 节约定；阶段一**不修改数据库 Schema**，不引入任何新第三方依赖。
- 保留工作区已有未提交改动：每次提交仅 `git add` 本任务明确涉及的文件，绝不使用 `git add -A` 或 `git add .`。
- `/api/ingest/*` 全部鉴权走 `Authorization: Bearer <token>`，强制返回 `Cache-Control: private, no-store`，无效/缺失/停用返回 `401`（带 `WWW-Authenticate: Bearer`），缺少写入权限返回 `403`。
- 外部内容仅允许 UTF-8 文本（`text/markdown` 或 `text/plain`），禁止 `\x00`，编码后最大 `10 MiB`；`metadata` 必须为 JSON 对象且序列化后 `<= 32 KiB`。
- 目标外部文档已在回收站（`deleted_at IS NOT NULL`）时，Upsert 必须返回 `409 Conflict`（含 `code: "document_deleted"` 及 `document_id`），不得静默复活。
- 所有写盘失败路径必须清理本次新建快照文件，保持不可变版本语义；更新版本时不改动 `active_run_id`。
- Windows PowerShell 下命令使用 `.\.venv\Scripts\python.exe`、`npm.cmd`，前端构建使用 `--configLoader native`。

---

## File Structure

- Modify: `documents.py` — 新增 `ALLOWED_SOURCE_TYPES`、`SourceDocumentDeletedError`、`SourceUpsertResult`、`upsert_source_document()`、`get_source_documents_status()`；扩展 `list_documents(..., source_type=None)` 与 `get_document()` 返回 `source_key` / `metadata`。
- Modify: `web_app.py` — 新增 `_ingest_public_url()`、`require_bearer_user()` 及 `/api/ingest/documents`（`PUT`）、`/api/ingest/documents/status`（`POST`）、`/api/ingest/versions/{version_id}/process`（`POST`）；扩展 `GET /api/documents`、`GET /api/documents/{document_id}` 与 `GET /api/auth/account`。
- Create: `frontend/src/data/sourceType.js` — 来源类型中文标签、筛选选项与外部元数据摘要格式化工具函数。
- Modify: `frontend/src/views/LibraryView.vue`、`frontend/src/components/LibraryTable.vue`、`frontend/src/views/DocumentView.vue`、`frontend/src/views/AccountView.vue` — 来源筛选、来源角标、外部元数据展示与同步接入说明。
- Create: `tests/test_ingest_service.py`、`tests/test_ingest_api.py`、`frontend/tests/source-type.test.mjs`。

---

### Task 1: `documents.py` 外部源服务层与 `source_type` 筛选

**Files:**
- Modify: `documents.py:1-50`、`documents.py:258-357`、`documents.py:666-696`、`documents.py:800-806`
- Test: `tests/test_ingest_service.py`

**Interfaces:**
- Consumes: `db.user_transaction`, `db.lock_folder_tree`, `documents.compute_file_hash`, `documents.storage_path`, `documents.save_snapshot`, `documents.FolderNotFoundError`
- Produces:
  - `ALLOWED_SOURCE_TYPES = frozenset({"conversation", "file", "web"})`
  - `class SourceDocumentDeletedError(ValueError)` — 属性 `document_id: UUID`
  - `@dataclass(frozen=True) class SourceUpsertResult(document_id: UUID, version_id: UUID, version_no: int, raw_sha256: str, storage_key: str, source_type: str, source_key: str, created_document: bool, created_version: bool, is_published: bool)`
  - `upsert_source_document(settings: Settings, user_id: UUID, *, source_type: str, source_key: str, title: str, content: str, media_type: str = "text/markdown", folder_id: UUID | None = None, tags: list[str] | None = None, metadata: dict | None = None, source_modified_at: datetime | None = None) -> SourceUpsertResult`
  - `get_source_documents_status(settings: Settings, user_id: UUID, *, source_type: str, source_keys: list[str]) -> list[dict]`
  - `list_documents(..., source_type: str | None = None) -> list[dict]`（每项含 `source_type`、`metadata`）
  - `get_document(...) -> dict`（含 `source_type`、`source_key`、`metadata`）

- [ ] **Step 1: 编写失败单元测试 `tests/test_ingest_service.py`**

```python
import json
import tempfile
import unittest
from contextlib import contextmanager
from datetime import datetime, timezone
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
        self.fail_on_version_insert = False

    def add_folder(self, folder_id: UUID, *, deleted: bool = False):
        self.folders[folder_id] = {
            "id": folder_id,
            "user_id": self.user_id,
            "deleted_at": datetime.now(timezone.utc) if deleted else None,
        }

    @contextmanager
    def transaction(self, _settings, user_id):
        assert UUID(str(user_id)) == self.user_id
        yield FakeIngestConnection(self)


class FakeIngestConnection:
    def __init__(self, store: FakeIngestStore):
        self.store = store

    def cursor(self, row_factory=None):
        return FakeIngestCursor(self)

    def execute(self, sql, params=None):
        cur = FakeIngestCursor(self)
        cur.execute(sql, params)
        return cur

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

        if compact.startswith("SELECT id, latest_version_id, active_run_id, deleted_at FROM rag.documents"):
            user_id, source_type, source_key = params
            for doc in self.store.documents.values():
                if (
                    doc["user_id"] == user_id
                    and doc["source_type"] == source_type
                    and doc["source_key"] == source_key
                ):
                    return [
                        {
                            "id": doc["id"],
                            "latest_version_id": doc["latest_version_id"],
                            "active_run_id": doc["active_run_id"],
                            "deleted_at": doc["deleted_at"],
                        }
                    ]
            return []

        if compact.startswith("INSERT INTO rag.documents") and "ON CONFLICT" in compact:
            doc_id, folder_id, user_id, title, source_type, source_key, tags, metadata = params
            meta_dict = metadata.obj if hasattr(metadata, "obj") else metadata
            if self.store.conflict_once:
                self.store.conflict_once = False
                # 模拟并发事务已抢先插入同一 source_key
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
                    "deleted_at": None,
                    "created_at": datetime.now(timezone.utc),
                    "updated_at": datetime.now(timezone.utc),
                }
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
            doc_id = params[-2]
            doc = self.store.documents[doc_id]
            if "latest_version_id = %s" in compact:
                doc["latest_version_id"] = params[0]
            if "title = %s" in compact:
                # 定位 title 参数
                set_part = compact.split("SET ", 1)[1].split(" WHERE ", 1)[0]
                cols = [item.split("=")[0].strip() for item in set_part.split(",")]
                for col, val in zip(cols, params[:-2]):
                    doc[col] = val.obj if hasattr(val, "obj") else val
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
                        "is_published": doc["active_run_id"] is not None,
                    })
            return rows

        if "FROM rag.documents AS d WHERE" in compact:
            rows = []
            for doc in self.store.documents.values():
                if doc["user_id"] != params["user_id"] or doc["deleted_at"] is not None:
                    continue
                if "source_type" in params and doc["source_type"] != params["source_type"]:
                    continue
                rows.append(dict(doc))
            return rows

        if "FROM rag.documents WHERE user_id=%s AND id=%s AND deleted_at IS NULL" in compact:
            user_id, doc_id = params
            doc = self.store.documents.get(doc_id)
            if doc and doc["user_id"] == user_id and doc["deleted_at"] is None:
                return [dict(doc)]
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
        first = documents.upsert_source_document(
            self.settings,
            self.user,
            source_type="conversation",
            source_key="dsh:--home--/session-1",
            title="调试会话",
            content="# 调试会话\n\n## Turn 1\n你好",
            tags=["dsh", "debug"],
            metadata={"provider": "dsh", "turn_count": 1},
            source_modified_at=ts,
        )
        self.assertTrue(first.created_document)
        self.assertTrue(first.created_version)
        self.assertEqual(first.version_no, 1)
        self.assertEqual(first.source_type, "conversation")
        self.assertFalse(first.is_published)

        # 内容不变：复用版本并更新元数据
        second = documents.upsert_source_document(
            self.settings,
            self.user,
            source_type="conversation",
            source_key="dsh:--home--/session-1",
            title="调试会话（更新标题）",
            content="# 调试会话\n\n## Turn 1\n你好",
            metadata={"provider": "dsh", "turn_count": 1, "model": "deepseek"},
        )
        self.assertFalse(second.created_document)
        self.assertFalse(second.created_version)
        self.assertEqual(second.document_id, first.document_id)
        self.assertEqual(second.version_id, first.version_id)
        self.assertEqual(self.store.documents[first.document_id]["title"], "调试会话（更新标题）")

        # 内容变化：追加 v2 且保持历史文件不变
        third = documents.upsert_source_document(
            self.settings,
            self.user,
            source_type="conversation",
            source_key="dsh:--home--/session-1",
            title="调试会话（更新标题）",
            content="# 调试会话\n\n## Turn 1\n你好\n\n## Turn 2\n继续",
        )
        self.assertFalse(third.created_document)
        self.assertTrue(third.created_version)
        self.assertEqual(third.version_no, 2)
        self.assertEqual(len(self.store.versions), 2)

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

    def test_status_and_list_documents_source_type_filter(self):
        c = documents.upsert_source_document(
            self.settings,
            self.user,
            source_type="conversation",
            source_key="dsh:a/1",
            title="会话 A",
            content="body",
        )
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
            source_keys=["dsh:a/1", "dsh:missing"],
        )
        self.assertEqual(len(statuses), 2)
        self.assertTrue(statuses[0]["exists"])
        self.assertEqual(statuses[0]["document_id"], c.document_id)
        self.assertFalse(statuses[1]["exists"])

        convs = documents.list_documents(
            self.settings,
            self.user,
            scope="all",
            source_type="conversation",
        )
        self.assertEqual([d["title"] for d in convs], ["会话 A"])

        detail = documents.get_document(self.settings, self.user, c.document_id)
        self.assertEqual(detail["source_key"], "dsh:a/1")
        self.assertEqual(detail["source_type"], "conversation")
        self.assertEqual(detail["metadata"], {})
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.\.venv\Scripts\python.exe -B -m unittest tests.test_ingest_service -v`  
Expected: FAIL with `AttributeError: module 'documents' has no attribute 'upsert_source_document'`

- [ ] **Step 3: 在 `documents.py` 实现外部源 Upsert、批量状态查询与 `source_type` 筛选**

1. 在 `documents.py` 顶部导入区补充 `import json`、`from datetime import datetime`、`from psycopg.types.json import Jsonb`，定义常量与异常/结果类：
```python
ALLOWED_SOURCE_TYPES = frozenset({"conversation", "file", "web"})
ALLOWED_INGEST_MEDIA_TYPES = {
    "text/markdown": ".md",
    "text/plain": ".txt",
}
MAX_INGEST_BYTES = 10 * 1024 * 1024
MAX_METADATA_BYTES = 32 * 1024


class SourceDocumentDeletedError(ValueError):
    """目标外部来源文档当前位于回收站，拒绝静默覆盖或复活。"""

    def __init__(self, document_id: UUID, message: str = "该外部来源文档位于回收站中，请先恢复或忽略"):
        super().__init__(message)
        self.document_id = document_id


@dataclass(frozen=True)
class SourceUpsertResult:
    document_id: UUID
    version_id: UUID
    version_no: int
    raw_sha256: str
    storage_key: str
    source_type: str
    source_key: str
    created_document: bool
    created_version: bool
    is_published: bool
```
2. 编写规范化校验函数与 `upsert_source_document()`、`get_source_documents_status()`：
   - 严格校验 `source_type in ALLOWED_SOURCE_TYPES`、`source_key`（非空 1–255、无 `\x00` 与控制字符）、`title`（1–200）、`content`（UTF-8、无 `\x00`、`<= 10 MiB`）、`media_type`（`text/markdown` 或 `text/plain`）、`tags`（每项 1–50、去重、最多 50 个）、`metadata`（`dict`、JSON 序列化 `<= 32 KiB`、无 `\x00`）。
   - `upsert_source_document` 在 `user_transaction` 内先查 `(user_id, source_type, source_key) FOR UPDATE`；不存在时校验 `folder_id`（加 `lock_folder_tree`），执行 `INSERT ... ON CONFLICT (user_id, source_type, source_key) DO NOTHING RETURNING id`；若发生并发冲突回退重查 `FOR UPDATE`。
   - 查出后若 `deleted_at IS NOT NULL` 抛出 `SourceDocumentDeletedError(doc["id"])`。
   - 比较 `raw_sha256`：相同则校验磁盘文件完整性、复用版本并在有更新字段时更新 `title / tags / metadata`；不同则 `save_snapshot` 写盘、`INSERT INTO rag.document_versions (..., source_modified_at, metadata)`、更新 `latest_version_id`（不改 `active_run_id`），SQL 异常时清理新快照。
   - `get_source_documents_status` 校验 `source_type` 与 `source_keys`（1–100 条去重保序），使用 `LEFT JOIN rag.document_versions` 返回按输入顺序对齐的状态列表。
3. 扩展 `list_documents(..., source_type: str | None = None)`：
   - 校验 `source_type` 若非空必须在 `ALLOWED_SOURCE_TYPES` 中，追加 `d.source_type = %(source_type)s`；
   - `SELECT` 补上 `d.metadata`。
4. 扩展 `get_document()`：
   - `SELECT` 补上 `source_key, metadata`。

- [ ] **Step 4: 运行单元测试与既有文档回归测试确认全部通过**

Run: `.\.venv\Scripts\python.exe -B -m unittest tests.test_ingest_service tests.test_upload tests.test_web_document_content -v`  
Expected: PASS（全部 OK）

- [ ] **Step 5: 提交 Task 1**

```powershell
git add -- documents.py tests/test_ingest_service.py
git commit -m "feat: 在 documents.py 新增外部源幂等 Upsert、批量状态查询与 source_type 筛选"
```

---

### Task 2: `web_app.py` Bearer 鉴权与 `/api/ingest/*` 外部源接口

**Files:**
- Modify: `web_app.py:20-97`、`web_app.py:190-235`、新增 `require_bearer_user` 及三个 ingest 端点
- Test: `tests/test_ingest_api.py`

**Interfaces:**
- Consumes: `auth.authenticate_token`, `auth.user_can_write_mcp`, `documents.upsert_source_document`, `documents.get_source_documents_status`, `documents.SourceDocumentDeletedError`, `documents.FolderNotFoundError`, `processing.process_version`, `processing.VersionNotFoundError`
- Produces:
  - `PUT /api/ingest/documents`（`max_body_size = MAX_FILE_SIZE + 1024 * 1024`）
  - `POST /api/ingest/documents/status`（`max_body_size = 64 * 1024`）
  - `POST /api/ingest/versions/{version_id}/process`（`max_body_size = 1024`）

- [ ] **Step 1: 编写失败接口测试 `tests/test_ingest_api.py`**

```python
import unittest
from contextlib import ExitStack
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID, uuid4

from starlette.testclient import TestClient

from documents import SourceDocumentDeletedError, SourceUpsertResult
from processing import VersionNotFoundError
from web_app import create_app


class IngestApiTests(unittest.TestCase):
    def setUp(self):
        self.stack = self.enterContext(ExitStack())
        self.origin = "https://rag.example.test"
        self.user_id = UUID("22222222-2222-4222-8222-222222222222")
        self.token = "prk_valid_ingest_token"
        self.can_write = True
        self.env = {
            "PERSONALRAG_WEB_SESSION_SECRET": "test-session-secret",
            "PERSONALRAG_WEB_ORIGIN": self.origin,
        }
        self.stack.enter_context(patch("web_app.required_env", side_effect=self.env.__getitem__))
        self.stack.enter_context(patch("web_app.env_bool", side_effect=lambda k, default=False: default))
        self.stack.enter_context(patch("web_app.load_settings", return_value=SimpleNamespace()))
        self.stack.enter_context(patch("web_app.authenticate_token", side_effect=self._fake_auth_token))
        self.stack.enter_context(patch("web_app.user_can_write_mcp", side_effect=lambda _s, _u: self.can_write))
        self.client = self.stack.enter_context(TestClient(create_app(), base_url=self.origin))

    def _fake_auth_token(self, _settings, raw_token):
        if raw_token == self.token:
            return self.user_id
        raise PermissionError("无效的访问令牌")

    def _headers(self):
        return {"Authorization": f"Bearer {self.token}"}

    def test_ingest_requires_bearer_token_and_write_permission(self):
        # 缺少 Bearer 返回 401
        resp = self.client.put("/api/ingest/documents", json={"source_type": "conversation"})
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.headers.get("www-authenticate"), "Bearer")
        self.assertIn("no-store", resp.headers.get("cache-control", ""))

        # 只读账号写接口返回 403，但 status 只读查询返回 200
        self.can_write = False
        denied = self.client.put(
            "/api/ingest/documents",
            headers=self._headers(),
            json={
                "source_type": "conversation",
                "source_key": "dsh:a/1",
                "title": "T",
                "content": "hello",
            },
        )
        self.assertEqual(denied.status_code, 403)

        with patch("web_app.get_source_documents_status", return_value=[]):
            ok = self.client.post(
                "/api/ingest/documents/status",
                headers=self._headers(),
                json={"source_type": "conversation", "source_keys": ["dsh:a/1"]},
            )
        self.assertEqual(ok.status_code, 200)

    def test_upsert_document_returns_201_on_create_200_on_reuse_and_409_on_deleted(self):
        doc_id, ver_id = uuid4(), uuid4()
        created = SourceUpsertResult(
            document_id=doc_id,
            version_id=ver_id,
            version_no=1,
            raw_sha256="a" * 64,
            storage_key="u/d/v.md",
            source_type="conversation",
            source_key="dsh:ws/1",
            created_document=True,
            created_version=True,
            is_published=False,
        )
        with patch("web_app.upsert_source_document", return_value=created) as mock_upsert:
            resp = self.client.put(
                "/api/ingest/documents",
                headers=self._headers(),
                json={
                    "source_type": "conversation",
                    "source_key": "dsh:ws/1",
                    "title": "会话 1",
                    "content": "# 会话 1",
                    "tags": ["dsh"],
                    "metadata": {"provider": "dsh"},
                    "source_modified_at": "2026-12-11T07:30:00Z",
                },
            )
        self.assertEqual(resp.status_code, 201, resp.text)
        body = resp.json()
        self.assertEqual(body["document_id"], str(doc_id))
        self.assertTrue(body["created_document"])
        self.assertEqual(mock_upsert.call_args.kwargs["source_modified_at"], datetime(2026, 12, 11, 7, 30, tzinfo=timezone.utc))

        reused = SourceUpsertResult(**{**created.__dict__, "created_document": False, "created_version": False})
        with patch("web_app.upsert_source_document", return_value=reused):
            resp2 = self.client.put(
                "/api/ingest/documents",
                headers=self._headers(),
                json={
                    "source_type": "conversation",
                    "source_key": "dsh:ws/1",
                    "title": "会话 1",
                    "content": "# 会话 1",
                },
            )
        self.assertEqual(resp2.status_code, 200)

        with patch("web_app.upsert_source_document", side_effect=SourceDocumentDeletedError(doc_id)):
            conflict = self.client.put(
                "/api/ingest/documents",
                headers=self._headers(),
                json={
                    "source_type": "conversation",
                    "source_key": "dsh:ws/1",
                    "title": "会话 1",
                    "content": "# 会话 1 v2",
                },
            )
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json()["code"], "document_deleted")
        self.assertEqual(conflict.json()["document_id"], str(doc_id))

    def test_ingest_process_version_returns_run_summary_or_404(self):
        ver_id, run_id = uuid4(), uuid4()
        summary = {
            "id": run_id,
            "version_id": ver_id,
            "status": "succeeded",
            "chunk_count": 3,
            "is_published": True,
            "is_latest_version": True,
            "finished_at": datetime(2026, 12, 11, 8, 0, tzinfo=timezone.utc),
            "error_summary": None,
        }
        with patch("web_app.process_version", return_value=summary):
            resp = self.client.post(f"/api/ingest/versions/{ver_id}/process", headers=self._headers())
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["run_id"], str(run_id))
        self.assertTrue(resp.json()["is_published"])

        with patch("web_app.process_version", side_effect=VersionNotFoundError("not found")):
            missing = self.client.post(f"/api/ingest/versions/{ver_id}/process", headers=self._headers())
        self.assertEqual(missing.status_code, 404)
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.\.venv\Scripts\python.exe -B -m unittest tests.test_ingest_api -v`  
Expected: FAIL with `404` on `/api/ingest/documents`

- [ ] **Step 3: 在 `web_app.py` 实现 `require_bearer_user` 与三个 `/api/ingest/*` 端点**

1. 从 `auth` 导入 `authenticate_token`, `user_can_write_mcp`；从 `documents` 导入 `SourceDocumentDeletedError`, `get_source_documents_status`, `upsert_source_document`。
2. 实现 `require_bearer_user(request: Request, *, require_write: bool = False) -> tuple[UUID | None, Response | None]`：
   - 解析 `Authorization: Bearer <token>`；失败返回 `401`（带 `WWW-Authenticate: Bearer` 与 `NO_STORE_HEADERS`）；
   - `authenticate_token` 抛 `PermissionError` → `401`，抛 `PsycopgError` → `503`；
   - `require_write=True` 时调用 `user_can_write_mcp`，为 `False` 返回 `403`（`{"error": "当前账号未开启外部写入权限，请在账号设置中开启"}`）。
3. 实现 `ingest_upsert_document_endpoint`、`ingest_documents_status_endpoint`、`ingest_process_version_endpoint` 并注册到 `create_app()` 的 `routes` 列表。
4. 解析 `source_modified_at`（支持 `Z` 后缀，拒绝无时区信息或非法格式返回 `400`），映射 `FolderNotFoundError → 404`、`SourceDocumentDeletedError → 409`、`ValueError/TypeError → 400`、`PsycopgError → 503`。

- [ ] **Step 4: 运行测试确认通过**

Run: `.\.venv\Scripts\python.exe -B -m unittest tests.test_ingest_api -v`  
Expected: PASS

- [ ] **Step 5: 提交 Task 2**

```powershell
git add -- web_app.py tests/test_ingest_api.py
git commit -m "feat: 新增 Bearer 鉴权的 /api/ingest/* 外部源同步与处理接口"
```

---

### Task 3: 现有 Web API 透出 `source_type`、`metadata` 与 `ingest_endpoint`

**Files:**
- Modify: `web_app.py:80-97`、`web_app.py:270-291`、`web_app.py:656-725`、`web_app.py:877-907`
- Test: `tests/test_ingest_api.py`

**Interfaces:**
- Produces:
  - `GET /api/documents` 支持 `?source_type=file|conversation|web`，响应项包含 `source_type`、`metadata`
  - `GET /api/documents/{document_id}` 响应包含 `source_type`、`source_key`、`metadata`
  - `GET /api/auth/account` 响应包含 `ingest_endpoint`（默认 `{web_origin}/api/ingest`，可用 `PERSONALRAG_INGEST_PUBLIC_URL` 覆盖）

- [ ] **Step 1: 在 `tests/test_ingest_api.py` 追加 Web API 透出与筛选测试**

```python
class WebSourceTypeApiTests(unittest.TestCase):
    def setUp(self):
        self.stack = self.enterContext(ExitStack())
        self.origin = "https://rag.example.test"
        self.user_id = UUID("33333333-3333-4333-8333-333333333333")
        self.env = {
            "PERSONALRAG_WEB_SESSION_SECRET": "test-session-secret",
            "PERSONALRAG_WEB_ORIGIN": self.origin,
        }
        self.stack.enter_context(patch("web_app.required_env", side_effect=self.env.__getitem__))
        self.stack.enter_context(patch("web_app.env_bool", side_effect=lambda k, default=False: default))
        self.stack.enter_context(patch("web_app.load_settings", return_value=SimpleNamespace()))
        self.stack.enter_context(
            patch(
                "web_app.get_active_user_profile",
                return_value={
                    "id": self.user_id,
                    "login_name": "bob",
                    "display_name": None,
                    "avatar_storage_key": None,
                    "mcp_write_enabled": True,
                    "has_mcp_token": True,
                },
            )
        )
        self.stack.enter_context(patch("web_app.authenticate_password", return_value=self.user_id))
        self.client = self.stack.enter_context(TestClient(create_app(), base_url=self.origin))
        self.client.post(
            "/api/auth/login",
            headers={"Origin": self.origin},
            json={"login_name": "bob", "password": "secret-password"},
        )

    def test_list_documents_filters_and_exposes_source_type(self):
        now = datetime(2026, 12, 11, 8, 0, tzinfo=timezone.utc)
        doc_id = uuid4()
        fake_rows = [{
            "id": doc_id,
            "title": "DSH 排障",
            "folder_id": None,
            "tags": ["dsh"],
            "source_type": "conversation",
            "metadata": {"provider": "dsh"},
            "latest_version_id": None,
            "active_run_id": None,
            "updated_at": now,
        }]
        with patch("web_app.list_documents", return_value=fake_rows) as mock_list:
            resp = self.client.get("/api/documents?scope=all&source_type=conversation")
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(mock_list.call_args.kwargs["source_type"], "conversation")
        self.assertEqual(resp.json()["documents"][0]["source_type"], "conversation")
        self.assertEqual(resp.json()["documents"][0]["metadata"], {"provider": "dsh"})

        bad = self.client.get("/api/documents?scope=all&source_type=invalid")
        self.assertEqual(bad.status_code, 400)

    def test_get_document_and_account_expose_source_metadata_and_ingest_endpoint(self):
        now = datetime(2026, 12, 11, 8, 0, tzinfo=timezone.utc)
        doc_id = uuid4()
        with patch(
            "web_app.get_document",
            return_value={
                "id": doc_id,
                "title": "DSH 排障",
                "folder_id": None,
                "tags": [],
                "source_type": "conversation",
                "source_key": "dsh:ws/1",
                "metadata": {"provider": "dsh", "model": "deepseek"},
                "latest_version_id": None,
                "active_run_id": None,
                "created_at": now,
                "updated_at": now,
            },
        ):
            detail = self.client.get(f"/api/documents/{doc_id}")
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(detail.json()["source_type"], "conversation")
        self.assertEqual(detail.json()["source_key"], "dsh:ws/1")
        self.assertEqual(detail.json()["metadata"]["provider"], "dsh")

        account = self.client.get("/api/auth/account")
        self.assertEqual(account.status_code, 200)
        self.assertEqual(account.json()["ingest_endpoint"], f"{self.origin}/api/ingest")
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.\.venv\Scripts\python.exe -B -m unittest tests.test_ingest_api.WebSourceTypeApiTests -v`  
Expected: FAIL (`KeyError: 'source_type'` / `KeyError: 'ingest_endpoint'`)

- [ ] **Step 3: 更新 `web_app.py`**

- 新增 `_ingest_public_url(web_origin: str) -> str`：优先读 `PERSONALRAG_INGEST_PUBLIC_URL`，未配置时返回 `f"{web_origin.rstrip('/')}/api/ingest"`。
- `get_account_endpoint` 补充 `"ingest_endpoint": _ingest_public_url(request.app.state.web_origin)`。
- `list_documents_endpoint` 读取并校验可选 `source_type` 参数（为空传 `None`，非法返回 `400`），透传 `source_type=source_type` 给 `list_documents`，响应每项补 `"source_type"` 与 `"metadata"`。
- `get_document_endpoint` 响应补 `"source_type"`、`"source_key"`、`"metadata"`。

- [ ] **Step 4: 运行测试确认通过**

Run: `.\.venv\Scripts\python.exe -B -m unittest tests.test_ingest_api tests.test_web_account_api -v`  
Expected: PASS

- [ ] **Step 5: 提交 Task 3**

```powershell
git add -- web_app.py tests/test_ingest_api.py
git commit -m "feat: 在 Web 文档与账号接口透出 source_type、metadata 与 ingest_endpoint"
```

---

### Task 4: 前端来源类型辅助模块与资料库/详情页 `source_type` 展示和筛选

**Files:**
- Create: `frontend/src/data/sourceType.js`
- Modify: `frontend/src/views/LibraryView.vue`、`frontend/src/components/LibraryTable.vue`、`frontend/src/views/DocumentView.vue`
- Test: `frontend/tests/source-type.test.mjs`

**Interfaces:**
- Produces (`frontend/src/data/sourceType.js`):
  - `SOURCE_TYPE_OPTIONS`: `[{ label: '全部来源', value: 'all' }, { label: '上传资料', value: 'file' }, { label: '会话记录', value: 'conversation' }, { label: '网页摘录', value: 'web' }]`
  - `normalizeSourceTypeFilter(value) -> 'all' | 'file' | 'conversation' | 'web'`
  - `sourceTypeLabel(sourceType) -> string`
  - `formatSourceMetadata(metadata) -> Array<{ label: string, value: string }>`

- [ ] **Step 1: 编写失败前端测试 `frontend/tests/source-type.test.mjs`**

```javascript
import assert from 'node:assert/strict'
import test from 'node:test'
import { readFile } from 'node:fs/promises'
import {
  SOURCE_TYPE_OPTIONS,
  formatSourceMetadata,
  normalizeSourceTypeFilter,
  sourceTypeLabel,
} from '../src/data/sourceType.js'

test('sourceType helpers normalize filters and format labels', () => {
  assert.equal(SOURCE_TYPE_OPTIONS.length, 4)
  assert.equal(normalizeSourceTypeFilter('conversation'), 'conversation')
  assert.equal(normalizeSourceTypeFilter('invalid'), 'all')
  assert.equal(normalizeSourceTypeFilter(undefined), 'all')
  assert.equal(sourceTypeLabel('conversation'), '会话记录')
  assert.equal(sourceTypeLabel('file'), '上传资料')
  assert.equal(sourceTypeLabel('web'), '网页摘录')
  assert.equal(sourceTypeLabel('unknown'), '上传资料')
})

test('formatSourceMetadata extracts readable external source summary', () => {
  assert.deepEqual(
    formatSourceMetadata({
      provider: 'dsh',
      workspace: '--home-zjc--',
      model: 'deepseek-chat',
      turn_count: 12,
      ignored_nested: { a: 1 },
    }),
    [
      { label: '来源插件', value: 'dsh' },
      { label: '工作区', value: '--home-zjc--' },
      { label: '模型', value: 'deepseek-chat' },
      { label: '对话轮次', value: '12' },
    ],
  )
  assert.deepEqual(formatSourceMetadata(null), [])
})

test('LibraryView and DocumentView wire source_type filter and display', async () => {
  const librarySrc = await readFile(new URL('../src/views/LibraryView.vue', import.meta.url), 'utf8')
  const tableSrc = await readFile(new URL('../src/components/LibraryTable.vue', import.meta.url), 'utf8')
  const docSrc = await readFile(new URL('../src/views/DocumentView.vue', import.meta.url), 'utf8')
  assert.match(librarySrc, /source_type/)
  assert.match(librarySrc, /SOURCE_TYPE_OPTIONS/)
  assert.match(tableSrc, /sourceTypeLabel/)
  assert.match(docSrc, /formatSourceMetadata/)
})
```

- [ ] **Step 2: 运行测试确认失败**

Run: `npm.cmd --prefix frontend test`  
Expected: FAIL (`ERR_MODULE_NOT_FOUND` for `sourceType.js`)

- [ ] **Step 3: 创建 `frontend/src/data/sourceType.js` 并更新资料库/表格/详情页**

1. 创建 `frontend/src/data/sourceType.js`：
```javascript
export const SOURCE_TYPE_OPTIONS = [
  { label: '全部来源', value: 'all' },
  { label: '上传资料', value: 'file' },
  { label: '会话记录', value: 'conversation' },
  { label: '网页摘录', value: 'web' },
]

const SOURCE_LABELS = {
  file: '上传资料',
  conversation: '会话记录',
  web: '网页摘录',
}

export function normalizeSourceTypeFilter(value) {
  return value === 'file' || value === 'conversation' || value === 'web' ? value : 'all'
}

export function sourceTypeLabel(sourceType) {
  return SOURCE_LABELS[sourceType] || '上传资料'
}

const META_FIELDS = [
  ['provider', '来源插件'],
  ['workspace', '工作区'],
  ['model', '模型'],
  ['turn_count', '对话轮次'],
]

export function formatSourceMetadata(metadata) {
  if (!metadata || typeof metadata !== 'object' || Array.isArray(metadata)) return []
  const items = []
  for (const [key, label] of META_FIELDS) {
    const val = metadata[key]
    if (typeof val === 'string' && val.trim()) items.push({ label, value: val.trim() })
    else if (typeof val === 'number' && Number.isFinite(val)) items.push({ label, value: String(val) })
  }
  return items
}
```
2. 更新 `frontend/src/views/LibraryView.vue`：
   - 新增 `sourceType` 筛选状态（`ref('all')`，默认 `'all'`），纳入 `filters`、`documentUrl()`（非 `'all'` 时 `params.set('source_type', sourceType)`）、`clearFilters()` 及 `emptyState.filtered` 判断；
   - 在 `.desk-filter-row` 增加来源类型 `<NSelect>`（`aria-label="来源类型"`），选中即触发筛选；速览抽屉中展示来源类型标签。
3. 更新 `frontend/src/components/LibraryTable.vue`：
   - 在资料名称列与移动端行中，对非 `'file'`（如 `'conversation'`、`'web'`）展示清晰的 `<NTag size="small" :bordered="false">{{ sourceTypeLabel(document.source_type) }}</NTag>` 角标。
4. 更新 `frontend/src/views/DocumentView.vue`：
   - 在 `.detail-meta` 展示「来源类型」以及 `formatSourceMetadata(document.metadata)` 渲染出的只读摘要项。

- [ ] **Step 4: 运行前端测试确认通过**

Run: `npm.cmd --prefix frontend test`  
Expected: PASS（全部前端测试通过）

- [ ] **Step 5: 提交 Task 4**

```powershell
git add -- frontend/src/data/sourceType.js frontend/src/views/LibraryView.vue frontend/src/components/LibraryTable.vue frontend/src/views/DocumentView.vue frontend/tests/source-type.test.mjs
git commit -m "feat: 前端资料库与详情页支持 source_type 来源筛选、角标与外部元数据展示"
```

---

### Task 5: 账号设置页外部同步说明与阶段一全量验证

**Files:**
- Modify: `frontend/src/views/AccountView.vue`
- Test: `frontend/tests/source-type.test.mjs`

- [ ] **Step 1: 在 `frontend/tests/source-type.test.mjs` 追加 `AccountView.vue` 检查**

```javascript
test('AccountView displays ingest endpoint and unified external write copy', async () => {
  const accountSrc = await readFile(new URL('../src/views/AccountView.vue', import.meta.url), 'utf8')
  assert.match(accountSrc, /ingest_endpoint/)
  assert.match(accountSrc, /外部同步|外部插件/)
})
```

- [ ] **Step 2: 运行测试确认失败**

Run: `npm.cmd --prefix frontend test`  
Expected: FAIL on `AccountView displays ingest endpoint`

- [ ] **Step 3: 更新 `frontend/src/views/AccountView.vue`**

- 在「账号状态与 MCP 权限」摘要 `<dl class="account-summary">` 中补充「外部同步接入地址」项（展示 `account.ingest_endpoint` 并提供一键复制按钮）；
- 在「允许 MCP 写入资料」开关说明中明确：该开关同时控制 MCP 写入工具与外部插件同步接口（`/api/ingest/*`），使用同一枚个人 `prk_...` 令牌。

- [ ] **Step 4: 运行阶段一完整回归测试与前端构建**

Run:
1. `.\.venv\Scripts\python.exe -B -m unittest discover -s tests -p "test_*.py" -v`
2. `npm.cmd --prefix frontend test`
3. `npm.cmd --prefix frontend run build -- --configLoader native`

Expected: 全部 Python 单测通过、全部前端单测通过、Vite 生产构建通过。

- [ ] **Step 5: 提交 Task 5**

```powershell
git add -- frontend/src/views/AccountView.vue frontend/tests/source-type.test.mjs
git commit -m "feat: 在账号设置页展示外部同步接入地址与统一写权限说明"
```

---

> 阶段一完成后，再针对 [设计文档](../specs/2026-12-11-external-ingest-and-user-profile-design.md) 第 4、5.2 节编写阶段二（模块 B：数据库迁移 `10_user_profile_extraction.sql`、三层自适应打包 `profile_packing.py`、LangChain 模板 `profile_prompts.py`、`profile_service.py`、`/api/profile/*`、`rag_get_user_profile` 与 `ProfileView.vue`）独立实施计划。
