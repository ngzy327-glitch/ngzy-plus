<script setup lang="ts">
withDefaults(
  defineProps<{
    label: string
    value: string | number
    tone?: "primary" | "success" | "warning" | "danger" | "info"
    sub?: string
  }>(),
  { tone: "primary" }
)
</script>

<template>
  <div class="glass-stat-card">
    <div class="sc-icon" :class="`sc-icon--${tone}`">
      <slot name="icon" />
    </div>
    <div class="sc-body">
      <div class="sc-value tnum">{{ value }}</div>
      <div class="sc-label">
        {{ label }}
        <span v-if="sub" class="sc-sub">{{ sub }}</span>
      </div>
    </div>
    <div class="sc-glow" :class="`sc-glow--${tone}`" />
  </div>
</template>

<style scoped>
.glass-stat-card {
  position: relative;
  display: flex;
  align-items: center;
  gap: 16px;
  padding: 20px 24px;
  background: rgba(255, 255, 255, 0.03);
  backdrop-filter: blur(20px);
  border: 1px solid rgba(255, 255, 255, 0.06);
  border-radius: 16px;
  box-shadow: 0 8px 32px rgba(0, 0, 0, 0.2);
  transition: all 0.3s cubic-bezier(0.4, 0, 0.2, 1);
  overflow: hidden;
}

.glass-stat-card:hover {
  background: rgba(255, 255, 255, 0.06);
  border-color: rgba(6, 182, 212, 0.2);
  box-shadow: 0 12px 48px rgba(6, 182, 212, 0.15);
  transform: translateY(-2px);
}

.sc-icon {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 52px;
  height: 52px;
  border-radius: 14px;
  flex-shrink: 0;
  font-size: 24px;
  position: relative;
  z-index: 1;
}

.sc-icon--primary {
  background: linear-gradient(135deg, rgba(6, 182, 212, 0.2) 0%, rgba(59, 130, 246, 0.2) 100%);
  color: #06b6d4;
  box-shadow: 0 4px 15px rgba(6, 182, 212, 0.2);
}
.sc-icon--success {
  background: linear-gradient(135deg, rgba(16, 185, 129, 0.2) 0%, rgba(5, 150, 105, 0.2) 100%);
  color: #10b981;
  box-shadow: 0 4px 15px rgba(16, 185, 129, 0.2);
}
.sc-icon--warning {
  background: linear-gradient(135deg, rgba(245, 158, 11, 0.2) 0%, rgba(217, 119, 6, 0.2) 100%);
  color: #f59e0b;
  box-shadow: 0 4px 15px rgba(245, 158, 11, 0.2);
}
.sc-icon--danger {
  background: linear-gradient(135deg, rgba(239, 68, 68, 0.2) 0%, rgba(220, 38, 38, 0.2) 100%);
  color: #ef4444;
  box-shadow: 0 4px 15px rgba(239, 68, 68, 0.2);
}
.sc-icon--info {
  background: linear-gradient(135deg, rgba(100, 116, 139, 0.2) 0%, rgba(71, 85, 105, 0.2) 100%);
  color: #64748b;
  box-shadow: 0 4px 15px rgba(100, 116, 139, 0.2);
}

.sc-body {
  min-width: 0;
  position: relative;
  z-index: 1;
}

.sc-value {
  font-size: 28px;
  font-weight: 800;
  line-height: 1.1;
  letter-spacing: -0.02em;
  color: #f1f5f9;
}

.sc-label {
  margin-top: 4px;
  font-size: 13px;
  font-weight: 600;
  color: #94a3b8;
}

.sc-sub {
  margin-left: 6px;
  color: #64748b;
  font-weight: 500;
}

.sc-glow {
  position: absolute;
  top: 0;
  right: 0;
  width: 120px;
  height: 120px;
  border-radius: 50%;
  filter: blur(40px);
  opacity: 0.3;
  pointer-events: none;
}

.sc-glow--primary { background: #06b6d4; }
.sc-glow--success { background: #10b981; }
.sc-glow--warning { background: #f59e0b; }
.sc-glow--danger { background: #ef4444; }
.sc-glow--info { background: #64748b; }

@media (max-width: 768px) {
  .glass-stat-card {
    padding: 16px 18px;
    gap: 12px;
  }
  .sc-icon {
    width: 44px;
    height: 44px;
    font-size: 20px;
  }
  .sc-value {
    font-size: 22px;
  }
  .sc-label {
    font-size: 12px;
  }
}
</style>
