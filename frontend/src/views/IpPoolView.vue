<script setup>
// IP 资源池：客户买到 / 手动补录的每个 IP 都在这里，看得见来源、地区、号段、谁在用。
// 两件事都在这个页面完成：选中 IP 转发到某台面板生成入口；上游没有的号段自己录。
import { computed, onMounted, reactive, ref } from 'vue'
import {
  ArrowRight, CheckCircle2, CircleAlert, Copy, Layers, Plus, RefreshCw, Search,
  Square, SquareCheck, Upload, X,
} from 'lucide-vue-next'
import {
  assignIpAsset, bulkCreateIps, createManualIp, disableIpAsset, enableIpAsset,
  forwardIpAssets, getIpAssets, getIpPoolFacets, getIpPoolSummary, getTransitPanels,
  releaseIpAsset,
} from '../api'

const STATUS_LABELS = { idle: '空闲', reserved: '已占位', in_use: '使用中', disabled: '已停用' }
const STATUS_TONE = { idle: 'ok', reserved: 'warn', in_use: 'info', disabled: 'bad' }
const SOURCE_LABELS = { supplier: '上游采购', manual: '手动录入' }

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

const filters = reactive({ status: '', source: '', country_code: '', segment: '', keyword: '' })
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
const allChecked = computed(() => assets.value.length > 0 && assets.value.every((item) => selected.value.has(item.id)))
const pageCount = computed(() => Math.max(1, Math.ceil(total.value / pageSize)))

function flash(message) {
  notice.value = message
  error.value = ''
}
function fail(message) {
  error.value = message
  notice.value = ''
}

async function load() {
  loading.value = true
  try {
    const params = { page: page.value, page_size: pageSize }
    for (const [key, value] of Object.entries(filters)) if (value) params[key] = value
    const [list, stats, facet, panelList] = await Promise.all([
      getIpAssets(params), getIpPoolSummary(), getIpPoolFacets(), getTransitPanels(),
    ])
    assets.value = list.data.items || []
    total.value = list.data.total || 0
    summary.value = stats.data
    facets.value = facet.data
    panels.value = (panelList.data || []).filter((item) => item.is_enabled)
  } catch (err) {
    fail(err.userMessage || 'IP 资源池加载失败')
  } finally {
    loading.value = false
  }
}

function resetPage() {
  page.value = 1
  load()
}

function toggle(id) {
  const next = new Set(selected.value)
  if (next.has(id)) next.delete(id)
  else next.add(id)
  selected.value = next
}

