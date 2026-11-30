<script setup>
// 客户中心内完成选购与下单：不跳官网，下单成功直接进客户中心的订单详情。
// 价格来自 /api/catalog（登录态才有），金额最终仍以 previewOrder 返回为准。
import { computed, onMounted, reactive, ref, watch } from 'vue'
import {
  ArrowRight, Check, CheckCircle2, Globe2, Layers, Loader2, Minus, Plus, ShoppingCart,
  Smartphone, Laptop, Server, Wallet, CreditCard, MessageSquare,
} from 'lucide-vue-next'
import { useRoute, useRouter } from 'vue-router'
import { createCustomerOrder, getCatalog, previewOrder } from '../api'
import { buildProductViews, groupRegionsByContinent, pickDefaultProduct } from '../utils/buyProducts'
import CitySegmentPicker from './CitySegmentPicker.vue'
import ContinentTabs from './ContinentTabs.vue'
import CountryFlag from './CountryFlag.vue'

const router = useRouter()
const route = useRoute()
const loading = ref(true)
const error = ref('')
const previewing = ref(false)
const submitting = ref(false)
const preview = ref(null)
const cityChoice = ref({ cityCode: '', ipSegment: '' })
const citySupported = ref(false)
const cityMeta = ref({ items: [] })
const catalog = ref({ lines: [] })
const form = reactive({
  // 客户看到的是 4 个产品（直播拆手机/电脑），lineCode 由产品派生
  productCode: '',
  regionId: null,
  productId: null,
  billingDays: 30,
  quantity: 1,
  paymentMethod: 'contact_manager',
  remark: '',
})
let previewTimer

// 产品图标与一句话卖点：产品卡片光有名字分不出差别，给个图标和"适合谁"
const PRODUCT_META = {
  residential: { icon: Server, tag: '一人一 IP', accent: 'blue' },
  social: { icon: Globe2, tag: '多账号同出口', accent: 'teal' },
  live_mobile: { icon: Smartphone, tag: '手机开播', accent: 'coral' },
  live_pc: { icon: Laptop, tag: '电脑推流', accent: 'purple' },
}
const PAY_META = [
  { value: 'contact_manager', icon: MessageSquare, label: '联系经理确认', hint: '订单进入人工确认' },
  { value: 'online', icon: CreditCard, label: '在线支付', hint: '下单后到订单页付款' },
  { value: 'balance', icon: Wallet, label: '余额支付', hint: '余额不足会支付失败' },
]

const lines = computed(() => catalog.value.lines || [])
const products = computed(() => buildProductViews(lines.value))
const product = computed(() => products.value.find((item) => item.code === form.productCode) || null)
const regions = computed(() => product.value?.regions || [])
const activeContinent = ref('all')
const continentGroups = computed(() => groupRegionsByContinent(regions.value))
const visibleRegions = computed(() => (
  activeContinent.value === 'all'
    ? regions.value
    : regions.value.filter((item) => (item.continent || 'other') === activeContinent.value)
))
const region = computed(() => regions.value.find((item) => item.id === form.regionId) || null)
const offers = computed(() => region.value?.offers || [])
const periods = computed(() => product.value?.periods || [])
const offer = computed(() => offers.value.find((item) => item.product_id === form.productId) || null)
const cityLabel = computed(() => {
  if (!cityChoice.value.cityCode) return ''
  const hit = (cityMeta.value.items || []).find((item) => item.city_code === cityChoice.value.cityCode)
  return hit ? `${hit.city_name}（${hit.city_code}）` : cityChoice.value.cityCode
})
// 没有可售城市时整块隐藏，规格步骤自动从 ④ 顶到 ③，避免编号出现空档
const specStep = computed(() => (citySupported.value ? '④' : '③'))
const canSubmit = computed(() => Boolean(offer.value?.in_stock) && Boolean(preview.value) && !submitting.value)
// 进度条：四步里哪几步已经有值，给客户一个"还差多少"的直观感
const steps = computed(() => [
  { no: 1, label: '产品', done: Boolean(form.productCode) },
  { no: 2, label: '国家', done: Boolean(form.regionId) },
  { no: 3, label: '城市', done: citySupported.value ? Boolean(cityChoice.value.cityCode) : null },
  { no: 4, label: '周期', done: Boolean(form.billingDays) },
])

