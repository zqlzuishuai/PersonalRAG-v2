<script setup>
import { nextTick, ref } from 'vue'
import MdPreview from 'md-editor-v3/lib/es/MdPreview.mjs'
import MdCatalog from 'md-editor-v3/lib/es/MdCatalog.mjs'
import { config } from 'md-editor-v3/lib/es/config.mjs'
import 'md-editor-v3/lib/preview.css'
import DOMPurify from 'dompurify'

defineProps({ text: String, dark: Boolean, outline: Boolean })
const emit = defineEmits(['ready', 'jump'])
const count = ref(0)
const navigation = ref(null)

function follow(_, active) {
  const list = navigation.value
  if (!list?.clientHeight || !active) return
  const box = list.getBoundingClientRect()
  const item = active.getBoundingClientRect()
  if (item.top < box.top || item.top + 36 > box.bottom) {
    list.scrollTop += item.top - box.top - box.height / 3
  }
}
const heading = ({ index }) => 'rag-section-' + index

// No raw HTML or remote images in private notes. Keep the original source intact.
config({
  markdownItConfig(md) {
    md.set({ html: false })
    md.renderer.rules.image = (tokens, i) => md.utils.escapeHtml('[图片：' + (tokens[i].content || '未加载') + ']')
  },
})
function clean(html) {
  return DOMPurify.sanitize(html, {
    ALLOWED_TAGS: ['h1','h2','h3','h4','h5','h6','p','br','hr','ul','ol','li','blockquote',
      'strong','b','em','i','del','s','mark','pre','code','span','div','a','table','thead',
      'tbody','th','tr','td','sup','sub','details','summary','figure','figcaption','section','kbd'],
    ALLOWED_ATTR: ['id','class','title','href','start','align','colspan','rowspan','open'],
    ALLOW_DATA_ATTR: false,
    ALLOWED_URI_REGEXP: /^(?:https?:\/\/|mailto:|#)/i,
  })
}
function catalogUpdated(heads) {
  count.value = heads.length
  nextTick(() => {
    navigation.value?.querySelectorAll('.md-editor-catalog-link > span').forEach(link => {
      link.tabIndex = 0
      link.setAttribute('role', 'button')
    })
    emit('ready')
  })
}
</script>

<template>
  <aside ref="navigation" v-show="outline" @keydown.enter.prevent="$event.target.click()" class="book-outline" aria-label="文章目录">
    <div class="outline-title">文章目录</div>
    <MdCatalog editor-id="rag-preview" scroll-element="#rag-reading-pane" :md-heading-id="heading"
      :offset-top="44" :scroll-element-offset-top="24" :theme="dark ? 'dark' : 'light'"
      @on-active="follow" @on-click="emit('jump')" />
    <small v-if="!count">本文没有标题</small>
  </aside>
  <div id="rag-reading-pane" class="book-pane" tabindex="0" aria-label="排版正文">
    <MdPreview id="rag-preview" :model-value="text" preview-theme="vuepress"
      :md-heading-id="heading" :theme="dark ? 'dark' : 'light'" :sanitize="clean"
      no-mermaid no-katex no-echarts no-highlight no-img-zoom-in
      @on-get-catalog="catalogUpdated" />
  </div>
</template>
