/**
 * DSH (.zstd) 会话前端校验、标签解析与本地即时 Markdown 渲染工具。
 * 渲染规则与后端 dsh_parser.py:render_dsh_markdown 保持一致，
 * 使预览开关切换零延迟生效。
 */

export const MAX_DSH_COMPRESSED_BYTES = 20 * 1024 * 1024 // 20 MiB
export const MAX_DSH_MARKDOWN_BYTES = 10 * 1024 * 1024 // 10 MiB

const utf8Encoder = new TextEncoder()

export function validateDshFile(file) {
  if (!file || typeof file.name !== 'string') {
    return '请选择 .zstd 或 .zst 会话文件。'
  }
  const name = file.name.trim().toLowerCase()
  if (!name.endsWith('.zstd') && !name.endsWith('.zst')) {
    return '仅支持 .zstd 或 .zst 格式的 DSH 会话文件。'
  }
  if (typeof file.size === 'number' && file.size <= 0) {
    return '上传的文件为空。'
  }
  if (typeof file.size === 'number' && file.size > MAX_DSH_COMPRESSED_BYTES) {
    return '压缩文件大小不能超过 20 MiB。'
  }
  return ''
}

export function parseTagInput(raw) {
  const parts = String(raw ?? '')
    .split(/[,，\r\n]+/)
    .map((item) => item.trim())
    .filter(Boolean)
  const seen = new Set()
  const tags = []
  for (const tag of parts) {
    if (tag.length > 50) {
      return { tags: [], error: `标签「${tag.slice(0, 16)}…」长度超过 50 个字符。` }
    }
    if (!seen.has(tag)) {
      seen.add(tag)
      tags.push(tag)
    }
  }
  if (tags.length > 50) {
    return { tags: [], error: '最多只能添加 50 个标签。' }
  }
  return { tags, error: '' }
}

export function formatByteSize(bytes) {
  const n = Number(bytes) || 0
  if (n < 1024) return `${n} B`
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KiB`
  return `${(n / (1024 * 1024)).toFixed(2)} MiB`
}

export function renderDshMarkdown(
  parsed,
  { title, includeReasoning = false, includeToolOutput = false } = {},
) {
  const docTitle = String(title || parsed?.title || 'DSH 会话').trim() || 'DSH 会话'
  const meta = parsed?.metadata || {}
  const turns = Array.isArray(parsed?.turns) ? parsed.turns : []

  const headerParts = []
  if (meta.model) headerParts.push(`模型：\`${meta.model}\``)
  headerParts.push(`轮次：${turns.length}`)
  if (parsed?.source_modified_at) headerParts.push(`时间：${parsed.source_modified_at}`)

  const lines = [`# ${docTitle}`, '', headerParts.join(' · '), '']

  for (const turnObj of turns) {
    const turnNo = turnObj?.turn ?? 1
    lines.push(`## Turn ${turnNo}`, '')
    for (const msg of turnObj?.messages || []) {
      const role = msg?.role
      if (role === 'user') {
        lines.push('### User', '', msg.text || '', '')
      } else if (role === 'assistant') {
        lines.push('### Assistant', '')
        const reasoning = String(msg.reasoning || '').trim()
        if (includeReasoning && reasoning) {
          lines.push('> **思考过程**')
          for (const rLine of reasoning.split(/\r?\n/)) {
            lines.push(rLine ? `> ${rLine}` : '>')
          }
          lines.push('')
        }
        const text = String(msg.text || '').trim()
        if (text) {
          lines.push(text, '')
        }
        const toolCalls = Array.isArray(msg.tool_calls) ? msg.tool_calls : []
        if (toolCalls.length) {
          lines.push('**工具调用：**')
          for (const tc of toolCalls) {
            const summary = tc?.summary || tc?.name || 'tool'
            lines.push(`- \`${summary}\``)
          }
          lines.push('')
        }
      } else if (role === 'tool') {
        const toolName = msg.tool_name || 'tool'
        const status = msg.is_error ? '失败' : '成功'
        const output = String(msg.output || '').trim()
        if (includeToolOutput && output) {
          lines.push(`**工具输出 \`${toolName}\`（${status}）：**`)
          lines.push('```text', output, '```', '')
        } else {
          const summary = msg.summary || `${status} · ${output.length} 字符`
          lines.push(`- 工具结果 \`${toolName}\`（${status}）：${summary}`, '')
        }
      }
    }
  }

  const markdown = lines.join('\n').trimEnd() + '\n'
  const byteSize = utf8Encoder.encode(markdown).length
  return {
    markdown,
    byteSize,
    exceedsLimit: byteSize > MAX_DSH_MARKDOWN_BYTES,
  }
}
