<script setup>
import { computed, ref } from 'vue'
import WorkOverlay from './WorkOverlay.vue'

const props = defineProps({
  endpoint: { type: String, required: true },
  versionId: { type: String, required: true },
  original: { type: Object, required: true },
  title: { type: String, required: true },
})
const emit = defineEmits(['close', 'saved'])
// Capture the version alongside the draft, never rebase it on a background refresh.
const base = props.versionId
const initial = props.original.content.replace(/\r\n?/g, '\n')
const crlf = props.original.content.includes('\r\n') && !props.original.content.replaceAll('\r\n', '').includes('\n')
const draft = ref(initial)
const dirty = computed(() => draft.value !== initial)
const busy = ref(false)
const failure = ref('')
const conflict = ref(false)
const copyNotice = ref('')
const editor = ref(null)

async function copyDraft() {
  try {
    await navigator.clipboard.writeText(draft.value)
    copyNotice.value = '草稿已复制'
  } catch {
    editor.value.focus()
    editor.value.select()
    copyNotice.value = '已选中正文，请手动复制。'
  }
}

async function save() {
  if (busy.value || !dirty.value || conflict.value) return
  const content = crlf ? draft.value.replaceAll('\n', '\r\n') : draft.value
  if (new TextEncoder().encode(content).length > 10 * 1024 * 1024) {
    failure.value = '正文不能超过 10 MiB。'
    return
  }
  failure.value = ''
  busy.value = true
  try {
    const response = await fetch(props.endpoint + '/edits', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ base_version_id: base, content }),
    })
    const data = await response.json().catch(() => null)
    if (response.status === 409) conflict.value = true
    if (response.status === 401) {
      failure.value = '登录已失效，请复制草稿后重新登录。'
    } else if (!response.ok || !data?.version_id) {
      failure.value = data?.error || '无法确认保存结果。请保留草稿并核对版本历史。'
    } else {
      emit('saved', data)
    }
  } catch {
    failure.value = '连接中断。请保留草稿，核对是否已生成新版本。'
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <WorkOverlay title="编辑原文" :description="title" :busy="busy" :dirty="dirty" @close="emit('close')">
    <form id="original-editor" @submit.prevent="save">
      <div class="draft-info">
        <label for="original-text">基于 v{{ original.version_no }} · {{ original.media_type === 'text/markdown' ? 'Markdown' : 'TXT' }}</label>
        <span>{{ dirty ? '未保存' : '未修改' }}</span>
      </div>
      <textarea id="original-text" ref="editor" v-model="draft" :readonly="busy" spellcheck="false"
        @input="copyNotice = ''; if (!conflict) failure = ''"
        @keydown.ctrl.s.prevent="save" @keydown.meta.s.prevent="save"></textarea>
      <small>保存会保留旧版。新版本处理成功后，检索和问答才会使用新内容。</small>
      <div v-if="failure" role="alert" class="draft-error">
        {{ failure }}
        <a v-if="conflict" :href="$route.path" target="_blank" rel="noopener">在新标签页查看最新原文 ↗</a>
      </div>
      <span v-if="copyNotice" role="status">{{ copyNotice }}</span>
    </form>
    <template #footer="{ close }">
      <button type="button" @click="copyDraft">复制草稿</button>
      <button type="button" :disabled="busy" @click="close">取消</button>
      <button type="submit" form="original-editor" class="primary" :disabled="!dirty || busy || conflict">
        {{ busy ? '保存中…' : '保存为新版本' }}
      </button>
    </template>
  </WorkOverlay>
</template>

<style scoped>
#original-editor { height: 100%; min-height: 300px; }
.draft-info { display: flex; justify-content: space-between; align-items: center; color: var(--work-muted); font-size: 13px; }
.draft-info label { margin: 0; }
#original-text { flex: 1; min-height: 150px; resize: none; padding: 16px; font: 15px/1.8 Consolas, 'Microsoft YaHei', monospace; tab-size: 4; }
.draft-error { color: var(--work-danger); }
.draft-error a { display: block; color: var(--work-brand); text-decoration: underline; }
</style>
