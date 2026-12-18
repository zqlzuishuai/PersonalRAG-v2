import assert from 'node:assert/strict'
import { readFile, writeFile, unlink } from 'node:fs/promises'
import test from 'node:test'
import { parse, compileScript } from '@vue/compiler-sfc'
import { createRenderer, defineComponent, h, nextTick } from 'vue'
import {
  addUniqueListItem,
  computeProfileDiff,
  removeListItem,
  validateCustomDimension,
} from '../src/data/profileMemory.js'

if (!globalThis.Document) globalThis.Document = class Document {}
if (!globalThis.document) globalThis.document = Object.assign(new globalThis.Document(), { activeElement: null })

function node(type, text = '') {
  return {
    type,
    tagName: type.toUpperCase(),
    text,
    props: {},
    style: {},
    children: [],
    parent: null,
    addEventListener() {},
    getRootNode() { return globalThis.document },
  }
}

const renderer = createRenderer({
  insertStaticContent(content, parent, anchor) {
    const n = node('#static', content)
    n.parent = parent
    const index = anchor ? parent.children.indexOf(anchor) : -1
    parent.children.splice(index < 0 ? parent.children.length : index, 0, n)
    return [n, n]
  },
  createElement: (type) => node(type),
  createText: (text) => node('#text', text),
  createComment: (text) => node('#comment', text),
  setText(n, text) { n.text = text },
  setElementText(n, text) { n.text = text; n.children = [] },
  parentNode: (n) => n.parent,
  nextSibling: (n) => n.parent?.children[n.parent.children.indexOf(n) + 1] ?? null,
  patchProp(n, key, _old, value) { n.props[key] = value },
  insert(n, parent, anchor = null) {
    if (n.parent) n.parent.children.splice(n.parent.children.indexOf(n), 1)
    n.parent = parent
    const index = anchor ? parent.children.indexOf(anchor) : -1
    parent.children.splice(index < 0 ? parent.children.length : index, 0, n)
  },
  remove(n) { if (n.parent) n.parent.children.splice(n.parent.children.indexOf(n), 1) },
})

function findAll(root, predicate, out = []) {
  if (predicate(root)) out.push(root)
  for (const child of root.children) findAll(child, predicate, out)
  return out
}

function find(root, predicate) {
  return findAll(root, predicate)[0]
}

function text(root) {
  return root.text + root.children.map(text).join('')
}

async function flush() {
  for (let i = 0; i < 6; i++) {
    await Promise.resolve()
    await nextTick()
  }
}

const RouterLinkStub = defineComponent({
  inheritAttrs: false,
  props: ['to'],
  setup(props, { attrs, slots }) {
    return () => h('a', { ...attrs, 'data-to': typeof props.to === 'string' ? props.to : JSON.stringify(props.to) }, slots.default?.())
  },
})

let cachedProfileView = null
async function loadProfileView(routerMock) {
  globalThis.__profileTestRouterMock = routerMock
  if (cachedProfileView) return cachedProfileView
  const source = await readFile(new URL('../src/views/ProfileView.vue', import.meta.url), 'utf8')
  const { descriptor } = parse(source)
  globalThis.__profileTestRouter = () => ({
    useRouter: () => globalThis.__profileTestRouterMock.useRouter(),
  })
  const compiled = compileScript(descriptor, { id: 'profile-view-test', inlineTemplate: true }).content
    .replace(/import\s+\{([^}]+)\}\s+from\s+['"]vue-router['"];?/g,
      'const {$1} = globalThis.__profileTestRouter();')
    .replace(/import\s+(\w+)\s+from\s+['"][^'"]+\.vue['"];?/g,
      'const $1 = { render: () => null };')
    .replaceAll('../data/', './src/data/')
  const moduleUrl = new URL(`../.profile-view-test-${process.pid}.mjs`, import.meta.url)
  try {
    await writeFile(moduleUrl, compiled)
    cachedProfileView = (await import(moduleUrl.href)).default
    return cachedProfileView
  } finally {
    await unlink(moduleUrl).catch(() => {})
  }
}

function makeDefaultConfig() {
  return {
    user_id: '11111111-1111-4111-8111-111111111111',
    enabled: true,
    source_types: ['conversation'],
    provider_filters: [],
    folder_ids: ['aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'],
    tag_filters: [],
    dimensions: [
      { key: 'general', label: '总体概览', value_type: 'text', enabled: true, builtin: true, description: '总体情况' },
      { key: 'hardware', label: '硬件设备', value_type: 'list', enabled: false, builtin: true, description: '常用设备' },
      { key: 'software', label: '软件与工具', value_type: 'list', enabled: true, builtin: true, description: '软件工具' },
      { key: 'skill', label: '技术栈与技能', value_type: 'list', enabled: true, builtin: true, description: '技术能力' },
      { key: 'preference', label: '使用与工程偏好', value_type: 'text', enabled: true, builtin: true, description: '工程偏好' },
      { key: 'legacy_focus', label: '历史关注点', value_type: 'list', enabled: true, builtin: false, description: '旧自定义维度' },
    ],
    extra_instructions: '只提炼有明确事实依据的内容',
    max_input_tokens: 16000,
    collapse_long_blocks: true,
    config_hash: 'hash-v1',
    updated_at: '2026-12-11T09:00:00Z',
  }
}

