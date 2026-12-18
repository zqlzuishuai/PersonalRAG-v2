const DIMENSION_KEY_RE = /^[a-z][a-z0-9_]{1,31}$/
const MAX_DIMENSIONS = 20
const MAX_LABEL_LEN = 50
const MAX_DESCRIPTION_LEN = 500

export const PROFILE_SOURCE_OPTIONS = [
  { value: 'conversation', label: '会话记录' },
  { value: 'file', label: '上传资料' },
  { value: 'web', label: '网页摘录' },
]

export const EXTRACTION_STATUS_LABELS = {
  running: '提取中',
  pending_review: '待审校',
  applied: '已应用',
  discarded: '已放弃',
  failed: '提取失败',
}

function normalizeList(rawItems) {
  if (!Array.isArray(rawItems)) return []
  const result = []
  const seenLower = new Set()
  for (const item of rawItems) {
    if (typeof item !== 'string') continue
    const cleaned = item.replace(/\0/g, '').trim()
    if (!cleaned) continue
    const lowered = cleaned.toLowerCase()
    if (seenLower.has(lowered)) continue
    seenLower.add(lowered)
    result.push(cleaned)
  }
  return result
}

/**
 * 校验自定义画像维度表单输入，合法返回 null，否则返回中文错误提示。
 */
export function validateCustomDimension(dimension, existingKeys = []) {
  const input = dimension && typeof dimension === 'object' ? dimension : {}
  const key = typeof input.key === 'string' ? input.key.trim() : ''
  if (!key) return '维度标识不能为空'
  if (!DIMENSION_KEY_RE.test(key)) {
    return '维度标识仅支持小写字母开头，由小写字母、数字和下划线组成，长度 2–32 位'
  }

  const keySet = new Set(
    Array.from(existingKeys || [], (item) => (typeof item === 'string' ? item.trim() : '')).filter(Boolean),
  )
  if (keySet.has(key)) return '维度标识已存在，请更换其他标识'
  if (keySet.size >= MAX_DIMENSIONS) return `最多支持 ${MAX_DIMENSIONS} 个提取维度`

  if (typeof input.label === 'string' && input.label.includes('\0')) {
    return '维度名称不能包含非法空字符'
  }
  const label = typeof input.label === 'string' ? input.label.trim() : ''
  if (!label) return '维度名称不能为空'
  if (label.length > MAX_LABEL_LEN) return `维度名称不能超过 ${MAX_LABEL_LEN} 个字符`

  if (input.value_type !== 'text' && input.value_type !== 'list') {
    return '维度类型必须是 text 或 list'
  }

  if (typeof input.description === 'string' && input.description.includes('\0')) {
    return '提取说明不能包含非法空字符'
  }
  const description = typeof input.description === 'string' ? input.description.trim() : ''
  if (!description) return '提取说明不能为空'
  if (description.length > MAX_DESCRIPTION_LEN) {
    return `提取说明不能超过 ${MAX_DESCRIPTION_LEN} 个字符`
  }

  return null
}

/**
 * 向列表维度追加唯一条目（按大小写不敏感去重，不修改原数组）。
 */
export function addUniqueListItem(items, rawValue) {
  const list = normalizeList(items)
  const candidate = typeof rawValue === 'string' ? rawValue.replace(/\0/g, '').trim() : ''
  if (!candidate) return list
  const lowered = candidate.toLowerCase()
  if (list.some((item) => item.toLowerCase() === lowered)) return list
  return [...list, candidate]
}

/**
 * 从列表维度移除指定条目（大小写不敏感匹配，不修改原数组）。
 */
export function removeListItem(items, target) {
  const list = normalizeList(items)
  const targetClean = typeof target === 'string' ? target.replace(/\0/g, '').trim() : ''
  if (!targetClean) return list
  const targetLower = targetClean.toLowerCase()
  return list.filter((item) => item.toLowerCase() !== targetLower)
}

/**
 * 对比当前正式画像与待审校建议草稿在各启用维度上的变化。
 */
