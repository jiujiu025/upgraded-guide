<script setup>
// IP 资源池：客户买到 / 手动补录的每个 IP 都在这里，看得见来源、地区、号段、谁在用。
// 两件事都在这个页面完成：选中 IP 转发到某台面板生成入口；上游没有的号段自己录。
import { computed, onMounted, reactive, ref } from 'vue'
import {
  ArrowRight, CheckCircle2, CircleAlert, Copy, Layers, Plus, RefreshCw, Search,
  Square, SquareCheck, Tag, Upload, X,
} from 'lucide-vue-next'
import CountryFlag from '../components/CountryFlag.vue'
import TablePager from '../components/TablePager.vue'
import {
  assignIpAsset, bulkCreateIps, createManualIp, disableIpAsset, enableIpAsset,
  forwardIpAssets, getIpAssets, getIpPoolFacets, getIpPoolSummary, getTransitPanels,
  releaseIpAsset, setIpAssetNoteColor,
} from '../api'

const STATUS_LABELS = { idle: '空闲', reserved: '已占位', in_use: '使用中', disabled: '已停用', refund_hold: '退款待处置', release_check: '到期待核查' }
const STATUS_TONE = { idle: 'ok', reserved: 'warn', in_use: 'info', disabled: 'bad', refund_hold: 'warn', release_check: 'warn' }
const SOURCE_LABELS = { supplier: '上游采购', manual: '手动录入' }
// 标签色：与客户中心同一套取值（蓝黄绿紫），IP 台账上也有自己的标签，方便运营按用途分组
const NOTE_COLORS = [
  { value: 'blue', label: '蓝' },
  { value: 'amber', label: '黄' },
  { value: 'green', label: '绿' },
  { value: 'purple', label: '紫' },
]
const DAY = 86400000

function assetDate(value) {
  // 后端按 UTC 存储，返回的时间可能没有时区；按浏览器本地时间解析会提前禁用转发。
  const naive = typeof value === 'string' && /^\d{4}-\d{2}-\d{2}T[\d:.]+$/.test(value)
  return new Date(naive ? `${value}Z` : value)
}

// 到期紧急度：颜色只用来提示"要不要现在处理"，所以只分四档，临界值写在一处好调。
// ≤0 是已过期（必须立刻处理），≤3 天是催办，≤14 天是提前量，其余只是告知。
function expiryState(value) {
  if (!value) return null
  const time = assetDate(value).getTime()
  if (Number.isNaN(time)) return null
  const days = Math.ceil((time - Date.now()) / DAY)
  if (days <= 0) return { days: 0, tone: 'critical', text: '已过期' }
  if (days <= 3) return { days, tone: 'critical', text: `剩 ${days} 天` }
  if (days <= 14) return { days, tone: 'warn', text: `剩 ${days} 天` }
  return { days, tone: 'calm', text: `剩 ${days} 天` }
}

const summary = ref({ total: 0, idle: 0, in_use: 0, manual: 0, supplier: 0, forwarded: 0, countries: 0, segments: 0 })
const facets = ref({ countries: [], segments: [] })
const assets = ref([])
const total = ref(0)
const page = ref(1)
const pageSize = 50
const loading = ref(true)
const busy = ref(false)
const error = ref('')
const notice = ref('')

const emptyFilters = { status: '', source: '', country_code: '', segment: '', keyword: '', note_color: '' }
const filters = reactive({ ...emptyFilters })
const selected = ref(new Set())

const panels = ref([])
const forwardOpen = ref(false)
const forwardVpsId = ref('')
const forwarding = ref(false)
const forwardResult = ref(null)

const manualOpen = ref(false)
const manualMode = ref('single')
const manual = reactive({
  ip: '', port: 1080, username: '', password: '', country_code: '', city_name: '',
  ip_type: 'static_residential', note: '', text: '',
})
const savingManual = ref(false)

const assignOpen = ref(false)
const assignTarget = ref(null)
const assignForm = reactive({ customer_id: '', line_id: null, note: '' })

const selectedCount = computed(() => selected.value.size)
const needsReview = (asset) => ['refund_hold', 'release_check'].includes(asset.status)
const canForward = (asset) => !needsReview(asset) && asset.status !== 'disabled' && expiryState(asset.expires_at)?.days !== 0
const forwardable = computed(() => assets.value.filter(canForward))
const allChecked = computed(() => forwardable.value.length > 0 && forwardable.value.every((item) => selected.value.has(item.id)))
const pageCount = computed(() => Math.max(1, Math.ceil(total.value / pageSize)))

// 到期看板走服务端：summary 给的是全池口径（翻页不会变），点进去按 expiring_days 过滤，
// 之前的"只看本页"已经删掉——那会让运营以为只有几条临期。
const onlyDue = ref(false)
const dueCount = computed(() => summary.value.expiring_7 || 0)
const dueUrgent = computed(() => summary.value.expiring_3 || 0)
const visibleAssets = computed(() => assets.value)
// 标签色筛选条：只显示池子里真实有的颜色，避免四枚按钮里三枚是 0。
const colorFacets = computed(() => (facets.value.note_colors || []).filter((item) => item.count > 0))

function flash(message) {
  notice.value = message
  error.value = ''
}
function fail(message) {
  error.value = message
  notice.value = ''
}

let requestId = 0
async function load() {
  const current = ++requestId
  loading.value = true
  try {
    const params = { page: page.value, page_size: pageSize }
    for (const [key, value] of Object.entries(filters)) if (value) params[key] = value
    if (onlyDue.value) params.expiring_days = 7
    const [list, stats, facet, panelList] = await Promise.all([
      getIpAssets(params), getIpPoolSummary(), getIpPoolFacets(), getTransitPanels(),
    ])
    // 快速切换筛选时，旧列表不能覆盖刚打开的待处置队列。
    if (current !== requestId) return
    assets.value = list.data.items || []
    for (const item of assets.value) if (!canForward(item)) selected.value.delete(item.id)
    total.value = list.data.total || 0
    summary.value = stats.data
    facets.value = facet.data
    panels.value = (panelList.data || []).filter((item) => item.is_enabled)
  } catch (err) {
    if (current === requestId) {
      assets.value = []
      total.value = 0
      fail(err.userMessage || 'IP 资源池加载失败')
    }
  } finally {
    if (current === requestId) loading.value = false
  }
}

