<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from "vue"
import { useRoute, useRouter } from "vue-router"
import {
  ChatLineSquare,
  CircleClose,
  Collection,
  DataLine,
  Expand,
  Fold,
  Grid,
  Monitor,
  Odometer,
  Present,
  Setting,
  SwitchButton,
  User,
  UserFilled, ChatDotRound,
} from "@element-plus/icons-vue"

import { api } from "@/api"
import { clearAuth, getUser, type WebUser } from "@/lib/auth"
import type { Overview } from "@/types"
import { usePolling } from "@/composables/usePolling"

const route = useRoute()
const router = useRouter()
const isMobile = ref(false)
const sidebarOpen = ref(true)

function syncViewport() {
  isMobile.value = window.innerWidth < 768
  if (isMobile.value) sidebarOpen.value = false
  else sidebarOpen.value = true
}

function toggleSidebar() {
  sidebarOpen.value = !sidebarOpen.value
}

onMounted(() => {
  syncViewport()
  window.addEventListener("resize", syncViewport)
})
onUnmounted(() => window.removeEventListener("resize", syncViewport))

const me: WebUser | null = getUser()

const NAV = [
  { index: "/dashboard", label: "总览", icon: Odometer, adminOnly: false },
  { index: "/accounts", label: "账号管理", icon: User, adminOnly: false },
  { index: "/modules", label: "红包模块", icon: Grid, adminOnly: false },
  { index: "/groups", label: "秒包管理", icon: ChatLineSquare, adminOnly: true },
  { index: "/blocklist", label: "屏蔽管理", icon: CircleClose, adminOnly: false },
  { index: "/records", label: "秒包记录", icon: DataLine, adminOnly: false },
  { index: "/webapp-logs", label: "WebApp 日志", icon: Monitor, adminOnly: false },
  { index: "/users", label: "用户管理", icon: UserFilled, adminOnly: true },
  { index: "/settings", label: "系统配置", icon: Setting, adminOnly: false },
  { index: "/thinkpacket", label: "思考红包", icon: ChatDotRound, adminOnly: true },
  { index: "/emoji-lib", label: "Emoji 映射库", icon: Collection, adminOnly: true },
]

const visibleNav = computed(() =>
  NAV.filter((n) => !n.adminOnly || me?.is_admin)
)

const activeIndex = computed(() => "/" + (route.path.split("/")[1] || "dashboard"))
const title = computed(() => (route.meta.title as string) || "")

function onSelect(index: string) {
  if (isMobile.value) sidebarOpen.value = false
  router.push(index)
}

function logout() {
  clearAuth()
  router.replace("/login")
}

// 顶栏全局状态
const ov = ref<Overview | null>(null)
async function loadStatus() {
  try {
    ov.value = await api.getOverview()
  } catch {
    /* 静默 */
  }
}
usePolling(loadStatus, 10000)
</script>

