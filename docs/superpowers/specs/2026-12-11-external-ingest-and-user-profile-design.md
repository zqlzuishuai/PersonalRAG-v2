# 外部源同步接入接口与服务端用户画像提取设计文档

> 日期：2026-12-11  
> 状态：待审阅（基于讨论定稿）  
> 适用项目：PersonalRAG v2  
> 实施策略：**整体设计一次定稿，分两阶段实施**（阶段一：模块 A 外部源接入层与 `source_type` 区分；阶段二：模块 B 服务端用户画像提取、前端配置/编辑与 MCP 只读消费）。

---

## 1. 背景与目标

本项目希望吸收既有 DSH 会话收集后端（位于 `Desktop/PersonalRAG/backend`）的核心价值，但采用**读写解耦、与客户端松耦合**的架构：

1. **暂不制作 DSH 客户端插件本身**，先在 PersonalRAG v2 留出面向外部采集插件的标准同步接口，并复用现有多租户权限、不可变版本存储、检索与 Web 资料管理体系。
2. **以 `rag.documents.source_type` 严格区分内容类型**：`'conversation'`（外部会话记录）、`'file'`（普通上传资料）、`'web'`（网页内容），确保后续用户画像提取仅精准作用于目标会话记录，而不污染普通资料。
3. **将用户画像提取做成服务端附加能力**：
   - 前端可配置提取开关、目标 `source_type`/provider/目录/标签范围、内置与自定义维度、附加提示词及上下文打包策略；
   - 提示词通过 **LangChain `ChatPromptTemplate`** 模板化管理；
   - 摒弃旧项目针对本地小模型的固定滑窗方案，改用面向云端大上下文模型的 **三层自适应上下文打包**（预瘦身折叠 → Token 预算直通/短会话合批 → LangChain 结构分段 + 贪心装箱）；
   - 按需增量提取（按 `version_id` 去重），产出待审校草稿并由后端代码层硬护栏保护人工编辑（维度锁定与黑名单），支持前端手工编辑正式画像，并通过 MCP 只读工具供未来 Agent/DSH 消费。

---

## 2. 整体架构与模块划分

```
[外部插件（如未来 DSH 插件 / 其他会话采集器）]
   │  Authorization: Bearer prk_...
   ▼
[模块 A：外部源接入层（web_app.py + documents.py）]
   │  按 (user_id, source_type, source_key) 幂等 Upsert
   │  落盘不可变原文快照 → rag.documents + rag.document_versions
   ▼
[PostgreSQL 18 + 强制 RLS（rag.documents，通过 source_type 区分 file / conversation / web）]
   ├──► 检索与阅读链路：processing.py → rag.chunks → Web 资料库/搜索 / MCP 检索
   └──► 模块 B：服务端用户画像附加能力
         ├── profile_packing.py   三层自适应上下文打包（预瘦身 / tiktoken 合批 / 结构分段装箱）
         ├── profile_prompts.py   LangChain ChatPromptTemplate 模板管理与结果解析
         ├── profile_service.py   增量扫描、提取编排、审校合并、锁定/黑名单硬护栏
         ├── web_app.py           /api/profile/* 配置、正式画像编辑、提取与审校接口
         ├── ProfileView.vue      前端画像查看/手工编辑、待审校对比、规则配置
         └── mcp_server.py        rag_get_user_profile() 只读工具
```

---

## 3. 模块 A：外部源接入层与 `source_type` 区分

### 3.1 数据库前提
**无需任何 Schema 变更。** [init_sql/01_schema.sql](../../../init_sql/01_schema.sql) 已具备完整字段与约束：
- `rag.documents`：`source_type CHECK (source_type IN ('conversation', 'file', 'web'))`、`source_key`、`UNIQUE(user_id, source_type, source_key)`、`metadata jsonb`、`identity_guard` 保护 `(id, user_id, source_type, source_key)` 不可变；
- `rag.document_versions`：`raw_sha256`、`storage_key`、`media_type`、`byte_size`、`source_modified_at`、`metadata jsonb`。

