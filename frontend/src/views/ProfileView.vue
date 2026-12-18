<script setup>
import { computed, onMounted, reactive, ref } from 'vue'
import { useRouter } from 'vue-router'
import AppIcon from '../components/AppIcon.vue'
import { sourceTypeLabel } from '../data/sourceType.js'
import {
  EXTRACTION_STATUS_LABELS,
  PROFILE_SOURCE_OPTIONS,
  addUniqueListItem,
  buildEditableProfileData,
  computeProfileDiff,
  formatFilterListInput,
  formatProfileTimestamp,
  parseFilterListInput,
  pruneProfileGuards,
  removeListItem,
  validateCustomDimension,
} from '../data/profileMemory.js'

const router = useRouter()

const loading = ref(true)
const loadError = ref('')
const activeTab = ref('memory') // 'memory' | 'extract' | 'config'

// 提取规则配置（服务端已生效基线 + 表单草稿）
const savedConfig = ref(null)
const configForm = ref({
  enabled: true,
  source_types: ['conversation'],
  folder_ids: [],
  dimensions: [],
  extra_instructions: '',
  max_input_tokens: 16000,
  collapse_long_blocks: true,
})
const providerFiltersText = ref('')
const tagFiltersText = ref('')
const newDimension = reactive({
  key: '',
  label: '',
  value_type: 'list',
  description: '',
})
const customDimError = ref('')
const configBusy = ref(false)
const configError = ref('')
const configNotice = ref('')

// 正式画像主档状态
const serverMemoryData = ref({})
const serverLockedKeys = ref([])
const serverRejectedItems = ref({})
const memoryDraftData = ref({})
const memoryLockedKeys = ref([])
const memoryRejectedItems = ref({})
const memoryRevision = ref(1)
const lastExtractedAt = ref(null)
const memoryUpdatedAt = ref(null)
const pendingSourceCount = ref(0)
const memoryListInputs = reactive({})
const rejectOnRemove = reactive({})
const memoryBusy = ref(false)
const memoryError = ref('')
const memoryNotice = ref('')
const memoryConflict = ref(false)

// 增量提取与审校状态
const pendingReviewRun = ref(null)
const reviewDraftData = ref({})
const reviewListInputs = reactive({})
const reviewRejectOnRemove = reactive({})
const reviewRejectedItems = ref({})
const extractionRuns = ref([])
const forceReextract = ref(false)
const extractBusy = ref(false)
const extractError = ref('')
const extractNotice = ref('')
const reviewBusy = ref(false)
const reviewError = ref('')
const reviewNotice = ref('')
const reviewConflict = ref(false)

const enabledDimensions = computed(() =>
  (savedConfig.value?.dimensions || []).filter((dim) => dim && dim.enabled !== false),
)

const totalRejectedCount = computed(() =>
  Object.values(memoryRejectedItems.value || {}).reduce(
    (sum, items) => sum + (Array.isArray(items) ? items.length : 0),
    0,
  ),
)

const rejectedEntries = computed(() =>
  (savedConfig.value?.dimensions || [])
    .filter((dim) => dim.value_type === 'list' && (memoryRejectedItems.value?.[dim.key]?.length || 0) > 0)
    .map((dim) => ({
      key: dim.key,
      label: dim.label,
      items: memoryRejectedItems.value[dim.key],
    })),
)

const reviewDiffRows = computed(() =>
  pendingReviewRun.value
    ? computeProfileDiff(enabledDimensions.value, serverMemoryData.value, reviewDraftData.value)
    : [],
)

function cloneRejectedMap(rawMap) {
  const out = {}
  if (!rawMap || typeof rawMap !== 'object') return out
  for (const [key, list] of Object.entries(rawMap)) {
    if (Array.isArray(list) && list.length > 0) out[key] = [...list]
  }
  return out
}

function mergeRejectedMaps(baseMap, additionsMap) {
  const merged = cloneRejectedMap(baseMap)
  if (!additionsMap || typeof additionsMap !== 'object') return merged
  for (const [key, items] of Object.entries(additionsMap)) {
    let next = merged[key] ? [...merged[key]] : []
    for (const item of Array.isArray(items) ? items : []) {
      next = addUniqueListItem(next, item)
    }
    if (next.length > 0) merged[key] = next
  }
  return merged
}

async function requestJson(url, options = {}) {
  const response = await fetch(url, options)
  if (response.status === 401) {
    await router.replace('/login')
    return { unauthorized: true, ok: false, status: 401, data: {} }
  }
  const data = await response.json().catch(() => ({}))
  return { unauthorized: false, ok: response.ok, status: response.status, data }
}

function applyConfigPayload(cfg) {
  if (!cfg || typeof cfg !== 'object') return
  const normalizedDims = (Array.isArray(cfg.dimensions) ? cfg.dimensions : []).map((d) => ({
    key: d.key,
    label: d.label,
    value_type: d.value_type === 'list' ? 'list' : 'text',
    enabled: Boolean(d.enabled),
    builtin: Boolean(d.builtin),
    description: d.description || '',
  }))
  const cloned = {
    ...cfg,
    enabled: Boolean(cfg.enabled),
    source_types: Array.isArray(cfg.source_types) && cfg.source_types.length
      ? [...cfg.source_types]
      : ['conversation'],
    provider_filters: Array.isArray(cfg.provider_filters) ? [...cfg.provider_filters] : [],
    folder_ids: Array.isArray(cfg.folder_ids) ? [...cfg.folder_ids] : [],
    tag_filters: Array.isArray(cfg.tag_filters) ? [...cfg.tag_filters] : [],
    dimensions: normalizedDims,
    extra_instructions: typeof cfg.extra_instructions === 'string' ? cfg.extra_instructions : '',
    max_input_tokens: Number(cfg.max_input_tokens || 16000),
    collapse_long_blocks: Boolean(cfg.collapse_long_blocks),
  }
  savedConfig.value = cloned
  configForm.value = {
    enabled: cloned.enabled,
    source_types: [...cloned.source_types],
    folder_ids: [...cloned.folder_ids],
    dimensions: cloned.dimensions.map((d) => ({ ...d })),
    extra_instructions: cloned.extra_instructions,
    max_input_tokens: cloned.max_input_tokens,
    collapse_long_blocks: cloned.collapse_long_blocks,
  }
  providerFiltersText.value = formatFilterListInput(cloned.provider_filters)
  tagFiltersText.value = formatFilterListInput(cloned.tag_filters)
}

