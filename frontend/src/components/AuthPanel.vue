<script setup>
import { computed, onMounted, reactive, ref } from 'vue'
import { ArrowRight, Check, Eye, EyeOff, LockKeyhole, Mail, Phone, Ticket, UserRound } from 'lucide-vue-next'
import { useRoute, useRouter } from 'vue-router'
import { passwordPathForPortal, sessionFor } from '../api/session'
import { getAuthMe, getCustomerMe, getInviteCodeCheck, login, register } from '../api'
import BrandLogo from './BrandLogo.vue'
import ImageCaptcha from './ImageCaptcha.vue'

const props = defineProps({ portal: { type: String, default: 'customer' } })
const route = useRoute()
const router = useRouter()
const isRegister = ref(route.meta.section === 'register')
const account = ref('')
const password = ref('')
const registerForm = reactive({ username: '', password: '', confirmPassword: '', name: '', email: '', phone: '' })
// 销售邀请码：走谁的码注册，客户就归谁。URL 带 ?invite= 自动填入。
const inviteCode = ref(typeof route.query.invite === 'string' ? route.query.invite.trim().toUpperCase() : '')
const inviterName = ref('')
const inviteChecked = ref(false)
const inviteChecking = ref(false)

// 注册入口两种：普通注册（不填码 → 客户归公海，管理员分配）和邀请码注册
// （走销售的专属链接）。同一套表单，只用两个按钮区分意图，避免客户在注册页
// 再挑一次"我该点哪个"，也不需要销售教客户怎么填码。
const isInviteRegister = computed(() => Boolean(inviteCode.value.trim()))

