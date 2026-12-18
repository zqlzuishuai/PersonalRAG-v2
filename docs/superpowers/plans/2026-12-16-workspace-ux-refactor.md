# 登录后工作区 UX 重构 实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 按 [设计文档](../specs/2026-12-15-workspace-ux-refactor-design.md) 重构登录后工作区：统一反馈、确认和页面结构，补充引导，删除冗余文案。

**Architecture:** 阶段 1 新增 `src/data/` 下的共用模块（toast、确认、未保存拦截、入门清单）和 App 级宿主组件，并重做共用框架。阶段 2–4 分别改写各页面，每页的样式放在各自的 `src/styles/pages/*.css` 里，避免并行修改时在 `workspace.css` 上冲突。阶段 5 收尾。

**Tech Stack:** Vue 3.5 `<script setup>`、vue-router 5、reka-ui 2、naive-ui 2.45（只在资料库系列使用）、lucide-vue-next（通过 AppIcon 使用）、node:test。

## Global Constraints

- 不改后端或 API；不伪造数据（不显示全库总数，进度以真实轮询为准）。
- 保留墨绿 token：`--work-brand #326b50` 等，见 `workspace.css:3`。
- 视图里新 import 的 JS 必须位于 `src/data/`。测试只会把 `../data/` 改写成 `./src/data/`，其他相对路径的 JS import 在测试中会失败。
- 子 `.vue` 组件在测试里会被替换成空组件，测试要断言的文案必须写在视图模板里。
- AccountView 和 ProfileView 不能引入 naive-ui、reka-ui 或 `<Teleport>`，也不能使用 `window.confirm` 或 `document.querySelector`，因为测试用的是无 DOM 渲染器。
- ProfileView 里只能有一个 `<details>`，也就是黑名单。
- LibraryView 和 DocumentView 引入的 naive 组件只能是 NConfigProvider、NButton、NInput、NSelect、NTag、NAlert、NEmpty、NDataTable；引入的 reka 组件只能是 DropdownMenu 五件套。增加其他组件时必须同步修改 `tests/source-type.test.mjs` 里的 stub。naive 的 import 必须写成单行 `import {…} from 'naive-ui'`。
- `src/data/` 下的模块要能在 Node 中导入：不能在顶层访问 `window`、`document` 或 `localStorage`，访问前必须先判断。
- 所有动效都要提供 `prefers-reduced-motion: reduce` 降级。窄屏断点是 760px。
- 测试断言过的文案、id、data 属性保持不变。确实需要改时，同步修改测试，并在报告中列出改了什么。
- 验证命令（在 `frontend/` 下执行）：`npm.cmd test` 必须全部通过；`npm.cmd run build -- --configLoader native` 必须成功。

---

## 共用接口（阶段 1 产出，后续阶段直接使用）

```js
// src/data/feedback.js
export const toasts            // reactive array: {id, tone:'success'|'error'|'info', message, duration}
export const notify = { success(msg, opts?), error(msg, opts?), info(msg, opts?) }  // 返回 id
export function dismissToast(id)
export function clearToasts()

// src/data/confirm.js
export function confirmAction({ title, message, confirmText='确定', cancelText='取消', tone='default'|'danger' }): Promise<boolean>
export function setConfirmHandler(fn|null)   // ConfirmHost 挂载时注册；测试可以注入 async () => true
// 没有注册 handler 时直接 resolve(true)

// src/data/unsavedGuard.js
export function registerDirty(key: string, isDirty: () => boolean): () => void   // 返回注销函数
export function hasUnsavedChanges(): boolean
export async function confirmDiscard(): Promise<boolean>   // 没有未保存修改时返回 true，否则调用 confirmAction

// src/data/onboarding.js
export const ONBOARDING_STEPS  // [{key:'upload'|'process'|'search'|'mcp', title, description, actionLabel, to}]
export const onboarding        // reactive {userId, done:{upload,process,search,mcp}, dismissed}
export function setOnboardingUser(userId, storage = globalThis.localStorage)
export function markOnboardingStep(key)
export function dismissOnboarding()
export function reopenOnboarding()
export function onboardingProgress(): {done:number,total:number,complete:boolean}
```

