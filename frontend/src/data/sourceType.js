export const SOURCE_TYPE_OPTIONS = [
  { label: '全部来源', value: 'all' },
  { label: '上传资料', value: 'file' },
  { label: '会话记录', value: 'conversation' },
  { label: '网页摘录', value: 'web' },
]

const SOURCE_LABELS = {
  file: '上传资料',
  conversation: '会话记录',
  web: '网页摘录',
}

export function normalizeSourceTypeFilter(value) {
  return value === 'file' || value === 'conversation' || value === 'web' ? value : 'all'
}

export function sourceTypeLabel(sourceType) {
  return SOURCE_LABELS[sourceType] || '上传资料'
}

const META_FIELDS = [
  ['provider', '来源插件'],
  ['workspace', '工作区'],
  ['model', '模型'],
  ['turn_count', '对话轮次'],
]

export function formatSourceMetadata(metadata) {
  if (!metadata || typeof metadata !== 'object' || Array.isArray(metadata)) return []
  const items = []
  for (const [key, label] of META_FIELDS) {
    const val = metadata[key]
    if (typeof val === 'string' && val.trim()) items.push({ label, value: val.trim() })
    else if (typeof val === 'number' && Number.isFinite(val)) items.push({ label, value: String(val) })
  }
  return items
}