function applyMemoryPayload(mem) {
  if (!mem || typeof mem !== 'object') return
  const dims = savedConfig.value?.dimensions || []
  const pruned = pruneProfileGuards(dims, mem.locked_keys, mem.rejected_items)
  serverMemoryData.value = buildEditableProfileData(dims, mem.profile_data)
  serverLockedKeys.value = [...pruned.lockedKeys]
  serverRejectedItems.value = cloneRejectedMap(pruned.rejectedItems)
  memoryDraftData.value = buildEditableProfileData(dims, mem.profile_data)
  memoryLockedKeys.value = [...pruned.lockedKeys]
  memoryRejectedItems.value = cloneRejectedMap(pruned.rejectedItems)
  memoryRevision.value = Number(mem.revision || 1)
  lastExtractedAt.value = mem.last_extracted_at || null
  memoryUpdatedAt.value = mem.updated_at || null
  pendingSourceCount.value = Number(mem.pending_source_count || 0)
  pendingReviewRun.value = mem.pending_review_run || null
  reviewDraftData.value = mem.pending_review_run
    ? buildEditableProfileData(dims, mem.pending_review_run.proposed_profile)
    : {}
  reviewRejectedItems.value = {}
}

function syncDraftsAfterConfigSave(dims) {
  const prunedServer = pruneProfileGuards(dims, serverLockedKeys.value, serverRejectedItems.value)
  serverLockedKeys.value = prunedServer.lockedKeys
  serverRejectedItems.value = prunedServer.rejectedItems
  const pruned = pruneProfileGuards(dims, memoryLockedKeys.value, memoryRejectedItems.value)
  memoryLockedKeys.value = pruned.lockedKeys
  memoryRejectedItems.value = pruned.rejectedItems
  const prunedReview = pruneProfileGuards(dims, serverLockedKeys.value, reviewRejectedItems.value)
  reviewRejectedItems.value = prunedReview.rejectedItems
  serverMemoryData.value = buildEditableProfileData(dims, serverMemoryData.value)
  memoryDraftData.value = buildEditableProfileData(dims, memoryDraftData.value)
  if (pendingReviewRun.value) {
    reviewDraftData.value = buildEditableProfileData(dims, reviewDraftData.value)
  }
}

function upsertExtractionRun(run) {
  if (!run || !run.id) return
  const remaining = extractionRuns.value.filter((item) => item.id !== run.id)
  extractionRuns.value = [run, ...remaining].slice(0, 20)
}

async function loadAll() {
  loading.value = true
  loadError.value = ''
  try {
    const [cfgRes, memRes, runsRes] = await Promise.all([
      requestJson('/api/profile/config'),
      requestJson('/api/profile/memory'),
      requestJson('/api/profile/extractions?limit=10&offset=0'),
    ])
    if (cfgRes.unauthorized || memRes.unauthorized || runsRes.unauthorized) return
    if (!cfgRes.ok) throw new Error(cfgRes.data?.error || '无法加载画像提取规则配置')
    if (!memRes.ok) throw new Error(memRes.data?.error || '无法加载正式用户画像')
    if (!runsRes.ok) throw new Error(runsRes.data?.error || '无法加载画像提取历史')

    applyConfigPayload(cfgRes.data)
    applyMemoryPayload(memRes.data)
    extractionRuns.value = Array.isArray(runsRes.data?.runs) ? runsRes.data.runs : []
  } catch (reason) {
    loadError.value = reason?.message || '加载用户画像失败，请稍后重试'
  } finally {
    loading.value = false
  }
}

async function loadExtractions() {
  const runsRes = await requestJson('/api/profile/extractions?limit=10&offset=0')
  if (runsRes.unauthorized) return false
  if (!runsRes.ok) throw new Error(runsRes.data?.error || '加载画像提取历史失败')
  extractionRuns.value = Array.isArray(runsRes.data?.runs) ? runsRes.data.runs : []
  return true
}

async function refreshMemoryOnly(target = 'memory') {
  if (memoryBusy.value || reviewBusy.value) return
  const isExtractTarget = target === 'extract'
  memoryBusy.value = true
  if (isExtractTarget) {
    reviewError.value = ''
    reviewNotice.value = ''
  } else {
    memoryError.value = ''
    memoryNotice.value = ''
    reviewError.value = ''
  }
  try {
    const res = await requestJson('/api/profile/memory')
    if (res.unauthorized) return
    if (!res.ok) throw new Error(res.data?.error || '刷新正式画像失败')
    applyMemoryPayload(res.data)
    memoryConflict.value = false
    reviewConflict.value = false
    if (isExtractTarget) {
      reviewNotice.value = '已刷新到服务端最新正式画像，请重新确认后应用'
    } else {
      memoryNotice.value = '已刷新到服务端最新正式画像'
    }
  } catch (reason) {
    const message = reason?.message || '刷新正式画像失败，请稍后重试'
    if (isExtractTarget) {
      reviewError.value = message
    } else {
      memoryError.value = message
    }
  } finally {
    memoryBusy.value = false
  }
}

async function refreshExtractionData() {
  if (extractBusy.value || reviewBusy.value) return
  extractError.value = ''
  try {
    const [memRes, runsRes] = await Promise.all([
      requestJson('/api/profile/memory'),
      requestJson('/api/profile/extractions?limit=10&offset=0'),
    ])
    if (memRes.unauthorized || runsRes.unauthorized) return
    if (!memRes.ok) throw new Error(memRes.data?.error || '刷新待提取状态失败')
    if (!runsRes.ok) throw new Error(runsRes.data?.error || '刷新提取历史失败')
    applyMemoryPayload(memRes.data)
    extractionRuns.value = Array.isArray(runsRes.data?.runs) ? runsRes.data.runs : []
    reviewConflict.value = false
  } catch (reason) {
    extractError.value = reason?.message || '刷新提取状态失败'
  }
}

function isDimensionLocked(key) {
  return memoryLockedKeys.value.includes(key)
}

function isReviewDimensionLocked(key) {
  return serverLockedKeys.value.includes(key)
}

function toggleDimensionLock(key) {
  memoryError.value = ''
  memoryNotice.value = ''
  if (isDimensionLocked(key)) {
    memoryLockedKeys.value = memoryLockedKeys.value.filter((item) => item !== key)
  } else {
    memoryLockedKeys.value = [...memoryLockedKeys.value, key]
  }
}

function addMemoryListItem(key) {
  const raw = memoryListInputs[key] || ''
  const next = addUniqueListItem(memoryDraftData.value[key], raw)
  memoryDraftData.value = { ...memoryDraftData.value, [key]: next }
  memoryListInputs[key] = ''
}

function removeMemoryListItem(key, target) {
  const next = removeListItem(memoryDraftData.value[key], target)
  memoryDraftData.value = { ...memoryDraftData.value, [key]: next }
  if (rejectOnRemove[key]) {
    const prevRejected = memoryRejectedItems.value[key] || []
    memoryRejectedItems.value = {
      ...cloneRejectedMap(memoryRejectedItems.value),
      [key]: addUniqueListItem(prevRejected, target),
    }
  }
}

function removeFromBlacklist(key, target) {
  const next = removeListItem(memoryRejectedItems.value[key], target)
  const copy = cloneRejectedMap(memoryRejectedItems.value)
  if (next.length > 0) copy[key] = next
  else delete copy[key]
  memoryRejectedItems.value = copy
}

