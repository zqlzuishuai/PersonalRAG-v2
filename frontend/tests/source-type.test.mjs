import assert from 'node:assert/strict'
import test from 'node:test'
import { readFile, writeFile, unlink } from 'node:fs/promises'
import { parse, compileScript } from '@vue/compiler-sfc'
import { createRenderer, defineComponent, h, nextTick, reactive } from 'vue'
import {
  SOURCE_TYPE_OPTIONS,
  formatSourceMetadata,
  normalizeSourceTypeFilter,
  sourceTypeLabel,
} from '../src/data/sourceType.js'

if (!globalThis.Document) globalThis.Document = class Document {}
if (!globalThis.document) globalThis.document = Object.assign(new globalThis.Document(), { activeElement: null })

function node(type, text = '') {
  return {
    type,
    tagName: type.toUpperCase(),
    text,
    props: {},
    style: {},
    classList: { add() {}, remove() {} },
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
  querySelector: () => node('div'),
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

const passThrough = (tag = 'div') => defineComponent({
  inheritAttrs: false,
  setup(_props, { attrs, slots }) {
    return () => h(tag, attrs, slots.default?.({ href: '#', navigate() {} }))
  },
})

globalThis.__sourceTypeStubs = {
  naive: {
    NConfigProvider: passThrough('main'),
    NButton: defineComponent({
      inheritAttrs: false,
      props: ['type', 'attrType', 'disabled', 'loading', 'quaternary', 'text', 'size', 'tag', 'href'],
      setup(props, { attrs, slots }) {
        return () => h(props.tag || 'button', { ...attrs, type: props.attrType || 'button', disabled: props.disabled }, slots.default?.())
      },
    }),
    NInput: defineComponent({
      inheritAttrs: false,
      props: ['value', 'placeholder', 'clearable', 'inputProps'],
      emits: ['update:value'],
      setup(props, { attrs, emit }) {
        return () => h('input', { ...attrs, ...(props.inputProps || {}), value: props.value, 'onUpdate:value': (v) => emit('update:value', v) })
      },
    }),
    NSelect: defineComponent({
      inheritAttrs: false,
      props: ['value', 'options', 'inputProps', 'multiple'],
      emits: ['update:value'],
      setup(props, { attrs, emit }) {
        return () => h('select-stub', { ...attrs, 'data-value': JSON.stringify(props.value), 'onUpdate:value': (v) => emit('update:value', v) })
      },
    }),
    NTag: defineComponent({
      inheritAttrs: false,
      props: ['size', 'round', 'bordered'],
      setup(props, { attrs, slots }) {
        return () => h('n-tag', { ...attrs, 'data-size': props.size }, slots.default?.())
      },
    }),
    NAlert: passThrough('div'),
    NEmpty: defineComponent({
      inheritAttrs: false,
      props: ['description'],
      setup(props, { attrs, slots }) {
        return () => h('div', attrs, [props.description, slots.extra?.()])
      },
    }),
    NDataTable: defineComponent({
      inheritAttrs: false,
      props: ['columns', 'data'],
      setup(props) {
        return () => h('table-stub', {}, props.data.map((row) =>
          h('tr-stub', {}, props.columns.map((col) => h('td-stub', {}, col.render ? col.render(row) : row[col.key]))),
        ))
      },
    }),
  },
  reka: {
    DropdownMenuRoot: passThrough('div'),
    DropdownMenuTrigger: passThrough('div'),
    DropdownMenuPortal: passThrough('div'),
    DropdownMenuContent: passThrough('div'),
    DropdownMenuItem: passThrough('div'),
  },
  components: {
    WorkOverlay: defineComponent({
      inheritAttrs: false,
      props: ['title', 'description', 'kind', 'busy', 'dirty'],
      setup(props, { attrs, slots }) {
        return () => h('work-overlay', { ...attrs, 'data-title': props.title }, [slots.default?.(), slots.footer?.({ close() {} })])
      },
    }),
    LibraryTable: defineComponent({
      inheritAttrs: false,
      props: ['documents'],
      emits: ['preview'],
      setup(props, { emit }) {
        return () => h('div', {}, props.documents.map((doc) =>
          h('button', { type: 'button', 'data-preview-id': doc.id, onClick: () => emit('preview', doc) }, doc.title),
        ))
      },
    }),
    Teleport: passThrough('div'),
  },
}

async function loadSfc(relativePath, id, routerFactory) {
  const rawSource = await readFile(new URL(relativePath, import.meta.url), 'utf8')
  const source = rawSource
    .replace(/<Teleport\b[^>]*>/g, '<div>')
    .replace(/<\/Teleport>/g, '</div>')
    .replace(/<Transition\b[^>]*>/g, '<div>')
    .replace(/<\/Transition>/g, '</div>')
  const { descriptor } = parse(source)
  globalThis.__sourceTypeRouter = routerFactory
  const compiled = compileScript(descriptor, { id, inlineTemplate: true }).content
    .replace(/import\s+\{([^}]+)\}\s+from\s+['"]vue-router['"];?/g,
      'const {$1} = globalThis.__sourceTypeRouter();')
    .replace(/import\s+\{([^}]+)\}\s+from\s+['"]naive-ui['"];?/g,
      'const {$1} = globalThis.__sourceTypeStubs.naive;')
    .replace(/import\s+\{([^}]+)\}\s+from\s+['"]reka-ui['"];?/g,
      'const {$1} = globalThis.__sourceTypeStubs.reka;')
    .replace(/import\s+WorkOverlay\s+from\s+['"][^'"]+WorkOverlay\.vue['"];?/g,
      'const WorkOverlay = globalThis.__sourceTypeStubs.components.WorkOverlay;')
    .replace(/import\s+LibraryTable\s+from\s+['"][^'"]+LibraryTable\.vue['"];?/g,
      'const LibraryTable = globalThis.__sourceTypeStubs.components.LibraryTable;')
    .replace(/import\s+(\w+)\s+from\s+['"][^'"]+\.vue['"];?/g,
      'const $1 = { render: () => null };')
    .replaceAll('../data/', './src/data/')
  const moduleUrl = new URL(`../.${id}-${process.pid}.mjs`, import.meta.url)
  try {
    await writeFile(moduleUrl, compiled)
    return (await import(moduleUrl.href)).default
  } finally {
    await unlink(moduleUrl).catch(() => {})
  }
}

test('sourceType helpers normalize filters and format labels', () => {
  assert.equal(SOURCE_TYPE_OPTIONS.length, 4)
  assert.deepEqual(
    SOURCE_TYPE_OPTIONS.map((item) => item.value),
    ['all', 'file', 'conversation', 'web'],
  )
  assert.equal(normalizeSourceTypeFilter('file'), 'file')
  assert.equal(normalizeSourceTypeFilter('conversation'), 'conversation')
  assert.equal(normalizeSourceTypeFilter('web'), 'web')
  assert.equal(normalizeSourceTypeFilter('invalid'), 'all')
  assert.equal(normalizeSourceTypeFilter(undefined), 'all')
  assert.equal(sourceTypeLabel('conversation'), '会话记录')
  assert.equal(sourceTypeLabel('file'), '上传资料')
  assert.equal(sourceTypeLabel('web'), '网页摘录')
  assert.equal(sourceTypeLabel('unknown'), '上传资料')
  assert.equal(sourceTypeLabel(null), '上传资料')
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
  assert.deepEqual(
    formatSourceMetadata({
      provider: '  ',
      workspace: ' /repo ',
      turn_count: 0,
      model: Number.NaN,
    }),
    [
      { label: '工作区', value: '/repo' },
      { label: '对话轮次', value: '0' },
    ],
  )
  assert.deepEqual(formatSourceMetadata(null), [])
  assert.deepEqual(formatSourceMetadata([]), [])
})

test('LibraryView, LibraryTable, and DocumentView wire source_type filter and display', async () => {
  const librarySrc = await readFile(new URL('../src/views/LibraryView.vue', import.meta.url), 'utf8')
  const tableSrc = await readFile(new URL('../src/components/LibraryTable.vue', import.meta.url), 'utf8')
  const docSrc = await readFile(new URL('../src/views/DocumentView.vue', import.meta.url), 'utf8')

  assert.match(librarySrc, /source_type/)
  assert.match(librarySrc, /SOURCE_TYPE_OPTIONS/)
  assert.match(librarySrc, /sourceTypeLabel/)
  assert.match(librarySrc, /filters\.sourceType\s*!==\s*'all'/)
  assert.match(librarySrc, /peek\.source_type/)
  assert.match(tableSrc, /sourceTypeLabel/)
  assert.match(tableSrc, /document\.source_type/)
  assert.match(docSrc, /formatSourceMetadata/)
  assert.match(docSrc, /sourceTypeLabel/)
})

test('LibraryTable shows source type tag only for non-file documents in desktop and compact modes', async () => {
  const LibraryTable = await loadSfc('../src/components/LibraryTable.vue', 'library-table-test', () => ({
    RouterLink: passThrough('a'),
  }))

  const docs = [
    { id: 'doc-file', title: '笔记.md', source_type: 'file', tags: [], updated_at: '2026-12-11T08:00:00Z' },
    { id: 'doc-conv', title: 'DSH 会话', source_type: 'conversation', tags: ['dsh'], updated_at: '2026-12-11T08:00:00Z' },
    { id: 'doc-web', title: '网页文章', source_type: 'web', tags: [], updated_at: '2026-12-11T08:00:00Z' },
  ]

  for (const compact of [false, true]) {
    const root = node('root')
    const app = renderer.createApp(LibraryTable, { documents: docs, compact })
    app.component('RouterLink', passThrough('a'))
    app.mount(root)
    await flush()

    try {
      const tags = findAll(root, (n) => n.type === 'n-tag').map((n) => text(n))
      assert.deepEqual(tags, ['会话记录', 'dsh', '网页摘录'])
      assert.ok(!tags.includes('上传资料'))
    } finally {
      app.unmount()
    }
  }
})

test('DocumentView renders source type and external source metadata items', async () => {
  const previousFetch = globalThis.fetch
  const previousWindow = globalThis.window
  globalThis.window = { matchMedia: () => ({ matches: false }) }
  const route = reactive({ params: { documentId: 'doc-1' }, query: {} })
  const DocumentView = await loadSfc('../src/views/DocumentView.vue', 'document-view-test', () => ({
    useRoute: () => route,
    useRouter: () => ({ replace: async () => {} }),
  }))

  globalThis.fetch = async (url) => {
    if (url === '/api/documents/doc-1') {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          id: 'doc-1',
          title: 'DSH 会话摘要',
          source_type: 'conversation',
          source_key: 'dsh:sess-1',
          metadata: {
            provider: 'dsh',
            workspace: '/repo',
            model: 'deepseek-chat',
            turn_count: 8,
          },
          tags: [],
          latest_version_id: null,
          updated_at: '2026-12-11T08:00:00Z',
        }),
      }
    }
    if (url.startsWith('/api/documents/doc-1/versions?')) {
      return { ok: true, status: 200, json: async () => ({ versions: [] }) }
    }
    return { ok: false, status: 404, json: async () => ({ error: 'not found' }) }
  }

  const root = node('root')
  const app = renderer.createApp(DocumentView)
  app.component('RouterLink', passThrough('a'))
  app.mount(root)
  await flush()

  try {
    const mcpTabBtn = find(root, (n) => n.type === 'button' && text(n) === 'MCP 接入')
    if (mcpTabBtn) {
      mcpTabBtn.props.onClick()
      await flush()
    }
    const body = text(root)
    assert.match(body, /来源类型/)
    assert.match(body, /会话记录/)
    assert.match(body, /来源插件/)
    assert.match(body, /dsh/)
    assert.match(body, /工作区/)
    assert.match(body, /\/repo/)
    assert.match(body, /模型/)
    assert.match(body, /deepseek-chat/)
    assert.match(body, /对话轮次/)
    assert.match(body, /8/)
  } finally {
    app.unmount()
    globalThis.fetch = previousFetch
    globalThis.window = previousWindow
  }
})

