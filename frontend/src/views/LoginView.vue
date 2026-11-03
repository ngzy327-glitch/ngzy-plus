<script setup lang="ts">
import { reactive, ref } from "vue"
import { useRouter, useRoute } from "vue-router"
import { Lock, User } from "@element-plus/icons-vue"

import { api } from "@/api"
import { clearAuth, getUser } from "@/lib/auth"

const router = useRouter()
const route = useRoute()

const form = reactive({ username: "", password: "" })
const loading = ref(false)

async function onSubmit() {
  if (!form.username || !form.password) {
    ElMessage.warning("请输入用户名和密码")
    return
  }
  loading.value = true
  try {
    const user = await api.login(form.username, form.password)
    ElMessage.success(`欢迎回来，${user.username}`)
    const redirect = (route.query.redirect as string) || "/dashboard"
    router.replace(redirect)
  } catch (e) {
    ElMessage.error((e as Error).message)
  } finally {
    loading.value = false
  }
}

// 如果已经登录，直接跳走
const existing = getUser()
if (existing) {
  // 轻量校验 token 是否还有效
  api.me().then(() => router.replace("/dashboard")).catch(() => clearAuth())
}
</script>

<template>
  <div class="login-page">
    <div class="login-glow login-glow--a" />
    <div class="login-glow login-glow--b" />

    <div class="login-card">
      <div class="brand">
        <div class="brand-logo">浅</div>
        <div class="brand-text">
          <span class="brand-name">浅秋科技3.0</span>
          <span class="brand-sub">红包秒包控制台</span>
        </div>
      </div>

      <h2 class="title">欢迎回来</h2>
      <p class="subtitle">登录以继续管理你的红包账号</p>

      <form class="form" @submit.prevent="onSubmit">
        <div class="field">
          <label class="field-label">用户名</label>
          <el-input
            v-model="form.username"
            placeholder="请输入用户名"
            size="large"
            :prefix-icon="User"
            @keyup.enter="form.password && onSubmit()"
          />
        </div>
        <div class="field">
          <label class="field-label">密码</label>
          <el-input
            v-model="form.password"
            type="password"
            placeholder="请输入密码"
            size="large"
            show-password
            :prefix-icon="Lock"
            @keyup.enter="onSubmit"
          />
        </div>
        <el-button
          type="primary"
          size="large"
          class="submit"
          :loading="loading"
          native-type="submit"
        >
          登 录
        </el-button>
      </form>

      <p class="foot-tip">
        管理员默认账号 <b>admin</b>，密码在服务端 <code>.env</code> 的
        <code>ADMIN_PASSWORD</code> 中配置。
      </p>
    </div>
  </div>
</template>

<style scoped>
.login-page {
  position: relative;
  display: flex;
  align-items: center;
  justify-content: center;
  min-height: 100vh;
  overflow: hidden;
  background: #f6f8fc;
  padding: 20px;
}

.login-glow {
  position: absolute;
  border-radius: 50%;
  filter: blur(10px);
  pointer-events: none;
}

.login-glow--a {
  width: 520px;
  height: 520px;
  top: -180px;
  right: -120px;
  background: radial-gradient(circle, rgba(37, 99, 235, 0.14) 0%, rgba(37, 99, 235, 0) 70%);
}

.login-glow--b {
  width: 480px;
  height: 480px;
  bottom: -200px;
  left: -140px;
  background: radial-gradient(circle, rgba(59, 130, 246, 0.12) 0%, rgba(59, 130, 246, 0) 70%);
}

.login-card {
  position: relative;
  z-index: 1;
  width: 100%;
  max-width: 420px;
  background: #fff;
  border: 1px solid var(--app-border);
  border-radius: 18px;
  padding: 38px 36px 30px;
  box-shadow: 0 24px 60px rgba(15, 23, 42, 0.08);
}

.brand {
  display: flex;
  align-items: center;
  gap: 11px;
  margin-bottom: 28px;
}

.brand-logo {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 44px;
  height: 44px;
  border-radius: 11px;
  background: linear-gradient(135deg, #3b82f6 0%, #2563eb 100%);
  color: #fff;
  font-size: 20px;
  font-weight: 700;
  box-shadow: 0 6px 16px rgba(37, 99, 235, 0.3);
}

.brand-text {
  display: flex;
  flex-direction: column;
  line-height: 1.25;
}

.brand-name {
  font-weight: 600;
  font-size: 15px;
  color: var(--el-text-color-primary);
}

.brand-sub {
  margin-top: 3px;
  font-size: 11.5px;
  color: var(--el-text-color-placeholder);
}

.title {
  margin: 0;
  font-size: 24px;
  font-weight: 700;
  letter-spacing: -0.01em;
  color: var(--el-text-color-primary);
}

.subtitle {
  margin: 7px 0 26px;
  font-size: 13px;
  color: var(--el-text-color-secondary);
}

.form {
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.field {
  display: flex;
  flex-direction: column;
  gap: 7px;
}

.field-label {
  font-size: 12.5px;
  font-weight: 500;
  color: var(--el-text-color-regular);
}

.field :deep(.el-input__wrapper) {
  padding: 1px 14px;
  border-radius: 9px;
}

.field :deep(.el-input__inner) {
  height: 44px;
}

.field :deep(.el-input__prefix) {
  color: var(--el-text-color-placeholder);
}

.submit {
  width: 100%;
  height: 44px;
  margin-top: 6px;
  border-radius: 10px;
  font-size: 15px;
  font-weight: 600;
  letter-spacing: 2px;
}

.foot-tip {
  margin: 24px 0 0;
  font-size: 12px;
  color: var(--el-text-color-placeholder);
  line-height: 1.7;
  text-align: center;
}

.foot-tip b {
  color: var(--el-text-color-secondary);
  font-weight: 600;
}

.foot-tip code {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  background: #f1f5f9;
  color: #475569;
  padding: 1px 5px;
  border-radius: 4px;
}

@media (max-width: 480px) {
  .login-card {
    padding: 30px 22px 24px;
    border-radius: 14px;
  }
}
</style>
