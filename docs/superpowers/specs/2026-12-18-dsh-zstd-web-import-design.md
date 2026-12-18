# DSH 会话（.zstd）网页清洗与确认上传设计文档

> 日期：2026-12-18  
> 状态：已确认设计，待审阅规格  
> 适用项目：PersonalRAG v2

---

## 1. 背景与目标

PersonalRAG v2 已具备外部源同步接入层（`documents.py: upsert_source_document`、`source_type='conversation'`）以及服务端用户画像提取能力。为方便用户在浏览器中直接导入本地 DSH（DeepSeek History）导出的 `.zstd`/`.zst` 会话文件，本设计新增一套**网页端上传 → 后端安全解压清洗 → 前端结构化/Markdown 预览 → 用户确认入库**的完整闭环。

核心目标：
1. **后端解析与安全清洗**：不依赖宿主机 `zstd` CLI，使用 Python `zstandard` 库流式受限解压并防压缩炸弹，兼容 DSH v1（`session.jsonl.zstd`）与 v3（`session.v3.jsonl.zstd`）事件流，过滤系统噪音与 NUL 字符。
2. **预览可调、确认后入库**：默认保留「用户提问 + 助手回复 + 精简工具调用摘要」，前端预览抽屉支持零延迟切换「包含思考过程（reasoning）」「包含完整工具输出」以及编辑标题、标签和是否立即切块索引。
3. **复用既有资产**：确认上传复用 `upsert_source_document(source_type="conversation", ...)` 实现同会话幂等更新/版本复用，并支持按需调用 `process_version` 切块索引，使其直接进入检索与用户画像提取链路。

---

## 2. 总体架构（无状态两步接口）

```
[LibraryView.vue「导入 DSH 会话」按钮]
   │  打开 DshImportOverlay.vue（WorkOverlay 抽屉）
   ▼
[步骤 1：POST /api/dsh/parse（multipart/form-data, <= 21 MiB）]
   │  Web Session Cookie + Origin 校验
   │  dsh_parser.py：zstandard 流式受限解压（<= 64 MiB）→ DSH v1/v3 容错清洗
   │  返回：会话元数据 + 结构化 turns + 默认 Markdown + 统计信息
   ▼
[前端预览与交互（DshImportOverlay.vue + dshImport.js）]
   │  切换「思考过程 / 完整工具输出」本地即时重渲染 Markdown（无需重传文件）
   │  支持「结构化对话 / Markdown 原文」双视图预览
   │  编辑标题、标签、勾选「上传后立即处理入库」
   ▼
[步骤 2：POST /api/dsh/confirm（application/json, <= 11 MiB）]
   │  Web Session Cookie + Origin 校验
   │  documents.upsert_source_document(source_type="conversation", ...)
   │  若 auto_process=True 且版本未发布 → processing.process_version(...)
   ▼
[PostgreSQL（rag.documents + rag.document_versions + rag.chunks）]
```

**无状态设计原则**：后端不在磁盘或内存中暂存上传草稿，避免临时文件泄漏与跨进程共享问题。

---

## 3. 后端设计

### 3.1 依赖变更
在 `pyproject.toml` 新增依赖：`zstandard>=0.23.0`。

### 3.2 独立解析清洗模块 `dsh_parser.py`

#### 常量与安全限制
- `ALLOWED_DSH_SUFFIXES = (".zstd", ".zst")`
- `MAX_COMPRESSED_BYTES = 20 * 1024 * 1024`（20 MiB）
- `MAX_DECOMPRESSED_BYTES = 64 * 1024 * 1024`（64 MiB，解压流累计读取超过此值立即中止并抛出 `DshPayloadTooLargeError`）
- `MAX_EVENT_LINES = 200_000`（防止恶意超多空/微小行）
- `TOOL_SUMMARY_MAX_CHARS = 180`（精简工具摘要预览截断长度）

#### 异常层次
- `DshParseError(ValueError)`：非 `.zstd`/`.zst`、zstd 损坏、非有效 JSONL、空会话（无任何有效对话消息）等 → 接口映射 `400 Bad Request`。
- `DshPayloadTooLargeError(DshParseError)`：压缩文件超过 `20 MiB` 或解压后超过 `64 MiB` / 行数超限 → 接口映射 `413 Content Too Large`。