App 级组件：`ToastHost.vue`、`ConfirmHost.vue`、`OnboardingCard.vue`（props：`variant: 'inline'|'popover'`，emits：`navigate`）。

页面结构的 CSS 约定（写在 `src/styles/shell.css`）：

```html
<header class="page-head">
  <div class="page-head-text"><h1>…</h1><p class="page-lede">一句话描述（≤30 字）</p></div>
  <div class="page-head-actions">…</div>      <!-- 可选；Account 和 Profile 用它代替 Teleport -->
</header>
```

其他可复用的类：
- `.surface-card`：白底卡片，圆角 12px，带细边框。
- `.skeleton-line`、`.skeleton-block`：骨架屏，带微光动画。
- `.empty-state`（内含 `.empty-state-icon`、`h3`、`p`、`.empty-state-actions`）。
- `.step-flow` 与 `.step-flow-item[data-state="done"|"current"|"todo"]`：步骤条。
- `.hint-tip`：带 `title` 的小问号提示。
- `.kbd`：键盘按键样式。
- `.visually-hidden`。

新增的 AppIcon 名称：`menu`、`check-circle`、`circle`、`info`、`alert`、`x-circle`、`cloud-upload`、`history`、`wand`、`eye`、`arrow-right`、`shield`、`rocket`、`lock`、`unlock`、`wrap`、`clock`、`tag`、`pencil`、`undo`、`hash`、`list-checks`、`layers`、`settings`、`play`、`enter`、`plug`、`more`、`file-up`、`inbox`、`ban`、`chevron-down`、`loader`、`rotate`、`minus`、`download`、`help`、`lightbulb`、`party`、`book`。

---

### Task 1：共用模块（阶段 1）
**Files:** 新建 `src/data/{feedback,confirm,unsavedGuard,onboarding}.js`；新建 `tests/{feedback,confirm,unsaved-guard,onboarding}.test.mjs`
- [ ] 先写失败测试：覆盖队列上限 3、相同文案去重、按时长过期（用 fake timers 或注入的 `now`）；confirm 没有 handler 时返回 true、注入 handler 后生效；guard 的注册、注销与 `confirmDiscard` 行为；onboarding 的步骤标记、持久化、按用户隔离、关闭与重新打开。
- [ ] 实现上述模块，然后执行 `npm.cmd test`，确认全部通过。

### Task 2：宿主组件与共用框架（阶段 1）
**Files:**
- 新建 `src/components/{ToastHost,ConfirmHost,OnboardingCard}.vue`、`src/styles/shell.css`、`src/styles/pages/{library,document,search,trash,account,profile}.css`
- 修改 `src/App.vue`、`src/main.js`、`src/components/AppIcon.vue`、`src/components/WorkOverlay.vue`

内容：
- [ ] App 挂载 ToastHost 和 ConfirmHost。
- [ ] `router.beforeEach` 接入 `confirmDiscard`，跳转 `/login` 时直接放行。
- [ ] 根据 `workspaceUserId` 调用 `setOnboardingUser`。
- [ ] 侧栏去掉"资料空间"标题；当前导航项加上指示条；入门进度胶囊点开后以 reka Popover 显示 OnboardingCard；账号行和退出按钮合并为一行。
- [ ] 窄屏下侧栏改为抽屉：汉堡按钮打开；打开后在主区域设置 `inert`；按 Esc 或切换路由时关闭。
- [ ] 顶栏的 `workspace-heading` 改为 `nav > ol` 面包屑，并加 `aria-current`。
- [ ] 页脚改为一行。
- [ ] WorkOverlay 不再使用 `window.confirm`，改为 `confirmAction`。
- [ ] 退出登录失败时用 toast 提示。
- [ ] 执行测试与构建，并在预览服务上截图检查 1440px 和 390px 两个宽度。