test('LibraryView filters by source_type, shows active filter tag, resets, and displays source type in peek', async () => {
  const previousFetch = globalThis.fetch
  const previousQuerySelector = globalThis.document.querySelector
  globalThis.document.querySelector = () => node('div')
  const route = reactive({ path: '/library', query: {} })
  const requests = []

  const LibraryView = await loadSfc('../src/views/LibraryView.vue', 'library-view-test', () => ({
    useRoute: () => route,
    useRouter: () => ({ push: async () => {}, replace: async () => {} }),
  }))

  globalThis.fetch = async (url) => {
    requests.push(url)
    if (url.startsWith('/api/folders')) {
      return { ok: true, status: 200, json: async () => ({ folders: [] }) }
    }
    if (url.startsWith('/api/documents/doc-conv/versions')) {
      return { ok: true, status: 200, json: async () => ({ versions: [] }) }
    }
    if (url.startsWith('/api/documents')) {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          documents: [
            {
              id: 'doc-conv',
              title: '会话记录一',
              source_type: 'conversation',
              tags: [],
              updated_at: '2026-12-11T08:00:00Z',
              latest_version_id: null,
            },
          ],
        }),
      }
    }
    return { ok: false, status: 404, json: async () => ({ error: 'not found' }) }
  }

  const root = node('root')
  const app = renderer.createApp(LibraryView)
  app.component('RouterLink', passThrough('a'))
  app.mount(root)
  await flush()

  try {
    const sourceSelect = find(root, (n) => n.type === 'select-stub' && n.props['aria-label'] === '来源类型')
    assert.ok(sourceSelect, 'LibraryView should render source type select')

    sourceSelect.props['onUpdate:value']('conversation')
    await flush()

    assert.ok(
      requests.some((url) => url.startsWith('/api/documents?') && url.includes('source_type=conversation')),
      'selecting conversation should request /api/documents with source_type=conversation',
    )
    const activeTags = findAll(root, (n) => n.type === 'n-tag').map((n) => text(n))
    assert.ok(activeTags.includes('来源：会话记录'), 'active filter tags bar should show 来源：会话记录')

    const previewBtn = find(root, (n) => n.props['data-preview-id'] === 'doc-conv')
    assert.ok(previewBtn, 'should render document preview trigger')
    previewBtn.props.onClick()
    await flush()
    const overlay = find(root, (n) => n.type === 'work-overlay' && n.props['data-title'] === '资料速览')
    assert.ok(overlay, 'quick-view overlay should open')
    assert.match(text(overlay), /来源类型.*会话记录/)

    const resetBtn = find(root, (n) => n.type === 'button' && text(n) === '重置')
    assert.ok(resetBtn)
    resetBtn.props.onClick()
    await flush()

    const lastDocUrl = requests.filter((url) => url.startsWith('/api/documents?')).at(-1)
    assert.ok(!lastDocUrl.includes('source_type='), 'resetting filters should omit source_type query param')
  } finally {
    app.unmount()
    globalThis.fetch = previousFetch
    globalThis.document.querySelector = previousQuerySelector
  }
})

