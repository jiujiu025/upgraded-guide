// @vitest-environment jsdom
import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import OrderSettlement from '../src/components/OrderSettlement.vue'

const api = vi.hoisted(() => ({
  approveOrderCredit: vi.fn(), recordOfflineOrderPayment: vi.fn(), previewOrderRefund: vi.fn(),
  recordOrderRefund: vi.fn(), retryTransitOrder: vi.fn(), verifyRenewal: vi.fn(),
}))
vi.mock('../src/api', () => api)

const order = { id: 15, order_no: 'TEST-15', customer_id: 8, status: 'pending_confirm',
  order_type: 'purchase', payment_method: 'contact_manager', payment_status: 'unpaid', total_amount: '1000.00' }
const partial = { status: 'partially_delivered', payment_status: 'paid', quantity: 10, delivered_quantity: 8 }
const render = (fields = {}) => mount(OrderSettlement, { props: { order: { ...order, ...fields } } })
const submit = w => w.get('form').trigger('submit')
const confirm = w => w.get('input[type=checkbox]').setValue(true)
const disabled = w => w.get('button[type=submit]').element.disabled

beforeEach(() => {
  vi.resetAllMocks()
  HTMLDialogElement.prototype.showModal = function () { this.open = true }
  HTMLDialogElement.prototype.close = function () { this.open = false }
})

describe('订单收款与交付', () => {
  it('审批须确认订单金额和原因，不触发实际收款；连续提交只请求一次', async () => {
    let finish
    api.approveOrderCredit.mockImplementation(() => new Promise(resolve => { finish = resolve }))
    const w = render()
    await w.get('[data-action=credit]').trigger('click')
    await w.get('input:not([type])').setValue('月结合同')
    expect(disabled(w)).toBe(true)
    await submit(w)
    expect(api.approveOrderCredit).not.toHaveBeenCalled()
    await confirm(w)
    await submit(w)
    expect(disabled(w)).toBe(true)
    await submit(w)
    expect(api.approveOrderCredit).toHaveBeenCalledTimes(1)
    expect(api.approveOrderCredit).toHaveBeenCalledWith(15, { amount_cents: 100000, reason: '月结合同' })
    expect(api.recordOfflineOrderPayment).not.toHaveBeenCalled()
    finish()
    await flushPromises()
    expect(w.emitted('changed')).toHaveLength(1)
  })

  it('已交付的欠款仍可凭单据核销，不能再次批准赊账', async () => {
    const w = render({ status: 'delivered', payment_status: 'credit_approved' })
    expect(w.find('[data-action=credit]').exists()).toBe(false)
    await w.get('[data-action=receive]').trigger('click')
    await confirm(w)
    const [reference, remark] = w.findAll('input:not([type])')
    await remark.setValue('核销本月订单')
    expect(disabled(w)).toBe(true)
    await reference.setValue('TEST-REC')
    await submit(w)
    expect(api.recordOfflineOrderPayment).toHaveBeenCalledWith(15, {
      confirmed_received: true, external_reference: 'TEST-REC', remark: '核销本月订单',
    })
    expect(api.approveOrderCredit).not.toHaveBeenCalled()
  })

  it('只使用服务端核定的未交付数量和实退分值，不按列表金额自行计算', async () => {
    api.previewOrderRefund.mockResolvedValue({ data: { channel: 'balance', missing: 2, undelivered_cents: 19999 } })
    const w = render(partial)
    await w.get('[data-action=partial]').trigger('click')
    await flushPromises()
    expect(api.previewOrderRefund).toHaveBeenCalledWith(15)
    await w.get('input:not([type])').setValue('客户取消剩余两条')
    await confirm(w)
    await submit(w)
    expect(api.recordOrderRefund).toHaveBeenCalledWith(15, { scope: 'undelivered', expected_quantity: 2,
      expected_amount_cents: 19999, reason: '客户取消剩余两条', external_reference: null, refund_already_completed: true })
  })

  it('预览失败后不能确认或提交退款', async () => {
    api.previewOrderRefund.mockRejectedValue({ userMessage: '核对收款失败' })
    const w = render(partial)
    await w.get('[data-action=partial]').trigger('click')
    await flushPromises()
    expect(w.get('[role=alert]').exists()).toBe(true)
    expect(w.get('input[type=checkbox]').element.disabled).toBe(true)
    expect(disabled(w)).toBe(true)
    await submit(w)
    expect(api.recordOrderRefund).not.toHaveBeenCalled()
  })

  it('部分退款后只能按剩余实收登记外部退款，不能补配或重复部分退', async () => {
    api.previewOrderRefund.mockResolvedValue({ data: { channel: 'online', remaining_cents: 80000 } })
    const w = render({ ...partial, status: 'partially_refunded', payment_status: 'partially_refunded', refunded_quantity: 2 })
    expect(w.find('[data-action=partial]').exists()).toBe(false)
    expect(w.find('[data-action=transit]').exists()).toBe(false)
    await w.get('[data-action=refund]').trigger('click')
    await flushPromises()
    const [reference, reason] = w.findAll('input:not([type])')
    await reason.setValue('剩余退款')
    await confirm(w)
    expect(disabled(w)).toBe(true)
    await reference.setValue('TEST-REF')
    await submit(w)
    expect(api.recordOrderRefund).toHaveBeenCalledWith(15, expect.objectContaining({
      scope: 'full', expected_amount_cents: 80000, external_reference: 'TEST-REF',
    }))
  })

  it('核查续费只调用查单接口，不重新收款或补配', async () => {
    const w = render({ status: 'renewal_exception', payment_status: 'paid', order_type: 'renewal' })
    await w.get('[data-action=verify]').trigger('click')
    await confirm(w)
    await submit(w)
    expect(api.verifyRenewal).toHaveBeenCalledWith(15)
    expect(api.retryTransitOrder).not.toHaveBeenCalled()
    expect(api.recordOfflineOrderPayment).not.toHaveBeenCalled()
  })

  it('刷新订单金额后旧审批失效', async () => {
    const w = render()
    await w.get('[data-action=credit]').trigger('click')
    await w.get('input:not([type])').setValue('已核对')
    await confirm(w)
    expect(disabled(w)).toBe(false)
    await w.setProps({ order: { ...order, total_amount: '2000.00' } })
    expect(w.get('dialog').element.open).toBe(false)
    await submit(w)
    expect(api.approveOrderCredit).not.toHaveBeenCalled()
  })
})
