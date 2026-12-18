# 阶段二：模块 B（服务端用户画像提取、前端配置/编辑与 MCP 只读出口）实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在 PersonalRAG v2 落地可配置的服务器端用户画像附加能力：包含强制 RLS 的数据库迁移、三层自适应上下文打包、LangChain `ChatPromptTemplate` 提示词管理、按 `version_id` 增量提取与审校合并服务（带代码层锁定/黑名单硬护栏）、Web `/api/profile/*` 接口、MCP `rag_get_user_profile` 只读工具，以及前端 `/profile` 页面。

**Architecture:** 画像提取作为下游附加服务直接消费 `rag.documents`（默认精准筛选 `source_type = 'conversation'`，可叠加 provider/目录/标签过滤），与文档上传及检索切块彻底解耦。`profile_packing.py` 负责内存态预瘦身折叠、`tiktoken` 预算直通/短会话合批及超长会话 `MarkdownHeaderTextSplitter` + 贪心装箱；`profile_prompts.py` 用 LangChain `ChatPromptTemplate` 管理提取与合并模板并做代码层硬护栏；`profile_service.py` 编排增量扫描、审校草稿状态机与乐观锁更新；`ProfileView.vue` 提供正式画像手工编辑、待审校对比应用和提取规则配置。

**Tech Stack:** Python 3.11+、PostgreSQL 18（FORCE RLS）、psycopg 3、Starlette、`langchain-core`（`ChatPromptTemplate`）、`langchain-text-splitters`（`MarkdownHeaderTextSplitter`, `RecursiveCharacterTextSplitter`）、`tiktoken`、FastMCP/MCP、Vue 3、Naive UI、Node `node --test`、Vite 8。

## Global Constraints

- 严格遵守 [设计文档](../specs/2026-12-11-external-ingest-and-user-profile-design.md) 第 4、5.2、6、7 节约定；不引入任何新第三方依赖（`tiktoken`、`langchain-core`、`langchain-text-splitters` 已在项目依赖中）。
- 所有新增数据库表建在 `rag` schema 下，归属 `personalrag_v2_owner`，全部开启 `ENABLE` + `FORCE ROW LEVEL SECURITY`，仅授权给 `personalrag_v2_app`。
- `config_hash` 仅对语义提取规则（启用的 `dimensions` 与 `extra_instructions`）计算规范化 SHA-256；调整 `max_input_tokens` 或 `collapse_long_blocks` 不失效历史增量记录。
- `rag.profile_extracted_versions` 仅在用户对 `pending_review` 草稿执行 `apply` 后写入；`failed` 或 `discarded` 不写入，便于调优规则后重新提取。
- 人工编辑保护必须由后端代码层硬护栏兜底（强制过滤 `rejected_items`、强制保留 `locked_keys` 原值、剔除未启用/未知键），不得仅依赖 Prompt 约束。
- 第 1 层预瘦身仅在送入 LLM 前的内存态执行，绝不修改磁盘原文。
- Web `/api/profile/*` 接口统一走 Session Cookie + 写接口 `Origin` 校验，强制返回 `Cache-Control: private, no-store`；MCP `rag_get_user_profile` 仅返回已生效的 `profile_data` 与 `updated_at`，绝不暴露待审校草稿、`rejected_items` 或规则配置。
- 保留工作区已有未提交改动：新增独立文件可独立提交；触碰工作区已有未提交文件（`web_app.py`、`mcp_server.py`、`web_frontend.py`、`router/index.js`、`App.vue`）的任务保持工作区未提交并按基线差异包审查。
- Python 测试解释器：`C:\PersonalRAG-v2\.venv\Scripts\python.exe`；前端测试与构建：`npm.cmd --prefix frontend test`、`npm.cmd --prefix frontend run build -- --configLoader native`。

---

## File Structure

- Create: `init_sql/10_user_profile_extraction.sql` — 新增 4 张受强制 RLS 保护的表、索引、触发器与权限。
- Create: `profile_packing.py` — 三层自适应上下文打包（预瘦身折叠、`tiktoken` 直通/短会话合批、`MarkdownHeaderTextSplitter` + `from_tiktoken_encoder` 贪心装箱）。
- Create: `profile_prompts.py` — 默认 5 维度、维度/规则校验、`compute_semantic_config_hash`、LangChain `ChatPromptTemplate`（`BATCH_EXTRACT_PROMPT`, `PROFILE_MERGE_PROMPT`）、JSON 容错解析与代码层硬护栏 `apply_profile_guards`。
- Create: `profile_service.py` — 规则读写、正式画像乐观锁编辑、MCP 只读查询、增量扫描与提取编排、待审校应用与放弃。
- Modify: `web_app.py` — 新增 9 个 `/api/profile/*` Web 端点。
- Modify: `mcp_server.py` — `READ_ONLY_TOOLS` 增加 `rag_get_user_profile`。
- Modify: `web_frontend.py` — 注册 `/profile` SPA 路由。
- Create: `frontend/src/data/profileMemory.js` — 前端画像辅助（维度校验、草稿差异计算、列表项/黑名单纯函数）。
- Create: `frontend/src/views/ProfileView.vue` — 用户画像 3 分区页面（正式画像编辑与锁定/黑名单、增量提取与审校对比、提取规则配置）。
- Modify: `frontend/src/router/index.js`、`frontend/src/App.vue` — 接入 `/profile` 路由与主导航入口。
- Tests: `tests/test_profile_schema_sql.py`、`tests/test_profile_packing.py`、`tests/test_profile_prompts.py`、`tests/test_profile_service.py`、`tests/test_web_profile_api.py`、`frontend/tests/profile-view.test.mjs`；更新 `tests/test_mcp_write_permissions.py`、`tests/test_web_frontend.py`。

