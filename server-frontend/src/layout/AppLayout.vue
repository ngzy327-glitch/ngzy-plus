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
  UserFilled,
  ChatDotRound,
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
      :width="collapsed ? '72px' : '232px'"
      class="aside"
      :class="{ 'aside--mobile': isMobile, 'aside--drawer-open': drawerOpen }"
    >
      <div class="brand">
        <div class="brand-logo">
          <el-icon :size="20"><Present /></el-icon>
        </div>
        <div v-if="!collapsed" class="brand-text">
          <span class="brand-name">浅秋科技</span>
          <span class="brand-sub">红包秒包控制台</span>
        </div>
      </div>

      <el-menu
        :default-active="activeIndex"
        :collapse="collapsed"
        :collapse-transition="false"
        class="menu"
        @select="onSelect"
      >
        <el-menu-item v-for="item in visibleNav" :key="item.index" :index="item.index">
          <el-icon><component :is="item.icon" /></el-icon>
          <template #title>{{ item.label }}</template>
        </el-menu-item>
      </el-menu>

      <div v-if="!collapsed" class="aside-footer">
        <span class="version-pill">v0.2.0</span>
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
              运行 <b class="tnum">{{ ov.accounts.running }}</b
              >/<span class="tnum">{{ ov.accounts.total }}</span>
            </span>
            <span class="hs-pill">
              今日成功 <b class="tnum">{{ ov.today.success }}</b>
              <span class="hs-muted">/{{ ov.today.total }}</span>
            </span>
            <span class="hs-pill">
              福利来池
              <b class="tnum">{{ ov.pool.available }}</b
              ><span class="hs-muted">/{{ ov.pool.pool_size }}</span>
            </span>
          </div>

          <el-dropdown trigger="click" @command="(c: string) => c === 'logout' && logout()">
            <span class="user-chip">
              <el-avatar :size="26" class="user-avatar">{{ (me?.username || "U").charAt(0).toUpperCase() }}</el-avatar>
              <span class="user-name">{{ me?.username }}</span>
              <el-tag v-if="me?.is_admin" size="small" type="primary" effect="light">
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
  background: rgba(11, 18, 32, 0.75);
  backdrop-filter: blur(16px) saturate(150%);
  -webkit-backdrop-filter: blur(16px) saturate(150%);
  border-right: 1px solid rgba(255, 255, 255, 0.07);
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
  transform: translateX(-100%);
  transition: transform 0.25s ease;
}

.aside--drawer-open {
  transform: translateX(0);
}

.mask {
  position: fixed;
  inset: 0;
  background: rgba(4, 9, 20, 0.55);
  backdrop-filter: blur(2px);
  z-index: 1000;
}

.brand {
  display: flex;
  align-items: center;
  gap: 12px;
  height: 64px;
  padding: 0 18px;
  border-bottom: 1px solid rgba(255, 255, 255, 0.07);
  flex-shrink: 0;
}

