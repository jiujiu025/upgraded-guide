<script setup>
// 销售自助注册：提交申请 → 等超级管理员同意 → 才能登录销售工作台。
// 后端只建 is_active=False 的账号且不返回会话，所以这里没有"注册即登录"这一步，
// 成功后停在"待审核"状态页，不去碰任何需要登录的接口。
import { computed, reactive, ref } from 'vue'
import { ArrowRight, ArrowLeft, CheckCircle2, LockKeyhole, Phone, Ticket, UserRound } from 'lucide-vue-next'
import { useRouter } from 'vue-router'
import { registerSales } from '../api'
import BrandLogo from './BrandLogo.vue'
import ImageCaptcha from './ImageCaptcha.vue'

const router = useRouter()
const form = reactive({ username: '', display_name: '', phone: '', note: '', password: '', confirmPassword: '' })
const show = ref(false)
const busy = ref(false)
const error = ref('')
const submitted = ref(false)
// 后端只有这四种拒绝理由会走到这里：验证码、重名、格式、开关关闭。
// 不把"用户名已存在"翻译出来——那等于开放一份员工用户名清单。
const captchaRef = ref(null)
const canSubmit = computed(() => !busy.value)

function validate() {
  const username = form.username.trim().toLowerCase()
  if (!/^[a-z0-9][a-z0-9_.-]{2,79}$/.test(username)) return '用户名需为 3-80 位小写字母、数字、点、下划线或短横线'
  if (!form.display_name.trim()) return '请填写真实姓名'
  if (!/^\+?\d{6,20}$/.test(form.phone.replace(/[\s\-()]/g, ''))) return '请填写可联系的手机号'
  if (form.password.length < 10 || form.password.length > 128) return '密码长度需为 10-128 位'
  if (!/[a-z]/.test(form.password) || !/[A-Z]/.test(form.password) || !/\d/.test(form.password) || !/[^A-Za-z0-9]/.test(form.password)) return '密码必须包含大小写字母、数字和特殊字符'
  if (form.password !== form.confirmPassword) return '两次输入的密码不一致'
  return ''
}

async function submit() {
  const invalid = validate()
  if (invalid) { error.value = invalid; return }
  const captcha = captchaRef.value?.answer()
  if (!captcha) { error.value = '请先点选图片完成安全验证'; return }
  error.value = ''
  busy.value = true
  try {
    await registerSales({
      username: form.username.trim().toLowerCase(),
      password: form.password,
      display_name: form.display_name.trim(),
      phone: form.phone.replace(/[\s\-()]/g, ''),
      note: form.note.trim() || null,
      captcha_token: captcha.token,
      captcha_selection: captcha.selection,
    })
    submitted.value = true
  } catch (requestError) {
    error.value = requestError.userMessage || requestError.message || '申请提交失败，请稍后重试'
    // 验证码一次性：失败后服务端已把这道题标记用掉，必须换题。
    captchaRef.value?.refresh()
  } finally { busy.value = false }
}
</script>

