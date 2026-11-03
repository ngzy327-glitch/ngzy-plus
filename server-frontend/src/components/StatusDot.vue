<script setup lang="ts">
defineProps<{
  tone: "success" | "info" | "warning" | "danger" | "primary"
  label?: string
  pulse?: boolean
}>()
</script>

<template>
  <span class="status-dot">
    <span class="dot" :class="[`dot--${tone}`, { 'dot--pulse': pulse }]" />
    <span v-if="label" class="dot-label">{{ label }}</span>
  </span>
</template>

<style scoped>
.status-dot {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

.dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  flex-shrink: 0;
}

.dot--success {
  background: #22c55e;
}
.dot--info {
  background: #64748b;
}
.dot--warning {
  background: #f59e0b;
}
.dot--danger {
  background: #ef4444;
}
.dot--primary {
  background: #3b82f6;
}

.dot--pulse {
  animation: dot-pulse 1.8s infinite;
}

.dot--success.dot--pulse {
  animation-name: dot-pulse-success;
}

@keyframes dot-pulse-success {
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

@keyframes dot-pulse {
  0% {
    box-shadow: 0 0 0 0 rgba(37, 99, 235, 0.5);
  }
  70% {
    box-shadow: 0 0 0 6px rgba(37, 99, 235, 0);
  }
  100% {
    box-shadow: 0 0 0 0 rgba(37, 99, 235, 0);
  }
}

.dot-label {
  font-size: 12.5px;
  color: var(--el-text-color-regular);
}
</style>