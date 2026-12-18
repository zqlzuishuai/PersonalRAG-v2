<script setup>
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import AppIcon from '../components/AppIcon.vue'
import {
  accountProfile,
  loadAccountProfile,
  profileDisplayName,
  profileInitial,
  setAccountProfile,
} from '../data/accountProfile.js'

const router = useRouter()

// 账号资料与 MCP 状态摘要（直接复用全局共享状态，更新后侧栏即时同步）
const loading = ref(true)
const loadError = ref('')
const account = accountProfile

// 个人资料（昵称 + 头像上传/移除）
const displayNameInput = ref('')
const profileBusy = ref(false)
const profileError = ref('')
const profileNotice = ref('')
const avatarInput = ref(null)
const avatarBusy = ref(false)
const avatarError = ref('')
const avatarNotice = ref('')

// MCP 写权限自助开关状态
const writeBusy = ref(false)
const writeError = ref('')
const writeNotice = ref('')

// MCP 个人访问令牌签发/轮换/撤销状态
const tokenBusy = ref(false)
const tokenError = ref('')
const tokenNotice = ref('')
const freshToken = ref('')
const confirmAction = ref('') // '' | 'rotate' | 'revoke'
const copiedKind = ref('') // '' | 'token' | 'config' | 'ingest'
let copyTimer = null

// 修改登录密码表单状态
const currentPassword = ref('')
const newPassword = ref('')
const confirmNewPassword = ref('')
const passwordBusy = ref(false)
const passwordError = ref('')
const passwordNotice = ref('')

const shownName = computed(() => profileDisplayName(account.value))
const shownInitial = computed(() => profileInitial(account.value))

// 为支持 Streamable HTTP + Bearer Header 的 MCP 客户端拼装即用配置片段。
const mcpClientSnippet = computed(() => {
  if (!freshToken.value || !account.value?.mcp_endpoint) return ''
  return JSON.stringify(
    {
      mcpServers: {
        personalrag: {
          type: 'http',
          url: account.value.mcp_endpoint,
          headers: {
            Authorization: `Bearer ${freshToken.value}`,
          },
        },
      },
    },
    null,
    2,
  )
})

/**
 * 加载当前登录账号信息；若服务端返回 401（例如账号已被管理员禁用），立即退回登录页。
 */
async function loadAccount() {
  loading.value = true
  loadError.value = ''
  try {
    const result = await loadAccountProfile({ force: true })
    if (result.status === 401) {
      await router.replace('/login')
      return
    }
    displayNameInput.value = result.data?.display_name || ''
  } catch (reason) {
    loadError.value = reason?.message || '无法加载账号信息，请稍后重试'
  } finally {
    loading.value = false
  }
}

/**
 * 保存自定义昵称（留空提交表示清除昵称，侧栏回落显示登录用户名）。
 */
async function submitProfileName() {
  if (profileBusy.value || !account.value) return
  profileBusy.value = true
  profileError.value = ''
  profileNotice.value = ''
  try {
    const response = await fetch('/api/auth/profile', {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ display_name: displayNameInput.value }),
    })
    if (response.status === 401) {
      await router.replace('/login')
      return
    }
    const data = await response.json().catch(() => ({}))
    if (!response.ok) throw new Error(data.error || '保存昵称失败')
    displayNameInput.value = data.display_name || ''
    setAccountProfile({ display_name: data.display_name ?? null })
    profileNotice.value = data.message || '昵称已更新'
  } catch (reason) {
    profileError.value = reason?.message || '保存昵称失败，请稍后重试'
  } finally {
    profileBusy.value = false
  }
}

/**
 * 触发本地文件选择框；选中 PNG/JPEG/WebP 后直接上传并更新共享头像 URL。
 */
function pickAvatarFile() {
  if (avatarBusy.value) return
  avatarInput.value?.click?.()
}

