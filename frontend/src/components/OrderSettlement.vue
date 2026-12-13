<script setup>
import { computed, reactive, ref, watch } from 'vue'
import { Check, ClipboardCheck, X } from 'lucide-vue-next'
import { approveOrderCredit, previewOrderRefund, recordOfflineOrderPayment, recordOrderRefund,
         retryTransitOrder, verifyRenewal } from '../api'

const props = defineProps({ order: { type: Object, required: true } })
const emit = defineEmits(['changed'])
const dialog = ref(null)
const busy = ref(false)
const error = ref('')
const quote = ref(null)
const action = ref('')
const form = reactive({ reference: '', reason: '', confirmed: false })
const actions = computed(() => {
  const o = props.order
  if (o.source_type === 'resource_pool') return {}
  const list = {}
  if (o.payment_status === 'credit_approved' || (o.payment_status === 'unpaid' &&
      ['pending_payment', 'pending_confirm', 'renewal'].includes(o.status))) list.receive = '登记到账'
  if (o.payment_status === 'unpaid' && o.payment_method === 'contact_manager' &&
      ['pending_confirm', 'renewal'].includes(o.status)) list.credit = '批准赊账'
  if (['renewal_pending', 'renewal_exception'].includes(o.status)) list.verify = '核查上游续费'
  if (['pending_transit', 'partially_delivered'].includes(o.status)) list.transit = '补配中转'
  if (['paid', 'manually_confirmed', 'partially_refunded'].includes(o.payment_status) && o.status !== 'renewal_pending') {
    if (o.status === 'partially_delivered') list.partial = '退未交付部分'
    list.refund = o.status === 'partially_refunded' ? '退剩余实收' : '全额退款'
  }
  return list
})
const refund = computed(() => ['partial', 'refund'].includes(action.value))
const external = computed(() => refund.value && quote.value?.channel !== 'balance')
const amount = computed(() => {
  if (!refund.value) return Math.round(Number(props.order.total_amount) * 100)
  return action.value === 'partial' ? quote.value?.undelivered_cents : quote.value?.remaining_cents
})
const canSubmit = computed(() => {
  if (busy.value || !actions.value[action.value] || !form.confirmed) return false
  if (['transit', 'verify'].includes(action.value)) return true
  if (form.reason.length < 2 || !Number.isSafeInteger(amount.value) || amount.value <= 0) return false
  if (action.value === 'partial' && !(Number.isInteger(quote.value?.missing) && quote.value.missing > 0)) return false
  return !(external.value || action.value === 'receive') || form.reference.length >= 2
})
// 列表刷新后不能把旧金额的确认沿用到新状态或另一笔订单。
watch(() => [props.order.id, props.order.status, props.order.payment_status, props.order.total_amount], () => {
  if (dialog.value?.open) dialog.value.close()
  form.confirmed = false
  action.value = ''
  quote.value = null
})
const acknowledgement = computed(() => {
  if (action.value === 'receive') return '确认已足额到账，凭证已核对'
  if (action.value === 'credit') return '确认先交付并记录欠款，到账前不计佣'
  if (action.value === 'verify') return '只查询上游结果，不再次发起续费'
  if (action.value === 'transit') return '仅补配已购资源，不重新采购'
  return external.value ? '已在原渠道完成退款，现登记凭证' : '确认退回原付款钱包'
})

async function open(key) {
  if (busy.value) return
  action.value = key
  Object.assign(form, { reference: '', reason: '', confirmed: false })
  error.value = ''
  quote.value = null
  dialog.value.showModal()
  if (!refund.value) return
  busy.value = true
  try {
    quote.value = (await previewOrderRefund(props.order.id)).data
    if (!amount.value) error.value = '没有可退金额，请刷新订单'
  } catch (err) { error.value = err.userMessage || '无法核对原收款' }
  finally { busy.value = false }
}