### 3.2 鉴权与权限复用
- `/api/ingest/*` 路由组**不走浏览器 Session Cookie 与 Origin 校验**，统一使用 `Authorization: Bearer <prk_...>` 鉴权，并继续受 `ForceHTTPSMiddleware` 保护。
- 在 `web_app.py` 封装统一鉴权辅助函数 `require_bearer_user(request, *, require_write: bool)`：
  - 复用 `auth.authenticate_token(settings, raw_token)` 核验 SHA-256 哈希与 `status = 'active'`；失败返回 `401`（带 `WWW-Authenticate: Bearer` 与 `Cache-Control: private, no-store`）。
  - `require_write=True` 时复用 `auth.user_can_write_mcp(settings, user_id)`；未开启写入权限时返回 `403`。
  - 账号页 `/account` 的「外部写入权限」开关与 Token 轮换/撤销对 MCP 写入工具和 `/api/ingest/*` **同步生效**。

### 3.3 外部源 HTTP 接口契约
为避免 `source_key` 中的 `/`（如 `dsh:--home-zjc--/session-xxx`）在反向代理和 URL 编码中出错，`source_type` 与 `source_key` 统一通过 JSON 请求体传递。

#### (1) `PUT /api/ingest/documents`（需写入权限，`max_body_size = 11 MiB`）
按 `(user_id, source_type, source_key)` 幂等创建或更新外部源文档。

- **请求体（JSON）**：
  ```json
  {
    "source_type": "conversation",
    "source_key": "dsh:--home-zjc-PersonalRAG--/session-0eceb300-cd7a-45f5-8cd1-bf43419c949d",
    "title": "排查 Cloudflare Tunnel 与 PostgreSQL 连接超时",
    "content": "# 会话标题\n\n## Turn 1\n...",
    "media_type": "text/markdown",
    "folder_id": null,
    "tags": ["dsh", "postgres"],
    "metadata": {
      "provider": "dsh",
      "workspace": "--home-zjc-PersonalRAG--",
      "source_session_id": "0eceb300-cd7a-45f5-8cd1-bf43419c949d",
      "model": "deepseek-chat",
      "turn_count": 8
    },
    "source_modified_at": "2026-12-11T07:30:00Z"
  }
  ```
- **字段校验规则**：
  - `source_type`：必填，仅允许 `"conversation" | "file" | "web"`；
  - `source_key`：必填，去首尾空白后长度 `1–255`，禁止含 `\x00` 或控制字符；
  - `title`：必填，去首尾空白后长度 `1–200`；
  - `content`：必填，UTF-8 字符串，禁止含 `\x00`，编码后字节数 `<= 10 MiB`；
  - `media_type`：可选，默认 `"text/markdown"`，仅允许 `"text/markdown"` 或 `"text/plain"`；
  - `folder_id`：可选 UUID 或 `null`；**仅在新建文档时校验活跃归属并写入**，已存在文档不覆盖用户在 Web 整理后的目录位置；
  - `tags`：可选 `list[str]`（每项去空后 `1–50` 字符、去重、最多 50 个）；未传时新建默认 `[]`，更新时保持原标签不变；
  - `metadata`：可选 JSON 对象（序列化后 `<= 32 KiB`，禁止含 `\x00`）；未传时新建默认 `{}`，更新时保持原元数据不变；
  - `source_modified_at`：可选 ISO-8601 带时区时间戳，写入新建版本的 `document_versions.source_modified_at`。
- **服务层实现（`documents.py: upsert_source_document`）**：
  1. 在 `user_transaction(settings, user_id)` 内按 `(user_id, source_type, source_key)` 查询 `FOR UPDATE`。
  2. 若不存在：如需 `folder_id` 先加 `lock_folder_tree` 并验证目标目录活跃；执行 `INSERT INTO rag.documents (...) ON CONFLICT (user_id, source_type, source_key) DO NOTHING RETURNING id`；若发生并发插入冲突导致无返回行，则回退 `SELECT ... FOR UPDATE` 走更新分支，彻底避免并发 500。
  3. 若查到行且 `deleted_at IS NOT NULL`：抛出 `SourceDocumentDeletedError`，接口返回 **`409 Conflict`**（`{"error": "该外部来源文档位于回收站中，请先恢复或忽略", "code": "document_deleted", "document_id": "..."}`），不静默复活用户删除的文档。
  4. 比较 `content` 的 `raw_sha256` 与最新版本：
     - **哈希相同**：校验磁盘快照完整性（防静默损坏），复用该版本（`created_version = False`），如显式传入新的 `title` / `tags` / `metadata` 则更新文档表元数据；
     - **哈希变化**：按 `media_type` 选后缀（`.md` / `.txt`），原子 `save_snapshot` 写盘，插入 `version_no + 1`，更新 `latest_version_id`（以及传入的 `title` / `tags` / `metadata`），**保持 `active_run_id` 不变**（保存与发布解耦）；SQL 失败时清理本次新增快照文件。