<template>
  <div class="glass-layout">
    <!-- 背景装饰 -->
    <div class="bg-decoration">
      <div class="bg-orb bg-orb--1" />
      <div class="bg-orb bg-orb--2" />
      <div class="bg-orb bg-orb--3" />
    </div>

    <!-- 左侧导航列表 -->
    <aside class="glass-sidebar" :class="{ 'glass-sidebar--open': sidebarOpen, 'glass-sidebar--mobile': isMobile }">
      <div class="sidebar-header">
        <div class="brand" @click="router.push('/dashboard')">
          <div class="brand-logo">
            <span style="font-size:22px;line-height:1">🧧</span>
          </div>
          <div v-if="sidebarOpen || !isMobile" class="brand-text">
            <span class="brand-name">wudie</span>
            <span class="brand-sub">自动抢红包机器人</span>
          </div>
        </div>
        <button v-if="isMobile" class="sidebar-close" @click="sidebarOpen = false">
          <el-icon :size="20"><Fold /></el-icon>
        </button>
      </div>

      <nav class="sidebar-nav">
        <div
          v-for="item in visibleNav"
          :key="item.index"
          class="nav-item"
          :class="{ 'nav-item--active': activeIndex === item.index }"
          @click="onSelect(item.index)"
        >
          <el-icon :size="18"><component :is="item.icon" /></el-icon>
          <span v-if="sidebarOpen || !isMobile" class="nav-label">{{ item.label }}</span>
        </div>
      </nav>

      <div class="sidebar-footer">
        <span class="version">v1.0.0</span>
      </div>
    </aside>

    <!-- 移动端遮罩 -->
    <div
      v-if="isMobile && sidebarOpen"
      class="sidebar-mask"
      @click="sidebarOpen = false"
    />

    <!-- 主内容区 -->
    <div class="glass-main-wrapper" :class="{ 'glass-main-wrapper--full': !sidebarOpen && !isMobile }">
      <!-- 顶部栏 -->
      <header class="glass-topbar">
        <button class="topbar-toggle" @click="toggleSidebar">
          <el-icon :size="20">
            <Expand v-if="!sidebarOpen" />
            <Fold v-else />
          </el-icon>
        </button>

        <h1 class="topbar-title">{{ title }}</h1>

        <div class="topbar-right">
          <!-- 状态指示器 -->
          <div v-if="ov" class="status-pills">
            <div class="status-pill">
              <span class="status-dot status-dot--running" />
              <span class="tnum">{{ ov.accounts.running }}</span>
              <span class="status-sep">/</span>
              <span class="tnum">{{ ov.accounts.total }}</span>
            </div>
            <div class="status-pill">
              <span class="status-label">成功</span>
              <span class="tnum">{{ ov.today.success }}</span>
            </div>
            <div class="status-pill">
              <span class="status-label">池</span>
              <span class="tnum">{{ ov.pool.available }}</span>
            </div>
          </div>

          <!-- 用户菜单 -->
          <el-dropdown trigger="click" @command="(c: string) => c === 'logout' && logout()">
            <div class="user-chip">
              <el-icon :size="16"><UserFilled /></el-icon>
              <span class="user-name">{{ me?.username }}</span>
              <el-tag v-if="me?.is_admin" size="small" effect="dark" class="admin-tag">
                管理员
              </el-tag>
            </div>
            <template #dropdown>
              <el-dropdown-menu>
                <el-dropdown-item command="logout" :icon="SwitchButton">
                  退出登录
                </el-dropdown-item>
              </el-dropdown-menu>
            </template>
          </el-dropdown>
        </div>
      </header>

      <!-- 内容区 -->
      <main class="glass-content">
        <router-view v-slot="{ Component }">
          <transition name="page" mode="out-in">
            <component :is="Component" />
          </transition>
        </router-view>
      </main>
    </div>
  </div>
</template>

<style scoped>
.glass-layout {
  min-height: 100vh;
  position: relative;
  overflow-x: hidden;
}

/* ===== 背景装饰 ===== */
.bg-decoration {
  position: fixed;
  inset: 0;
  pointer-events: none;
  z-index: 0;
  overflow: hidden;
}

.bg-orb {
  position: absolute;
  border-radius: 50%;
  filter: blur(80px);
  opacity: 0.15;
}

.bg-orb--1 {
  width: 600px;
  height: 600px;
  background: #06b6d4;
  top: -200px;
  right: -100px;
  animation: float 8s ease-in-out infinite;
}

.bg-orb--2 {
  width: 400px;
  height: 400px;
  background: #3b82f6;
  bottom: -100px;
  left: -100px;
  animation: float 10s ease-in-out infinite reverse;
}

.bg-orb--3 {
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
  50% { transform: translateY(-30px) scale(1.05); }
}

/* ===== 左侧导航列表 ===== */
.glass-sidebar {
  position: fixed;
  top: 0;
  left: 0;
  bottom: 0;
  width: 240px;
  background: #0a0a0f;
  border-right: 1px solid rgba(255, 255, 255, 0.06);
  display: flex;
  flex-direction: column;
  z-index: 1001;
  transition: transform 0.3s ease, width 0.3s ease;
}

.glass-sidebar:not(.glass-sidebar--mobile):not(.glass-sidebar--open) {
  transform: translateX(-100%);
}

.glass-sidebar--mobile {
  transform: translateX(-100%);
  width: 280px;
}

.glass-sidebar--mobile.glass-sidebar--open {
  transform: translateX(0);
}

.sidebar-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 20px 16px;
  border-bottom: 1px solid rgba(255, 255, 255, 0.06);
  flex-shrink: 0;
}

.brand {
  display: flex;
  align-items: center;
  gap: 12px;
  cursor: pointer;
}