async function handleAvatarChange(event) {
  const file = event?.target?.files?.[0]
  if (event?.target) event.target.value = ''
  if (!file || avatarBusy.value) return

  avatarError.value = ''
  avatarNotice.value = ''
  if (file.size > 2 * 1024 * 1024) {
    avatarError.value = '头像图片大小不能超过 2 MB'
    return
  }

  avatarBusy.value = true
  try {
    const form = new FormData()
    form.append('file', file)
    const response = await fetch('/api/auth/avatar', {
      method: 'POST',
      body: form,
    })
    if (response.status === 401) {
      await router.replace('/login')
      return
    }
    const data = await response.json().catch(() => ({}))
    if (!response.ok) throw new Error(data.error || '上传头像失败')
    setAccountProfile({
      has_avatar: true,
      avatar_url: data.avatar_url || null,
    })
    avatarNotice.value = data.message || '头像已更新'
  } catch (reason) {
    avatarError.value = reason?.message || '上传头像失败，请稍后重试'
  } finally {
    avatarBusy.value = false
  }
}

async function removeAvatar() {
  if (avatarBusy.value || !account.value?.has_avatar) return
  avatarBusy.value = true
  avatarError.value = ''
  avatarNotice.value = ''
  try {
    const response = await fetch('/api/auth/avatar', { method: 'DELETE' })
    if (response.status === 401) {
      await router.replace('/login')
      return
    }
    if (!response.ok) {
      const data = await response.json().catch(() => ({}))
      throw new Error(data.error || '移除头像失败')
    }
    setAccountProfile({ has_avatar: false, avatar_url: null })
    avatarNotice.value = '已移除自定义头像'
  } catch (reason) {
    avatarError.value = reason?.message || '移除头像失败，请稍后重试'
  } finally {
    avatarBusy.value = false
  }
}

/**
 * 切换当前账号的 MCP 写入权限（只读 / 可读写），保存后 MCP 端下一次请求立即生效。
 */
async function toggleMcpWrite() {
  if (writeBusy.value || !account.value) return
  const nextEnabled = !account.value.mcp_write_enabled
  writeBusy.value = true
  writeError.value = ''
  writeNotice.value = ''
  try {
    const response = await fetch('/api/auth/mcp-write', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled: nextEnabled }),
    })
    if (response.status === 401) {
      await router.replace('/login')
      return
    }
    const data = await response.json().catch(() => ({}))
    if (!response.ok) throw new Error(data.error || '更新 MCP 写入权限失败')
    setAccountProfile({ mcp_write_enabled: Boolean(data.mcp_write_enabled) })
    writeNotice.value = data.message || (nextEnabled ? '已开启 MCP 写入权限' : '已切换为 MCP 只读模式')
  } catch (reason) {
    writeError.value = reason?.message || '更新 MCP 写入权限失败，请稍后重试'
  } finally {
    writeBusy.value = false
  }
}

/**
 * 发起生成或轮换个人 MCP Token 请求（若已有令牌先经二次确认）。
 */
async function handleRotateClick() {
  if (tokenBusy.value) return
  if (account.value?.has_mcp_token && confirmAction.value !== 'rotate') {
    confirmAction.value = 'rotate'
    return
  }
  confirmAction.value = ''
  tokenBusy.value = true
  tokenError.value = ''
  tokenNotice.value = ''
  try {
    const response = await fetch('/api/auth/mcp-token', { method: 'POST' })
    if (response.status === 401) {
      await router.replace('/login')
      return
    }
    const data = await response.json().catch(() => ({}))
    if (!response.ok) throw new Error(data.error || '生成 MCP 令牌失败')
    freshToken.value = data.token || ''
    setAccountProfile({
      has_mcp_token: true,
      mcp_endpoint: data.mcp_endpoint || account.value?.mcp_endpoint,
    })
    tokenNotice.value = data.message || '已生成新的 MCP 访问令牌，请立即复制保存'
  } catch (reason) {
    tokenError.value = reason?.message || '生成 MCP 令牌失败，请稍后重试'
  } finally {
    tokenBusy.value = false
  }
}

/**
 * 撤销当前个人 MCP Token（先要求二次确认，防止误操作导致客户端断连）。
 */
