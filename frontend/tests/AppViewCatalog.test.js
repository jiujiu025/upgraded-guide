// @vitest-environment jsdom
import { flushPromises, shallowMount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import AppView from '../src/views/AppView.vue'

const api = vi.hoisted(() => ({ getCatalog: vi.fn(), getPublicCatalog: vi.fn() }))
const state = vi.hoisted(() => ({ session: { user: null }, route: { meta: {}, params: {} }, push: vi.fn() }))
vi.mock('../src/api', () => api)
vi.mock('../src/api/session', () => ({ session: state.session }))
vi.mock('vue-router', () => ({ useRoute: () => state.route, useRouter: () => ({ push: state.push }) }))

function catalog(signedIn) {
  // 目录保留无报价地区和缺货产品线；首页不能用展示项数量、缓存最低价或公开金额推算可购性。
  const available = { id: 1, name: '美国', offers: [{ product_id: 11, purchasable: true, unit_price: signedIn ? 95 : null }] }
  const missing = { id: 2, name: '德国', offers: [{ product_id: 12, purchasable: false, unit_price: signedIn ? 19 : null }] }
  return {
    product_count: 1, region_count: 1, price_visible: signedIn,
    lines: [
      { code: 'social', name: '社媒运营专线', regions: [available, missing], region_count: 2, in_stock: true,
        periods: [30, 90], sellable_periods: [30], min_price: signedIn ? 19 : null, sellable_min_price: signedIn ? 95 : null },
      { code: 'live', name: '直播专线', regions: [{ id: 3, name: '法国', offers: [] }], region_count: 1,
        periods: [], sellable_periods: [], min_price: null, sellable_min_price: null },
    ],
  }
}

beforeEach(() => {
  vi.clearAllMocks()
  state.route.meta.section = 'home'
  state.session.user = null
  api.getPublicCatalog.mockResolvedValue({ data: catalog(false) })
  api.getCatalog.mockResolvedValue({ data: catalog(true) })
})

describe('官网可售统计', () => {
  it('访客只见可购分类及地区，金额为空也能进入对应选购页', async () => {
    const wrapper = shallowMount(AppView)
    await flushPromises()
    expect(api.getPublicCatalog).toHaveBeenCalledOnce()
    expect(wrapper.findAll('.proof-strip strong').slice(0, 3).map((el) => el.text())).toEqual(['1', '1', '1'])
    expect(wrapper.findAll('.product-card')).toHaveLength(1)
    expect(wrapper.get('.product-card p').text()).toContain('1 个地区')
    expect(wrapper.get('.product-card').text()).not.toContain('¥')
    expect(wrapper.findAll('.region-line button')).toHaveLength(1)
    await wrapper.get('.region-line button').trigger('click')
    expect(state.push).toHaveBeenCalledWith(`/buy?region=${encodeURIComponent('美国')}`)
  })

  it('登录后首页起价与周期只取可购规格', async () => {
    state.session.user = { id: 1 }
    const wrapper = shallowMount(AppView)
    await flushPromises()
    expect(api.getCatalog).toHaveBeenCalledOnce()
    expect(wrapper.get('.product-card').text()).toContain('¥95')
    expect(wrapper.get('.product-card p').text()).not.toContain('90')
  })

  it('完整产品页仍保留人工上架的展示项', async () => {
    state.route.meta.section = 'products'
    const wrapper = shallowMount(AppView)
    await flushPromises()
    expect(wrapper.findAll('.product-card')).toHaveLength(2)
    expect(wrapper.text()).toContain('德国')
    expect(wrapper.text()).toContain('法国')
  })

  it('只有人工展示项时首页不生成空产品卡片或地区购买入口', async () => {
    const data = catalog(false)
    data.lines = data.lines.slice(1)
    data.product_count = data.region_count = 0
    api.getPublicCatalog.mockResolvedValue({ data })
    const wrapper = shallowMount(AppView)
    await flushPromises()
    expect(wrapper.findAll('.proof-strip strong').slice(0, 3).map((el) => el.text())).toEqual(['0', '0', '0'])
    expect(wrapper.find('.product-card').exists()).toBe(false)
    expect(wrapper.find('.region-line button').exists()).toBe(false)
  })
})
