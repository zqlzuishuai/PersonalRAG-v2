<script setup>
import { computed, defineAsyncComponent, nextTick, onBeforeUnmount, onErrorCaptured, onMounted, ref, watch } from 'vue'
import { BookOpen, CodeXml, Expand, History, ListTree, Minimize, Pencil, Type, X } from 'lucide-vue-next'
import { workspaceUserId } from '../router'

const props = defineProps({ original: Object, version: String, historical: Boolean, title: String })
defineEmits(['history','edit','latest'])
const MarkdownBook = defineAsyncComponent(() => import('./MarkdownBook.vue'))
const markdown = computed(() => props.original.media_type === 'text/markdown')
const source = ref(!markdown.value || props.original.content.length > 1000000)
const failed = ref(false)
const immersive = ref(false)
const narrow = window.matchMedia('(max-width: 1080px)')
const outline = ref(!narrow.matches)
const settings = ref(false)
const root = ref(null)
const progress = ref(0)
const prefix = 'personalrag:reader:' + workspaceUserId.value
function read(name) {
  try { return JSON.parse(localStorage.getItem(prefix + name)) } catch { return null }
}
function write(name, value) {
  try { localStorage.setItem(prefix + name, JSON.stringify(value)) } catch { /* Private browsing */ }
}
const preferences = ref({ size: 17, leading: 1.9, width: 760, dark: false, ...read(':style') })
const style = computed(() => ({
  '--book-size': preferences.value.size + 'px',
  '--book-width': preferences.value.width + 'px',
  '--book-leading': preferences.value.leading,
}))
const positionKey = ':position:' + props.version
const pane = () => root.value?.querySelector('.book-pane')
let timer
let ready = false
let disposed = false
function scroll(event) {
  const el = event.target
  if (!ready || !el.classList.contains('book-pane')) return
  const max = el.scrollHeight - el.clientHeight
  if (max <= 0) return
  progress.value = Math.min(1, Math.max(0, el.scrollTop / max))
  clearTimeout(timer)
  timer = setTimeout(persist, 250)
}
function persist() {
  if (ready) write(positionKey, progress.value)
}
function restore() {
  requestAnimationFrame(() => {
    if (disposed) return
    const el = pane()
    if (!el) return
    if (!ready) progress.value = Number(read(positionKey)) || 0
    el.scrollTop = progress.value * Math.max(0, el.scrollHeight - el.clientHeight)
    ready = true
  })
}
function key(event) {
  if (event.key !== 'Escape' || window.document.querySelector('[role=dialog]')) return
  if (settings.value) settings.value = false
  else if (narrow.matches && outline.value) outline.value = false
  else immersive.value = false
}
watch(source, () => {
  persist()
  ready = false
  if (source.value) nextTick(restore)
})
watch(preferences, value => { write(':style', value); restore() }, { deep: true })
watch(immersive, restore)
// On narrow screens the outline floats over the page. Restoring the previous
// scroll offset while closing it would cancel the catalog's smooth jump.
watch(outline, () => { if (!narrow.matches) restore() })
function resize() { outline.value = !narrow.matches }
onMounted(() => {
  window.addEventListener('keydown', key)
  window.addEventListener('pagehide', persist)
  narrow.addEventListener('change', resize)
  if (source.value) restore()
})
onBeforeUnmount(() => {
  disposed = true
  clearTimeout(timer)
  persist()
  window.removeEventListener('keydown', key)
  window.removeEventListener('pagehide', persist)
  narrow.removeEventListener('change', resize)
})
onErrorCaptured(() => {
  failed.value = true
  source.value = true
  return false
})
</script>

<template>
  <section ref="root" class="book" :class="{ 'book-focus': immersive, 'book-dark': preferences.dark }"
    :style="style" aria-label="原文阅读器" @scroll.capture="scroll">
    <header class="book-bar">
      <button v-if="!source" title="文章目录" aria-label="文章目录" :aria-expanded="outline"
        @click="outline = !outline; settings = false"><ListTree /></button>
      <span class="book-id" :title="title">{{ immersive ? title + ' · ' : '' }}v{{ original.version_no }}</span>
      <div v-if="markdown" class="book-switch">
        <button :aria-pressed="!source" :disabled="failed" @click="source = false"><BookOpen />阅读</button>
        <button :aria-pressed="source" @click="source = true"><CodeXml />源码</button>
      </div>
      <span class="book-space"></span>
      <button title="阅读设置" aria-label="阅读设置" :aria-expanded="settings" @click="settings = !settings"><Type /></button>
      <button v-if="historical" @click="$emit('latest')">查看最新原文</button>
      <button v-else-if="['text/plain','text/markdown'].includes(original.media_type)" title="编辑原文"
        aria-label="编辑原文" @click="$emit('edit')"><Pencil /><span>编辑</span></button>
      <button aria-label="版本历史" title="版本历史" @click="$emit('history')"><History /><span>历史</span></button>
      <button :title="immersive ? '退出沉浸阅读' : '沉浸阅读'" :aria-label="immersive ? '退出沉浸阅读' : '沉浸阅读'"
        @click="immersive = !immersive"><Minimize v-if="immersive" /><Expand v-else /></button>
    </header>
    <div v-if="settings" class="book-settings">
      <label>字号 <input v-model.number="preferences.size" type="range" min="14" max="24" /> {{ preferences.size }} px</label>
      <label>行距 <input v-model.number="preferences.leading" type="range" min="1.4" max="2.4" step="0.1" /> {{ preferences.leading }}</label>
      <label>页宽 <input v-model.number="preferences.width" type="range" min="560" max="1080" step="40" /> {{ preferences.width }}</label>
      <label><input type="checkbox" v-model="preferences.dark" /> 深色阅读</label>
      <button aria-label="关闭阅读设置" @click="settings = false"><X /></button>
    </div>
    <div class="book-pages">
      <MarkdownBook v-if="!source" :text="original.content" :outline="outline" :dark="preferences.dark"
        @ready="restore" @jump="narrow.matches && (outline = false)" />
      <div v-else class="book-pane" tabindex="0" aria-label="原文">
        <p v-if="failed" role="alert">排版加载失败，已切换到源码。</p>
        <p v-else-if="markdown && original.content.length > 1000000">长文默认显示源码，切换到阅读模式可能需要更长时间。</p>
        <pre :class="{ 'plain-note': original.media_type === 'text/plain' }">{{ original.content }}</pre>
      </div>
    </div>
    <footer class="book-status">
      <span>{{ historical ? '历史版本 · 只读' : '最新原文' }} · {{ markdown ? 'Markdown' : original.media_type }}</span>
      <progress aria-label="阅读进度" :value="progress" max="1"></progress>
      <span>{{ Math.round(progress * 100) }}%</span>
    </footer>
  </section>
</template>
<style src="../reader.css"></style>