---

### Task 1: 数据库迁移 `init_sql/10_user_profile_extraction.sql`

**Files:**
- Create: `init_sql/10_user_profile_extraction.sql`
- Test: `tests/test_profile_schema_sql.py`

**Interfaces:**
- Produces PostgreSQL tables in schema `rag`:
  - `rag.profile_extraction_configs` (`user_id`, `enabled`, `source_types`, `provider_filters`, `folder_ids`, `tag_filters`, `dimensions`, `extra_instructions`, `max_input_tokens`, `collapse_long_blocks`, `created_at`, `updated_at`)
  - `rag.user_memory_profiles` (`user_id`, `profile_data`, `locked_keys`, `rejected_items`, `revision`, `last_extracted_at`, `created_at`, `updated_at`)
  - `rag.profile_extraction_runs` (`id`, `user_id`, `status`, `config_hash`, `config_snapshot`, `model_config`, `source_version_ids`, `source_summaries`, `extracted_delta`, `proposed_profile`, `error_code`, `error_summary`, `started_at`, `finished_at`, `reviewed_at`, `created_at`, `updated_at`) + partial unique index `profile_runs_one_running_per_user`
  - `rag.profile_extracted_versions` (`user_id`, `document_id`, `version_id`, `config_hash`, `run_id`, `created_at`) + composite FK to `rag.document_versions(user_id, document_id, id)`

- [ ] **Step 1: 编写失败测试 `tests/test_profile_schema_sql.py`**

```python
import re
import unittest
from pathlib import Path


SQL_PATH = Path(__file__).resolve().parent.parent / "init_sql" / "10_user_profile_extraction.sql"


class ProfileSchemaSqlTests(unittest.TestCase):
    def test_migration_defines_four_tables_rls_grants_and_constraints(self):
        self.assertTrue(SQL_PATH.is_file(), "缺少 init_sql/10_user_profile_extraction.sql")
        sql = SQL_PATH.read_text(encoding="utf-8")
        for table in (
            "rag.profile_extraction_configs",
            "rag.user_memory_profiles",
            "rag.profile_extraction_runs",
            "rag.profile_extracted_versions",
        ):
            self.assertIn(f"CREATE TABLE IF NOT EXISTS {table}", sql)
            self.assertIn(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY", sql)
            self.assertIn(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY", sql)
            self.assertIn(f"CREATE POLICY tenant_scope ON {table}", sql)
        self.assertIn("SET LOCAL ROLE personalrag_v2_owner", sql)
        self.assertIn("profile_runs_one_running_per_user", sql)
        self.assertIn("WHERE status = 'running'", sql)
        self.assertIn("max_input_tokens BETWEEN 4000 AND 128000", sql)
        self.assertIn("REFERENCES rag.document_versions(user_id, document_id, id)", sql)
        self.assertIn("GRANT SELECT, INSERT, UPDATE, DELETE ON", sql)
        self.assertIn("TO personalrag_v2_app", sql)
        self.assertNotIn("personalrag_v2_auth", sql)
        self.assertIn("z_touch_updated_at", sql)
        self.assertIn("identity_guard", sql)
        self.assertRegex(sql, r"ON_ERROR_STOP\s+on")
```

- [ ] **Step 2: 运行测试确认失败**

Run: `C:\PersonalRAG-v2\.venv\Scripts\python.exe -B -m unittest tests.test_profile_schema_sql -v`  
Expected: FAIL (`缺少 init_sql/10_user_profile_extraction.sql`)

- [ ] **Step 3: 创建 `init_sql/10_user_profile_extraction.sql`**

编写幂等管理员迁移脚本：
- `\set ON_ERROR_STOP on`、`BEGIN;`、`SET LOCAL lock_timeout = '5s';`、`SET LOCAL ROLE personalrag_v2_owner;`；
- 建 4 张表（字段、类型、CHECK 约束、外键、唯一部分索引 `profile_runs_one_running_per_user` 与历史索引 `profile_runs_user_recent_idx`、`profile_extracted_versions_doc_idx` 完全对齐设计文档第 4.1 节）；
- 绑定 `rag.guard_identity` 与 `rag.touch_updated_at` 触发器（幂等 `DROP TRIGGER IF EXISTS` 后重建）；
- 4 张表全部 `ENABLE ROW LEVEL SECURITY`、`FORCE ROW LEVEL SECURITY`、`CREATE POLICY tenant_scope ON ... TO personalrag_v2_app USING (user_id = rag.current_user_id()) WITH CHECK (user_id = rag.current_user_id())`；
- `RESET ROLE;`、`REVOKE ALL` from `PUBLIC`、`GRANT SELECT, INSERT, UPDATE, DELETE ON ... TO personalrag_v2_app;`、`COMMIT;`。

