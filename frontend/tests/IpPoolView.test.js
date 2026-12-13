// @vitest-environment jsdom
// IP 资源池页：台账可见、多选转发、手动录入、批量粘贴。
// 锁住四件事：
// 1) 列表要显示来源/地区/号段/使用方/转发入口——这是运营唯一能看到"谁在用"的地方；
// 2) 转发打的是批量接口，带 asset_ids 与 vps_id，不是逐条打；
// 3) 批量粘贴要把重复与格式错误的行数如实说明，不能静默吞掉；
// 4) 使用中的 IP 不显示"停用"，避免误操作把客户线路对应的台账标停。
import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const api = vi.hoisted(() => ({
  getIpPoolSummary: vi.fn(),
  getIpPoolFacets: vi.fn(),
  getIpAssets: vi.fn(),
  createManualIp: vi.fn(),
  bulkCreateIps: vi.fn(),
  disableIpAsset: vi.fn(),
  enableIpAsset: vi.fn(),
  assignIpAsset: vi.fn(),
  releaseIpAsset: vi.fn(),
  forwardIpAssets: vi.fn(),
  getTransitPanels: vi.fn(),
}))
vi.mock('../src/api', () => api)

import IpPoolView from '../src/views/IpPoolView.vue'

const assets = [
  {
    id: 1, ip: '96.62.83.49', port: 1080, source: 'supplier', source_label: '上游采购',
    source_ref: 'SUP-ORDER-9', country_code: 'US', country_name: '美国', city_name: '洛杉矶',
    segment: '96.62.83.0/24', ip_type: 'social_media', ip_type_label: 'social_media',
    status: 'in_use', status_label: '使用中', has_credentials: true,
    customer_id: 12, customer_name: '玖夜网络', order_id: 9, line_id: 33,
    forward: { id: 4, vps_id: 1, vps_name: 'US-01', inbound_port: 52000, node_link: 'vless://abc' },
  },
  {
    id: 2, ip: '203.0.113.7', port: 1080, source: 'manual', source_label: '手动录入',
    source_ref: 'admin', country_code: 'US', country_name: '美国', city_name: '纽约',
    segment: '203.0.113.0/24', ip_type: 'static_residential', ip_type_label: '静态住宅',
    status: 'idle', status_label: '空闲', has_credentials: true,
    customer_id: null, customer_name: null, forward: null,
  },
]

beforeEach(() => {
  vi.clearAllMocks()
  api.getIpPoolSummary.mockResolvedValue({
    data: { total: 2, idle: 1, in_use: 1, manual: 1, supplier: 1, forwarded: 1, countries: 1, segments: 2 },
  })
  api.getIpPoolFacets.mockResolvedValue({
    data: { countries: [{ code: 'US', name: '美国', count: 2 }], segments: [{ segment: '96.62.83.0/24', count: 1 }] },
  })
  api.getIpAssets.mockResolvedValue({ data: { total: 2, page: 1, page_size: 50, items: assets } })
  api.getTransitPanels.mockResolvedValue({
    data: [{ id: 1, name: 'US-01', group_code: 'us', connect_host: '5.6.7.8', is_enabled: true }],
  })
})

afterEach(() => vi.restoreAllMocks())

async function mountPage() {
  const wrapper = mount(IpPoolView)
  await flushPromises()
  return wrapper
}

