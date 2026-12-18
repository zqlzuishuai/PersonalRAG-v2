# DSH 会话（.zstd）网页清洗与确认上传实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 为 PersonalRAG v2 实现网页端 DSH `.zstd` 会话文件上传、后端安全流式解压与清洗预览、以及用户确认后幂等入库（`source_type='conversation'`）与可选自动切块索引。

**Architecture:** 采用无状态两步接口架构。第一步 `POST /api/dsh/parse` 由新增的 `dsh_parser.py` 使用 `zstandard` 流式受限解压并按 DSH v1/v3 规则清洗，返回会话元数据、结构化 `turns` 和默认 Markdown；前端 `DshImportOverlay.vue` 基于 `dshImport.js` 实现零延迟切换「思考过程 / 完整工具输出」与「结构化 / Markdown」双视图预览；第二步 `POST /api/dsh/confirm` 调用现有 `upsert_source_document(source_type="conversation", ...)` 落盘并按 `auto_process` 触发 `process_version`。

**Tech Stack:** Python 3.11, Starlette, `zstandard>=0.23.0`, PostgreSQL (`documents.py`, `processing.py`), Vue 3 (`<script setup>`), Naive UI, Node built-in test runner (`node --test`), `unittest`.

## Global Constraints

- 仅允许 `.zstd` / `.zst` 文件，压缩包体积上限 `20 MiB`，流式解压上限 `64 MiB`，最大事件行数 `200_000`。
- 确认入库的 Markdown 文本 UTF-8 字节上限 `10 MiB`（复用 `documents.MAX_TEXT_BYTES`），`source_type` 固定为 `"conversation"`，`metadata.provider` 固定为 `"dsh"`。
- 后端 HTTP 接口复用 Web 会话 Cookie、`origin_allowed(request)`、`require_active_user(request, headers=NO_STORE_HEADERS)` 与 `NO_STORE_HEADERS`。
- 递归清除 `\x00` 与转义 `\u0000`，避免 PostgreSQL `UntranslatableCharacter` 错误。
- 所有工作在 `C:/PersonalRAG-v2`（`master` 分支）执行，后端测试使用 `C:\PersonalRAG-v2\.venv\Scripts\python.exe -m unittest`，前端测试使用 `node --test`。

---

### Task 1: 安装 `zstandard` 并实现 `dsh_parser.py` 解析清洗模块

**Files:**
- Modify: `pyproject.toml:7-27`
- Create: `dsh_parser.py`
- Test: `tests/test_dsh_parser.py`

**Interfaces:**
- Consumes: `zstandard` 标准解压流（无项目内部依赖）
- Produces:
  - `ALLOWED_DSH_SUFFIXES: tuple[str, ...]`
  - `MAX_COMPRESSED_BYTES: int` (20 MiB)
  - `MAX_DECOMPRESSED_BYTES: int` (64 MiB)
  - `DshParseError(ValueError)` / `DshPayloadTooLargeError(DshParseError)`
  - `parse_dsh_zstd(raw_bytes: bytes, *, filename: str = "session.jsonl.zstd", max_compressed_bytes: int = MAX_COMPRESSED_BYTES, max_decompressed_bytes: int = MAX_DECOMPRESSED_BYTES, max_lines: int = MAX_EVENT_LINES) -> DshParseResult`
  - `render_dsh_markdown(parsed: DshParseResult | dict, *, title: str | None = None, include_reasoning: bool = False, include_tool_output: bool = False) -> str`

- [ ] **Step 1: 在 `pyproject.toml` 添加 `zstandard>=0.23.0` 并安装到 `.venv`**

在 `pyproject.toml` 的 `dependencies` 列表中增加 `"zstandard>=0.23.0",`，并运行安装命令：
```powershell
uv pip install --python C:\PersonalRAG-v2\.venv\Scripts\python.exe "zstandard>=0.23.0"
```

- [ ] **Step 2: 编写失败的单元测试 `tests/test_dsh_parser.py`**

覆盖：
1. DSH v3 事件流（`session`, `session/title`, `request/header`, `turn/start`, `user/message` 含 `user`/`plugin`/`tool` 三种 `source.kind`, `assistant/message` 含 `text`/`reasoning`/`tool-call`, `tool/result`）解压、噪音过滤、元信息与 `source_key` 推导；
2. NUL 字符（`\x00` 与 `\u0000`）清洗与坏 JSON 行跳过计数；
3. 三种渲染开关组合（默认精简摘要 / 开启 `include_reasoning` / 开启 `include_tool_output`）；
4. 异常分支：非法后缀、损坏 zstd、空会话、压缩包超限、解压炸弹（`max_decompressed_bytes` 拦截）。

