<script setup>
// 国家/地区旗帜：纯 CSS 画的圆形旗标，不引第三方图标库也不用 emoji。
// 为什么不直接上 emoji（🇺🇸）：Windows 不渲染国旗 emoji，会退化成 "US" 两个字母方块。
// 为什么不引 flag-icons 之类的包：一个后台页只用到十来个国家，引整套 250 面旗不划算，
// 而且 CDN 挂了就是一片空白。这里只画"能认出来"的简化版，认不出的国家退回字母圆章。
import { computed } from 'vue'

const props = defineProps({
  code: { type: String, default: '' },
  size: { type: Number, default: 26 },
})

const cc = computed(() => (props.code || '').trim().toUpperCase())
// 每面旗 = 底色 + 若干个独立图层。**图层必须各自一个元素**：
// 最早把 layers 数组全部 class 叠在同一个 span 上，::before/::after 各只能有一个，
// 多出来的层被后者覆盖——英国的红十字、德国的黑条、香港的白花全都不显示。
// 现在模板里 v-for 出 <i>，一层一个元素，z-index 按顺序叠。
const FLAGS = {
  US: { bg: '#ffffff', layers: ['stripe-red', 'canton-blue'] },
  GB: { bg: '#0a3d8f', layers: ['cross-white', 'cross-red'] },
  JP: { bg: '#ffffff', layers: ['sun-red'] },
  HK: { bg: '#de2910', layers: ['bauhinia-white'] },
  SG: { bg: '#ed2939', layers: ['sg-white', 'sg-crescent'] },
  KR: { bg: '#ffffff', layers: ['kr-taegeuk'] },
  DE: { bg: '#000000', layers: ['de-h'] },
  FR: { bg: '#0055a4', layers: ['fr-w'] },
  NL: { bg: '#ae1c28', layers: ['nl-w'] },
  CA: { bg: '#ffffff', layers: ['ca-bar-l', 'ca-bar-r', 'ca-leaf'] },
  AU: { bg: '#00247d', layers: ['au-stars'] },
  TW: { bg: '#fe0000', layers: ['tw-canton'] },
  MY: { bg: '#ffffff', layers: ['my-stripes', 'my-canton'] },
  TH: { bg: '#a51931', layers: ['th-w'] },
  VN: { bg: '#da251d', layers: ['vn-star'] },
  PH: { bg: '#0038a8', layers: ['ph-band', 'ph-triangle'] },
  ID: { bg: '#ce1126', layers: ['id-w'] },
  IN: { bg: '#ff9933', layers: ['in-w', 'in-chakra'] },
  RU: { bg: '#ffffff', layers: ['ru-b'] },
  BR: { bg: '#009c3b', layers: ['br-diamond'] },
  TR: { bg: '#e30a17', layers: ['tr-crescent'] },
  AE: { bg: '#ffffff', layers: ['ae-bar', 'ae-red'] },
}

const known = computed(() => Boolean(FLAGS[cc.value]))
const flag = computed(() => FLAGS[cc.value] || null)
const initials = computed(() => cc.value.slice(0, 2) || '??')
// 认不出的国家给一个稳定的字母圆章：颜色取 code 的字符和，保证同一国家每次同色。
const fallbackHue = computed(() => {
  let sum = 0
  for (const char of cc.value) sum += char.charCodeAt(0)
  return sum % 360
})
</script>

<template>
  <span
    class="flag"
    :class="{ known }"
    :style="{ width: `${size}px`, height: `${size}px`, background: flag ? flag.bg : undefined }"
    :title="code || undefined"
    role="img"
    :aria-label="`${code || '未知'} 旗帜`"
  >
    <template v-if="flag">
      <i v-for="layer in flag.layers" :key="layer" class="flag-layer" :class="layer"></i>
    </template>
    <span v-else class="flag-fallback" :style="{ background: `hsl(${fallbackHue} 34% 46%)` }">{{ initials }}</span>
  </span>
</template>

