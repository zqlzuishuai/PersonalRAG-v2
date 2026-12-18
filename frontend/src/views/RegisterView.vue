<script setup>
import { nextTick, onMounted, onUnmounted, ref } from 'vue'

// Cloudflare Turnstile 显式渲染脚本地址（由后端下发公钥时按需加载）。
const TURNSTILE_SCRIPT_SRC = 'https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit'

const loginName = ref('')
const password = ref('')
const confirmPassword = ref('')
const busy = ref(false)
const error = ref('')
const created = ref(false)

// 公开注册配置：默认认为已开放，加载 /api/auth/config 后以服务端为准。
const configLoaded = ref(false)
const registrationOpen = ref(true)
const turnstileSiteKey = ref('')
const turnstileToken = ref('')
const turnstileContainer = ref(null)
let turnstileWidgetId = null

/**
 * 动态加载 Cloudflare Turnstile JS SDK（避免页面重复注入多个 script 标签）。
 */
function ensureTurnstileScript() {
  if (globalThis.window?.turnstile) return Promise.resolve(globalThis.window.turnstile)
  if (typeof globalThis.document === 'undefined') return Promise.resolve(null)
  return new Promise((resolve, reject) => {
    const existing = globalThis.document.querySelector(`script[src="${TURNSTILE_SCRIPT_SRC}"]`)
    if (existing) {
      existing.addEventListener('load', () => resolve(globalThis.window?.turnstile || null), { once: true })
      existing.addEventListener('error', () => reject(new Error('无法加载人机验证组件')), { once: true })
      return
    }
    const script = globalThis.document.createElement('script')
    script.src = TURNSTILE_SCRIPT_SRC
    script.async = true
    script.defer = true
    script.onload = () => resolve(globalThis.window?.turnstile || null)
    script.onerror = () => reject(new Error('无法加载人机验证组件'))
    globalThis.document.head.appendChild(script)
  })
}

/**
 * 渲染 Turnstile 小组件并监听通过、过期与异常回调。
 */
async function mountTurnstile() {
  if (!turnstileSiteKey.value || !registrationOpen.value) return
  try {
    const api = await ensureTurnstileScript()
    await nextTick()
    if (!api || !turnstileContainer.value) return
    turnstileWidgetId = api.render(turnstileContainer.value, {
      sitekey: turnstileSiteKey.value,
      theme: 'light',
      callback(token) {
        turnstileToken.value = token || ''
      },
      'expired-callback'() {
        turnstileToken.value = ''
      },
      'error-callback'() {
        turnstileToken.value = ''
      },
    })
  } catch (reason) {
    error.value = reason?.message || '无法加载人机验证组件，请刷新页面重试'
  }
}

/**
 * 提交失败后重置一次性 Turnstile 令牌，避免复用已消费令牌再次报错。
 */
function resetTurnstile() {
  turnstileToken.value = ''
  if (turnstileWidgetId !== null && globalThis.window?.turnstile?.reset) {
    globalThis.window.turnstile.reset(turnstileWidgetId)
  }
}

onMounted(async () => {
  try {
    const response = await fetch('/api/auth/config')
    if (response.ok) {
      const config = await response.json().catch(() => ({}))
      if (typeof config.registration_open === 'boolean') {
        registrationOpen.value = config.registration_open
      }
      turnstileSiteKey.value = typeof config.turnstile_site_key === 'string' ? config.turnstile_site_key : ''
    }
  } catch {
    // 读取公开配置失败时不阻断页面渲染，仍由服务端在提交时做最终拦截。
  } finally {
    configLoaded.value = true
  }
  await mountTurnstile()
})

onUnmounted(() => {
  if (turnstileWidgetId !== null && globalThis.window?.turnstile?.remove) {
    globalThis.window.turnstile.remove(turnstileWidgetId)
    turnstileWidgetId = null
  }
})

async function register() {
  if (busy.value) return
  error.value = ''
  if (password.value !== confirmPassword.value) {
    error.value = '两次输入的密码不一致'
    return
  }
  if (turnstileSiteKey.value && !turnstileToken.value) {
    error.value = '请先完成人机验证'
    return
  }
  busy.value = true
  try {
    const payload = {
      login_name: loginName.value,
      password: password.value,
      ...(turnstileSiteKey.value ? { turnstile_token: turnstileToken.value } : {}),
    }
    const response = await fetch('/api/auth/register', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    })
    const result = await response.json().catch(() => ({}))
    if (!response.ok) throw new Error(result.error || '注册失败，请稍后重试')
    created.value = true
    password.value = ''
    confirmPassword.value = ''
    turnstileToken.value = ''
  } catch (reason) {
    error.value = reason.message || '网络连接失败，请稍后重试'
    resetTurnstile()
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <div class="workspace registration-page">
    <main class="registration-card">
      <RouterLink class="registration-back" to="/login">← 返回登录</RouterLink>
      <span class="registration-caption">PERSONALRAG · 个人资料库</span>
      <h1>{{ created ? '账号已创建' : registrationOpen ? '创建你的账号' : '暂未开放注册' }}</h1>
      <p class="page-description">
        {{
          created
            ? '注册成功，请使用新账号登录；登录后可在「账号与 MCP」页面自助生成 MCP 访问令牌。'
            : registrationOpen
              ? '拥有独立的资料库，整理原文、版本与知识，并可同步接入个人 MCP。'
              : '当前站点未开放公开注册，请返回使用已有账号登录。'
        }}
      </p>
      <RouterLink v-if="created || (configLoaded && !registrationOpen)" class="registration-login" to="/login">
        前往登录
      </RouterLink>
      <form v-else @submit.prevent="register" :aria-busy="busy">
        <div>
          <label for="register-name">用户名</label>
          <input
            id="register-name"
            v-model="loginName"
            autocomplete="username"
            minlength="3"
            maxlength="32"
            pattern="[a-zA-Z0-9_][a-zA-Z0-9_-]{2,31}"
            required
            :disabled="busy"
            aria-describedby="register-name-help"
          />
          <small id="register-name-help">3–32 位字母、数字、下划线或短横线，不区分大小写</small>
        </div>
        <div>
          <label for="register-password">密码</label>
          <input
            id="register-password"
            v-model="password"
            type="password"
            autocomplete="new-password"
            minlength="10"
            maxlength="128"
            required
            :disabled="busy"
          />
          <small>10–128 位，请使用独立的长密码</small>
        </div>
        <div>
          <label for="register-confirm">确认密码</label>
          <input
            id="register-confirm"
            v-model="confirmPassword"
            type="password"
            autocomplete="new-password"
            minlength="10"
            maxlength="128"
            required
            :disabled="busy"
          />
        </div>
        <div v-if="turnstileSiteKey" class="turnstile-slot">
          <div ref="turnstileContainer"></div>
        </div>
        <p v-if="error" class="error" role="alert">{{ error }}</p>
        <button type="submit" class="primary" :disabled="busy">
          {{ busy ? '正在创建账号…' : '注册账号' }}
        </button>
      </form>
    </main>
  </div>
</template>