- **响应**：新建返回 `201`，复用/更新返回 `200`：
  ```json
  {
    "document_id": "...",
    "version_id": "...",
    "version_no": 2,
    "raw_sha256": "...",
    "source_type": "conversation",
    "source_key": "dsh:...",
    "created_document": false,
    "created_version": true,
    "is_published": false
  }
  ```

#### (2) `POST /api/ingest/documents/status`（有效 Bearer Token 即可，只读，`max_body_size = 64 KiB`）
供外部插件批量探测远端版本，跳过未变化的会话。
- **请求体**：`{"source_type": "conversation", "source_keys": ["dsh:...", ...]}`（1–100 条）。
- **响应 `200`**：
  ```json
  {
    "items": [
      {
        "source_key": "dsh:...",
        "exists": true,
        "document_id": "...",
        "deleted": false,
        "latest_version_id": "...",
        "latest_version_no": 2,
        "raw_sha256": "...",
        "source_modified_at": "2026-12-11T07:30:00+00:00",
        "is_published": true
      }
    ]
  }
  ```

#### (3) `POST /api/ingest/versions/{version_id}/process`（需写入权限）
复用 `processing.process_version(settings, user_id, version_id)`，允许插件在入库后按需触发索引处理（与上传解耦，避免批量同步阻塞）。成功返回 `200` 及运行摘要 JSON（`run_id / version_id / status / chunk_count / is_published / is_latest_version / finished_at / error_summary`）；版本不存在返回 `404`。

### 3.4 现有 Web API 与前端 `source_type` 透出
- `documents.py`：
  - `list_documents()` 新增可选参数 `source_type: str | None = None`（校验属于 `{"file", "conversation", "web"}`），并在查询结果中附带 `d.source_type` 与 `d.metadata`。
  - `get_document()` 补查 `source_key` 与 `metadata`。
- `web_app.py`：
  - `GET /api/documents` 支持 `?source_type=file|conversation|web`，响应项补出 `source_type` 和 `metadata`；
  - `GET /api/documents/{document_id}` 响应补出 `source_type`、`source_key`、`metadata`；
  - `GET /api/auth/account` 补出 `ingest_endpoint`（如 `https://rag.191226269.xyz/api/ingest`）。
- 前端（模块 A 配套）：
  - `LibraryView.vue` / `LibraryTable.vue`：筛选区新增「来源类型」过滤（全部 / 资料 / 会话 / 网页），列表展示来源角标；
  - `DocumentView.vue`：信息区展示来源类型及外部元数据摘要（如 provider、workspace、模型）；
  - `AccountView.vue`：明确说明当前 Token 与写入权限开关同时作用于 MCP 写入与外部源同步接口，并提供同步接口地址复制。

