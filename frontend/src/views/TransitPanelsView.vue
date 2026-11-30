<script setup>
// 中转面板管理：录入 3x-ui 面板、检测连通、维护国家映射、处理待配中转。
// 运营加完一台机器，社媒/直播订单付款后就会自动在这台面板上建入站 + socks 出站 + 路由，
// 所以这里第一件事是"能不能连上"，而不是先让客户买到一张配不出线路的单。
import { computed, onMounted, reactive, ref } from 'vue'
import {
  CheckCircle2, CircleAlert, Layers, Plus, RefreshCw, Server, X,
} from 'lucide-vue-next'
import {
  bulkUpdateTransitRoutes, createTransitPanel, getTransitPanels, getTransitProvisions,
  getTransitRoutes, getTransitSummary, pinCountriesToVps, retryAllTransit, retryTransitOrder,
  saveTransitRoute, testTransitPanel, updateTransitPanel,
} from '../api'
import TransitBackupPanel from './TransitBackupPanel.vue'

const TABS = [
  { key: 'panels', label: '面板' },
  { key: 'routes', label: '国家映射' },
  { key: 'provisions', label: '待配中转' },
  { key: 'backups', label: '备份与迁移' },
]
const PROVISION_LABELS = {
  pending: '待开始',
  inbound_created: '入站已建，待出站',
  configured: '已配置',
  failed: '失败',
}
const PROVISION_TONE = { pending: 'wait', inbound_created: 'warn', configured: 'ok', failed: 'bad' }

const activeTab = ref('panels')
const panels = ref([])
const loading = ref(true)
const error = ref('')
const notice = ref('')
const summary = ref({ auto_procurement_enabled: false, panels: 0, enabled_panels: 0, pending_transit_orders: 0, transit_retry: null })
const retryInfo = computed(() => summary.value.transit_retry || null)

const routes = ref([])
const routesLoading = ref(false)
const routeSaving = ref('')

const provisions = ref([])
const provisionsLoading = ref(false)
const retryingId = ref(0)
const retryingAll = ref(false)
const togglingId = ref(0)

const dialogOpen = ref(false)
const editingId = ref(0)
const saving = ref(false)
const formError = ref('')
const form = reactive(blankForm())

const testingId = ref(0)
const testResult = ref(null)

const groupOptions = computed(() => {
  const set = new Set(['us', 'hk'])
  panels.value.forEach((item) => item.group_code && set.add(item.group_code))
  return [...set]
})
const enabledCount = computed(() => panels.value.filter((item) => item.is_enabled).length)

function blankForm() {
  return {
    name: '', group_code: 'us', base_url: '', username: '', password: '', api_token: '',
    connect_host: '', reality_private_key: '', reality_public_key: '', reality_short_id: 'd816',
    sni: 'yahoo.com', dest: 'yahoo.com:443', fingerprint: 'random',
    port_start: 52000, port_end: 52999, max_inbounds: 200, is_enabled: true, note: '',
  }
}

function resetForm(values = {}) {
  Object.assign(form, blankForm(), values)
}

function flash(message) {
  notice.value = message
  window.setTimeout(() => { if (notice.value === message) notice.value = '' }, 4000)
}

async function loadPanels() {
  loading.value = true
  error.value = ''
  try {
    const [{ data }, summaryResult] = await Promise.all([
      getTransitPanels(),
      getTransitSummary().catch(() => ({ data: summary.value })),
    ])
    panels.value = data || []
    summary.value = summaryResult.data || summary.value
  } catch (err) {
    error.value = err.userMessage || '面板列表加载失败'
  } finally {
    loading.value = false
  }
}

function openCreate() {
  editingId.value = 0
  resetForm()
  formError.value = ''
  dialogOpen.value = true
}

function openEdit(panel) {
  editingId.value = panel.id
  resetForm({
    name: panel.name,
    group_code: panel.group_code,
    base_url: panel.base_url,
    username: panel.username || '',
    password: '',
    api_token: '',
    connect_host: panel.connect_host,
    reality_private_key: '',
    reality_public_key: panel.reality_public_key || '',
    reality_short_id: '',
    sni: panel.sni,
    dest: panel.dest,
    fingerprint: panel.fingerprint,
    port_start: panel.port_start,
    port_end: panel.port_end,
    max_inbounds: panel.max_inbounds,
    is_enabled: panel.is_enabled,
    note: panel.note || '',
  })
  formError.value = ''
  dialogOpen.value = true
}