function resetPage() {
  page.value = 1
  load()
}

function showRefunds() {
  Object.assign(filters, emptyFilters, { status: 'refund_hold' })
  onlyDue.value = false
  selected.value.clear()
  resetPage()
}

function toggle(id) {
  const next = new Set(selected.value)
  if (next.has(id)) next.delete(id)
  else next.add(id)
  selected.value = next
}

function toggleAll() {
  if (allChecked.value) selected.value = new Set()
  else selected.value = new Set(forwardable.value.map((item) => item.id))
}

function openForward() {
  if (!selectedCount.value) return fail('先选中要转发的 IP')
  forwardResult.value = null
  forwardVpsId.value = panels.value[0] ? String(panels.value[0].id) : ''
  forwardOpen.value = true
}

async function submitForward() {
  if (!forwardVpsId.value) return fail('请选择一台中转面板')
  forwarding.value = true
  try {
    const { data } = await forwardIpAssets({
      asset_ids: [...selected.value], vps_id: Number(forwardVpsId.value),
    })
    forwardResult.value = data
    if (data.succeeded) flash(`已转发 ${data.succeeded} 条到 ${data.vps_name}`)
    else fail(data.results?.[0]?.error || '转发失败，请查看下方明细')
    selected.value = new Set()
    await load()
  } catch (err) {
    fail(err.userMessage || '转发失败')
  } finally {
    forwarding.value = false
  }
}

function openManual(mode) {
  manualMode.value = mode
  error.value = ''
  notice.value = ''
  manualOpen.value = true
}

async function submitManual() {
  savingManual.value = true
  try {
    if (manualMode.value === 'single') {
      await createManualIp({
        ip: manual.ip.trim(), port: Number(manual.port) || 0,
        username: manual.username || null, password: manual.password || null,
        country_code: manual.country_code || null, city_name: manual.city_name || null,
        ip_type: manual.ip_type, note: manual.note || null,
      })
      flash(`${manual.ip} 已录入资源池`)
      manual.ip = ''; manual.username = ''; manual.password = ''
    } else {
      const { data } = await bulkCreateIps({
        text: manual.text, country_code: manual.country_code || null,
        city_name: manual.city_name || null, ip_type: manual.ip_type, note: manual.note || null,
      })
      const skipped = data.skipped?.length || 0
      const bad = data.parse_errors?.length || 0
      // 成功与问题同时说清楚：批量导入最怕"导进去了多少、漏了哪些"说不明白
      flash(`批量录入：新增 ${data.created} 条${skipped ? `，跳过重复 ${skipped} 条` : ''}` +
        `${bad ? `，${bad} 行格式有误` : ''}`)
      if (bad) error.value = data.parse_errors.slice(0, 5).join('；')
    }
    await load()
    manualOpen.value = false
  } catch (err) {
    fail(err.userMessage || '录入失败')
  } finally {
    savingManual.value = false
  }
}

function openAssign(asset) {
  assignTarget.value = asset
  assignForm.customer_id = asset.customer_id ? String(asset.customer_id) : ''
  assignForm.line_id = asset.line_id
  assignForm.note = ''
  assignOpen.value = true
}

async function submitAssign() {
  if (!assignForm.customer_id) return fail('请填写客户 ID')
  try {
    await assignIpAsset(assignTarget.value.id, {
      customer_id: Number(assignForm.customer_id),
      line_id: assignForm.line_id || null,
      note: assignForm.note || null,
    })
    flash(`IP 已分配给客户 #${assignForm.customer_id}`)
    assignOpen.value = false
    await load()
  } catch (err) {
    fail(err.userMessage || '分配失败')
  }
}

async function toggleDisabled(asset) {
  try {
    if (asset.status === 'disabled') await enableIpAsset(asset.id)
    else await disableIpAsset(asset.id)
    await load()
  } catch (err) {
    fail(err.userMessage || '操作失败')
  }
}

async function release(asset) {
  if (busy.value) return
  const pending = needsReview(asset)
  const endpoint = asset.port ? `${asset.ip}:${asset.port}` : asset.ip
  if (pending && !window.confirm(`确认已核实 ${endpoint} 的上游及原连接均已停用？\n释放后，有效资源可重新分配，过期资源保持停用。此操作不会向上游退订。`)) return
  busy.value = true
  try {
    const { data } = await releaseIpAsset(asset.id, pending, asset.updated_at)
    flash(`${asset.ip} ${data.status === 'disabled' ? '已失效，保持停用' : '已释放回池'}`)
    if (page.value > 1 && assets.value.length === 1 && filters.status === asset.status) page.value--
    await load()
  } catch (err) {
    fail(err.userMessage || '释放失败')
  } finally {
    busy.value = false
  }
}

// 标签色：点备注上的小标签弹出色块，选完立刻提交。
// 只改颜色不动备注文字——备注是客户/运营写的内容，换个色不该连带改字。
const colorTarget = ref(null)
const colorSaving = ref(false)
function openColorPicker(item) {
  colorTarget.value = colorTarget.value && colorTarget.value.id === item.id ? null : { id: item.id }
}
async function applyNoteColor(item, color) {
  if (colorSaving.value) return
  if ((item.note_color || null) === color) {
    colorTarget.value = null
    return
  }
  colorSaving.value = true
  try {
    const { data } = await setIpAssetNoteColor(item.id, { note_color: color })
    item.note_color = data.note_color
    colorTarget.value = null
    // 颜色分布变了，刷新 facets 让筛选条的数量跟着更新
    const facet = await getIpPoolFacets()
    facets.value = facet.data
  } catch (err) {
    fail(err.userMessage || '标签色保存失败')
  } finally {
    colorSaving.value = false
  }
}