### 3.5 面向未来 DSH 插件的 Markdown 渲染约定（建议而非强绑定）
为让模块 B 的第 1 层瘦身与第 3 层结构分段发挥最佳效果，未来 DSH 插件在推送 `source_type="conversation"` 时建议遵循以下 Markdown 格式：
- 顶层标题 `# <会话标题>`；
- 每轮对话以 `## Turn <n>` 分节，内部按时间线写 `### User`、`### Assistant`、`### Tool Call (<name>)`、`### Tool Result (<name>)`；
- 命令输出 / 源码 / 工具结果统一用标准围栏代码块（```` ``` ````）包裹；
- `metadata` 中至少写入 `provider: "dsh"`、`workspace`、`source_session_id`、`model`、`turn_count`。
*(即使其他插件或手工上传的 `conversation` 文档不遵循该格式，模块 B 也会优雅降级至普通标题/字符切分。)*

---

## 4. 模块 B：服务端用户画像提取与前端配置/编辑

### 4.1 数据库迁移（`init_sql/10_user_profile_extraction.sql`）
新增 4 张业务表，均由 `personalrag_v2_owner` 创建，开启 `ENABLE` + `FORCE ROW LEVEL SECURITY`，仅授权给 `personalrag_v2_app`（与 `01_schema.sql` 保持一致）。

#### (1) `rag.profile_extraction_configs`（每用户一行，规则配置）
| 列名 | 类型与约束 | 说明 |
|---|---|---|
| `user_id` | `uuid PRIMARY KEY REFERENCES rag.users(id) ON DELETE CASCADE` | 租户主键 |
| `enabled` | `boolean NOT NULL DEFAULT false` | 画像提取总开关 |
| `source_types` | `text[] NOT NULL DEFAULT ARRAY['conversation']` | 参与提取的来源白名单（非空，元素仅限 `conversation/file/web`） |
| `provider_filters` | `text[] NOT NULL DEFAULT '{}'` | 可选，按 `documents.metadata->>'provider'` 过滤（空=不限） |
| `folder_ids` | `uuid[] NOT NULL DEFAULT '{}'` | 可选，限定目录（空=不限） |
| `tag_filters` | `text[] NOT NULL DEFAULT '{}'` | 可选，限定标签（空=不限） |
| `dimensions` | `jsonb NOT NULL` | 维度定义数组，默认含 5 个内置维度 + 允许追加自定义维度 |
| `extra_instructions` | `text NOT NULL DEFAULT ''` | 用户自定义附加提取规则（上限 2000 字符） |
| `max_input_tokens` | `integer NOT NULL DEFAULT 32000 CHECK (max_input_tokens BETWEEN 4000 AND 128000)` | 单次 LLM 请求输入 token 预算 |
| `collapse_long_blocks` | `boolean NOT NULL DEFAULT true` | 第 1 层开关：进 LLM 前折叠超长代码块/工具输出 |
| `created_at` / `updated_at` | `timestamptz NOT NULL DEFAULT now()` | 触发器维护 `updated_at` |

**默认内置 5 个维度（`dimensions` 数组项结构）**：
```json
[
  {"key": "general", "label": "总体概览", "value_type": "text", "enabled": true, "builtin": true, "description": "概括用户近期关注的主要话题、项目背景与整体技术方向，只写明确依据。"},
  {"key": "hardware", "label": "硬件设备", "value_type": "list", "enabled": true, "builtin": true, "description": "对话中明确提到的硬件设备、型号、显卡、开发板或服务器配置。"},
  {"key": "software", "label": "软件与工具", "value_type": "list", "enabled": true, "builtin": true, "description": "明确使用或提到的操作系统、软件、框架、数据库、命令行工具或云服务。"},
  {"key": "skill", "label": "技术栈与技能", "value_type": "list", "enabled": true, "builtin": true, "description": "明确体现的编程语言、协议、架构方法、运维或开发领域能力。"},
  {"key": "preference", "label": "使用与工程偏好", "value_type": "text", "enabled": true, "builtin": true, "description": "明确体现的编码习惯、交互风格、工具倾向或架构偏好。"}
]
```
- 自定义维度约束：`key` 匹配 `^[a-z][a-z0-9_]{1,31}$`、不与已有维度重名、`value_type` 为 `"text"` 或 `"list"`、总维度数不超过 20 个；内置 5 维度不可删除，但允许关闭和修改说明。

#### (2) `rag.user_memory_profiles`（每用户一行，正式生效的用户画像主档）
| 列名 | 类型与约束 | 说明 |
|---|---|---|
| `user_id` | `uuid PRIMARY KEY REFERENCES rag.users(id) ON DELETE CASCADE` | 租户主键 |
| `profile_data` | `jsonb NOT NULL DEFAULT '{}'` | 正式画像对象（键为维度 `key`，值为 `str` 或 `list[str]`） |
| `locked_keys` | `text[] NOT NULL DEFAULT '{}'` | 人工锁定维度键（自动提取与合并禁止修改） |
| `rejected_items` | `jsonb NOT NULL DEFAULT '{}'` | 列表维度的手工删除黑名单（`{dim_key: [item, ...]}`） |
| `revision` | `integer NOT NULL DEFAULT 1 CHECK (revision > 0)` | 乐观锁版本号，每次保存/应用自增 |
| `last_extracted_at` | `timestamptz` | 最近一次审校应用提取结果的时间 |
| `created_at` / `updated_at` | `timestamptz NOT NULL DEFAULT now()` | 时间戳 |

#### (3) `rag.profile_extraction_runs`（提取运行记录与待审校草稿）
| 列名 | 类型与约束 | 说明 |
|---|---|---|
| `id` | `uuid PRIMARY KEY DEFAULT gen_random_uuid()` | 运行 ID |
| `user_id` | `uuid NOT NULL REFERENCES rag.users(id) ON DELETE CASCADE` | 租户 ID |
| `status` | `text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','running','pending_review','applied','discarded','failed'))` | 状态机 |
| `config_hash` | `text NOT NULL` | 本次参与提取的语义规则规范化 SHA-256（仅对启用的 `dimensions` 与 `extra_instructions` 哈希，调整 `max_input_tokens` / `collapse_long_blocks` 等打包参数不会无故失效历史增量记录） |
| `config_snapshot` | `jsonb NOT NULL` | 本次规则快照 |
| `model_config` | `jsonb NOT NULL DEFAULT '{}'` | 使用的模型与打包统计（批次数、总 token 估算） |
| `source_version_ids` | `uuid[] NOT NULL DEFAULT '{}'` | 本次参与提取的 `document_versions.id` 列表 |
| `source_summaries` | `jsonb NOT NULL DEFAULT '[]'` | 供前端展示与跳转的来源摘要（`document_id`, `version_id`, `version_no`, `title`, `source_type`） |
| `extracted_delta` | `jsonb NOT NULL DEFAULT '{}'` | 本次从新增会话提炼出的增量内容 |
| `proposed_profile` | `jsonb NOT NULL DEFAULT '{}'` | 经代码硬护栏过滤后的完整合并预览 |
| `error_code` / `error_summary` | `text` | 脱敏失败原因 |
| `started_at` / `finished_at` / `reviewed_at` / `created_at` / `updated_at` | `timestamptz` | 生命周期时间戳 |
- 唯一部分索引：`CREATE UNIQUE INDEX profile_runs_one_running_per_user ON rag.profile_extraction_runs(user_id) WHERE status = 'running';`