function validate() {
  if (!form.name.trim()) return '请填写面板名称，如 US-01'
  if (!/^https?:\/\//.test(form.base_url.trim())) return '面板地址要以 http:// 或 https:// 开头'
  if (!form.connect_host.trim()) return '请填写客户连接的地址（面板 IP 或中转入口域名）'
  if (!form.port_start || !form.port_end || form.port_start > form.port_end) return '端口段起始不能大于结束'
  if (editingId.value) return ''
  if (!form.api_token && !(form.username.trim() && form.password)) return '请填写面板账号与密码，或 API Token'
  return ''
}

function payloadOf() {
  const payload = {
    ...form,
    name: form.name.trim(),
    base_url: form.base_url.trim(),
    connect_host: form.connect_host.trim(),
    username: form.username.trim() || null,
    note: form.note.trim() || null,
    port_start: Number(form.port_start),
    port_end: Number(form.port_end),
    max_inbounds: Number(form.max_inbounds),
  }
  // 名称是唯一标识，创建后不允许改：后端的编辑接口没有这个字段，
  // 传了会被 extra="forbid" 直接拒掉（就是那句 Extra inputs are not permitted）
  if (editingId.value) delete payload.name
  // 编辑时留空 = 不改凭据；后端按"没传这个字段"处理，传空串会被当成清除
  if (!form.password) delete payload.password
  if (!form.api_token) delete payload.api_token
  if (!form.reality_private_key) delete payload.reality_private_key
  if (!form.reality_short_id) delete payload.reality_short_id
  return payload
}

async function submit() {
  formError.value = validate()
  if (formError.value) return
  saving.value = true
  try {
    if (editingId.value) {
      await updateTransitPanel(editingId.value, payloadOf())
      flash('面板已更新')
    } else {
      await createTransitPanel(payloadOf())
      flash('面板已添加，建议立刻点「检测」确认能连上')
    }
    dialogOpen.value = false
    await loadPanels()
  } catch (err) {
    formError.value = err.userMessage || '保存失败'
  } finally {
    saving.value = false
  }
}

function otherMachinesInGroup(panel) {
  return panels.value.filter(
    (item) => item.group_code === panel.group_code && item.id !== panel.id && item.is_enabled,
  ).length
}

async function toggleEnabled(panel) {
  const used = panel.used_inbounds || 0
  if (panel.is_enabled) {
    // 停用只影响新单，已有客户继续用；但同组没别的机器时新单会直接卡住，必须先讲清楚
    const warnings = []
    if (used) warnings.push(`这台上已有 ${used} 条线路，停用后它们照常使用，不受影响`)
    if (!otherMachinesInGroup(panel)) {
      warnings.push(`${panel.group_code} 组没有其它启用中的面板，停用后新订单会停在「待配中转」`)
    }
    const message = [`停用 ${panel.name}？`, ...warnings].join('\n')
    if (!window.confirm(message)) return
  }
  togglingId.value = panel.id
  try {
    await updateTransitPanel(panel.id, { is_enabled: !panel.is_enabled })
    if (panel.is_enabled && !otherMachinesInGroup(panel)) {
      flash(`${panel.name} 已停用；${panel.group_code} 组暂无可用面板，新单会停在待配中转`)
    } else {
      flash(panel.is_enabled ? `${panel.name} 已停用，新订单不再分配给它` : `${panel.name} 已启用，可以接新单了`)
    }
    await loadPanels()
  } catch (err) {
    error.value = err.userMessage || '状态修改失败'
  } finally {
    togglingId.value = 0
  }
}

async function runTest(panel) {
  testingId.value = panel.id
  testResult.value = null
  try {
    const { data } = await testTransitPanel(panel.id)
    testResult.value = {
      id: panel.id,
      ok: true,
      message: `连接成功：${data.inbound_count} 个入站、${data.socks_outbounds} 条 socks 出站、${data.routing_rules} 条路由规则，下一个可用端口 ${data.next_free_port || '—'}`,
    }
  } catch (err) {
    testResult.value = { id: panel.id, ok: false, message: `连接失败：${err.userMessage || '未知原因'}` }
  } finally {
    testingId.value = 0
  }
}

async function loadRoutes() {
  routesLoading.value = true
  try {
    const { data } = await getTransitRoutes()
    routes.value = data || []
  } catch (err) {
    error.value = err.userMessage || '国家映射加载失败'
  } finally {
    routesLoading.value = false
  }
}

// 区域筛选：国家多的时候按洲/组看，比在一长条列表里找快得多
const routeFilter = ref('')
const routeKeyword = ref('')

// 大洲（后端 continent_of 的取值）。运营说"东南亚那一批"，指的是洲不是组代码，
// 所以批量改映射的主入口按洲分，而不是按 group_code 分。
const CONTINENT_LABELS = {
  asia: '亚洲', europe: '欧洲', north_america: '北美洲', south_america: '南美洲',
  middle_east: '中东', oceania: '大洋洲', africa: '非洲', other: '其他',
}
const CONTINENT_ORDER = ['asia', 'europe', 'north_america', 'south_america', 'middle_east', 'oceania', 'africa', 'other']

// 批量操作：选中的国家代码集合 + 目标面板。默认空选，避免误点一次改掉全部。
const bulkOpen = ref(false)
const bulkSelected = ref(new Set())
const bulkPanelId = ref('')
const bulkSaving = ref(false)
const bulkContinent = ref('')

// 按大洲分组的国家清单：每组带已选数，用于"整组勾上"和"还差几个"的提示
const continentGroups = computed(() => {
  const buckets = new Map()
  for (const route of routes.value) {
    const key = route.continent || 'other'
    if (!buckets.has(key)) buckets.set(key, [])
    buckets.get(key).push(route)
  }
  return CONTINENT_ORDER
    .filter((key) => buckets.has(key))
    .map((key) => ({ key, label: CONTINENT_LABELS[key] || key, items: buckets.get(key) }))
})

const filteredRoutes = computed(() => {
  const keyword = routeKeyword.value.trim().toUpperCase()
  return routes.value.filter((route) => {
    if (routeFilter.value && (route.continent || 'other') !== routeFilter.value) return false
    if (keyword && !route.country_code.includes(keyword)) return false
    return true
  })
})

/** 该组里可用于点名的面板（包含未启用的，未启用的会标出来），
 *  只列同组机器：跨组点名等于绕过区域映射，后端也会拒。 */
function panelOptionsFor(groupCode) {
  return panels.value.filter((panel) => panel.group_code === groupCode)
}

async function saveRoute(route, patch) {
  routeSaving.value = route.country_code
  const snapshot = { group_code: route.group_code, pinned_vps_id: route.pinned_vps_id }
  Object.assign(route, patch)
  try {
    const { data } = await saveTransitRoute(route.country_code, {
      group_code: route.group_code,
      pinned_vps_id: route.pinned_vps_id || null,
      is_enabled: route.is_enabled,
      note: route.note || null,
    })
    route.pinned_vps_name = data.pinned_vps_name || null
    flash(
      route.pinned_vps_id
        ? `${route.country_code} 固定走 ${route.pinned_vps_name || '指定面板'}`
        : `${route.country_code} 走 ${route.group_code} 组（组内按负载自动挑）`,
    )
  } catch (err) {
    Object.assign(route, snapshot)
    error.value = err.userMessage || '映射保存失败'
    await loadRoutes()
  } finally {
    routeSaving.value = ''
  }
}

async function changeRoute(route, groupCode) {
  // 换组必须清掉点名：原来钉的面板不属于新组，留着会被后端拒
  await saveRoute(route, { group_code: groupCode, pinned_vps_id: null, pinned_vps_name: null })
}

async function changePinnedPanel(route, value) {
  await saveRoute(route, { pinned_vps_id: value ? Number(value) : null })
}

// ---- 批量改映射 ----
function toggleCountry(code) {
  const next = new Set(bulkSelected.value)
  if (next.has(code)) next.delete(code)
  else next.add(code)
  bulkSelected.value = next
}

function selectContinent(key, on) {
  const next = new Set(bulkSelected.value)
  const group = continentGroups.value.find((item) => item.key === key)
  for (const route of group?.items || []) {
    if (on) next.add(route.country_code)
    else next.delete(route.country_code)
  }
  bulkSelected.value = next
}

function clearSelection() {
  bulkSelected.value = new Set()
}

// 只用启用中的面板：停用的接不了新单，指过去只会让订单全部卡在待配中转
const bulkPanelOptions = computed(() => panels.value.filter((panel) => panel.is_enabled))

async function applyBulk() {
  if (!bulkSelected.value.size) {
    error.value = '先勾选要改的国家（或整组勾上）'
    return
  }
  if (!bulkPanelId.value) {
    error.value = '先选一个目标面板'
    return
  }
  const panel = panels.value.find((item) => item.id === Number(bulkPanelId.value))
  if (!panel) {
    error.value = '目标面板不存在，请刷新后重试'
    return
  }
  bulkSaving.value = true
  error.value = ''
  try {
    const { data } = await pinCountriesToVps({
      pinned_vps_id: Number(bulkPanelId.value),
      country_codes: [...bulkSelected.value],
    })
    flash(`已把 ${data.changed} 个国家指到 ${data.pinned_vps_name}（${data.group_code} 组）`)
    bulkSelected.value = new Set()
    await loadRoutes()
  } catch (err) {
    error.value = err.userMessage || '批量修改失败'
  } finally {
    bulkSaving.value = false
  }
}

// 整组设为"走某组、不点名"：想撤销点名、回到组内自动挑机时用
async function clearBulkPinned() {
  if (!bulkSelected.value.size) {
    error.value = '先勾选要改的国家（或整组勾上）'
    return
  }
  if (!bulkPanelId.value) {
    error.value = '先选一个目标组（用面板推导）'
    return
  }
  const panel = panels.value.find((item) => item.id === Number(bulkPanelId.value))
  if (!panel) return
  bulkSaving.value = true
  error.value = ''
  try {
    const { data } = await bulkUpdateTransitRoutes({
      group_code: panel.group_code,
      pinned_vps_id: null,
      country_codes: [...bulkSelected.value],
    })
    flash(`已把 ${data.changed} 个国家改为 ${data.group_code} 组内自动挑机（取消点名）`)
    bulkSelected.value = new Set()
    await loadRoutes()
  } catch (err) {
    error.value = err.userMessage || '批量修改失败'
  } finally {
    bulkSaving.value = false
  }
}

// 自动重试的快照：让人一眼看出"这张单会不会自己好、什么时候好"。
// 试满上限的单已经停止自动重试（error_code=TRANSIT_RETRY_EXHAUSTED），只能人工处理。
function retryHint(item) {
  if (item.error_code === 'TRANSIT_RETRY_EXHAUSTED') return `已试 ${item.attempt_count} 次，自动重试已停止`
  if (!item.attempt_count) return '尚未重试'
  if (item.next_retry_in_minutes > 0) return `已试 ${item.attempt_count} 次，约 ${item.next_retry_in_minutes} 分钟后重试`
  return `已试 ${item.attempt_count} 次，下一轮自动重试`
}

async function loadProvisions() {
  provisionsLoading.value = true
  try {
    const { data } = await getTransitProvisions({ limit: 100 })
    provisions.value = data || []
  } catch (err) {
    error.value = err.userMessage || '待配中转加载失败'
  } finally {
    provisionsLoading.value = false
  }
}

async function retry(provision) {
  retryingId.value = provision.order_id
  try {
    await retryTransitOrder(provision.order_id)
    flash(`订单 ${provision.order_no} 中转已配好并完成交付`)
    await Promise.all([loadProvisions(), loadPanels()])
  } catch (err) {
    error.value = err.userMessage || '重试失败，请查看面板日志'
  } finally {
    retryingId.value = 0
  }
}

async function retryAll() {
  retryingAll.value = true
  error.value = ''
  try {
    const { data } = await retryAllTransit(5)
    if (data.succeeded) flash(`批量重试：成功 ${data.succeeded} 单，失败 ${data.failed} 单`)
    if (data.failed) {
      const first = data.results.find((item) => !item.ok)
      error.value = `${data.failed} 单仍未恢复${first ? `：${first.order_no} ${first.error}` : ''}`
    }
    await Promise.all([loadProvisions(), loadPanels()])
  } catch (err) {
    error.value = err.userMessage || '批量重试失败'
  } finally {
    retryingAll.value = false
  }
}

function switchTab(key) {
  activeTab.value = key
  error.value = ''
  if (key === 'routes' && !routes.value.length) loadRoutes()
  if (key === 'provisions' && !provisions.value.length) loadProvisions()
}

onMounted(loadPanels)
</script>

<template>
  <section class="tp-page">
    <header class="tp-head">
      <div>
        <p class="tp-eyebrow"><Server :size="13" /> 中转面板</p>
        <h1>社媒 / 直播专线的落地机器</h1>
        <p class="tp-desc">
          客户付款后会在这台 3x-ui 面板上自动建 vless+reality 入站、加 socks5 出站、绑定路由，
          再把链接发给客户。先保证「检测」通过，再让它接单。
        </p>
      </div>
      <button class="tp-ghost" type="button" :disabled="loading" @click="loadPanels">
        <RefreshCw :size="14" />{{ loading ? '加载中…' : '刷新' }}
      </button>
    </header>

    <p v-if="notice" class="tp-notice"><CheckCircle2 :size="14" />{{ notice }}</p>
    <p v-if="error" class="tp-error"><CircleAlert :size="14" />{{ error }}</p>

    <div v-if="!loading && summary.panels > 0 && !summary.enabled_panels" class="tp-status" data-tone="bad">
      <CircleAlert :size="15" />
      <div>
        <strong>所有中转面板都已停用</strong>
        <span>
          社媒/直播订单会停在「待配中转」：IP 已经买了，但没有机器可以建入站。
          启用一台面板后，去「待配中转」点重试即可补上。
        </span>
      </div>
    </div>
    <div v-else-if="!loading && !summary.panels" class="tp-status" data-tone="bad">
      <CircleAlert :size="15" />
      <div>
        <strong>还没有录入任何中转面板</strong>
        <span>
          社媒/直播专线需要一台 3x-ui 机器落地。先在上面「添加面板」并点「检测」确认能连上，
          再启用它；此前的订单会停在「待配中转」，补上机器后可以批量重试。
        </span>
      </div>
    </div>

    <div class="tp-status" :data-tone="summary.auto_procurement_enabled ? 'ok' : 'warn'">
      <CheckCircle2 v-if="summary.auto_procurement_enabled" :size="15" />
      <CircleAlert v-else :size="15" />
      <div>
        <strong>{{ summary.auto_procurement_enabled ? '自动开通已开启' : '自动开通当前关闭' }}</strong>
        <span v-if="summary.auto_procurement_enabled">
          客户付款后会先采购住宅 IP，再在下面这些面板上建入站、加 socks 出站并交付链接。
        </span>
        <span v-else>
          社媒/直播订单付款后只会采购 IP，不会走面板，订单停在「待交付」。开关在「资源池」页，
          属于资金开关，这里不代开。
        </span>
        <em v-if="summary.pending_transit_orders">还有 {{ summary.pending_transit_orders }} 张订单待配中转</em>
        <em v-if="summary.pending_transit_orders && retryInfo">
          自动重试{{ retryInfo.enabled ? `每 ${retryInfo.interval_minutes} 分钟最多 ${retryInfo.batch_limit} 单` : '已关闭' }}<template
            v-if="retryInfo.has_exhausted">，有单已试满 {{ retryInfo.max_attempts }} 次转人工</template>
        </em>
      </div>
    </div>

    <nav class="tp-tabs">
      <button
        v-for="tab in TABS" :key="tab.key" type="button"
        :class="{ active: activeTab === tab.key }" @click="switchTab(tab.key)"
      >{{ tab.label }}</button>
      <span class="tp-tabs-meta">已启用 {{ enabledCount }} / {{ panels.length }} 台</span>
    </nav>

    <template v-if="activeTab === 'panels'">
      <div class="tp-toolbar">
        <p>区域组决定这台机器接哪些国家：<code>us</code> 默认接北美/欧洲，<code>hk</code> 默认接东南亚/南非。</p>
        <button class="tp-primary" type="button" @click="openCreate"><Plus :size="14" />添加面板</button>
      </div>

      <p v-if="loading" class="tp-empty">正在读取面板…</p>
      <p v-else-if="!panels.length" class="tp-empty">还没有面板。添加一台后，社媒专线才有地方落地。</p>

      <div v-else class="tp-cards">
        <article v-for="panel in panels" :key="panel.id" class="tp-card" :class="{ off: !panel.is_enabled }">
          <div class="tp-card-top">
            <div>
              <h2>{{ panel.name }}<span class="tp-group">{{ panel.group_code }}</span></h2>
              <p class="tp-url">{{ panel.base_url }}</p>
            </div>
            <span class="tp-state" :data-tone="panel.is_enabled ? 'ok' : 'off'">
              {{ panel.is_enabled ? '启用中' : '已停用' }}
            </span>
          </div>

          <dl class="tp-facts">
            <div><dt>客户连接</dt><dd>{{ panel.connect_host }}</dd></div>
            <div><dt>端口段</dt><dd>{{ panel.port_start }}–{{ panel.port_end }}</dd></div>
            <div><dt>已用 / 上限</dt><dd>{{ panel.used_inbounds || 0 }} / {{ panel.max_inbounds }} 条</dd></div>
            <div><dt>凭据</dt><dd>{{ panel.has_api_token ? 'API Token' : panel.has_password ? '账号密码' : '未配置' }}</dd></div>
          </dl>

          <p v-if="testResult && testResult.id === panel.id" class="tp-test" :data-tone="testResult.ok ? 'ok' : 'bad'">
            <CheckCircle2 v-if="testResult.ok" :size="14" />
            <CircleAlert v-else :size="14" />
            {{ testResult.message }}
          </p>

          <div class="tp-card-actions">
            <button class="tp-ghost" type="button" :disabled="testingId === panel.id" @click="runTest(panel)">
              <RefreshCw :size="13" :class="{ spin: testingId === panel.id }" />
              {{ testingId === panel.id ? '检测中…' : '检测' }}
            </button>
            <button class="tp-ghost" type="button" @click="openEdit(panel)">编辑</button>
            <button
              class="tp-toggle" :class="{ on: panel.is_enabled }" type="button"
              role="switch" :aria-checked="panel.is_enabled"
              :aria-label="`${panel.name} ${panel.is_enabled ? '已启用，点击停用' : '已停用，点击启用'}`"
              :title="panel.is_enabled ? '点击停用：新订单不再分配给这台' : '点击启用：可以接新单'"
              :disabled="togglingId === panel.id" @click="toggleEnabled(panel)"
            >
              <i class="tp-toggle-track"><b class="tp-toggle-knob"></b></i>
              <span>{{ panel.is_enabled ? '已启用' : '已停用' }}</span>
            </button>
          </div>
        </article>
      </div>
    </template>

    <template v-else-if="activeTab === 'routes'">
      <div class="tp-toolbar">
        <p>
          两级路由：国家先落到<b>区域组</b>，再决定要不要点名<b>具体面板</b>。
          不点名时组内按负载自动挑机；点名后只用那一台，它停用或满了会让订单停在待配中转，不会偷换机器。
        </p>
        <button class="tp-ghost" type="button" :disabled="routesLoading" @click="loadRoutes">
          <RefreshCw :size="14" />{{ routesLoading ? '加载中…' : '刷新' }}
        </button>
      </div>

      <div class="tp-route-filter">
        <div class="tp-route-chips">
          <!-- 按大洲分：运营口中的"东南亚/北美"就是大洲，不是组代码 -->
          <button type="button" :class="{ active: !routeFilter }" @click="routeFilter = ''">
            全部 <b>{{ routes.length }}</b>
          </button>
          <button
            v-for="group in continentGroups" :key="group.key" type="button"
            :class="{ active: routeFilter === group.key }" @click="routeFilter = routeFilter === group.key ? '' : group.key"
          >{{ group.label }} <b>{{ group.items.length }}</b></button>
        </div>
        <input v-model.trim="routeKeyword" class="tp-route-search" placeholder="按国家代码筛选，如 VN" maxlength="3" />
      </div>

      <!-- 批量改映射：先按大洲整组勾上，再剔掉个别国家，最后一键指到某台面板 -->
      <section class="tp-bulk" :data-open="bulkOpen">
        <button class="tp-bulk-head" type="button" @click="bulkOpen = !bulkOpen">
          <Layers :size="15" />
          <b>批量改映射</b>
          <span v-if="bulkSelected.size" class="tp-bulk-count">已选 {{ bulkSelected.size }} 个国家</span>
          <span v-else>按大洲整组勾选，或逐个点选，然后一键指到指定面板</span>
          <em>{{ bulkOpen ? '收起' : '展开' }}</em>
        </button>

        <div v-if="bulkOpen" class="tp-bulk-body">
          <div class="tp-bulk-groups">
            <div v-for="group in continentGroups" :key="group.key" class="tp-bulk-group">
              <div class="tp-bulk-group-head">
                <b>{{ group.label }}</b>
                <button type="button" @click="selectContinent(group.key, true)">全选</button>
                <button type="button" @click="selectContinent(group.key, false)">清空</button>
              </div>
              <div class="tp-bulk-countries">
                <button
                  v-for="route in group.items" :key="route.country_code"
                  type="button"
                  class="tp-bulk-country"
                  :class="{ on: bulkSelected.has(route.country_code) }"
                  @click="toggleCountry(route.country_code)"
                >{{ route.country_code }}</button>
              </div>
            </div>
            <p v-if="!continentGroups.length" class="tp-empty">还没有国家映射记录。</p>
          </div>

          <div class="tp-bulk-actions">
            <label>
              <span>目标面板</span>
              <select v-model="bulkPanelId">
                <option value="">选择面板</option>
                <option v-for="panel in bulkPanelOptions" :key="panel.id" :value="String(panel.id)">
                  {{ panel.name }}（{{ panel.group_code }} 组）
                </option>
              </select>
            </label>
            <div class="tp-bulk-buttons">
              <button class="tp-primary" type="button" :disabled="bulkSaving || !bulkSelected.size || !bulkPanelId" @click="applyBulk">
                {{ bulkSaving ? '处理中…' : `指定这 ${bulkSelected.size} 个国家到该面板` }}
              </button>
              <button class="tp-ghost" type="button" :disabled="bulkSaving || !bulkSelected.size || !bulkPanelId" @click="clearBulkPinned">
                改为组内自动挑机
              </button>
              <button class="tp-ghost" type="button" :disabled="bulkSaving || !bulkSelected.size" @click="clearSelection">
                清空选择
              </button>
            </div>
            <p class="tp-bulk-hint">
              指定面板后只用那一台：它停用或满了，订单会停在待配中转，不会偷换机器。
              想恢复自动分配，用「改为组内自动挑机」。
            </p>
          </div>
        </div>
      </section>

      <p v-if="routesLoading" class="tp-empty">正在读取国家映射…</p>
      <p v-else-if="!filteredRoutes.length" class="tp-empty">没有符合条件国家。</p>
      <div v-else class="tp-table">
        <div class="tp-tr tp-th"><span>国家</span><span>走哪组</span><span>指定面板</span><span>状态</span><span>说明</span></div>
        <div v-for="route in filteredRoutes" :key="route.country_code" class="tp-tr">
          <span class="tp-country">{{ route.country_code }}</span>
          <span>
            <select
              :value="route.group_code" :disabled="routeSaving === route.country_code"
              @change="changeRoute(route, $event.target.value)"
            >
              <option v-for="group in groupOptions" :key="group" :value="group">{{ group }}</option>
            </select>
          </span>
          <span>
            <select
              :value="route.pinned_vps_id || ''" :disabled="routeSaving === route.country_code"
              @change="changePinnedPanel(route, $event.target.value)"
            >
              <option value="">自动（组内按负载）</option>
              <option v-for="panel in panelOptionsFor(route.group_code)" :key="panel.id" :value="panel.id">
                {{ panel.name }}{{ panel.is_enabled ? '' : '（已停用）' }}
              </option>
            </select>
            <small v-if="route.pinned_vps_id && route.pinned_vps_enabled === false" class="tp-route-warn">
              该面板已停用，此国家的新单会停在待配中转
            </small>
          </span>
          <span>{{ route.is_enabled ? '启用' : '停用' }}</span>
          <span class="tp-note">{{ route.note || '—' }}</span>
        </div>
      </div>
    </template>

    <template v-else-if="activeTab === 'provisions'">
      <div class="tp-toolbar">
        <p>付款后 IP 已买到、但中转没配完的订单。修好面板后在这里重试，不会重复买 IP。</p>
        <button class="tp-ghost" type="button" :disabled="provisionsLoading" @click="loadProvisions">
          <RefreshCw :size="14" />{{ provisionsLoading ? '加载中…' : '刷新' }}
        </button>
        <button
          v-if="provisions.length" class="tp-primary" type="button"
          :disabled="retryingAll || provisionsLoading" @click="retryAll"
        >{{ retryingAll ? '重试中…' : '重试全部（最多 5 单）' }}</button>
      </div>
      <p v-if="provisionsLoading" class="tp-empty">正在读取中转记录…</p>
      <p v-else-if="!provisions.length" class="tp-empty">没有待配中转的订单。</p>
      <div v-else class="tp-table wide">
        <div class="tp-tr tp-th"><span>订单</span><span>线路</span><span>面板</span><span>出口 IP</span><span>卡在哪一步</span><span>自动重试</span><span>原因</span><span>操作</span></div>
        <div v-for="item in provisions" :key="item.id" class="tp-tr">
          <span class="tp-country">{{ item.order_no || `#${item.order_id}` }}</span>
          <span>第 {{ item.line_index }} 条</span>
          <span>{{ item.vps_name || '—' }}<template v-if="item.inbound_port"> · {{ item.inbound_port }}</template></span>
          <span>{{ item.exit_ip || '—' }}</span>
          <span>
            <em class="tp-badge" :data-tone="PROVISION_TONE[item.status] || 'wait'">{{ PROVISION_LABELS[item.status] || item.status }}</em>
            <small class="tp-step">{{ item.last_error_step || '—' }}</small>
          </span>
          <span class="tp-note">{{ retryHint(item) }}</span>
          <span class="tp-note">{{ item.error_message || '—' }}</span>
          <span>
            <button
              v-if="item.status !== 'configured'" class="tp-primary small" type="button"
              :disabled="retryingId === item.order_id" @click="retry(item)"
            >{{ retryingId === item.order_id ? '处理中…' : '重试配置' }}</button>
            <span v-else class="tp-note">已交付</span>
          </span>
        </div>
      </div>
    </template>

    <template v-else>
      <TransitBackupPanel :panels="panels" />
    </template>

    <div v-if="dialogOpen" class="tp-dialog" role="dialog" aria-modal="true" aria-label="中转面板">
      <div class="tp-dialog-card">
        <header>
          <div>
            <h2>{{ editingId ? '编辑面板' : '添加中转面板' }}</h2>
            <p>地址要带面板路径；密码与 Token 只写不读，保存后不再显示。</p>
          </div>
          <button class="tp-close" type="button" aria-label="关闭" @click="dialogOpen = false"><X :size="18" /></button>
        </header>

        <div class="tp-form">
          <label>面板名称
            <input v-model="form.name" :disabled="Boolean(editingId)" placeholder="如 US-01 / HK-02" />
            <small v-if="editingId" class="tp-field-note">名称是唯一标识，创建后不可修改</small>
          </label>
          <label>区域组
            <select v-model="form.group_code">
              <option v-for="group in groupOptions" :key="group" :value="group">{{ group }}</option>
            </select>
          </label>
          <label class="span2">登录地址<input v-model="form.base_url" placeholder="https://1.2.3.4:54321/panelpath" /></label>
          <label>面板账号<input v-model="form.username" autocomplete="off" placeholder="admin" /></label>
          <label>面板密码
            <input
              v-model="form.password" type="password" autocomplete="new-password"
              :placeholder="editingId ? '留空表示不修改' : '面板登录密码'"
            />
          </label>
          <label class="span2">API Token（可选，填了优先用 Token）
            <input
              v-model="form.api_token" type="password" autocomplete="new-password"
              :placeholder="editingId ? '留空表示不修改' : '面板 设置 → 安全 → 创建 Token'"
            />
          </label>
          <label class="span2">客户连接地址<input v-model="form.connect_host" placeholder="客户实际连接的 IP 或域名" /></label>
          <label class="span2">reality 私钥（留空 = 每条入站自动生成）
            <input
              v-model="form.reality_private_key"
              :placeholder="editingId ? '留空表示不修改' : '不用填；除非要所有入站共用一把'"
            />
          </label>
          <label class="span2">reality 公钥（留空 = 自动推导）
            <input v-model="form.reality_public_key" placeholder="填了私钥可不填；客户链接里的 pbk" />
          </label>
          <label>shortId（留空 = 随机）
            <input
              v-model="form.reality_short_id"
              :placeholder="editingId ? '留空表示不修改' : '如 d816'"
            />
          </label>
          <label>fingerprint<input v-model="form.fingerprint" placeholder="random / chrome" /></label>
          <label>SNI<input v-model="form.sni" placeholder="yahoo.com" /></label>
          <label>dest<input v-model="form.dest" placeholder="yahoo.com:443" /></label>
          <label>起始端口<input v-model.number="form.port_start" type="number" min="1024" max="65535" /></label>
          <label>结束端口<input v-model.number="form.port_end" type="number" min="1024" max="65535" /></label>
          <label>单机承载上限<input v-model.number="form.max_inbounds" type="number" min="1" max="2000" /></label>
          <label class="check span2">
            <input v-model="form.is_enabled" type="checkbox" />启用（停用的面板不会被选来接新单）
          </label>
          <label class="span2">备注<input v-model="form.note" placeholder="如：洛杉矶，1Gbps，2026-11 新增" /></label>
        </div>

        <p v-if="formError" class="tp-error"><CircleAlert :size="14" />{{ formError }}</p>

        <footer>
          <button class="tp-ghost" type="button" @click="dialogOpen = false">取消</button>
          <button class="tp-primary" type="button" :disabled="saving" @click="submit">
            {{ saving ? '保存中…' : '保存' }}
          </button>
        </footer>
      </div>
    </div>
  </section>
</template>

<style scoped>
.tp-page{min-height:100vh;padding:28px 32px 48px;background:#f2f5f3;color:#20342d}
.tp-head{display:flex;align-items:flex-start;justify-content:space-between;gap:18px;margin-bottom:16px}
.tp-eyebrow{margin:0 0 6px;display:flex;align-items:center;gap:6px;color:#17856b;font-size:11px;font-weight:650;letter-spacing:.04em}
.tp-head h1{margin:0;font-size:22px;font-weight:680}
.tp-desc{max-width:660px;margin:8px 0 0;color:#5f7469;font-size:12px;line-height:1.7}
.tp-notice,.tp-error{display:flex;align-items:center;gap:7px;margin:10px 0;padding:9px 12px;border-radius:6px;font-size:12px}
.tp-notice{background:#e8f5ee;color:#176b58;border:1px solid #c6e4d5}
.tp-error{background:#fcecec;color:#a23232;border:1px solid #f2cfcf}
.tp-status{display:flex;align-items:flex-start;gap:9px;margin:12px 0 0;padding:11px 14px;border-radius:7px;font-size:12px;line-height:1.65}
.tp-status[data-tone="ok"]{background:#eef8f2;color:#176b58;border:1px solid #cde8da}
.tp-status[data-tone="warn"]{background:#fdf6e9;color:#8a5a13;border:1px solid #f0ddbc}
.tp-status[data-tone="bad"]{background:#fcecec;color:#a23232;border:1px solid #f2cfcf}
.tp-status strong{display:block;font-size:12px;font-weight:680}
.tp-status em{display:block;margin-top:2px;font-style:normal;font-size:11px;opacity:.85}
.tp-tabs{display:flex;align-items:center;gap:4px;margin:14px 0 16px;border-bottom:1px solid #dbe5e0}
.tp-tabs button{min-height:38px;padding:0 14px;border-bottom:2px solid transparent;color:#5f7469;font-size:12px;font-weight:650}
.tp-tabs button.active{color:#176b58;border-bottom-color:#17856b}
.tp-tabs-meta{margin-left:auto;color:#7c8f86;font-size:11px}
.tp-toolbar{display:flex;align-items:center;justify-content:space-between;gap:14px;margin-bottom:14px}
.tp-toolbar p{margin:0;color:#5f7469;font-size:12px}
.tp-toolbar code{padding:1px 5px;border-radius:4px;background:#e6efe9;color:#176b58;font-size:11px}
.tp-primary{display:inline-flex;align-items:center;gap:6px;min-height:34px;padding:0 13px;border-radius:5px;background:#17795f;color:#fff;font-size:12px;font-weight:650}
.tp-primary:disabled{opacity:.6;cursor:wait}
.tp-primary.small{min-height:28px;padding:0 10px;font-size:11px}
.tp-ghost{display:inline-flex;align-items:center;gap:6px;min-height:34px;padding:0 12px;border:1px solid #d3e0d9;border-radius:5px;background:#fff;color:#3f6353;font-size:12px;font-weight:600}
.tp-ghost:disabled{opacity:.6;cursor:wait}
.tp-empty{margin:26px 0;color:#7c8f86;font-size:12px}
.tp-cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(360px,1fr));gap:14px}
.tp-card{padding:16px 18px;border:1px solid #dbe5e0;border-radius:8px;background:#fff}
.tp-card.off{background:#fafbfa}
.tp-card-top{display:flex;align-items:flex-start;justify-content:space-between;gap:12px}
.tp-card h2{margin:0;display:flex;align-items:center;gap:8px;font-size:14px;font-weight:680}
.tp-group{padding:1px 6px;border-radius:4px;background:#e7f3ee;color:#17856b;font-size:10px;font-weight:650;text-transform:uppercase}
.tp-url{margin:5px 0 0;color:#7c8f86;font-size:11px;word-break:break-all}
.tp-state{padding:2px 8px;border-radius:99px;font-size:10px;font-weight:650;white-space:nowrap}
.tp-state[data-tone="ok"]{background:#e7f6ee;color:#176b58}
.tp-state[data-tone="off"]{background:#eef1ef;color:#7c8f86}
.tp-facts{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px 14px;margin:14px 0 0}
.tp-facts div{min-width:0}
.tp-facts dt{color:#7c8f86;font-size:10px}
.tp-facts dd{margin:2px 0 0;font-size:12px;font-weight:600;word-break:break-all}
.tp-test{display:flex;align-items:flex-start;gap:6px;margin:12px 0 0;padding:8px 10px;border-radius:5px;font-size:11px;line-height:1.6}
.tp-test[data-tone="ok"]{background:#eef8f2;color:#176b58}
.tp-test[data-tone="bad"]{background:#fcecec;color:#a23232}
.tp-route-filter{display:flex;align-items:center;gap:12px;margin:14px 0}
.tp-route-chips{display:flex;flex-wrap:wrap;gap:6px}
.tp-route-chips button{display:inline-flex;align-items:center;gap:6px;min-height:28px;padding:0 10px;border:1px solid #dfe8e3;border-radius:99px;background:#fff;color:#5f7469;font-size:11px;font-weight:600}
.tp-route-chips button b{font-size:10px;color:#93a49c}
.tp-route-chips button.active{border-color:#9fd3ba;background:#eaf7f0;color:#176b58}
/* 批量改映射：折叠区默认收起，避免把常用的一行行改映射挤出首屏 */
.tp-bulk{margin:0 0 14px;border:1px solid #dbe6e0;border-radius:8px;background:#fbfdfc;overflow:hidden}
.tp-bulk[data-open="true"]{border-color:#bfdccc}
.tp-bulk-head{display:flex;align-items:center;gap:9px;width:100%;padding:11px 14px;border:0;background:none;color:#2c4338;text-align:left;font-family:inherit;font-size:12px;cursor:pointer}
.tp-bulk-head b{font-size:12.5px}
.tp-bulk-head span{color:#7d8f87;font-size:11px;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.tp-bulk-head .tp-bulk-count{padding:2px 7px;border-radius:99px;background:#e7f4ee;color:#176b58;font-weight:650;flex:none}
.tp-bulk-head em{margin-left:auto;font-style:normal;color:#3c7f74;font-size:11px;white-space:nowrap}
.tp-bulk-body{display:grid;grid-template-columns:minmax(0,1fr) 292px;gap:16px;padding:0 14px 14px;border-top:1px solid #e7efeb}
.tp-bulk-groups{display:grid;gap:11px;padding-top:12px;align-content:start;max-height:340px;overflow:auto}
.tp-bulk-group{display:grid;gap:6px}
.tp-bulk-group-head{display:flex;align-items:center;gap:8px}
.tp-bulk-group-head b{font-size:11px;color:#3f5a4f}
.tp-bulk-group-head button{padding:1px 6px;border:1px solid #dbe6e0;border-radius:4px;background:#fff;color:#50746a;font-size:10px;font-family:inherit;cursor:pointer}
.tp-bulk-group-head button:hover{border-color:#9ec9b8;color:#176b58}
.tp-bulk-countries{display:flex;flex-wrap:wrap;gap:5px}
.tp-bulk-country{min-width:42px;padding:3px 7px;border:1px solid #dfe8e3;border-radius:5px;background:#fff;color:#5f7469;font-size:11px;font-weight:600;font-variant-numeric:tabular-nums;font-family:inherit;cursor:pointer;transition:border-color .14s,background .14s}
.tp-bulk-country:hover{border-color:#9ec9b8}
.tp-bulk-country.on{border-color:#227f70;background:#e9f7f1;color:#14584b;box-shadow:inset 0 0 0 1px #227f70}
.tp-bulk-actions{display:grid;gap:10px;align-content:start;padding-top:12px}
.tp-bulk-actions label{display:grid;gap:5px}
.tp-bulk-actions label>span{font-size:11px;color:#5f7469}
.tp-bulk-actions select{height:34px;padding:0 9px;border:1px solid #d6e1db;border-radius:6px;background:#fff;color:#22352e;font-family:inherit;font-size:12px}
.tp-bulk-buttons{display:grid;gap:7px}
.tp-bulk-buttons .tp-primary,.tp-bulk-buttons .tp-ghost{min-height:34px;justify-content:center}
.tp-bulk-hint{margin:0;color:#8a9a92;font-size:10px;line-height:1.6}
@media(max-width:900px){.tp-bulk-body{grid-template-columns:1fr}.tp-bulk-groups{max-height:none}}
.tp-route-chips button.active b{color:#176b58}
.tp-route-search{min-height:28px;width:120px;margin-left:auto;padding:0 9px;border:1px solid #d3e0d9;border-radius:5px;font-size:11px;text-transform:uppercase}
.tp-route-warn{display:block;margin-top:4px;color:#a23232;font-size:10px}
.tp-toggle{display:inline-flex;align-items:center;gap:7px;min-height:28px;padding:0 4px;background:none;font-size:11px;font-weight:600;color:#8a9b93}
.tp-toggle-track{position:relative;width:34px;height:19px;flex:none;border-radius:99px;background:#d6dfdb;transition:background .18s ease}
.tp-toggle-knob{position:absolute;top:2px;left:2px;width:15px;height:15px;border-radius:50%;background:#fff;box-shadow:0 1px 2px #0f2a1f33;transition:transform .18s ease}
.tp-toggle.on{color:#176b58}
.tp-toggle.on .tp-toggle-track{background:#1c8a6b}
.tp-toggle.on .tp-toggle-knob{transform:translateX(15px)}
.tp-toggle:disabled{opacity:.55;cursor:wait}
.tp-card-actions{display:flex;gap:8px;margin-top:14px;padding-top:12px;border-top:1px solid #edf2ef}
.tp-card-actions .tp-ghost{min-height:30px;padding:0 10px;font-size:11px}
.tp-ghost.danger{color:#a23232;border-color:#eccfcf}
.spin{animation:tp-spin 1s linear infinite}
@keyframes tp-spin{to{transform:rotate(360deg)}}
.tp-table{border:1px solid #dbe5e0;border-radius:8px;background:#fff;overflow:hidden}
.tp-tr{display:grid;grid-template-columns:110px 130px 190px 70px minmax(0,1fr);gap:12px;align-items:center;padding:10px 16px;border-top:1px solid #eef3f0;font-size:12px}
.tp-table.wide .tp-tr{grid-template-columns:150px 70px 140px 110px 130px 120px minmax(0,1fr) 110px}
.tp-tr:first-child{border-top:0}
.tp-th{background:#f7faf8;color:#7c8f86;font-size:10px;font-weight:650;letter-spacing:.04em}
.tp-country{font-weight:650}
.tp-note{color:#7c8f86;font-size:11px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.tp-step{display:block;margin-top:2px;color:#7c8f86;font-size:10px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.tp-tr select{min-height:30px;padding:0 8px;border:1px solid #d3e0d9;border-radius:5px;background:#fff;font-size:12px}
.tp-badge{padding:2px 7px;border-radius:99px;font-size:10px;font-style:normal;font-weight:650;white-space:nowrap}
.tp-badge[data-tone="ok"]{background:#e7f6ee;color:#176b58}
.tp-badge[data-tone="warn"]{background:#fdf2e2;color:#9a6415}
.tp-badge[data-tone="bad"]{background:#fcecec;color:#a23232}
.tp-badge[data-tone="wait"]{background:#eef1ef;color:#6d8077}
.tp-dialog{position:fixed;inset:0;z-index:60;display:grid;place-items:center;padding:24px;background:#10231d66;overflow:auto}
.tp-dialog-card{width:min(720px,100%);max-height:calc(100vh - 48px);overflow:auto;padding:20px 22px;border-radius:10px;background:#fff;box-shadow:0 18px 48px #0f2a1f2e}
.tp-dialog-card header{display:flex;align-items:flex-start;justify-content:space-between;gap:14px}
.tp-dialog-card h2{margin:0;font-size:16px;font-weight:680}
.tp-dialog-card header p{margin:6px 0 0;color:#7c8f86;font-size:11px}
.tp-close{width:32px;height:32px;display:grid;place-items:center;border-radius:5px;color:#5f7469}
.tp-form{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px 14px;margin:18px 0 6px}
.tp-form label{display:grid;gap:5px;color:#5f7469;font-size:11px;font-weight:600}
.tp-form input,.tp-form select{min-height:34px;padding:0 10px;border:1px solid #d3e0d9;border-radius:5px;background:#fff;color:#20342d;font-size:12px;font-weight:400}
.tp-form .span2{grid-column:span 2}
.tp-form .check{display:flex;align-items:center;gap:8px;font-weight:400}
.tp-form .check input{min-height:0;width:15px;height:15px}
.tp-form input:disabled{background:#f2f5f3;color:#7c8f86;cursor:not-allowed}
.tp-field-note{color:#93a49c;font-size:10px;font-weight:400}
.tp-dialog-card footer{display:flex;justify-content:flex-end;gap:10px;margin-top:16px;padding-top:14px;border-top:1px solid #edf2ef}
@media(max-width:900px){
  .tp-page{padding:22px 16px 40px}
  .tp-cards{grid-template-columns:1fr}
  .tp-tr{grid-template-columns:1fr 1fr}
  .tp-table.wide .tp-tr{grid-template-columns:1fr 1fr}
  .tp-th{display:none}
  .tp-form{grid-template-columns:1fr}
  .tp-form .span2{grid-column:span 1}
}
</style>
