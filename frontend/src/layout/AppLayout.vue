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
const collapsed = ref(false)
const drawerOpen = ref(false)

function syncViewport() {
  const mobile = window.innerWidth < 768
  isMobile.value = mobile
  if (mobile) {
    collapsed.value = true
    drawerOpen.value = false
  } else {
    drawerOpen.value = false
  }
}

function toggleSidebar() {
  if (isMobile.value) {
    drawerOpen.value = !drawerOpen.value
    collapsed.value = false
  } else {
    collapsed.value = !collapsed.value
  }
}

onMounted(() => {
  syncViewport()
  window.addEventListener("resize", syncViewport)
})
onUnmounted(() => window.removeEventListener("resize", syncViewport))

const me: WebUser | null = getUser()
const avatarText = computed(() => (me?.username || "?").charAt(0).toUpperCase())

const NAV = [
  { index: "/dashboard", label: "总览", icon: Odometer, adminOnly: false },
  { index: "/accounts", label: "账号管理", icon: User, adminOnly: false },
  { index: "/modules", label: "红包模块", icon: Grid, adminOnly: true },
  { index: "/groups", label: "秒包管理", icon: ChatLineSquare, adminOnly: true },
  { index: "/blocklist", label: "屏蔽管理", icon: CircleClose, adminOnly: false },
  { index: "/records", label: "秒包记录", icon: DataLine, adminOnly: false },
  { index: "/webapp-logs", label: "WebApp 日志", icon: Monitor, adminOnly: false },
  { index: "/users", label: "用户管理", icon: UserFilled, adminOnly: true },
  { index: "/settings", label: "系统配置", icon: Setting, adminOnly: true },
  { index: "/thinkpacket", label: "思考红包", icon: ChatDotRound, adminOnly: true },
  { index: "/emoji-lib", label: "Emoji 映射库", icon: Collection, adminOnly: true },
]

const visibleNav = computed(() =>
  NAV.filter((n) => !n.adminOnly || me?.is_admin)
)

const activeIndex = computed(() => "/" + (route.path.split("/")[1] || "dashboard"))
const title = computed(() => (route.meta.title as string) || "")

function onSelect(index: string) {
  if (isMobile.value) drawerOpen.value = false
  router.push(index)
}

function logout() {
  clearAuth()
  router.replace("/login")
}

// 顶栏全局状态（轻量轮询，切到后台自动暂停）
const ov = ref<Overview | null>(null)
async function loadStatus() {
  try {
    ov.value = await api.getOverview()
  } catch {
    /* 静默：后端重启窗口期忽略 */
  }
}
usePolling(loadStatus, 10000)
</script>

