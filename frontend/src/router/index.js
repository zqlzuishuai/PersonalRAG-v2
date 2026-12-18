import { shallowRef } from 'vue'
import { createRouter, createWebHistory } from 'vue-router'
import LoginView from '../views/LoginViews.vue'
import RegisterView from '../views/RegisterView.vue'
import AccountView from '../views/AccountView.vue'
import LibraryView from '../views/LibraryView.vue'

import TrashView from '../views/TrashView.vue'
import SearchView from '../views/SearchView.vue'
import ProfileView from '../views/ProfileView.vue'

export const workspaceUserId = shallowRef(null)

async function requireSession(to) {
  try {
    const response = await fetch('/api/auth/me')

    if (response.status === 200) {
      const { user_id } = await response.json()
      if (typeof user_id === 'string' && user_id) {
        to.meta.workspaceUserId = user_id
        return true
      }
    }
    if (response.status === 401) return { path: '/login' ,replace:true}
  } catch {

  }

  return { path: '/login', query: { reason: 'session-unavailable' }, replace: true }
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
    { path: '/chat', component: () => import('../views/ChatView.vue'), beforeEnter: requireSession },
    { path: '/trash', component: TrashView, beforeEnter: requireSession },
    { path: '/profile', component: ProfileView, beforeEnter: requireSession },
    { path: '/documents/:documentId', name: 'document', component: () => import('../views/DocumentView.vue'), beforeEnter: requireSession },
  ],
})

router.afterEach((to, from, failure) => {
  if (!failure && to.meta.workspaceUserId) workspaceUserId.value = to.meta.workspaceUserId
})

export default router
