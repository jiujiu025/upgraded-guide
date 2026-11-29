<script setup>
// 待审申请队列：只做一件事——把"申请"变成一个能登录的销售账号，或者拒掉并写原因。
// 单独成组件挂在销售管理页顶部，避免把已有的 3000 行页面再撑大一截。
import { computed, onMounted, ref } from 'vue'
import { Check, CircleAlert, Clock, RefreshCw, UserRound, X } from 'lucide-vue-next'
import { getAdminSalesApplications, reviewAdminSalesApplication } from '../api'
import { useRouter } from 'vue-router'

const emit = defineEmits(['reviewed'])
const router = useRouter()
const loading = ref(false)
const busyId = ref(null)
const error = ref('')
const notice = ref('')
const applications = ref([])
const pendingCount = ref(0)
const tab = ref('pending')
// 每个申请单独的原因输入，避免多人同时处理时串行覆盖。
const reasons = ref({})
const rejecting = ref(null)

const tabs = [
  { key: 'pending', label: '待审' },
  { key: 'approved', label: '已通过' },
  { key: 'rejected', label: '已拒绝' },
]

async function load() {
  loading.value = true
  error.value = ''
  try {
    const { data } = await getAdminSalesApplications({ status: tab.value })
    applications.value = data.items || []
    pendingCount.value = data.pending_count || 0
  } catch (err) {
    error.value = err.userMessage || '申请队列加载失败'
    applications.value = []
  } finally {
    loading.value = false
  }
}

function switchTab(key) {
  tab.value = key
  rejecting.value = null
  load()
}

function flash(message) {
  notice.value = message
  setTimeout(() => { notice.value = '' }, 3000)
}

async function approve(item) {
  if (busyId.value) return
  busyId.value = item.id
  error.value = ''
  try {
    await reviewAdminSalesApplication(item.id, { approve: true })
    flash(`已同意 ${item.display_name} 的申请，账号已启用`)
    // 通过后余额/客户等业务页才有意义，先让父页面刷新左侧列表。
    emit('reviewed')
    await load()
  } catch (err) {
    error.value = err.userMessage || '审批失败，请稍后重试'
  } finally {
    busyId.value = null
  }
}

async function confirmReject(item) {
  const reason = (reasons.value[item.id] || '').trim()
  if (!reason) { error.value = '拒绝必须填写原因，申请人登录时会看到这句话'; return }
  busyId.value = item.id
  error.value = ''
  try {
    await reviewAdminSalesApplication(item.id, { approve: false, reason })
    flash(`已拒绝 ${item.display_name} 的申请`)
    rejecting.value = null
    reasons.value[item.id] = ''
    emit('reviewed')
    await load()
  } catch (err) {
    error.value = err.userMessage || '拒绝失败，请稍后重试'
  } finally {
    busyId.value = null
  }
}

const formatTime = (value) => {
  if (!value) return '—'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return String(value)
  return date.toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' })
}

const emptyText = computed(() => tab.value === 'pending' ? '没有待审申请，队列是空的' : '没有记录')

onMounted(load)
defineExpose({ load })
</script>

<template>
  <section class="apply-queue">
    <div class="queue-head">
      <div class="queue-title">
        <h2>注册申请</h2>
        <span v-if="pendingCount" class="pending-badge">{{ pendingCount }} 待审</span>
        <span v-else class="pending-badge idle">已清空</span>
      </div>
      <div class="queue-tabs">
        <button v-for="item in tabs" :key="item.key" type="button" :class="{ active: tab === item.key }" @click="switchTab(item.key)">{{ item.label }}</button>
        <button type="button" class="queue-refresh" :disabled="loading" @click="load"><RefreshCw :size="14" :class="{ spin: loading }" />刷新</button>
      </div>
    </div>

    <div v-if="notice" class="queue-notice" role="status"><Check :size="15" />{{ notice }}</div>
    <div v-if="error" class="queue-error" role="alert"><CircleAlert :size="15" />{{ error }}<button type="button" aria-label="关闭" @click="error = ''"><X :size="14" /></button></div>

    <div v-if="loading && !applications.length" class="queue-empty"><RefreshCw :size="16" class="spin" />正在读取申请</div>
    <div v-else-if="!applications.length" class="queue-empty">{{ emptyText }}</div>

    <ul v-else class="queue-list">
      <li v-for="item in applications" :key="item.id" class="queue-row" :class="{ reviewed: tab !== 'pending' }">
        <div class="row-main">
          <div class="row-name">
            <UserRound :size="15" />
            <b>{{ item.display_name }}</b>
            <code>{{ item.username }}</code>
            <span v-if="item.phone" class="row-phone">{{ item.phone }}</span>
          </div>
          <p class="row-note">{{ item.note || '未填写申请理由' }}</p>
          <p class="row-time"><Clock :size="12" />提交于 {{ formatTime(item.created_at) }}<template v-if="item.reviewed_at"> · 审批于 {{ formatTime(item.reviewed_at) }}</template></p>
        </div>
        <div v-if="tab === 'pending'" class="row-actions">
          <button class="approve-btn" type="button" :disabled="busyId === item.id" @click="approve(item)">同意</button>
          <button class="reject-btn" type="button" :disabled="busyId === item.id" @click="rejecting = rejecting === item.id ? null : item.id">拒绝</button>
        </div>
        <div v-if="rejecting === item.id" class="reject-box">
          <input v-model="reasons[item.id]" maxlength="500" placeholder="写清原因，申请人登录时能看到（必填）" />
          <button class="reject-btn solid" type="button" :disabled="busyId === item.id" @click="confirmReject(item)">确认拒绝</button>
        </div>
      </li>
    </ul>

    <p v-if="tab === 'approved' && applications.length" class="queue-foot">
      想查看客户和业绩，去<button type="button" @click="router.push('/admin/sales-management')">左侧列表</button>选中该销售。
    </p>
  </section>
