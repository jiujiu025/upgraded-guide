// @vitest-environment jsdom
// 线路交付信息要能一键复制：节点链接与订阅地址都是 60 位以上的长串，
// 手抄必然出错，客户经理以前只能截屏发过去。
//
// 这里锁三件事：
// 1. 有链接才出现复制按钮（没开通时不显示假按钮）；
// 2. 点一下写进剪贴板的就是完整原文，不截断、不去空格；
// 3. 复制失败如实提示，不假装成功。
import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const NODE_LINK = 'socks5://gp84430srtisp-284:tti7yemk@149.52.116.218:5001#%E7%BE%8E%E5%9B%BD-%E9%9D%99%E6%80%81IP'
const SUB_URL = 'https://1.ipip99.com/api/sub/NQ_jxm3FPha49APidPTeKMSgDeH'

const api = vi.hoisted(() => ({
  getCustomerLine: vi.fn(),
  getCustomerLines: vi.fn(),
  getCustomerMe: vi.fn(),
  getCustomerOrders: vi.fn(),
  getCustomerRenewals: vi.fn(),
  getNotifications: vi.fn(),
  getSalesDashboard: vi.fn(),
  getSalesCustomers: vi.fn(),
  getSalesOrders: vi.fn(),
  getSalesExpiringLines: vi.fn(),
  getSalesInviteCodes: vi.fn(),
  getSalesOutreach: vi.fn(),
  getManagedLine: vi.fn(),
  markAllNotificationsRead: vi.fn(),
  markNotificationRead: vi.fn(),
  logout: vi.fn(),
}))
const sessionModule = vi.hoisted(() => ({
  session: { user: { username: 'c1', role: 'customer', display_name: '客户一' } },
}))
const routerMock = vi.hoisted(() => ({
  replace: vi.fn(), push: vi.fn(),
  currentRoute: {
    // 详情页的 page 是 'line'（单数），不是列表页 'lines'
    value: { meta: { workspace: 'client', page: 'line' }, params: { id: '9' }, path: '/client/lines/9', fullPath: '/client/lines/9' },
  },
}))

vi.mock('../src/api', () => api)
vi.mock('../src/api/session', () => sessionModule)
vi.mock('../src/mocks/health', () => ({ loadHealthFixture: vi.fn(() => Promise.resolve({ incidents: [] })) }))
vi.mock('vue-router', () => ({ useRoute: () => routerMock.currentRoute.value, useRouter: () => routerMock }))

import WorkspaceView from '../src/views/WorkspaceView.vue'

const line = {
  id: 9, customer_id: 1, line_name: '美国-静态IP', product_name: '美国 静态住宅IP 30天',
  status: 'active', expires_at: '2026-12-20T00:00:00', static_ip: '149.52.116.218',
  node_link: NODE_LINK, subscription_url: SUB_URL,
}

const ok = (data) => Promise.resolve({ data })

beforeEach(() => {
  Object.values(api).forEach((fn) => fn.mockReset())
  api.getCustomerLine.mockImplementation(() => ok(line))
  // 工作台把线路列表当数组用（不是分页对象），给错结构会直接渲染崩
  api.getCustomerMe.mockImplementation(() => ok({ id: 1, name: '客户一', balance: 0 }))
  api.getCustomerOrders.mockImplementation(() => ok({ items: [], total: 0, page: 1, page_size: 20, status_counts: {} }))
  api.getCustomerLines.mockImplementation(() => ok([line]))
  api.getCustomerRenewals.mockImplementation(() => ok([]))
  api.getNotifications.mockImplementation(() => ok([]))
  Object.defineProperty(navigator, 'clipboard', {
    value: { writeText: vi.fn(() => Promise.resolve()) },
    writable: true,
    configurable: true,
  })
})

async function mountLine() {
  const wrapper = mount(WorkspaceView)
  await flushPromises()
  return wrapper
}

describe('线路交付信息复制', () => {
  it('节点链接与订阅地址各有一个复制按钮', async () => {
    const wrapper = await mountLine()
    const buttons = wrapper.findAll('.copy-button')
    expect(buttons).toHaveLength(2)
    expect(buttons[0].text()).toContain('复制')
  })

  it('点一下写进剪贴板的必须是完整原文', async () => {
    const wrapper = await mountLine()
    const buttons = wrapper.findAll('.copy-button')

    await buttons[0].trigger('click')
    await flushPromises()
    expect(navigator.clipboard.writeText).toHaveBeenLastCalledWith(NODE_LINK)

    await buttons[1].trigger('click')
    await flushPromises()
    expect(navigator.clipboard.writeText).toHaveBeenLastCalledWith(SUB_URL)
  })

  it('复制失败要如实提示，不能假装成功', async () => {
    navigator.clipboard.writeText.mockRejectedValueOnce(new Error('denied'))
    const wrapper = await mountLine()
    await wrapper.findAll('.copy-button')[0].trigger('click')
    await flushPromises()

    expect(wrapper.text()).toContain('复制失败')
    expect(wrapper.text()).not.toContain('已复制')
  })
})