async function submit() {
  if (!canSubmit.value) return
  const id = props.order.id
  busy.value = true
  error.value = ''
  try {
    if (action.value === 'credit') await approveOrderCredit(id, { amount_cents: amount.value, reason: form.reason })
    else if (action.value === 'receive') await recordOfflineOrderPayment(id, {
      confirmed_received: true, external_reference: form.reference, remark: form.reason,
    })
    else if (action.value === 'verify') await verifyRenewal(id)
    else if (action.value === 'transit') await retryTransitOrder(id)
    else await recordOrderRefund(id, {
      refund_already_completed: true, scope: action.value === 'partial' ? 'undelivered' : 'full',
      expected_quantity: action.value === 'partial' ? quote.value.missing : undefined,
      expected_amount_cents: amount.value, reason: form.reason, external_reference: form.reference || null,
    })
    dialog.value?.close()
    emit('changed')
  } catch (err) { error.value = err.userMessage || '处理失败，请核对最新状态' }
  finally { busy.value = false }
}
</script>

<template>
  <div v-if="Object.keys(actions).length" class="settlement">
    <button v-for="(label, key) in actions" :key="key" type="button" class="operation" :data-action="key" :disabled="busy" @click="open(key)">
      <ClipboardCheck :size="14" />{{ label }}
    </button>
    <dialog ref="dialog" class="settle-dialog" :aria-label="actions[action]" @cancel="busy && $event.preventDefault()">
      <form class="settle-form" @submit.prevent="submit">
        <header><strong>{{ actions[action] }}</strong><button type="button" aria-label="关闭" :disabled="busy" @click="dialog.close()"><X :size="18" /></button></header>
        <div>{{ order.order_no }} · 客户 #{{ order.customer_id }}</div>
        <strong v-if="amount && !['transit', 'verify'].includes(action)">¥{{ (amount / 100).toFixed(2) }} <template v-if="action === 'partial'">· 未交付 {{ quote.missing }} 条</template></strong>
        <p v-if="action === 'refund' && order.order_type === 'purchase'">本单已开通线路将立即停用，相关资源等待管理员处置。</p>
        <label v-if="action === 'receive' || external">{{ external ? '退款' : '收款' }}凭证号<input v-model.trim="form.reference" required minlength="2" maxlength="100" /></label>
        <label v-if="!['verify', 'transit'].includes(action)">{{ action === 'receive' ? '收款备注' : '原因' }}<input v-model.trim="form.reason" required minlength="2" maxlength="500" /></label>
        <label class="ack"><input v-model="form.confirmed" type="checkbox" required :disabled="busy || (refund && !amount)" />{{ acknowledgement }}</label>
        <p v-if="error" role="alert">{{ error }}</p>
        <button type="submit" class="confirm" :disabled="!canSubmit"><Check :size="16" />{{ busy ? '处理中…' : actions[action] }}</button>
      </form>
    </dialog>
  </div>
</template>

<style scoped>
.settlement,.operation,.confirm,.ack,.settle-form header{display:flex;align-items:center;gap:6px}
.settlement{flex-wrap:wrap;gap:10px;min-width:116px}
.operation{background:none;border:0;color:#176746;font-size:12px;padding:5px 0;white-space:nowrap;cursor:pointer}
.operation[data-action=refund],.settle-form p{color:#a24133}
.settle-dialog{width:min(420px,calc(100% - 32px));max-height:90vh;padding:22px;border:1px solid #d5e3dc;border-radius:8px;color:#243f35;white-space:normal;margin:auto}
.settle-dialog::backdrop{background:#10231d73}
.settle-form{display:grid;gap:14px;font-size:14px;text-align:left;line-height:1.5;overflow-wrap:anywhere}
.settle-form header{justify-content:space-between;font-size:17px}
.settle-form input:not([type=checkbox]){width:100%;padding:9px;border:1px solid #bccfc5;border-radius:5px;margin-top:5px}
.settle-form input[type=checkbox]{width:16px;height:16px;flex:none;accent-color:#176746}
.confirm{justify-content:center;background:#176746;color:white;padding:10px;border-radius:5px}
.confirm:disabled{opacity:.55}
</style>