</template>

<style scoped>
.apply-queue { padding: 18px 20px 14px; border: 1px solid #dfe7e4; border-radius: 8px; background: #fff; }
.queue-head { display: flex; align-items: center; justify-content: space-between; gap: 16px; flex-wrap: wrap; }
.queue-title { display: flex; align-items: center; gap: 10px; }
.queue-title h2 { margin: 0; font-size: 16px; }
.pending-badge { padding: 2px 8px; border-radius: 999px; background: #fdecea; color: #b4452f; font-size: 11px; font-weight: 700; }
.pending-badge.idle { background: #eef4f2; color: #6b827d; font-weight: 500; }
.queue-tabs { display: flex; align-items: center; gap: 4px; }
.queue-tabs button { padding: 5px 10px; border-radius: 5px; font-size: 12px; color: #5d7771; }
.queue-tabs button.active { background: #e9f7f2; color: #1d7a6a; font-weight: 700; }
.queue-refresh { display: flex; align-items: center; gap: 4px; margin-left: 8px; color: #6b827d; }
.queue-notice, .queue-error { display: flex; align-items: center; gap: 6px; margin-top: 12px; padding: 8px 10px; border-radius: 6px; font-size: 12px; }
.queue-notice { background: #e9f7f2; color: #1d7a6a; }
.queue-error { background: #fdecea; color: #b4452f; }
.queue-error button { margin-left: auto; color: inherit; }
.queue-empty { padding: 22px 0; color: #7b8f8a; font-size: 12px; text-align: center; display: flex; align-items: center; justify-content: center; gap: 6px; }
.queue-list { list-style: none; margin: 12px 0 0; padding: 0; }
.queue-row { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 10px 16px; padding: 12px 0; border-top: 1px solid #edf2f0; }
.queue-row:first-child { border-top: 0; }
.row-name { display: flex; align-items: center; gap: 7px; flex-wrap: wrap; font-size: 13px; }
.row-name svg { color: #4a8a7d; }
.row-name code { padding: 1px 5px; border-radius: 3px; background: #f1f5f4; font-size: 11px; color: #4d6b64; }
.row-phone { font-size: 11px; color: #7b8f8a; }
.row-note { margin: 5px 0 0; font-size: 12px; color: #4f6863; }
.row-time { display: flex; align-items: center; gap: 4px; margin: 4px 0 0; font-size: 11px; color: #93a5a1; }
.row-actions { display: flex; align-items: flex-start; gap: 6px; }
.approve-btn, .reject-btn { padding: 6px 14px; border-radius: 5px; font-size: 12px; font-weight: 700; }
.approve-btn { background: #1d8a72; color: #fff; }
.reject-btn { border: 1px solid #d7e0dd; color: #6b827d; }
.reject-btn.solid { background: #b4452f; border-color: #b4452f; color: #fff; }
.reject-box { grid-column: 1 / -1; display: flex; gap: 8px; }
.reject-box input { flex: 1; min-width: 0; padding: 7px 10px; border: 1px solid #dfe7e4; border-radius: 5px; font-size: 12px; }
.queue-row.reviewed { opacity: .8; }
.queue-foot { margin: 12px 0 0; font-size: 11px; color: #93a5a1; }
.queue-foot button { color: #1d7a6a; text-decoration: underline; }
.spin { animation: spin 1s linear infinite; }
@keyframes spin { to { transform: rotate(360deg); } }
@media (max-width: 760px) { .queue-row { grid-template-columns: 1fr; } .row-actions { justify-content: flex-start; } .reject-box { flex-direction: column; } }
</style>