async function saveMemory() {
  if (memoryBusy.value) return
  memoryBusy.value = true
  memoryError.value = ''
  memoryNotice.value = ''
  memoryConflict.value = false

  const dims = savedConfig.value?.dimensions || []
  const cleanedData = buildEditableProfileData(dims, memoryDraftData.value)
  const pruned = pruneProfileGuards(dims, memoryLockedKeys.value, memoryRejectedItems.value)

  try {
    const res = await requestJson('/api/profile/memory', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        expected_revision: memoryRevision.value,
        profile_data: cleanedData,
        locked_keys: pruned.lockedKeys,
        rejected_items: pruned.rejectedItems,
      }),
    })
    if (res.unauthorized) return
    if (res.status === 409 && res.data?.code === 'revision_conflict') {
      memoryConflict.value = true
      memoryError.value = res.data?.error || '正式画像版本已更新，请刷新最新画像后重试（当前编辑内容已保留）'
      return
    }
    if (!res.ok) throw new Error(res.data?.error || '保存正式画像失败')

    applyMemoryPayload(res.data)
    memoryNotice.value = '正式画像已保存'
  } catch (reason) {
    memoryError.value = reason?.message || '保存正式画像失败，请稍后重试'
  } finally {
    memoryBusy.value = false
  }
}

async function runExtraction() {
  if (!savedConfig.value?.enabled || pendingReviewRun.value || extractBusy.value || reviewBusy.value) return
  extractBusy.value = true
  extractError.value = ''
  extractNotice.value = ''
  reviewError.value = ''
  reviewNotice.value = ''
  reviewConflict.value = false

  try {
    const res = await requestJson('/api/profile/extractions', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        limit: 20,
        force_reextract: Boolean(forceReextract.value),
      }),
    })
    if (res.unauthorized) return
    if (res.status === 409 && res.data?.code === 'extraction_in_progress') {
      extractError.value = res.data?.error || '当前已有正在进行的画像提取任务，请稍后重试'
      return
    }
    if (!res.ok) {
      await loadExtractions().catch(() => {})
      throw new Error(res.data?.error || '触发画像提取失败')
    }

    if (res.data?.status === 'noop') {
      pendingSourceCount.value = 0
      extractNotice.value = '当前没有符合条件的新资料需要提取。'
      return
    }

    if (res.data?.run) {
      const dims = savedConfig.value?.dimensions || []
      pendingReviewRun.value = res.data.run
      reviewDraftData.value = buildEditableProfileData(dims, res.data.run.proposed_profile)
      reviewRejectedItems.value = {}
      upsertExtractionRun(res.data.run)
    }
    if (typeof res.data?.remaining_count === 'number') {
      pendingSourceCount.value = res.data.remaining_count
    }
    const scanned = Number(res.data?.scanned_count || 0)
    const remaining = Number(res.data?.remaining_count || 0)
    extractNotice.value = remaining > 0
      ? `已扫描 ${scanned} 份资料并生成待审校草稿，另有 ${remaining} 份待后续提取。`
      : `已扫描 ${scanned} 份资料并生成待审校草稿，请在下方对比并应用。`
  } catch (reason) {
    extractError.value = reason?.message || '执行增量提取失败，请稍后重试'
  } finally {
    extractBusy.value = false
  }
}

function addReviewListItem(key) {
  const raw = reviewListInputs[key] || ''
  const next = addUniqueListItem(reviewDraftData.value[key], raw)
  reviewDraftData.value = { ...reviewDraftData.value, [key]: next }
  reviewListInputs[key] = ''
}

function removeReviewListItem(key, target) {
  const next = removeListItem(reviewDraftData.value[key], target)
  reviewDraftData.value = { ...reviewDraftData.value, [key]: next }
  if (reviewRejectOnRemove[key]) {
    const prevRejected = reviewRejectedItems.value[key] || []
    reviewRejectedItems.value = {
      ...cloneRejectedMap(reviewRejectedItems.value),
      [key]: addUniqueListItem(prevRejected, target),
    }
  }
}

async function applyPendingExtraction() {
  if (!pendingReviewRun.value || reviewBusy.value || extractBusy.value) return
  reviewBusy.value = true
  reviewError.value = ''
  reviewNotice.value = ''
  reviewConflict.value = false

  const runId = pendingReviewRun.value.id
  const dims = savedConfig.value?.dimensions || []
  const cleanedDraft = buildEditableProfileData(dims, reviewDraftData.value)
  const mergedRejected = mergeRejectedMaps(serverRejectedItems.value, reviewRejectedItems.value)
  const pruned = pruneProfileGuards(dims, serverLockedKeys.value, mergedRejected)

  try {
    const res = await requestJson(`/api/profile/extractions/${encodeURIComponent(runId)}/apply`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        expected_revision: memoryRevision.value,
        profile_data: cleanedDraft,
        rejected_items: pruned.rejectedItems,
      }),
    })
    if (res.unauthorized) return
    if (res.status === 409 && res.data?.code === 'revision_conflict') {
      reviewConflict.value = true
      reviewError.value = res.data?.error || '正式画像版本已更新，请刷新最新画像后再应用'
      return
    }
    if (!res.ok) throw new Error(res.data?.error || '应用画像草稿失败')

    if (res.data?.run) upsertExtractionRun(res.data.run)
    if (res.data?.profile) {
      applyMemoryPayload(res.data.profile)
    } else {
      pendingReviewRun.value = null
      reviewDraftData.value = {}
      reviewRejectedItems.value = {}
    }
    reviewNotice.value = '已应用审校后的画像更新至正式画像'
  } catch (reason) {
    reviewError.value = reason?.message || '应用画像草稿失败，请稍后重试'
  } finally {
    reviewBusy.value = false
  }
}

async function discardPendingExtraction() {
  if (!pendingReviewRun.value || reviewBusy.value || extractBusy.value) return
  reviewBusy.value = true
  reviewError.value = ''
  reviewNotice.value = ''
  reviewConflict.value = false

  const runId = pendingReviewRun.value.id
  try {
    const res = await requestJson(`/api/profile/extractions/${encodeURIComponent(runId)}/discard`, {
      method: 'POST',
    })
    if (res.unauthorized) return
    if (!res.ok) throw new Error(res.data?.error || '放弃草稿失败')

    if (res.data?.run) upsertExtractionRun(res.data.run)
    pendingReviewRun.value = null
    reviewDraftData.value = {}
    reviewRejectedItems.value = {}
    reviewNotice.value = '已放弃本次待审校草稿，正式画像保持不变'
  } catch (reason) {
    reviewError.value = reason?.message || '放弃草稿失败，请稍后重试'
  } finally {
    reviewBusy.value = false
  }
}

function toggleConfigEnabled() {
  configForm.value.enabled = !configForm.value.enabled
}

