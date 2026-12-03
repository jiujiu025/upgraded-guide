<script setup>
// 面板备份与迁移：备份的是「能原样重建」的东西——每条入站的端口、UUID、
// reality 私钥、shortId，加 Xray 的出站与路由。恢复后客户链接不用换，
// 换机器只要把域名解析指到新 IP。
import { computed, onMounted, reactive, ref } from 'vue'
import {
  Archive, ArrowRight, CheckCircle2, CircleAlert, Download, HardDriveDownload, RefreshCw,
  RotateCcw, Stethoscope, Trash2, X,
} from 'lucide-vue-next'
import {
  checkTransitBackup, createTransitBackup, createTransitBackupV1, deleteTransitBackup,
  downloadTransitBackup, getTransitBackups, migrateTransitPanel, restoreTransitBackup,
  restoreTransitBackupV1, rollbackTransitMigration,
} from '../api'

const props = defineProps({
  panels: { type: Array, default: () => [] },
})

const STATUS_LABELS = { ready: '可用', restored: '已恢复', failed: '恢复失败' }
const STATUS_TONE = { ready: 'ok', restored: 'info', failed: 'bad' }

const backups = ref([])
const loading = ref(true)
const error = ref('')
const notice = ref('')
const sourceVpsId = ref('')
const creating = ref('')
const busyId = ref(0)
// 备份失败时最需要知道"卡在哪一步"：凭据要重录、网络要排查、还是面板版本问题。
// 点「立即备份」失败后自动跑一次体检，把逐项结果摊开给人看，而不是只留一句红字。
const doctor = ref(null)
const doctorLoading = ref(false)

// 迁移：把 A 整体搬到 B。必须先预检，且会强制给 B 也备一份（回滚点）
const migrateOpen = ref(false)
const migrateSource = ref('')
const migrateTarget = ref('')
const migratePlan = ref(null)
const migrating = ref(false)
const migratePlanning = ref(false)
const migrateError = ref('')
const migrateResult = ref(null)

const migrateTargets = computed(() =>
  (props.panels || []).filter((item) => String(item.id) !== migrateSource.value && item.is_enabled),
)

function openMigrate() {
  migrateSource.value = ''
  migrateTarget.value = ''
  migratePlan.value = null
  migrateResult.value = null
  migrateError.value = ''
  migrateOpen.value = true
}

async function runMigratePlan() {
  if (!migrateSource.value || !migrateTarget.value) {
    migrateError.value = '请选择源面板与目标面板'
    return
  }
  migratePlanning.value = true
  migrateError.value = ''
  migratePlan.value = null
  try {
    const { data } = await migrateTransitPanel({
      source_vps_id: Number(migrateSource.value),
      target_vps_id: Number(migrateTarget.value),
      dry_run: true,
    })
    migratePlan.value = data
  } catch (err) {
    migrateError.value = err.userMessage || '预检失败'
  } finally {
    migratePlanning.value = false
  }
}

async function runMigrate() {
  migrating.value = true
  migrateError.value = ''
  try {
    const { data } = await migrateTransitPanel({
      source_vps_id: Number(migrateSource.value),
      target_vps_id: Number(migrateTarget.value),
      dry_run: false,
    })
    migrateResult.value = data
    flash(`迁移完成：${data.target.name} 已就绪，回滚点备份 #${data.rollback_backup_id}`)
    await load()
  } catch (err) {
    migrateError.value = err.userMessage || '迁移失败'
  } finally {
    migrating.value = false
  }
}

async function rollback(item) {
  if (!window.confirm(`把 ${item.vps_name} 还原到迁移前状态？目标机会被恢复成当时的样子。`)) return
  busyId.value = item.id
  try {
    await rollbackTransitMigration(item.id)
    flash('已回滚到迁移前状态')
    await load()
  } catch (err) {
    error.value = err.userMessage || '回滚失败'
  } finally {
    busyId.value = 0
  }
}

const restoreOpen = ref(false)
const restoreTarget = ref('')
const restoreBackup = ref(null)
// V1 恢复独立一个弹窗：整库覆盖是破坏性操作，不能在 V2 那个弹窗里顺手点掉
const v1Open = ref(false)
const v1Target = ref('')
const v1Backup = ref(null)
const v1Running = ref(false)
const v1Error = ref('')
const v1Ack = ref('')
// 必须手打的确认词。用 checkbox 会被肌肉记忆点掉，打字的摩擦力刚好
const V1_ACK_WORD = "覆盖"
const plan = ref(null)
const planning = ref(false)
const restoring = ref(false)
const restoreError = ref('')

