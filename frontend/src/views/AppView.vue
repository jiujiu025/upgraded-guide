<script setup>
import { computed, onMounted, ref } from 'vue'
import { ArrowRight, ArrowUpRight, Check, ChevronRight, Headphones, MapPin, Sparkles } from 'lucide-vue-next'
import { useRoute, useRouter } from 'vue-router'
import { helpArticles, resources } from '../content/articles'
import { getCatalog, getPublicCatalog } from '../api'
import { session } from '../api/session'
import PageIntro from '../components/PageIntro.vue'
import Footer from '../components/Footer.vue'
import ContactBand from '../components/ContactBand.vue'
import ProductDetail from '../components/ProductDetail.vue'
import BuyFlow from '../components/BuyFlow.vue'
import Checkout from '../components/Checkout.vue'
import ContentList from '../components/ContentList.vue'
import ArticlePage from '../components/ArticlePage.vue'
import AuthPanel from '../components/AuthPanel.vue'
// public 下的站点根路径不参与模块解析，否则 Windows 测试环境会误读成本地文件。
const topologyImage = '/network-topology.png'
const router = useRouter(); const route = useRoute(); const section = computed(() => route.meta.section || 'home'); const props = { get section() { return section.value } }; const selectedRegion = ref(''); const toast = ref(''); const catalog = ref({ lines: [], product_count: 0, region_count: 0, price_visible: false }); const catalogError = ref(''); const loadingCatalog = ref(true)
const signedIn = computed(() => Boolean(session.user))
// 官网只展示三条产品线，不逐 SKU 平铺。未登录时后端本来就不返回价格，
// 这里只决定调哪个接口，不做"前端把价格藏起来"这种假保护。
const categories = computed(() => {
  const lines = catalog.value.lines || []
  // 完整目录保留人工上架的展示项；首页卡片、地区入口与统计只展示可购规格。
  if (section.value !== 'home') return lines
  return lines.flatMap((line) => {
    const available = (line.regions || []).filter((region) => region.offers?.some((offer) => offer.purchasable))
    if (!available.length) return []
    return [{
      ...line,
      regions: available,
      region_count: available.length,
      periods: line.sellable_periods,
      min_price: line.sellable_min_price,
    }]
  })
})
const priceVisible = computed(() => Boolean(catalog.value.price_visible))
const productCode = computed(() => String(route.params.slug || ''))
// 地区清单从目录里归并出来，不再维护一份写死的地区数组。
const regions = computed(() => {
  const seen = new Map()
  for (const category of categories.value) for (const region of category.regions || []) seen.set(region.id, region.name)
  return [...seen.values()].sort((a, b) => a.localeCompare(b, 'zh-Hans-CN'))
})
const stats = computed(() => ({ categories: categories.value.length, regions: catalog.value.region_count || 0, skus: catalog.value.product_count || 0 }))
async function loadCatalog() { loadingCatalog.value = true; try { const { data } = signedIn.value ? await getCatalog() : await getPublicCatalog(); catalog.value = data; selectedRegion.value = regions.value[0] || '' } catch (error) { catalogError.value = error.userMessage || '产品目录加载失败' } finally { loadingCatalog.value = false } }
function goLogin() { router.push({ path: '/login', query: { redirect: route.fullPath } }) }
function go(path) { router.push(path) }
function choose(region) { selectedRegion.value = region; go('/buy?region=' + encodeURIComponent(region)) }
onMounted(loadCatalog)
</script>
<template>
  <div v-if="toast || catalogError" class="toast"><Check :size="16" />{{ toast || catalogError }}</div>
  <template v-if="props.section === 'home'"><section class="hero"><div class="hero-copy"><p class="eyebrow">GLOBAL NETWORK INFRASTRUCTURE / 99IP</p><h1>全球网络线路，<br /><span>连接你的跨境业务</span></h1><p class="hero-desc">直播、短视频、社媒和静态住宅 IP，为跨境业务提供稳定、清晰、可交付的网络服务。</p><div class="hero-actions"><button class="button" @click="go('/buy')">立即选购线路 <ArrowUpRight :size="17" /></button><button class="text-button" @click="go('/regions')">查看覆盖地区 <ArrowRight :size="16" /></button></div><div class="hero-note"><span class="live-dot"></span>线路状态实时可见 <b>·</b> 交付内容清晰可查</div></div><div class="network-visual"><img :src="topologyImage" alt="全球节点连接示意图" /><div class="visual-label label-a">US / NEW YORK <b>LIVE</b></div><div class="visual-label label-b">JP / TOKYO <b>NODE 04</b></div><div class="visual-label label-c">AE / DUBAI <b>READY</b></div><div class="visual-legend"><span><i></i>节点在线</span><span><i class="orange"></i>线路交付</span></div></div></section><section class="proof-strip"><div><strong>{{ stats.categories }}</strong><span>产品分类</span></div><div><strong>{{ stats.regions }}</strong><span>可选地区</span></div><div><strong>{{ stats.skus }}</strong><span>在售规格</span></div><div><strong>24/7</strong><span>自助查看</span></div></section><section class="section light products-home"><div class="section-head"><div><p class="eyebrow dark">BUILT FOR CROSS-BORDER TEAMS</p><h2>把线路，变成业务基础设施。</h2><p v-if="!priceVisible" class="price-gate">价格为登录可见 · <button type="button" @click="goLogin">登录后查看</button></p></div><button class="text-button dark-text" @click="go('/products')">查看全部产品 <ArrowRight :size="16" /></button></div><div v-if="loadingCatalog" class="catalog-state">正在读取产品目录…</div><div v-else-if="!categories.length" class="catalog-state">暂无可售产品，请联系业务经理。</div><div v-else class="product-grid"><article v-for="(c, index) in categories" :key="c.code" class="product-card" @click="go('/products/' + c.code)"><div class="card-top"><span class="product-index">0{{ index + 1 }}</span><ArrowUpRight :size="18" /></div><h3>{{ c.name }}</h3><p>{{ c.region_count }} 个地区可选 · 周期 {{ c.periods.join(' / ') }} 天</p><div class="card-meta"><span>{{ c.in_stock ? '当前有货' : '暂时无货' }}</span><span>{{ c.periods.length }} 个周期</span></div><div class="card-foot"><b v-if="priceVisible && c.min_price !== null">¥{{ c.min_price }}<small>/30天起</small></b><b v-else-if="priceVisible" class="price-muted">暂无报价</b><b v-else class="price-muted">登录查看价格</b><span>查看详情 <ArrowRight :size="14" /></span></div></article></div></section><section class="section dark-section"><div class="section-head"><div><p class="eyebrow">ROUTES ACROSS MARKETS</p><h2>从你要去的地方开始。</h2></div><button class="outline-button" @click="go('/regions')">浏览地区 <ArrowUpRight :size="15" /></button></div><div class="region-line"><button v-for="r in regions" :key="r" @click="choose(r)"><MapPin :size="15" />{{ r }}<ArrowUpRight :size="13" /></button></div></section><section class="section light flow-section"><div class="flow-aside"><p class="eyebrow dark">A CLEAR DELIVERY FLOW</p><h2>选择不应该<br />从猜测开始。</h2><p>从地区、产品、周期到交付内容，每一步都可查看、可回退、可确认。</p><button class="button" @click="go('/buy')">开始选购 <ArrowUpRight :size="15" /></button></div><div class="flow-list"><div v-for="item in [['选择地区','按业务市场筛选线路','01'],['选择产品','匹配直播、短视频或社媒场景','02'],['确认交付','查看节点、订阅与二维码信息','03'],['提交订单','登录后继续，等待线路开通','04'] ]" :key="item[2]" class="flow-item"><span>{{ item[2] }}</span><div><h3>{{ item[0] }}</h3><p>{{ item[1] }}</p></div><ChevronRight :size="18" /></div></div></section><section class="section resource-band"><div><p class="eyebrow">LEARN BEFORE YOU CONNECT</p><h2>先把每一条线路用明白。</h2></div><div class="resource-links"><button @click="go('/help')"><Headphones :size="18" /><span>用户教程</span><small>Clash / V2Ray / NekoBox</small><ArrowUpRight :size="15" /></button><button @click="go('/resources')"><Sparkles :size="18" /><span>资源中心</span><small>出海网络与运营指南</small><ArrowUpRight :size="15" /></button></div></section><ContactBand /><Footer /></template>
  <template v-else-if="props.section === 'products'"><PageIntro title="产品服务" desc="为不同跨境业务场景准备的网络线路，交付内容清晰，选择路径简单。" /><section class="section light"><div v-if="loadingCatalog" class="catalog-state">正在读取产品目录…</div><div v-else-if="!categories.length" class="catalog-state">暂无可售产品，请联系业务经理。</div><div v-else class="product-grid product-grid-page"><article v-for="c in categories" :key="c.code" class="product-card" @click="go('/products/' + c.code)"><div class="card-top"><span class="product-index">{{ c.kind === 'fixed' ? 'FIXED' : 'POOL' }}</span><ArrowUpRight :size="18" /></div><h3>{{ c.name }}</h3><p>覆盖 {{ c.region_count }} 个地区，可选 {{ c.periods.join(' / ') }} 天周期。</p><ul><li><Check :size="14" /><template v-if="priceVisible && c.min_price !== null">起价 ¥{{ c.min_price }} / 30 天</template><template v-else-if="priceVisible">该产品线暂无报价</template><template v-else>登录后查看价格</template></li><li><Check :size="14" />{{ c.regions.slice(0, 4).map((r) => r.name).join('、') }}{{ c.region_count > 4 ? ' 等' : '' }}</li><li><Check :size="14" />{{ c.in_stock ? '当前有货' : '暂时无货' }}</li></ul><div class="card-foot"><b v-if="priceVisible && c.min_price !== null">¥{{ c.min_price }}<small>/30天起</small></b><b v-else-if="priceVisible" class="price-muted">暂无报价</b><b v-else class="price-muted">登录查看价格</b><span>查看详情 <ArrowRight :size="14" /></span></div></article></div></section><Footer /></template>
  <ProductDetail v-else-if="props.section === 'product-detail'" :code="productCode" />
  <BuyFlow v-else-if="props.section === 'regions' || props.section === 'buy'" />
  <Checkout v-else-if="props.section === 'checkout'" />
  <ContentList v-else-if="props.section === 'help'" title="用户教程" desc="从客户端安装到线路导入，按你使用的设备找到对应步骤。" :items="helpArticles" label="教程" />
  <ContentList v-else-if="props.section === 'resources'" title="资源中心" desc="围绕出海网络、直播、短视频和社媒运营的实用指南。" :items="resources" label="文章" />
  <ArticlePage v-else-if="props.section === 'article'" />
  <template v-else-if="props.section === 'about'"><PageIntro title="关于玖玖IP" desc="我们把跨境网络服务做成一条可以被看懂、被选择、被交付的业务链路。" /><section class="section light about-copy"><div><p class="eyebrow dark">THE 99IP APPROACH</p><h2>不是把节点藏起来，<br />而是把交付讲清楚。</h2></div><div><p>玖玖IP面向跨境团队提供直播、短视频、社媒线路和静态住宅 IP。官网负责选择，客户中心承接真实订单、线路和续费管理。</p><p>产品、地区、库存、价格和业务状态均由当前业务 API 返回；教程和资源文章仍使用本地内容数据。</p></div></section><Footer /></template>
  <template v-else-if="props.section === 'contact'"><ContactBand full /><Footer /></template><AuthPanel v-else-if="props.section === 'login' || props.section === 'register'" portal="customer" /><AuthPanel v-else-if="props.section === 'admin-login'" portal="admin" /><AuthPanel v-else-if="props.section === 'sales-login'" portal="sales" /><template v-else><PageIntro title="页面不存在" desc="你访问的页面可能已移动，返回首页继续浏览。" /><div class="center-action"><button class="button" @click="go('/')">返回首页 <ArrowRight :size="15" /></button></div><Footer /></template>
</template>