<style scoped>
/* 外圈负责裁成圆 + 描边，内层图层 absolute 铺满画旗。 */
.flag{position:relative;display:inline-grid;place-items:center;flex:none;border-radius:50%;overflow:hidden;background:#e6ece9;box-shadow:0 0 0 1px #00000014}

.flag-fallback{display:grid;place-items:center;width:100%;height:100%;color:#fff;font-size:9px;font-weight:700;letter-spacing:.02em}

/* 图层：每层一个 <i>，绝对定位铺满，靠 DOM 顺序叠（后写的在上）。
   一条通用规则 + 每条旗只描述"这一层画什么"，不再需要 ::before/::after。 */
.flag-layer{position:absolute;inset:0;pointer-events:none}

/* --- 美国：红白条纹 + 左上蓝块 --- */
.stripe-red{background-image:repeating-linear-gradient(to bottom,#b22234 0 11%,#fff 11% 22%)}
.canton-blue{inset:0 auto auto 0;width:52%;height:46%;background:#3c3b6e}

/* --- 英国：蓝底 + 白色十字 + 红色细十字 --- */
.cross-white{background:
  linear-gradient(to right,transparent 38%,#fff 38% 62%,transparent 62%),
  linear-gradient(to bottom,transparent 38%,#fff 38% 62%,transparent 62%)}
.cross-red{background:
  linear-gradient(to right,transparent 44%,#cf142b 44% 56%,transparent 56%),
  linear-gradient(to bottom,transparent 44%,#cf142b 44% 56%,transparent 56%)}

/* --- 日本：白底红日 --- */
.sun-red{inset:0;margin:auto;width:46%;height:46%;border-radius:50%;background:#bc002d}

/* --- 中国香港：红底白花（简化成白色圆花） --- */
.bauhinia-white{inset:0;margin:auto;width:42%;height:42%;border-radius:50%;background:#fff;opacity:.92}

/* --- 新加坡：下半白 + 左上月牙 --- */
.sg-white{inset:auto 0 0 0;height:50%;background:#fff}
.sg-crescent{inset:14% auto auto 14%;width:26%;height:26%;border-radius:50%;background:#fff;box-shadow:inset -3px 0 0 #ed2939}

/* --- 韩国：白底太极（红蓝各半圆） --- */
.kr-taegeuk{inset:0;margin:auto;width:48%;height:48%;border-radius:50%;background:linear-gradient(to bottom,#cd2e3a 50%,#0047a0 50%)}

/* --- 德国 / 法国 / 荷兰 / 俄罗斯 / 泰国：整幅渐变，一层画完 --- */
.de-h{background:linear-gradient(to bottom,#000 0 33%,#dd0000 33% 66%,#ffce00 66%)}
.fr-w{background:linear-gradient(to right,#0055a4 0 33%,#fff 33% 66%,#ef4135 66%)}
.nl-w{background:linear-gradient(to bottom,#ae1c28 0 33%,#fff 33% 66%,#21468b 66%)}
.ru-b{background:linear-gradient(to bottom,#fff 0 33%,#0039a6 33% 66%,#d52b1e 66%)}
.th-w{background:linear-gradient(to bottom,#a51931 0 17%,#f4f5f8 17% 33%,#2d2a4a 33% 67%,#f4f5f8 67% 83%,#a51931 83%)}

/* --- 加拿大：两道红边 + 红枫 --- */
.ca-bar-l{inset:0 auto 0 0;width:26%;background:#ff0000}
.ca-bar-r{inset:0 0 0 auto;width:26%;background:#ff0000}
.ca-leaf{inset:0;margin:auto;width:22%;height:26%;background:#ff0000;clip-path:polygon(50% 0,62% 34%,88% 30%,70% 52%,92% 64%,60% 68%,64% 100%,50% 80%,36% 100%,40% 68%,8% 64%,30% 52%,12% 30%,38% 34%)}

/* --- 澳大利亚：深蓝底 + 星点 --- */
.au-stars{background:
  radial-gradient(circle at 30% 72%,#fff 0 5%,transparent 5.5%),
  radial-gradient(circle at 72% 42%,#fff 0 4%,transparent 4.5%),
  radial-gradient(circle at 82% 70%,#fff 0 3%,transparent 3.5%),
  radial-gradient(circle at 20% 30%,#fff 0 4%,transparent 4.5%)}

/* --- 中国台湾：红底左上蓝块 --- */
.tw-canton{inset:0 auto auto 0;width:54%;height:52%;background:#000095}

/* --- 马来西亚：红白条纹 + 左上蓝块 --- */
.my-stripes{background:repeating-linear-gradient(to bottom,#cc0001 0 14%,#fff 14% 28%)}
.my-canton{inset:0 auto auto 0;width:52%;height:50%;background:#010066}

/* --- 越南：红底黄星 --- */
.vn-star{inset:0;margin:auto;width:44%;height:44%;background:#ff0;clip-path:polygon(50% 0,61% 35%,98% 35%,68% 57%,79% 91%,50% 70%,21% 91%,32% 57%,2% 35%,39% 35%)}

/* --- 菲律宾：蓝红两半 + 左侧黄三角 --- */
.ph-band{background:linear-gradient(to bottom,#0038a8 0 50%,#ce1126 50%)}
.ph-triangle{inset:0 auto 0 0;width:46%;background:#fcd116;clip-path:polygon(0 0,100% 50%,0 100%)}

/* --- 印度尼西亚：红白 --- */
.id-w{background:linear-gradient(to bottom,#ce1126 0 50%,#fff 50%)}

/* --- 印度：橙白绿 + 中心轮 --- */
.in-w{background:linear-gradient(to bottom,#ff9933 0 33%,#fff 33% 66%,#138808 66%)}
.in-chakra{inset:0;margin:auto;width:24%;height:24%;border-radius:50%;border:2px solid #000080}

/* --- 巴西：绿底黄菱 --- */
.br-diamond{inset:0;margin:auto;width:64%;height:64%;background:#ffdf00;transform:rotate(45deg)}

/* --- 土耳其：红底月牙 --- */
.tr-crescent{inset:50% auto auto 24%;transform:translateY(-50%);width:34%;height:40%;border-radius:50%;background:#fff;box-shadow:inset -4px 0 0 #e30a17}

/* --- 阿联酋：绿白黑横条 + 左侧红竖条 --- */
.ae-bar{background:linear-gradient(to bottom,#00732f 0 33%,#fff 33% 66%,#000 66%)}
.ae-red{inset:0 auto 0 0;width:30%;background:#ff0000}
</style>
