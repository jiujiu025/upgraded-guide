// @vitest-environment jsdom
import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const api = vi.hoisted(() => ({
  cancelAdminOrder: vi.fn(), cancelCustomerOrder: vi.fn(), createSalesUser: vi.fn(),
  completeAdminRenewal: vi.fn(), confirmAdminOrder: vi.fn(), deliverAdminOrder: vi.fn(),
  getAdminOrders: vi.fn(), getCustomerLine: vi.fn(), getCustomerLines: vi.fn(),
  getCustomerMe: vi.fn(), getCustomerOrder: vi.fn(), getCustomerOrders: vi.fn(),
  getCustomerRenewals: vi.fn(), getManagedLine: vi.fn(), getNotifications: vi.fn(),
  getSalesCustomers: vi.fn(), getSalesDashboard: vi.fn(), getSalesExpiringLines: vi.fn(),
  getSalesInviteCodes: vi.fn().mockResolvedValue({ data: [] }),
  getSalesHealthImpacts: vi.fn().mockResolvedValue({ data: [] }),
  getSalesOrder: vi.fn(), getSalesLines: vi.fn(), getSalesRenewals: vi.fn(), confirmReplacement: vi.fn(),
  payWalletOrderWithBalance: vi.fn(),
  getSalesOrders: vi.fn(), getSalesOutreach: vi.fn(), getSecurityQuestions: vi.fn(),
  markAllNotificationsRead: vi.fn(), markNotificationRead: vi.fn(), recordRenewalTouch: vi.fn(),
  renewCustomerLine: vi.fn(), updateSecurityQuestions: vi.fn(), updateCustomerLineNote: vi.fn(),
  logout: vi.fn(),
}))
const sessionModule = vi.hoisted(() => ({ session: { user: { username: 'sales_a', role: 'sales', display_name: '销售甲' } } }))
const routerMock = vi.hoisted(() => ({
  replace: vi.fn(), push: vi.fn(),
  currentRoute: { value: { meta: { workspace: 'sales', page: 'sales' }, params: {}, path: '/sales', fullPath: '/sales' } },
}))

vi.mock('../src/api', () => api)
vi.mock('../src/api/session', () => sessionModule)
vi.mock('vue-router', () => ({ useRoute: () => routerMock.currentRoute.value, useRouter: () => routerMock }))

import WorkspaceView from '../src/views/WorkspaceView.vue'
import HealthView from '../src/views/HealthView.vue'

const dashboard = {
  customers: 2, active_lines: 3, expiring_in_7_days: 2, pending_confirm_orders: 0,
  pending_delivery_orders: 0, unread_notifications: 0, monthly_sales: 1200, monthly_renewals: 600,
}

const outreach = {
  items: [
    {
      line_id: 11, customer_id: 1, customer_name: '客户甲', contact: '13800000001',
      line_name: '美国-LA01', product_name: '美国原生独享', product_type: '原生独享',
      region: '美国', ip: '1.2.3.4', expires_at: '2026-11-05T12:00:00', days_left: -3,
      bucket: 'overdue', renewal_days: 30, renewal_price: 100, price_missing: false,
      last_touch: null,
      suggested_message: '客户甲，您好。美国-LA01（美国原生独享）已于 2026-11-05 到期（已过期 3 天）。续费 30 天为 ¥100.00，需要我这边直接安排吗？',
    },
    {
      line_id: 12, customer_id: 2, customer_name: '客户乙', contact: '',
      line_name: '英国-LA02', product_name: '英国原生独享', product_type: '原生独享',
      region: '英国', ip: null, expires_at: '2026-11-15T12:00:00', days_left: 7,
      bucket: 'urgent', renewal_days: 30, renewal_price: null, price_missing: true,
      last_touch: {
        id: 1, channel: 'wechat', channel_label: '微信', outcome: 'promised',
        outcome_label: '已答应续费', message: '旧文案', note: null,
        sales_name: '销售甲', created_at: '2026-11-07T10:00:00', days_ago: 1,
      },
      suggested_message: '客户乙，您好。英国-LA02（英国原生独享）将于 2026-11-15 到期（还剩 7 天）。需要我这边安排续费吗？具体金额我确认后发您。',
    },
  ],
  summary: { total: 2, overdue: 1, urgent: 1, soon: 0, touched: 1, untouched: 1, promised: 1 },
  channels: [{ value: 'wechat', label: '微信' }, { value: 'phone', label: '电话' }],
  outcomes: [{ value: 'sent', label: '已发送，等回复' }, { value: 'promised', label: '已答应续费' }],
  window_days: 30,
  overdue_grace_days: 15,
}

const ok = (data) => Promise.resolve({ data })

beforeEach(() => {
  routerMock.currentRoute.value = { meta: { workspace: 'sales', page: 'sales' }, params: {}, query: {}, path: '/sales', fullPath: '/sales' }
  sessionModule.session.user.role = 'sales'
  Object.values(api).forEach((fn) => fn.mockReset())
  api.getSalesHealthImpacts.mockResolvedValue({ data: [] })
  api.getSalesDashboard.mockImplementation(() => ok(dashboard))
  api.getSalesCustomers.mockImplementation(() => ok([{ id: 1, name: '客户甲', email: 'a@example.com', phone: null, status: '正常' }]))
  api.getSalesOrders.mockImplementation(() => ok({ items: [], total: 0, page: 1, page_size: 20, status_counts: {} }))
  api.getSalesExpiringLines.mockImplementation(() => ok([]))
  api.getSalesInviteCodes.mockImplementation(() => ok([]))
  api.getSalesOutreach.mockImplementation(() => ok(outreach))
  api.recordRenewalTouch.mockImplementation(() => ok({ id: 9 }))
  api.getNotifications.mockImplementation(() => ok([]))
  api.getSalesLines.mockImplementation(() => ok({ items: [], total: 0 }))
  api.getSalesRenewals.mockImplementation(() => ok([]))
})

