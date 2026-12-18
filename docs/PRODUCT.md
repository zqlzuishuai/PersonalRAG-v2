# PersonalRAG 产品范围、流程与交付

> **2026-12-16 · 本地工作区**：已完成第三步原文在线编辑与版本保存。PostgreSQL 18 已连通，验证使用临时原文和可回滚事务。已核对服务器原文目录并发布公网，验证范围见[部署交接](../HANDOFF.md)。

**目标：** 用户能把网页当作文件仓库，在浏览器上传、查看、编辑文件原文并查看版本；也能处理和检索资料、获得可核对来源的回答，并用 MCP 客户端查询同一份已发布资料。

**架构决策：** 保留现有 Vue 3 和 Starlette 网页。在网页中使用固定 RAG，由 Web 会话确定用户后直接调用已有 Python 服务；MCP 保持独立的 Streamable HTTP 入口，用个人 Bearer 凭据查找用户，复用同一份资料与业务函数。网页不经 MCP 转发，不需要先接 Agent。直接上 Agent 能支持按需补查，但会同时引入工具调度、流事件和来源收集的验收负担；放在产品主链路完成后单独验证。

**复用：** `documents.py`、`processing.py`、`knowledge_service.py`、`answering.py`、`conversations.py`、`chat_service.py`、`answer_runs.py`。保留现有数据库与前端，不替换检索、不重写资料页。

## 当前证据

| 项目 | 已知状态 | 验证边界 |
| --- | --- | --- |
| 新文档到固定 RAG 回答 | [正常样例](validation/stage1-rag-sample-20261118.json)和[证据不足样例](validation/stage2-insufficient-evidence-20261118.json)均有通过记录 | 来自先前的真实后端运行记录；不代表 Web、MCP 或持久化问答服务已经通过。 |
| 网页 | 支持注册、登录、目录、上传、版本原文阅读、处理、检索和回收恢复。个人中心提供昵称、头像、改密与 MCP 设置。 | [前端指南](FRONTEND.md)列出本地演示方式。已接入独立问题、答案读回和历史引用；支持在线正文保存；不带多轮上下文。 |
| 固定问答服务 | `chat_service.ask_question` 有创建/复用运行、生成回答、保存消息及引用的逻辑；`get_answer_run_result` 能按用户读取结果 | 本轮静态核对。`generate_system_message` 当前只使用本次问题及检索资料；保存聊天历史并不代表模型会读历史。 |
| MCP | [服务端](../mcp_server.py) 使用个人 Bearer；除检索和片段读取外，支持目录、资料和版本查询及受权限控制的写操作。 | 新账号默认只读。真实客户端的权限切换、撤销与跨用户隔离仍需联调。 |
| 历史验收 | [2026-11-19 记录](validation/agent-and-w1-acceptance-20261119.md)：固定问答的落库、读回、重放和跨账号拒绝通过；Agent 流式运行失败。 | 这是历史后端结果，不是 Web 问答或当前线上验收。 |

## 第一版产品范围

- **网页也是文件仓库。** 首版支持上传 UTF-8 TXT / Markdown，在资料详情打开最新及历史版本的完整原文，在线编辑最新版本并保存、回看历史；已有目录、改名、标签、回收和恢复流程保留。正文检索片段、文件元数据编辑和重新上传文件都不能替代网页原文查看与编辑。
- **保存与发布分开。** 正文有变化时保存为同一资料的新版本，保留旧原文；网页立即能打开新版本，并说明它尚未发布。沿用手动处理流程，处理成功后网页问答、正文检索和 MCP 才切换到新版本；未处理或处理失败时继续使用旧的已发布版本。
- 问答可展示引用对应的资料和版本、原文摘录。一条无依据的答案不显示为有来源的成功回答；检查时区分「引用能定位原文」与「原文支持结论」。
- MCP 通过 Streamable HTTP 接入。先用只读模式核对已发布内容，再在隔离账号上开启写入，验证资料管理操作；关闭后再次验证写操作被拒绝。
- 两端的身份均由服务端认证得出；不信任请求体传入的用户 ID。使用真实测试账号 A、B 验证搜索、引用和原文访问权限。
- PDF / Office 等格式的在线查看与编辑、富文本协同编辑、写入型 MCP 工具、模型跨轮读取历史、流式回答、持久化 Agent 和八题评测不阻塞第一版。网页先返回完整回答；可以回看会话，首版问答按当前问题独立检索。

## 如何运行与验证现有功能