#### 解析与清洗规则（兼容 DSH v1 & v3）
1. **流式解压与逐行读取**：使用 `zstandard.ZstdDecompressor().stream_reader(io.BytesIO(raw_bytes))` 分块读取（64 KiB/块），严格累加已解压字节数，按行解码 UTF-8（`errors="replace"`）。
2. **NUL 清洗**：递归清除真实 `\x00` 与转义序列 `\u0000`。
3. **事件状态机与容错**：逐行 `json.loads`，单行格式异常或关键字段缺失时跳过并累加 `skipped_events`（不中断整个会话）。
   - `session`：记录 `session_id`（若有）、`created_at`、`workspace`。
   - `session/title`：更新会话标题（取最后一次非空标题）。
   - `request/header`：容错读取 `data.header.config.model` 更新模型名。
   - `turn/start`、`turn/end`、`step/start`、`step/end`：跟踪当前 `turn` 编号（若文件未含 `turn/start`，自动按用户消息递增分组）。
   - `user/message`：仅保留 `data.source.kind in (None, "user")`，过滤 `plugin` 与 `tool` 来源噪音；拼接 `data.content` 中的 `text` 项。
   - `assistant/message`：遍历 `data.message.content`，分别提取：
     - `type == "text"` → 助手回复正文（多段以 `\n\n` 连接）
     - `type == "reasoning"` → 思考过程文本
     - `type == "tool-call"` → 工具调用列表 `{id, name, arguments_preview}`（跳过独立 `tool/call` 事件避免重复）
   - `tool/result`：提取 `data.message.content` 中各 block 的 `toolCallId`、`isError` 与渲染文本，并关联对应 `tool-call` 的工具名称。
   - 追踪所有事件的最新有效时间戳作为 `source_modified_at`（ISO-8601 UTC 字符串，无则为 `None`）。
4. **标题与 `source_key` 确定性推导**：
   - `title`：优先使用 `session/title`；缺失时取首条用户消息前 50 字（去换行）；再缺失则使用去除后缀后的文件名（截断至 200 字符）。
   - `source_key`：
     - 若事件流包含 `session_id`（且含可选 `workspace`），生成 `dsh:{workspace}/session-{session_id}` 或 `dsh:session-{session_id}`（去除非法控制字符并限制 `<= 255` 字符）；
     - 否则按所有清洗后消息的规范 JSON 计算 SHA-256，生成 `dsh:upload-{sha256[:16]}`。
5. **结构化输出（`DshParseResult.to_dict()`）**：
   ```json
   {
     "source_key": "dsh:session-0eceb300-...",
     "title": "排查 Cloudflare Tunnel 与 PostgreSQL 连接超时",
     "source_modified_at": "2026-12-11T07:30:00+00:00",
     "metadata": {
       "provider": "dsh",
       "source_session_id": "0eceb300-...",
       "workspace": "--home-zjc-PersonalRAG--",
       "model": "deepseek-chat",
       "turn_count": 4,
       "event_count": 128,
       "skipped_events": 2,
       "original_filename": "session.v3.jsonl.zstd"
     },
     "stats": {
       "turn_count": 4,
       "message_count": 9,
       "event_count": 128,
       "skipped_events": 2,
       "has_reasoning": true,
       "has_tool_output": true
     },
     "turns": [
       {
         "turn": 1,
         "messages": [
           { "role": "user", "text": "..." },
           {
             "role": "assistant",
             "text": "...",
             "reasoning": "...",
             "tool_calls": [{ "id": "call_1", "name": "read_file", "summary": "read_file(path=...)" }]
           },
           {
             "role": "tool",
             "tool_call_id": "call_1",
             "tool_name": "read_file",
             "is_error": false,
             "summary": "成功 · 124 字符",
             "output": "..."
           }
         ]
       }
     ],
     "default_markdown": "# 排查 Cloudflare Tunnel 与 PostgreSQL 连接超时\n\n..."
   }
   ```
