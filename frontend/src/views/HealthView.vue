<script setup>
import { computed, ref, watch } from 'vue'
import { Activity, AlertTriangle, Gauge, LogOut, Menu, MessageSquare, RefreshCw, ShieldCheck, X } from 'lucide-vue-next'
import { useRoute, useRouter } from 'vue-router'
import { getSalesHealthImpacts, logout as endSession } from '../api'
import { session } from '../api/session'
import BrandLogo from '../components/BrandLogo.vue'
import AdminHealthPanel from './AdminHealthPanel.vue'

const route = useRoute()
const router = useRouter()
const isSales = computed(() => route.meta.workspace === 'sales')
const nav = [['销售概览', '/sales', Gauge], ['我的客户影响', '/sales/health', Activity], ['客户会话', '/sales/inbox', MessageSquare], ['安全中心', '/sales/security', ShieldCheck]]
const mobileNav = ref(false)
const loading = ref(false)
const error = ref('')
const impacts = ref([])
const labels = { healthy: '正常', unhealthy: '异常', offline: '离线', degraded: '不稳定', unknown: '待确认' }
async function logout() {
  await endSession()
  router.replace('/sales/login')
}
async function load() {
  if (!isSales.value || loading.value) return
  loading.value = true
  error.value = ''
  try { impacts.value = (await getSalesHealthImpacts()).data }
  catch (err) { error.value = err.userMessage || '故障事件加载失败，请重试' }
  finally { loading.value = false }
}
watch(isSales, load, { immediate: true })
</script>

<template>
  <AdminHealthPanel v-if="!isSales" />
  <div v-else class="workspace-shell health-shell">
    <aside class="workspace-sidebar" :class="{ open: mobileNav }">
      <div class="workspace-brand"><BrandLogo eager /><button aria-label="关闭导航" @click="mobileNav = false"><X :size="20" /></button></div>
      <p class="workspace-role">销售工作台</p>
      <nav><button v-for="[label, path, icon] in nav" :key="path" :class="{ active: route.path === path }" @click="router.push(path); mobileNav = false"><component :is="icon" :size="17" />{{ label }}</button></nav>
      <div class="workspace-user"><span>{{ session.user?.display_name || session.user?.username }}</span><button @click="logout"><LogOut :size="15" />退出登录</button></div>
    </aside>
    <div class="workspace-main">
      <header class="workspace-header health-header">
        <button class="workspace-menu" aria-label="打开导航" @click="mobileNav = true"><Menu :size="21" /></button>
        <h1>我的客户线路影响</h1>
        <button class="outline-action" :disabled="loading" @click="load"><RefreshCw :size="15" />刷新</button>
      </header>
      <main class="workspace-content health-content">
        <p v-if="loading" role="status">正在查询线路状态…</p>
        <section v-else-if="error" class="workspace-state error-state"><AlertTriangle :size="26" /><p>{{ error }}</p></section>
        <section v-else class="health-section">
          <div class="health-section-head"><h2>未解决故障</h2><span>{{ impacts.length }} 个事件</span></div>
          <div v-if="!impacts.length" class="health-empty"><ShieldCheck :size="28" /><b>当前没有客户故障事件</b></div>
          <article v-for="impact in impacts" :key="impact.incident_id" class="impact-row">
            <div><strong>{{ impact.line_name }}</strong><p>{{ impact.reason || '原因待核查' }}</p></div>
            <span>{{ labels[impact.status] || '待核查' }}</span>
            <time>{{ new Date(impact.started_at).toLocaleString('zh-CN', { hour12: false }) }}</time>
          </article>
        </section>
      </main>
    </div>
    <div v-if="mobileNav" class="workspace-overlay" @click="mobileNav = false"></div>
  </div>
</template>

<style scoped>
.impact-row{display:flex;flex-wrap:wrap;align-items:center;gap:14px;padding:14px 0;border-top:1px solid #dfe8e2;font-size:13px}
.impact-row div{flex:1 1 240px;overflow-wrap:anywhere}
.impact-row p,.impact-row time{margin:4px 0 0;color:#58695e}
.impact-row span{color:#974628}
</style>
