import assert from 'node:assert/strict'
import { readFile, writeFile, unlink } from 'node:fs/promises'
import { test } from 'node:test'
import { parse, compileScript } from '@vue/compiler-sfc'
import { createRenderer, nextTick } from 'vue'

globalThis.Document = class Document {}
globalThis.document = Object.assign(new Document(), { activeElement: null })
globalThis.__accountTestRouter = {
  useRouter: () => ({ replace: async () => {} }),
}

// 轻量无浏览器渲染器，沿用 login.test.mjs 的模式直接挂载真实 SFC。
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
  createElement: type => node(type),
  createText: text => node('#text', text),
  createComment: text => node('#comment', text),
  setText(n, text) { n.text = text },
  setElementText(n, text) { n.text = text; n.children = [] },
  parentNode: n => n.parent,
  nextSibling: n => n.parent?.children[n.parent.children.indexOf(n) + 1] ?? null,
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
function findAll(root, predicate, out = []) {
  if (predicate(root)) out.push(root)
  for (const child of root.children) findAll(child, predicate, out)
  return out
}
function text(root) { return root.text + root.children.map(text).join('') }

async function loadSfc(relativePath, id) {
  const source = await readFile(new URL(relativePath, import.meta.url), 'utf8')
  const { descriptor } = parse(source)
  const compiled = compileScript(descriptor, { id, inlineTemplate: true }).content
    .replace(/import\s+\{([^}]+)\}\s+from\s+['"]vue-router['"];?/g,
      'const { useRouter } = globalThis.__accountTestRouter;')
    .replace(/import\s+(\w+)\s+from\s+['"][^'"]+\.vue['"];?/g, 'const $1 = { render: () => null };')
    .replaceAll('../data/', './src/data/')
  const moduleUrl = new URL(`../.${id}-${process.pid}.mjs`, import.meta.url)
  try {
    await writeFile(moduleUrl, compiled)
    return (await import(moduleUrl.href)).default
  } finally {
    await unlink(moduleUrl).catch(() => {})
  }
}

async function flush() {
  for (let i = 0; i < 6; i++) {
    await Promise.resolve()
    await nextTick()
  }
}

test('RegisterView checks /api/auth/config, requires Turnstile when configured, and submits token', async () => {
  const RegisterView = await loadSfc('../src/views/RegisterView.vue', 'register-test')
  const previousFetch = globalThis.fetch
  const previousWindow = globalThis.window
  const requests = []
  let renderedCallback = null
  let resetCalls = 0

  globalThis.window = {
    turnstile: {
      render(_el, options) {
        renderedCallback = options.callback
        return 'widget-1'
      },
      reset() { resetCalls++ },
      remove() {},
    },
  }
  globalThis.fetch = async (url, options = {}) => {
    requests.push({ url, options })
    if (url === '/api/auth/config') {
      return {
        ok: true,
        status: 200,
        json: async () => ({ registration_open: true, turnstile_site_key: 'site-key-123' }),
      }
    }
    return {
      ok: true,
      status: 201,
      json: async () => ({ message: '注册成功' }),
    }
  }

  const root = node('root')
  const app = renderer.createApp(RegisterView)
  app.component('RouterLink', { props: ['to'], render: () => null })
  app.mount(root)
  await flush()

  try {
    assert.equal(requests[0].url, '/api/auth/config')
    assert.ok(renderedCallback, 'Turnstile widget should render when site key is present')

    find(root, n => n.props.id === 'register-name').props['onUpdate:modelValue']('alice_1')
    find(root, n => n.props.id === 'register-password').props['onUpdate:modelValue']('strong-password-1')
    find(root, n => n.props.id === 'register-confirm').props['onUpdate:modelValue']('strong-password-1')
    await nextTick()

    // 未完成 Turnstile 前禁止提交到后端
    await find(root, n => n.type === 'form').props.onSubmit({ preventDefault() {} })
    await flush()
    assert.equal(requests.length, 1)
    assert.match(text(root), /人机验证/)

    // 完成 Turnstile 后携带 turnstile_token 提交
    renderedCallback('cf-token-xyz')
    await nextTick()
    await find(root, n => n.type === 'form').props.onSubmit({ preventDefault() {} })
    await flush()
    assert.equal(requests.length, 2)
    assert.equal(requests[1].url, '/api/auth/register')
    assert.deepEqual(JSON.parse(requests[1].options.body), {
      login_name: 'alice_1',
      password: 'strong-password-1',
      turnstile_token: 'cf-token-xyz',
    })
    assert.match(text(root), /账号已创建/)
    assert.equal(resetCalls, 0)
  } finally {
    app.unmount()
    globalThis.fetch = previousFetch
    globalThis.window = previousWindow
  }
})