function toggleSourceType(value, event) {
  const checked = Boolean(event?.target?.checked)
  configError.value = ''
  const current = configForm.value.source_types
  if (checked) {
    if (!current.includes(value)) {
      configForm.value.source_types = [...current, value]
    }
    return
  }
  if (current.length <= 1 && current.includes(value)) {
    // 至少保留一种资料来源类型
    if (event?.target) event.target.checked = true
    configError.value = '至少需要保留一种资料来源类型'
    return
  }
  configForm.value.source_types = current.filter((item) => item !== value)
}

function toggleConfigDimensionEnabled(dim, event) {
  const checked = Boolean(event?.target?.checked)
  configError.value = ''
  if (!checked) {
    const enabledCount = configForm.value.dimensions.filter((d) => d.enabled).length
    if (enabledCount <= 1 && dim.enabled) {
      if (event?.target) event.target.checked = true
      configError.value = '至少需要启用一个提取维度'
      return
    }
  }
  dim.enabled = checked
}

function addCustomDimension() {
  customDimError.value = ''
  const existingKeys = configForm.value.dimensions.map((d) => d.key)
  const err = validateCustomDimension(newDimension, existingKeys)
  if (err) {
    customDimError.value = err
    return
  }
  configForm.value.dimensions.push({
    key: newDimension.key.trim(),
    label: newDimension.label.trim(),
    value_type: newDimension.value_type,
    enabled: true,
    builtin: false,
    description: newDimension.description.trim(),
  })
  newDimension.key = ''
  newDimension.label = ''
  newDimension.value_type = 'list'
  newDimension.description = ''
}

function deleteCustomDimension(key) {
  configForm.value.dimensions = configForm.value.dimensions.filter((d) => d.key !== key || d.builtin)
}

async function saveConfig() {
  if (configBusy.value) return
  configError.value = ''
  configNotice.value = ''

  if (!configForm.value.source_types.length) {
    configError.value = '至少需要保留一种资料来源类型'
    return
  }
  if (!configForm.value.dimensions.some((d) => d.enabled)) {
    configError.value = '至少需要启用一个提取维度'
    return
  }
  for (const dim of configForm.value.dimensions) {
    const label = (dim.label || '').trim()
    const desc = (dim.description || '').trim()
    if (!label || label.length > 50) {
      configError.value = `维度「${dim.key}」的名称长度必须在 1 到 50 之间`
      return
    }
    if (!desc || desc.length > 500) {
      configError.value = `维度「${dim.label || dim.key}」的提取说明长度必须在 1 到 500 之间`
      return
    }
  }

  const maxTokens = Number(configForm.value.max_input_tokens)
  if (!Number.isInteger(maxTokens) || maxTokens < 4000 || maxTokens > 128000) {
    configError.value = '单次打包 Token 预算必须是 4000 到 128000 之间的整数'
    return
  }
  if ((configForm.value.extra_instructions || '').length > 2000) {
    configError.value = '附加提取规则不能超过 2000 个字符'
    return
  }

  configBusy.value = true
  try {
    const payload = {
      enabled: Boolean(configForm.value.enabled),
      source_types: [...configForm.value.source_types],
      provider_filters: parseFilterListInput(providerFiltersText.value),
      folder_ids: [...(configForm.value.folder_ids || [])],
      tag_filters: parseFilterListInput(tagFiltersText.value),
      dimensions: configForm.value.dimensions.map((d) => ({
        key: d.key,
        label: d.label.trim(),
        value_type: d.value_type,
        enabled: Boolean(d.enabled),
        builtin: Boolean(d.builtin),
        description: d.description.trim(),
      })),
      extra_instructions: configForm.value.extra_instructions.trim(),
      max_input_tokens: maxTokens,
      collapse_long_blocks: Boolean(configForm.value.collapse_long_blocks),
    }
    const res = await requestJson('/api/profile/config', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    })
    if (res.unauthorized) return
    if (!res.ok) throw new Error(res.data?.error || '保存提取规则失败')

    applyConfigPayload(res.data)
    syncDraftsAfterConfigSave(savedConfig.value.dimensions)
    // 保存配置不应覆盖未保存的正式画像编辑。
    const memory = await requestJson('/api/profile/memory').catch(() => null)
    if (memory?.ok) {
      pendingSourceCount.value = Number(memory.data.pending_source_count || 0)
      if (!memory.data.pending_review_run) {
        pendingReviewRun.value = null
        reviewDraftData.value = {}
        reviewRejectedItems.value = {}
      }
    }
    await loadExtractions().catch(() => {})
    configNotice.value = memory?.ok ? '提取规则配置已保存' : '规则已保存，草稿状态刷新失败，请手动刷新'
  } catch (reason) {
    configError.value = reason?.message || '保存提取规则失败，请稍后重试'
  } finally {
    configBusy.value = false
  }
}

function runStatusLabel(status) {
  return EXTRACTION_STATUS_LABELS[status] || status || '未知'
}

function runStatusClass(status) {
  if (status === 'applied') return 'success'
  if (status === 'pending_review') return 'warning'
  if (status === 'failed') return 'danger'
  return ''
}

onMounted(loadAll)
</script>