function regionPrice(entry) {
  return typeof entry?.min_price === 'number' ? entry.min_price : null
}

function pickProduct(code) {
  form.productCode = code
  activeContinent.value = 'all'
  const target = products.value.find((item) => item.code === code)
  const regionWithOffer = (target?.regions || []).find((item) => item.offers.some((offer) => offer.in_stock))
    || target?.regions?.[0]
  form.regionId = regionWithOffer?.id ?? null
  form.billingDays = target?.periods?.[0] || 30
  syncProduct()
}

// 切大洲后已选国家可能被过滤掉：落到该洲第一个有货的，保持列表与右侧一致
watch(activeContinent, () => {
  if (!visibleRegions.value.length) return
  if (visibleRegions.value.some((item) => item.id === form.regionId)) return
  const first = visibleRegions.value.find((item) => (item.offers || []).some((offer) => offer.in_stock))
    || visibleRegions.value[0]
  pickRegion(first.id)
})

function pickRegion(id) {
  form.regionId = id
  syncProduct()
}

// 产品已经决定了规格（直播的手机/电脑是两个产品），这里只需取该国家下的那一个 offer。
function syncProduct() {
  const list = region.value?.offers || []
  const preferred = list.find((item) => item.in_stock) || list[0]
  form.productId = preferred?.product_id ?? null
}

async function load() {
  loading.value = true
  error.value = ''
  try {
    const { data } = await getCatalog()
    catalog.value = data
    // 从产品详情页带 ?product=<id> 过来时直接定位到该产品与国家，省得再点一遍。
    const wanted = Number(route.query?.product || 0)
    if (wanted) {
      for (const item of products.value) {
        for (const entry of item.regions) {
          if (entry.offers.some((offer) => offer.product_id === wanted)) {
            pickProduct(item.code)
            pickRegion(entry.id)
            form.productId = wanted
            return
          }
        }
      }
    }
    const first = pickDefaultProduct(products.value)
    if (first) pickProduct(first.code)
  } catch (requestError) {
    error.value = requestError.userMessage || '产品目录加载失败，请稍后重试'
  } finally {
    loading.value = false
  }
}

async function refreshPreview() {
  if (!offer.value || !region.value) { preview.value = null; return }
  previewing.value = true
  try {
    const { data } = await previewOrder({
      product_id: offer.value.product_id,
      region_id: region.value.id,
      quantity: form.quantity,
      billing_days: form.billingDays,
    })
    preview.value = data
    error.value = ''
  } catch (requestError) {
    preview.value = null
    error.value = requestError.userMessage || '价格计算失败，请重试'
  } finally {
    previewing.value = false
  }
}

watch([() => form.productId, () => form.billingDays, () => form.quantity], () => {
  clearTimeout(previewTimer)
  previewTimer = setTimeout(refreshPreview, 250)
})

async function submit() {
  if (!canSubmit.value || !offer.value) return
  submitting.value = true
  error.value = ''
  try {
    const { data } = await createCustomerOrder({
      product_id: offer.value.product_id,
      region_id: region.value.id,
      quantity: Number(form.quantity),
      billing_days: Number(form.billingDays),
      payment_method: form.paymentMethod,
      remark: form.remark.trim() || null,
      city_code: cityChoice.value.cityCode || null,
      ip_segment: cityChoice.value.ipSegment || null,
    })
    router.push(`/client/orders/${data.id}?created=1`)
  } catch (requestError) {
    error.value = requestError.userMessage || '下单失败，请稍后重试'
  } finally {
    submitting.value = false
  }
}

onMounted(load)
</script>