<template>
  <el-container class="layout">
    <div v-if="isMobile && drawerOpen" class="mask" @click="drawerOpen = false" />
    <el-aside
      :width="collapsed ? '76px' : '224px'"
      class="aside"
      :class="{ 'aside--mobile': isMobile, 'aside--drawer-open': drawerOpen }"
    >
      <div class="brand">
        <div class="brand-logo">浅</div>
        <div v-if="!collapsed" class="brand-text">
          <span class="brand-name">浅秋科技3.0</span>
          <span class="brand-sub">红包秒包控制台</span>
        </div>
      </div>

      <el-menu
        :default-active="activeIndex"
        :collapse="collapsed"
        :collapse-transition="false"
        class="menu"
        background-color="transparent"
        text-color="#94a3b8"
        active-text-color="#ffffff"
        @select="onSelect"
      >
        <el-menu-item v-for="item in visibleNav" :key="item.index" :index="item.index">
          <el-icon><component :is="item.icon" /></el-icon>
          <template #title>{{ item.label }}</template>
        </el-menu-item>
      </el-menu>

      <div v-if="!collapsed" class="aside-footer">
        <span class="version-text">当前版本 v1.0.0</span>
      </div>
    </el-aside>

    <el-container>
      <el-header class="header">
        <el-button text class="collapse-btn" @click="toggleSidebar">
          <el-icon :size="18">
            <Expand v-if="collapsed" />
            <Fold v-else />
          </el-icon>
        </el-button>
        <span class="header-title">{{ title }}</span>

        <div class="header-right">
          <div class="header-status" v-if="ov">
            <span class="hs-pill">
              <span class="hs-dot hs-dot--running" />
              运行 <b class="tnum">{{ ov.accounts.running }}</b>
              <span class="hs-muted">/{{ ov.accounts.total }}</span>
            </span>
            <span class="hs-pill">
              <span class="hs-dot hs-dot--primary" />
              今日成功 <b class="tnum">{{ ov.today.success }}</b>
              <span class="hs-muted">/{{ ov.today.total }}</span>
            </span>
            <span class="hs-pill">
              <span class="hs-dot hs-dot--muted" />
              福利来池 <b class="tnum">{{ ov.pool.available }}</b>
              <span class="hs-muted">/{{ ov.pool.pool_size }}</span>
            </span>
          </div>

          <el-dropdown trigger="click" @command="(c: string) => c === 'logout' && logout()">
            <span class="user-chip">
              <span class="user-avatar">{{ avatarText }}</span>
              <span class="user-name">{{ me?.username }}</span>
              <el-tag v-if="me?.is_admin" size="small" type="success" effect="light">
                管理员
              </el-tag>
            </span>
            <template #dropdown>
              <el-dropdown-menu>
                <el-dropdown-item command="logout" :icon="SwitchButton">
                  退出登录
                </el-dropdown-item>
              </el-dropdown-menu>
            </template>
          </el-dropdown>
        </div>
      </el-header>

      <el-main class="main">
        <div class="main-inner">
          <router-view v-slot="{ Component }">
            <keep-alive>
              <component :is="Component" />
            </keep-alive>
          </router-view>
        </div>
      </el-main>
    </el-container>
  </el-container>
</template>

<style scoped>
.layout {
  height: 100vh;
}

.aside {
  display: flex;
  flex-direction: column;
  background: var(--app-sidebar);
  transition: width 0.2s;
  overflow: hidden;
  flex-shrink: 0;
}

/* 移动端抽屉 */
.aside--mobile {
  position: fixed;
  top: 0;
  left: 0;
  z-index: 1001;
  height: 100vh;
  width: 224px !important;
  transform: translateX(-100%);
  transition: transform 0.25s ease;
}

.aside--drawer-open {
  transform: translateX(0);
}

.mask {
  position: fixed;
  inset: 0;
  background: rgba(15, 23, 42, 0.45);
  z-index: 1000;
}

.brand {
  display: flex;
  align-items: center;
  gap: 11px;
  height: 68px;
  padding: 0 16px;
  flex-shrink: 0;
}