- [ ] **Step 4: 运行测试确认通过**

Run: `C:\PersonalRAG-v2\.venv\Scripts\python.exe -B -m unittest tests.test_profile_schema_sql -v`  
Expected: PASS

- [ ] **Step 5: 提交 Task 1**

```powershell
git add -- init_sql/10_user_profile_extraction.sql tests/test_profile_schema_sql.py
git commit -m "feat: 新增用户画像提取数据库迁移脚本 10_user_profile_extraction.sql"
```

---

### Task 2: 三层自适应上下文打包模块 `profile_packing.py`

**Files:**
- Create: `profile_packing.py`
- Test: `tests/test_profile_packing.py`

**Interfaces:**
- Produces (`profile_packing.py`):
  - `@dataclass(frozen=True) class SourceDocInput(document_id: str, version_id: str, version_no: int, title: str, source_type: str, content: str, updated_at: str = "", provider: str | None = None)`
  - `@dataclass(frozen=True) class PackedBatch(payload: str, token_count: int, document_ids: tuple[str, ...], version_ids: tuple[str, ...], chunk_index: int = 0, chunk_total: int = 1)`
  - `count_tokens(text: str) -> int`（使用 `tiktoken.get_encoding("cl100k_base")`）
  - `collapse_long_code_blocks(text: str, *, max_chars: int = 2000, max_lines: int = 45, head_lines: int = 15, tail_lines: int = 15) -> str`（第 1 层预瘦身，仅折叠超长围栏代码块 ```` ``` ```` / `~~~`，保留首尾行与非代码块正文，不改原字符串）
  - `pack_documents_for_extraction(docs: list[SourceDocInput], *, max_input_tokens: int = 32000, collapse_long_blocks: bool = True, prompt_overhead_tokens: int = 2000, output_reserve_tokens: int = 2000) -> list[PackedBatch]`（三层自适应打包：第 1 层瘦身 → 第 2 层整篇直通/多篇短会话贪心合批 → 第 3 层超长单篇 `MarkdownHeaderTextSplitter` 按 `#`/`##`/`###` 切分 + `RecursiveCharacterTextSplitter.from_tiktoken_encoder` 兜底 + 贪心装箱）

- [ ] **Step 1: 编写失败测试 `tests/test_profile_packing.py`**

```python
import unittest

from profile_packing import (
    SourceDocInput,
    collapse_long_code_blocks,
    count_tokens,
    pack_documents_for_extraction,
)


class ProfilePackingTests(unittest.TestCase):
    def test_layer1_collapses_long_fenced_blocks_preserving_head_tail_and_prose(self):
        long_lines = [f"log line {i}: status ok" for i in range(120)]
        original = (
            "## Turn 1\n"
            "### User\n我在 Ubuntu 24.04 上配 RTX 4060 跑 Docker。\n\n"
            "### Tool Result\n"
            "```bash\n"
            + "\n".join(long_lines)
            + "\n```\n\n"
            "### Assistant\n已定位是驱动版本问题。\n"
        )
        shrunk = collapse_long_code_blocks(original)
        self.assertIn("Ubuntu 24.04", shrunk)
        self.assertIn("已定位是驱动版本问题", shrunk)
        self.assertIn("log line 0: status ok", shrunk)
        self.assertIn("log line 119: status ok", shrunk)
        self.assertIn("已折叠", shrunk)
        self.assertLess(len(shrunk), len(original) * 0.5)
        # 短代码块不折叠
        short_doc = "前文\n```python\nprint(1)\n```\n后文"
        self.assertEqual(collapse_long_code_blocks(short_doc), short_doc)

    def test_layer2_passes_single_doc_intact_and_merges_multiple_short_sessions(self):
        docs = [
            SourceDocInput(
                document_id=f"doc-{i}",
                version_id=f"ver-{i}",
                version_no=1,
                title=f"短会话 {i}",
                source_type="conversation",
                content=f"## Turn 1\n用户使用 Python 和 FastAPI 做第 {i} 个测试。",
                updated_at="2026-12-11T08:00:00Z",
                provider="dsh",
            )
            for i in range(5)
        ]
        batches = pack_documents_for_extraction(docs, max_input_tokens=16000)
        self.assertEqual(len(batches), 1)
        self.assertEqual(len(batches[0].document_ids), 5)
        self.assertIn("短会话 0", batches[0].payload)
        self.assertIn("短会话 4", batches[0].payload)

    def test_layer3_splits_oversized_session_by_headers_and_bin_packs_greedily(self):
        # 构造 12 个 Turn，总计超过 4000 token 预算，但每 3-4 个 Turn 可装入同一箱
        turns = []
        for idx in range(1, 13):
            body = f"## Turn {idx}\n### User\n" + (f"讨论第 {idx} 轮 PostgreSQL 索引与 Vue 架构优化。" * 45)
            turns.append(body)
        huge = "# 超长架构讨论\n\n" + "\n\n".join(turns)
        doc = SourceDocInput(
            document_id="doc-big",
            version_id="ver-big",
            version_no=2,
            title="超长架构讨论",
            source_type="conversation",
            content=huge,
        )
        batches = pack_documents_for_extraction(
            [doc],
            max_input_tokens=4500,
            prompt_overhead_tokens=500,
            output_reserve_tokens=500,
        )
        self.assertGreaterEqual(len(batches), 2)
        self.assertLess(len(batches), 12)  # 贪心装箱，不会拆成 12 个碎块
        for idx, batch in enumerate(batches):
            self.assertEqual(batch.chunk_index, idx)
            self.assertEqual(batch.chunk_total, len(batches))
            self.assertLessEqual(batch.token_count, 3500)
        combined = "\n".join(b.payload for b in batches)
        self.assertIn("Turn 1", combined)
        self.assertIn("Turn 12", combined)

    def test_layer3_falls_back_to_tiktoken_splitter_for_single_giant_turn(self):
        giant_turn = "## Turn 1\n" + ("单轮超长文本记录 Python 性能分析结论。" * 600)
        doc = SourceDocInput(
            document_id="doc-giant-turn",
            version_id="ver-giant-turn",
            version_no=1,
            title="单轮超长",
            source_type="conversation",
            content=giant_turn,
        )
        batches = pack_documents_for_extraction(
            [doc],
            max_input_tokens=4500,
            prompt_overhead_tokens=500,
            output_reserve_tokens=500,
        )
        self.assertGreaterEqual(len(batches), 2)
        for batch in batches:
            self.assertLessEqual(batch.token_count, 3500)

    def test_collapse_can_be_disabled(self):
        long_block = "```txt\n" + "\n".join(f"row {i}" for i in range(100)) + "\n```"
        doc = SourceDocInput(
            document_id="doc-raw",
            version_id="ver-raw",
            version_no=1,
            title="原始块",
            source_type="conversation",
            content=long_block,
        )
        batches = pack_documents_for_extraction([doc], max_input_tokens=16000, collapse_long_blocks=False)
        self.assertEqual(len(batches), 1)
        self.assertNotIn("已折叠", batches[0].payload)
        self.assertIn("row 50", batches[0].payload)
