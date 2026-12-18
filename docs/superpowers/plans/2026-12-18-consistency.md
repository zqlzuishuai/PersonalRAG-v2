# 一致性修复与回归计划（已确认 A/A/A/B/A/A）

1. tests/test_ingest_service.py、test_web_dsh_api.py：先复现 V1 发布后 V2 跳过处理；documents.py 按版本判断，dsh_parser.py 为长键保留稳定摘要；检查失败、复用、自动处理关闭。
2. init_sql/11_consistency.sql、knowledge_service.py：记录发布证据，只回填当前活动运行；MCP 搜索仅当前，按 ID 可追溯有证据的历史，拒绝已删除、跨用户、仅成功未发布。
3. tests/test_profile_service.py、profile_service.py、ProfileView.vue：以最新原文提取，启用检查、单草稿、正式版本与配置绑定，修改即失效且不记录去重；停用不影响读取。
4. processing.py、answer_runs.py、chat_service.py、profile_service.py：查询或新请求时按 15/10/30 分钟回收，拒绝过期写回，手动重试保留失败记录。
5. 运行 python -B -m unittest discover -s tests、frontend 下 npm test 和构建；仅隔离数据库验证迁移与回滚。同步 docs/PRODUCT.md，区分模拟与实际验收，不部署。
