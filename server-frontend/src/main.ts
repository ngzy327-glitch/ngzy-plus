import { createApp } from "vue"

// 深色科技风主题：基础样式 + EP 暗色基线 + 自定义 SaaS 蓝上色
import "@/styles/main.css"
import "element-plus/theme-chalk/dark/css-vars.css"
import "@/styles/theme.css"

import App from "@/App.vue"
import { router } from "@/router"

createApp(App).use(router).mount("#app")