function makeMemory(overrides = {}) {
  return {
    user_id: '11111111-1111-4111-8111-111111111111',
    profile_data: {
      general: 'Python 与 Vue 开发者',
      software: ['PostgreSQL', 'Vite'],
      skill: ['Python', 'Java'],
      preference: '偏好简洁结构',
      legacy_focus: ['RAG'],
    },
    locked_keys: ['preference', 'legacy_focus'],
    rejected_items: {
      skill: ['PHP'],
      legacy_focus: ['Noise'],
    },
    revision: 2,
    last_extracted_at: '2026-12-11T08:30:00Z',
    updated_at: '2026-12-11T09:00:00Z',
    pending_source_count: 3,
    pending_review_run: null,
    ...overrides,
  }
}

function makePendingRun(overrides = {}) {
  return {
    id: 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb',
    status: 'pending_review',
    config_hash: 'hash-v1',
    model_config: { model: 'deepseek-chat', batches: 1, total_tokens: 1200, merge_called: true },
    source_version_ids: ['cccccccc-cccc-4ccc-8ccc-cccccccccccc'],
    source_summaries: [
      {
        document_id: 'dddddddd-dddd-4ddd-8ddd-dddddddddddd',
        version_id: 'cccccccc-cccc-4ccc-8ccc-cccccccccccc',
        version_no: 2,
        title: '关于 FastAPI 架构的讨论',
        source_type: 'conversation',
        provider: 'dsh',
        updated_at: '2026-12-11T09:15:00Z',
      },
    ],
    extracted_delta: {
      general: '专注 FastAPI 与 RAG 系统开发',
      skill: ['Python', 'FastAPI'],
    },
    proposed_profile: {
      general: 'Python 与 Vue 开发者，专注 FastAPI 与 RAG 系统',
      software: ['PostgreSQL', 'Vite'],
      skill: ['Python', 'FastAPI', 'Java'],
      preference: '偏好简洁结构',
      legacy_focus: ['RAG'],
    },
    error_code: null,
    error_summary: null,
    created_at: '2026-12-11T09:20:00Z',
    finished_at: '2026-12-11T09:20:05Z',
    reviewed_at: null,
    ...overrides,
  }
}

test('profileMemory pure helpers validate custom dimensions, deduplicate lists, and compute diffs', () => {
  const existing = ['general', 'hardware', 'software', 'skill', 'preference']
  assert.equal(
    validateCustomDimension(
      { key: 'learning_goal', label: '学习目标', value_type: 'list', description: '当前学习计划' },
      existing,
    ),
    null,
  )
  assert.ok(validateCustomDimension({ key: 'General', label: 'x', value_type: 'text', description: 'y' }, existing))
  assert.ok(validateCustomDimension({ key: '1abc', label: 'x', value_type: 'text', description: 'y' }, existing))
  assert.ok(validateCustomDimension({ key: 'a', label: 'x', value_type: 'text', description: 'y' }, existing))
  assert.ok(validateCustomDimension({ key: 'bad-key', label: 'x', value_type: 'text', description: 'y' }, existing))
  assert.ok(validateCustomDimension({ key: 'general', label: '重复', value_type: 'text', description: 'y' }, existing))
  assert.ok(validateCustomDimension({ key: 'ok_key', label: '  ', value_type: 'text', description: 'y' }, existing))
  assert.ok(validateCustomDimension({ key: 'ok_key', label: 'x', value_type: 'number', description: 'y' }, existing))
  assert.ok(validateCustomDimension({ key: 'ok_key', label: 'x', value_type: 'text', description: '  ' }, existing))
  assert.ok(
    validateCustomDimension(
      { key: 'too_many', label: 'x', value_type: 'text', description: 'y' },
      Array.from({ length: 20 }, (_, i) => `k_${i}`),
    ),
  )

  const original = ['Python', 'Vue']
  const added = addUniqueListItem(original, '  python ')
  assert.deepEqual(added, ['Python', 'Vue'])
  assert.deepEqual(addUniqueListItem(original, ' FastAPI '), ['Python', 'Vue', 'FastAPI'])
  assert.deepEqual(addUniqueListItem(original, '   '), ['Python', 'Vue'])
  assert.deepEqual(original, ['Python', 'Vue'])

  const removed = removeListItem(original, 'python')
  assert.deepEqual(removed, ['Vue'])
  assert.deepEqual(original, ['Python', 'Vue'])

  const dims = [
    { key: 'general', label: '总体概览', value_type: 'text', enabled: true },
    { key: 'hardware', label: '硬件设备', value_type: 'list', enabled: false },
    { key: 'skill', label: '技术栈与技能', value_type: 'list', enabled: true },
  ]
  const diffs = computeProfileDiff(
    dims,
    { general: 'Python 开发者', hardware: ['RTX 4090'], skill: ['Python', 'Java'] },
    { general: 'Python 与 Rust 开发者', hardware: ['RTX 4090', 'Mac'], skill: ['python', 'Rust'] },
  )
  assert.equal(diffs.length, 2)
  assert.deepEqual(diffs[0], {
    key: 'general',
    label: '总体概览',
    value_type: 'text',
    changed: true,
    currentValue: 'Python 开发者',
    proposedValue: 'Python 与 Rust 开发者',
    addedItems: [],
    removedItems: [],
  })
  assert.deepEqual(diffs[1], {
    key: 'skill',
    label: '技术栈与技能',
    value_type: 'list',
    changed: true,
    currentValue: ['Python', 'Java'],
    proposedValue: ['python', 'Rust'],
    addedItems: ['Rust'],
    removedItems: ['Java'],
  })
})