### Task 3：资料库与详情（阶段 2，并行 A）
范围：`LibraryView.vue`、`LibraryTable.vue`、`LibrarySkeleton.vue`、`FolderTree*.vue`、`DocumentView.vue`、`data/libraryScope.js`、新增 `data/uploadQueue.js`、`styles/pages/{library,document}.css`、`tests/{source-type,library-scope}.test.mjs` 及新测试。按设计文档 §4.1、§4.2 实现：
- 总览卡：调用 `GET /api/documents?scope=all&limit=5` 获取最近更新。
- 筛选：可折叠的"筛选"面板，按钮上显示已启用的筛选数。
- 拖拽上传：支持多文件，写成 `uploadQueue.js` 纯函数（校验 .txt/.md、≤10 MiB），并为它写测试。
- `?upload=1` 时自动打开上传面板，打开后从 URL 中移除该参数。
- OnboardingCard（inline）只在根目录显示。
- 成功提示改用 toast，回收确认改用 `confirmAction`。
- 详情页：面包屑 Teleport 到顶栏，动作区 Teleport 到 `#workspace-actions`；版本历史改为时间线；处理按钮加说明；处理失败时给出下一步提示和"上传新版本"按钮；原文阅读器支持复制和自动换行。
- 上传成功调用 `markOnboardingStep('upload')`，处理成功调用 `markOnboardingStep('process')`。

### Task 4：检索与回收站（阶段 3，并行 B）
范围：`SearchView.vue`、`TrashView.vue`、新增 `data/searchHighlight.js`（含测试）、新增 `data/searchHistory.js`（含测试）、`styles/pages/{search,trash}.css`。按设计文档 §4.3、§4.4 实现：
- 检索：Ctrl/⌘+Enter 提交；结果数量改为 5/10/20 分段选择；最近查询标签；片段内高亮查询词；复制片段。
- 检索成功调用 `markOnboardingStep('search')`。
- 回收站：tab 使用 `role=tablist`，支持方向键切换；恢复成功用 toast 提示并播放收起动画。
- 删除页内的返回链接和重复说明。

### Task 5：账号与画像（阶段 4，并行 C）
范围：`AccountView.vue`、`ProfileView.vue`、`styles/pages/{account,profile}.css`、`tests/{account-register,profile-view}.test.mjs`。按设计文档 §4.5、§4.6 实现：
- 账号页：
  - 锚点导航分三块（个人资料 / MCP 接入 / 安全）；MCP 区加三步引导卡。
  - 技术细节收进 `<details>`，但测试要求的文案必须保留。
  - 加载失败时提供重试；剪贴板不可用时的降级处理；昵称和密码表单接入未保存拦截。
  - 令牌已签发时调用 `markOnboardingStep('mcp')`。
- 画像页：
  - 流程指引（提取 → 审校 → 正式画像）；"画像是什么"说明，可关闭。
  - tab 加 roving tabindex 和方向键切换。
  - 规则配置分组，有修改时底部出现粘性保存栏（保留 `save-config-btn`）。
  - 正式画像和规则配置接入未保存拦截。
  - 放弃草稿、删除维度前调用 `confirmAction`（测试里用 `setConfirmHandler` 注入）。
  - 精简文案。
- 不能修改 `tests/source-type.test.mjs`（由 Task 3 负责），AccountView 必须继续满足其中的断言。

### Task 6：收尾（阶段 5）
- [ ] 删除死样式（`.desk-overview`、`.library-documents::before`、`.rail-note` 等），以及没有任何文件引用的 `src/styles.css`。
- [ ] 全站检查文案；检查减少动态效果下的表现；在窄屏下逐页过一遍。
- [ ] 最终执行测试、构建，并在浏览器中验证。