<template>
  <section class="auth-page">
    <div class="auth-aside">
      <p class="eyebrow">SALES ONBOARDING</p>
      <h1>成为玖玖IP的<br /><span>销售伙伴。</span></h1>
      <p>提交资料后由运营审核，通过即可登录销售工作台，拥有自己的邀请码和客户池。</p>
      <ul class="aside-points">
        <li><CheckCircle2 :size="15" /> 审核通过后自动获得专属邀请链接</li>
        <li><CheckCircle2 :size="15" /> 客户走你的链接注册，归属自动记在你名下</li>
        <li><CheckCircle2 :size="15" /> 到期提醒、续费、业绩看板开箱即用</li>
      </ul>
    </div>
    <div class="auth-card" :class="{ 'register-card': !submitted }">
      <BrandLogo class="auth-brand-logo" full eager />
      <template v-if="submitted">
        <div class="pending-block">
          <CheckCircle2 :size="34" />
          <h2>申请已提交</h2>
          <p>资料已送达运营审批。审核通过后，用你刚才设置的用户名和密码登录即可。</p>
          <p class="pending-hint">通常 1 个工作日内处理。如果迟迟没有结果，把用户名发给对接的运营同事催一下。</p>
        </div>
        <button class="button full-button" type="button" @click="router.push('/sales/login')">去销售登录页 <ArrowRight :size="16" /></button>
        <button class="recovery-link" type="button" @click="submitted = false">资料填错了，重新提交</button>
      </template>
      <template v-else>
        <h2>申请销售账号</h2>
        <p class="auth-muted">提交后需要运营审核，通过前无法登录。</p>
        <div class="register-grid">
          <label class="field"><span>用户名</span><div class="input-wrap"><UserRound :size="17" /><input v-model="form.username" autocomplete="username" maxlength="80" placeholder="小写字母、数字及 . _ -" required /></div></label>
          <label class="field"><span>真实姓名</span><div class="input-wrap"><UserRound :size="17" /><input v-model="form.display_name" autocomplete="name" maxlength="120" placeholder="客户和同事看到的名字" required /></div></label>
          <label class="field full-field"><span>手机号</span><div class="input-wrap"><Phone :size="17" /><input v-model="form.phone" autocomplete="tel" maxlength="40" placeholder="运营联系你用，必填" required /></div></label>
          <label class="field full-field"><span>申请理由（选填，但写清楚审核更快）</span><div class="input-wrap"><Ticket :size="17" /><input v-model="form.note" maxlength="500" placeholder="如：做跨境直播客户 3 年，现有客户 20 家" /></div></label>
          <label class="field full-field"><span>密码</span><div class="input-wrap"><LockKeyhole :size="17" /><input v-model="form.password" :type="show ? 'text' : 'password'" autocomplete="new-password" maxlength="128" placeholder="至少 10 位，包含四类字符" required /><button type="button" class="input-action" :aria-label="show ? '隐藏密码' : '显示密码'" @click="show = !show">{{ show ? '隐藏' : '显示' }}</button></div></label>
          <label class="field full-field"><span>确认密码</span><div class="input-wrap"><LockKeyhole :size="17" /><input v-model="form.confirmPassword" :type="show ? 'text' : 'password'" autocomplete="new-password" maxlength="128" placeholder="再次输入密码" required /></div></label>
          <div class="captcha-field"><ImageCaptcha ref="captchaRef" /></div>
        </div>
        <p class="password-hint">密码须包含大写字母、小写字母、数字和特殊字符；审核通过后随时可在工作台修改。</p>
        <p v-if="error" class="form-error" role="alert">{{ error }}</p>
        <button class="button full-button" :disabled="!canSubmit" type="button" @click="submit">{{ busy ? '正在提交…' : '提交申请' }} <ArrowRight :size="16" /></button>
        <button class="recovery-link" type="button" @click="router.push('/sales/login')"><ArrowLeft :size="13" /> 已有账号，去登录</button>
      </template>
    </div>
  </section>
</template>

<style scoped>
.register-card { width: 100%; }
.register-grid .field, .input-wrap { min-width: 0; }
.captcha-field { grid-column: 1 / -1; margin-top: 4px; }
.input-wrap input { min-height: 0; padding: 0; }
.recovery-link { display: flex; align-items: center; justify-content: center; gap: 5px; justify-self: center; margin-top: 14px; color: #397e73; font-size: 12px; }
.aside-points { display: grid; gap: 10px; margin: 24px 0 0; padding: 0; list-style: none; color: #9ab3ae; font-size: 13px; }
.aside-points li { display: flex; align-items: center; gap: 8px; }
.aside-points svg { color: var(--cyan); flex: none; }
.pending-block { display: grid; justify-items: center; gap: 10px; padding: 22px 6px 26px; text-align: center; }
.pending-block svg { color: #1f9d84; }
.pending-block h2 { margin: 4px 0 0; }
.pending-block p { margin: 0; color: #5d7771; font-size: 13px; line-height: 1.7; max-width: 340px; }
.pending-hint { color: #8a7355 !important; font-size: 12px !important; }
</style>