test('ProfileView edits memory, locks dimensions, blacklists removed items, and preserves input on 409 conflict', async () => {
  const ProfileView = await loadProfileView({ useRouter: () => ({ replace: async () => {} }) })
  const previousFetch = globalThis.fetch
  const requests = []
  let memoryCall = 0
  let conflictOnNextPut = false

  globalThis.fetch = async (url, options = {}) => {
    const method = options.method || 'GET'
    const body = options.body ? JSON.parse(options.body) : null
    requests.push({ url, method, body })

    if (url === '/api/profile/config' && method === 'GET') {
      return { ok: true, status: 200, json: async () => makeDefaultConfig() }
    }
    if (url === '/api/profile/memory' && method === 'GET') {
      memoryCall += 1
      if (memoryCall === 1) {
        return { ok: true, status: 200, json: async () => makeMemory() }
      }
      return {
        ok: true,
        status: 200,
        json: async () => makeMemory({
          revision: 5,
          profile_data: {
            general: '服务端最新画像内容',
            software: ['PostgreSQL', 'Vite'],
            skill: ['Python', 'TypeScript'],
            preference: '偏好简洁结构',
            legacy_focus: ['RAG'],
          },
        }),
      }
    }
    if (url.startsWith('/api/profile/extractions?') && method === 'GET') {
      return { ok: true, status: 200, json: async () => ({ runs: [] }) }
    }
    if (url === '/api/profile/memory' && method === 'PUT') {
      if (conflictOnNextPut) {
        return {
          ok: false,
          status: 409,
          json: async () => ({ error: '正式画像版本已更新，请刷新后重试', code: 'revision_conflict' }),
        }
      }
      return {
        ok: true,
        status: 200,
        json: async () => makeMemory({
          revision: 3,
          profile_data: body.profile_data,
          locked_keys: body.locked_keys,
          rejected_items: body.rejected_items,
        }),
      }
    }
    return { ok: false, status: 404, json: async () => ({ error: 'not found' }) }
  }

  const root = node('root')
  const app = renderer.createApp(ProfileView)
  app.component('RouterLink', RouterLinkStub)
  app.mount(root)
  await flush()

  try {
    // 禁用维度 hardware 不应在正式画像表单展示
    assert.equal(find(root, (n) => n.props.id === 'memory-add-hardware'), undefined)
    assert.match(text(root), /总体概览/)
    assert.match(text(root), /技术栈与技能/)

    // 编辑文本维度
    const generalInput = find(root, (n) => n.props.id === 'memory-text-general')
    generalInput.props['onUpdate:modelValue']('全栈工程师')
    await nextTick()

    // 锁定 general 维度
    const generalSection = find(root, (n) => n.props['data-dimension-key'] === 'general')
    const lockBtn = find(generalSection, (n) => n.type === 'button' && text(n).includes('锁定'))
    await lockBtn.props.onClick()
    await nextTick()
    assert.equal(lockBtn.props['aria-pressed'], 'true')

    // 给 skill 添加 TypeScript，勾选加入黑名单并移除 Java
    const skillSection = find(root, (n) => n.props['data-dimension-key'] === 'skill')
    const skillAddInput = find(skillSection, (n) => n.props.id === 'memory-add-skill')
    skillAddInput.props['onUpdate:modelValue']('TypeScript')
    await nextTick()
    const skillAddBtn = find(skillSection, (n) => n.type === 'button' && n.props['data-action'] === 'add-memory-item')
    await skillAddBtn.props.onClick()
    await nextTick()

    const rejectCheckbox = find(skillSection, (n) => n.props.id === 'memory-reject-on-remove-skill')
    await rejectCheckbox.props.onChange({ target: { checked: true } })
    await nextTick()

    const removeJavaBtn = find(skillSection, (n) => n.type === 'button' && n.props['data-remove-item'] === 'Java')
    assert.ok(removeJavaBtn)
    await removeJavaBtn.props.onClick()
    await flush()

    // 黑名单折叠区域应展示 Java
    const detailsEl = find(root, (n) => n.type === 'details')
    assert.ok(detailsEl)
    assert.match(text(detailsEl), /Java/)

    // 从黑名单折叠区域移出 PHP
    const unrejectPhpBtn = find(detailsEl, (n) => n.type === 'button' && n.props['aria-label'] === '从黑名单移出 PHP')
    assert.ok(unrejectPhpBtn)
    await unrejectPhpBtn.props.onClick()
    await nextTick()

    // 保存正式画像（携带 expected_revision=2）
    const saveBtn = find(root, (n) => n.props.id === 'save-memory-btn')
    await saveBtn.props.onClick()
    await flush()

    const putReq = requests.find((r) => r.url === '/api/profile/memory' && r.method === 'PUT')
    assert.ok(putReq)
    assert.equal(putReq.body.expected_revision, 2)
    assert.equal(putReq.body.profile_data.general, '全栈工程师')
    assert.deepEqual(putReq.body.profile_data.skill, ['Python', 'TypeScript'])
    assert.ok(putReq.body.locked_keys.includes('general'))
    assert.deepEqual(putReq.body.rejected_items.skill, ['Java'])

    // 模拟 409 乐观锁冲突：保留当前未保存表单内容并提示刷新
    conflictOnNextPut = true
    find(root, (n) => n.props.id === 'memory-text-general').props['onUpdate:modelValue']('冲突时不应丢失的草稿')
    await nextTick()
    await find(root, (n) => n.props.id === 'save-memory-btn').props.onClick()
    await flush()

    assert.match(text(root), /版本已更新|冲突/)
    assert.equal(find(root, (n) => n.props.id === 'memory-text-general').value, '冲突时不应丢失的草稿')
    const refreshBtn = find(root, (n) => n.props.id === 'refresh-memory-btn')
    assert.ok(refreshBtn, 'should render refresh button on revision conflict')
    await refreshBtn.props.onClick()
    await flush()

    assert.equal(find(root, (n) => n.props.id === 'memory-text-general').value, '服务端最新画像内容')
  } finally {
    app.unmount()
    globalThis.fetch = previousFetch
  }
})

