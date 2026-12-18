import { createFolderCache } from './folderCache.js'

// This is only a navigation hint. Every business API still checks the cookie.
export function createSessionCheck(check, now = Date.now) {
  let userId = null
  let expires = 0
  let pending = null
  function clear() {
    userId = null
    expires = 0
    pending = null
  }
  function read() {
    if (userId && now() < expires) return userId
    if (pending) return pending
    const request = check().then(id => {
      if (pending !== request) return null
      userId = id
      expires = now() + 30_000
      return id
    }).finally(() => {
      if (pending === request) pending = null
    })
    pending = request
    return request
  }
  return { read, clear }
}

export const foldersCache = createFolderCache()
export const documentsCache = createFolderCache(undefined, { ttlMs: 10_000, maxEntries: 16 })

export function clearLibrary() {
  foldersCache.clear()
  documentsCache.clear()
}

// Never walk the whole tree speculatively. A click shares any in-flight read.
export function warmRootFolders(roots, path, fetchFolders, saveData) {
  if (path.length || saveData) return
  for (const folder of roots.slice(0, 2)) fetchFolders(folder.id).catch(() => {})
}

// The URL contains all parent IDs. Validate each edge before displaying the result.
// Batch unusually long URLs rather than starting unbounded parallel requests.
async function readPath(path, fetchFolders) {
  const ids = [null, ...path]
  const trail = []
  for (let start = 0; start < ids.length; start += 6) {
    const levels = await Promise.all(ids.slice(start, start + 6).map(id => fetchFolders(id)))
    for (const level of levels) {
      if (trail.length === path.length) return { trail, children: level }
      const folder = level.find(item => item.id === path[trail.length])
      if (!folder) throw new Error('找不到这个目录。请返回资料库首页。')
      trail.push(folder)
    }
  }
}

export async function loadFolderPath(path, fetchFolders, fetchDocuments) {
  const [directory, result] = await Promise.all([readPath(path, fetchFolders), fetchDocuments()])
  return { ...directory, result }
}
