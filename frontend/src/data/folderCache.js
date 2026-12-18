// Keep data only, never the view-specific loader. Shared instances are cleared on session changes.
export function createFolderCache(fetchFolders,{ttlMs=30_000,now=Date.now,maxEntries=64}={}) {
  const entries=new Map()
  function load(parent,fetcher=fetchFolders) {
    const key=parent??null,existing=entries.get(key)
    if(existing&&(existing.pending||existing.expires>now()))return existing.promise
    entries.delete(key)
    if(entries.size>=maxEntries)entries.delete(entries.keys().next().value)
    const entry={pending:true,expires:0,promise:null}
    entry.promise=Promise.resolve().then(()=>fetcher(parent)).then(value=>{
      entry.pending=false;entry.expires=now()+ttlMs
      return value
    },error=>{
      if(entries.get(key)===entry)entries.delete(key)
      throw error
    })
    entries.set(key,entry)
    return entry.promise
  }
  return {load,clear(){entries.clear()}}
}