test('ProfileView runs incremental extraction, displays diff & source links, and applies or discards draft', async () => {
  const ProfileView = await loadProfileView({ useRouter: () => ({ replace: async () => {} }) })
  const previousFetch = globalThis.fetch
  const requests = []
  const pendingRun = makePendingRun()
  const failedRun = makePendingRun({
    id: 'eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee',
    status: 'failed',
    error_code: 'TimeoutError',
    error_summary: '模型请求超时，请稍后重试',
  })

  globalThis.fetch = async (url, options = {}) => {
    const method = options.method || 'GET'
    const body = options.body ? JSON.parse(options.body) : null
    requests.push({ url, method, body })

    if (url === '/api/profile/config' && method === 'GET') {
      return { ok: true, status: 200, json: async () => makeDefaultConfig() }
    }
    if (url === '/api/profile/memory' && method === 'GET') {
      return { ok: true, status: 200, json: async () => makeMemory() }
    }
    if (url.startsWith('/api/profile/extractions?') && method === 'GET') {
      return { ok: true, status: 200, json: async () => ({ runs: [failedRun] }) }
    }
    if (url === '/api/profile/extractions' && method === 'POST') {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          status: 'pending_review',
          scanned_count: 1,
          remaining_count: 2,
          run: pendingRun,
        }),
      }
    }
    if (url === `/api/profile/extractions/${pendingRun.id}/apply` && method === 'POST') {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          status: 'applied',
          run: { ...pendingRun, status: 'applied' },
          profile: makeMemory({
            revision: 3,
            pending_source_count: 2,
            pending_review_run: null,
            profile_data: body.profile_data,
          }),
        }),
      }
    }
    if (url === `/api/profile/extractions/${pendingRun.id}/discard` && method === 'POST') {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          status: 'discarded',
          run: { ...pendingRun, status: 'discarded' },
        }),
      }
    }
    return { ok: false, status: 404, json: async () => ({ error: 'not found' }) }
  }

  const root = node('root')
  const app = renderer.createApp(ProfileView)
  app.component('RouterLink', RouterLinkStub)
  app.mount(root)
  await flush()

  try {
    await find(root, (n) => n.props.id === 'tab-extract').props.onClick()
    await flush()

    assert.match(text(root), /待提取资料/)
    assert.match(text(root), /模型请求超时，请稍后重试/)

    // 触发一次增量提取
    await find(root, (n) => n.props.id === 'run-extraction-btn').props.onClick()
    await flush()

    assert.ok(requests.some((r) => r.url === '/api/profile/extractions' && r.method === 'POST'))
    assert.equal(find(root, (n) => n.props.id === 'run-extraction-btn').props.disabled, true)
    await find(root, (n) => n.props.id === 'run-extraction-btn').props.onClick()
    assert.equal(requests.filter((r) => r.url === '/api/profile/extractions' && r.method === 'POST').length, 1)
    assert.match(text(root), /关于 FastAPI 架构的讨论/)
    assert.match(text(root), /FastAPI/)

    // 验证来源链接指向 /documents/:documentId
    const sourceLink = find(root, (n) => n.type === 'a' && n.props['data-to'] === '/documents/dddddddd-dddd-4ddd-8ddd-dddddddddddd')
    assert.ok(sourceLink, 'should render RouterLink to source document detail')

    // 审校后微调并应用更新
    const reviewGeneral = find(root, (n) => n.props.id === 'review-text-general')
    reviewGeneral.props['onUpdate:modelValue']('审校微调后的总体概览')
    await nextTick()

    await find(root, (n) => n.props.id === 'apply-extraction-btn').props.onClick()
    await flush()

    const applyReq = requests.find((r) => r.url === `/api/profile/extractions/${pendingRun.id}/apply`)
    assert.ok(applyReq)
    assert.equal(applyReq.body.expected_revision, 2)
    assert.equal(applyReq.body.profile_data.general, '审校微调后的总体概览')
    assert.equal(find(root, (n) => n.props.id === 'apply-extraction-btn'), undefined)

    // 再次提取并点击「放弃草稿」
    await find(root, (n) => n.props.id === 'run-extraction-btn').props.onClick()
    await flush()
    const discardBtn = find(root, (n) => n.props.id === 'discard-extraction-btn')
    assert.ok(discardBtn)
    await discardBtn.props.onClick()
    await flush()

    assert.ok(requests.some((r) => r.url === `/api/profile/extractions/${pendingRun.id}/discard` && r.method === 'POST'))
    assert.equal(find(root, (n) => n.props.id === 'discard-extraction-btn'), undefined)
  } finally {
    app.unmount()
    globalThis.fetch = previousFetch
  }
})