describe('IpPoolView', () => {
  it('无时区的到期时间按后端 UTC 核对，不能误禁用仍然有效的 IP', async () => {
    vi.spyOn(Date, 'now').mockReturnValue(Date.parse('2026-12-13T10:00:00Z'))
    api.getIpAssets.mockResolvedValue({ data: { total: 2, items: [
      { ...assets[0], expires_at: '2026-12-13T10:01:00.000000' },
      { ...assets[1], expires_at: '2026-12-13T18:00:00+08:00' },
    ] } })
    const wrapper = await mountPage()
    expect(wrapper.findAll('.ip-tr .ip-check').map((button) => button.element.disabled)).toEqual([false, true])
  })

  it('退款入口清空临期、国家、搜索和旧勾选，核实取消时不调用释放', async () => {
    const item = { ...assets[0], status: 'refund_hold', updated_at: '2026-12-13T00:01:02.123456' }
    api.getIpPoolSummary.mockResolvedValue({ data: { refund_hold: 53, expiring_7: 1 } })
    const wrapper = await mountPage()
    await wrapper.get('.ip-due:not(.ip-refunds)').trigger('click')
    await flushPromises()
    await wrapper.get('.ip-facet-bar .facet-chip:not(.on)').trigger('click')
    await flushPromises()
    await wrapper.get('.ip-search input').setValue('其他订单')
    await wrapper.get('.ip-toolbar .ip-check').trigger('click')
    api.getIpAssets.mockResolvedValue({ data: { total: 53, items: [item] } })
    const entry = wrapper.get('.ip-refunds')
    expect(entry.get('strong').text()).toBe('53')
    await entry.trigger('click')
    await flushPromises()
    expect(api.getIpAssets).toHaveBeenLastCalledWith({ status: 'refund_hold', page: 1, page_size: 50 })
    expect(wrapper.get('.ip-search input').element.value).toBe('')
    expect(wrapper.get('.ip-toolbar .ip-primary').element.disabled).toBe(true)
    expect(wrapper.get('.ip-toolbar .ip-check').element.disabled).toBe(true)
    expect(wrapper.get('.ip-tr .ip-check').element.disabled).toBe(true)
    expect(wrapper.find('.ip-forward .ip-link').exists()).toBe(false)
    expect(wrapper.get('.ip-table').text()).toContain('#9')
    expect(wrapper.get('.ip-table').text()).toContain('#33')
    expect(wrapper.get('.ip-table').text()).toContain(item.source_ref)
    const confirm = vi.spyOn(window, 'confirm').mockReturnValueOnce(false).mockReturnValueOnce(true)
    const release = wrapper.get('.ip-ops button')
    await release.trigger('click')
    expect(confirm).toHaveBeenCalledOnce()
    expect(api.releaseIpAsset).not.toHaveBeenCalled()
    api.releaseIpAsset.mockResolvedValue({ data: { status: 'idle' } })
    api.getIpAssets.mockResolvedValue({ data: { total: 0, items: [] } })
    await release.trigger('click')
    await flushPromises()
    expect(api.releaseIpAsset).toHaveBeenCalledWith(item.id, true, item.updated_at)
    expect(wrapper.find('.ip-table').exists()).toBe(false)
  })

  it('已勾选的 IP 转为待处置后，刷新和全选都不再把它交给转发接口', async () => {
    const wrapper = await mountPage()
    await wrapper.get('.ip-tr .ip-check').trigger('click')
    api.getIpAssets.mockResolvedValue({ data: { total: 2, items: [{ ...assets[0], status: 'refund_hold' }, assets[1]] } })
    await wrapper.get('.ip-actions .ip-ghost').trigger('click')
    await flushPromises()
    expect(wrapper.get('.ip-toolbar .ip-primary').element.disabled).toBe(true)
    await wrapper.get('.ip-toolbar .ip-check').trigger('click')
    await wrapper.get('.ip-toolbar .ip-primary').trigger('click')
    api.forwardIpAssets.mockResolvedValue({ data: { succeeded: 1, failed: 0, results: [] } })
    await wrapper.get('.ip-dialog footer .ip-primary').trigger('click')
    await flushPromises()
    expect(api.forwardIpAssets).toHaveBeenCalledWith({ asset_ids: [2], vps_id: 1 })
  })

  it('列表显示来源、地区、号段、使用方与转发入口', async () => {
    const wrapper = await mountPage()
    const text = wrapper.text()
    expect(text).toContain('96.62.83.49')
    expect(text).toContain('上游采购')
    expect(text).toContain('手动录入')
    expect(text).toContain('96.62.83.0/24')
    expect(text).toContain('玖夜网络')
    expect(text).toContain('US-01:52000')
    expect(text).toContain('线路 #33')
  })

  it('顶部统计按资源池汇总', async () => {
    const wrapper = await mountPage()
    expect(wrapper.text()).toContain('池内总数')
    expect(api.getIpPoolSummary).toHaveBeenCalled()
  })

  it('选中两条后批量转发，参数是 asset_ids 与 vps_id', async () => {
    api.forwardIpAssets.mockResolvedValue({
      data: { vps_id: 1, vps_name: 'US-01', attempted: 2, succeeded: 2, failed: 0, results: [] },
    })
    const wrapper = await mountPage()

    const checks = wrapper.findAll('.ip-check').filter((node) => node.attributes('aria-label'))
    await checks[0].trigger('click')
    await checks[1].trigger('click')
    await flushPromises()

    const forwardButton = wrapper.findAll('button').find((node) => node.text().includes('转发到面板'))
    await forwardButton.trigger('click')
    await flushPromises()

    const submit = wrapper.findAll('button').find((node) => node.text().includes('开始转发'))
    await submit.trigger('click')
    await flushPromises()

    expect(api.forwardIpAssets).toHaveBeenCalledWith({ asset_ids: [1, 2], vps_id: 1 })
  })

  it('没有面板时转发按钮禁用', async () => {
    api.getTransitPanels.mockResolvedValue({ data: [] })
    const wrapper = await mountPage()
    const check = wrapper.findAll('.ip-check').filter((node) => node.attributes('aria-label'))[0]
    await check.trigger('click')
    await flushPromises()
    const forwardButton = wrapper.findAll('button').find((node) => node.text().includes('转发到面板'))
    await forwardButton.trigger('click')
    await flushPromises()
    const submit = wrapper.findAll('button').find((node) => node.text().includes('开始转发'))
    expect(submit.attributes('disabled')).toBeDefined()
  })

  it('批量粘贴要如实报告重复与格式错误', async () => {
    api.bulkCreateIps.mockResolvedValue({
      data: {
        parsed: 3, created: 1, skipped: ['8.8.8.8:1080'],
        failed: [], parse_errors: ['第 3 行：IP 不合法「bad-line」'],
      },
    })
    const wrapper = await mountPage()

    const bulkButton = wrapper.findAll('button').find((node) => node.text().includes('批量粘贴'))
    await bulkButton.trigger('click')
    await flushPromises()

    const textarea = wrapper.find('textarea')
    await textarea.setValue('8.8.8.8:1080\ntail')
    const save = wrapper.findAll('button').find((node) => node.text().includes('保存到资源池'))
    await save.trigger('click')
    await flushPromises()

    expect(api.bulkCreateIps).toHaveBeenCalled()
    expect(wrapper.text()).toContain('跳过重复 1 条')
    expect(wrapper.text()).toContain('IP 不合法')
  })

  it('手动录入单条带上账密与号段归属信息', async () => {
    api.createManualIp.mockResolvedValue({ data: { id: 3, ip: '203.0.113.7', port: 1080 } })
    const wrapper = await mountPage()

    const manualButton = wrapper.findAll('button').find((node) => node.text().includes('手动录入'))
    await manualButton.trigger('click')
    await flushPromises()

    // 按 placeholder 取，别依赖 DOM 顺序：字段顺序调整不该让测试假红
    await wrapper.find('input[placeholder="US"]').setValue('US')
    await wrapper.find('input[placeholder="洛杉矶"]').setValue('纽约')
    await wrapper.find('input[placeholder="例如：客户指定号段"]').setValue('客户指定号段')
    await wrapper.find('input[placeholder="203.0.113.7"]').setValue('203.0.113.9')
    const save = wrapper.findAll('button').find((node) => node.text().includes('保存到资源池'))
    await save.trigger('click')
    await flushPromises()

    expect(api.createManualIp).toHaveBeenCalledWith(expect.objectContaining({
      ip: '203.0.113.9', country_code: 'US', city_name: '纽约', ip_type: 'static_residential',
    }))
  })

  it('使用中的 IP 不出现停用按钮', async () => {
    const wrapper = await mountPage()
    const rows = wrapper.findAll('.ip-tr')
    const inUseRow = rows.find((row) => row.text().includes('96.62.83.49'))
    expect(inUseRow.text()).toContain('释放')
    expect(inUseRow.text()).not.toContain('停用')
  })

  it('空闲 IP 可以分配', async () => {
    const wrapper = await mountPage()
    const rows = wrapper.findAll('.ip-tr')
    const idleRow = rows.find((row) => row.text().includes('203.0.113.7'))
    const assign = idleRow.findAll('button').find((node) => node.text() === '分配')
    await assign.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('分配 203.0.113.7')
  })
})