.brand-logo {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 40px;
  height: 40px;
  border-radius: 10px;
  background: linear-gradient(135deg, #3b82f6 0%, #2563eb 100%);
  color: #fff;
  font-size: 19px;
  font-weight: 700;
  flex-shrink: 0;
  box-shadow: 0 4px 12px rgba(37, 99, 235, 0.35);
}

.brand-text {
  display: flex;
  flex-direction: column;
  line-height: 1.25;
  white-space: nowrap;
}

.brand-name {
  font-weight: 600;
  font-size: 15px;
  color: #f8fafc;
  letter-spacing: -0.01em;
}

.brand-sub {
  margin-top: 3px;
  font-size: 11.5px;
  color: #64748b;
}

.menu {
  flex: 1;
  border-right: none;
  padding: 6px 12px;
  overflow-y: auto;
  --el-menu-item-height: 42px;
  --el-menu-bg-color: transparent;
  --el-menu-hover-bg-color: rgba(255, 255, 255, 0.06);
}

/* 胶囊式导航项 */
.menu :deep(.el-menu-item) {
  border-radius: 8px;
  margin-bottom: 4px;
  font-size: 13.5px;
  font-weight: 500;
  transition:
    background-color 0.15s,
    color 0.15s;
}

.menu :deep(.el-menu-item .el-icon) {
  font-size: 17px;
  color: #64748b;
  transition: color 0.15s;
}

.menu :deep(.el-menu-item:hover) {
  background: rgba(255, 255, 255, 0.06);
  color: #e2e8f0;
}

.menu :deep(.el-menu-item:hover .el-icon) {
  color: #cbd5e1;
}

.menu :deep(.el-menu-item.is-active) {
  background: var(--app-primary);
  color: #fff;
  font-weight: 600;
}

.menu :deep(.el-menu-item.is-active .el-icon) {
  color: #fff;
}

.menu.el-menu--collapse {
  padding: 6px 8px;
}

.menu.el-menu--collapse :deep(.el-menu-item) {
  border-radius: 8px;
}

.aside-footer {
  padding: 14px 18px 18px;
  flex-shrink: 0;
}

.version-text {
  font-size: 11.5px;
  color: #475569;
}

.header {
  display: flex;
  align-items: center;
  gap: 10px;
  height: 64px;
  padding: 0 8px 0 12px;
  border-bottom: 1px solid var(--app-border);
  background: #fff;
  flex-shrink: 0;
}

.collapse-btn {
  padding: 7px;
  color: var(--el-text-color-secondary);
}

.collapse-btn:hover {
  color: var(--el-color-primary);
  background: var(--el-color-primary-light-9);
}

.header-title {
  font-size: 15px;
  font-weight: 600;
  letter-spacing: -0.01em;
  color: var(--el-text-color-primary);
}

.header-right {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-left: auto;
  padding-right: 8px;
}

.header-status {
  display: flex;
  align-items: center;
  gap: 8px;
}

/* 顶栏状态胶囊：浅灰底 + 细边框，数字深色 */
.hs-pill {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 5px 12px;
  border: 1px solid var(--app-border);
  border-radius: 999px;
  font-size: 12.5px;
  color: var(--el-text-color-secondary);
  background: #f8fafc;
  white-space: nowrap;
}

.hs-pill b {
  font-weight: 600;
  color: var(--el-text-color-primary);
}

.hs-muted {
  color: var(--el-text-color-placeholder);
}

.hs-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  margin-right: 2px;
  flex-shrink: 0;
}

.hs-dot--running {
  background: var(--el-color-success);
}

.hs-dot--primary {
  background: var(--el-color-primary);
}

.hs-dot--muted {
  background: #cbd5e1;
}

.user-chip {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  padding: 4px 12px 4px 4px;
  border: 1px solid var(--app-border);
  border-radius: 10px;
  background: #f8fafc;
  font-size: 13px;
  font-weight: 500;
  cursor: pointer;
  transition: background-color 0.15s;
}

.user-chip:hover {
  background: #f1f5f9;
}

.user-avatar {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 30px;
  height: 30px;
  border-radius: 8px;
  background: linear-gradient(135deg, #3b82f6 0%, #2563eb 100%);
  color: #fff;
  font-size: 13px;
  font-weight: 600;
}

.user-name {
  max-width: 120px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--el-text-color-primary);
}

.main {
  background: var(--app-page);
  padding: 24px;
  overflow-x: hidden;
}

.main-inner {
  max-width: 1320px;
  margin: 0 auto;
}

@media (max-width: 1100px) {
  .hs-pill:nth-child(3) {
    display: none;
  }
}

@media (max-width: 768px) {
  .header {
    height: 56px;
    padding: 0 6px;
  }
  .header-status {
    display: none;
  }
  .user-name {
    display: none;
  }
  .main {
    padding: 14px;
  }
  .header-title {
    font-size: 14px;
  }
}
</style>