1. 使用隔离的 PostgreSQL 与测试账号；先看[数据库初始化](../init_sql/README.md)、[BM25 配置](../init_sql/BM25.md)及[项目 README](../README.md)。用项目锁文件安装 Python 依赖（在根目录执行 `uv sync --locked`），在仓库配置 `.env` 中填入 `config.py` 和 `web_app.py` 要求的数据库、原文目录、模型和会话配置；不要把生产配置直接复制进测试环境。
2. 从根目录运行 `.\.venv\Scripts\python.exe -m uvicorn web_app:create_app --factory --host 127.0.0.1 --port 8001`，通过 `/api/healthz` 确认服务启动，再按[前端指南](FRONTEND.md)启动 Vue；本地 `PERSONALRAG_WEB_ORIGIN` 要和实际访问前端的 origin 一致。现有网页可登录 → 上传 TXT / Markdown → 在版本详情点击「处理」 → 等待已发布 → 到「正文检索」查询已发布片段。速览当前只显示资料及版本信息。
3. 在同一隔离环境另开终端启动 `.\.venv\Scripts\python.exe mcp_server.py`；监听配置使用 `PERSONALRAG_MCP_HOST`、`PERSONALRAG_MCP_PORT`，本地绑定回环接口且不占 Web 端口。用分配给测试账号的个人凭据调用 `mcp_client.test_mcp(url, token, query)` 或实际客户端，对 `/mcp` 进行初始化、列工具、`rag_search`、`rag_fetch`。核对版本和片段是否与网页搜索一致。角色、凭据边界与 RAG 入口见[后端指南](RAG-AGENT.md)。

## W1 · 接通 Web 问答 API

- [x] 2026-11-19 已验证持久化主流程（见上表）。复测时用隔离测试环境，调用 `conversations.create_conversation(settings, user_id, title)` → `chat_service.ask_question(settings, user_id, conversation_id, query, client_request_id, chat_model)`，再用 `get_answer_run_result` 读取持久化答案。以现有的公开测试事实核对答案、引用编号、文档版本和片段。若持久化失败，先定位并修复这个环节。
- [x] [Web 路由](../web_app.py)与[问答接口](../web_chat.py)：`POST /api/conversations` 接收 `title`（1–120 字符），`POST /api/conversations/{conversation_id}/answers` 接收 `query`（1–4000 字符）及 UUID 格式的 `client_request_id`。登录身份由服务端确定，沿用来源校验和线程池。
- [x] [接口测试](../tests/test_web_chat.py)覆盖认证、来源、输入、错误映射和重复提问。相同用户、会话、请求编号、问题重试时复用原运行；同编号换会话或问题返回 409，跨账号读取返回 404。
- [x] `GET /api/conversations` 返回最近 50 个会话；`GET /api/conversations/{conversation_id}/messages` 返回最近 100 条消息，按序排列；`GET /api/answer-runs/{run_id}` 读取状态、回答及引用。

**异常恢复：** 连接中断先重试同一请求或从最近问答刷新状态。若长期为 `running`，管理员核对运行编号、开始时间和进程日志，确认原任务已停止后，才可在对应用户事务中用 `answer_runs.fail_answer_run` 标记失败。再次读回状态，确认失败再决定是否新建请求；不自动重发。

**第二步历史验证边界：** 当时本地 15433 连接超时，第三步已恢复。隔离 PGlite 0.6.3（PostgreSQL 19 WASM）使用临时库名、预建角色和 01、03、04–09 脚本，核对账号权限及两用户隔离；未运行 BM25。另用 03 的示例片段、Starlette TestClient 和 psycopg 验证问题、答案、v3 引用持久化、读回、重放和冲突。登录密码校验、召回、重排、模型均使用替身，不代表目标 PostgreSQL 18 或真实模型验收。

## F1 · 网页文件仓库：查看与编辑原文

2026-12-17 本地新增 Markdown 阅读、目录、源码、沉浸模式和阅读偏好，版本历史收进抽屉。此项不属于 12 月 16 日已发布版本。

F1 与 W1 可以独立开展；它们都是网页端到端验收的前置项。复用现有资料详情、版本历史和处理入口，不另建一套存储或索引。