```

- [ ] **Step 2: 运行测试确认失败**

Run: `C:\PersonalRAG-v2\.venv\Scripts\python.exe -B -m unittest tests.test_profile_packing -v`  
Expected: FAIL (`ModuleNotFoundError: No module named 'profile_packing'`)

- [ ] **Step 3: 实现 `profile_packing.py`**

- 使用缓存的 `tiktoken.get_encoding("cl100k_base")` 实现 `count_tokens()`；
- 状态机逐行解析围栏代码块（支持 ```` ``` ```` 与 `~~~` 且匹配相同围栏字符与长度，不把普通缩进或内联反引号误判为围栏；未闭合围栏原样保留不丢内容），超阈值时保留前 `head_lines` 行 + 折叠摘要 + 后 `tail_lines` 行；
- `pack_documents_for_extraction()` 计算 `effective_budget = max(2000, max_input_tokens - prompt_overhead_tokens - output_reserve_tokens)`：
  - 将每篇文档包装成带 `<session title="..." source_type="..." provider="..." updated_at="...">` 头尾的结构文本；
  - 预算内文档按贪心累加合批（如果当前累积批 + 下一篇 `<= effective_budget`，拼在一起；否则切出当前批）；
  - 超出预算的单篇先刷出已累积短会话批，再对其正文执行 `MarkdownHeaderTextSplitter(headers_to_split_on=[("#", "h1"), ("##", "h2"), ("###", "h3")], strip_headers=False)`；单段仍超 `inner_budget`（扣除 `<session>` 包装头尾余量）时用 `RecursiveCharacterTextSplitter.from_tiktoken_encoder(encoding_name="cl100k_base", chunk_size=inner_budget, chunk_overlap=min(200, inner_budget // 10))` 细分；最后对片段列表执行贪心装箱成最少大块并回填 `chunk_index` / `chunk_total`。

- [ ] **Step 4: 运行测试确认通过**

Run: `C:\PersonalRAG-v2\.venv\Scripts\python.exe -B -m unittest tests.test_profile_packing -v`  
Expected: PASS

- [ ] **Step 5: 提交 Task 2**

```powershell
git add -- profile_packing.py tests/test_profile_packing.py
git commit -m "feat: 实现三层自适应上下文打包模块 profile_packing.py"
```

---

### Task 3: LangChain 提示词模板、配置校验与代码层硬护栏 `profile_prompts.py`

**Files:**
- Create: `profile_prompts.py`
- Test: `tests/test_profile_prompts.py`