test('ProfileView manages extraction config, validates custom dimensions, and prunes stale custom keys on memory save', async () => {
  const ProfileView = await loadProfileView({ useRouter: () => ({ replace: async () => {} }) })
  const previousFetch = globalThis.fetch
  const requests = []

  globalThis.fetch = async (url, options = {}) => {
    const method = options.method || 'GET'
    const body = options.body ? JSON.parse(options.body) : null
    requests.push({ url, method, body })

    if (url === '/api/profile/config' && method === 'GET') {
      return { ok: true, status: 200, json: async () => makeDefaultConfig() }
    }
    if (url === '/api/profile/memory' && method === 'GET') {
      return { ok: true, status: 200, json: async () => makeMemory() }
    }
    if (url.startsWith('/api/profile/extractions?') && method === 'GET') {
      return { ok: true, status: 200, json: async () => ({ runs: [] }) }
    }
    if (url === '/api/profile/config' && method === 'PUT') {
      return { ok: true, status: 200, json: async () => ({ ...makeDefaultConfig(), ...body }) }
    }
    if (url === '/api/profile/memory' && method === 'PUT') {
      return {
        ok: true,
        status: 200,
        json: async () => makeMemory({
          revision: 3,
          profile_data: body.profile_data,
          locked_keys: body.locked_keys,
          rejected_items: body.rejected_items,
        }),
      }
    }
    return { ok: false, status: 404, json: async () => ({ error: 'not found' }) }
  }

  const root = node('root')
  const app = renderer.createApp(ProfileView)
  app.component('RouterLink', RouterLinkStub)
  app.mount(root)
  await flush()

  try {
    await find(root, (n) => n.props.id === 'tab-config').props.onClick()
    await flush()

    // 默认选中 conversation，且禁止全部取消勾选
    const convCheckbox = find(root, (n) => n.props.id === 'config-source-conversation')
    assert.equal(convCheckbox.props.checked, true)
    await convCheckbox.props.onChange({ target: { checked: false } })
    await nextTick()
    assert.equal(convCheckbox.props.checked, true)

    // 内置维度不可删除，自定义维度可删除
    assert.equal(find(root, (n) => n.props['data-delete-dimension'] === 'general'), undefined)
    const deleteLegacyBtn = find(root, (n) => n.props['data-delete-dimension'] === 'legacy_focus')
    assert.ok(deleteLegacyBtn)
    await deleteLegacyBtn.props.onClick()
    await nextTick()

    // 新增自定义维度（先验证非法 key 拦截，再添加合法维度）
    find(root, (n) => n.props.id === 'custom-dim-key').props['onUpdate:modelValue']('BadKey')
    find(root, (n) => n.props.id === 'custom-dim-label').props['onUpdate:modelValue']('关注领域')
    await find(root, (n) => n.props.id === 'custom-dim-type').props.onChange({ target: { value: 'list' } })
    find(root, (n) => n.props.id === 'custom-dim-desc').props['onUpdate:modelValue']('长期关注的技术领域')
    await nextTick()
    await find(root, (n) => n.props.id === 'add-custom-dim-btn').props.onClick()
    await nextTick()
    assert.match(text(root), /小写字母开头/)

    find(root, (n) => n.props.id === 'custom-dim-key').props['onUpdate:modelValue']('domain_focus')
    await nextTick()
    await find(root, (n) => n.props.id === 'add-custom-dim-btn').props.onClick()
    await nextTick()

    // 调整打包参数与筛选条件并保存规则
    find(root, (n) => n.props.id === 'config-provider-filters').props['onUpdate:modelValue']('dsh, chatgpt')
    find(root, (n) => n.props.id === 'config-tag-filters').props['onUpdate:modelValue']('work')
    find(root, (n) => n.props.id === 'config-max-input-tokens').props['onUpdate:modelValue'](32000)
    await find(root, (n) => n.props.id === 'config-collapse-long-blocks').props.onChange({ target: { checked: false } })
    await nextTick()

    await find(root, (n) => n.props.id === 'save-config-btn').props.onClick()
    await flush()

    const configPut = requests.find((r) => r.url === '/api/profile/config' && r.method === 'PUT')
    assert.ok(configPut)
    assert.deepEqual(configPut.body.source_types, ['conversation'])
    assert.deepEqual(configPut.body.provider_filters, ['dsh', 'chatgpt'])
    assert.deepEqual(configPut.body.tag_filters, ['work'])
    assert.deepEqual(configPut.body.folder_ids, ['aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'])
    assert.equal(configPut.body.max_input_tokens, 32000)
    assert.equal(configPut.body.collapse_long_blocks, false)
    assert.ok(configPut.body.dimensions.some((d) => d.key === 'domain_focus' && d.builtin === false))
    assert.ok(!configPut.body.dimensions.some((d) => d.key === 'legacy_focus'))

    // 切回正式画像并保存：应自动清理已被删除的 legacy_focus 键
    await find(root, (n) => n.props.id === 'tab-memory').props.onClick()
    await flush()
    await find(root, (n) => n.props.id === 'save-memory-btn').props.onClick()
    await flush()

    const memoryPut = requests.find((r) => r.url === '/api/profile/memory' && r.method === 'PUT')
    assert.ok(memoryPut)
    assert.deepEqual(memoryPut.body.locked_keys, ['preference'])
    assert.deepEqual(memoryPut.body.rejected_items, { skill: ['PHP'] })
  } finally {
    app.unmount()
    globalThis.fetch = previousFetch
  }
})