6. **Markdown 渲染规范（`render_dsh_markdown`）**：
   - 顶层标题 `# {title}` + 简短元信息行（模型、轮次、时间）。
   - 每个 Turn 输出 `## Turn {n}`：
     - `### User` + 用户正文
     - `### Assistant`：
       - 若 `include_reasoning=True` 且存在 `reasoning`，输出 `> **思考过程**\n> ...`（或 `<details><summary>思考过程</summary>...</details>`）
       - 助手正文
       - 若存在 `tool_calls`：默认输出精简工具调用列表（`- \`tool_name\`：参数摘要`）
     - 工具结果（`role == "tool"`）：
       - `include_tool_output=False`（默认）：仅附带一行精简状态摘要（如 `- 工具结果 \`read_file\`（成功）：前 180 字预览…`）
       - `include_tool_output=True`：输出完整工具输出代码块（` ```text\n...\n``` `）

### 3.3 Web HTTP 接口（`web_app.py`）

两条接口均遵循 Web 端统一安全规范：`origin_allowed(request)`（失败 `403`）+ `require_active_user(request)`（失败 `401`/`503`）+ `NO_STORE_HEADERS`。

1. **`POST /api/dsh/parse`**（`max_body_size = 21 * 1024 * 1024`）
   - 解析 `multipart/form-data` 中的 `file`（`UploadFile`）。
   - 校验文件名后缀为 `.zstd`/`.zst` 且非空，读取字节（超过 `20 MiB` 返回 `413`）。
   - 在 `run_in_threadpool` 中调用 `parse_dsh_zstd(raw_bytes, filename=file.filename)`。
   - 错误映射：`DshPayloadTooLargeError` → `413`，`DshParseError` → `400`。
   - 成功返回 `200` 及 `result.to_dict()`。

2. **`POST /api/dsh/confirm`**（`max_body_size = MAX_FILE_SIZE + 1024 * 1024`）
   - 接收 JSON：
     - `source_key`（必填，去空 1–255 字符，禁止控制字符）
     - `title`（必填，去空 1–200 字符）
     - `content`（必填，非空 UTF-8 字符串，禁止 `\x00`，编码后 `<= 10 MiB`）
     - `folder_id`（可选 UUID 或 `null`）
     - `tags`（可选 `list[str]`，默认 `["dsh"]`，每项 1–50 字符，去重最多 50 个）
     - `metadata`（可选 dict，强制确保 `metadata["provider"] = "dsh"`，序列化后 `<= 32 KiB`）
     - `source_modified_at`（可选 ISO-8601 时间戳）
     - `auto_process`（可选 bool，默认 `True`）
   - 执行流程：
     1. 调用 `upsert_source_document(settings, user_id, source_type="conversation", media_type="text/markdown", ...)`。
        - 异常处理：`FolderNotFoundError` → `404`；`SourceDocumentDeletedError` → `409`（`code: "document_deleted"`）；`ValueError` → `400`；`PsycopgError` → `503`。
     2. 若 `auto_process=True` 且 `not result["is_published"]`：
        - 在 `run_in_threadpool` 调用 `process_version(settings, user_id, UUID(result["version_id"]))`。
        - 若切块处理抛出异常，记录日志并将 `processed = False`、`process_error = "文档已保存，但自动处理入库失败，请前往详情页手动重试"`，**不回滚已保存文档**。
     3. 若 `auto_process=False` 或版本已发布：`processed = result["is_published"]`。
   - 响应状态码：`201`（`created_document=True`）或 `200`（复用/更新），返回：
     ```json
     {
       "document_id": "...",
       "version_id": "...",
       "version_no": 1,
       "raw_sha256": "...",
       "source_type": "conversation",
       "source_key": "dsh:...",
       "created_document": true,
       "created_version": true,
       "is_published": true,
       "processed": true,
       "chunk_count": 12,
       "process_error": null
     }
     ```

---

## 4. 前端设计