async function copyLink(link) {
  try {
    await navigator.clipboard.writeText(link)
    flash('链接已复制')
  } catch {
    flash('复制失败，请手动选中复制')
  }
}

function dateTime(value, withTime = true) {
  if (!value) return '—'
  const parsed = assetDate(value)
  if (Number.isNaN(parsed.getTime())) return '—'
  return parsed.toLocaleString('zh-CN', withTime
    ? { hour12: false }
    : { year: 'numeric', month: '2-digit', day: '2-digit' })
}

onMounted(load)
</script>

<template>
  <div class="ip-page">
    <header class="ip-header">
      <div>
        <h1>IP 资源池</h1>
        <p>客户购买与手动录入的 IP 台账：来源、地区、号段、使用者，以及转发到哪台面板</p>
      </div>
      <div class="ip-actions">
        <button class="ip-ghost" type="button" :disabled="loading" @click="load">
          <RefreshCw :size="14" :class="{ spinning: loading }" />刷新
        </button>
        <button class="ip-ghost" type="button" @click="openManual('bulk')">
          <Upload :size="14" />批量粘贴
        </button>
        <button class="ip-primary" type="button" @click="openManual('single')">
          <Plus :size="14" />手动录入
        </button>
      </div>
    </header>

    <section class="ip-stats">
      <div><span>池内总数</span><strong>{{ summary.total }}</strong><small>{{ summary.countries }} 个国家 · {{ summary.segments }} 个号段</small></div>
      <div><span>空闲可分配</span><strong>{{ summary.idle }}</strong><small>含手动补录的号段</small></div>
      <div><span>使用中</span><strong>{{ summary.in_use }}</strong><small>已分配给客户</small></div>
      <div><span>上游采购 / 手动</span><strong>{{ summary.supplier }} / {{ summary.manual }}</strong><small>来源构成</small></div>
      <div><span>已转发</span><strong>{{ summary.forwarded }}</strong><small>挂在中转面板上</small></div>
      <button type="button" class="ip-due ip-refunds" :data-tone="summary.refund_hold ? 'warn' : 'calm'"
        :aria-pressed="filters.status === 'refund_hold'" @click="showRefunds">
        <span>退款待处置</span>
        <strong>{{ summary.refund_hold || 0 }}</strong>
        <small>查看全部 <ArrowRight :size="12" /></small>
      </button>
      <button type="button" class="ip-due" :data-tone="dueCount ? (dueUrgent ? 'risk' : 'warn') : 'calm'"
        :title="dueCount ? '只看 7 天内到期与已过期的 IP（全池口径）' : '当前没有 7 天内到期的 IP'"
        @click="onlyDue = !onlyDue; resetPage()">
        <span>7 天内到期</span>
        <strong>{{ dueCount }}<i v-if="dueUrgent"> · 紧急 {{ dueUrgent }}</i></strong>
        <small>{{ onlyDue ? '已过滤 · 点此取消' : (dueCount ? '点此只看这些' : '无需处理') }}</small>
      </button>
    </section>

    <div v-if="colorTarget" class="ip-pop-backdrop" @click="colorTarget = null"></div>

    <p v-if="notice" class="ip-flash ok">{{ notice }}</p>
    <p v-if="error" class="ip-flash bad">{{ error }}</p>

    <section class="ip-filters">
      <label><span>状态</span>
        <select v-model="filters.status" @change="resetPage">
          <option value="">全部</option>
          <option v-for="(label, key) in STATUS_LABELS" :key="key" :value="key">{{ label }}</option>
        </select>
      </label>
      <label><span>来源</span>
        <select v-model="filters.source" @change="resetPage">
          <option value="">全部</option>
          <option v-for="(label, key) in SOURCE_LABELS" :key="key" :value="key">{{ label }}</option>
        </select>
      </label>
      <label><span>国家</span>
        <select v-model="filters.country_code" @change="resetPage">
          <option value="">全部</option>
          <option v-for="item in facets.countries" :key="item.code" :value="item.code">{{ item.name }}（{{ item.count }}）</option>
        </select>
      </label>
      <label><span>号段</span>
        <select v-model="filters.segment" @change="resetPage">
          <option value="">全部</option>
          <option v-for="item in facets.segments" :key="item.segment" :value="item.segment">{{ item.segment }}（{{ item.count }}）</option>
        </select>
      </label>
      <label class="grow"><span>搜索</span>
        <span class="ip-search"><Search :size="13" /><input v-model="filters.keyword" placeholder="IP / 城市 / 备注 / 上游单号" @keyup.enter="resetPage" /></span>
      </label>
    </section>

    <!-- 国家快筛：带旗帜的胶囊，比下拉框少一次展开；数量为 0 的国家不出现 -->
    <div v-if="facets.countries.length" class="ip-facet-bar" aria-label="按国家筛选">
      <span class="facet-label">国家</span>
      <button type="button" class="facet-chip" :class="{ on: !filters.country_code }" @click="filters.country_code = ''; resetPage()">全部</button>
      <button
        v-for="item in facets.countries"
        :key="item.code"
        type="button"
        class="facet-chip"
        :class="{ on: filters.country_code === item.code }"
        @click="filters.country_code = filters.country_code === item.code ? '' : item.code; resetPage()"
      ><CountryFlag :code="item.code" :size="16" />{{ item.name }}<i>{{ item.count }}</i></button>
      <span v-if="colorFacets.length" class="facet-divider"></span>
      <template v-if="colorFacets.length">
        <span class="facet-label">标签色</span>
        <button type="button" class="facet-chip" :class="{ on: !filters.note_color }" @click="filters.note_color = ''; resetPage()">全部</button>
        <button
          v-for="item in colorFacets"
          :key="item.value"
          type="button"
          class="facet-chip color-chip"
          :data-color="item.value"
          :class="{ on: filters.note_color === item.value }"
          @click="filters.note_color = filters.note_color === item.value ? '' : item.value; resetPage()"
        ><i class="chip-dot"></i>{{ (NOTE_COLORS.find((c) => c.value === item.value) || {}).label }}<i>{{ item.count }}</i></button>
      </template>
    </div>

    <div class="ip-toolbar">
      <button class="ip-check" type="button" :disabled="loading || !forwardable.length" @click="toggleAll">
        <component :is="allChecked ? SquareCheck : Square" :size="15" />{{ allChecked ? '取消全选' : '全选本页' }}
      </button>
      <span class="ip-hint">已选 {{ selectedCount }} 条 · 共 {{ total }} 条<template v-if="onlyDue || filters.note_color || filters.country_code"> · 已按条件过滤</template></span>
      <button class="ip-primary" type="button" :disabled="loading || !selectedCount" @click="openForward">
        <ArrowRight :size="14" />转发到面板
      </button>
    </div>

    <p v-if="loading" class="ip-empty">正在读取资源池…</p>
    <p v-else-if="!assets.length && filters.status === 'refund_hold'" class="ip-empty">当前筛选下没有退款待处置的 IP。</p>
    <p v-else-if="!assets.length" class="ip-empty">还没有 IP。上游采购成功后会自动入池；上游没有的号段可以用「手动录入」补。</p>
    <div v-else class="ip-table">
      <div class="ip-tr ip-th">
        <span></span><span>IP / 端口</span><span>来源</span><span>备注</span><span>国家 / 城市</span><span>状态</span>
        <span>使用方</span><span>到期</span><span>转发入口</span><span>操作</span>
      </div>
      <div v-for="item in visibleAssets" :key="item.id" class="ip-tr" :data-state="expiryState(item.expires_at)?.tone">
        <span>
          <button class="ip-check" type="button" :disabled="!canForward(item)" :aria-label="`选择 ${item.ip}`" @click="toggle(item.id)">
            <component :is="selected.has(item.id) ? SquareCheck : Square" :size="15" />
          </button>
        </span>
        <span class="ip-ident">
          <b>{{ item.ip }}<i v-if="item.port">:{{ item.port }}</i></b>
          <em class="ip-meta">{{ item.segment || '未标号段' }}<template v-if="item.ip_type_label"> · {{ item.ip_type_label }}</template></em>
        </span>
        <span class="ip-origin">
          <em class="ip-badge" :data-tone="item.source === 'manual' ? 'tag' : 'plain'">{{ item.source_label }}</em>
          <em v-if="item.source_ref" class="ip-tag" :class="{ 'ip-reference': needsReview(item) }" :title="item.source_ref">{{ item.source_ref }}</em>
        </span>
        <!-- 备注：客户/运营自己写的用途说明，有标签色就带上色点，和客户中心的约定一致 -->
        <span class="ip-remark">
          <button
            type="button"
            class="ip-note-btn"
            :class="{ empty: !item.note && !item.note_color }"
            :data-color="item.note_color || undefined"
            :title="item.note ? `${item.note}（点击设置标签色）` : '点击设置标签色'"
            @click.stop="openColorPicker(item)"
          >
            <i v-if="item.note_color" class="ip-note-dot"></i>
            <template v-if="item.note">{{ item.note }}</template>
            <template v-else><Tag :size="11" />加标签</template>
          </button>
          <div v-if="colorTarget && colorTarget.id === item.id" class="ip-color-pop" @click.stop>
            <button
              v-for="color in NOTE_COLORS"
              :key="color.value"
              type="button"
              class="ip-swatch"
              :data-color="color.value"
              :class="{ on: item.note_color === color.value }"
              :aria-label="`${color.label}色标签`"
              @click="applyNoteColor(item, color.value)"
            ></button>
            <button type="button" class="ip-swatch none" :class="{ on: !item.note_color }" aria-label="清除标签色" @click="applyNoteColor(item, null)">×</button>
          </div>
        </span>
        <span class="ip-region">
          <CountryFlag :code="item.country_code" :size="20" />
          <span><b>{{ item.country_name || item.country_code || '未知' }}</b><small>{{ item.city_name || '—' }}</small></span>
        </span>
        <span>
          <em class="ip-badge" :data-tone="STATUS_TONE[item.status] || 'info'">{{ STATUS_LABELS[item.status] || item.status }}</em>
        </span>
        <span><b>{{ item.customer_name || '—' }}</b>
          <small v-if="needsReview(item) && item.order_id">订单 #{{ item.order_id }}</small>
          <small v-if="item.line_id">线路 #{{ item.line_id }}</small>
          <small v-else-if="needsReview(item) && item.last_line_id">原线路 #{{ item.last_line_id }}</small>
          <small v-else-if="item.customer_id">客户 #{{ item.customer_id }}</small>
          <small v-else>未分配</small>
        </span>
        <span v-if="expiryState(item.expires_at)" class="ip-expiry" :data-tone="expiryState(item.expires_at).tone">
          <b><i class="ip-dot"></i>{{ expiryState(item.expires_at).text }}</b>
          <small>{{ dateTime(item.expires_at, false) }} 到期</small>
        </span>
        <span v-else class="ip-muted">不限期</span>
        <span v-if="item.forward" class="ip-forward">
          <b>{{ item.forward.vps_name }}<i>:{{ item.forward.inbound_port }}</i></b>
          <button v-if="item.forward.node_link && canForward(item)" class="ip-link" type="button" @click="copyLink(item.forward.node_link)">
            <Copy :size="12" />复制链接
          </button>
        </span>
        <span v-else class="ip-muted">未转发</span>
        <span class="ip-ops">
          <button v-if="!item.customer_id && item.status === 'idle'" class="ip-mini ip-mini--accent" type="button" @click="openAssign(item)">分配</button>
          <button v-if="item.status === 'in_use' || needsReview(item)" class="ip-mini" type="button" :disabled="busy" @click="release(item)">
            {{ needsReview(item) ? '核实并释放' : '释放' }}
          </button>
          <button v-if="['idle','disabled'].includes(item.status)" class="ip-mini" type="button" @click="toggleDisabled(item)">{{ item.status === 'disabled' ? '启用' : '停用' }}</button>
        </span>
      </div>
    </div>
    <p v-if="onlyDue && !visibleAssets.length" class="ip-empty">本页没有 7 天内到期的 IP。翻下一页或取消过滤。</p>

    <!-- 统一翻页条：IP 多的时候只有上一页/下一页要点几十次 -->
    <TablePager
      v-if="total"
      :page="page"
      :total="total"
      :page-size="pageSize"
      :count="visibleAssets.length"
      unit="个 IP"
      @change="(next) => { page = next; load() }"
    />

    <div v-if="forwardOpen" class="ip-dialog" role="dialog" aria-modal="true" aria-label="转发到面板">
      <div class="ip-card">
        <header><div><h2>转发 {{ selectedCount }} 个 IP</h2><p>选中 IP 作为 socks 出口，在中转面板上建入站、出站与路由，生成客户可用链接。</p></div>
          <button class="ip-icon" type="button" aria-label="关闭" @click="forwardOpen = false"><X :size="16" /></button></header>
        <label class="field"><span>目标面板</span>
          <select v-model="forwardVpsId">
            <option value="">请选择</option>
            <option v-for="panel in panels" :key="panel.id" :value="String(panel.id)">{{ panel.name }}（{{ panel.group_code }} · {{ panel.connect_host }}）</option>
          </select>
        </label>
        <p class="ip-note">每转发一条会改一次 Xray 模板并重启，同机客户瞬断 1-3 秒；批量请挑空闲时段。</p>
        <div v-if="forwardResult" class="ip-result">
          <p><CheckCircle2 :size="14" />成功 {{ forwardResult.succeeded }} 条，失败 {{ forwardResult.failed }} 条</p>
          <div v-for="row in forwardResult.results" :key="row.asset_id" class="ip-result-row">
            <b>{{ row.ip || `#${row.asset_id}` }}</b>
            <span v-if="row.ok">已配置</span>
            <span v-else class="bad"><CircleAlert :size="12" />{{ row.error }}</span>
          </div>
        </div>
        <footer>
          <button class="ip-ghost" type="button" @click="forwardOpen = false">{{ busy ? '关闭' : '取消' }}</button>
          <button class="ip-primary" type="button" :disabled="forwarding || !forwardVpsId" @click="submitForward">
            <Layers :size="14" />{{ forwarding ? '转发中…' : '开始转发' }}
          </button>
        </footer>
      </div>
    </div>

    <div v-if="manualOpen" class="ip-dialog" role="dialog" aria-modal="true" aria-label="录入 IP">
      <div class="ip-card">
        <header><div><h2>{{ manualMode === 'single' ? '手动录入 IP' : '批量粘贴 IP' }}</h2>
          <p>只收静态住宅类：上游没有的号段自己补，录入后在资源池里选中即可转发或分配。</p></div>
          <button class="ip-icon" type="button" aria-label="关闭" @click="manualOpen = false"><X :size="16" /></button></header>
        <div class="ip-grid">
          <label class="field"><span>地区（国家代码）</span><input v-model="manual.country_code" placeholder="US" maxlength="10" /></label>
          <label class="field"><span>城市</span><input v-model="manual.city_name" placeholder="洛杉矶" /></label>
          <label class="field"><span>IP 类型</span>
            <select v-model="manual.ip_type">
              <option value="static_residential">静态住宅</option>
              <option value="native">原生住宅</option>
              <option value="datacenter">机房</option>
            </select>
          </label>
          <label class="field"><span>备注</span><input v-model="manual.note" placeholder="例如：客户指定号段" /></label>
        </div>
        <template v-if="manualMode === 'single'">
          <div class="ip-grid">
            <label class="field"><span>IP</span><input v-model="manual.ip" placeholder="203.0.113.7" /></label>
            <label class="field"><span>端口</span><input v-model.number="manual.port" type="number" min="0" max="65535" /></label>
            <label class="field"><span>socks 用户名</span><input v-model="manual.username" autocomplete="off" /></label>
            <label class="field"><span>socks 密码</span><input v-model="manual.password" type="password" autocomplete="new-password" /></label>
          </div>
        </template>
        <label v-else class="field"><span>粘贴内容（一行一条：ip:端口:用户名:密码）</span>
          <textarea v-model="manual.text" rows="10" placeholder="203.0.113.7:1080:user1:pass1&#10;203.0.113.8:1080:user2:pass2&#10;203.0.113.9"></textarea>
        </label>
        <footer>
          <button class="ip-ghost" type="button" @click="manualOpen = false">取消</button>
          <button class="ip-primary" type="button" :disabled="savingManual" @click="submitManual">
            {{ savingManual ? '保存中…' : '保存到资源池' }}
          </button>
        </footer>
      </div>
    </div>

    <div v-if="assignOpen" class="ip-dialog" role="dialog" aria-modal="true" aria-label="分配 IP">
      <div class="ip-card">
        <header><div><h2>分配 {{ assignTarget?.ip }}</h2><p>只标台账归属，不改客户线路；线路走交付流程。</p></div>
          <button class="ip-icon" type="button" aria-label="关闭" @click="assignOpen = false"><X :size="16" /></button></header>
        <div class="ip-grid">
          <label class="field"><span>客户 ID</span><input v-model="assignForm.customer_id" placeholder="例如 128" /></label>
          <label class="field"><span>线路 ID（可选）</span><input v-model="assignForm.line_id" type="number" min="1" /></label>
        </div>
        <label class="field"><span>备注</span><input v-model="assignForm.note" placeholder="可选" /></label>
        <footer>
          <button class="ip-ghost" type="button" @click="assignOpen = false">取消</button>
          <button class="ip-primary" type="button" @click="submitAssign">确认分配</button>
        </footer>
      </div>
    </div>
  </div>