test('ProfileView handles noop extraction and 409 extraction_in_progress / apply revision_conflict', async () => {
  const ProfileView = await loadProfileView({ useRouter: () => ({ replace: async () => {} }) })
  const previousFetch = globalThis.fetch
  let postMode = 'noop'
  let applyConflict = true
  let refreshFailOnce = true
  const pendingRun = makePendingRun()

  globalThis.fetch = async (url, options = {}) => {
    const method = options.method || 'GET'
    if (url === '/api/profile/config' && method === 'GET') {
      return { ok: true, status: 200, json: async () => makeDefaultConfig() }
    }
    if (url === '/api/profile/memory' && method === 'GET') {
      if (postMode === 'pending' && refreshFailOnce) {
        refreshFailOnce = false
        return { ok: false, status: 500, json: async () => ({ error: '刷新正式画像服务暂时不可用' }) }
      }
      return {
        ok: true,
        status: 200,
        json: async () => makeMemory({
          revision: postMode === 'pending' ? 3 : 2,
          pending_review_run: postMode === 'pending' ? pendingRun : null,
        }),
      }
    }
    if (url.startsWith('/api/profile/extractions?') && method === 'GET') {
      return { ok: true, status: 200, json: async () => ({ runs: [] }) }
    }
    if (url === '/api/profile/extractions' && method === 'POST') {
      if (postMode === 'noop') {
        return { ok: true, status: 200, json: async () => ({ status: 'noop', scanned_count: 0, remaining_count: 0, run: null }) }
      }
      if (postMode === 'busy') {
        return { ok: false, status: 409, json: async () => ({ error: '当前已有正在进行的画像提取任务，请稍后重试', code: 'extraction_in_progress' }) }
      }
      return { ok: true, status: 200, json: async () => ({ status: 'pending_review', scanned_count: 1, remaining_count: 0, run: pendingRun }) }
    }
    if (url === `/api/profile/extractions/${pendingRun.id}/apply` && method === 'POST') {
      if (applyConflict) {
        return { ok: false, status: 409, json: async () => ({ error: '正式画像版本已更新，请刷新后重试', code: 'revision_conflict' }) }
      }
      return { ok: true, status: 200, json: async () => ({ status: 'applied', run: { ...pendingRun, status: 'applied' }, profile: makeMemory({ revision: 4 }) }) }
    }
    return { ok: false, status: 404, json: async () => ({ error: 'not found' }) }
  }

  const root = node('root')
  const app = renderer.createApp(ProfileView)
  app.component('RouterLink', RouterLinkStub)
  app.mount(root)
  await flush()

  try {
    await find(root, (n) => n.props.id === 'tab-extract').props.onClick()
    await flush()

    await find(root, (n) => n.props.id === 'run-extraction-btn').props.onClick()
    await flush()
    assert.match(text(root), /没有符合条件的新资料/)

    postMode = 'busy'
    await find(root, (n) => n.props.id === 'run-extraction-btn').props.onClick()
    await flush()
    assert.match(text(root), /正在进行的画像提取任务/)

    postMode = 'pending'
    await find(root, (n) => n.props.id === 'run-extraction-btn').props.onClick()
    await flush()
    await find(root, (n) => n.props.id === 'apply-extraction-btn').props.onClick()
    await flush()
    const reviewRefreshBtn = find(root, (n) => n.props.id === 'refresh-review-memory-btn')
    assert.ok(reviewRefreshBtn, 'should render Tab 2 conflict refresh button')
    assert.equal(reviewRefreshBtn.props.disabled, false)

    // Tab 2 刷新失败时应直接把错误展示在 Tab 2 审校横幅上
    await reviewRefreshBtn.props.onClick()
    await flush()
    assert.match(text(root), /刷新正式画像服务暂时不可用/)

    // Tab 2 再次刷新成功时应在 Tab 2 展示成功提示
    await find(root, (n) => n.props.id === 'refresh-review-memory-btn').props.onClick()
    await flush()
    assert.match(text(root), /已刷新到服务端最新正式画像/)
  } finally {
    app.unmount()
    globalThis.fetch = previousFetch
  }
})