test('AccountView displays ingest endpoint, copy button, and unified external write copy', async () => {
  const accountSrc = await readFile(new URL('../src/views/AccountView.vue', import.meta.url), 'utf8')
  assert.match(accountSrc, /ingest_endpoint/)
  assert.match(accountSrc, /外部同步|外部插件/)
  assert.match(accountSrc, /\/api\/ingest\/\*/)

  const previousFetch = globalThis.fetch
  const navigatorDescriptor = Object.getOwnPropertyDescriptor(globalThis, 'navigator')
  const copiedTexts = []

  Object.defineProperty(globalThis, 'navigator', {
    configurable: true,
    value: {
      clipboard: {
        writeText: async (value) => {
          copiedTexts.push(value)
        },
      },
    },
  })

  const AccountView = await loadSfc('../src/views/AccountView.vue', 'account-ingest-test', () => ({
    useRouter: () => ({ replace: async () => {} }),
  }))

  let currentAccountPayload = {
    user_id: '11111111-1111-4111-8111-111111111111',
    login_name: 'alice',
    display_name: null,
    has_avatar: false,
    avatar_url: null,
    has_mcp_token: true,
    mcp_write_enabled: false,
    mcp_endpoint: 'https://mcp.191226269.xyz/mcp',
    ingest_endpoint: 'https://rag.191226269.xyz/api/ingest',
  }

  globalThis.fetch = async (url) => {
    if (url === '/api/auth/account') {
      return {
        ok: true,
        status: 200,
        json: async () => currentAccountPayload,
      }
    }
    return { ok: false, status: 404, json: async () => ({ error: 'not found' }) }
  }

  const root = node('root')
  const app = renderer.createApp(AccountView)
  app.mount(root)
  await flush()

  try {
    const mcpTabBtn = find(root, (n) => n.type === 'button' && text(n) === 'MCP 接入')
    if (mcpTabBtn) {
      mcpTabBtn.props.onClick()
      await flush()
    }
    const body = text(root)
    assert.match(body, /外部同步接入地址/)
    assert.match(body, /https:\/\/rag\.191226269\.xyz\/api\/ingest/)
    assert.match(body, /prk_\.\.\./)
    assert.match(body, /\/api\/ingest\/\*/)
    assert.match(body, /外部插件同步/)

    const copyIngestBtn = find(root, (n) => n.type === 'button' && text(n).includes('复制地址'))
    assert.ok(copyIngestBtn, 'should render copy button for ingest_endpoint')
    await copyIngestBtn.props.onClick()
    await flush()

    assert.deepEqual(copiedTexts, ['https://rag.191226269.xyz/api/ingest'])
    assert.match(text(copyIngestBtn), /已复制地址/)
  } finally {
    app.unmount()
    if (navigatorDescriptor) {
      Object.defineProperty(globalThis, 'navigator', navigatorDescriptor)
    } else {
      delete globalThis.navigator
    }
    globalThis.fetch = previousFetch
  }
})