</template>

<style scoped>
.ip-page{padding:22px 26px;max-width:1680px}
.ip-header{display:flex;align-items:flex-start;justify-content:space-between;gap:18px;margin-bottom:14px}
.ip-header h1{font-size:19px;margin:0}
.ip-header p{font-size:12px;color:#6d7f79;margin:4px 0 0}
.ip-actions{display:flex;gap:8px}
.ip-ghost,.ip-primary{display:inline-flex;align-items:center;gap:6px;min-height:34px;padding:0 11px;border-radius:5px;font-size:12px;font-weight:600}
.ip-ghost{border:1px solid #ccdad5;background:#fff;color:#2c5850}
.ip-primary{background:#227f70;color:#fff}
.ip-primary:disabled,.ip-ghost:disabled{opacity:.5;cursor:not-allowed}
.ip-stats{display:grid;grid-template-columns:repeat(5,1fr) auto auto;border:1px solid #d8e2df;border-radius:6px;background:#f9fbfa;margin-bottom:12px}
.ip-stats>div{padding:13px 15px;border-right:1px solid #e2e9e6;display:grid;gap:3px}
.ip-stats>div:last-of-type{border-right:1px solid #e2e9e6}
.ip-stats span{font-size:10px;color:#74857f}
.ip-stats strong{font-size:20px;font-variant-numeric:tabular-nums}
.ip-stats small{font-size:10px;color:#8a9793}
/* 到期看板：把「要不要现在动手」放在统计条最右端，颜色随剩余量自己变 */
.ip-due{display:grid;gap:3px;min-width:170px;padding:13px 15px;border:0;border-left:1px solid #e2e9e6;background:#f4f8f6;text-align:left;border-radius:0 6px 6px 0;transition:background .16s}
.ip-due span{font-size:10px;color:#74857f}
.ip-due strong{font-size:20px;color:#3f5f57;font-variant-numeric:tabular-nums}
.ip-due strong i{font-style:normal;font-size:11px;font-weight:600}
.ip-due small{font-size:10px;color:#8a9793}
.ip-due:hover{background:#eaf2ef}
.ip-due[data-tone="warn"]{background:#fffcf3;border-left-color:#efdcb4}
.ip-due[data-tone="warn"] strong{color:#8a5f14}
.ip-due[data-tone="warn"] small{color:#9a7a55}
.ip-due[data-tone="risk"]{background:#fff7f5;border-left-color:#f0cfc6}
.ip-due[data-tone="risk"] strong{color:#a8341f}
.ip-due[data-tone="risk"] small{color:#a8725f}
.ip-due[data-tone="risk"]:hover{background:#fdeeea}
.ip-refunds{min-width:118px;border-radius:0}
.ip-refunds small{display:flex;align-items:center;gap:4px}
.ip-refunds[aria-pressed="true"]{box-shadow:inset 0 -2px #227f70}
.ip-check:disabled{cursor:not-allowed;opacity:.4}
.ip-flash{margin:0 0 10px;padding:9px 11px;border-radius:5px;font-size:12px}
.ip-flash.ok{background:#e8f5ef;color:#1f6b55}
.ip-flash.bad{background:#fbe9e5;color:#8d3d31}
.ip-filters{display:grid;grid-template-columns:repeat(4,minmax(120px,160px)) minmax(180px,1fr);gap:9px;margin-bottom:10px}
.ip-filters label{display:grid;gap:4px;font-size:10px;color:#71847e}
.ip-filters label.grow{min-width:0}
.ip-filters select,.ip-filters input{height:33px;border:1px solid #cbd9d4;border-radius:5px;background:#fff;padding:0 8px;font-size:12px}
.ip-search{display:flex;align-items:center;gap:6px;height:33px;padding:0 8px;border:1px solid #cbd9d4;border-radius:5px;background:#fff}
.ip-search input{border:0;height:auto;padding:0;flex:1;min-width:0}
.ip-toolbar{display:flex;align-items:center;gap:12px;margin-bottom:8px}
.ip-hint{font-size:11px;color:#71847e}
.ip-check{display:inline-flex;align-items:center;gap:6px;font-size:11px;color:#2c5850;background:none;border:0;padding:0}
.ip-empty{min-height:120px;display:grid;place-content:center;color:#7b8d87;font-size:12px;border:1px dashed #d5e0dc;border-radius:6px}
/* 列表：中性灰负责"读"，彩色只挂在状态、归属、到期、动作四类需要决策的字段上 */
.ip-table{border:1px solid #dde6e3;border-radius:6px;overflow:hidden}
.ip-tr{display:grid;grid-template-columns:34px minmax(140px,1.15fr) 100px minmax(96px,.85fr) minmax(104px,.85fr) 88px minmax(96px,.8fr) 112px 124px 128px;align-items:center;gap:10px;padding:0 12px;min-height:56px;border-top:1px solid #e5ebe8;font-size:12px;background:#fff}
.ip-tr:first-child{border-top:0}
.ip-tr:not(.ip-th):hover{background:#f7fbf9}
.ip-tr:has(.ip-color-pop){position:relative;z-index:26}
.ip-th{min-height:36px;background:#eef4f2;color:#6f817b;font-size:10px}
.ip-tr b{display:block;font-weight:600;color:#172522;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.ip-tr b i{font-style:normal;font-weight:500;color:#83918c;font-size:11px}
.ip-tr small{display:block;font-size:10px;color:#83918c;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.ip-ident b{font-size:12.5px;letter-spacing:.01em;font-variant-numeric:tabular-nums}
.ip-meta{display:block;margin-top:2px;font-size:10px;font-style:normal;color:#7e8f8a;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.ip-origin{display:grid;gap:3px;justify-items:start;min-width:0}
.ip-tag{max-width:100%;padding:2px 6px;border-radius:4px;background:#fff3cd;color:#8a5a17;font-size:10px;font-style:normal;font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.ip-reference{white-space:normal;overflow-wrap:anywhere}
.ip-clip{color:#9a6a2c}
.ip-badge{padding:2px 7px;border-radius:99px;font-size:10px;font-style:normal;font-weight:600;background:#e8efed;color:#4f665f;white-space:nowrap}
.ip-badge[data-tone="ok"]{background:#e0f2ea;color:#1f6b55}
.ip-badge[data-tone="warn"]{background:#fdf0d8;color:#85601c}
.ip-badge[data-tone="info"]{background:#e3eef5;color:#2a5f78}
.ip-badge[data-tone="bad"]{background:#f8e6e2;color:#8d3d31}
.ip-badge[data-tone="plain"]{background:#f0f4f3;color:#5d716b}
.ip-badge[data-tone="tag"]{background:#fff3cd;color:#8a5a17}
/* 到期：色块只放在 6px 圆点上，文字保持深色，红点突出但不刺眼 */
.ip-expiry b{display:flex;align-items:center;gap:5px;font-variant-numeric:tabular-nums}
.ip-dot{width:6px;height:6px;border-radius:50%;background:#a9b6b1;flex:none}
.ip-expiry[data-tone="critical"] b{color:#a8341f}
.ip-expiry[data-tone="critical"] .ip-dot{background:#e0523f}
.ip-expiry[data-tone="warn"] .ip-dot{background:#e2a03a}
.ip-expiry[data-tone="warn"] b{color:#8a5f14}
.ip-expiry[data-tone="calm"] b{color:#52655f}
.ip-expiry[data-tone="calm"] .ip-dot{background:#5aa593}
.ip-tr[data-state="critical"]{box-shadow:inset 2px 0 0 #e0523f}
.ip-muted{color:#97a5a0;font-size:11px}
/* 国家列：旗帜 + 名称/城市上下排。旗帜是关键识别物，所以固定 20px 不给它缩。 */
.ip-region{display:flex;align-items:center;gap:8px;min-width:0}
.ip-region>span{display:grid;min-width:0}
.ip-region b{font-size:12px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
/* 备注：有内容才上色，没内容是灰色提示，和客户中心的备注标签同一套观感 */
.ip-remark{min-width:0}
.ip-note-tag{display:inline-flex;align-items:center;gap:5px;max-width:100%;padding:3px 8px;border-radius:4px;background:#f0f4f3;color:#4a6159;font-size:11px;font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.ip-note-tag[data-color="blue"]{background:#e8f1fb;color:#1d4f80;border-left:2px solid #3d84b8}
.ip-note-tag[data-color="amber"]{background:#fdf3dd;color:#7d5410;border-left:2px solid #d99a2b}
.ip-note-tag[data-color="green"]{background:#e4f4ec;color:#1a6249;border-left:2px solid #3f9788}
.ip-note-tag[data-color="purple"]{background:#f0edfb;color:#4b3fa8;border-left:2px solid #7c6bd6}
.ip-note-dot{width:6px;height:6px;border-radius:50%;flex:none;background:#9fb0ab}
.ip-note-tag[data-color="blue"] .ip-note-dot{background:#3d84b8}
.ip-note-tag[data-color="amber"] .ip-note-dot{background:#d99a2b}
.ip-note-tag[data-color="green"] .ip-note-dot{background:#3f9788}
.ip-note-tag[data-color="purple"] .ip-note-dot{background:#7c6bd6}
.ip-note-empty{font-size:11px;color:#aab6b1}
/* 备注按钮：有颜色就是彩色标签，没颜色是虚线可点提示；弹层自己算定位太脆，
   用 absolute 挂在单元格内即可（表格 overflow 在 tr 上，弹层不会被裁）。 */
.ip-remark{position:relative}
.ip-note-btn{display:inline-flex;align-items:center;gap:5px;max-width:100%;padding:3px 8px;border:1px solid transparent;border-radius:4px;background:#f0f4f3;color:#4a6159;font-size:11px;font-weight:600;font-family:inherit;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;cursor:pointer}
.ip-note-btn.empty{border-style:dashed;border-color:#cbd9d4;background:transparent;color:#9aa8a3;font-weight:400}
.ip-note-btn:hover{border-color:#7fc4b5;background:#f4faf7;color:#155c50}
.ip-note-btn:not(.empty)[data-color="blue"]{background:#e8f1fb;color:#1d4f80;border-left:2px solid #3d84b8;border-radius:3px 4px 4px 3px}
.ip-note-btn:not(.empty)[data-color="amber"]{background:#fdf3dd;color:#7d5410;border-left:2px solid #d99a2b;border-radius:3px 4px 4px 3px}
.ip-note-btn:not(.empty)[data-color="green"]{background:#e4f4ec;color:#1a6249;border-left:2px solid #3f9788;border-radius:3px 4px 4px 3px}
.ip-note-btn:not(.empty)[data-color="purple"]{background:#f0edfb;color:#4b3fa8;border-left:2px solid #7c6bd6;border-radius:3px 4px 4px 3px}
.ip-pop-backdrop{position:fixed;inset:0;z-index:25;background:transparent}
.ip-color-pop{position:absolute;left:0;top:calc(100% + 6px);z-index:30;display:flex;align-items:center;gap:6px;padding:7px 9px;border:1px solid #d8e2de;border-radius:6px;background:#fff;box-shadow:0 10px 26px #1725221f}
.ip-swatch{width:18px;height:18px;border-radius:50%;border:2px solid transparent;background:#dfe7e4;cursor:pointer;box-shadow:inset 0 0 0 1px #ffffff80}
.ip-swatch[data-color="blue"]{background:#3d84b8}
.ip-swatch[data-color="amber"]{background:#d99a2b}
.ip-swatch[data-color="green"]{background:#3f9788}
.ip-swatch[data-color="purple"]{background:#7c6bd6}
.ip-swatch.on{border-color:#172522;box-shadow:0 0 0 2px #fff,0 0 0 3px #172522}
.ip-swatch.none{display:grid;place-items:center;background:#f2f6f4;color:#7a8a85;font-size:11px;line-height:1}
.ip-swatch.none.on{border-color:#172522}
/* 国家 / 标签色快筛条：比下拉框少一次展开，旗帜本身也是识别物 */
.ip-facet-bar{display:flex;align-items:center;gap:6px;flex-wrap:wrap;margin:0 0 10px}
.ip-facet-bar .facet-label{font-size:10px;color:#71847e;margin-right:2px}
.ip-facet-divider{width:1px;height:18px;background:#dbe4e1;margin:0 6px}
.facet-chip{display:inline-flex;align-items:center;gap:5px;height:28px;padding:0 10px;border:1px solid #d3ded9;border-radius:99px;background:#fff;color:#54685f;font-size:11px;font-weight:600;font-family:inherit;cursor:pointer;transition:border-color .14s,background .14s}
.facet-chip:hover{border-color:#9ec9b8}
.facet-chip.on{border-color:#227f70;background:#f2faf7;color:#14584b}
.facet-chip>i{font-style:normal;font-size:10px;color:#93a29d;font-weight:500}
.facet-chip.on>i{color:#3c8074}
.color-chip .chip-dot{width:7px;height:7px;border-radius:50%;background:#b6c2bd;font-style:normal}
.color-chip[data-color="blue"] .chip-dot{background:#3d84b8}
.color-chip[data-color="amber"] .chip-dot{background:#d99a2b}
.color-chip[data-color="green"] .chip-dot{background:#3f9788}
.color-chip[data-color="purple"] .chip-dot{background:#7c6bd6}
.ip-note{color:#83918c;font-size:11px}
.ip-forward b{display:flex;align-items:baseline;gap:0;min-width:0}
.ip-forward b i{flex:none}
.ip-link{display:inline-flex;align-items:center;gap:4px;margin-top:2px;font-size:10px;color:#227f70;background:none;border:0;padding:0}
.ip-link:hover{color:#0f5c50;text-decoration:underline}
.ip-ops{display:flex;gap:6px;flex-wrap:wrap}
.ip-mini{font-size:11px;padding:3px 8px;border:1px solid #ccdad5;border-radius:4px;background:#fff;color:#2c5850;transition:border-color .15s,color .15s}
.ip-mini:hover{border-color:#227f70;color:#155c50}
.ip-mini--accent{border-color:#7fc4b5;color:#155c50;background:#f2faf7;font-weight:600}
.ip-pager{display:flex;align-items:center;justify-content:center;gap:10px;margin-top:12px;font-size:11px;color:#6f817b}
.ip-dialog{position:fixed;inset:0;background:rgba(18,32,28,.42);display:grid;place-items:center;padding:20px;z-index:60}
.ip-card{width:min(720px,100%);max-height:88vh;overflow:auto;background:#fff;border-radius:8px;padding:18px 20px;display:grid;gap:12px}
.ip-card header{display:flex;align-items:flex-start;justify-content:space-between;gap:12px}
.ip-card h2{font-size:15px;margin:0}
.ip-card header p{font-size:11px;color:#6d7f79;margin:4px 0 0}
.ip-icon{border:0;background:none;color:#5d716b}
.ip-grid{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.field{display:grid;gap:4px;font-size:10px;color:#71847e}
.field input,.field select,.field textarea{border:1px solid #cbd9d4;border-radius:5px;background:#fff;padding:7px 8px;font-size:12px;color:#1f332e}
.ip-card footer{display:flex;justify-content:flex-end;gap:8px;padding-top:4px}
.ip-result{border:1px solid #e0e9e6;border-radius:6px;padding:10px;font-size:11px;display:grid;gap:5px;background:#fafcfb}
.ip-result p{display:flex;align-items:center;gap:6px;margin:0 0 4px;color:#1f6b55}
.ip-result-row{display:flex;justify-content:space-between;gap:10px}
.ip-result-row .bad{display:inline-flex;align-items:center;gap:4px;color:#8d3d31}
.spinning{animation:spin .8s linear infinite}
@keyframes spin{to{transform:rotate(360deg)}}
@media(max-width:1440px){.ip-tr{grid-template-columns:34px minmax(132px,1.1fr) 92px minmax(88px,.8fr) minmax(96px,.8fr) 80px minmax(90px,.75fr) 104px 112px 118px;gap:8px}}
@media(max-width:1280px){.ip-tr{grid-template-columns:34px minmax(124px,1.1fr) 84px minmax(80px,.8fr) minmax(88px,.8fr) 72px minmax(84px,.7fr) 98px 104px 110px;gap:7px;padding:0 10px}.ip-filters{grid-template-columns:repeat(2,1fr)}}
/* 窄屏：整行变卡片，每个字段前用 data-label 补标题，避免只剩数字看不出是什么 */
@media(max-width:1080px){
  .ip-table{border:0;overflow:visible}
  .ip-tr{grid-template-columns:1fr 1fr;min-height:0;padding:12px;border:1px solid #dde6e3;border-radius:6px;margin-bottom:8px;gap:8px 12px;box-shadow:none}
  .ip-tr:first-child{border-top:1px solid #dde6e3}
  .ip-tr[data-state="critical"]{box-shadow:inset 2px 0 0 #e0523f}
  .ip-th{display:none}
  .ip-tr>span{min-width:0}
}
@media(max-width:900px){.ip-stats{grid-template-columns:1fr 1fr}.ip-stats>div{border-bottom:1px solid #e2e9e6}.ip-due{grid-column:1/-1;border-radius:0 0 6px 6px;border-left:0;border-top:1px solid #e2e9e6}.ip-grid{grid-template-columns:1fr}}
</style>
