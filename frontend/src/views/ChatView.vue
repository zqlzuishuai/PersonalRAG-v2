<script setup>
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import AppIcon from '../components/AppIcon.vue'

const router = useRouter()
const route = useRoute()
const history = ref([])
const historyError = ref('')
const selected = ref('')
const draft = ref('')
const question = ref('')
const result = ref(null)
const busy = ref('')
const error = ref('')
const retry = ref(null)
const retryQuery = ref('')
const preview = ref(false)
const controller = new AbortController()
const running = computed(() => ['queued', 'running'].includes(result.value?.status))

async function api(path, body) {
  const response = await fetch('/api/' + path, {
    signal: controller.signal,
    ...(body ? { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) } : {}),
  })
  if (response.status === 401) {
    await router.replace('/login')
    throw new Error('登录已失效。')
  }
  const data = await response.json().catch(() => null)
  if (!response.ok || !data) throw new Error(data?.error || '暂时无法取得问答结果。')
  return data
}

async function loadHistory() {
  historyError.value = ''
  try {
    const data = await api('conversations')
    history.value = data.conversations
    preview.value = Boolean(data.preview)
  } catch {
    historyError.value = '暂时无法加载历史记录。'
  }
}

async function perform(label, action) {
  if (busy.value) return
  busy.value = label
  error.value = ''
  retry.value = null
  try {
    await action()
  } catch (failure) {
    if (controller.signal.aborted) return
    error.value = failure instanceof TypeError ? '连接中断，请重试核对结果。' : failure.message
    retry.value = () => perform(label, action)
  } finally {
    busy.value = ''
  }
}

async function selectConversation(id) {
  if (busy.value) return
  selected.value = id
  question.value = ''
  result.value = null
  error.value = ''
  retry.value = null
  retryQuery.value = ''
  if (!controller.signal.aborted && route.query.conversation !== (id || undefined)) {
    await router.replace({ path: '/chat', query: id ? { conversation: id } : {} })
  }
  if (!id) return
  await perform('正在读取记录…', async () => {
    const data = await api('conversations/' + encodeURIComponent(id) + '/messages')
    const last = data.messages.findLast(message => message.role === 'user' && message.run_id)
    if (!last) throw new Error('这条记录还没有回答，请稍后重试。')
    question.value = last.content
    result.value = await api('answer-runs/' + last.run_id)
  })
}

function ask() {
  const query = draft.value.trim()
  if (!query || busy.value) return
  if (retry.value && retryQuery.value === query) return retry.value()
  retryQuery.value = query
  if (!globalThis.crypto?.randomUUID) {
    error.value = '请使用 HTTPS 或本机地址访问知识问答。'
    return
  }
  const payload = { query, client_request_id: crypto.randomUUID() }
  let id
  question.value = query
  result.value = null
  perform('正在检索资料并生成回答…', async () => {
    if (!id) {
      const created = await api('conversations', { title: Array.from(query).slice(0, 60).join('') })
      id = created.conversation_id
      selected.value = id
      if (controller.signal.aborted) return
      await router.replace({ path: '/chat', query: { conversation: id } })
    }
    const answer = await api('conversations/' + id + '/answers', payload)
    retryQuery.value = ''
    result.value = answer
    if (draft.value.trim() === query) draft.value = ''
    await loadHistory()
  })
}

onMounted(async () => {
  const id = route.query.conversation
  if (typeof id === 'string' && id) await selectConversation(id)
  if (!controller.signal.aborted) await loadHistory()
})
onUnmounted(() => controller.abort())
</script>