async function checkInvite(raw) {
  const code = String(raw || '').trim().toUpperCase()
  inviterName.value = ''
  inviteChecked.value = false
  if (!code) return
  inviteChecking.value = true
  try {
    const { data } = await getInviteCodeCheck(code)
    inviteChecked.value = true
    if (data.valid) inviterName.value = data.inviter_name || ''
  } catch {
    // 校验接口失败不阻塞注册：后端会在注册事务里再判一次。
  } finally { inviteChecking.value = false }
}
// 销售把链接发到微信，客户可能只带 ?invite= 进来；也兼容直接粘贴整条链接。
function normalizeInviteInput(value) {
  const text = String(value || '').trim()
  const matched = text.match(/[?&]invite=([^&#\s]+)/i)
  return (matched ? decodeURIComponent(matched[1]) : text).trim().toUpperCase()
}
function onInviteInput() {
  inviteCode.value = normalizeInviteInput(inviteCode.value).slice(0, 12)
  inviterName.value = ''
  inviteChecked.value = false
}
async function confirmInvite() {
  await checkInvite(inviteCode.value)
  if (inviteChecked.value && inviterName.value) {
    error.value = ''
    return
  }
  error.value = inviteChecking.value ? '正在校验邀请码…' : inviteCode.value ? '邀请码无效或已停用，请向销售确认' : '请输入销售给你的邀请码'
}
function pasteInvite() {
  // 剪贴板在非 HTTPS 或用户拒绝授权时不可用：静默失败，让客户手动粘贴。
  navigator.clipboard?.readText?.().then((text) => {
    const code = normalizeInviteInput(text)
    if (code) { inviteCode.value = code.slice(0, 12); checkInvite(code) }
  }).catch(() => {})
}
onMounted(() => { if (isRegister.value) checkInvite(inviteCode.value) })
// 注册成功后把 ?invite= 从地址栏摘掉：这条链接会留在浏览器历史里，
// 换个人用这台设备就能顺着码查到归属销售。
async function stripInviteQuery() {
  if (typeof route.query.invite === 'string' && route.query.invite.trim()) {
    await router.replace({ query: { ...route.query, invite: undefined } })
  }
}
const show = ref(false)
const busy = ref(false)
const error = ref('')
// 图形验证码：后端强制校验，前端只负责把 token 与选中的格子原样交回去。
const captchaRef = ref(null)
const portalCopy = computed(() => ({
  customer: { eyebrow: 'CUSTOMER PORTAL', headline: '把每一次连接，', highlight: '留在自己的业务里。', description: '登录玖玖IP客户中心，查看订单、线路交付和订阅信息。', title: '欢迎回来', hint: '使用客户账号登录客户中心。' },
  admin: { eyebrow: 'ADMIN CONSOLE', headline: '运营管理，', highlight: '从专属入口开始。', description: '管理员账号请通过此入口进入运营工作台。', title: '管理员登录', hint: '仅管理员和超级管理员账号可进入。' },
  sales: { eyebrow: 'SALES WORKSPACE', headline: '客户服务，', highlight: '从专属入口开始。', description: '销售账号请通过此入口进入销售工作台。', title: '销售登录', hint: '仅销售账号可进入销售工作台。' },
})[props.portal] || {})
const roleHome = (role) => role === 'customer' ? '/client' : role === 'sales' ? '/sales' : ['admin', 'super_admin'].includes(role) ? '/admin' : '/'
// 登录后允许回到官网页面：客户从「登录查看价格」进来时带着 /products/... 的 redirect，
// 如果这里不放行，登录完会被扔到客户中心，等于白点一次。
const isSitePath = (path) => path.startsWith('/') && !path.startsWith('//') && !path.startsWith('/admin') && !path.startsWith('/sales') && !path.startsWith('/client')
const canOpen = (role, path) => (role === 'customer' && (path.startsWith('/client') || isSitePath(path))) || (role === 'sales' && path.startsWith('/sales')) || (['admin', 'super_admin'].includes(role) && path.startsWith('/admin')) || path === '/checkout'

async function submit(intent = 'plain') {
  if (isRegister.value) return submitRegister(intent)
  if (!account.value || password.value.length < 8) { error.value = '请输入账号，并确保密码不少于 8 位'; return }
  error.value = ''
  busy.value = true
  try {
    const portal = props.portal
    const { data: { user: verifiedUser } } = await login({ username: account.value.trim(), password: password.value }, portal)
    // 管理员重置过密码 / 首次登录：业务接口会被后端 428 拦住，先来改密。
    if (verifiedUser.must_change_password) {
      await router.replace(passwordPathForPortal(portal))
      return
    }
    if (verifiedUser.role === 'customer') await getCustomerMe()
    const redirect = typeof route.query.redirect === 'string' ? route.query.redirect : ''
    await router.replace(redirect && canOpen(verifiedUser.role, redirect) ? redirect : roleHome(verifiedUser.role))
  } catch (requestError) {
    error.value = requestError.userMessage || '登录失败，请稍后重试'
  } finally { busy.value = false }
}

async function establishCustomerSession() {
  const { data: verifiedUser } = await getAuthMe()
  if (verifiedUser.role !== 'customer') throw new Error('注册账号角色异常')
  await getCustomerMe()
  sessionFor('customer').user = verifiedUser
  await router.replace('/client')
}

function validateRegister() {
  const username = registerForm.username.trim().toLowerCase()
  if (!/^[a-z0-9][a-z0-9_.-]{2,79}$/.test(username)) return '用户名需为 3-80 位小写字母、数字、点、下划线或短横线'
  if (registerForm.password.length < 10 || registerForm.password.length > 128) return '密码长度需为 10-128 位'
  if (!/[a-z]/.test(registerForm.password) || !/[A-Z]/.test(registerForm.password) || !/\d/.test(registerForm.password) || !/[^A-Za-z0-9]/.test(registerForm.password)) return '密码必须包含大小写字母、数字和特殊字符'
  if (registerForm.password !== registerForm.confirmPassword) return '两次输入的密码不一致'
  if (!registerForm.name.trim() || registerForm.name.trim().length > 120) return '请输入 1-120 个字符的客户名称'
  if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(registerForm.email.trim()) || registerForm.email.trim().length > 160) return '请输入有效的邮箱地址'
  if (registerForm.phone.trim().length > 40) return '联系电话不能超过 40 个字符'
  const code = inviteCode.value.trim().toUpperCase()
  if (code && !/^[0-9A-Z]{4,12}$/.test(code)) return '邀请码格式不正确（4-12 位数字或大写字母）'
  return ''
}

async function submitRegister(intent = 'plain') {
  // 邀请码注册和普通注册走同一个接口，区别只在"允不允许空着交"。
  // 销售从微信把链接发出去，客户点进去就该是邀请码注册，不能被空码糊成公海客户。
  if (intent === 'invite' && !inviteCode.value.trim()) {
    error.value = '请输入销售给你的邀请码，或改用普通注册'
    return
  }
  const validationError = validateRegister()
  if (validationError) { error.value = validationError; return }
  const captcha = captchaRef.value?.answer()
  if (!captcha) { error.value = '请先点选图片完成安全验证'; return }
  error.value = ''
  busy.value = true
  try {
    const { data } = await register({
      username: registerForm.username.trim().toLowerCase(),
      password: registerForm.password,
      name: registerForm.name.trim(),
      email: registerForm.email.trim().toLowerCase(),
      phone: registerForm.phone.trim() || null,
      invite_code: inviteCode.value.trim().toUpperCase() || null,
      captcha_token: captcha.token,
      captcha_selection: captcha.selection,
    })
    await establishCustomerSession()
    // 注册成功后把 ?invite= 从地址栏摘掉：这条链接整晚挂在浏览器历史里，
    // 谁拿到设备都能顺着码查到归属销售。
    await stripInviteQuery()
  } catch (requestError) {
    error.value = requestError.userMessage || requestError.message || '注册失败，请检查填写内容后重试'
    // 验证码是一次性的：这道题在服务端已经用掉或作废了，换一题再试。
    captchaRef.value?.refresh()
  } finally { busy.value = false }
}
</script>

<template>
  <section class="auth-page" :class="{ 'staff-auth-page': portal !== 'customer' }">
    <div class="auth-aside">
      <p class="eyebrow">{{ portalCopy.eyebrow }}</p>
      <h1>{{ portalCopy.headline }}<br /><span>{{ portalCopy.highlight }}</span></h1>
      <p>{{ portalCopy.description }}</p>
    </div>
    <form class="auth-card" :class="{ 'register-card': isRegister }" @submit.prevent="submit()">
      <BrandLogo class="auth-brand-logo" full eager />
      <div v-if="portal === 'customer'" class="auth-tabs">
        <button type="button" :class="{ active: !isRegister }" @click="isRegister = false; error = ''">登录</button>
        <button type="button" :class="{ active: isRegister }" @click="isRegister = true; error = ''">注册</button>
      </div>
      <template v-if="isRegister">
        <h2>创建客户账号</h2>
        <p class="auth-muted">注册后将自动登录并进入客户中心。</p>
        <div class="register-grid">
          <label class="field"><span>用户名</span><div class="input-wrap"><UserRound :size="17" /><input v-model="registerForm.username" autocomplete="username" maxlength="80" placeholder="小写字母、数字及 . _ -" required /></div></label>
          <label class="field"><span>客户名称</span><div class="input-wrap"><UserRound :size="17" /><input v-model="registerForm.name" autocomplete="organization" maxlength="120" placeholder="企业或个人名称" required /></div></label>
          <label class="field"><span>邮箱</span><div class="input-wrap"><Mail :size="17" /><input v-model="registerForm.email" type="email" autocomplete="email" maxlength="160" placeholder="name@example.com" required /></div></label>
          <label class="field"><span>联系电话（可选）</span><div class="input-wrap"><Phone :size="17" /><input v-model="registerForm.phone" autocomplete="tel" maxlength="40" placeholder="手机号或座机" /></div></label>
          <div class="field full-field invite-block" :class="{ 'invite-block-on': isInviteRegister }">
            <span class="invite-label">邀请码 <template v-if="isInviteRegister">· 已进入邀请码注册</template><template v-else>（选填，有销售对接请填）</template></span>
            <div class="input-wrap invite-input">
              <Ticket :size="17" />
              <input v-model="inviteCode" maxlength="12" placeholder="8 位邀请码，或直接粘贴销售发的注册链接" @input="onInviteInput" @paste="pasteInvite" />
              <button type="button" class="input-action invite-confirm" :disabled="inviteChecking || !inviteCode.trim()" @click="confirmInvite">{{ inviteChecking ? '校验中…' : '确认' }}</button>
            </div>
            <p v-if="inviterName" class="invite-hint"><Check :size="13" /> 邀请人：{{ inviterName }}，注册后由 TA 为您服务。</p>
            <p v-else-if="inviteChecked && inviteCode" class="invite-hint invite-hint-muted">该邀请码已失效，仍可注册，稍后由管理员为您分配服务人员。</p>
            <p v-else-if="!inviteCode" class="invite-hint invite-hint-muted">没有邀请码也可以注册，我们会安排专人与你对接。</p>
          </div>
          <label class="field full-field"><span>密码</span><div class="input-wrap"><LockKeyhole :size="17" /><input v-model="registerForm.password" :type="show ? 'text' : 'password'" autocomplete="new-password" maxlength="128" placeholder="至少 10 位，包含四类字符" required /><button type="button" class="input-action" :aria-label="show ? '隐藏密码' : '显示密码'" @click="show = !show"><EyeOff v-if="show" :size="16" /><Eye v-else :size="16" /></button></div></label>
          <label class="field full-field"><span>确认密码</span><div class="input-wrap"><LockKeyhole :size="17" /><input v-model="registerForm.confirmPassword" :type="show ? 'text' : 'password'" autocomplete="new-password" maxlength="128" placeholder="再次输入密码" required /></div></label>
          <div class="captcha-field">
            <ImageCaptcha ref="captchaRef" />
          </div>
        </div>
        <p class="password-hint">密码须包含大写字母、小写字母、数字和特殊字符。</p>
        <p v-if="error" class="form-error" role="alert">{{ error }}</p>
        <div class="register-actions">
          <button v-if="isInviteRegister" class="button full-button" :disabled="busy" type="button" @click="submit('invite')">{{ busy ? '正在创建账号…' : `用邀请码注册${inviterName ? `（${inviterName}）` : ''}` }} <ArrowRight :size="16" /></button>
          <button v-else class="button full-button" :disabled="busy" type="button" @click="submit('plain')">{{ busy ? '正在创建账号…' : '注册并进入客户中心' }} <ArrowRight :size="16" /></button>
        </div>
        <p v-if="isInviteRegister" class="invite-switch">不想绑定这位销售？<button type="button" @click="inviteCode = ''; inviteChecked = false; inviterName = ''; error = ''">清除邀请码，普通注册</button></p>
        <p v-else class="invite-switch">有销售给你的专属链接或邀请码？<button type="button" @click="pasteInvite">从剪贴板读取</button>，粘贴到上面的邀请码框</p>
      </template>
      <template v-else>
        <h2>{{ portalCopy.title }}</h2>
        <p class="auth-muted">{{ portalCopy.hint }}</p>
        <label class="field"><span>用户名</span><div class="input-wrap"><UserRound :size="17" /><input v-model="account" autocomplete="username" placeholder="请输入用户名" @keyup.enter="submit" /></div></label>
        <label class="field"><span>密码</span><div class="input-wrap"><LockKeyhole :size="17" /><input v-model="password" :type="show ? 'text' : 'password'" autocomplete="current-password" placeholder="至少 8 位" @keyup.enter="submit" /><button type="button" class="input-action" :aria-label="show ? '隐藏密码' : '显示密码'" @click="show = !show"><EyeOff v-if="show" :size="16" /><Eye v-else :size="16" /></button></div></label>
        <p v-if="error" class="form-error" role="alert">{{ error }}</p>
        <button class="button full-button" :disabled="busy" type="submit">{{ busy ? '正在验证…' : '登录并继续' }} <ArrowRight :size="16" /></button>
        <button class="recovery-link" type="button" @click="router.push({ path: '/recover-password', query: { portal } })">忘记密码？通过密保问题找回</button>
        <!-- 销售入口才给"申请账号"：客户和管理的账号由业务方开通，公开申请只会制造垃圾单。 -->
        <button v-if="portal === 'sales'" class="apply-link" type="button" @click="router.push('/sales/register')">还没有账号？申请成为销售 <ArrowRight :size="13" /></button>
      </template>
    </form>
  </section>
</template>

<style scoped>
.register-card { width: 100%; }
.register-grid .field, .input-wrap { min-width: 0; }
.captcha-field { grid-column: 1 / -1; margin-top: 4px; }
.input-wrap input { min-height: 0; padding: 0; }
.recovery-link { justify-self: end; color: #397e73; font-size: 12px; }
.invite-hint { display: flex; align-items: center; gap: 5px; margin: 8px 0 0; font-size: 12px; color: #2f7a6d; }
.invite-hint-muted { color: #8a7355; }
/* 邀请码输入块：确认有效后整块换成品牌色边，让客户一眼看到"绑定的是谁" */
.invite-block { padding: 12px 14px; margin-top: 18px; border: 1px dashed #cbd8d4; border-radius: 8px; background: #f8fbfa; }
.invite-block-on { border-style: solid; border-color: #58bfae; background: #e9f7f2; }
.invite-label { color: #5d7771; font-size: 13px; }
.invite-input { background: #fff; }
.invite-confirm { padding: 0 4px; font-size: 12px; font-weight: 700; color: #1d7a6a; white-space: nowrap; }
.invite-confirm:disabled { color: #9db3ad; }
.register-actions { margin-top: 6px; }
.invite-switch { margin: 10px 0 0; font-size: 12px; color: #7b8f8a; text-align: center; }
.invite-switch button { color: #1d7a6a; font-size: 12px; text-decoration: underline; }
.apply-link { display: flex; align-items: center; justify-content: center; gap: 5px; margin: 16px auto 0; padding-top: 14px; border-top: 1px solid var(--line); width: 100%; color: #1d7a6a; font-size: 13px; font-weight: 600; }
</style>
