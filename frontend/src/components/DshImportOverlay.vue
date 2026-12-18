<script setup>
import { computed, ref } from 'vue'
import { useRouter } from 'vue-router'
import AppIcon from './AppIcon.vue'
import WorkOverlay from './WorkOverlay.vue'
import {
  formatByteSize,
  parseTagInput,
  renderDshMarkdown,
  validateDshFile,
} from '../data/dshImport.js'

const props = defineProps({
  folderId: { type: String, default: null },
  folderLabel: { type: String, default: '资料库根目录' },
})

const emit = defineEmits(['close', 'imported'])
const router = useRouter()

const parsing = ref(false)
const confirming = ref(false)
const parseError = ref('')
const confirmError = ref('')
const parsed = ref(null)

const title = ref('')
const tagsInput = ref('dsh')
const includeReasoning = ref(false)
const includeToolOutput = ref(false)
const autoProcess = ref(true)
const previewMode = ref('structured') // 'structured' | 'markdown'

const busy = computed(() => parsing.value || confirming.value)
const dirty = computed(() => Boolean(parsed.value))

const rendered = computed(() => {
  if (!parsed.value) {
    return { markdown: '', byteSize: 0, exceedsLimit: false }
  }
  return renderDshMarkdown(parsed.value, {
    title: title.value,
    includeReasoning: includeReasoning.value,
    includeToolOutput: includeToolOutput.value,
  })
})

const parsedTags = computed(() => parseTagInput(tagsInput.value))
const canConfirm = computed(() => (
  Boolean(parsed.value)
  && !busy.value
  && Boolean(title.value.trim())
  && !parsedTags.value.error
  && !rendered.value.exceedsLimit
))

function resetToSelect() {
  if (busy.value) return
  parsed.value = null
  parseError.value = ''
  confirmError.value = ''
  title.value = ''
  tagsInput.value = 'dsh'
  includeReasoning.value = false
  includeToolOutput.value = false
  previewMode.value = 'structured'
}

async function handleFileChange(event) {
  const file = event?.target?.files?.[0]
  if (event?.target) event.target.value = ''
  if (!file || busy.value) return

  parseError.value = ''
  confirmError.value = ''
  const validationError = validateDshFile(file)
  if (validationError) {
    parseError.value = validationError
    return
  }

  parsing.value = true
  try {
    const formData = new FormData()
    formData.append('file', file)
    const response = await fetch('/api/dsh/parse', {
      method: 'POST',
      body: formData,
    })
    if (response.status === 401) {
      await router.replace('/login')
      return
    }
    const payload = await response.json().catch(() => null)
    if (!response.ok) {
      throw new Error(payload?.error || '解析 DSH 会话文件失败，请稍后重试。')
    }
    parsed.value = payload
    title.value = payload.title || ''
    tagsInput.value = 'dsh'
    includeReasoning.value = false
    includeToolOutput.value = false
    previewMode.value = 'structured'
  } catch (error) {
    parseError.value = error?.message || '解析 DSH 会话文件失败，请稍后重试。'
  } finally {
    parsing.value = false
  }
}

async function confirmUpload() {
  if (!canConfirm.value || !parsed.value) return
  confirmError.value = ''
  confirming.value = true
  try {
    const response = await fetch('/api/dsh/confirm', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        source_key: parsed.value.source_key,
        title: title.value.trim(),
        content: rendered.value.markdown,
        folder_id: props.folderId ?? null,
        tags: parsedTags.value.tags,
        metadata: parsed.value.metadata || { provider: 'dsh' },
        source_modified_at: parsed.value.source_modified_at || null,
        auto_process: autoProcess.value,
      }),
    })
    if (response.status === 401) {
      await router.replace('/login')
      return
    }
    const payload = await response.json().catch(() => null)
    if (!response.ok) {
      throw new Error(payload?.error || '保存会话失败，请稍后重试。')
    }
    emit('imported', { ...payload, title: title.value.trim() })
  } catch (error) {
    confirmError.value = error?.message || '保存会话失败，请稍后重试。'
  } finally {
    confirming.value = false
  }
}
</script>