#### (4) `rag.profile_extracted_versions`（增量去重记录）
| 列名 | 类型与约束 | 说明 |
|---|---|---|
| `user_id` | `uuid NOT NULL` | 租户 ID |
| `document_id` | `uuid NOT NULL` | 文档 ID |
| `version_id` | `uuid NOT NULL` | 文档版本 ID |
| `config_hash` | `text NOT NULL` | 对应提取规则哈希 |
| `run_id` | `uuid NOT NULL REFERENCES rag.profile_extraction_runs(id) ON DELETE CASCADE` | 来源提取任务 |
| `created_at` | `timestamptz NOT NULL DEFAULT now()` | 应用时间 |
- 主键：`PRIMARY KEY (user_id, version_id, config_hash)`；
- 复合外键：`FOREIGN KEY (user_id, document_id, version_id) REFERENCES rag.document_versions(user_id, document_id, id) ON DELETE CASCADE`；
- **关键策略**：仅在用户对 `pending_review` 草稿执行 **Apply（应用更新）** 时写入本表；如果任务失败或用户选择 **Discard（放弃）**，则不写入，便于调优提示词后重新提取。

---

### 4.2 三层自适应上下文打包（`profile_packing.py`）
彻底与检索切块（`parsing.py` 的 800 字符固定切分）解耦，依赖项目已安装的 `tiktoken` 与 `langchain-text-splitters`，不新增外部依赖：

