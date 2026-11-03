import { createApp } from "vue"

// 浅色极简主题（方案 B）：基础样式 + 自定义令牌与组件皮肤
import "@/styles/main.css"
import "@/styles/theme.css"

import App from "@/App.vue"
import { router } from "@/router"

createApp(App).use(router).mount("#app")
