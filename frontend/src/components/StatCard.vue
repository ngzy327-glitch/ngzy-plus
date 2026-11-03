<script setup lang="ts">
withDefaults(
  defineProps<{
    label: string
    value: string | number
    total?: string | number
    tone?: "primary" | "success" | "warning" | "danger" | "info"
    sub?: string
  }>(),
  { tone: "primary" }
)
</script>

<template>
  <div class="stat-card">
    <div class="sc-top">
      <span class="sc-icon" :class="`sc-icon--${tone}`">
        <slot name="icon" />
      </span>
      <span class="sc-label">{{ label }}</span>
    </div>
    <div class="sc-value">
      <span class="tnum">{{ value }}</span>
      <span v-if="total !== undefined" class="sc-total tnum">/{{ total }}</span>
    </div>
    <div v-if="sub" class="sc-sub">{{ sub }}</div>
  </div>
</template>

<style scoped>
.stat-card {
  padding: 18px 20px;
  background: #fff;
  border: 1px solid var(--app-border);
  border-radius: var(--app-radius);
  box-shadow: var(--app-shadow);
}

.sc-top {
  display: flex;
  align-items: center;
  gap: 10px;
}

.sc-icon {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 32px;
  height: 32px;
  border-radius: 9px;
  flex-shrink: 0;
  font-size: 18px;
}

.sc-icon--primary {
  background: #eff4fe;
  color: #2563eb;
}
.sc-icon--success {
  background: #ecfdf5;
  color: #16a34a;
}
.sc-icon--warning {
  background: #fffbeb;
  color: #d97706;
}
.sc-icon--danger {
  background: #fef2f2;
  color: #ef4444;
}
.sc-icon--info {
  background: #f1f5f9;
  color: #64748b;
}

.sc-label {
  font-size: 13.5px;
  color: var(--el-text-color-secondary);
}

.sc-value {
  margin-top: 14px;
  display: flex;
  align-items: baseline;
  gap: 3px;
  font-size: 28px;
  font-weight: 700;
  line-height: 1.15;
  letter-spacing: -0.02em;
  color: var(--el-text-color-primary);
}

.sc-total {
  font-size: 15px;
  font-weight: 500;
  color: var(--el-text-color-placeholder);
}

.sc-sub {
  margin-top: 8px;
  font-size: 12.5px;
  color: var(--el-text-color-placeholder);
}

@media (max-width: 768px) {
  .stat-card {
    padding: 14px 16px;
  }
  .sc-value {
    margin-top: 10px;
    font-size: 22px;
  }
}
</style>