const enabledPanels = computed(() => props.panels || [])
const targetPanels = computed(() => enabledPanels.value.filter((item) => item.id !== restoreBackup.value?.vps_id))

function flash(message) {
  notice.value = message
  window.setTimeout(() => { if (notice.value === message) notice.value = '' }, 5000)
}

function formatTime(value) {
  if (!value) return '—'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return value
  const pad = (number) => String(number).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`
}

function formatSize(bytes) {
  if (!bytes) return '—'
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`
}

async function load() {
  loading.value = true
  error.value = ''
  try {
    const { data } = await getTransitBackups({ limit: 100 })
    backups.value = data || []
    if (!sourceVpsId.value && enabledPanels.value.length) sourceVpsId.value = String(enabledPanels.value[0].id)
  } catch (err) {
    error.value = err.userMessage || '备份记录加载失败'
  } finally {
    loading.value = false
  }
}

async function runDoctor(vpsId = Number(sourceVpsId.value)) {
  if (!vpsId) return
  doctorLoading.value = true
  try {
    const { data } = await checkTransitBackup(vpsId)
    doctor.value = data
  } catch (err) {
    doctor.value = null
    error.value = err.userMessage || '诊断请求失败'
  } finally {
    doctorLoading.value = false
  }
}

// creating 存格式而不是布尔：两个按钮各自显示"备份中…"，不会一起转
async function createBackup(format = 'v2') {
  if (!sourceVpsId.value) return
  creating.value = format
  error.value = ''
  doctor.value = null
  try {
    const call = format === 'v1' ? createTransitBackupV1 : createTransitBackup
    const { data } = await call(Number(sourceVpsId.value))
    if (format === 'v1') {
      flash(`V1 整库快照已保存（${data.db_kind === 'postgres' ? 'PostgreSQL' : 'SQLite'} · ${formatSize(data.size_bytes)}）`)
    } else {
      flash(`V2 备份完成：${data.inbound_count} 条入站，${formatSize(data.size_bytes)}`)
    }
    await load()
  } catch (err) {
    error.value = err.userMessage || `${format.toUpperCase()} 备份失败`
    // 失败即自动体检：用户不用再点一次才知道原因
    runDoctor()
  } finally {
    creating.value = ''
  }
}

async function download(item) {
  busyId.value = item.id
  try {
    const { data } = await downloadTransitBackup(item.id)
    const url = URL.createObjectURL(data)
    const link = document.createElement('a')
    link.href = url
    link.download = item.filename
    link.click()
    URL.revokeObjectURL(url)
  } catch (err) {
    error.value = err.userMessage || '下载失败'
  } finally {
    busyId.value = 0
  }
}

async function remove(item) {
  if (!window.confirm(`删除备份 ${item.filename}？文件会从服务器上移除，不可恢复。`)) return
  busyId.value = item.id
  try {
    await deleteTransitBackup(item.id)
    flash('备份已删除')
    await load()
  } catch (err) {
    error.value = err.userMessage || '删除失败'
  } finally {
    busyId.value = 0
  }
}

function openRestore(item) {
  restoreBackup.value = item
  restoreTarget.value = ''
  plan.value = null
  restoreError.value = ''
  restoreOpen.value = true
}

function openRestoreV1(item) {
  v1Backup.value = item
  v1Target.value = ''
  v1Ack.value = ''
  v1Error.value = ''
  v1Open.value = true
}

// 目标不能是源面板本身：同机恢复没意义，中途出错会把正在跑的面板弄坏
const v1Targets = computed(() =>
  props.panels.filter((panel) => panel.id !== v1Backup.value?.vps_id),
)

async function runRestoreV1() {
  if (!v1Backup.value || !v1Target.value) {
    v1Error.value = '请选择目标面板'
    return
  }
  if (v1Ack.value.trim() !== V1_ACK_WORD) {
    v1Error.value = `请输入「${V1_ACK_WORD}」两个字确认你了解这是整库覆盖`
    return
  }
  v1Running.value = true
  v1Error.value = ''
  try {
    const { data } = await restoreTransitBackupV1(v1Backup.value.id, {
      target_vps_id: Number(v1Target.value),
      confirm_overwrite: true,
    })
    v1Open.value = false
    const cred = data.credentials_synced ? '凭据已同步' : '凭据需手工更新'
    flash(`V1 已整库覆盖到 ${data.target_vps_name}（${cred}），回滚点：${data.rollback_snapshot || '—'}`)
    // 覆盖后目标面板的账号已变，必须让人看到这条提示，不能只靠 flash 一闪
    window.alert(data.warning)
    await load()
  } catch (err) {
    v1Error.value = err.userMessage || 'V1 恢复失败'
  } finally {
    v1Running.value = false
  }
}