<template>
  <div class="client-buy">
    <div v-if="loading" class="buy-state">正在读取产品与价格…</div>
    <div v-else-if="error && !lines.length" class="buy-state buy-error">
      <p>{{ error }}</p>
      <button class="button button-small" @click="load">重试</button>
    </div>

    <template v-else>
      <div class="buy-head">
        <div>
          <p class="buy-eyebrow">购买线路</p>
          <h1>选好线路，下单后直接进入订单详情</h1>
          <p class="buy-desc">价格取自业务系统；下单后可在「我的订单」查看进度，交付后线路出现在「我的线路」。</p>
        </div>
        <button class="buy-back" type="button" @click="router.push('/client')">返回工作台</button>
      </div>

      <ol class="buy-steps" aria-label="购买进度">
        <li v-for="step in steps" :key="step.no" :class="{ done: step.done, muted: step.done === null }">
          <span>{{ step.done ? '✓' : step.no }}</span>
          <b>{{ step.label }}</b>
        </li>
      </ol>

      <div class="buy-layout">
        <div class="buy-main">
          <section class="buy-block">
            <div class="block-head">
              <h2><em>①</em>选择产品</h2>
              <small>四类线路交付方式不同，图标区分</small>
            </div>
            <div class="product-cards">
              <button
                v-for="item in products"
                :key="item.code"
                type="button"
                class="product-card"
                :data-accent="(PRODUCT_META[item.code] || {}).accent"
                :disabled="!item.regionCount"
                :class="{ selected: form.productCode === item.code, soldout: !item.regionCount }"
                @click="pickProduct(item.code)"
              >
                <span class="pc-icon">
                  <component :is="(PRODUCT_META[item.code] || {}).icon || Server" :size="18" />
                </span>
                <b>{{ item.name }}</b>
                <small>{{ item.desc }}</small>
                <span class="pc-foot">
                  <em v-if="(PRODUCT_META[item.code] || {}).tag">{{ (PRODUCT_META[item.code] || {}).tag }}</em>
                  <i>{{ item.regionCount }} 个国家</i>
                </span>
                <strong v-if="item.minPrice !== null">¥{{ item.minPrice }}<i>/30天起</i></strong>
                <strong v-else class="pc-none">暂无报价</strong>
                <span v-if="form.productCode === item.code" class="pc-check"><Check :size="12" /></span>
              </button>
            </div>
          </section>

          <section class="buy-block">
            <div class="block-head">
              <h2><em>②</em>选择国家 / 地区</h2>
              <small v-if="region">已选 {{ region.name }}</small>
            </div>
            <ContinentTabs
              v-if="regions.length > 1"
              v-model="activeContinent"
              :groups="continentGroups"
              :total="regions.length"
            />
            <div v-if="visibleRegions.length" class="region-grid">
              <button
                v-for="item in visibleRegions"
                :key="item.id"
                type="button"
                class="region-card"
                :class="{ selected: form.regionId === item.id, empty: !(item.offers || []).length }"
                @click="pickRegion(item.id)"
              >
                <CountryFlag :code="item.country_code" :size="22" />
                <span class="rc-body">
                  <b>{{ item.name }}</b>
                  <small v-if="regionPrice(item) !== null">¥{{ regionPrice(item) }} / 30天</small>
                  <small v-else class="rc-none">暂无报价</small>
                </span>
                <Check v-if="form.regionId === item.id" :size="13" class="rc-check" />
              </button>
            </div>
            <p v-else class="inline-empty">该大洲在当前产品下暂无可售国家，切换其它大洲看看。</p>
          </section>

          <section v-show="citySupported" class="buy-block">
            <div class="block-head">
              <h2><em>③</em>城市与 IP 段 <i class="opt">可选</i></h2>
              <small>指定了就按所选交付</small>
            </div>
            <div v-if="!offers.length" class="inline-empty">该国家在当前产品线下暂无报价，换一个国家试试。</div>
            <CitySegmentPicker
              v-else-if="offer"
              v-model="cityChoice"
              plain
              :product-id="offer.product_id"
              @ready="cityMeta = $event; citySupported = Boolean($event.supported)"
            />
            <p v-else class="inline-empty">当前地区暂无城市可选。</p>
          </section>

          <section class="buy-block">
            <div class="block-head">
              <h2><em>{{ specStep }}</em>确认周期与数量</h2>
            </div>
            <div v-if="!offers.length" class="inline-empty">该国家在当前产品下暂无报价，换一个国家试试。</div>
            <template v-else>
              <div class="buy-controls">
                <label>使用周期
                  <div class="period-pills">
                    <button
                      v-for="days in periods"
                      :key="days"
                      type="button"
                      class="period-pill"
                      :class="{ on: Number(form.billingDays) === Number(days) }"
                      @click="form.billingDays = days"
                    >{{ days }} 天</button>
                  </div>
                </label>
                <label>线路数量
                  <span class="counter">
                    <button type="button" :disabled="form.quantity <= 1" @click="form.quantity--"><Minus :size="14" /></button>
                    <b>{{ form.quantity }}</b>
                    <button type="button" :disabled="form.quantity >= 100" @click="form.quantity++"><Plus :size="14" /></button>
                  </span>
                </label>
              </div>

              <label class="buy-remark">备注（可选）
                <textarea v-model="form.remark" rows="2" maxlength="1000" placeholder="线路要求、交付说明；越具体交付越快" />
              </label>
            </template>
          </section>
        </div>

        <aside class="buy-summary">
          <div class="sum-head">
            <span class="sum-icon"><Layers :size="16" /></span>
            <div>
              <p class="buy-eyebrow">订单预览</p>
              <h2>{{ product?.name || '请先选产品' }}</h2>
            </div>
          </div>

          <div class="sum-body">
            <div class="summary-line">
              <span>地区</span>
              <b v-if="region" class="sum-region"><CountryFlag :code="region.country_code" :size="16" />{{ region.name }}</b>
              <b v-else>—</b>
            </div>
            <div v-if="offer?.spec" class="summary-line"><span>规格</span><b>{{ offer.spec }}</b></div>
            <div v-if="cityLabel" class="summary-line"><span>城市</span><b>{{ cityLabel }}</b></div>
            <div v-if="cityChoice.ipSegment" class="summary-line"><span>IP 段</span><b>{{ cityChoice.ipSegment }}</b></div>
            <div class="summary-line"><span>周期</span><b>{{ form.billingDays }} 天</b></div>
            <div class="summary-line"><span>数量</span><b>{{ form.quantity }} 条</b></div>
            <div class="summary-line"><span>单价</span><b>{{ preview ? `¥${preview.unit_price.toFixed(2)}` : '—' }}</b></div>
          </div>

          <div class="summary-total">
            <span>合计<small>含税，以实际收款为准</small></span>
            <strong>{{ previewing ? '…' : preview ? `¥${preview.total_amount.toFixed(2)}` : '—' }}</strong>
          </div>

          <div class="pay-options" role="radiogroup" aria-label="支付方式">
            <button
              v-for="item in PAY_META"
              :key="item.value"
              type="button"
              :class="{ selected: form.paymentMethod === item.value }"
              @click="form.paymentMethod = item.value"
            >
              <component :is="item.icon" :size="15" />
              <span><b>{{ item.label }}</b><small>{{ item.hint }}</small></span>
              <CheckCircle2 v-if="form.paymentMethod === item.value" :size="14" class="po-check" />
            </button>
          </div>

          <p v-if="error" class="buy-error-text">{{ error }}</p>
          <button class="buy-submit" type="button" :disabled="!canSubmit" @click="submit">
            <Loader2 v-if="submitting" :size="15" class="spin" /><ShoppingCart v-else :size="15" />
            {{ submitting ? '正在创建订单…' : '确认下单' }}
            <ArrowRight v-if="!submitting" :size="14" />
          </button>
          <p class="buy-note"><Check :size="13" /> 下单后可在「我的订单」查看进度，交付后到「我的线路」查看节点信息。</p>
        </aside>
      </div>
    </template>
  </div>