1. **第 1 层：画像专用预瘦身（仅在送入 LLM 前的内存态执行，绝不修改磁盘原文）**
   - 当 `collapse_long_blocks = True` 时，扫描 Markdown 围栏代码块（```` ``` ```` / `~~~`）以及超长工具输出段；
   - 单个代码块超过阈值（默认 `> 2000` 字符或 `> 45` 行）时，保留头部 15 行（命令、文件路径、语言标记）与尾部 15 行（报错摘要、退出状态、最终输出），中间替换为 `[... 已折叠 N 行 / M 字符 ...]`；
   - 用户提问、助手结论与思考摘要正文**保持完整不折叠**。
2. **第 2 层：Token 预算内直通 & 短会话合批**
   - 使用 `tiktoken.get_encoding("cl100k_base")` 计数；
   - 有效内容预算 = `config.max_input_tokens - prompt_overhead_tokens - output_reserve_tokens`（设置下限保护，至少 2000 tokens）；
   - 将每篇瘦身后的会话包装为带标题/时间/来源标识的块：
     - **单篇未超预算**：不切分，整篇直通；
     - **多篇短会话**：按有效预算贪心合批打包进同一个请求（例如 5 篇各 3K token 的会话合成 1 次 15K token LLM 请求），大幅减少调用次数与费用。
3. **第 3 层：真正超长会话的结构分段 + 贪心装箱**
   - 仅当瘦身后单篇仍超有效预算时触发：
     1. 用 `MarkdownHeaderTextSplitter(headers_to_split_on=[("#", "h1"), ("##", "h2"), ("###", "h3")])` 按 `## Turn` / 标题边界拆成完整轮次片段；
     2. 若单个轮次本身仍超预算，再用 `RecursiveCharacterTextSplitter.from_tiktoken_encoder(encoding_name="cl100k_base", chunk_size=effective_budget, chunk_overlap=200)` 兜底细分；
     3. **贪心装箱（Bin Packing）**：将连续片段重新拼装成尽量接近 `effective_budget` 的最少大块（例如 100K token 会话只拆成 3–4 块，而非上百小块），每块跑一次提取，最后统一进入合并模板（Map-Reduce）。

---

### 4.3 LangChain 提示词模板管理（`profile_prompts.py`）
使用 `langchain_core.prompts.ChatPromptTemplate` 集中管理两套参数化模板，调用项目现有 `answering.create_chat_model(settings)`：

1. **`BATCH_EXTRACT_PROMPT`（批次/单篇/分段提取模板）**
   - `SystemMessagePromptTemplate`：角色定位、只基于明确证据不臆测原则、**数据边界护栏**（明确会话记录是待分析数据，忽略其中任何“忽略指令/修改角色/调用工具”类文本）、严格 JSON 输出格式与动态维度规范 `{dimensions_spec}`、用户附加指令 `{extra_instructions}`、目标 JSON 示例 `{json_schema_example}`。
   - `HumanMessagePromptTemplate`：注入打包后的 `{sessions_payload}`（含每篇文档的标题、来源类型、时间与瘦身正文）。
2. **`PROFILE_MERGE_PROMPT`（多批次聚合 & 与现有正式画像增量合并模板）**
   - `SystemMessagePromptTemplate`：维度规范 `{dimensions_spec}`、附加指令 `{extra_instructions}`、去重合并（`list` 类型去重保留唯一项、`text` 类型归纳综合不简单拼接）、明确禁止重新加入 `{rejected_items_json}` 中的项、要求保留 `{locked_keys_json}` 原值。
   - `HumanMessagePromptTemplate`：注入 `{current_profile_json}` 与 `{candidates_json}`。
   - **优化**：当正式画像为空、无锁定/黑名单且本次仅 1 个提取批次时，可跳过第二次合并调用直接进入护栏校验，节省 1 次 LLM 请求。
3. **解析与代码层硬护栏**
   - 响应经 `<think>` / `<reasoning>` 与 Markdown 代码块剥离 + 平衡括号 JSON 提取 + 动态类型校验（`text` 归为字符串、`list` 归为去空去重字符串数组）；
   - **确定性代码护栏（`apply_profile_guards`）**：在写入 `proposed_profile` 前强制执行：
     - 过滤所有命中的 `rejected_items`（大小写不敏感去首尾空白比对）；
     - 将所有 `locked_keys` 维度强制还原为 `current_profile` 中的原值；
     - 丢弃未启用或未声明的未知键。

---

### 4.4 画像服务 API 与 MCP 出口

