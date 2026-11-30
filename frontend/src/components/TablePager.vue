<script setup>
// 通用翻页条：序号区间 + 页码 + 首尾页。
//
// 为什么抽组件：客户管理、订单中心、我的线路各自的翻页长得不一样，
// 有的只有上一页/下一页（点去第 20 页要点 19 次），有的干脆没有。
// 统一成一套，客户在哪一页看到的操作都一样。
import { computed } from 'vue'
import { ChevronLeft, ChevronRight } from 'lucide-vue-next'

const props = defineProps({
  page: { type: Number, required: true },
  total: { type: Number, default: 0 },
  pageSize: { type: Number, default: 20 },
  // 本页实际条数：最后一页可能不满，序号区间要用它算而不是 pageSize
  count: { type: Number, default: 0 },
  unit: { type: String, default: '条' },
})
const emit = defineEmits(['change'])

const pageCount = computed(() => Math.max(1, Math.ceil(props.total / props.pageSize)))
const rangeStart = computed(() => (props.page - 1) * props.pageSize + 1)
const rangeEnd = computed(() => (props.page - 1) * props.pageSize + Math.max(props.count, 0))

// 页码序列：首尾常驻 + 当前页前后各一页，其余折叠成省略号。
// 几十页时把页码全平铺出来反而没人点得准。
const items = computed(() => {
  const total = pageCount.value
  const current = props.page
  if (total <= 7) return Array.from({ length: total }, (_, i) => i + 1)
  const list = [1]
  const start = Math.max(2, current - 1)
  const end = Math.min(total - 1, current + 1)
  if (start > 2) list.push('…')
  for (let i = start; i <= end; i += 1) list.push(i)
  if (end < total - 1) list.push('…')
  list.push(total)
  return list
})

function go(next) {
  const target = Math.min(pageCount.value, Math.max(1, next))
  if (target !== props.page) emit('change', target)
}
</script>

<template>
  <footer class="pager">
    <span class="pager-info">
      共 <b>{{ total }}</b> {{ unit }}
      <template v-if="total">
        · 第 {{ page }} / {{ pageCount }} 页（{{ rangeStart }}–{{ rangeEnd }}）
      </template>
    </span>
    <div class="pager-btns">
      <button type="button" :disabled="page <= 1" @click="go(1)">首页</button>
      <button type="button" :disabled="page <= 1" aria-label="上一页" @click="go(page - 1)">
        <ChevronLeft :size="14" />
      </button>
      <template v-for="(item, index) in items" :key="index">
        <span v-if="item === '…'" class="gap">…</span>
        <button v-else type="button" :class="{ on: item === page }" @click="go(item)">{{ item }}</button>
      </template>
      <button type="button" :disabled="page >= pageCount" aria-label="下一页" @click="go(page + 1)">
        <ChevronRight :size="14" />
      </button>
      <button type="button" :disabled="page >= pageCount" @click="go(pageCount)">末页</button>
    </div>
  </footer>
</template>

<style scoped>
.pager{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;padding:11px 14px;border-top:1px solid #e5ebe8;background:#f9fbfa;font-size:11px}
.pager-info{color:#71847e;font-variant-numeric:tabular-nums}
.pager-info b{color:#2c4338;font-size:12px}
.pager-btns{display:flex;align-items:center;gap:4px}
.pager-btns button{display:inline-grid;place-items:center;min-width:30px;height:30px;padding:0 8px;border:1px solid #d6e1db;border-radius:5px;background:#fff;color:#4a6159;font-size:11px;font-weight:600;font-variant-numeric:tabular-nums;font-family:inherit;transition:border-color .14s,background .14s}
.pager-btns button:hover:not(:disabled):not(.on){border-color:#9ec9b8;background:#f4faf7;color:#14584b}
.pager-btns button.on{border-color:#227f70;background:#eaf7f1;color:#14584b;box-shadow:inset 0 0 0 1px #227f70;cursor:default}
.pager-btns button:disabled{opacity:.35;cursor:not-allowed}
.pager-btns .gap{padding:0 2px;color:#a8b5b0;font-size:11px}
@media(max-width:560px){.pager{flex-direction:column;align-items:stretch}.pager-btns{justify-content:center;flex-wrap:wrap}}
</style>
