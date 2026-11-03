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
  background: #ffffff;
  border: 1px solid #eef0f3;
  border-radius: 12px;
  box-shadow: 0 1px 2px rgba(16, 24, 40, 0.04), 0 1px 3px rgba(16, 24, 40, 0.06);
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
  background: #eef3fe;
  color: #2563eb;
}
.sc-icon--success {
  background: #ecf9f0;
  color: #16a34a;
}
.sc-icon--warning {
  background: #fdf5e8;
  color: #d97706;
}
.sc-icon--danger {
  background: #fdecec;
  color: #dc2626;
}
.sc-icon--info {
  background: #f1f3f6;
  color: #64748b;
}

.sc-body {
  min-width: 0;
}

.sc-value {
  font-size: 24px;
  font-weight: 700;
  line-height: 1.1;
  letter-spacing: -0.01em;
  color: #1f2937;
}

.sc-label {
  margin-top: 4px;
  font-size: 12.5px;
  font-weight: 500;
  color: #9aa3af;
}

.sc-sub {
  margin-left: 6px;
  color: #b0b8c1;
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