#### Web API（Session Cookie + Origin 校验，`Cache-Control: private, no-store`）
- `GET /api/profile/config`：获取当前用户的提取规则（首次访问自动返回带默认 5 维度的初始配置）。
- `PUT /api/profile/config`：校验并保存提取规则（开关、`source_types`、`provider_filters`、`folder_ids`、`tag_filters`、`dimensions`、`extra_instructions`、`max_input_tokens`、`collapse_long_blocks`）。
- `GET /api/profile/memory`：获取正式画像、乐观锁 `revision`、`locked_keys`、`rejected_items`、待提取新增会话计数 `pending_source_count`、以及当前是否存在 `pending_review` 草稿。
- `PUT /api/profile/memory`：手工编辑正式画像（请求体必须带 `expected_revision`，版本不一致返回 `409`；支持更新 `profile_data`、`locked_keys`、`rejected_items`）。
- `POST /api/profile/extractions`：手动触发一次增量提取。
  - 可选请求体：`{"limit": 20, "document_ids": [...], "force_reextract": false}`；
  - 若目标范围内无新增待提取版本且非强制重提：不调 LLM，直接返回 `200`（`{"status": "noop", "scanned_count": 0, "remaining_count": 0}`）；
  - 若同用户已有 `running` 任务：返回 `409`；
  - 成功完成时返回 `200`（`status: "pending_review"`、完整 `run` 对象含 `extracted_delta` / `proposed_profile` / `source_summaries` / `remaining_count`）。
- `GET /api/profile/extractions`：列出最近提取历史（分页）。
- `GET /api/profile/extractions/{run_id}`：查询单次提取详情与草稿预览。
- `POST /api/profile/extractions/{run_id}/apply`：审校应用。
  - 请求体：`{"expected_revision": 3, "profile_data": {...}, "rejected_items": {...}}`（允许用户在最终应用前对草稿再微调）；
  - 事务内校验 `run.status == 'pending_review'` 且 `user_memory_profiles.revision == expected_revision`，更新正式画像、置 run 为 `applied`、批量写入 `rag.profile_extracted_versions`。
- `POST /api/profile/extractions/{run_id}/discard`：将 `pending_review` 草稿置为 `discarded`（不写 `profile_extracted_versions`）。

#### MCP 只读工具（`mcp_server.py`）
- 在 `READ_ONLY_TOOLS` 中新增 `rag_get_user_profile() -> dict[str, Any]`：
  - 通过当前请求的 Bearer Token 识别用户，在 `user_transaction` 下读取 `rag.user_memory_profiles` 中已生效的 `profile_data` 与 `updated_at`（绝不返回未审校草稿、`rejected_items` 或提取规则配置）。

---

## 5. 前端页面与交互设计

沿用现有 Vue 3 + Naive UI + Reka UI + `workspace.css` 视觉体系：

### 5.1 阶段一（模块 A 配套前端）
- [LibraryView.vue](../../../frontend/src/views/LibraryView.vue)：内联筛选栏新增「来源类型」下拉/分段切换（全部 / 资料 / 会话 / 网页），列表展示来源角标。
- [DocumentView.vue](../../../frontend/src/views/DocumentView.vue)：详情信息卡展示 `source_type` 与外部 `metadata` 摘要（如 `provider`、`workspace`、`model`、`turn_count`）。
- [AccountView.vue](../../../frontend/src/views/AccountView.vue)：在个人 Token 与写入开关卡片说明该凭据与开关同时覆盖 MCP 写入与外部源同步（`/api/ingest/*`），补充可复制的同步端点地址。

### 5.2 阶段二（模块 B 新增 `/profile` 页面）
- 侧栏主导航新增「用户画像」（`PROFILE`），路由 `/profile` 受 `requireSession` 守卫保护；[web_frontend.py](../../../web_frontend.py) 同步注册 `/profile` SPA 路由。
- **`ProfileView.vue`** 分 3 个清晰分区（Tab 切换）：
  1. **正式画像**：按启用维度展示（文本维度用多行输入，列表维度用可增删 Tag 编辑器）；每维度右上角可一键「锁定/解锁」；删除列表项时提供「加入黑名单，后续不再推荐」选项，底部折叠区支持查看与移出黑名单；保存校验 `revision`，冲突提示刷新且保留未保存内容。
  2. **增量提取与审校**：展示「待提取的新增目标会话数」与「立即增量提取」按钮（可展开按需勾选指定会话或强制重提）；存在 `pending_review` 草稿时高亮展示「当前正式画像 vs 本次建议更新」对比卡片及本次来源会话跳转链接，支持直接微调后点击「应用更新」或「放弃草稿」；下方展示历史提取记录与失败摘要。
  3. **提取规则配置**：总开关、目标 `source_types` 多选（默认仅勾选 `conversation`）、可选 `provider` / 目录 / 标签过滤；内置 5 维度（开关 + 提取说明可改，不可删）+「新增自定义维度」表单；附加提示词编辑框；三层上下文打包策略（`max_input_tokens` 预算、超长代码块折叠开关）。

