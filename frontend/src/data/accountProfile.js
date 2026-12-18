import { ref } from 'vue'

/**
 * 当前登录账号的跨视图共享状态。
 *
 * App.vue 左下角头像/昵称入口与 AccountView.vue 共用此状态，
 * 在资料页修改昵称、上传/移除头像或切换 MCP 开关时，侧栏可即时同步更新。
 */
export const accountProfile = ref(null)

let pendingRequest = null
let freshUntil = 0

/**
 * 计算对外展示名称：优先显示自定义昵称，未设置时回落到登录用户名。
 */
export function profileDisplayName(profile) {
  const nickname = typeof profile?.display_name === 'string' ? profile.display_name.trim() : ''
  if (nickname) return nickname
  const loginName = typeof profile?.login_name === 'string' ? profile.login_name.trim() : ''
  return loginName || '个人账号'
}

/**
 * 未上传自定义头像时，取昵称或用户名的首字符作为默认圆形头像文字。
 */
export function profileInitial(profile) {
  const name = (
    (typeof profile?.display_name === 'string' && profile.display_name.trim())
    || (typeof profile?.login_name === 'string' && profile.login_name.trim())
    || ''
  )
  return name ? Array.from(name)[0].toUpperCase() : ''
}

/**
 * 局部更新共享账号资料，避免修改单个字段时整页重载。
 */
export function setAccountProfile(next) {
  pendingRequest = null
  if (!next) {
    accountProfile.value = null
    return
  }
  accountProfile.value = { ...(accountProfile.value || {}), ...next }
}

/**
 * 退出登录或切换账号时清空缓存资料，防止短暂展示上一个用户的昵称或头像。
 */
export function clearAccountProfile() {
  freshUntil = 0
  accountProfile.value = null
  pendingRequest = null
}

/**
 * 从 /api/auth/account 拉取当前登录账号资料并写入共享状态。
 */
export async function loadAccountProfile({ force = false } = {}) {
  if (!force && accountProfile.value && Date.now() < freshUntil) {
    return { status: 200, data: accountProfile.value }
  }
  if (pendingRequest) return pendingRequest

  const request = (async () => {
    const response = await fetch('/api/auth/account')
    if (pendingRequest !== request) return { cancelled: true }
    if (response.status === 401) {
      accountProfile.value = null
      return { status: 401, data: null }
    }
    const data = await response.json().catch(() => ({}))
    if (!response.ok) {
      throw new Error(data.error || '无法加载账号信息')
    }
    if (pendingRequest !== request) return { cancelled: true }
    freshUntil = Date.now() + 30_000
    accountProfile.value = data
    return { status: response.status, data }
  })()

  pendingRequest = request
  try {
    return await request
  } finally {
    if (pendingRequest === request) pendingRequest = null
  }
}