<template>
  <main class="chat-page">
    <header class="chat-head">
      <div>
        <h1>知识问答</h1>
        <p class="page-description">根据已发布的资料回答。每次提问独立检索，不带入上次对话。</p>
      </div>
      <select aria-label="最近问答" :value="selected" :disabled="!!busy" @change="selectConversation($event.target.value)">
        <option value="">最近问答</option>
        <option v-for="item in history" :key="item.conversation_id" :value="item.conversation_id">{{ item.title }}</option>
      </select>
    </header>
    <p v-if="historyError" role="alert">{{ historyError }} <button @click="loadHistory">重新加载</button></p>
    <p v-if="preview" class="chat-demo">本地演示 · 使用示例资料和固定回答，不调用模型。</p>
    <form class="data-section composer" @submit.prevent="ask">
      <label for="question">向资料库提问</label>
      <textarea id="question" v-model="draft" rows="4" maxlength="4000" required :disabled="!!busy"
        placeholder="输入完整问题，例如：资料上传后，什么时候可以检索到？"
        @keydown.ctrl.enter.prevent="ask" @keydown.meta.enter.prevent="ask"></textarea>
      <div class="send-row">
        <small>{{ draft.length }} / 4000</small>
        <button type="submit" class="primary" :disabled="!!busy || !draft.trim()">
          <AppIcon name="spark" :size="16" />提问
        </button>
      </div>
    </form>
    <section v-if="busy || error || question" class="data-section chat-result" aria-live="polite">
      <h2 v-if="question">{{ question }}</h2>
      <p v-if="busy" role="status">{{ busy }}</p>
      <div v-else-if="error" role="alert">
        <p>{{ error }}</p>
        <button v-if="retry" @click="retry()">重试本次请求</button>
      </div>
      <template v-else-if="result">
        <div v-if="running">
          <p>回答正在生成，无需重复提问。</p>
          <button @click="selectConversation(selected)">刷新状态</button>
        </div>
        <div v-else-if="result.status !== 'succeeded'" role="alert">
          <p>本次问答未完成。重新提问会发起新的请求。</p>
          <button @click="draft = question">填回问题</button>
        </div>
        <template v-else>
          <p class="answer">{{ result.answer }}</p>
          <p v-if="!result.citations.length" class="uncited">本次回答没有可核对的引用。</p>
          <details v-for="source in result.citations" :key="source.citation_no">
            <summary>[{{ source.citation_no }}] {{ source.title || '来源不可用' }}
              <span v-if="source.version_no"> · v{{ source.version_no }}</span>
            </summary>
            <template v-if="source.source_status === 'available' && source.version_no">
              <blockquote>{{ source.quote }}</blockquote>
              <RouterLink :to="{ name: 'document', params: { documentId: source.document_id }, query: { version: source.version_id } }">查看此版本原文 →</RouterLink>
            </template>
            <p v-else>原资料已删除或不可访问。</p>
          </details>
        </template>
      </template>
    </section>
  </main>
</template>

<style scoped>
.workspace .chat-page { max-width: 880px; }
.chat-head, .send-row { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 16px; }
.chat-head { margin-bottom: 24px; }
.chat-head select { max-width: 100%; width: 210px; text-overflow: ellipsis; }
.chat-demo, .uncited { background: var(--work-brand-soft); color: var(--work-brand); padding: 10px 14px; border-radius: 6px; margin-bottom: 16px; }
.composer, .chat-result { padding: clamp(16px, 3vw, 28px); margin-bottom: 20px; }
.composer textarea { display: block; width: 100%; box-sizing: border-box; margin: 10px 0 14px; padding: 14px; font: inherit; line-height: 1.7; resize: vertical; border: 1px solid var(--work-line); border-radius: 8px; color: inherit; }
.send-row small { color: var(--work-muted); }
.send-row button { gap: 8px; }
.chat-result { overflow-wrap: anywhere; }
.chat-result h2 { font-size: 18px; line-height: 1.6; }
.chat-result p, blockquote { margin: 14px 0; white-space: pre-wrap; line-height: 1.9; }
.chat-result details { border-top: 1px solid var(--work-line); padding: 14px 0 4px; }
.chat-result summary, .chat-result a { color: var(--work-brand); cursor: pointer; }
.chat-result blockquote { border-left: 3px solid var(--work-line); padding-left: 14px; color: var(--work-muted); }
</style>