.brand-logo {
  width: 40px;
  height: 40px;
  border-radius: 12px;
  background: linear-gradient(135deg, #06b6d4 0%, #3b82f6 100%);
  display: flex;
  align-items: center;
  justify-content: center;
  color: #fff;
  box-shadow: 0 4px 15px rgba(6, 182, 212, 0.4);
  flex-shrink: 0;
}

.brand-text {
  display: flex;
  flex-direction: column;
  line-height: 1.2;
}

.brand-name {
  font-weight: 700;
  font-size: 15px;
  color: #f1f5f9;
  letter-spacing: -0.01em;
}

.brand-sub {
  font-size: 11px;
  color: #64748b;
  font-weight: 500;
}

.sidebar-close {
  width: 36px;
  height: 36px;
  border-radius: 10px;
  border: none;
  background: rgba(255, 255, 255, 0.05);
  color: #94a3b8;
  display: flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
}

/* 导航列表 */
.sidebar-nav {
  flex: 1;
  overflow-y: auto;
  padding: 12px 8px;
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.sidebar-nav::-webkit-scrollbar {
  width: 4px;
}

.sidebar-nav::-webkit-scrollbar-thumb {
  background: rgba(255, 255, 255, 0.1);
  border-radius: 2px;
}

.nav-item {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 12px 14px;
  border-radius: 10px;
  font-size: 14px;
  font-weight: 600;
  color: #94a3b8;
  cursor: pointer;
  transition: all 0.2s ease;
  white-space: nowrap;
}

.nav-item:hover {
  background: rgba(255, 255, 255, 0.05);
  color: #e2e8f0;
}

.nav-item--active {
  background: rgba(6, 182, 212, 0.12);
  color: #06b6d4;
}

.nav-label {
  flex: 1;
}

/* 侧边栏底部 */
.sidebar-footer {
  padding: 16px;
  border-top: 1px solid rgba(255, 255, 255, 0.06);
  flex-shrink: 0;
}

.version {
  display: inline-block;
  padding: 4px 12px;
  font-size: 11px;
  font-weight: 700;
  background: rgba(255, 255, 255, 0.05);
  color: #64748b;
  border-radius: 6px;
}

/* 遮罩 */
.sidebar-mask {
  position: fixed;
  inset: 0;
  background: rgba(0, 0, 0, 0.5);
  z-index: 1000;
}

/* ===== 主内容区 ===== */
.glass-main-wrapper {
  margin-left: 240px;
  min-height: 100vh;
  position: relative;
  z-index: 1;
  transition: margin-left 0.3s ease;
}

.glass-main-wrapper--full {
  margin-left: 0;
}

/* 顶部栏 */
.glass-topbar {
  position: sticky;
  top: 0;
  z-index: 100;
  display: flex;
  align-items: center;
  gap: 16px;
  padding: 16px 24px;
  background: #0a0a0f;
  border-bottom: 1px solid rgba(255, 255, 255, 0.06);
}

.topbar-toggle {
  width: 40px;
  height: 40px;
  border-radius: 10px;
  border: none;
  background: rgba(255, 255, 255, 0.05);
  color: #94a3b8;
  display: flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  transition: all 0.2s ease;
}

.topbar-toggle:hover {
  background: rgba(255, 255, 255, 0.1);
  color: #e2e8f0;
}

.topbar-title {
  margin: 0;
  font-size: 20px;
  font-weight: 800;
  color: #f1f5f9;
  letter-spacing: -0.01em;
  flex: 1;
}

.topbar-right {
  display: flex;
  align-items: center;
  gap: 16px;
  flex-shrink: 0;
}

.status-pills {
  display: flex;
  align-items: center;
  gap: 12px;
}

.status-pill {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 6px 12px;
  border-radius: 8px;
  background: rgba(255, 255, 255, 0.04);
  border: 1px solid rgba(255, 255, 255, 0.06);
  font-size: 12px;
  color: #94a3b8;
}

.status-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
}

.status-dot--running {
  background: #10b981;
  box-shadow: 0 0 8px rgba(16, 185, 129, 0.5);
}

.status-label {
  font-weight: 500;
}

.status-sep {
  color: #475569;
}

.user-chip {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 16px;
  border-radius: 10px;
  background: rgba(255, 255, 255, 0.04);
  border: 1px solid rgba(255, 255, 255, 0.06);
  cursor: pointer;
  font-size: 13px;
  font-weight: 600;
  color: #e2e8f0;
  transition: all 0.2s ease;
}

.user-chip:hover {
  border-color: rgba(6, 182, 212, 0.3);
}

.admin-tag {
  background: linear-gradient(135deg, #06b6d4 0%, #3b82f6 100%);
  border: none;
  font-size: 10px;
}

/* 内容区 */
.glass-content {
  padding: 24px;
  max-width: 1600px;
  margin: 0 auto;
}

/* ===== 过渡动画 ===== */
.page-enter-active,
.page-leave-active {
  transition: all 0.3s cubic-bezier(0.4, 0, 0.2, 1);
}

.page-enter-from {
  opacity: 0;
  transform: translateY(20px);
}

.page-leave-to {
  opacity: 0;
  transform: translateY(-20px);
}

/* ===== 响应式 ===== */
@media (max-width: 768px) {
  .glass-main-wrapper {
    margin-left: 0;
  }

  .glass-topbar {
    padding: 12px 16px;
  }

  .topbar-title {
    font-size: 18px;
  }

  .status-pills {
    display: none;
  }

  .glass-content {
    padding: 16px;
  }
}
</style>