async function mountSales() {
  const wrapper = mount(WorkspaceView)
  await flushPromises()
  return wrapper
}

describe('销售工作台 · 到期触达', () => {
  it('销售只读名下订单，待支付时不展示支付或代客户确认换号的操作', async () => {
    routerMock.currentRoute.value = { meta: { workspace: 'sales', page: 'order' }, params: { id: '15' },
      path: '/sales/orders/15', fullPath: '/sales/orders/15', query: {} }
    api.getSalesOrder.mockImplementation(() => ok({ id: 15, status: 'pending_payment', payment_status: 'unpaid', order_type: 'renewal' }))
    const w = await mountSales()
    expect(api.getSalesOrder).toHaveBeenCalledWith('15')
    expect(api.getCustomerOrder).not.toHaveBeenCalled()
    expect(w.get('[data-status=pending_payment]').exists()).toBe(true)
    expect(w.find('.detail-pay button').exists()).toBe(false)
    expect(w.findAll('.detail-actions button')).toHaveLength(1)
    w.unmount()
    api.getSalesOrder.mockImplementation(() => ok({ id: 15, status: 'replacement_required', payment_status: 'unpaid', order_type: 'renewal' }))
    const expired = await mountSales()
    expect(expired.get('[data-status=replacement_required]').exists()).toBe(true)
    expect(expired.find('.detail-pay button').exists()).toBe(false)
    expect(api.confirmReplacement).not.toHaveBeenCalled()
  })

  it('需换号时客户先确认，重新读到可支付状态才显示支付入口', async () => {
    sessionModule.session.user.role = 'customer'
    routerMock.currentRoute.value = { meta: { workspace: 'client', page: 'order' }, params: { id: '15' },
      path: '/client/orders/15', fullPath: '/client/orders/15', query: {} }
    api.getCustomerOrders.mockImplementation(() => ok({ items: [], total: 0 }))
    api.getCustomerMe.mockImplementation(() => ok({ balance: 100 }))
    api.getCustomerLines.mockImplementation(() => ok([]))
    api.getCustomerRenewals.mockImplementation(() => ok([]))
    const order = { id: 15, payment_status: 'unpaid', order_type: 'renewal', total_amount: 100 }
    api.getCustomerOrder.mockResolvedValueOnce({ data: { ...order, status: 'replacement_required' } })
      .mockResolvedValueOnce({ data: { ...order, status: 'pending_payment' } })
    const w = await mountSales()
    expect(w.find('.detail-pay-actions').exists()).toBe(false)
    await w.get('.detail-pay button').trigger('click')
    await flushPromises()
    expect(api.confirmReplacement).toHaveBeenCalledWith(15)
    expect(api.getCustomerOrder).toHaveBeenCalledTimes(2)
    expect(w.get('.detail-pay-actions button').exists()).toBe(true)
    expect(api.payWalletOrderWithBalance).not.toHaveBeenCalled()
  })

  it('健康页展示名下事件，刷新后移除已解决的事件', async () => {
    api.getSalesHealthImpacts.mockResolvedValueOnce({ data: [{ incident_id: 123, line_name: '模拟线路 A',
      status: 'offline', started_at: '2026-12-01T12:00:00', reason: '模拟故障' }] })
    const w = mount(HealthView)
    await flushPromises()
    expect(w.findAll('.impact-row')).toHaveLength(1)
    expect(w.get('.impact-row strong').text()).toBe('模拟线路 A')
    await w.get('header .outline-action').trigger('click')
    await flushPromises()
    expect(api.getSalesHealthImpacts).toHaveBeenCalledTimes(2)
    expect(w.findAll('.impact-row')).toHaveLength(0)
  })

  it('按紧急度展示线路，续费价与上次触达都在行内', async () => {
    const wrapper = await mountSales()
    const rows = wrapper.findAll('.outreach-row')
    expect(rows).toHaveLength(2)
    expect(rows[0].text()).toContain('客户甲')
    expect(rows[0].text()).toContain('已过期 3 天')
    expect(rows[0].text()).toContain('¥100.00')
    expect(rows[0].text()).toContain('未联系')
    // 缺价时给"价格待确认"，不能显示 0 元
    expect(rows[1].text()).toContain('价格待确认')
    expect(rows[1].text()).toContain('已答应续费')
    expect(wrapper.find('.outreach-stats').text()).toContain('已过期 1')
  })

  it('记一笔会带上当时的文案与渠道结果', async () => {
    const wrapper = await mountSales()
    await wrapper.findAll('.outreach-actions button')[1].trigger('click')
    expect(wrapper.find('.outreach-form').exists()).toBe(true)

    await wrapper.find('.outreach-form select').setValue('phone')
    await wrapper.findAll('.outreach-form select')[1].setValue('promised')
    await wrapper.find('.outreach-form input').setValue('说周五打款')
    await wrapper.find('.outreach-form .outline-action').trigger('click')
    await flushPromises()

    expect(api.recordRenewalTouch).toHaveBeenCalledTimes(1)
    const [lineId, payload] = api.recordRenewalTouch.mock.calls[0]
    expect(lineId).toBe(11)
    expect(payload.channel).toBe('phone')
    expect(payload.outcome).toBe('promised')
    expect(payload.note).toBe('说周五打款')
    expect(payload.message).toBe(outreach.items[0].suggested_message)
    // 保存后重新拉取清单，界面上的"未联系"才会更新
    expect(api.getSalesOutreach).toHaveBeenCalledTimes(2)
  })
})