- [ ] **Step 3: 运行测试确认失败**

Run: `C:\PersonalRAG-v2\.venv\Scripts\python.exe -m unittest tests.test_dsh_parser -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'dsh_parser'`

- [ ] **Step 4: 实现 `dsh_parser.py`**

实现 `DshParseError`、`DshPayloadTooLargeError`、`DshParseResult`、流式受限解压 `_iter_zstd_lines`、`_strip_nul`、事件状态机 `parse_dsh_zstd` 以及 `render_dsh_markdown`。

- [ ] **Step 5: 运行测试确认全部通过并提交**

Run: `C:\PersonalRAG-v2\.venv\Scripts\python.exe -m unittest tests.test_dsh_parser -v`
Expected: PASS

```powershell
git -C C:/PersonalRAG-v2 add pyproject.toml dsh_parser.py tests/test_dsh_parser.py
git -C C:/PersonalRAG-v2 commit -m "feat: 新增 DSH .zstd 会话流式受限解压与清洗模块 dsh_parser.py"
```

---

### Task 2: 在 `web_app.py` 实现 `/api/dsh/parse` 与 `/api/dsh/confirm`

**Files:**
- Modify: `web_app.py`（新增导入、路由注册与两个 endpoint 处理函数）
- Test: `tests/test_web_dsh_api.py`

**Interfaces:**
- Consumes:
  - `dsh_parser.parse_dsh_zstd`, `DshParseError`, `DshPayloadTooLargeError`, `MAX_COMPRESSED_BYTES`
  - `documents.upsert_source_document`, `FolderNotFoundError`, `SourceDocumentDeletedError`
  - `processing.process_version`
- Produces:
  - `POST /api/dsh/parse`（`multipart/form-data`, `file` 字段）→ `200` `DshParseResult.to_dict()` / `400` / `401` / `403` / `413`
  - `POST /api/dsh/confirm`（`application/json`）→ `201` / `200` / `400` / `401` / `403` / `404` / `409` / `503`

- [ ] **Step 1: 编写失败的 API 测试 `tests/test_web_dsh_api.py`**

覆盖：
1. `/api/dsh/parse` 未登录 401、Origin 拒绝 403、缺少文件/非 `.zstd`/损坏内容 400、超大文件 413、正常 `.zstd` 返回结构化 `turns` 与 `default_markdown`；
2. `/api/dsh/confirm` 未登录 401、Origin 拒绝 403、缺失必填字段 400、新建文档 + `auto_process=True` 返回 201 且 `processed=True, chunk_count>0`、`auto_process=False` 返回 `processed=False`、重复会话幂等复用返回 200、回收站冲突返回 409（`code="document_deleted"`）、入库成功但 `process_version` 抛异常时降级返回 `processed=False` 与 `process_error`。

- [ ] **Step 2: 运行测试确认失败**

Run: `C:\PersonalRAG-v2\.venv\Scripts\python.exe -m unittest tests.test_web_dsh_api -v`
Expected: FAIL (404 Not Found on `/api/dsh/parse` & `/api/dsh/confirm`)

- [ ] **Step 3: 在 `web_app.py` 注册路由并实现 `parse_dsh_endpoint` 与 `confirm_dsh_endpoint`**

在 `create_app()` 中注册：
- `Route("/api/dsh/parse", parse_dsh_endpoint, max_body_size=MAX_COMPRESSED_BYTES + 1024 * 1024, methods=["POST"])`
- `Route("/api/dsh/confirm", confirm_dsh_endpoint, max_body_size=MAX_FILE_SIZE + 1024 * 1024, methods=["POST"])`

实现字段校验、`upsert_source_document` 调用及可选 `process_version` 优雅降级。

- [ ] **Step 4: 运行测试确认全部通过并提交**

Run: `C:\PersonalRAG-v2\.venv\Scripts\python.exe -m unittest tests.test_web_dsh_api -v`
Expected: PASS

```powershell
git -C C:/PersonalRAG-v2 add web_app.py tests/test_web_dsh_api.py
git -C C:/PersonalRAG-v2 commit -m "feat: 新增 DSH 会话网页解析与确认上传接口 /api/dsh/parse 与 /api/dsh/confirm"
```

---

### Task 3: 实现前端 `dshImport.js`、`DshImportOverlay.vue` 及样式与测试

**Files:**
- Create: `frontend/src/data/dshImport.js`
- Create: `frontend/src/components/DshImportOverlay.vue`
- Modify: `frontend/src/workspace.css`（末尾追加 `.dsh-import-*` 样式）
- Test: `frontend/tests/dsh-import.test.mjs`

