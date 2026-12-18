# 业务一致性回归（2026-12-18）

在项目根目录执行。隔离测试只针对独立内存库，不读取业务数据库地址。临时目录安装仅用于验收，不加入前端依赖；需要空闲的 127.0.0.1:57793。完成后清理本次新建的临时目录。

```powershell
.\.venv\Scripts\python.exe -B -m unittest discover -s tests
npm.cmd --prefix frontend test
$env:RAG_PGLITE_DIR = (New-Item -ItemType Directory -Path (Join-Path $env:TEMP ([guid]::NewGuid()))).FullName
npm.cmd install --prefix $env:RAG_PGLITE_DIR --ignore-scripts --no-audit --no-fund @electric-sql/pglite@0.6.3 @electric-sql/pglite-pgvector@0.1.3 @electric-sql/pglite-socket@0.3.4
.\.venv\Scripts\python.exe -B -m unittest tests.acceptance_consistency -v
```

- [验收脚本](../../tests/acceptance_consistency.py) 使用 PostgreSQL 19 PGlite、pgvector、真实 SQL 约束、事务和应用角色；加载 01、10、11，去掉 psql 指令并仅在测试副本中适配内存库库名。验证 11 回滚与重复执行、旧草稿失效、当前发布记录回填、未发布拒读、历史追溯、回收与跨租户拒读、超时回收、手动重试、画像开关与增量去重。
- Web DSH 确认接口 → 真实原文及分块 → 模拟向量服务故障 → 保留 V1 → 复用 V2 手动重试 → MCP 工具读取 V1/V2。身份注入、模型与向量均为测试替身；MCP 使用进程内工具调用。检索范围验证到 searchable_chunks 视图，不验证 BM25、召回质量或真实客户端传输。
- 不是原生 PostgreSQL 18 多连接并发验收，不替代生产库迁移演练。未连接生产环境。

## 云端 PostgreSQL 18.6 隔离复测

通过 SSH 转发 15433 使用云端原生 PostgreSQL 临时空库，当前工作区代码在本机执行，业务连接使用应用角色。未复制生产数据，未在生产库应用迁移。临时验收适配器沿用上述 7 项场景，改用独立连接，加测以下 3 项双线程并发场景，共 10/10 通过（38.396 秒，单轮，不是压力测试）：

- 同源相同内容并发写入，再并发处理：同一版本、一个处理运行、一个可检索片段。
- 同一会话相同请求 ID 并发提交：一个运行、一条问题，另一请求复用。
- 同用户并发提取，再让草稿应用与手工保存竞争同一 revision：仅一个有效草稿、一个写入成功，版本仅增加一次。

加载 01、10，验证 11 事务回滚保留两份旧草稿，随后执行两次 11。测试后已删除临时库并核对不存在。身份、模型、向量仍使用测试替身；未做线上客户端、真实模型或生产数据迁移验证。以上原生库临时适配器未纳入默认测试命令。
