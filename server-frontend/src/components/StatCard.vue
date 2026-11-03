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
  <div class="stat-card">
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
  </div>
</template>

<style scoped>
.stat-card {
  display: flex;
  align-items: center;
  gap: 14px;
  padding: 18px 20px;
  background: linear-gradient(180deg, #16223a 0%, #111a2b 100%);
  border: 1px solid rgba(255, 255, 255, 0.07);
  border-radius: 12px;
  box-shadow: 0 10px 30px rgba(2, 6, 23, 0.35);
}

.sc-icon {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 46px;
  height: 46px;
  border-radius: 11px;
  flex-shrink: 0;
  font-size: 22px;
}

.sc-icon--primary {
  background: rgba(37, 99, 235, 0.18);
  color: #93b4fb;
}
.sc-icon--success {
  background: rgba(34, 197, 94, 0.16);
  color: #86efac;
}
.sc-icon--warning {
  background: rgba(245, 158, 11, 0.16);
  color: #fcd34d;
}
.sc-icon--danger {
  background: rgba(239, 68, 68, 0.16);
  color: #fca5a5;
}
.sc-icon--info {
  background: rgba(34, 211, 238, 0.16);
  color: #67e8f9;
}

.sc-body {
  min-width: 0;
}

.sc-value {
  font-size: 24px;
  font-weight: 700;
  line-height: 1.1;
  letter-spacing: -0.01em;
  color: #e6edf7;
}

.sc-label {
  margin-top: 4px;
  font-size: 12.5px;
  font-weight: 500;
  color: #8fa0b8;
}

.sc-sub {
  margin-left: 6px;
  color: #64748b;
}

@media (max-width: 768px) {
  .stat-card {
    padding: 12px 14px;
    gap: 10px;
  }
  .sc-icon {
    width: 38px;
    height: 38px;
    font-size: 18px;
  }
  .sc-value {
    font-size: 19px;
  }
  .sc-label {
    font-size: 12px;
  }
}
</style>