test('ProfileView isolates unsaved Tab 1 guards from Tab 2 review diff, discard, and apply', async () => {
  const ProfileView = await loadProfileView({ useRouter: () => ({ replace: async () => {} }) })
  const previousFetch = globalThis.fetch
  const pendingRun = makePendingRun()
  const applyBodies = []

  globalThis.fetch = async (url, options = {}) => {
    const method = options.method || 'GET'
    const body = options.body ? JSON.parse(options.body) : null

    if (url === '/api/profile/config' && method === 'GET') {
      return { ok: true, status: 200, json: async () => makeDefaultConfig() }
    }
    if (url === '/api/profile/memory' && method === 'GET') {
      return { ok: true, status: 200, json: async () => makeMemory({ pending_review_run: pendingRun }) }
    }
    if (url.startsWith('/api/profile/extractions?') && method === 'GET') {
      return { ok: true, status: 200, json: async () => ({ runs: [pendingRun] }) }
    }
    if (url === '/api/profile/extractions' && method === 'POST') {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          status: 'pending_review',
          scanned_count: 1,
          remaining_count: 0,
          run: pendingRun,
        }),
      }
    }
    if (url === `/api/profile/extractions/${pendingRun.id}/discard` && method === 'POST') {
      return {
        ok: true,
        status: 200,
        json: async () => ({ status: 'discarded', run: { ...pendingRun, status: 'discarded' } }),
      }
    }
    if (url === `/api/profile/extractions/${pendingRun.id}/apply` && method === 'POST') {
      applyBodies.push(body)
      return {
        ok: true,
        status: 200,
        json: async () => ({
          status: 'applied',
          run: { ...pendingRun, status: 'applied' },
          profile: makeMemory({
            revision: 3,
            pending_source_count: 0,
            pending_review_run: null,
            profile_data: body.profile_data,
            rejected_items: body.rejected_items,
          }),
        }),
      }
    }
    return { ok: false, status: 404, json: async () => ({ error: 'not found' }) }
  }

  const root = node('root')
  const app = renderer.createApp(ProfileView)
  app.component('RouterLink', RouterLinkStub)
  app.mount(root)
  await flush()

  try {
    // 在 Tab 1 未保存状态下锁定 general，并勾选黑名单移除 Java
    const generalSection = find(root, (n) => n.props['data-dimension-key'] === 'general')
    const lockGeneralBtn = find(generalSection, (n) => n.type === 'button' && text(n).includes('锁定'))
    await lockGeneralBtn.props.onClick()
    await nextTick()
    assert.equal(lockGeneralBtn.props['aria-pressed'], 'true')

    const skillSection = find(root, (n) => n.props['data-dimension-key'] === 'skill')
    await find(skillSection, (n) => n.props.id === 'memory-reject-on-remove-skill').props.onChange({ target: { checked: true } })
    await nextTick()
    await find(skillSection, (n) => n.type === 'button' && n.props['data-remove-item'] === 'Java').props.onClick()
    await nextTick()

    // 切换到 Tab 2 审校视图：Tab 1 未保存的 general 锁不得出现在 Tab 2，仅服务端锁定的 preference 显示锁定
    await find(root, (n) => n.props.id === 'tab-extract').props.onClick()
    await flush()

    const generalReviewCard = find(root, (n) => n.props['data-review-dimension-key'] === 'general')
    assert.ok(generalReviewCard)
    assert.doesNotMatch(text(generalReviewCard), /已锁定（应用时保留原值）/)
    assert.equal(find(generalReviewCard, (n) => n.props.id === 'review-text-general').props.disabled, false)

    const prefReviewCard = find(root, (n) => n.props['data-review-dimension-key'] === 'preference')
    assert.ok(prefReviewCard)
    assert.match(text(prefReviewCard), /已锁定（应用时保留原值）/)
    assert.equal(find(prefReviewCard, (n) => n.props.id === 'review-text-preference').props.disabled, true)

    // 在 Tab 2 勾选「移除时同时加入黑名单」移除 FastAPI，随后点击「放弃草稿」
    await find(root, (n) => n.props.id === 'review-reject-on-remove-skill').props.onChange({ target: { checked: true } })
    await nextTick()
    await find(root, (n) => n.type === 'button' && n.props['data-review-remove'] === 'FastAPI').props.onClick()
    await nextTick()
    await find(root, (n) => n.props.id === 'discard-extraction-btn').props.onClick()
    await flush()

    // 切回 Tab 1：FastAPI 不得污染 Tab 1 黑名单，且 Tab 1 自己未保存的 Java 仍在
    await find(root, (n) => n.props.id === 'tab-memory').props.onClick()
    await flush()
    const detailsText = text(find(root, (n) => n.type === 'details'))
    assert.doesNotMatch(detailsText, /FastAPI/)
    assert.match(detailsText, /Java/)

    // 切回 Tab 2 重新提取、黑名单移除 FastAPI 并点击「应用更新」：仅合并 serverRejectedItems + reviewRejectedItems，不混入 Tab 1 未保存的 Java
    await find(root, (n) => n.props.id === 'tab-extract').props.onClick()
    await flush()
    await find(root, (n) => n.props.id === 'run-extraction-btn').props.onClick()
    await flush()
    await find(root, (n) => n.type === 'button' && n.props['data-review-remove'] === 'FastAPI').props.onClick()
    await nextTick()
    await find(root, (n) => n.props.id === 'apply-extraction-btn').props.onClick()
    await flush()

    assert.equal(applyBodies.length, 1)
    assert.deepEqual(applyBodies[0].rejected_items, {
      skill: ['PHP', 'FastAPI'],
      legacy_focus: ['Noise'],
    })
  } finally {
    app.unmount()
    globalThis.fetch = previousFetch
  }
})