**Interfaces:**
- Consumes:
  - `POST /api/dsh/parse`、`POST /api/dsh/confirm`
  - `frontend/src/components/WorkOverlay.vue`、`AppIcon.vue`
- Produces:
  - `validateDshFile(file)`、`parseTagInput(raw)`、`renderDshMarkdown(parsed, options)`、`formatByteSize(bytes)`
  - `<DshImportOverlay :folder-id="currentFolder" :folder-label="currentFolderLabel" @close="..." @imported="..." />`

- [ ] **Step 1: 编写失败的前端单元测试 `frontend/tests/dsh-import.test.mjs`**

覆盖：
1. `dshImport.js` 纯函数：`validateDshFile`（合法 `.zstd`/`.zst`、非法后缀、超 20 MiB）、`parseTagInput`（去重、中文逗号/换行分隔、超长报错）、`renderDshMarkdown`（默认精简 / 开启思考过程 / 开启完整工具输出 / 超 10 MiB 标记 `exceedsLimit`）；
2. `DshImportOverlay.vue` 组件交互：选择 `.zstd` 文件触发 `/api/dsh/parse` → 展示摘要与结构化对话 → 切换思考过程/工具输出开关与 Markdown 视图 → 修改标题和标签 → 点击「确认上传」调用 `/api/dsh/confirm` 并发出 `imported` 事件；
3. 错误场景：解析 400、确认 409（回收站冲突）、401 跳转 `/login`。

- [ ] **Step 2: 运行前端测试确认失败**

Run: `node --test C:/PersonalRAG-v2/frontend/tests/dsh-import.test.mjs`
Expected: FAIL (`ERR_MODULE_NOT_FOUND`)

- [ ] **Step 3: 实现 `frontend/src/data/dshImport.js`、`frontend/src/components/DshImportOverlay.vue` 与 `frontend/src/workspace.css` 样式**

实现双步骤抽屉 UI（选文件解析 → 摘要条 + 标题/标签 + 三个开关 + 结构化/Markdown 双视图预览 + 确认上传）。

- [ ] **Step 4: 运行前端测试确认通过并提交**

Run: `node --test C:/PersonalRAG-v2/frontend/tests/dsh-import.test.mjs`
Expected: PASS

```powershell
git -C C:/PersonalRAG-v2 add frontend/src/data/dshImport.js frontend/src/components/DshImportOverlay.vue frontend/src/workspace.css frontend/tests/dsh-import.test.mjs
git -C C:/PersonalRAG-v2 commit -m "feat: 实现前端 DSH 会话清洗预览与确认上传组件 DshImportOverlay"
```

---

### Task 4: 在 `LibraryView.vue` 集成入口并执行全量验证与前端构建

**Files:**
- Modify: `frontend/src/views/LibraryView.vue`
- Modify: `frontend/tests/dsh-import.test.mjs`（补充 `LibraryView` 按钮与 `imported` 回调集成测试）

**Interfaces:**
- Consumes: `DshImportOverlay.vue`
- Produces: 「我的资料」页顶部「导入 DSH 会话」按钮、导入成功后刷新当前目录并展示含详情链接的结果提示。

- [ ] **Step 1: 在 `frontend/tests/dsh-import.test.mjs` 添加 `LibraryView` 集成测试并确认失败**

断言 `LibraryView.vue` 渲染「导入 DSH 会话」按钮并绑定 `DshImportOverlay` 与结果提示逻辑。

- [ ] **Step 2: 修改 `frontend/src/views/LibraryView.vue`**

1. 引入 `DshImportOverlay`；
2. 新增 `dshImportOpen`、`dshImportResult` 状态与 `currentFolderLabel`、`openDshImport()`、`onDshImported(result)`；
3. 在 `#workspace-actions` 中「上传资料」旁增加「导入 DSH 会话」按钮；
4. 在通知区展示导入成功/降级提示及直达 `/documents/:id` 链接；
5. 挂载 `<DshImportOverlay v-if="dshImportOpen" ... />`。

- [ ] **Step 3: 运行全量后端测试、前端测试与前端构建**

```powershell
Set-Location C:/PersonalRAG-v2
C:\PersonalRAG-v2\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py"
node --test frontend/tests/*.test.mjs
npm --prefix frontend run build
```
Expected: 全部测试 PASS，前端 `vite build` 成功无报错。

- [ ] **Step 4: 提交**

```powershell
git -C C:/PersonalRAG-v2 add frontend/src/views/LibraryView.vue frontend/tests/dsh-import.test.mjs
git -C C:/PersonalRAG-v2 commit -m "feat: 在我的资料页集成 DSH 会话导入入口与结果反馈"
```