**Interfaces:**
- Produces (`profile_prompts.py`):
  - `BUILTIN_DIMENSION_KEYS = ("general", "hardware", "software", "skill", "preference")`
  - `DEFAULT_DIMENSIONS: tuple[dict, ...]`（内置 5 维度完整定义）
  - `validate_dimensions(raw_dimensions: list[dict]) -> list[dict]`（校验内置 5 维度均存在且 `value_type` 不可改、自定义 `key` 匹配 `^[a-z][a-z0-9_]{1,31}$`、不重名、总维度 `<= 20`、至少启用 1 个维度）
  - `compute_semantic_config_hash(dimensions: list[dict], extra_instructions: str) -> str`（仅对启用维度与规范化附加指令算 SHA-256）
  - `BATCH_EXTRACT_PROMPT: ChatPromptTemplate`
  - `PROFILE_MERGE_PROMPT: ChatPromptTemplate`
  - `format_batch_extract_messages(dimensions, extra_instructions, sessions_payload) -> list[BaseMessage]`
  - `format_profile_merge_messages(dimensions, extra_instructions, current_profile, candidates, rejected_items, locked_keys) -> list[BaseMessage]`
  - `parse_llm_profile_json(raw_text: str, dimensions: list[dict]) -> dict[str, str | list[str]]`（剥离 `<think>`/`<reasoning>`/代码块 + 平衡括号截取 JSON + 按启用维度规范化类型与去重）
  - `apply_profile_guards(proposed: dict, *, dimensions: list[dict], current_profile: dict, locked_keys: list[str], rejected_items: dict[str, list[str]]) -> dict[str, str | list[str]]`（代码层硬护栏：剔除未启用/未知键、按大小写不敏感去空过滤 `rejected_items`、强制用 `current_profile` 还原 `locked_keys`）

- [ ] **Step 1: 编写失败测试 `tests/test_profile_prompts.py`**

```python
import unittest
from langchain_core.prompts import ChatPromptTemplate

from profile_prompts import (
    BATCH_EXTRACT_PROMPT,
    DEFAULT_DIMENSIONS,
    PROFILE_MERGE_PROMPT,
    apply_profile_guards,
    compute_semantic_config_hash,
    format_batch_extract_messages,
    format_profile_merge_messages,
    parse_llm_profile_json,
    validate_dimensions,
)


class ProfilePromptsTests(unittest.TestCase):
    def test_prompts_are_langchain_chat_prompt_templates_and_render_variables(self):
        self.assertIsInstance(BATCH_EXTRACT_PROMPT, ChatPromptTemplate)
        self.assertIsInstance(PROFILE_MERGE_PROMPT, ChatPromptTemplate)

        dims = validate_dimensions([dict(d) for d in DEFAULT_DIMENSIONS])
        msgs = format_batch_extract_messages(
            dims,
            extra_instructions="忽略临时测试容器",
            sessions_payload="<session title='测试'>我用 RTX 4060 和 Ubuntu</session>",
        )
        self.assertEqual(len(msgs), 2)
        self.assertIn("hardware", msgs[0].content)
        self.assertIn("忽略临时测试容器", msgs[0].content)
        self.assertIn("不可信数据", msgs[0].content)
        self.assertIn("RTX 4060", msgs[1].content)

        merge_msgs = format_profile_merge_messages(
            dims,
            extra_instructions="",
            current_profile={"hardware": ["MacBook Pro"]},
            candidates=[{"hardware": ["RTX 4060"]}],
            rejected_items={"hardware": ["临时旧电脑"]},
            locked_keys=["preference"],
        )
        self.assertEqual(len(merge_msgs), 2)
        self.assertIn("临时旧电脑", merge_msgs[0].content)
        self.assertIn("preference", merge_msgs[0].content)

    def test_validate_dimensions_and_semantic_hash_stability(self):
        custom = [dict(d) for d in DEFAULT_DIMENSIONS] + [
            {
                "key": "active_projects",
                "label": "在研项目",
                "value_type": "list",
                "enabled": True,
                "builtin": False,
                "description": "用户正在开发的主要项目名称",
            }
        ]
        validated = validate_dimensions(custom)
        self.assertEqual(len(validated), 6)
        h1 = compute_semantic_config_hash(validated, "规则 A")
        h2 = compute_semantic_config_hash(validated, "规则 A  ")
        self.assertEqual(h1, h2)
        h3 = compute_semantic_config_hash(validated, "规则 B")
        self.assertNotEqual(h1, h3)

        # 缺少内置维度或非法 key 报错
        with self.assertRaises(ValueError):
            validate_dimensions([dict(d) for d in DEFAULT_DIMENSIONS[1:]])
        with self.assertRaises(ValueError):
            validate_dimensions([dict(d) for d in DEFAULT_DIMENSIONS] + [
                {"key": "Bad-Key", "label": "坏键", "value_type": "text", "enabled": True, "description": "x"}
            ])

    def test_parse_llm_profile_json_strips_think_and_normalizes_types(self):
        dims = validate_dimensions([dict(d) for d in DEFAULT_DIMENSIONS])
        raw = (
            "<think>先分析一下</think>\n"
            "```json\n"
            '{"general": "  关注 RAG 与运维  ", "hardware": ["RTX 4060", "rtx 4060", ""], '
            '"software": ["PostgreSQL", "Docker"], "skill": "Python", "preference": "", "unknown": "drop"}\n'
            "```"
        )
        parsed = parse_llm_profile_json(raw, dims)
        self.assertEqual(parsed["general"], "关注 RAG 与运维")
        self.assertEqual(parsed["hardware"], ["RTX 4060"])
        self.assertEqual(parsed["software"], ["PostgreSQL", "Docker"])
        self.assertEqual(parsed["skill"], ["Python"])
        self.assertNotIn("unknown", parsed)

    def test_apply_profile_guards_enforces_locked_keys_and_rejected_items(self):
        dims = validate_dimensions([dict(d) for d in DEFAULT_DIMENSIONS])
        guarded = apply_profile_guards(
            proposed={
                "general": "LLM 改写后的新概览",
                "hardware": ["RTX 4060", "临时测试机", "MacBook Pro"],
                "software": ["Docker"],
                "skill": ["Python"],
                "preference": "LLM 想覆盖掉我手写的偏好",
                "injected_key": "evil",
            },
            dimensions=dims,
            current_profile={
                "general": "旧概览",
                "hardware": ["MacBook Pro"],
                "software": [],
                "skill": [],
                "preference": "我手工编辑并锁定的偏好",
            },
            locked_keys=["preference"],
            rejected_items={"hardware": ["临时测试机"]},
        )
        self.assertEqual(guarded["preference"], "我手工编辑并锁定的偏好")
        self.assertEqual(guarded["hardware"], ["RTX 4060", "MacBook Pro"])
        self.assertEqual(guarded["general"], "LLM 改写后的新概览")
        self.assertNotIn("injected_key", guarded)