async function handleRevokeClick() {
  if (tokenBusy.value) return
  if (confirmAction.value !== 'revoke') {
    confirmAction.value = 'revoke'
    return
  }
  confirmAction.value = ''
  tokenBusy.value = true
  tokenError.value = ''
  tokenNotice.value = ''
  try {
    const response = await fetch('/api/auth/mcp-token', { method: 'DELETE' })
    if (response.status === 401) {
      await router.replace('/login')
      return
    }
    if (!response.ok) {
      const data = await response.json().catch(() => ({}))
      throw new Error(data.error || '撤销 MCP 令牌失败')
    }
    freshToken.value = ''
    setAccountProfile({ has_mcp_token: false })
    tokenNotice.value = '已撤销 MCP 访问令牌，旧凭据已立即失效。'
  } catch (reason) {
    tokenError.value = reason?.message || '撤销 MCP 令牌失败，请稍后重试'
  } finally {
    tokenBusy.value = false
  }
}

async function copyText(kind, value) {
  if (!value || !globalThis.navigator?.clipboard?.writeText) return
  try {
    await globalThis.navigator.clipboard.writeText(value)
    copiedKind.value = kind
    if (copyTimer) clearTimeout(copyTimer)
    copyTimer = setTimeout(() => {
      if (copiedKind.value === kind) copiedKind.value = ''
      copyTimer = null
    }, 2000)
  } catch {
    tokenError.value = '自动复制失败，请手动选中复制。'
  }
}

async function submitPasswordChange() {
  if (passwordBusy.value) return
  passwordError.value = ''
  passwordNotice.value = ''
  if (newPassword.value !== confirmNewPassword.value) {
    passwordError.value = '两次输入的新密码不一致'
    return
  }
  passwordBusy.value = true
  try {
    const response = await fetch('/api/auth/password', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        current_password: currentPassword.value,
        new_password: newPassword.value,
      }),
    })
    const data = await response.json().catch(() => ({}))
    if (!response.ok) throw new Error(data.error || '修改密码失败')
    currentPassword.value = ''
    newPassword.value = ''
    confirmNewPassword.value = ''
    passwordNotice.value = data.message || '密码已更新'
  } catch (reason) {
    passwordError.value = reason?.message || '修改密码失败，请稍后重试'
  } finally {
    passwordBusy.value = false
  }
}

onMounted(loadAccount)
onBeforeUnmount(() => {
  if (copyTimer) {
    clearTimeout(copyTimer)
    copyTimer = null
  }
})
</script>