</template>

<style scoped>
.client-buy{display:grid;gap:16px}
.buy-state{min-height:280px;display:grid;place-content:center;justify-items:center;gap:12px;color:#5d726b;font-size:13px}
.buy-error p{margin:0;color:#9a4538}

/* 标题区 */
.buy-head{display:flex;align-items:flex-start;justify-content:space-between;gap:16px}
.buy-eyebrow{margin:0;color:#6d8177;font:10px ui-monospace,monospace;letter-spacing:.1em}
.buy-head h1{margin:7px 0 0;font-size:21px;color:#1d322b;letter-spacing:-.01em}
.buy-desc{margin:6px 0 0;color:#71837b;font-size:12px;max-width:64ch;line-height:1.6}
.buy-back{min-height:34px;padding:0 14px;border:1px solid #d6e1db;border-radius:6px;background:#fff;color:#476258;font-size:12px;font-weight:650;white-space:nowrap;transition:border-color .15s,color .15s}
.buy-back:hover{border-color:#9ec9b8;color:#176b58}

/* 四步进度：完成态打勾变色，跳过的一步（没有城市可选）灰色不做假的打勾 */
.buy-steps{display:flex;align-items:center;gap:0;margin:0;padding:0;list-style:none;border:1px solid #dbe3e0;border-radius:8px;background:#f9fbfa;overflow:hidden}
.buy-steps li{flex:1;display:flex;align-items:center;gap:8px;padding:11px 14px;border-right:1px solid #e3eae7;color:#7b8b85;font-size:12px}
.buy-steps li:last-child{border-right:0}
.buy-steps li>span{display:grid;place-items:center;width:20px;height:20px;border-radius:50%;background:#e6ece9;color:#6d8177;font-size:10px;font-weight:700;flex:none}
.buy-steps li b{font-weight:600}
.buy-steps li.done{color:#14584b;background:#f4fbf8}
.buy-steps li.done>span{background:#227f70;color:#fff}
.buy-steps li.muted{opacity:.62}

/* 区块 */
.buy-layout{display:grid;grid-template-columns:minmax(0,1fr) 330px;gap:16px;align-items:start}
.buy-main{display:grid;gap:14px;min-width:0}
.buy-block{background:#fff;border:1px solid #dbe3e0;border-radius:8px;padding:16px 18px}
.block-head{display:flex;align-items:baseline;justify-content:space-between;gap:12px;margin-bottom:13px}
.buy-block h2{display:flex;align-items:center;gap:8px;margin:0;font-size:14px;color:#22352e}
.buy-block h2 em{display:grid;place-items:center;width:20px;height:20px;border-radius:6px;background:#e7f4ef;color:#176b58;font-size:11px;font-style:normal;font-weight:700;flex:none}
.buy-block h2 .opt{font-style:normal;font-size:10px;font-weight:600;color:#8a9a94;padding:1px 6px;border-radius:99px;background:#f0f4f3}
.block-head small{color:#87958f;font-size:10px;white-space:nowrap}

/* 产品卡：图标 + 卖点标签 + 起价，选中打勾 */
.product-cards{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}
.product-card{position:relative;display:grid;gap:5px;padding:14px 14px 12px;border:1px solid #dbe4e1;border-radius:8px;background:#fff;text-align:left;cursor:pointer;transition:border-color .16s,background .16s,transform .16s}
.product-card:hover:not(:disabled){border-color:#9ec9b8;transform:translateY(-1px)}
.product-card b{font-size:13.5px;color:#1d322b}
.product-card>small{color:#748781;font-size:11px;line-height:1.5;min-height:32px}
.pc-icon{display:grid;place-items:center;width:32px;height:32px;border-radius:8px;background:#eef4f2;color:#4a6f64;margin-bottom:2px}
.product-card[data-accent="blue"] .pc-icon{background:#e8f1fb;color:#2f6f9e}
.product-card[data-accent="teal"] .pc-icon{background:#e4f4ec;color:#227f70}
.product-card[data-accent="coral"] .pc-icon{background:#fdeee8;color:#c0553c}
.product-card[data-accent="purple"] .pc-icon{background:#f0edfb;color:#5a4fb0}
.pc-foot{display:flex;align-items:center;gap:6px;flex-wrap:wrap}
.pc-foot em{font-style:normal;font-size:10px;font-weight:650;padding:2px 6px;border-radius:4px;background:#f2f6f4;color:#5d716b}
.product-card[data-accent="blue"] .pc-foot em{background:#e8f1fb;color:#2f6f9e}
.product-card[data-accent="teal"] .pc-foot em{background:#e4f4ec;color:#1a6249}
.product-card[data-accent="coral"] .pc-foot em{background:#fdeee8;color:#b04e37}
.product-card[data-accent="purple"] .pc-foot em{background:#f0edfb;color:#4b3fa8}
.pc-foot i{font-style:normal;font-size:10px;color:#93a29d}
.product-card>strong{font-size:17px;color:#14584b;font-variant-numeric:tabular-nums;letter-spacing:-.01em}
.product-card>strong i{font-style:normal;font-size:10px;font-weight:500;color:#87958f;margin-left:3px}
.product-card .pc-none{font-size:12px;font-weight:600;color:#a9b5b0}
.product-card.selected{border-color:#227f70;background:#f6fcfa;box-shadow:inset 0 0 0 1px #227f70}
.pc-check{position:absolute;right:10px;top:10px;display:grid;place-items:center;width:18px;height:18px;border-radius:50%;background:#227f70;color:#fff}
.product-card.soldout{opacity:.55;cursor:not-allowed}

/* 国家卡：旗帜在最左，价格右侧对齐 */
.region-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(168px,1fr));gap:8px;max-height:320px;overflow:auto;padding-right:2px}
.region-card{position:relative;display:flex;align-items:center;gap:9px;padding:10px 11px;border:1px solid #dbe4e1;border-radius:8px;background:#fff;text-align:left;cursor:pointer;transition:border-color .16s,background .16s}
.region-card:hover{border-color:#9ec9b8}
.rc-body{display:grid;gap:2px;min-width:0}
.rc-body b{font-size:12.5px;color:#1d322b;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.rc-body small{color:#7a8b83;font-size:10px;font-variant-numeric:tabular-nums}
.rc-none{color:#a9b5b0!important}
.rc-check{position:absolute;right:8px;top:8px;color:#227f70}
.region-card.selected{border-color:#227f70;background:#f6fcfa;box-shadow:inset 0 0 0 1px #227f70}
.region-card.selected .rc-body b{color:#14584b}
.region-card.empty{background:#f7f9f8}

/* 周期胶囊：比下拉框少一次点击，也能直接看到有哪些档位 */
.buy-controls{display:flex;gap:22px;flex-wrap:wrap;align-items:flex-start}
.buy-controls label{display:grid;gap:7px;color:#5e7771;font-size:11px}
.period-pills{display:flex;gap:6px;flex-wrap:wrap}
.period-pill{min-height:32px;padding:0 13px;border:1px solid #d6e1db;border-radius:6px;background:#fff;color:#3c6a5c;font-size:12px;font-weight:600;font-variant-numeric:tabular-nums;transition:border-color .15s,background .15s}
.period-pill:hover{border-color:#9ec9b8}
.period-pill.on{border-color:#227f70;background:#eaf7f1;color:#14584b}
.counter{display:inline-flex;align-items:center;height:32px;border:1px solid #d6e1db;border-radius:6px;background:#fff;overflow:hidden}
.counter button{width:32px;height:100%;display:grid;place-items:center;color:#3c6a5c;transition:background .15s}
.counter button:hover:not(:disabled){background:#eef6f2}
.counter button:disabled{opacity:.35;cursor:not-allowed}
.counter b{width:36px;text-align:center;font-size:12.5px;font-variant-numeric:tabular-nums;border-left:1px solid #e6ece9;border-right:1px solid #e6ece9;align-self:stretch;display:grid;place-items:center}
.buy-remark{display:grid;gap:6px;margin-top:16px;color:#5e7771;font-size:11px}
.buy-remark textarea{min-height:56px;padding:9px 10px;border:1px solid #d6e1db;border-radius:6px;background:#fff;font:inherit;font-size:12px;resize:vertical;line-height:1.55}
.buy-remark textarea:focus{outline:2px solid #6cc4b4;outline-offset:1px;border-color:#7fc4b5}

/* 右侧结算卡：深色，和主区拉开对比；合计用主色发光 */
.buy-summary{position:sticky;top:16px;background:#0f2f2b;color:#fff;border-radius:10px;padding:18px;display:grid;gap:0}
.sum-head{display:flex;align-items:center;gap:10px;margin-bottom:14px}
.sum-icon{display:grid;place-items:center;width:34px;height:34px;border-radius:9px;background:#1b4a43;color:#49e0c1;flex:none}
.buy-summary .buy-eyebrow{color:#8fb6ac}
.buy-summary h2{margin:3px 0 0;font-size:16px;line-height:1.3}
.sum-body{display:grid}
.summary-line{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:7px 0;border-top:1px solid #2a4d47;color:#a9c2bd;font-size:12px}
.summary-line b{color:#fff;font-weight:500;text-align:right;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.sum-region{display:inline-flex;align-items:center;gap:6px}
.summary-total{display:flex;justify-content:space-between;align-items:flex-end;gap:12px;border-top:1px solid #47756b;margin-top:8px;padding-top:13px}
.summary-total>span{display:grid;gap:2px;font-size:11px;color:#a9c2bd}
.summary-total small{color:#6f918a;font-size:9px}
.summary-total strong{font-size:24px;color:#49e0c1;font-variant-numeric:tabular-nums;letter-spacing:-.02em}
.pay-options{display:grid;gap:7px;margin:16px 0 14px}
.pay-options button{position:relative;display:flex;align-items:center;gap:9px;padding:9px 11px;border:1px solid #2a4d47;border-radius:7px;background:#133a35;color:#dbeae6;text-align:left;font-size:12px;transition:border-color .15s,background .15s}
.pay-options button>span{display:grid;gap:1px;min-width:0}
.pay-options b{font-size:12px;font-weight:600}
.pay-options small{color:#8fb6ac;font-size:10px}
.pay-options button:hover{border-color:#3f7a70}
.pay-options button.selected{border-color:#49e0c1;background:#1c4a44}
.po-check{margin-left:auto;color:#49e0c1;flex:none}
.buy-submit{width:100%;min-height:42px;display:inline-flex;align-items:center;justify-content:center;gap:8px;border-radius:7px;background:#49e0c1;color:#08201d;font-size:13px;font-weight:750;transition:transform .15s,background .15s}
.buy-submit:hover:not(:disabled){background:#6cebd2;transform:translateY(-1px)}
.buy-submit:disabled{opacity:.45;cursor:not-allowed}
.buy-note{display:flex;gap:6px;align-items:flex-start;margin:10px 0 0;color:#8fb6ac;font-size:10px;line-height:1.6}
.buy-error-text{margin:0 0 9px;padding:8px 10px;border-radius:6px;background:#4a211c;color:#ffc0b3;font-size:11px;line-height:1.5}
.spin{animation:cb-spin .8s linear infinite}
@keyframes cb-spin{to{transform:rotate(360deg)}}

@media(max-width:1100px){.buy-layout{grid-template-columns:minmax(0,1fr) 300px}}
@media(max-width:900px){.buy-layout{grid-template-columns:1fr}.buy-summary{position:static}.product-cards{grid-template-columns:1fr 1fr}.buy-steps li{padding:9px 10px;font-size:11px}}
@media(max-width:560px){.product-cards{grid-template-columns:1fr}.region-grid{grid-template-columns:1fr 1fr}.buy-steps{overflow-x:auto}.buy-steps li{flex:none;min-width:96px}.buy-head{flex-direction:column}.period-pills{gap:5px}}
@media(prefers-reduced-motion:reduce){.spin{animation:none}.product-card:hover,.buy-submit:hover{transform:none}}
</style>
