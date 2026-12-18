import { clearLibrary, createSessionCheck } from '../data/workspaceRequests.js'
import { clearAccountProfile } from '../data/accountProfile.js'
import { shallowRef } from 'vue'
import { createRouter, createWebHistory } from 'vue-router'
import LoginView from '../views/LoginViews.vue'
import RegisterView from '../views/RegisterView.vue'
import ChatView from '../views/ChatView.vue'
import AccountView from '../views/AccountView.vue'
import LibraryView from '../views/LibraryView.vue'

import TrashView from '../views/TrashView.vue'
import SearchView from '../views/SearchView.vue'
import ProfileView from '../views/ProfileView.vue'

export const workspaceUserId = shallowRef(null)

const session = createSessionCheck(async () => {
  const response = await fetch('/api/auth/me')
  if (response.status === 401) return null
  if (response.status !== 200) throw new Error('session-unavailable')
  const { user_id } = await response.json()
  if (typeof user_id !== 'string' || !user_id) throw new Error('session-unavailable')
  return user_id
})

function resetWorkspace() {
  session.clear()
  workspaceUserId.value = null
  clearLibrary()
  clearAccountProfile()
}

async function requireSession(to) {
  try {
    const uid = await session.read()
    if (!uid) return { path: '/login', replace: true }
    to.meta.workspaceUserId = uid
    return true
  } catch {
    return { path: '/login', query: { reason: 'session-unavailable' }, replace: true }
  }
}

const router = createRouter({
  history: createWebHistory(import.meta.env.BASE_URL),
  scrollBehavior(to, from, savedPosition) {
    return savedPosition || (to.hash ? { el: to.hash } : { top: 0 })
  },
  routes: [
    {path:'/',redirect:'/login'},
    {path:'/login',component:LoginView},
    {path:'/register',component:RegisterView},
    { path: '/account', component: AccountView, beforeEnter: requireSession },
    { path: '/library', component: LibraryView, beforeEnter: requireSession },
    { path: '/search', component: SearchView, beforeEnter: requireSession },
    { path: '/chat', component: ChatView, beforeEnter: requireSession },
    { path: '/trash', component: TrashView, beforeEnter: requireSession },
    { path: '/profile', component: ProfileView, beforeEnter: requireSession },
    { path: '/documents/:documentId', name: 'document', component: () => import('../views/DocumentView.vue'), beforeEnter: requireSession },
  ],
})

// Cookies are shared between tabs; never send an identity or a token over this channel.
const changes = typeof BroadcastChannel === 'function' ? new BroadcastChannel('personalrag-session') : null
if (changes) changes.onmessage = () => {
  if (!workspaceUserId.value) return
  resetWorkspace()
  router.replace('/login')
}

router.afterEach((to, from, failure) => {
  if (failure) return
  if (to.path === '/login' || to.path === '/register') {
    const hadSession = Boolean(workspaceUserId.value)
    resetWorkspace()
    if (hadSession && to.path === '/login') changes?.postMessage('logout')
    return
  }
  const uid = to.meta.workspaceUserId
  if (!uid) return // Query-only navigation does not run beforeEnter.
  if (uid !== workspaceUserId.value) {
    clearLibrary()
    clearAccountProfile()
    workspaceUserId.value = uid
  }
  if (from.path === '/login') changes?.postMessage('login')
})

export default router