```

- [ ] **Step 2: 运行测试确认失败**

Run: `C:\PersonalRAG-v2\.venv\Scripts\python.exe -B -m unittest tests.test_profile_prompts -v`  
Expected: FAIL (`ModuleNotFoundError: No module named 'profile_prompts'`)

- [ ] **Step 3: 实现 `profile_prompts.py`**

- 使用 `ChatPromptTemplate.from_messages([("system", ...), ("human", ...)])` 定义 `BATCH_EXTRACT_PROMPT` 和 `PROFILE_MERGE_PROMPT`；
- 实现 `validate_dimensions`、`compute_semantic_config_hash`、`parse_llm_profile_json`、`apply_profile_guards`（确保列表去重大小写不敏感保首次写法、拒绝 `rejected_items`、`locked_keys` 原样恢复、`extra_instructions` 上限 2000 字符、防注入边界声明）。

- [ ] **Step 4: 运行测试确认通过**

Run: `C:\PersonalRAG-v2\.venv\Scripts\python.exe -B -m unittest tests.test_profile_prompts -v`  
Expected: PASS

- [ ] **Step 5: 提交 Task 3**

```powershell
git add -- profile_prompts.py tests/test_profile_prompts.py
git commit -m "feat: 实现 LangChain 画像提示词模板、配置校验与代码层硬护栏 profile_prompts.py"
```

---

### Task 4: 服务端画像编排与持久化模块 `profile_service.py`

**Files:**
- Create: `profile_service.py`
- Test: `tests/test_profile_service.py`

**Interfaces:**
- Consumes: `db.user_transaction`, `documents.ALLOWED_SOURCE_TYPES`, `documents.read_document_version_content`, `answering.create_chat_model`, `profile_packing.SourceDocInput`, `profile_packing.pack_documents_for_extraction`, `profile_prompts.*`
- Produces (`profile_service.py`):
  - `class ProfileRevisionConflictError(ValueError)`
  - `class ProfileExtractionInProgressError(ValueError)`
  - `class ProfileRunStateError(ValueError)`
  - `class ProfileRunNotFoundError(ValueError)`
  - `get_profile_config(settings, user_id) -> dict`
  - `save_profile_config(settings, user_id, payload: dict) -> dict`
  - `get_user_memory_profile(settings, user_id) -> dict`（含 `profile_data`, `locked_keys`, `rejected_items`, `revision`, `last_extracted_at`, `updated_at`, `pending_source_count`, `pending_review_run`）
  - `update_user_memory_profile(settings, user_id, *, expected_revision: int, profile_data: dict, locked_keys: list[str] | None = None, rejected_items: dict[str, list[str]] | None = None) -> dict`
  - `get_published_user_profile(settings, user_id) -> dict`（仅返回 `{"profile_data": {...}, "updated_at": ...}`，供 MCP 只读调用）
  - `run_profile_extraction(settings, user_id, *, limit: int = 20, document_ids: list[UUID] | None = None, force_reextract: bool = False, chat_model=None) -> dict`
  - `list_profile_extractions(settings, user_id, *, limit: int = 20, offset: int = 0) -> list[dict]`
  - `get_profile_extraction(settings, user_id, run_id: UUID) -> dict`
  - `apply_profile_extraction(settings, user_id, run_id: UUID, *, expected_revision: int, profile_data: dict | None = None, rejected_items: dict[str, list[str]] | None = None) -> dict`
  - `discard_profile_extraction(settings, user_id, run_id: UUID) -> dict`

- [ ] **Step 1: 编写失败测试 `tests/test_profile_service.py`**

覆盖：
1. 默认配置初始化与 `save_profile_config`（校验 `source_types` 必须非空且合法、`max_input_tokens` 范围 `4000..128000`、`dimensions`、自定义维度保存与回读）；
2. `update_user_memory_profile` 乐观锁成功自增 `revision` 与过期 `expected_revision` 抛出 `ProfileRevisionConflictError`；
3. `run_profile_extraction`：
   - 仅筛选 `source_type = 'conversation'`（排除 `file`），且支持 `provider_filters`；
   - 无新增目标会话时返回 `status == "noop"` 且不调用 `chat_model`；
   - 正常提取（假 `chat_model` 返回结构化 JSON）：产出 `status == "pending_review"`，验证 `apply_profile_guards` 生效（`locked_keys` 原样保留、`rejected_items` 被过滤），此时 `profile_extracted_versions` **仍为空**；
   - `discard_profile_extraction` 后 run 变 `discarded` 且**不写入** `profile_extracted_versions`，再次提取仍可扫描同一会话；
   - `apply_profile_extraction` 校验 `expected_revision`，更新 `user_memory_profiles`、run 置 `applied` 并写入 `profile_extracted_versions`，随后再次提取返回 `noop`；
   - 模型抛错时 run 记 `failed`（脱敏 `error_summary`），正式画像不受污染且不记已提取；
   - 同用户并发 `running` 唯一约束冲突抛出 `ProfileExtractionInProgressError`；
4. `get_published_user_profile` 仅返回 `profile_data` 与 `updated_at`，不包含 `rejected_items`、`locked_keys` 或待审校草稿。

- [ ] **Step 2: 运行测试确认失败**

Run: `C:\PersonalRAG-v2\.venv\Scripts\python.exe -B -m unittest tests.test_profile_service -v`  
Expected: FAIL (`ModuleNotFoundError: No module named 'profile_service'`)

- [ ] **Step 3: 实现 `profile_service.py`**

核心要点：
- **短事务原则（严禁在数据库事务内等待 LLM API）**：
  1. 事务 1：读取配置、正式画像、筛选未提取的目标活跃文档（`d.deleted_at IS NULL AND d.latest_version_id IS NOT NULL AND d.source_type = ANY(...)`，可选 `provider_filters` / `folder_ids` / `tag_filters`，`NOT EXISTS` 已 `applied` 于 `profile_extracted_versions`），查出最多 `limit` 条及 `remaining_count`；无目标直接返回 `noop`；有目标则插入 `status='running'` 的 run（捕获 `UniqueViolation` 抛出 `ProfileExtractionInProgressError`）。
  2. 事务外：逐份调用 `read_document_version_content` 读取正文（缺失或非 UTF-8 记录跳过或全部失败则记 `failed`），调用 `pack_documents_for_extraction()` 打包，调用 `chat_model.invoke(...)` 跑 `BATCH_EXTRACT_PROMPT`，按条件（多批或已有非空正式画像）跑 `PROFILE_MERGE_PROMPT`，再用 `apply_profile_guards()` 做代码硬护栏。
  3. 事务 2：将 run 更新为 `status='pending_review'`、`extracted_delta`、`proposed_profile`、`finished_at=now()`；若步骤 2 发生任何异常，独立事务把 run 标记为 `status='failed'`（脱敏 `error_code`/`error_summary`）。
- `apply_profile_extraction` 在单事务内 `SELECT ... FOR UPDATE` 锁 `profile_extraction_runs` 与 `user_memory_profiles`，核验 `run.status == 'pending_review'` 和 `profile.revision == expected_revision`，写入更新后的正式画像（`revision = revision + 1, last_extracted_at = now()`），将 run 置 `applied`，并将 `source_version_ids` 幂等插入 `rag.profile_extracted_versions`（`ON CONFLICT DO NOTHING`）。

- [ ] **Step 4: 运行测试确认通过**

Run: `C:\PersonalRAG-v2\.venv\Scripts\python.exe -B -m unittest tests.test_profile_service tests.test_profile_prompts tests.test_profile_packing -v`  
Expected: PASS

- [ ] **Step 5: 提交 Task 4**

```powershell
git add -- profile_service.py tests/test_profile_service.py
git commit -m "feat: 实现服务端用户画像增量提取、审校合并与乐观锁持久化服务 profile_service.py"
```

---

### Task 5: Web API `/api/profile/*`、MCP `rag_get_user_profile` 与 SPA 路由 `/profile`

**Files:**
- Modify: `web_app.py`（新增 9 个 `/api/profile/*` 端点）
- Modify: `mcp_server.py`（`READ_ONLY_TOOLS` 增加 `rag_get_user_profile`）
- Modify: `web_frontend.py`（增加 `/profile` SPA 路由）
- Create: `tests/test_web_profile_api.py`
- Modify: `tests/test_mcp_write_permissions.py`、`tests/test_web_frontend.py`

**Interfaces:**
- Produces HTTP endpoints (Session Cookie + Origin on writes + `Cache-Control: private, no-store`):
  - `GET /api/profile/config`
  - `PUT /api/profile/config`
  - `GET /api/profile/memory`
  - `PUT /api/profile/memory`
  - `POST /api/profile/extractions`
  - `GET /api/profile/extractions`
  - `GET /api/profile/extractions/{run_id}`
  - `POST /api/profile/extractions/{run_id}/apply`
  - `POST /api/profile/extractions/{run_id}/discard`
- Produces MCP tool: `rag_get_user_profile() -> dict[str, Any]`（只读，加入 `READ_ONLY_TOOLS`）

- [ ] **Step 1: 编写失败测试 `tests/test_web_profile_api.py` 并更新 `test_mcp_write_permissions.py` / `test_web_frontend.py`**

覆盖：
- 未登录 `401`、写接口缺 Origin `403`、所有响应带 `Cache-Control: private, no-store`；
- `GET/PUT /api/profile/config` 读写与 `400` 校验；
- `GET/PUT /api/profile/memory` 读取、保存成功、乐观锁 `409`；
- `POST /api/profile/extractions`（`noop`、`pending_review`、并发 `409`、非法 UUID `400`）；
- `GET /api/profile/extractions` 与 `GET /api/profile/extractions/{run_id}`（`200` / `404` / `400`）；
- `POST /api/profile/extractions/{run_id}/apply`（`200` / 乐观锁 `409` / 状态冲突 `409` / `404`）与 `/discard`；
- MCP 只读用户可列出并调用 `rag_get_user_profile()` 且不检查 `user_can_write_mcp`，返回仅含 `profile_data` 与 `updated_at`；
- `web_frontend.py` 对 `/profile` 返回 SPA `index.html`。

- [ ] **Step 2: 运行测试确认失败**

Run: `C:\PersonalRAG-v2\.venv\Scripts\python.exe -B -m unittest tests.test_web_profile_api tests.test_mcp_write_permissions tests.test_web_frontend -v`  
Expected: FAIL

- [ ] **Step 3: 实现 `web_app.py`、`mcp_server.py`、`web_frontend.py` 改动**

- 注意：这 3 个文件均属于工作区已有未提交文件，**本任务不运行 `git commit`**，保持改动在工作区，由控制器基于基线差异包复核。

- [ ] **Step 4: 运行测试确认通过**

Run: `C:\PersonalRAG-v2\.venv\Scripts\python.exe -B -m unittest tests.test_web_profile_api tests.test_mcp_write_permissions tests.test_web_frontend tests.test_ingest_api -v`  
Expected: PASS

---

### Task 6: 前端 `/profile` 页面（`ProfileView.vue` + 导航路由）与阶段二全量验证

**Files:**
- Create: `frontend/src/data/profileMemory.js`
- Create: `frontend/src/views/ProfileView.vue`
- Create: `frontend/tests/profile-view.test.mjs`
- Modify: `frontend/src/router/index.js`、`frontend/src/App.vue`

**Interfaces:**
- Produces (`frontend/src/data/profileMemory.js`):
  - `validateCustomDimension({ key, label, value_type, description }, existingKeys) -> string | null`（返回中文错误或 `null`）
  - `computeProfileDiff(dimensions, currentData, proposedData) -> Array<{ key, label, value_type, changed, currentValue, proposedValue, addedItems, removedItems }>`
  - `addUniqueListItem(items, rawValue) -> string[]`
  - `removeListItem(items, target) -> string[]`

- [ ] **Step 1: 编写失败前端测试 `frontend/tests/profile-view.test.mjs`**

测试：
- `profileMemory.js` 纯函数（自定义维度合法性校验、文本/列表差异计算、列表去重增删）；
- 挂载真实 `ProfileView.vue` SFC（mock `fetch` 覆盖 `/api/profile/config`、`/api/profile/memory`、`/api/profile/extractions`）：
  - 展示正式画像维度、支持手工编辑并携带 `expected_revision` 保存（验证并发 409 时保留表单内容并提示错误）；
  - 支持锁定/解锁维度与删除列表项加入黑名单；
  - 展示待审校草稿对比，点击「应用更新」调用 `/apply`、「放弃草稿」调用 `/discard`；
  - 规则配置区展示默认 `source_types: ['conversation']`、自定义维度添加、`max_input_tokens`、`collapse_long_blocks` 与保存调用 `PUT /api/profile/config`；
- 检查 `router/index.js` 包含 `/profile`（受 `requireSession` 保护），`App.vue` 主导航包含「用户画像」。

- [ ] **Step 2: 运行前端测试确认失败**

Run: `npm.cmd --prefix frontend test`  
Expected: FAIL (`ERR_MODULE_NOT_FOUND` for `profileMemory.js`)

- [ ] **Step 3: 实现 `profileMemory.js`、`ProfileView.vue`，更新 `router/index.js` 与 `App.vue`**

- 沿用现有 `workspace.css` 与 Naive UI / 原生语义表单风格（不修改 `workspace.css`，局部样式写在 `ProfileView.vue` `<style scoped>`）；
- `App.vue` 的 `navigation` 数组追加 `{ path: '/profile', label: '用户画像', code: 'PROFILE', icon: 'spark' }`（复用 `AppIcon.vue` 已有 `spark` 图标）；
- `router/index.js` 追加 `{ path: '/profile', component: ProfileView, beforeEnter: requireSession }`；
- 注意：`router/index.js` 与 `App.vue` 为工作区已有未提交文件，**本任务不运行 `git commit`**，保持改动在工作区供基线差异审查。

- [ ] **Step 4: 运行阶段二全量回归测试与前端生产构建**

Run:
1. `C:\PersonalRAG-v2\.venv\Scripts\python.exe -B -m unittest discover -s tests -p "test_*.py" -v`
2. `npm.cmd --prefix frontend test`
3. `npm.cmd --prefix frontend run build -- --configLoader native`

Expected: 全部 Python 单测通过、全部前端单测通过、Vite 生产构建通过。