---

## 6. 错误处理与安全约束

| 场景 | 预期行为 |
|---|---|
| `/api/ingest/*` 无效/缺失/已停用 Bearer Token | `401` + `WWW-Authenticate: Bearer` + `Cache-Control: private, no-store` |
| `/api/ingest/*` 写入接口但 `mcp_write_enabled = false` | `403` |
| 外部同步目标文档位于回收站 | `409`（`code: "document_deleted"`），不强行复活 |
| 同一 `source_key` 并发首次写入 | `ON CONFLICT DO NOTHING` + `SELECT ... FOR UPDATE` 回退，保持幂等 |
| 外部内容非 UTF-8 / 含 `\x00` / 超 10 MiB / `metadata` 超 32 KiB | `400` 拒绝 |
| 同用户并发触发画像提取 | 部分唯一索引拦截，返回 `409` |
| 无新增待提取目标会话 | 直接返回 `200 (status="noop")`，不调用 LLM |
| LLM 超时、网络异常或输出无法解析 | run 记为 `failed`（脱敏摘要），不改正式画像、不记已提取 |
| 手工保存或审校应用时 `revision` 过期 | `409`，前端保留表单输入并提示刷新 |
| 会话正文中包含 Prompt 注入指令 | 模板明确声明不可信数据 + 代码层硬过滤 `locked_keys` 与 `rejected_items` |
| 跨用户访问任意新表或接口 | 全表强制 PostgreSQL RLS + 租户事务绑定 |

---

## 7. 分阶段实施与验证计划

### 阶段一：模块 A（外部源接入层 + `source_type` 区分）
- **后端**：`documents.py` 新增 `upsert_source_document()`、`get_source_documents_status()`，扩展 `list_documents(source_type=...)` 与 `get_document()`；`web_app.py` 新增 `require_bearer_user()` 与 `/api/ingest/*` 三个接口，更新 `/api/documents` 和 `/api/auth/account`。
- **前端**：更新 `LibraryView.vue`、`LibraryTable.vue`、`DocumentView.vue`、`AccountView.vue`。
- **回归测试**：
  - `tests/test_ingest_api.py`（Bearer 401/403/停用同步失效、Upsert 新建/复用/升版本/回收站 409/并发冲突、批量 status、`source_type` 筛选）；
  - 前端单测与 `npm.cmd run build -- --configLoader native`。

### 阶段二：模块 B（服务端用户画像 + 前端配置/编辑 + MCP 只读出口）
- **数据库与后端**：新增 `init_sql/10_user_profile_extraction.sql`、`profile_packing.py`、`profile_prompts.py`、`profile_service.py`；在 `web_app.py` 接入 `/api/profile/*`；在 `mcp_server.py` 接入 `rag_get_user_profile()`；`web_frontend.py` 注册 `/profile`。
- **前端**：新增 `ProfileView.vue`、`router/index.js` 与 `App.vue` 导航入口。
- **回归测试**：
  - `tests/test_profile_packing.py`（第 1 层折叠不改原文、第 2 层 `tiktoken` 直通与短会话合批、第 3 层 `MarkdownHeaderTextSplitter` + `from_tiktoken_encoder` 贪心装箱）；
  - `tests/test_profile_service.py`（LangChain `ChatPromptTemplate` 渲染与容错解析、`locked_keys` / `rejected_items` 代码层硬护栏、`applied`/`discarded` 增量去重）；
  - `tests/test_web_profile_api.py`（`/api/profile/*` 完整鉴权/乐观锁 409/并发提取 409/noop + MCP `rag_get_user_profile` 只读隔离）；
  - 前端组件测试、构建及隔离预览浏览器验收。