async function runPlan() {
  if (!restoreTarget.value) { restoreError.value = '请选择目标面板'; return }
  planning.value = true
  restoreError.value = ''
  plan.value = null
  try {
    const { data } = await restoreTransitBackup(restoreBackup.value.id, {
      target_vps_id: Number(restoreTarget.value), dry_run: true,
    })
    plan.value = data
  } catch (err) {
    restoreError.value = err.userMessage || '预检失败'
  } finally {
    planning.value = false
  }
}

async function runRestore() {
  if (!plan.value) return
  restoring.value = true
  restoreError.value = ''
  try {
    const { data } = await restoreTransitBackup(restoreBackup.value.id, {
      target_vps_id: Number(restoreTarget.value), dry_run: false,
    })
    plan.value = data
    flash(`恢复完成：新建 ${data.created?.length || 0} 条，跳过 ${data.skipped?.length || 0} 条`)
    await load()
  } catch (err) {
    restoreError.value = err.userMessage || '恢复失败'
  } finally {
    restoring.value = false
  }
}

onMounted(load)
</script>

<template>
  <div class="tb-wrap">
    <div class="tb-toolbar">
      <p>
        备份包含每条入站的端口、UUID、reality 密钥与 Xray 出站/路由。恢复到新面板后
        <b>客户链接不用换</b>，把域名解析指到新机器即可。
      </p>
      <div class="tb-create">
        <select v-model="sourceVpsId">
          <option value="">选择面板</option>
          <option v-for="panel in enabledPanels" :key="panel.id" :value="String(panel.id)">
            {{ panel.name }}（{{ panel.group_code }}）
          </option>
        </select>
        <!-- 两种备份并列，标题写清差异：选错了代价很大（V1 恢复会换掉目标面板的登录账号） -->
        <button class="tb-primary" type="button" :disabled="creating || !sourceVpsId" @click="createBackup('v2')" title="V2：只备份入站与 Xray，恢复时逐条重建，不动目标已有内容">
          <Archive :size="14" />{{ creating === 'v2' ? '备份中…' : 'V2 备份' }}
        </button>
        <button class="tb-ghost" type="button" :disabled="creating || !sourceVpsId" @click="createBackup('v1')" title="V1：面板整库快照（含账号/设置/证书），恢复为整库覆盖">
          <HardDriveDownload :size="14" />{{ creating === 'v1' ? '备份中…' : 'V1 备份' }}
        </button>
        <button class="tb-ghost" type="button" :disabled="loading" @click="load">
          <RefreshCw :size="14" />{{ loading ? '加载中…' : '刷新' }}
        </button>
        <button class="tb-ghost" type="button" :disabled="doctorLoading || !sourceVpsId" @click="runDoctor()">
          <Stethoscope :size="14" />{{ doctorLoading ? '诊断中…' : '诊断' }}
        </button>
        <button class="tb-primary" type="button" :disabled="!enabledPanels.length" @click="openMigrate">
          <ArrowRight :size="14" />迁移面板
        </button>
      </div>
    </div>

    <p v-if="notice" class="tb-notice"><CheckCircle2 :size="14" />{{ notice }}</p>
    <p v-if="error" class="tb-error"><CircleAlert :size="14" />{{ error }}</p>

    <!-- 体检结果：逐项列出凭据 / 连通性 / 入站 / Xray 模板，失败项直接给下一步动作 -->
    <div v-if="doctor" class="tb-doctor" :data-ok="doctor.ok">
      <div class="tb-doctor-head">
        <b>{{ doctor.ok ? '前置检查全部通过' : '备份卡在这一步' }}</b>
        <span>{{ doctor.vps_name }} · {{ doctor.base_url }}</span>
        <button type="button" aria-label="关闭诊断结果" @click="doctor = null"><X :size="14" /></button>
      </div>
      <ul>
        <li v-for="item in doctor.checks" :key="item.name" :data-ok="item.ok">
          <i>{{ item.ok ? '✓' : '✕' }}</i>
          <div>
            <b>{{ item.name }}</b>
            <span>{{ item.message }}</span>
            <em v-if="!item.ok && item.hint">{{ item.hint }}</em>
          </div>
        </li>
      </ul>
    </div>

    <p v-if="loading" class="tb-empty">正在读取备份记录…</p>
    <p v-else-if="!backups.length" class="tb-empty">
      还没有备份。选一台面板点「立即备份」，文件会存到服务器本地。
    </p>

    <div v-else class="tb-table">
      <div class="tb-tr tb-th"><span>时间</span><span>面板</span><span>内容</span><span>大小</span><span>状态</span><span>操作</span></div>
      <div v-for="item in backups" :key="item.id" class="tb-tr">
        <span>{{ formatTime(item.created_at) }}<small>{{ item.filename }}</small></span>
        <span><b>{{ item.vps_name }}</b><small>#{{ item.vps_id }}</small></span>
        <!-- 内容列按格式给不同信息：V1 不说入站条数（整库快照不解析），说数据库类型才有意义 -->
        <span v-if="item.format === 'v1'">
          <em class="tb-fmt" data-fmt="v1">V1 整库</em>
          <small>{{ item.db_kind === 'postgres' ? 'PostgreSQL .dump' : 'SQLite .db' }} · 含账号与设置</small>
        </span>
        <span v-else>
          <em class="tb-fmt" data-fmt="v2">V2 结构化</em>
          <small>{{ item.inbound_count }} 入站 · {{ item.outbound_count }} 出站 · {{ item.rule_count }} 路由</small>
        </span>
        <span>{{ formatSize(item.size_bytes) }}</span>
        <span>
          <em class="tb-badge" :data-tone="STATUS_TONE[item.status] || 'wait'">
            {{ STATUS_LABELS[item.status] || item.status }}
          </em>
          <small v-if="item.restored_at">→ {{ formatTime(item.restored_at) }}</small>
        </span>
        <span class="tb-actions">
          <button type="button" :disabled="busyId === item.id" @click="download(item)" title="下载备份">
            <Download :size="13" />下载
          </button>
          <!-- 格式决定恢复方式，不给"通用恢复"：V1 走整库覆盖，V2 走逐条重建，混用会失败 -->
          <button
            v-if="item.format === 'v1'" type="button" @click="openRestoreV1(item)"
            title="整库覆盖到另一台面板（会替换目标面板的账号与设置）"
          >
            <RotateCcw :size="13" />V1 恢复
          </button>
          <button v-else type="button" @click="openRestore(item)" title="逐条重建入站到另一台面板">
            <RotateCcw :size="13" />V2 恢复
          </button>
          <button
            v-if="(item.note || '').startsWith('迁移回滚点')" type="button" class="danger"
            :disabled="busyId === item.id" title="还原到迁移前" @click="rollback(item)"
          ><RotateCcw :size="13" />回滚</button>
          <button type="button" class="danger" :disabled="busyId === item.id" @click="remove(item)">
            <Trash2 :size="13" />
          </button>
        </span>
      </div>
    </div>

    <p class="tb-hint">
      备份文件含 reality 私钥与客户 UUID，权限 600，只允许超级管理员下载。<br />
      <b>V2 恢复只做加法</b>：同端口已占用会被跳过，不动目标面板已有内容；<b>V1 恢复是整库覆盖</b>，会连目标面板的登录账号一起替换，恢复前会自动打一份回滚点。
    </p>

    <div v-if="v1Open" class="tb-dialog" role="dialog" aria-modal="true" aria-label="V1 整库恢复">
      <div class="tb-dialog-card tb-v1-card">
        <header>
          <div>
            <h2>V1 整库恢复</h2>
            <p>{{ v1Backup?.filename }}</p>
          </div>
          <button type="button" aria-label="关闭" @click="v1Open = false"><X :size="16" /></button>
        </header>

        <!-- 风险要先讲清楚再看目标选择，顺序反了人就会先选完再随便确认 -->
        <div class="tb-v1-warn">
          <b>这是覆盖操作，不是合并</b>
          <ul>
            <li>目标面板的<b>全部入站、客户端、流量统计</b>会被备份里的内容替换；</li>
            <li>目标面板的<b>登录账号与密码</b>会变成备份里那份，可能与你当前记录的不一样；</li>
            <li>系统会自动先给目标面板打一份回滚点，出问题可以直接回去。</li>
          </ul>
        </div>

        <label class="tb-v1-field">
          <span>恢复到</span>
          <select v-model="v1Target">
            <option value="">选择目标面板</option>
            <option v-for="panel in v1Targets" :key="panel.id" :value="String(panel.id)">
              {{ panel.name }}（{{ panel.group_code }} 组{{ panel.is_enabled ? '' : ' · 已停用' }}）
            </option>
          </select>
        </label>

        <label class="tb-v1-field">
          <span>输入「{{ V1_ACK_WORD }}」确认</span>
          <input v-model="v1Ack" :placeholder="`请输入${V1_ACK_WORD}`" autocomplete="off" />
        </label>

        <p v-if="v1Error" class="tb-dialog-error">{{ v1Error }}</p>

        <div class="tb-dialog-actions">
          <button type="button" class="tb-ghost" @click="v1Open = false">取消</button>
          <button
            type="button" class="tb-danger" :disabled="v1Running || v1Ack.trim() !== V1_ACK_WORD"
            @click="runRestoreV1"
          >{{ v1Running ? '正在覆盖…' : '整库覆盖并恢复' }}</button>
        </div>
      </div>
    </div>

    <div v-if="restoreOpen" class="tb-dialog" role="dialog" aria-modal="true">
      <div class="tb-dialog-card">
        <header>
          <div>
            <h2>恢复备份到另一台面板</h2>
            <p>{{ restoreBackup?.vps_name }} · {{ restoreBackup?.filename }}</p>
          </div>
          <button class="tb-close" type="button" aria-label="关闭" @click="restoreOpen = false"><X :size="18" /></button>
        </header>

        <div class="tb-field">
          <label>目标面板</label>
          <select v-model="restoreTarget" :disabled="Boolean(plan?.dry_run === false)">
            <option value="">选择一台空面板</option>
            <option v-for="panel in targetPanels" :key="panel.id" :value="String(panel.id)">
              {{ panel.name }}（{{ panel.group_code }} · {{ panel.connect_host }}）
            </option>
          </select>
        </div>

        <p v-if="restoreError" class="tb-error"><CircleAlert :size="14" />{{ restoreError }}</p>

        <div v-if="plan" class="tb-plan">
          <div><span>备份入站</span><b>{{ plan.total_inbounds }}</b></div>
          <div><span>将新建</span><b class="ok">{{ plan.will_create }}</b></div>
          <div><span>端口冲突</span><b :class="{ bad: plan.conflicts?.length }">{{ plan.conflicts?.length || 0 }}</b></div>
          <div><span>出站 / 路由</span><b>{{ plan.outbounds_to_add }} / {{ plan.rules_to_add }}</b></div>
          <p v-if="plan.conflicts?.length" class="tb-warn">
            端口 {{ plan.conflicts.join('、') }} 在目标面板上已被占用，恢复时会跳过这些入站。
          </p>
          <template v-if="plan.created">
            <p class="tb-result">
              已新建 {{ plan.created.length }} 条；跳过 {{ plan.skipped?.length || 0 }} 条；
              失败 {{ plan.failed?.length || 0 }} 条。
            </p>
            <p v-if="plan.failed?.length" class="tb-warn">
              {{ plan.failed.map((item) => `${item.port}：${item.reason}`).join('；') }}
            </p>
          </template>
        </div>

        <footer>
          <button class="tb-ghost" type="button" @click="restoreOpen = false">关闭</button>
          <button v-if="!plan || plan.dry_run" class="tb-ghost" type="button" :disabled="planning" @click="runPlan">
            {{ planning ? '预检中…' : '预检冲突' }}
          </button>
          <button
            v-if="plan && plan.dry_run" class="tb-primary danger"
            type="button" :disabled="restoring" @click="runRestore"
          >{{ restoring ? '恢复中…' : `确认恢复 ${plan.will_create} 条` }}</button>
        </footer>
      </div>
    </div>

    <div v-if="migrateOpen" class="tb-dialog" role="dialog" aria-modal="true">
      <div class="tb-dialog-card">
        <header>
          <div>
            <h2>迁移面板</h2>
            <p>把源面板的入站与路由整体搬到目标面板；迁移前会给目标机也备一份，点错了能回滚。</p>
          </div>
          <button class="tb-close" type="button" aria-label="关闭" @click="migrateOpen = false"><X :size="18" /></button>
        </header>

        <div class="tb-pair">
          <label>源面板
            <select v-model="migrateSource" :disabled="Boolean(migrateResult)">
              <option value="">选择要搬走的机器</option>
              <option v-for="panel in enabledPanels" :key="panel.id" :value="String(panel.id)">
                {{ panel.name }}（{{ panel.group_code }} · {{ panel.connect_host }}）
              </option>
            </select>
          </label>
          <ArrowRight :size="18" class="tb-arrow" />
          <label>目标面板
            <select v-model="migrateTarget" :disabled="Boolean(migrateResult)">
              <option value="">选择接手的机器</option>
              <option v-for="panel in migrateTargets" :key="panel.id" :value="String(panel.id)">
                {{ panel.name }}（{{ panel.group_code }} · {{ panel.connect_host }}）
              </option>
            </select>
          </label>
        </div>

        <p v-if="migrateError" class="tb-error"><CircleAlert :size="14" />{{ migrateError }}</p>

        <div v-if="migratePlan && !migrateResult" class="tb-plan">
          <div><span>待迁移记录</span><b>{{ migratePlan.provisions }}</b></div>
          <div><span>连接地址</span><b>{{ migratePlan.same_connect_host ? '相同' : '不同' }}</b></div>
          <div><span>需要改 DNS</span><b :class="{ bad: migratePlan.requires_dns }">{{ migratePlan.requires_dns ? '是' : '否' }}</b></div>
          <div><span>回滚保障</span><b class="ok">会备份目标机</b></div>
          <p class="tb-result">
            执行后会：备份 {{ migratePlan.source.name }} → 备份 {{ migratePlan.target.name }}（回滚点）→
            把入站恢复到 {{ migratePlan.target.name }} →
            {{ migratePlan.requires_dns
              ? `客户链接地址改为 ${migratePlan.target.connect_host}，之后你把 DNS 解析指过去`
              : '两台连接地址相同，客户链接不用改' }}。
          </p>
        </div>

        <div v-if="migrateResult" class="tb-plan">
          <p class="tb-result">
            迁移完成：{{ migrateResult.target.name }} 新建 {{ migrateResult.restored.created?.length || 0 }} 条入站，
            改指向 {{ migrateResult.updated_provisions }} 条线路。回滚点备份 #{{ migrateResult.rollback_backup_id }}。
          </p>
          <ul class="tb-steps">
            <li v-for="(step, index) in migrateResult.next_steps" :key="index">{{ step }}</li>
          </ul>
        </div>

        <footer>
          <button class="tb-ghost" type="button" @click="migrateOpen = false">{{ migrateResult ? '完成' : '关闭' }}</button>
          <button
            v-if="!migrateResult && (!migratePlan || migratePlan.dry_run)" class="tb-ghost"
            type="button" :disabled="migratePlanning" @click="runMigratePlan"
          >{{ migratePlanning ? '预检中…' : '预检' }}</button>
          <button
            v-if="migratePlan && !migrateResult" class="tb-primary danger" type="button"
            :disabled="migrating" @click="runMigrate"
          >{{ migrating ? '迁移中…' : '确认迁移' }}</button>
        </footer>
      </div>
    </div>
  </div>