<template>
  <WorkOverlay
    kind="drawer"
    title="导入 DSH 会话"
    :description="parsed ? `目标目录：${folderLabel} · 来源类型：会话记录` : `选择本地 DSH .zstd 文件，后端解析清洗后可预览并确认入库。`"
    :busy="busy"
    :dirty="dirty"
    @close="emit('close')"
  >
    <div v-if="!parsed" class="dsh-import-step">
      <div class="upload-drop">
        <AppIcon name="upload" />
        <label for="dsh-zstd-file">选择 DSH 会话文件（.zstd / .zst）</label>
        <input
          id="dsh-zstd-file"
          type="file"
          accept=".zstd,.zst"
          :disabled="parsing"
          @change="handleFileChange"
        />
        <small>兼容 session.jsonl.zstd 与 session.v3.jsonl.zstd · 最大 20 MiB</small>
      </div>
      <p v-if="parsing" role="status" class="dsh-import-status">正在解压并清洗会话内容…</p>
      <p v-if="parseError" class="error" role="alert">{{ parseError }}</p>
    </div>

    <div v-else class="dsh-import-preview">
      <div class="dsh-import-summary">
        <div class="dsh-import-stats">
          <span v-if="parsed.metadata?.model" class="dsh-stat-pill">模型：{{ parsed.metadata.model }}</span>
          <span class="dsh-stat-pill">{{ parsed.stats?.turn_count ?? parsed.turns?.length ?? 0 }} 轮对话</span>
          <span class="dsh-stat-pill">{{ parsed.stats?.message_count ?? 0 }} 条消息</span>
          <span v-if="parsed.stats?.skipped_events" class="dsh-stat-pill is-warn">
            已跳过 {{ parsed.stats.skipped_events }} 条异常事件
          </span>
          <span class="dsh-stat-pill" :class="{ 'is-warn': rendered.exceedsLimit }">
            预计 {{ formatByteSize(rendered.byteSize) }}
          </span>
        </div>
        <button type="button" :disabled="busy" @click="resetToSelect">重新选择文件</button>
      </div>

      <div class="dsh-import-fields">
        <div class="field">
          <label for="dsh-title-input">文档标题</label>
          <input
            id="dsh-title-input"
            v-model="title"
            maxlength="200"
            required
            :disabled="confirming"
          />
        </div>
        <div class="field">
          <label for="dsh-tags-input">标签（逗号或换行分隔）</label>
          <input
            id="dsh-tags-input"
            v-model="tagsInput"
            placeholder="dsh, postgres"
            :disabled="confirming"
          />
          <p v-if="parsedTags.error" class="error" role="alert">{{ parsedTags.error }}</p>
        </div>
      </div>

      <div class="dsh-import-options">
        <label class="dsh-option-item" :class="{ 'is-disabled': !parsed.stats?.has_reasoning }">
          <input
            id="dsh-opt-reasoning"
            v-model="includeReasoning"
            type="checkbox"
            :disabled="confirming || !parsed.stats?.has_reasoning"
          />
          <span>包含思考过程（reasoning）{{ parsed.stats?.has_reasoning ? '' : '（此会话无）' }}</span>
        </label>
        <label class="dsh-option-item" :class="{ 'is-disabled': !parsed.stats?.has_tool_output }">
          <input
            id="dsh-opt-tools"
            v-model="includeToolOutput"
            type="checkbox"
            :disabled="confirming || !parsed.stats?.has_tool_output"
          />
          <span>包含完整工具输出{{ parsed.stats?.has_tool_output ? '' : '（此会话无）' }}</span>
        </label>
        <label class="dsh-option-item">
          <input
            id="dsh-opt-process"
            v-model="autoProcess"
            type="checkbox"
            :disabled="confirming"
          />
          <span>上传后立即处理入库（切块索引）</span>
        </label>
      </div>

      <p v-if="rendered.exceedsLimit" class="error" role="alert">
        当前渲染后的 Markdown 超过 10 MiB 上限，请取消勾选「包含思考过程」或「包含完整工具输出」。
      </p>
      <p v-if="confirmError" class="error" role="alert">{{ confirmError }}</p>

      <div class="dsh-preview-tabs" role="tablist" aria-label="预览模式">
        <button
          type="button"
          role="tab"
          :aria-selected="previewMode === 'structured'"
          :class="{ active: previewMode === 'structured' }"
          @click="previewMode = 'structured'"
        >结构化对话</button>
        <button
          type="button"
          role="tab"
          :aria-selected="previewMode === 'markdown'"
          :class="{ active: previewMode === 'markdown' }"
          @click="previewMode = 'markdown'"
        >Markdown 原文</button>
      </div>

      <div v-if="previewMode === 'structured'" class="dsh-turns-list">
        <section v-for="turnObj in parsed.turns" :key="turnObj.turn" class="dsh-turn-card">
          <header class="dsh-turn-header">Turn {{ turnObj.turn }}</header>
          <article
            v-for="(msg, idx) in turnObj.messages"
            :key="idx"
            class="dsh-msg"
            :class="`is-${msg.role}`"
          >
            <div class="dsh-msg-role">
              {{ msg.role === 'user' ? 'User' : msg.role === 'assistant' ? 'Assistant' : `Tool · ${msg.tool_name || 'tool'}` }}
              <span v-if="msg.role === 'tool'" class="dsh-tool-status" :class="{ 'is-error': msg.is_error }">
                {{ msg.is_error ? '失败' : '成功' }}
              </span>
            </div>

            <template v-if="msg.role === 'user'">
              <p class="dsh-msg-text">{{ msg.text }}</p>
            </template>

            <template v-else-if="msg.role === 'assistant'">
              <details v-if="includeReasoning && msg.reasoning" class="dsh-reasoning-box" open>
                <summary>思考过程</summary>
                <pre>{{ msg.reasoning }}</pre>
              </details>
              <p v-if="msg.text" class="dsh-msg-text">{{ msg.text }}</p>
              <ul v-if="msg.tool_calls?.length" class="dsh-tool-calls">
                <li v-for="(tc, tcIdx) in msg.tool_calls" :key="tc.id || tcIdx">
                  <code>{{ tc.summary || tc.name }}</code>
                </li>
              </ul>
            </template>

            <template v-else-if="msg.role === 'tool'">
              <pre v-if="includeToolOutput && msg.output" class="dsh-tool-output">{{ msg.output }}</pre>
              <p v-else class="dsh-tool-summary">{{ msg.summary }}</p>
            </template>
          </article>
        </section>
      </div>

      <pre v-else class="dsh-markdown-preview"><code>{{ rendered.markdown }}</code></pre>
    </div>

    <template #footer="{ close }">
      <button type="button" :disabled="busy" @click="close">取消</button>
      <button
        v-if="parsed"
        type="button"
        class="primary"
        :disabled="!canConfirm"
        @click="confirmUpload"
      >
        {{ confirming ? '正在保存并处理…' : '确认上传' }}
      </button>
    </template>
  </WorkOverlay>
</template>
