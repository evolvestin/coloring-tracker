import { createRouter, createWebHashHistory } from 'vue-router'
import TrackerView from '../views/TrackerView.vue'
import BookView from '../views/BookView.vue'
import ReportView from '../views/ReportView.vue'
import CatalogView from '../views/CatalogView.vue'
import CatalogBookView from '../views/CatalogBookView.vue'
import PersonalBookCreateView from '../views/PersonalBookCreateView.vue'
import SupportView from '../views/SupportView.vue'
import { api } from '../api'

if (window.location.hash.startsWith('#tgWebApp')) window.history.replaceState(null, '', window.location.pathname + window.location.search)

const router = createRouter({
  history: createWebHashHistory(),
  routes: [
    { path: '/', component: TrackerView },
    { path: '/catalog', component: CatalogView },
    { path: '/catalog/book/:id', component: CatalogBookView, props: true },
    { path: '/personal/new', component: PersonalBookCreateView },
    { path: '/book/:id', component: BookView, props: true },
    { path: '/report', component: ReportView },
    { path: '/markers', redirect: { path: '/report', query: { stats: 'markers' } } },
    { path: '/support', component: SupportView },
    { path: '/:pathMatch(.*)*', redirect: '/' },
  ],
})

router.afterEach((to) => {
  const lastMatch = to.matched[to.matched.length - 1]
  const route = lastMatch?.path
  if (!route) return
  api('/api/tracker/events/', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ event: 'page_view', route }),
  }).catch(() => {})
})

export default router