</template>

<style scoped>
.tb-wrap{display:grid;gap:14px}
.tb-toolbar{display:flex;align-items:flex-start;justify-content:space-between;gap:16px}
.tb-toolbar p{margin:0;color:#5f7469;font-size:12px;line-height:1.7;max-width:620px}
.tb-create{display:flex;gap:8px;flex:none}
.tb-create select{min-height:34px;min-width:170px;padding:0 9px;border:1px solid #d3e0d9;border-radius:5px;background:#fff;font-size:12px}
.tb-primary{display:inline-flex;align-items:center;gap:6px;min-height:34px;padding:0 13px;border-radius:5px;background:#17795f;color:#fff;font-size:12px;font-weight:650}
.tb-primary.danger{background:#b03a35}
.tb-primary:disabled{opacity:.6;cursor:wait}
.tb-ghost{display:inline-flex;align-items:center;gap:6px;min-height:34px;padding:0 12px;border:1px solid #d3e0d9;border-radius:5px;background:#fff;color:#3f6353;font-size:12px;font-weight:600}
.tb-ghost:disabled{opacity:.6;cursor:wait}
.tb-notice{display:flex;align-items:center;gap:7px;margin:0;padding:9px 12px;border:1px solid #c6e4d5;border-radius:6px;background:#e8f5ee;color:#176b58;font-size:12px}
.tb-error{display:flex;align-items:center;gap:7px;margin:0;padding:9px 12px;border:1px solid #f2cfcf;border-radius:6px;background:#fcecec;color:#a23232;font-size:12px}
/* 体检面板：只把失败项标红，通过的项安静地打勾，扫一眼就知道要看哪一条 */
.tb-doctor{border:1px solid #e6cfc9;border-radius:8px;background:#fff9f7;overflow:hidden}
.tb-doctor[data-ok="true"]{border-color:#cbe4d7;background:#f7fcf9}
.tb-doctor-head{display:flex;align-items:center;gap:10px;padding:11px 13px;border-bottom:1px solid #f0dcd6;font-size:12px}
.tb-doctor[data-ok="true"] .tb-doctor-head{border-bottom-color:#dcebe3}
.tb-doctor-head b{color:#a8341f}
.tb-doctor[data-ok="true"] .tb-doctor-head b{color:#1c6b4f}
.tb-doctor-head span{margin-left:auto;color:#8a7a72;font-size:11px;font-variant-numeric:tabular-nums}
.tb-doctor-head button{display:grid;place-items:center;color:#9a8a82}
.tb-doctor ul{display:grid;gap:0;margin:0;padding:0;list-style:none}
.tb-doctor li{display:flex;align-items:flex-start;gap:9px;padding:10px 13px;border-top:1px solid #f3e5e1;font-size:12px}
.tb-doctor li:first-child{border-top:0}
.tb-doctor li>i{display:grid;place-items:center;width:17px;height:17px;flex:none;margin-top:1px;border-radius:50%;background:#f8e6e2;color:#a8341f;font-style:normal;font-size:10px;font-weight:700}
.tb-doctor li[data-ok="true"]>i{background:#e0f2ea;color:#1f6b55}
.tb-doctor li>div{display:grid;gap:2px;min-width:0}
.tb-doctor li b{color:#22352e;font-size:11.5px}
.tb-doctor li span{color:#5f736b;overflow-wrap:anywhere;line-height:1.5}
.tb-doctor li em{color:#a8341f;font-style:normal;font-size:11px;background:#fdf0ec;padding:3px 7px;border-radius:4px;line-height:1.5}
.tb-doctor li[data-ok="true"] span{color:#5d756c}
.tb-empty{margin:20px 0;color:#7c8f86;font-size:12px}
.tb-table{border:1px solid #dbe5e0;border-radius:8px;background:#fff;overflow:hidden}
.tb-tr{display:grid;grid-template-columns:150px 150px 130px 80px 120px minmax(0,1fr);gap:10px;align-items:center;padding:10px 14px;border-top:1px solid #eef3f0;font-size:12px}
.tb-tr:first-child{border-top:0}
.tb-th{background:#f7faf8;color:#7c8f86;font-size:10px;font-weight:650}
.tb-tr b{display:block;font-size:12px}
.tb-tr small{display:block;color:#83958c;font-size:10px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.tb-badge{display:inline-block;padding:2px 7px;border-radius:99px;font-size:10px;font-style:normal;font-weight:650}
.tb-badge[data-tone="ok"]{background:#e7f6ee;color:#176b58}
.tb-badge[data-tone="info"]{background:#e8f1f5;color:#2c6577}
.tb-badge[data-tone="bad"]{background:#fcecec;color:#a23232}
.tb-badge[data-tone="wait"]{background:#eef1ef;color:#6d8077}
.tb-actions{display:flex;gap:6px;justify-content:flex-end}
.tb-actions button{display:inline-flex;align-items:center;gap:4px;min-height:26px;padding:0 8px;border:1px solid #d3e0d9;border-radius:5px;background:#fff;color:#3f6353;font-size:11px;font-weight:600}
.tb-actions button.danger{color:#a23232;border-color:#eccfcf}
.tb-actions button:disabled{opacity:.5;cursor:wait}
.tb-hint{margin:0;color:#83958c;font-size:11px;line-height:1.7}
.tb-dialog{position:fixed;inset:0;z-index:60;display:grid;place-items:center;padding:24px;background:#10231d66}
/* 格式徽章：一眼区分 V1 整库 / V2 结构化，选错恢复方式的代价很大 */
.tb-fmt{display:inline-block;margin-bottom:3px;padding:2px 7px;border-radius:4px;font-style:normal;font-size:10px;font-weight:700;letter-spacing:.02em}
.tb-fmt[data-fmt="v1"]{background:#fdeee8;color:#a8432a;box-shadow:inset 0 0 0 1px #f4d3c8}
.tb-fmt[data-fmt="v2"]{background:#e8f1fb;color:#2a5f8f;box-shadow:inset 0 0 0 1px #cfe0f2}
/* V1 恢复弹窗：红边提示破坏性，正文把三条后果逐条列出 */
.tb-v1-card{width:min(560px,100%);box-shadow:0 18px 48px #2a14112e,0 0 0 1px #f0cdc4}
.tb-v1-warn{margin:14px 0 16px;padding:12px 14px;border:1px solid #f2cfc4;border-radius:7px;background:#fdf5f2}
.tb-v1-warn>b{display:block;margin-bottom:6px;color:#a23232;font-size:12px}
.tb-v1-warn ul{margin:0;padding-left:17px;color:#7a4a3f;font-size:11px;line-height:1.65}
.tb-v1-warn li+li{margin-top:3px}
.tb-v1-warn li b{color:#a23232}
.tb-v1-field{display:grid;gap:5px;margin-bottom:12px;font-size:11px;color:#5f7469}
.tb-v1-field select,.tb-v1-field input{height:36px;padding:0 10px;border:1px solid #d6e1db;border-radius:6px;background:#fff;font-family:inherit;font-size:12px;color:#22352e}
.tb-v1-field input:focus{outline:2px solid #e0a99c;outline-offset:1px;border-color:#d98b78}
.tb-danger{min-height:36px;padding:0 15px;border-radius:6px;background:#b8442c;color:#fff;font-size:12px;font-weight:700;font-family:inherit}
.tb-danger:hover:not(:disabled){background:#a03a24}
.tb-danger:disabled{opacity:.42;cursor:not-allowed}
.tb-dialog-card{width:min(620px,100%);max-height:calc(100vh - 48px);overflow:auto;padding:20px 22px;border-radius:10px;background:#fff;box-shadow:0 18px 48px #0f2a1f2e}
.tb-dialog-card header{display:flex;align-items:flex-start;justify-content:space-between;gap:14px}
.tb-dialog-card h2{margin:0;font-size:16px;font-weight:680}
.tb-dialog-card header p{margin:6px 0 0;color:#7c8f86;font-size:11px}
.tb-close{width:32px;height:32px;display:grid;place-items:center;border-radius:5px;color:#5f7469}
.tb-field{display:grid;gap:6px;margin:18px 0 12px}
.tb-field label{color:#5f7469;font-size:11px;font-weight:600}
.tb-field select{min-height:36px;padding:0 10px;border:1px solid #d3e0d9;border-radius:5px;background:#fff;font-size:12px}
.tb-plan{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin:14px 0;padding:14px;border:1px solid #e0e9e5;border-radius:8px;background:#f7faf8}
.tb-plan div{display:grid;gap:4px}
.tb-plan span{color:#7c8f86;font-size:10px}
.tb-plan b{font-size:18px;font-weight:700}
.tb-plan b.ok{color:#176b58}
.tb-plan b.bad{color:#b03a35}
.tb-warn{grid-column:1/-1;margin:4px 0 0;color:#8a5a13;font-size:11px;line-height:1.6}
.tb-result{grid-column:1/-1;margin:6px 0 0;color:#176b58;font-size:11px}
.tb-pair{display:grid;grid-template-columns:1fr auto 1fr;align-items:end;gap:10px;margin:18px 0 12px}
.tb-pair label{display:grid;gap:6px;color:#5f7469;font-size:11px;font-weight:600}
.tb-pair select{min-height:36px;padding:0 10px;border:1px solid #d3e0d9;border-radius:5px;background:#fff;font-size:12px}
.tb-arrow{align-self:center;color:#93a49c;margin-top:18px}
.tb-steps{margin:8px 0 0;padding-left:18px;color:#3d5148;font-size:11px;line-height:1.9}
.tb-dialog-card footer{display:flex;justify-content:flex-end;gap:10px;margin-top:16px;padding-top:14px;border-top:1px solid #edf2ef}
@media(max-width:1000px){
  .tb-pair{grid-template-columns:1fr}
  .tb-arrow{display:none}
  .tb-tr{grid-template-columns:1fr 1fr}
  .tb-th{display:none}
  .tb-toolbar{flex-direction:column}
  .tb-plan{grid-template-columns:1fr 1fr}
}
</style>