test('ProfileView reloads extraction history after 502/500 extraction failure and keeps scoped success-note specificity', async () => {
  const ProfileView = await loadProfileView({ useRouter: () => ({ replace: async () => {} }) })
  const viewSource = await readFile(new URL('../src/views/ProfileView.vue', import.meta.url), 'utf8')
  assert.match(viewSource, /\.profile-page\s+p\.success-note\[role='status'\]/)

  const previousFetch = globalThis.fetch
  let historyCalls = 0
  const failedRun = makePendingRun({
    id: 'ffffffff-ffff-4fff-8fff-ffffffffffff',
    status: 'failed',
    error_code: 'ValueError',
    error_summary: '模型输出格式解析失败或输入无效，请稍后重试或调整提取规则',
  })

  globalThis.fetch = async (url, options = {}) => {
    const method = options.method || 'GET'
    if (url === '/api/profile/config' && method === 'GET') {
      return { ok: true, status: 200, json: async () => makeDefaultConfig() }
    }
    if (url === '/api/profile/memory' && method === 'GET') {
      return { ok: true, status: 200, json: async () => makeMemory() }
    }
    if (url.startsWith('/api/profile/extractions?') && method === 'GET') {
      historyCalls += 1
      return {
        ok: true,
        status: 200,
        json: async () => ({ runs: historyCalls === 1 ? [] : [failedRun] }),
      }
    }
    if (url === '/api/profile/extractions' && method === 'POST') {
      return {
        ok: false,
        status: 502,
        json: async () => ({ error: '模型输出格式解析失败或输入无效，请稍后重试或调整提取规则' }),
      }
    }
    return { ok: false, status: 404, json: async () => ({ error: 'not found' }) }
  }

  const root = node('root')
  const app = renderer.createApp(ProfileView)
  app.component('RouterLink', RouterLinkStub)
  app.mount(root)
  await flush()

  try {
    assert.equal(historyCalls, 1)
    await find(root, (n) => n.props.id === 'tab-extract').props.onClick()
    await flush()
    assert.match(text(root), /暂无提取运行记录/)

    await find(root, (n) => n.props.id === 'run-extraction-btn').props.onClick()
    await flush()

    assert.equal(historyCalls, 2)
    assert.match(text(root), /模型输出格式解析失败或输入无效/)
    assert.match(text(root), /提取失败/)
  } finally {
    app.unmount()
    globalThis.fetch = previousFetch
  }
})

test('ProfileView redirects to /login on 401 responses', async () => {
  const replaced = []
  const ProfileView = await loadProfileView({
    useRouter: () => ({ replace: async (to) => { replaced.push(to) } }),
  })
  const previousFetch = globalThis.fetch
  globalThis.fetch = async () => ({ ok: false, status: 401, json: async () => ({ error: 'unauthorized' }) })

  const root = node('root')
  const app = renderer.createApp(ProfileView)
  app.component('RouterLink', RouterLinkStub)
  app.mount(root)
  await flush()

  try {
    assert.ok(replaced.includes('/login'))
  } finally {
    app.unmount()
    globalThis.fetch = previousFetch
  }
})

test('router and App navigation wire /profile behind requireSession', async () => {
  const routerSrc = await readFile(new URL('../src/router/index.js', import.meta.url), 'utf8')
  const appSrc = await readFile(new URL('../src/App.vue', import.meta.url), 'utf8')

  assert.match(routerSrc, /ProfileView/)
  assert.match(routerSrc, /path:\s*['"]\/profile['"][^}]*beforeEnter:\s*requireSession/)
  assert.match(appSrc, /path:\s*['"]\/profile['"]/)
  assert.match(appSrc, /label:\s*['"]用户画像['"]/)
  assert.match(appSrc, /code:\s*['"]PROFILE['"]/)
  assert.match(appSrc, /icon:\s*['"]spark['"]/)
})

test('disabled profile extraction blocks UI and handler, not memory access', async () => {
  const ProfileView = await loadProfileView({ useRouter: () => ({ replace: async () => {} }) })
  const previous = globalThis.fetch
  let writes = 0
  globalThis.fetch = async (url, options = {}) => {
    if (options.method === 'POST') writes++
    const data = url.endsWith('/config') ? { ...makeDefaultConfig(), enabled: false }
      : url.endsWith('/memory') ? makeMemory() : { runs: [] }
    return { ok: true, status: 200, json: async () => data }
  }
  const root = node('root')
  const app = renderer.createApp(ProfileView)
  app.component('RouterLink', RouterLinkStub)
  try {
    app.mount(root)
    await flush()
    assert.ok(find(root, (n) => n.props.id === 'save-memory-btn'))
    await find(root, (n) => n.props.id === 'tab-extract').props.onClick()
    await flush()
    const button = find(root, (n) => n.props.id === 'run-extraction-btn')
    assert.equal(button.props.disabled, true)
    await button.props.onClick()
    assert.equal(writes, 0)
  } finally {
    app.unmount()
    globalThis.fetch = previous
  }
})