- [x] 版本原文读取：受认证的 `GET /api/documents/{document_id}/versions/{version_id}/content` 已接入详情页，支持查看最新和历史版本的纯文本。见 [接口测试](../tests/test_web_document_content.py)。
- [x] `POST /api/documents/{document_id}/edits` 接收 `base_version_id` 和 `content`。[保存逻辑](../documents.py)与上传共用行锁、原文快照和版本写入。相同内容 200，新版本 201，旧基准 409，跨账号 404。
- [x] [原文编辑器](../frontend/src/components/OriginalEditor.vue) 支持最新 TXT / Markdown 编辑，旧版只读。未保存离开会提示，冲突时保留草稿，允许复制和另开最新原文。
- [x] 本地浏览器内存演示：双标签页从 v2 编辑，先保存生成 v3，再从另一页保存被拒绝且草稿仍在；确认可以取消退出、查看未改变的 v2 并切回最新版本。
- [x] [数据库验收](../tests/acceptance_edits.py)：显式运行 `python -B -m tests.acceptance_edits`，在已配置的 PostgreSQL 18 上用临时目录、随机用户及强制回滚事务验证，确认测试用户未残留。v2 仅保存时 `rag.searchable_chunks` 仍指向 v1；处理成功切到 v2；v3 处理失败仍指向 v2。独立验证了同文复用、过期提交及跨账号读写拒绝。登录验证与向量使用替身，不覆盖独立连接并发、真实模型或线上数据。
- [ ] 同一正式环境的端到端验收：先确认 Web 与处理进程共享同一原文目录，不能仅凭数据库连通就写入正式资料。

## W2 · 让网页能独立完成 RAG 工作流

- [x] [知识问答](../frontend/src/views/ChatView.vue) 已通过受保护的 `/chat` 接入。每个问题独立创建会话，支持最近记录、刷新读回、原请求重试和无引用提示。
- [x] 引用显示编号、文档、版本、摘录；按 `?version=<version_id>` 打开历史原文。删除或不可用的来源不提供跳转。
- [ ] 构建命令：在仓库根目录运行 `npm --prefix frontend run build`。用浏览器和隔离测试账号完成：登录 → 上传未导入的 Markdown → 处理 → 正文检索 → 提问 → 核对引用和原文 → 刷新恢复历史。加查证据不足与会话失效；用失败的新版本核对未误发布，且旧的已发布版本仍可检索。

## M1 · 让同一知识库通过 MCP 可用

- [ ] 保留 `mcp_server.py` 的工具接口及 `knowledge_service.py` 数据边界。用现有 `mcp_client.py` 或等价客户端对隔离实例做真实 HTTP 握手、列工具、搜索并读取 W2 文档；以 `document_id`、`version_id`、`chunk_id` 和原文确认两端读的是同一已发布内容。
- [ ] 核对身份、工具返回与传输错误：无凭据/无效凭据返回 `401`；账号 B 搜不到测试账号 A 的独占事实，且持有 A 的片段 ID 也不能读取；无效 `top_k`、无结果及上游失败均可区分。核对允许来源、回环监听与反代 HTTPS 设置。只记录验证结果，不记录原始 Token。
- [x] 个人中心提供令牌签发、轮换、撤销及写权限开关。见 [使用说明](../README.md#个人中心)。
- [ ] 用隔离实例验证轮换和撤销后旧令牌失效、重新签发后权限符合预期。
- [ ] 用实际客户端验收同样流程，并记录支持的传输方式、配置方式和限制。协议参考：[MCP Streamable HTTP](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports)。

## R1 · 两端联调与发布验收

- [ ] 在同一隔离环境完成一条联合场景：浏览器上传并发布文件第 1 版 → 在网页查看、修改原文并保存为文件第 2 版 → 第 2 版未发布时 Web 与 MCP 仍读第 1 版 → 处理并发布第 2 版后两端均读取新版 → 网页仍可打开第 1 版历史原文，旧回答引用仍指向原版本。账号 B 通过 Web 和 MCP 均无法访问该资料；处理失败、凭据失效、后端异常能在各端得到可理解的结果。
- [ ] 记录实际版本、环境、测试账号范围、代码入口、用例及结果。应用回归运行 `.\.venv\Scripts\python.exe -B -m unittest discover -s tests -v`，单独保存前端构建和实际客户端证据。
- [ ] 准备测试环境安装、健康检查、生产发布及回退说明，参考[部署交接](../HANDOFF.md)。先完成可审查的发布候选，实际部署及公网写入验收单独确认；本计划不能视为已经部署授权或已经公网验证。公网发布时复测实际用于交付的 Web 与 MCP 入口。

## 接续约定

- 本文是产品交付主计划。[RAG 后端与 LangChain Agent](RAG-AGENT.md)保留既有证据及学习任务；等产品主线验收后恢复 Agent 对照和面试稿。
- 每完成一项才勾选，记录日期、环境、验证方式、实际结果和第一个未通过的环节。区分静态检查、单测、真实后端、浏览器及真实 MCP 客户端、已发布的公网证据。
- 本项目根目录是 `C:\PersonalRAG-v2`。文中的「第 1 版」「第 2 版」是同一文件的历史版本，不是两个项目目录。