<template>
  <main class="profile-page">
    <header class="page-heading">
      <div>
        <h1>用户画像</h1>
        <p class="page-description">
          从个人知识库与对话记录中沉淀长期上下文画像；支持人工锁定维度、黑名单过滤、增量提取审校与 MCP 只读共享。
        </p>
      </div>
    </header>

    <div v-if="loadError" class="data-section empty">
      <p class="error" role="alert">{{ loadError }}</p>
      <button type="button" @click="loadAll">重新加载</button>
    </div>
    <p v-else-if="loading" class="page-description">正在加载用户画像数据…</p>

    <template v-else>
      <nav class="profile-tabs" role="tablist" aria-label="用户画像功能区">
        <button
          id="tab-memory"
          type="button"
          role="tab"
          :aria-selected="String(activeTab === 'memory')"
          :class="{ 'is-active': activeTab === 'memory' }"
          @click="activeTab = 'memory'"
        >
          正式画像
        </button>
        <button
          id="tab-extract"
          type="button"
          role="tab"
          :aria-selected="String(activeTab === 'extract')"
          :class="{ 'is-active': activeTab === 'extract' }"
          @click="activeTab = 'extract'"
        >
          <span>增量提取与审校</span>
          <span v-if="pendingReviewRun" class="badge warning">待审校</span>
          <span v-else-if="pendingSourceCount > 0" class="count">{{ pendingSourceCount }}</span>
        </button>
        <button
          id="tab-config"
          type="button"
          role="tab"
          :aria-selected="String(activeTab === 'config')"
          :class="{ 'is-active': activeTab === 'config' }"
          @click="activeTab = 'config'"
        >
          提取规则配置
        </button>
      </nav>

      <!-- 分区 1：正式画像 -->
      <section v-if="activeTab === 'memory'" class="data-section" role="tabpanel" aria-labelledby="tab-memory">
        <div class="section-toolbar">
          <div>
            <h2>正式画像主档</h2>
            <small class="meta-line">
              版本 v{{ memoryRevision }} · 最近提取：{{ formatProfileTimestamp(lastExtractedAt, '尚未提取') }} · 更新时间：{{ formatProfileTimestamp(memoryUpdatedAt) }}
            </small>
          </div>
          <div class="actions">
            <button type="button" :disabled="memoryBusy || reviewBusy" @click="refreshMemoryOnly('memory')">
              <AppIcon name="refresh" :size="15" />
              <span>刷新</span>
            </button>
            <button id="save-memory-btn" type="button" class="primary" :disabled="memoryBusy" @click="saveMemory">
              {{ memoryBusy ? '保存中…' : '保存正式画像' }}
            </button>
          </div>
        </div>

        <div class="section-body">
          <div v-if="pendingReviewRun" class="warning-banner">
            <span>当前有一份待审校草稿。保存正式画像或更改提取规则后，该草稿将失效。</span>
            <button type="button" @click="activeTab = 'extract'">前往审校</button>
          </div>

          <div v-if="memoryError" class="conflict-banner" role="alert">
            <span>{{ memoryError }}</span>
            <button
              v-if="memoryConflict"
              id="refresh-memory-btn"
              type="button"
              :disabled="memoryBusy || reviewBusy"
              @click="refreshMemoryOnly('memory')"
            >
              刷新最新画像
            </button>
          </div>
          <p v-else-if="memoryNotice" class="success-note" role="status">{{ memoryNotice }}</p>

          <div class="dim-grid">
            <section
              v-for="dim in enabledDimensions"
              :key="dim.key"
              class="dim-card"
              :data-dimension-key="dim.key"
            >
              <div class="dim-card-head">
                <div class="dim-card-title">
                  <h3>{{ dim.label }}</h3>
                  <span class="tag">{{ dim.key }}</span>
                  <span class="tag">{{ dim.value_type === 'list' ? '列表' : '文本' }}</span>
                </div>
                <button
                  type="button"
                  class="lock-toggle"
                  :class="{ 'is-locked': isDimensionLocked(dim.key) }"
                  :aria-pressed="String(isDimensionLocked(dim.key))"
                  @click="toggleDimensionLock(dim.key)"
                >
                  {{ isDimensionLocked(dim.key) ? '已锁定 · 点击解锁' : '锁定' }}
                </button>
              </div>
              <small class="dim-desc">{{ dim.description }}</small>
              <small v-if="isDimensionLocked(dim.key)" class="lock-hint">
                已锁定：后续自动增量提取将保留此维度当前内容，不会自动覆盖。
              </small>

              <template v-if="dim.value_type === 'text'">
                <textarea
                  :id="'memory-text-' + dim.key"
                  v-model="memoryDraftData[dim.key]"
                  rows="3"
                  :placeholder="`填写「${dim.label}」相关事实…`"
                  :disabled="memoryBusy"
                />
              </template>

              <template v-else>
                <ul v-if="(memoryDraftData[dim.key] || []).length > 0" class="chip-list">
                  <li v-for="item in memoryDraftData[dim.key]" :key="item" class="chip">
                    <span>{{ item }}</span>
                    <button
                      type="button"
                      class="chip-remove"
                      :aria-label="`移除 ${item}`"
                      :data-remove-item="item"
                      :disabled="memoryBusy"
                      @click="removeMemoryListItem(dim.key, item)"
                    >
                      ×
                    </button>
                  </li>
                </ul>
                <p v-else class="empty-inline">暂无条目</p>

                <div class="list-add-row">
                  <input
                    :id="'memory-add-' + dim.key"
                    v-model="memoryListInputs[dim.key]"
                    type="text"
                    placeholder="输入条目后回车或点击添加"
                    :disabled="memoryBusy"
                    @keydown.enter.prevent="addMemoryListItem(dim.key)"
                  />
                  <button
                    type="button"
                    data-action="add-memory-item"
                    :disabled="memoryBusy"
                    @click="addMemoryListItem(dim.key)"
                  >
                    添加
                  </button>
                </div>

                <label class="inline-check">
                  <input
                    :id="'memory-reject-on-remove-' + dim.key"
                    type="checkbox"
                    :checked="Boolean(rejectOnRemove[dim.key])"
                    @change="rejectOnRemove[dim.key] = Boolean($event?.target?.checked)"
                  />
                  <span>同时加入黑名单，后续不再推荐</span>
                </label>
              </template>
            </section>
          </div>

          <details class="rejected-details">
            <summary>已拒绝的黑名单条目（{{ totalRejectedCount }} 项）</summary>
            <div class="rejected-body">
              <p v-if="rejectedEntries.length === 0" class="page-description">
                当前没有已拒绝的条目。移除列表条目时勾选「同时加入黑名单，后续不再推荐」即可加入此处。
              </p>
              <div v-for="entry in rejectedEntries" :key="entry.key" class="rejected-group">
                <strong>{{ entry.label }}（{{ entry.key }}）</strong>
                <ul class="chip-list">
                  <li v-for="item in entry.items" :key="item" class="chip is-rejected">
                    <span>{{ item }}</span>
                    <button
                      type="button"
                      class="chip-remove"
                      :aria-label="`从黑名单移出 ${item}`"
                      @click="removeFromBlacklist(entry.key, item)"
                    >
                      移出黑名单
                    </button>
                  </li>
                </ul>
              </div>
            </div>
          </details>
        </div>
      </section>

      <!-- 分区 2：增量提取与审校 -->
      <section v-if="activeTab === 'extract'" class="extract-panel" role="tabpanel" aria-labelledby="tab-extract">
        <section class="data-section">
          <div class="section-toolbar">
            <div>
              <h2>增量画像提取</h2>
              <small class="meta-line">
                待提取资料：<strong>{{ pendingSourceCount }}</strong> 份
                <template v-if="!savedConfig?.enabled"> · 当前规则已停用，请先启用并保存提取规则</template>
              </small>
            </div>
            <div class="actions">
              <label class="inline-check">
                <input
                  id="extract-force-reextract"
                  type="checkbox"
                  :checked="forceReextract"
                  :disabled="extractBusy || reviewBusy"
                  @change="forceReextract = Boolean($event?.target?.checked)"
                />
                <span>强制按新规则重提</span>
              </label>
              <button type="button" :disabled="extractBusy || reviewBusy" @click="refreshExtractionData">
                <AppIcon name="refresh" :size="15" />
                <span>刷新</span>
              </button>
              <button
                id="run-extraction-btn"
                type="button"
                class="primary"
                :disabled="!savedConfig?.enabled || pendingReviewRun != null || extractBusy || reviewBusy"
                @click="runExtraction"
              >
                <AppIcon name="spark" :size="15" />
                <span>{{ extractBusy ? '正在提取…' : '立即增量提取' }}</span>
              </button>
            </div>
          </div>
          <div v-if="extractError || extractNotice" class="section-body compact">
            <p v-if="extractError" class="error" role="alert">{{ extractError }}</p>
            <p v-else-if="extractNotice" class="success-note" role="status">{{ extractNotice }}</p>
          </div>
        </section>

        <section v-if="pendingReviewRun" class="data-section" data-section-kind="pending-review">
          <div class="section-toolbar">
            <div>
              <h2>待审校画像草稿</h2>
              <small class="meta-line">
                生成时间：{{ formatProfileTimestamp(pendingReviewRun.finished_at || pendingReviewRun.created_at) }}
                <template v-if="pendingReviewRun.model_config?.model">
                  · 模型：{{ pendingReviewRun.model_config.model }}
                  <template v-if="pendingReviewRun.model_config.total_tokens">
                    （{{ pendingReviewRun.model_config.total_tokens }} tokens）
                  </template>
                </template>
              </small>
            </div>
            <div class="actions">
              <button
                id="discard-extraction-btn"
                type="button"
                class="danger"
                :disabled="reviewBusy || extractBusy"
                @click="discardPendingExtraction"
              >
                放弃草稿
              </button>
              <button
                id="apply-extraction-btn"
                type="button"
                class="primary"
                :disabled="reviewBusy || extractBusy"
                @click="applyPendingExtraction"
              >
                {{ reviewBusy ? '应用中…' : '应用更新' }}
              </button>
            </div>
          </div>

          <div class="section-body">
            <div v-if="reviewError" class="conflict-banner" role="alert">
              <span>{{ reviewError }}</span>
              <button
                v-if="reviewConflict"
                id="refresh-review-memory-btn"
                type="button"
                :disabled="memoryBusy || reviewBusy"
                @click="refreshMemoryOnly('extract')"
              >
                刷新最新画像
              </button>
            </div>
            <p v-else-if="reviewNotice" class="success-note" role="status">{{ reviewNotice }}</p>

            <div class="source-summaries">
              <h3>本次参与提取的来源资料（{{ (pendingReviewRun.source_summaries || []).length }} 份）</h3>
              <ul v-if="(pendingReviewRun.source_summaries || []).length > 0" class="source-list">
                <li v-for="src in pendingReviewRun.source_summaries" :key="src.version_id || src.document_id">
                  <RouterLink :to="`/documents/${encodeURIComponent(src.document_id)}`" class="text-link">
                    {{ src.title || src.document_id }}
                  </RouterLink>
                  <span class="tag">{{ sourceTypeLabel(src.source_type) }}</span>
                  <span v-if="src.provider" class="tag">{{ src.provider }}</span>
                  <small>v{{ src.version_no }}</small>
                </li>
              </ul>
            </div>

            <div class="diff-list">
              <article
                v-for="row in reviewDiffRows"
                :key="row.key"
                class="diff-card"
                :data-review-dimension-key="row.key"
              >
                <div class="diff-card-head">
                  <div class="dim-card-title">
                    <h3>{{ row.label }}</h3>
                    <span class="badge" :class="row.changed ? 'warning' : ''">
                      {{ row.changed ? '拟变更' : '无变化' }}
                    </span>
                    <span v-if="isReviewDimensionLocked(row.key)" class="tag">已锁定（应用时保留原值）</span>
                  </div>
                  <div v-if="row.value_type === 'list' && (row.addedItems.length || row.removedItems.length)" class="diff-stats">
                    <span v-if="row.addedItems.length" class="badge success">+{{ row.addedItems.length }} 新增</span>
                    <span v-if="row.removedItems.length" class="badge danger">-{{ row.removedItems.length }} 移除</span>
                  </div>
                </div>

                <div class="diff-grid">
                  <div class="diff-col">
                    <span class="diff-col-label">当前正式画像</span>
                    <p v-if="row.value_type === 'text'" class="diff-text">{{ row.currentValue || '（空）' }}</p>
                    <ul v-else-if="row.currentValue.length > 0" class="chip-list">
                      <li
                        v-for="item in row.currentValue"
                        :key="item"
                        class="chip"
                        :class="{ 'is-removed': row.removedItems.some((r) => r.toLowerCase() === item.toLowerCase()) }"
                      >
                        <span>{{ item }}</span>
                      </li>
                    </ul>
                    <p v-else class="empty-inline">（空）</p>
                  </div>

                  <div class="diff-col">
                    <span class="diff-col-label">建议更新（应用前可微调）</span>
                    <textarea
                      v-if="row.value_type === 'text'"
                      :id="'review-text-' + row.key"
                      v-model="reviewDraftData[row.key]"
                      rows="3"
                      :disabled="reviewBusy || isReviewDimensionLocked(row.key)"
                    />
                    <template v-else>
                      <ul v-if="(reviewDraftData[row.key] || []).length > 0" class="chip-list">
                        <li
                          v-for="item in reviewDraftData[row.key]"
                          :key="item"
                          class="chip"
                          :class="{ 'is-added': row.addedItems.some((a) => a.toLowerCase() === item.toLowerCase()) }"
                        >
                          <span>{{ item }}</span>
                          <button
                            v-if="!isReviewDimensionLocked(row.key)"
                            type="button"
                            class="chip-remove"
                            :aria-label="`从草稿移除 ${item}`"
                            :data-review-remove="item"
                            :disabled="reviewBusy"
                            @click="removeReviewListItem(row.key, item)"
                          >
                            ×
                          </button>
                        </li>
                      </ul>
                      <p v-else class="empty-inline">（空）</p>

                      <div v-if="!isReviewDimensionLocked(row.key)" class="list-add-row">
                        <input
                          :id="'review-add-' + row.key"
                          v-model="reviewListInputs[row.key]"
                          type="text"
                          placeholder="微调追加条目…"
                          :disabled="reviewBusy"
                          @keydown.enter.prevent="addReviewListItem(row.key)"
                        />
                        <button type="button" :disabled="reviewBusy" @click="addReviewListItem(row.key)">添加</button>
                      </div>
                      <label v-if="!isReviewDimensionLocked(row.key)" class="inline-check">
                        <input
                          :id="'review-reject-on-remove-' + row.key"
                          type="checkbox"
                          :checked="Boolean(reviewRejectOnRemove[row.key])"
                          @change="reviewRejectOnRemove[row.key] = Boolean($event?.target?.checked)"
                        />
                        <span>移除时同时加入黑名单</span>
                      </label>
                    </template>
                  </div>
                </div>
              </article>
            </div>
          </div>
        </section>

        <section v-if="reviewNotice && !pendingReviewRun" class="data-section">
          <div class="section-body compact">
            <p class="success-note" role="status">{{ reviewNotice }}</p>
          </div>
        </section>

        <section class="data-section">
          <div class="section-toolbar">
            <h2>最近提取历史</h2>
          </div>
          <div class="section-body">
            <p v-if="extractionRuns.length === 0" class="empty">暂无提取运行记录。</p>
            <ul v-else class="history-list">
              <li v-for="run in extractionRuns" :key="run.id" class="history-item">
                <div class="history-head">
                  <span class="badge" :class="runStatusClass(run.status)">{{ run.error_code === 'stale_draft' ? '已失效' : runStatusLabel(run.status) }}</span>
                  <span class="history-time">{{ formatProfileTimestamp(run.created_at) }}</span>
                  <small>扫描 {{ (run.source_version_ids || []).length }} 份资料</small>
                  <small v-if="run.model_config?.model">模型：{{ run.model_config.model }}</small>
                </div>
                <p v-if="run.error_summary" class="error history-error" role="alert">
                  {{ run.error_summary }}
                </p>
              </li>
            </ul>
          </div>
        </section>
      </section>

      <!-- 分区 3：提取规则配置 -->
      <section v-if="activeTab === 'config'" class="data-section" role="tabpanel" aria-labelledby="tab-config">
        <div class="section-toolbar">
          <div>
            <h2>提取规则配置</h2>
            <small class="meta-line">
              语义规则哈希：<code>{{ (savedConfig?.config_hash || '').slice(0, 12) || '—' }}</code>
            </small>
          </div>
          <button id="save-config-btn" type="button" class="primary" :disabled="configBusy" @click="saveConfig">
            {{ configBusy ? '保存中…' : '保存规则' }}
          </button>
        </div>

        <div class="section-body config-body">
          <p v-if="configError" class="error" role="alert">{{ configError }}</p>
          <p v-else-if="configNotice" class="success-note" role="status">{{ configNotice }}</p>

          <div class="config-switch-box">
            <div class="config-switch-copy">
              <strong id="config-enabled-label">启用用户画像提取</strong>
              <small id="config-enabled-desc">开启后，提取流程会按照下方资料范围与维度规范从个人资料中提炼用户画像。</small>
            </div>
            <button
              id="config-enabled-switch"
              type="button"
              role="switch"
              class="switch-control"
              :class="{ 'is-on': configForm.enabled }"
              :aria-checked="String(Boolean(configForm.enabled))"
              aria-labelledby="config-enabled-label"
              aria-describedby="config-enabled-desc"
              @click="toggleConfigEnabled"
            >
              <span class="switch-thumb" aria-hidden="true"></span>
              <span class="switch-text">{{ configForm.enabled ? '已启用' : '已停用' }}</span>
            </button>
          </div>

          <fieldset class="config-fieldset">
            <legend>参与提取的资料来源类型（至少保留 1 项）</legend>
            <div class="source-checks">
              <label v-for="opt in PROFILE_SOURCE_OPTIONS" :key="opt.value" class="inline-check">
                <input
                  :id="'config-source-' + opt.value"
                  type="checkbox"
                  :checked="configForm.source_types.includes(opt.value)"
                  @change="toggleSourceType(opt.value, $event)"
                />
                <span>{{ opt.label }}（{{ opt.value }}）</span>
              </label>
            </div>
          </fieldset>

          <div class="config-two-col">
            <div class="field-block">
              <label for="config-provider-filters">来源插件过滤（可选）</label>
              <input
                id="config-provider-filters"
                v-model="providerFiltersText"
                type="text"
                placeholder="例如：dsh, chatgpt（留空表示不限制）"
              />
              <small>支持英文/中文逗号或换行分隔，匹配文档 metadata.provider。</small>
            </div>
            <div class="field-block">
              <label for="config-tag-filters">标签过滤（可选）</label>
              <input
                id="config-tag-filters"
                v-model="tagFiltersText"
                type="text"
                placeholder="例如：work, architecture（留空表示不限制）"
              />
              <small>支持英文/中文逗号或换行分隔，仅提取同时包含所选标签的资料。</small>
            </div>
          </div>

          <p v-if="(configForm.folder_ids || []).length > 0" class="meta-line">
            当前已限定 {{ configForm.folder_ids.length }} 个文件夹范围（保存规则时将保留该设置）。
          </p>

          <div class="config-dimensions">
            <h3>画像提取维度（内置 5 维度不可删除，支持启停与说明微调）</h3>
            <div class="config-dim-list">
              <div
                v-for="dim in configForm.dimensions"
                :key="dim.key"
                class="config-dim-row"
                :data-config-dimension="dim.key"
              >
                <div class="config-dim-head">
                  <label class="inline-check">
                    <input
                      :id="'config-dim-enabled-' + dim.key"
                      type="checkbox"
                      :checked="Boolean(dim.enabled)"
                      @change="toggleConfigDimensionEnabled(dim, $event)"
                    />
                    <strong>{{ dim.label }}</strong>
                  </label>
                  <span class="tag">{{ dim.key }}</span>
                  <span class="tag">{{ dim.value_type }}</span>
                  <span v-if="dim.builtin" class="badge">内置</span>
                  <button
                    v-else
                    type="button"
                    class="danger"
                    :data-delete-dimension="dim.key"
                    @click="deleteCustomDimension(dim.key)"
                  >
                    删除维度
                  </button>
                </div>
                <textarea
                  :id="'config-dim-desc-' + dim.key"
                  v-model="dim.description"
                  rows="2"
                  maxlength="500"
                  placeholder="描述希望模型从此维度提取哪些明确事实…"
                />
              </div>
            </div>

            <div class="custom-dim-box">
              <h4>添加自定义维度</h4>
              <div class="custom-dim-grid">
                <div class="field-block">
                  <label for="custom-dim-key">维度标识（key）</label>
                  <input
                    id="custom-dim-key"
                    v-model="newDimension.key"
                    type="text"
                    placeholder="小写字母+数字/下划线，如 domain_focus"
                  />
                </div>
                <div class="field-block">
                  <label for="custom-dim-label">显示名称</label>
                  <input
                    id="custom-dim-label"
                    v-model="newDimension.label"
                    type="text"
                    maxlength="50"
                    placeholder="如：关注领域"
                  />
                </div>
                <div class="field-block">
                  <label for="custom-dim-type">值类型</label>
                  <select
                    id="custom-dim-type"
                    :value="newDimension.value_type"
                    @change="newDimension.value_type = $event?.target?.value === 'text' ? 'text' : 'list'"
                  >
                    <option value="list">标签列表 (list)</option>
                    <option value="text">文本段落 (text)</option>
                  </select>
                </div>
              </div>
              <div class="field-block">
                <label for="custom-dim-desc">提取说明</label>
                <input
                  id="custom-dim-desc"
                  v-model="newDimension.description"
                  type="text"
                  maxlength="500"
                  placeholder="告诉提取模型应关注哪些明确事实"
                />
              </div>
              <p v-if="customDimError" class="error" role="alert">{{ customDimError }}</p>
              <div class="actions">
                <button id="add-custom-dim-btn" type="button" @click="addCustomDimension">
                  <AppIcon name="plus" :size="15" />
                  <span>添加自定义维度</span>
                </button>
              </div>
            </div>
          </div>

          <div class="field-block">
            <label for="config-extra-instructions">
              附加提取指令（{{ (configForm.extra_instructions || '').length }} / 2000）
            </label>
            <textarea
              id="config-extra-instructions"
              v-model="configForm.extra_instructions"
              rows="3"
              maxlength="2000"
              placeholder="可选：补充额外提取范围或语言风格约束…"
            />
          </div>

          <div class="config-two-col">
            <div class="field-block">
              <label for="config-max-input-tokens">单次上下文打包预算（Tokens）</label>
              <input
                id="config-max-input-tokens"
                v-model.number="configForm.max_input_tokens"
                type="number"
                min="4000"
                max="128000"
                step="1000"
              />
              <small>范围 4000 – 128000；调整打包预算不会使已提取版本失效。</small>
            </div>
            <div class="field-block">
              <label class="inline-check">
                <input
                  id="config-collapse-long-blocks"
                  type="checkbox"
                  :checked="Boolean(configForm.collapse_long_blocks)"
                  @change="configForm.collapse_long_blocks = Boolean($event?.target?.checked)"
                />
                <span>折叠超长代码与日志块（仅内存态，不改原资料）</span>
              </label>
            </div>
          </div>
        </div>
      </section>
    </template>
  </main>
