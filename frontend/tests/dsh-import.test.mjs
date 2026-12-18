import assert from 'node:assert/strict'
import { readFile, writeFile, unlink } from 'node:fs/promises'
import { test } from 'node:test'
import { parse, compileScript } from '@vue/compiler-sfc'
import { createRenderer, h, nextTick } from 'vue'
import {
  MAX_DSH_COMPRESSED_BYTES,
  MAX_DSH_MARKDOWN_BYTES,
  formatByteSize,
  parseTagInput,
  renderDshMarkdown,
  validateDshFile,
} from '../src/data/dshImport.js'

globalThis.Document = class Document {}
globalThis.document = Object.assign(new Document(), { activeElement: null })

function node(type, text = '') {
  return {
    type,
    tagName: type.toUpperCase(),
    text,
    props: {},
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

function find(root, predicate) {
  if (predicate(root)) return root
  for (const child of root.children) {
    const hit = find(child, predicate)
    if (hit) return hit
  }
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

async function loadSfc(relativePath, id) {
  const source = await readFile(new URL(relativePath, import.meta.url), 'utf8')
  const { descriptor } = parse(source)
  const compiled = compileScript(descriptor, { id, inlineTemplate: true }).content
    .replace(/import\s+\{([^}]+)\}\s+from\s+['"]vue-router['"];?/g,
      'const { useRouter } = globalThis.__dshTestRouter;')
    .replace(/import\s+WorkOverlay\s+from\s+['"][^'"]+WorkOverlay\.vue['"];?/g,
      'const WorkOverlay = globalThis.__dshWorkOverlayStub;')
    .replace(/import\s+AppIcon\s+from\s+['"][^'"]+AppIcon\.vue['"];?/g,
      'const AppIcon = { render: () => null };')
    .replaceAll('../data/', './src/data/')
  const moduleUrl = new URL(`../.${id}-${process.pid}.mjs`, import.meta.url)
  try {
    await writeFile(moduleUrl, compiled)
    return (await import(moduleUrl.href)).default
  } finally {
    await unlink(moduleUrl).catch(() => {})
  }
}

const SAMPLE_PARSED = {
  source_key: 'dsh:session-11111111-2222-4333-8444-555555555555',
  title: '排查数据库超时',
  source_modified_at: '2026-12-10T10:01:00+00:00',
  metadata: {
    provider: 'dsh',
    model: 'deepseek-chat',
    turn_count: 1,
    event_count: 10,
    skipped_events: 1,
    original_filename: 'session.v3.jsonl.zstd',
  },
  stats: {
    turn_count: 1,
    message_count: 3,
    event_count: 10,
    skipped_events: 1,
    has_reasoning: true,
    has_tool_output: true,
  },
  turns: [
    {
      turn: 1,
      messages: [
        { role: 'user', text: '帮我排查数据库超时' },
        {
          role: 'assistant',
          text: '我先查看配置。',
          reasoning: '先检查连接池配置',
          tool_calls: [{ id: 'call_1', name: 'read_file', summary: 'read_file(path=config.py)' }],
        },
        {
          role: 'tool',
          tool_call_id: 'call_1',
          tool_name: 'read_file',
          is_error: false,
          summary: 'DB_TIMEOUT=30',
          output: 'DB_TIMEOUT=30\nPOOL_SIZE=10',
        },
      ],
    },
  ],
  default_markdown: '# 排查数据库超时\n',
}

test('dshImport helpers validate files, parse tags, and render markdown by options', () => {
  assert.equal(validateDshFile({ name: 'session.v3.jsonl.zstd', size: 1024 }), '')
  assert.match(validateDshFile({ name: 'notes.txt', size: 100 }), /\.zstd/)
  assert.match(validateDshFile({ name: 'huge.zst', size: MAX_DSH_COMPRESSED_BYTES + 1 }), /20 MiB/)

  assert.deepEqual(parseTagInput('dsh, postgres，数据库\ndsh'), { tags: ['dsh', 'postgres', '数据库'], error: '' })
  assert.ok(parseTagInput('x'.repeat(51)).error)

  const base = renderDshMarkdown(SAMPLE_PARSED, { includeReasoning: false, includeToolOutput: false })
  assert.match(base.markdown, /# 排查数据库超时/)
  assert.match(base.markdown, /read_file\(path=config\.py\)/)
  assert.doesNotMatch(base.markdown, /先检查连接池配置/)
  assert.doesNotMatch(base.markdown, /```text/)
  assert.equal(base.exceedsLimit, false)
  assert.ok(formatByteSize(base.byteSize))

  const full = renderDshMarkdown(SAMPLE_PARSED, {
    title: '自定义标题',
    includeReasoning: true,
    includeToolOutput: true,
  })
  assert.match(full.markdown, /# 自定义标题/)
  assert.match(full.markdown, /先检查连接池配置/)
  assert.match(full.markdown, /```text\nDB_TIMEOUT=30\nPOOL_SIZE=10\n```/)
  assert.equal(MAX_DSH_MARKDOWN_BYTES, 10 * 1024 * 1024)
})

test('DshImportOverlay parses .zstd, toggles preview options, and confirms upload', async () => {
  const previousFetch = globalThis.fetch
  const requests = []
  const importedPayloads = []

  globalThis.__dshTestRouter = { useRouter: () => ({ replace: async () => {} }) }
  globalThis.__dshWorkOverlayStub = {
    props: ['title', 'description', 'busy', 'dirty', 'kind'],
    emits: ['close'],
    render() {
      return h('div', { class: 'overlay-stub' }, [
        this.$slots.default?.(),
        this.$slots.footer?.({ close: () => this.$emit('close') }),
      ])
    },
  }

  globalThis.fetch = async (url, options = {}) => {
    requests.push({ url, method: options.method || 'GET', body: options.body })
    if (url === '/api/dsh/parse') {
      return { ok: true, status: 200, json: async () => SAMPLE_PARSED }
    }
    if (url === '/api/dsh/confirm') {
      return {
        ok: true,
        status: 201,
        json: async () => ({
          document_id: 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb',
          version_id: 'cccccccc-cccc-4ccc-8ccc-cccccccccccc',
          version_no: 1,
          created_document: true,
          created_version: true,
          processed: true,
          chunk_count: 5,
          process_error: null,
        }),
      }
    }
    return { ok: false, status: 404, json: async () => ({ error: 'not found' }) }
  }

  const DshImportOverlay = await loadSfc('../src/components/DshImportOverlay.vue', 'dsh-overlay-test')
  const root = node('root')
  const app = renderer.createApp(DshImportOverlay, {
    folderId: 'dddddddd-dddd-4ddd-8ddd-dddddddddddd',
    folderLabel: '工作笔记',
    onClose() {},
    onImported(payload) { importedPayloads.push(payload) },
  })
  app.mount(root)
  await flush()

  try {
    const fileInput = find(root, (n) => n.props.id === 'dsh-zstd-file')
    assert.ok(fileInput, 'should render .zstd file input')
    const fakeFile = new File([new Uint8Array([1, 2, 3])], 'session.v3.jsonl.zstd', { type: 'application/zstd' })
    await fileInput.props.onChange({ target: { files: [fakeFile], value: 'session.v3.jsonl.zstd' } })
    await flush()

    assert.equal(requests[0].url, '/api/dsh/parse')
    assert.match(text(root), /排查数据库超时/)
    assert.match(text(root), /deepseek-chat/)
    assert.match(text(root), /帮我排查数据库超时/)

    // 勾选包含思考过程并切换到 Markdown 原文视图
    const reasoningBox = find(root, (n) => n.props.id === 'dsh-opt-reasoning')
    assert.ok(reasoningBox)
    reasoningBox.props['onUpdate:modelValue']?.(true)
    reasoningBox.props.onChange?.({ target: { checked: true } })
    await flush()

    const mdTabBtn = find(root, (n) => n.type === 'button' && text(n).includes('Markdown 原文'))
    assert.ok(mdTabBtn)
    mdTabBtn.props.onClick()
    await flush()
    assert.match(text(root), /先检查连接池配置/)

    // 修改标题与标签并点击确认上传
    find(root, (n) => n.props.id === 'dsh-title-input').props['onUpdate:modelValue']('数据库超时排障记录')
    find(root, (n) => n.props.id === 'dsh-tags-input').props['onUpdate:modelValue']('dsh, db')
    await flush()

    const confirmBtn = find(root, (n) => n.type === 'button' && text(n).includes('确认上传'))
    assert.ok(confirmBtn)
    await confirmBtn.props.onClick()
    await flush()

    const confirmReq = requests.find((r) => r.url === '/api/dsh/confirm')
    assert.ok(confirmReq, 'should POST /api/dsh/confirm')
    const sent = JSON.parse(confirmReq.body)
    assert.equal(sent.title, '数据库超时排障记录')
    assert.deepEqual(sent.tags, ['dsh', 'db'])
    assert.equal(sent.folder_id, 'dddddddd-dddd-4ddd-8ddd-dddddddddddd')
    assert.equal(sent.auto_process, true)
    assert.match(sent.content, /先检查连接池配置/)
    assert.equal(importedPayloads.length, 1)
    assert.equal(importedPayloads[0].document_id, 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb')
  } finally {
    app.unmount()
    globalThis.fetch = previousFetch
  }
})


test('LibraryView wires DshImportOverlay entry button and import callback', async () => {
  const src = await readFile(new URL('../src/views/LibraryView.vue', import.meta.url), 'utf8')
  assert.match(src, /import DshImportOverlay from '\.\.\/components\/DshImportOverlay\.vue'/)
  assert.match(src, /导入 DSH 会话/)
  assert.match(src, /<DshImportOverlay/)
  assert.match(src, /@imported="onDshImported"/)
})
