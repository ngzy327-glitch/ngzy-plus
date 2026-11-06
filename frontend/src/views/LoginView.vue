<script setup lang="ts">
import { reactive, ref } from "vue"
import { useRouter, useRoute } from "vue-router"
import { Lock, Present, User } from "@element-plus/icons-vue"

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

const existing = getUser()
if (existing) {
  api.me().then(() => router.replace("/dashboard")).catch(() => clearAuth())
}
</script>

<template>
  <div class="login-page">
    <!-- 背景装饰 -->
    <div class="login-bg">
      <div class="login-orb login-orb--1" />
      <div class="login-orb login-orb--2" />
      <div class="login-orb login-orb--3" />
    </div>

    <div class="login-card">
      <div class="brand">
        <div class="brand-logo">
          <span style="font-size:24px;line-height:1">🧧</span>
        </div>
        <div class="brand-text">
          <span class="brand-name">wudie</span>
          <span class="brand-sub">自动抢红包机器人</span>
        </div>
      </div>

      <h2 class="title">登录控制台</h2>
      <p class="subtitle">每个用户只能看到和操作自己的 Telegram 账号</p>

      <el-form @submit.prevent="onSubmit" class="form">
        <el-form-item>
          <el-input
            v-model="form.username"
            placeholder="用户名"
            size="large"
            :prefix-icon="User"
            class="glass-input"
            @keyup.enter="form.password && onSubmit()"
          />
        </el-form-item>
        <el-form-item>
          <el-input
            v-model="form.password"
            type="password"
            placeholder="密码"
            size="large"
            show-password
            :prefix-icon="Lock"
            class="glass-input"
            @keyup.enter="onSubmit"
          />
        </el-form-item>
        <el-button
          type="primary"
          size="large"
          class="submit"
          :loading="loading"
          @click="onSubmit"
        >
          登 录
        </el-button>
      </el-form>

      <p class="foot-tip">
        管理员默认账号 <b>admin</b>，密码在服务端 <code>.env</code> 的
        <code>ADMIN_PASSWORD</code> 中配置。
      </p>
    </div>
  </div>
</template>

<style scoped>
.login-page {
  display: flex;
  align-items: center;
  justify-content: center;
  min-height: 100vh;
  background: #0a0a0f;
  padding: 20px;
  position: relative;
  overflow: hidden;
}

/* 背景装饰 */
.login-bg {
  position: absolute;
  inset: 0;
  pointer-events: none;
}

.login-orb {
  position: absolute;
  border-radius: 50%;
  filter: blur(80px);
  opacity: 0.2;
}

.login-orb--1 {
  width: 500px;
  height: 500px;
  background: #06b6d4;
  top: -150px;
  right: -100px;
  animation: float 8s ease-in-out infinite;
}

.login-orb--2 {
  width: 400px;
  height: 400px;
  background: #3b82f6;
  bottom: -100px;
  left: -100px;
  animation: float 10s ease-in-out infinite reverse;
}

.login-orb--3 {
  width: 300px;
  height: 300px;
  background: #8b5cf6;
  top: 50%;
  left: 50%;
  transform: translate(-50%, -50%);
  animation: float 12s ease-in-out infinite;
}

@keyframes float {
  0%, 100% { transform: translateY(0px) scale(1); }
  50% { transform: translateY(-20px) scale(1.05); }
}

/* 登录卡片 */
.login-card {
  width: 100%;
  max-width: 420px;
  background: rgba(255, 255, 255, 0.03);
  backdrop-filter: blur(24px);
  -webkit-backdrop-filter: blur(24px);
  border: 1px solid rgba(255, 255, 255, 0.08);
  border-radius: 20px;
  padding: 40px 36px 32px;
  box-shadow: 0 24px 64px rgba(0, 0, 0, 0.4);
  position: relative;
  z-index: 1;
}

.brand {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-bottom: 28px;
}

.brand-logo {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 48px;
  height: 48px;
  border-radius: 14px;
  background: linear-gradient(135deg, #06b6d4 0%, #3b82f6 100%);
  color: #fff;
  box-shadow: 0 8px 24px rgba(6, 182, 212, 0.4);
}

.brand-text {
  display: flex;
  flex-direction: column;
  line-height: 1.2;
}

.brand-name {
  font-weight: 700;
  font-size: 17px;
  color: #f1f5f9;
}

.brand-sub {
  font-size: 12px;
  color: #64748b;
  font-weight: 500;
}

.title {
  margin: 0;
  font-size: 24px;
  font-weight: 800;
  color: #f1f5f9;
  letter-spacing: -0.02em;
}

.subtitle {
  margin: 8px 0 28px;
  font-size: 13px;
  color: #94a3b8;
}

.form {
  margin-top: 8px;
}

:deep(.glass-input .el-input__wrapper) {
  background: rgba(255, 255, 255, 0.05);
  border: 1px solid rgba(255, 255, 255, 0.1);
  border-radius: 12px;
  box-shadow: none;
  padding: 12px 16px;
}

:deep(.glass-input .el-input__wrapper:hover) {
  border-color: rgba(6, 182, 212, 0.4);
}

:deep(.glass-input .el-input__wrapper.is-focus) {
  border-color: #06b6d4;
  box-shadow: 0 0 0 3px rgba(6, 182, 212, 0.15);
}

:deep(.glass-input .el-input__inner) {
  color: #f1f5f9;
  font-size: 14px;
}

:deep(.glass-input .el-input__inner::placeholder) {
  color: #475569;
}

:deep(.glass-input .el-input__prefix) {
  color: #64748b;
}

.submit {
  width: 100%;
  margin-top: 8px;
  font-weight: 700;
  height: 48px;
  border-radius: 12px;
  background: linear-gradient(135deg, #06b6d4 0%, #3b82f6 100%);
  border: none;
  font-size: 15px;
  letter-spacing: 2px;
  transition: all 0.3s ease;
}

.submit:hover {
  opacity: 0.9;
  transform: translateY(-1px);
  box-shadow: 0 8px 30px rgba(6, 182, 212, 0.4);
}

.submit:active {
  transform: translateY(0);
}

.foot-tip {
  margin: 24px 0 0;
  font-size: 12px;
  color: #64748b;
  line-height: 1.6;
  text-align: center;
}

.foot-tip code {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  background: rgba(255, 255, 255, 0.06);
  padding: 2px 6px;
  border-radius: 6px;
  color: #94a3b8;
}
</style>