export function computeProfileDiff(dimensions, currentData, proposedData) {
  const current = currentData && typeof currentData === 'object' ? currentData : {}
  const proposed = proposedData && typeof proposedData === 'object' ? proposedData : {}
  const enabledDims = (Array.isArray(dimensions) ? dimensions : []).filter((d) => d && d.enabled !== false)

  return enabledDims.map((dim) => {
    const key = dim.key
    const label = dim.label || key
    const valueType = dim.value_type === 'list' ? 'list' : 'text'

    if (valueType === 'list') {
      const currentList = normalizeList(current[key])
      const proposedList = normalizeList(proposed[key])
      const currentLower = new Set(currentList.map((item) => item.toLowerCase()))
      const proposedLower = new Set(proposedList.map((item) => item.toLowerCase()))
      const addedItems = proposedList.filter((item) => !currentLower.has(item.toLowerCase()))
      const removedItems = currentList.filter((item) => !proposedLower.has(item.toLowerCase()))
      return {
        key,
        label,
        value_type: 'list',
        changed: addedItems.length > 0 || removedItems.length > 0,
        currentValue: currentList,
        proposedValue: proposedList,
        addedItems,
        removedItems,
      }
    }

    const currentText = typeof current[key] === 'string' ? current[key].replace(/\0/g, '').trim() : ''
    const proposedText = typeof proposed[key] === 'string' ? proposed[key].replace(/\0/g, '').trim() : ''
    return {
      key,
      label,
      value_type: 'text',
      changed: currentText !== proposedText,
      currentValue: currentText,
      proposedValue: proposedText,
      addedItems: [],
      removedItems: [],
    }
  })
}

/**
 * 按当前启用维度构建标准化的可编辑画像数据副本。
 */
export function buildEditableProfileData(dimensions, rawData) {
  const source = rawData && typeof rawData === 'object' ? rawData : {}
  const result = {}
  for (const dim of Array.isArray(dimensions) ? dimensions : []) {
    if (!dim || dim.enabled === false) continue
    const val = source[dim.key]
    if (dim.value_type === 'list') {
      result[dim.key] = normalizeList(val)
    } else {
      result[dim.key] = typeof val === 'string' ? val.replace(/\0/g, '').trim() : ''
    }
  }
  return result
}

/**
 * 清理已删除维度残留的锁定键与黑名单键，避免提交时触发后端维度校验报错。
 */
export function pruneProfileGuards(dimensions, lockedKeys, rejectedItems) {
  const dims = Array.isArray(dimensions) ? dimensions : []
  const declaredKeys = new Set(dims.map((d) => d?.key).filter(Boolean))
  const listDimKeys = new Set(dims.filter((d) => d?.value_type === 'list').map((d) => d.key))

  const nextLocked = []
  const seenLocked = new Set()
  for (const rawKey of Array.isArray(lockedKeys) ? lockedKeys : []) {
    if (typeof rawKey !== 'string') continue
    const key = rawKey.trim()
    if (!key || !declaredKeys.has(key) || seenLocked.has(key)) continue
    seenLocked.add(key)
    nextLocked.push(key)
  }

  const nextRejected = {}
  if (rejectedItems && typeof rejectedItems === 'object' && !Array.isArray(rejectedItems)) {
    for (const [rawKey, rawItems] of Object.entries(rejectedItems)) {
      if (!listDimKeys.has(rawKey)) continue
      const cleaned = normalizeList(rawItems)
      if (cleaned.length > 0) nextRejected[rawKey] = cleaned
    }
  }

  return {
    lockedKeys: nextLocked,
    rejectedItems: nextRejected,
  }
}

/**
 * 解析逗号或换行分隔的过滤标签/插件名称列表。
 */
export function parseFilterListInput(rawText) {
  if (typeof rawText !== 'string') return []
  const out = []
  const seen = new Set()
  for (const part of rawText.split(/[,\n\r，]+/)) {
    const trimmed = part.replace(/\0/g, '').trim()
    if (!trimmed || seen.has(trimmed)) continue
    seen.add(trimmed)
    out.push(trimmed)
  }
  return out
}

export function formatFilterListInput(items) {
  if (!Array.isArray(items) || items.length === 0) return ''
  return items.filter((item) => typeof item === 'string' && item.trim()).join(', ')
}

export function formatProfileTimestamp(value, fallback = '暂无') {
  if (!value) return fallback
  const dt = new Date(value)
  if (Number.isNaN(dt.getTime())) return String(value)
  return dt.toLocaleString('zh-CN')
}