</template>

<style scoped>
.profile-tabs {
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
  margin-bottom: 24px;
  border-bottom: 1px solid var(--work-line);
}
.profile-tabs button {
  border: 0;
  border-bottom: 2px solid transparent;
  border-radius: 0;
  background: transparent;
  padding: 12px 18px;
  color: var(--work-muted);
  gap: 8px;
}
.profile-tabs button.is-active {
  color: var(--work-brand);
  border-bottom-color: var(--work-brand);
  font-weight: 600;
}
.section-body {
  padding: 20px;
  display: flex;
  flex-direction: column;
  gap: 20px;
}
.section-body.compact {
  padding: 14px 20px;
}
.meta-line {
  display: block;
  margin-top: 4px;
  font-size: 12px;
  color: var(--work-muted);
}
.warning-banner,
.conflict-banner {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 12px 14px;
  border-radius: 6px;
  font-size: 13px;
}
.warning-banner {
  background: #fff7e8;
  border: 1px solid #f0dcaf;
  color: #845913;
}
.conflict-banner {
  background: var(--work-danger-soft);
  border: 1px solid #f0cecb;
  color: var(--work-danger);
}
.profile-page p.success-note[role='status'],
.profile-page p.success-note {
  margin: 0;
  padding: 10px 14px;
  border: 1px solid #c5e3cf;
  border-left: 3px solid var(--work-success);
  border-radius: 6px;
  background: var(--work-success-soft);
  color: var(--work-success);
  font-size: 13px;
}
.dim-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(320px, 1fr));
  gap: 16px;
}
.dim-card,
.diff-card,
.config-dim-row,
.custom-dim-box {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 16px;
  border: 1px solid var(--work-line);
  border-radius: 8px;
  background: var(--work-subtle);
}
.dim-card-head,
.diff-card-head,
.config-dim-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}
.dim-card-title {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.dim-desc,
.lock-hint,
.empty-inline {
  font-size: 12px;
  color: var(--work-muted);
}
.lock-hint {
  color: var(--work-brand);
}
.lock-toggle {
  min-height: 30px;
  padding: 4px 10px;
  font-size: 12px;
}
.lock-toggle.is-locked {
  border-color: #b7dcc4;
  background: var(--work-brand-soft);
  color: var(--work-brand);
  font-weight: 600;
}
.chip-list {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  list-style: none;
  margin: 0;
  padding: 0;
}
.chip {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 4px 10px;
  border: 1px solid var(--work-line);
  border-radius: 999px;
  background: var(--work-surface);
  font-size: 13px;
}
.chip.is-added {
  border-color: #b7dcc4;
  background: var(--work-success-soft);
  color: var(--work-success);
}
.chip.is-removed,
.chip.is-rejected {
  border-color: #f0cecb;
  background: var(--work-danger-soft);
  color: var(--work-danger);
}
.chip-remove {
  min-height: 20px;
  padding: 0 4px;
  border: 0;
  background: transparent;
  color: inherit;
  font-size: 13px;
  line-height: 1;
}
.list-add-row {
  display: flex;
  align-items: center;
  gap: 8px;
}
.list-add-row input {
  flex: 1;
  min-width: 0;
}
.inline-check {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  margin: 0;
  font-size: 13px;
  font-weight: 400;
  cursor: pointer;
}
.inline-check input {
  width: 16px;
  height: 16px;
  min-height: 0;
  accent-color: var(--work-brand);
}
.rejected-details {
  border: 1px solid var(--work-line);
  border-radius: 8px;
  padding: 12px 16px;
  background: var(--work-surface);
}
.rejected-details summary {
  cursor: pointer;
  font-weight: 500;
  font-size: 13px;
}
.rejected-body {
  margin-top: 12px;
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.rejected-group {
  display: flex;
  flex-direction: column;
  gap: 6px;
  font-size: 13px;
}
.extract-panel {
  display: flex;
  flex-direction: column;
}
.source-summaries h3 {
  margin-bottom: 8px;
}
.source-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
  list-style: none;
  margin: 0;
  padding: 0;
}
.source-list li {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.diff-list {
  display: flex;
  flex-direction: column;
  gap: 14px;
}
.diff-stats {
  display: flex;
  gap: 6px;
}
.diff-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 16px;
}
.diff-col {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 12px;
  border-radius: 6px;
  border: 1px solid var(--work-line);
  background: var(--work-surface);
}
.diff-col-label {
  font-size: 12px;
  color: var(--work-muted);
  font-weight: 500;
}
.diff-text {
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  font-size: 13px;
}
.history-list {
  display: flex;
  flex-direction: column;
  gap: 12px;
  list-style: none;
  margin: 0;
  padding: 0;
}
.history-item {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 12px 14px;
  border: 1px solid var(--work-line);
  border-radius: 8px;
  background: var(--work-subtle);
}
.history-head {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
}
.history-time {
  font-size: 13px;
  font-weight: 500;
}
.config-switch-box {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  flex-wrap: wrap;
  padding: 14px 16px;
  border: 1px solid var(--work-line);
  border-radius: 8px;
  background: var(--work-subtle);
}
.config-switch-copy {
  display: flex;
  flex-direction: column;
  gap: 4px;
  flex: 1;
  min-width: 220px;
}
.config-fieldset {
  border: 1px solid var(--work-line);
  border-radius: 8px;
  padding: 14px 16px;
  margin: 0;
}
.config-fieldset legend {
  font-size: 13px;
  font-weight: 500;
  padding: 0 6px;
}
.source-checks {
  display: flex;
  flex-wrap: wrap;
  gap: 16px;
}
.config-two-col {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 16px;
}
.field-block {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.field-block label {
  margin-bottom: 0;
}
.config-dimensions {
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.config-dim-list {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.custom-dim-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 12px;
}
@media (max-width: 760px) {
  .diff-grid,
  .config-two-col,
  .custom-dim-grid {
    grid-template-columns: 1fr;
  }
}
</style>