function toggleAll() {
  if (allChecked.value) selected.value = new Set()
  else selected.value = new Set(assets.value.map((item) => item.id))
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
  try {
    await releaseIpAsset(asset.id)
    flash(`${asset.ip} 已释放回池`)
    await load()
  } catch (err) {
    fail(err.userMessage || '释放失败')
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

function dateTime(value) {
  if (!value) return '—'
  const parsed = new Date(value)
  return Number.isNaN(parsed.getTime()) ? '—' : parsed.toLocaleString('zh-CN', { hour12: false })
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
    </section>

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

    <div class="ip-toolbar">
      <button class="ip-check" type="button" :disabled="!assets.length" @click="toggleAll">
        <component :is="allChecked ? SquareCheck : Square" :size="15" />{{ allChecked ? '取消全选' : '全选本页' }}
      </button>
      <span class="ip-hint">已选 {{ selectedCount }} 条 · 共 {{ total }} 条</span>
      <button class="ip-primary" type="button" :disabled="!selectedCount" @click="openForward">
        <ArrowRight :size="14" />转发到面板
      </button>
    </div>

    <p v-if="loading" class="ip-empty">正在读取资源池…</p>
    <p v-else-if="!assets.length" class="ip-empty">还没有 IP。上游采购成功后会自动入池；上游没有的号段可以用「手动录入」补。</p>
    <div v-else class="ip-table">
      <div class="ip-tr ip-th">
        <span></span><span>IP / 端口</span><span>来源</span><span>地区 / 城市</span><span>号段</span>
        <span>状态</span><span>使用方</span><span>转发入口</span><span>操作</span>
      </div>
      <div v-for="item in assets" :key="item.id" class="ip-tr">
        <span>
          <button class="ip-check" type="button" :aria-label="`选择 ${item.ip}`" @click="toggle(item.id)">
            <component :is="selected.has(item.id) ? SquareCheck : Square" :size="15" />
          </button>
        </span>
        <span><b>{{ item.ip }}</b><small>:{{ item.port || 0 }}</small></span>
        <span><em class="ip-badge" :data-tone="item.source === 'manual' ? 'warn' : 'info'">{{ item.source_label }}</em><small>{{ item.source_ref || '—' }}</small></span>
        <span><b>{{ item.country_name || item.country_code || '—' }}</b><small>{{ item.city_name || '—' }}</small></span>
        <span><code>{{ item.segment || '—' }}</code></span>
        <span><em class="ip-badge" :data-tone="STATUS_TONE[item.status] || 'info'">{{ STATUS_LABELS[item.status] || item.status }}</em><small>{{ item.ip_type_label || item.ip_type || '—' }}</small></span>
        <span><b>{{ item.customer_name || '—' }}</b><small v-if="item.line_id">线路 #{{ item.line_id }}</small><small v-else-if="item.customer_id">客户 #{{ item.customer_id }}</small><small v-else>—</small></span>
        <span v-if="item.forward"><b>{{ item.forward.vps_name }}:{{ item.forward.inbound_port }}</b>
          <button v-if="item.forward.node_link" class="ip-link" type="button" @click="copyLink(item.forward.node_link)">
            <Copy :size="12" />复制链接
          </button>
        </span>
        <span v-else class="ip-note">未转发</span>
        <span class="ip-ops">
          <button v-if="!item.customer_id && item.status !== 'disabled'" class="ip-mini" type="button" @click="openAssign(item)">分配</button>
          <button v-if="item.customer_id" class="ip-mini" type="button" @click="release(item)">释放</button>
          <button v-if="item.status !== 'in_use'" class="ip-mini" type="button" @click="toggleDisabled(item)">{{ item.status === 'disabled' ? '启用' : '停用' }}</button>
        </span>
      </div>
    </div>

    <div v-if="pageCount > 1" class="ip-pager">
      <button class="ip-ghost" type="button" :disabled="page <= 1" @click="page -= 1; load()">上一页</button>
      <span>{{ page }} / {{ pageCount }}</span>
      <button class="ip-ghost" type="button" :disabled="page >= pageCount" @click="page += 1; load()">下一页</button>
    </div>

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
.ip-stats{display:grid;grid-template-columns:repeat(5,1fr);border:1px solid #d8e2df;border-radius:6px;background:#f9fbfa;margin-bottom:12px}
.ip-stats>div{padding:13px 15px;border-right:1px solid #e2e9e6;display:grid;gap:3px}
.ip-stats>div:last-child{border:0}
.ip-stats span{font-size:10px;color:#74857f}
.ip-stats strong{font-size:20px;font-variant-numeric:tabular-nums}
.ip-stats small{font-size:10px;color:#8a9793}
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
.ip-table{border:1px solid #dde6e3;border-radius:6px;overflow:hidden}
.ip-tr{display:grid;grid-template-columns:34px 150px 130px 140px 130px 120px 150px 170px 150px;align-items:center;gap:10px;padding:0 12px;min-height:56px;border-top:1px solid #e5ebe8;font-size:12px;background:#fff}
.ip-tr:first-child{border-top:0}
.ip-th{min-height:36px;background:#eef4f2;color:#6f817b;font-size:10px}
.ip-tr b{display:block;font-weight:600}
.ip-tr small{display:block;font-size:10px;color:#83918c;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.ip-tr code{font-size:11px;color:#40635c}
.ip-badge{padding:2px 7px;border-radius:99px;font-size:10px;font-style:normal;font-weight:600;background:#e8efed;color:#4f665f}
.ip-badge[data-tone="ok"]{background:#e0f2ea;color:#1f6b55}
.ip-badge[data-tone="warn"]{background:#fdf0d8;color:#85601c}
.ip-badge[data-tone="info"]{background:#e3eef5;color:#2a5f78}
.ip-badge[data-tone="bad"]{background:#f8e6e2;color:#8d3d31}
.ip-note{color:#83918c;font-size:11px}
.ip-link{display:inline-flex;align-items:center;gap:4px;margin-top:2px;font-size:10px;color:#227f70;background:none;border:0;padding:0}
.ip-ops{display:flex;gap:6px;flex-wrap:wrap}
.ip-mini{font-size:11px;padding:3px 8px;border:1px solid #ccdad5;border-radius:4px;background:#fff;color:#2c5850}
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
@media(max-width:1280px){.ip-tr{grid-template-columns:34px 130px 110px 120px 110px 110px 130px 150px 130px}.ip-filters{grid-template-columns:repeat(2,1fr)}}
@media(max-width:900px){.ip-stats{grid-template-columns:1fr 1fr}.ip-tr{grid-template-columns:1fr 1fr;min-height:0;padding:12px}.ip-th{display:none}.ip-grid{grid-template-columns:1fr}}
</style>