### 4.1 纯函数与渲染模块 `frontend/src/data/dshImport.js`
- `MAX_DSH_COMPRESSED_BYTES = 20 * 1024 * 1024`
- `MAX_DSH_MARKDOWN_BYTES = 10 * 1024 * 1024`
- `validateDshFile(file)`：校验 `.zstd` / `.zst` 后缀与压缩体积。
- `renderDshMarkdown(parsed, { title, includeReasoning, includeToolOutput })`：与后端一致的 Markdown 拼装函数，返回 `{ markdown, byteSize, exceedsLimit }`。
- `parseTagInput(raw)`：按逗号/中文逗号/换行切分标签，去空去重，校验单标签 `<= 50` 字符与总数 `<= 50`。

### 4.2 导入预览抽屉 `frontend/src/components/DshImportOverlay.vue`
- **Props**：`folderId`（当前目录 UUID 或 `null`）、`folderLabel`（当前目录展示名，默认 `根目录`）。
- **Emits**：`close`、`imported(result)`。
- **状态机**：
  1. `idle / parsing`：文件选择区（`accept=".zstd,.zst"`）+ 错误提示 + 解析按钮/自动解析。
  2. `preview / confirming`：
     - **摘要条**：模型名、轮次数、消息数、跳过事件数（>0 时高亮提示）、预计 Markdown 字节数、`重新选择文件` 按钮。
     - **表单区**：标题输入（必填）、标签输入（默认 `dsh`）、目标目录只读提示。
     - **选项区**：
       - `includeReasoning`（默认 `false`，`!stats.has_reasoning` 时禁用并提示无思考过程）
       - `includeToolOutput`（默认 `false`，`!stats.has_tool_output` 时禁用并提示无工具输出）
       - `autoProcess`（默认 `true`，「上传后立即处理入库（切块索引）」）
     - **双视图预览区**：切换「结构化对话」与「Markdown 原文」；结构化视图按 Turn 渲染用户/助手消息及可展开的思考过程与工具结果。
     - **体积超限保护**：当 `exceedsLimit` 为真时显示明确告警并禁用「确认上传」按钮。
     - **401 处理**：接口返回 `401` 时跳转 `/login`。
- **样式**：在 `frontend/src/workspace.css` 补充 `.dsh-import-*` 样式，保持与现有森林绿/浅灰工作区视觉统一，并适配移动端窄屏。

### 4.3 `frontend/src/views/LibraryView.vue` 集成
- 顶部操作区在「上传资料」旁新增「导入 DSH 会话」按钮（`NButton`）。
- 点击打开 `<DshImportOverlay v-if="dshImportOpen" :folder-id="currentFolder" :folder-label="currentFolderLabel" @close="dshImportOpen = false" @imported="onDshImported" />`。
- `onDshImported(result)`：关闭抽屉、刷新当前目录列表、显示包含结果摘要（新建/更新/复用、已处理片段数或处理失败提醒）与直达 `/documents/:id` 链接的提示条。

---

## 5. 测试与验证计划

1. **`tests/test_dsh_parser.py`**：
   - v1 与 v3 `.zstd` 会话解压清洗、噪音（`plugin`/`tool`）过滤、`\x00` 与 `\u0000` 清除、坏事件跳过计数；
   - 压缩包超限、解压后超限（zip bomb 防护）、损坏 zstd、空会话报错；
   - 确定性 `source_key`（有 `session_id` / 无 `session_id`）及三种选项组合下的 Markdown 渲染。
2. **`tests/test_web_dsh_api.py`**：
   - `/api/dsh/parse` 与 `/api/dsh/confirm` 的 401/403/400/413/409 鉴权与边界校验；
   - 确认上传新建文档 + 自动 `process_version`、关闭 `auto_process` 仅保存版本、同会话幂等复用/更新、入库成功但切块失败的优雅降级。
3. **`frontend/tests/dsh-import.test.mjs`**：
   - `dshImport.js` 纯函数测试（文件校验、标签解析、选项切换重渲染与 10 MiB 截断检测）；
   - `DshImportOverlay.vue` 交互测试（上传解析 → 切换思考过程/完整工具输出 → 切换结构化/Markdown 视图 → 修改标题标签 → 确认上传 → 409/401/500 错误展示）；
   - `LibraryView.vue` 按钮与导入回调联动测试。