.brand-logo {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 38px;
  height: 38px;
  border-radius: 10px;
  background: linear-gradient(135deg, #2563eb 0%, #1d4ed8 100%);
  color: #fff;
  box-shadow: 0 6px 16px rgba(37, 99, 235, 0.35);
  flex-shrink: 0;
}

.brand-text {
  display: flex;
  flex-direction: column;
  line-height: 1.25;
  white-space: nowrap;
}

.brand-name {
  font-weight: 700;
  font-size: 15px;
  letter-spacing: -0.01em;
  color: #e6edf7;
}

.brand-sub {
  font-size: 11px;
  font-weight: 500;
  color: #8fa0b8;
}

.menu {
  flex: 1;
  border-right: none;
  padding: 12px 10px;
  --el-menu-item-height: 44px;
  --el-menu-bg-color: transparent;
  --el-menu-text-color: #8fa0b8;
  --el-menu-hover-bg-color: rgba(255, 255, 255, 0.05);
  --el-menu-active-color: #fff;
  background: transparent;
  overflow-y: auto;
}

.menu :deep(.el-menu-item) {
  border-radius: 9px;
  margin-bottom: 4px;
  font-weight: 500;
  border: 1px solid transparent;
  height: 44px;
  transition:
    background-color 0.12s,
    color 0.12s,
    border-color 0.12s;
}

.menu :deep(.el-menu-item:hover) {
  background: rgba(255, 255, 255, 0.06);
}

.menu :deep(.el-menu-item.is-active) {
  background: linear-gradient(90deg, rgba(37, 99, 235, 0.28) 0%, rgba(37, 99, 235, 0.12) 100%);
  color: #fff;
  border-color: rgba(37, 99, 235, 0.35);
  font-weight: 600;
  position: relative;
}

.menu :deep(.el-menu-item.is-active)::before {
  content: "";
  position: absolute;
  left: 0;
  top: 50%;
  transform: translateY(-50%);
  width: 3px;
  height: 20px;
  border-radius: 3px;
  background: #3b82f6;
}

.menu :deep(.el-menu-item .el-icon) {
  color: currentColor;
}

.menu.el-menu--collapse {
  padding: 12px 8px;
}

.menu.el-menu--collapse :deep(.el-menu-item) {
  border-radius: 9px;
}

.aside-footer {
  padding: 14px 18px;
  border-top: 1px solid rgba(255, 255, 255, 0.07);
}

.version-pill {
  display: inline-block;
  padding: 3px 12px;
  font-size: 11px;
  font-weight: 600;
  color: #8fa0b8;
  background: rgba(255, 255, 255, 0.04);
  border: 1px solid rgba(255, 255, 255, 0.08);
  border-radius: 999px;
}

.header {
  display: flex;
  align-items: center;
  gap: 10px;
  height: 64px;
  border-bottom: 1px solid rgba(255, 255, 255, 0.07);
  background: rgba(11, 18, 32, 0.65);
  backdrop-filter: blur(14px);
  -webkit-backdrop-filter: blur(14px);
  flex-shrink: 0;
  padding: 0 16px;
}

.collapse-btn {
  padding: 6px;
  color: #c4cfdf;
}

.header-title {
  font-size: 16px;
  font-weight: 600;
  letter-spacing: -0.01em;
  color: #e6edf7;
}

.header-right {
  display: flex;
  align-items: center;
  gap: 14px;
  margin-left: auto;
}

.header-status {
  display: flex;
  align-items: center;
  gap: 10px;
  font-size: 12.5px;
}

.user-chip {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  padding: 4px 10px 4px 4px;
  border: 1px solid rgba(255, 255, 255, 0.1);
  border-radius: 999px;
  background: rgba(255, 255, 255, 0.04);
  font-weight: 500;
  font-size: 13px;
  color: #c4cfdf;
  cursor: pointer;
  transition: border-color 0.12s, background-color 0.12s;
}

.user-chip:hover {
  border-color: rgba(37, 99, 235, 0.5);
  background: rgba(37, 99, 235, 0.1);
}

.user-avatar {
  background: linear-gradient(135deg, #3b82f6 0%, #1d4ed8 100%);
  color: #fff;
  font-weight: 600;
}

.user-name {
  max-width: 120px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* 顶栏状态胶囊 */
.hs-pill {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 4px 12px;
  border: 1px solid rgba(255, 255, 255, 0.08);
  border-radius: 999px;
  font-weight: 500;
  background: rgba(255, 255, 255, 0.03);
  color: #8fa0b8;
  white-space: nowrap;
}

.hs-pill b {
  font-weight: 600;
  color: #e6edf7;
}

.hs-muted {
  color: #64748b;
}

.hs-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  margin-right: 2px;
}

.hs-dot--running {
  background: #22c55e;
  box-shadow: 0 0 0 0 rgba(34, 197, 94, 0.5);
  animation: pip 1.8s infinite;
}

@keyframes pip {
  0% {
    box-shadow: 0 0 0 0 rgba(34, 197, 94, 0.5);
  }
  70% {
    box-shadow: 0 0 0 6px rgba(34, 197, 94, 0);
  }
  100% {
    box-shadow: 0 0 0 0 rgba(34, 197, 94, 0);
  }
}

.main {
  background: var(--el-bg-color-page);
  padding: 24px;
  overflow-x: hidden;
}

.main-inner {
  max-width: 1320px;
  margin: 0 auto;
}

@media (max-width: 768px) {
  .header {
    height: 56px;
    padding: 0 8px;
  }
  .header-status {
    display: none;
  }
  .user-name {
    display: none;
  }
  .main {
    padding: 12px;
  }
  .header-title {
    font-size: 15px;
  }
}
</style>