test('AccountView loads account profile, generates and revokes MCP token, and changes password', async () => {
  const AccountView = await loadSfc('../src/views/AccountView.vue', 'account-test')
  const previousFetch = globalThis.fetch
  const requests = []
  globalThis.__accountTestRouter = {
    useRouter: () => ({ replace: async () => {} }),
  }

  globalThis.fetch = async (url, options = {}) => {
    requests.push({ url, method: options.method || 'GET', body: options.body })
    if (url === '/api/auth/account') {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          user_id: '11111111-1111-4111-8111-111111111111',
          login_name: 'alice',
          display_name: null,
          has_avatar: false,
          avatar_url: null,
          has_mcp_token: false,
          mcp_write_enabled: false,
          mcp_endpoint: 'https://mcp.191226269.xyz/mcp',
        }),
      }
    }
    if (url === '/api/auth/profile' && options.method === 'PATCH') {
      const payload = JSON.parse(options.body)
      return {
        ok: true,
        status: 200,
        json: async () => ({
          display_name: payload.display_name.trim() || null,
          message: '昵称已更新',
        }),
      }
    }
    if (url === '/api/auth/avatar' && options.method === 'POST') {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          has_avatar: true,
          avatar_url: '/api/auth/avatar?v=abc123def456',
          message: '头像已更新',
        }),
      }
    }
    if (url === '/api/auth/avatar' && options.method === 'DELETE') {
      return { ok: true, status: 204, json: async () => ({}) }
    }
    if (url === '/api/auth/mcp-token' && options.method === 'POST') {
      return {
        ok: true,
        status: 201,
        json: async () => ({
          token: 'prk_fresh_token_abc',
          has_mcp_token: true,
          mcp_write_enabled: false,
          mcp_endpoint: 'https://mcp.191226269.xyz/mcp',
          message: '已生成新的 MCP 访问令牌',
        }),
      }
    }
    if (url === '/api/auth/mcp-token' && options.method === 'DELETE') {
      return { ok: true, status: 204, json: async () => ({}) }
    }
    if (url === '/api/auth/mcp-write' && options.method === 'PUT') {
      const payload = JSON.parse(options.body)
      return {
        ok: true,
        status: 200,
        json: async () => ({
          mcp_write_enabled: payload.enabled,
          message: payload.enabled ? '已开启 MCP 写入权限' : '已切换为 MCP 只读模式',
        }),
      }
    }
    if (url === '/api/auth/password' && options.method === 'POST') {
      return { ok: true, status: 200, json: async () => ({ message: '密码已更新' }) }
    }
    return { ok: false, status: 404, json: async () => ({ error: 'not found' }) }
  }

  const root = node('root')
  const app = renderer.createApp(AccountView)
  app.mount(root)
  await flush()

  try {
    assert.match(text(root), /alice/)

    // 修改昵称并保存
    find(root, n => n.props.id === 'profile-display-name').props['onUpdate:modelValue']('茶鸣')
    await nextTick()
    const forms = findAll(root, n => n.type === 'form')
    await forms[0].props.onSubmit({ preventDefault() {} })
    await flush()
    const profileReq = requests.find(r => r.url === '/api/auth/profile' && r.method === 'PATCH')
    assert.ok(profileReq, 'should submit PATCH /api/auth/profile')
    assert.deepEqual(JSON.parse(profileReq.body), { display_name: '茶鸣' })
    assert.match(text(root), /昵称已更新/)

    // 上传头像并移除头像
    const fileInput = find(root, n => n.props.id === 'profile-avatar-file')
    await fileInput.props.onChange({
      target: {
        files: [new Blob([new Uint8Array([0x89, 0x50, 0x4e, 0x47])], { type: 'image/png' })],
        value: 'avatar.png',
      },
    })
    await flush()
    assert.ok(requests.some(r => r.url === '/api/auth/avatar' && r.method === 'POST'))
    assert.match(text(root), /头像已更新/)
    const removeAvatarBtn = find(root, n => n.type === 'button' && text(n).includes('移除头像'))
    assert.ok(removeAvatarBtn, 'should render remove avatar button after upload')
    await removeAvatarBtn.props.onClick()
    await flush()
    assert.ok(requests.some(r => r.url === '/api/auth/avatar' && r.method === 'DELETE'))

    const selectPanel = async label => {
      find(root, n => n.type === 'button' && text(n) === label).props.onClick()
      await flush()
    }
    assert.equal(find(root, n => n.props.id === 'profile-display-name').props.disabled, false)
    assert.ok(!find(root, n => n.props.role === 'switch'))
    await selectPanel('MCP 接入')
    assert.match(text(root), /只读/)
    // 切换 MCP 写权限开关
    const writeSwitch = find(root, n => n.props.role === 'switch')
    assert.ok(writeSwitch, 'should render MCP write permission switch')
    assert.equal(writeSwitch.props['aria-checked'], 'false')
    await writeSwitch.props.onClick()
    await flush()
    const writeReq = requests.find(r => r.url === '/api/auth/mcp-write' && r.method === 'PUT')
    assert.ok(writeReq, 'should send PUT /api/auth/mcp-write')
    assert.deepEqual(JSON.parse(writeReq.body), { enabled: true })
    assert.equal(writeSwitch.props['aria-checked'], 'true')
    assert.match(text(root), /MCP 可读写/)

    // 点击生成令牌按钮
    const generateBtn = find(root, n => n.type === 'button' && text(n).includes('生成个人令牌'))
    assert.ok(generateBtn, 'should render generate token button')
    await generateBtn.props.onClick()
    await flush()
    assert.match(text(root), /prk_fresh_token_abc/)
    assert.match(text(root), /https:\/\/mcp\.191226269\.xyz\/mcp/)

    await selectPanel('个人资料')
    await selectPanel('MCP 接入')
    assert.doesNotMatch(text(root), /prk_fresh_token_abc/)
    // 撤销令牌（带确认步骤）
    const revokeBtn = find(root, n => n.type === 'button' && text(n).includes('撤销令牌'))
    assert.ok(revokeBtn, 'should render revoke token button')
    await revokeBtn.props.onClick()
    await flush()
    const confirmRevokeBtn = find(root, n => n.type === 'button' && text(n).includes('确认撤销'))
    assert.ok(confirmRevokeBtn, 'should require confirmation before revoking')
    await confirmRevokeBtn.props.onClick()
    await flush()
    assert.ok(requests.some(r => r.url === '/api/auth/mcp-token' && r.method === 'DELETE'))

    await selectPanel('账号安全')
    // 修改密码
    find(root, n => n.props.id === 'current-password').props['onUpdate:modelValue']('old-password-123')
    find(root, n => n.props.id === 'new-password').props['onUpdate:modelValue']('new-password-456')
    find(root, n => n.props.id === 'confirm-new-password').props['onUpdate:modelValue']('new-password-456')
    await nextTick()
    const pwdForm = find(root, n => n.type === 'form')
    await pwdForm.props.onSubmit({ preventDefault() {} })
    await flush()
    const pwdReq = requests.find(r => r.url === '/api/auth/password')
    assert.ok(pwdReq, 'should submit password change')
    assert.deepEqual(JSON.parse(pwdReq.body), {
      current_password: 'old-password-123',
      new_password: 'new-password-456',
    })
    assert.match(text(root), /密码已更新/)
  } finally {
    app.unmount()
    globalThis.fetch = previousFetch
  }
})

test('sidebar and account share a load; a late response cannot restore a signed-out profile', async () => {
  const { accountProfile, clearAccountProfile, loadAccountProfile } = await import('../src/data/accountProfile.js')
  const original = globalThis.fetch
  const pending = []
  globalThis.fetch = () => new Promise(resolve => pending.push(resolve))
  clearAccountProfile()
  try {
    const first = loadAccountProfile()
    const duplicate = loadAccountProfile({ force: true })
    assert.equal(pending.length, 1)
    clearAccountProfile()
    const next = loadAccountProfile()
    pending[1](Response.json({ login_name: 'new' }))
    await next
    pending[0](Response.json({ login_name: 'old' }))
    await Promise.all([first, duplicate])
    assert.equal(accountProfile.value.login_name, 'new')
  } finally {
    clearAccountProfile()
    globalThis.fetch = original
  }
})