<template>
  <main class="account-page">
    <header class="page-heading">
      <div>
        <h1>账号与 MCP 接入</h1>
        <p class="page-description">管理你的个人资料与 MCP 凭据：Web 与 MCP 共享同一账号状态，头像、昵称、令牌与写权限变更均即时同步。</p>
      </div>
    </header>

    <p v-if="loadError" class="error" role="alert">{{ loadError }}</p>
    <p v-else-if="loading" class="page-description">正在加载账号信息…</p>

    <template v-else-if="account">
      <section class="data-section">
        <div class="section-toolbar">
          <h2>个人资料</h2>
        </div>
        <div class="profile-editor">
          <div class="profile-avatar-row">
            <div class="profile-avatar-preview">
              <img v-if="account.avatar_url" :src="account.avatar_url" :alt="shownName" />
              <span v-else-if="shownInitial" class="user-avatar-initial">{{ shownInitial }}</span>
              <AppIcon v-else name="user" :size="28" />
            </div>
            <div class="profile-avatar-controls">
              <div class="actions">
                <button type="button" :disabled="avatarBusy" @click="pickAvatarFile">
                  <AppIcon name="upload" :size="15" />
                  <span>{{ avatarBusy ? '正在上传…' : account.has_avatar ? '更换头像' : '上传头像' }}</span>
                </button>
                <button v-if="account.has_avatar" type="button" class="danger" :disabled="avatarBusy" @click="removeAvatar">
                  移除头像
                </button>
                <input
                  ref="avatarInput"
                  id="profile-avatar-file"
                  class="sr-only-input"
                  type="file"
                  accept="image/png,image/jpeg,image/webp"
                  @change="handleAvatarChange"
                />
              </div>
              <small>支持 PNG、JPEG、WebP 图片，大小不超过 2 MB</small>
              <p v-if="avatarError" class="error" role="alert">{{ avatarError }}</p>
              <p v-else-if="avatarNotice" class="success-note" role="status">{{ avatarNotice }}</p>
            </div>
          </div>

          <form class="profile-name-form" :aria-busy="profileBusy" @submit.prevent="submitProfileName">
            <div class="profile-name-field">
              <label for="profile-display-name">昵称</label>
              <div class="profile-name-row">
                <input
                  id="profile-display-name"
                  v-model="displayNameInput"
                  maxlength="50"
                  :placeholder="account.login_name"
                  :disabled="profileBusy"
                />
                <button type="submit" class="primary" :disabled="profileBusy">
                  {{ profileBusy ? '保存中…' : '保存昵称' }}
                </button>
              </div>
              <small>展示在左下角侧栏，最多 50 字；留空保存将默认显示用户名 {{ account.login_name }}</small>
            </div>
            <p v-if="profileError" class="error" role="alert">{{ profileError }}</p>
            <p v-else-if="profileNotice" class="success-note" role="status">{{ profileNotice }}</p>
          </form>
        </div>
      </section>

      <section class="data-section">
        <div class="section-toolbar">
          <h2>账号状态与 MCP 权限</h2>
          <span class="status-pill" :class="account.mcp_write_enabled ? 'is-write' : 'is-readonly'">
            {{ account.mcp_write_enabled ? 'MCP 可读写' : 'MCP 只读' }}
          </span>
        </div>
        <dl class="account-summary">
          <div>
            <dt>登录用户名</dt>
            <dd>{{ account.login_name }}</dd>
          </div>
          <div>
            <dt>MCP 接入地址</dt>
            <dd><code>{{ account.mcp_endpoint }}</code></dd>
          </div>
          <div>
            <dt>外部同步接入地址</dt>
            <dd class="actions">
              <code v-if="account.ingest_endpoint">{{ account.ingest_endpoint }}</code>
              <span v-else>未配置</span>
              <button
                v-if="account.ingest_endpoint"
                type="button"
                @click="copyText('ingest', account.ingest_endpoint)"
              >
                <AppIcon :name="copiedKind === 'ingest' ? 'check' : 'copy'" :size="14" />
                <span>{{ copiedKind === 'ingest' ? '已复制地址' : '复制地址' }}</span>
              </button>
            </dd>
          </div>
          <div>
            <dt>个人 MCP 令牌</dt>
            <dd>{{ account.has_mcp_token ? '已签发（服务端仅保存 SHA-256 哈希）' : '尚未签发' }}</dd>
          </div>
        </dl>

        <div class="mcp-write-toggle">
          <div class="mcp-write-copy">
            <strong id="mcp-write-label">允许 MCP 写入资料</strong>
            <small id="mcp-write-desc">
              开启后，使用同一枚个人 <code>prk_...</code> 令牌即可同时调用 MCP 写入工具（创建、移动、重命名或删除文件夹与文档）与外部插件同步接口（<code>/api/ingest/*</code>）；关闭后仅开放只读检索与查看工具，变更即时生效。
            </small>
            <p v-if="writeError" class="error" role="alert">{{ writeError }}</p>
            <p v-else-if="writeNotice" class="success-note" role="status">{{ writeNotice }}</p>
          </div>
          <button
            type="button"
            role="switch"
            class="switch-control"
            :class="{ 'is-on': account.mcp_write_enabled }"
            :aria-checked="String(Boolean(account.mcp_write_enabled))"
            aria-labelledby="mcp-write-label"
            aria-describedby="mcp-write-desc"
            :disabled="writeBusy"
            @click="toggleMcpWrite"
          >
            <span class="switch-thumb" aria-hidden="true"></span>
            <span class="switch-text">{{ writeBusy ? '切换中…' : account.mcp_write_enabled ? '已开启' : '仅只读' }}</span>
          </button>
        </div>
      </section>

      <section class="data-section">
        <div class="section-toolbar">
          <h2>个人 MCP 访问令牌</h2>
          <div class="actions">
            <button
              type="button"
              class="primary"
              :disabled="tokenBusy"
              @click="handleRotateClick"
            >
              <AppIcon name="key" :size="15" />
              <span>{{ account.has_mcp_token ? '重新生成令牌' : '生成个人令牌' }}</span>
            </button>
            <button
              v-if="account.has_mcp_token"
              type="button"
              class="danger"
              :disabled="tokenBusy"
              @click="handleRevokeClick"
            >
              撤销令牌
            </button>
          </div>
        </div>

        <div class="account-panel-body">
          <div v-if="confirmAction === 'rotate'" class="confirm-banner" role="alert">
            <span>重新生成后，旧的 MCP 令牌将立即失效，已连接的客户端需要更新配置。</span>
            <div class="actions">
              <button type="button" class="primary" :disabled="tokenBusy" @click="handleRotateClick">确认重新生成</button>
              <button type="button" :disabled="tokenBusy" @click="confirmAction = ''">取消</button>
            </div>
          </div>

          <div v-if="confirmAction === 'revoke'" class="confirm-banner" role="alert">
            <span>撤销后，所有使用该令牌的 MCP 客户端将立即失去访问权限。</span>
            <div class="actions">
              <button type="button" class="danger" :disabled="tokenBusy" @click="handleRevokeClick">确认撤销</button>
              <button type="button" :disabled="tokenBusy" @click="confirmAction = ''">取消</button>
            </div>
          </div>

          <p v-if="tokenError" class="error" role="alert">{{ tokenError }}</p>
          <p v-if="tokenNotice" class="success-note" role="status">{{ tokenNotice }}</p>

          <div v-if="freshToken" class="token-reveal">
            <div class="token-reveal-head">
              <strong>本次新令牌（离开或刷新页面后不再显示明文）</strong>
              <button type="button" @click="copyText('token', freshToken)">
                <AppIcon :name="copiedKind === 'token' ? 'check' : 'copy'" :size="14" />
                <span>{{ copiedKind === 'token' ? '已复制令牌' : '复制令牌' }}</span>
              </button>
            </div>
            <pre class="code-block"><code>{{ freshToken }}</code></pre>

            <div class="token-reveal-head">
              <strong>MCP 客户端配置示例（Streamable HTTP）</strong>
              <button type="button" @click="copyText('config', mcpClientSnippet)">
                <AppIcon :name="copiedKind === 'config' ? 'check' : 'copy'" :size="14" />
                <span>{{ copiedKind === 'config' ? '已复制配置' : '复制配置' }}</span>
              </button>
            </div>
            <pre class="code-block"><code>{{ mcpClientSnippet }}</code></pre>
          </div>
          <p v-else class="page-description">
            每个账号对应一把个人 Bearer 令牌，权限与当前账号同步（新注册账号默认只读，仅可检索与查看已发布资料）。
          </p>
        </div>
      </section>

      <section class="data-section">
        <div class="section-toolbar">
          <h2>修改登录密码</h2>
        </div>
        <form class="account-password-form" :aria-busy="passwordBusy" @submit.prevent="submitPasswordChange">
          <div>
            <label for="current-password">当前密码</label>
            <input
              id="current-password"
              v-model="currentPassword"
              type="password"
              autocomplete="current-password"
              required
              :disabled="passwordBusy"
            />
          </div>
          <div>
            <label for="new-password">新密码</label>
            <input
              id="new-password"
              v-model="newPassword"
              type="password"
              autocomplete="new-password"
              minlength="10"
              maxlength="128"
              required
              :disabled="passwordBusy"
            />
            <small>10–128 位，不能全为空格</small>
          </div>
          <div>
            <label for="confirm-new-password">确认新密码</label>
            <input
              id="confirm-new-password"
              v-model="confirmNewPassword"
              type="password"
              autocomplete="new-password"
              minlength="10"
              maxlength="128"
              required
              :disabled="passwordBusy"
            />
          </div>
          <p v-if="passwordError" class="error" role="alert">{{ passwordError }}</p>
          <p v-if="passwordNotice" class="success-note" role="status">{{ passwordNotice }}</p>
          <div class="actions">
            <button type="submit" class="primary" :disabled="passwordBusy">
              {{ passwordBusy ? '正在更新密码…' : '更新密码' }}
            </button>
          </div>
        </form>
      </section>
    </template>
  </main>
</template>
