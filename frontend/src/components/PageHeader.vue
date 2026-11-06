<script setup lang="ts">
defineProps<{
  title: string
  desc?: string
}>()
</script>

<template>
  <div class="glass-page-header">
    <div class="ph-content">
      <h2 class="ph-title">{{ title }}</h2>
      <p v-if="desc" class="ph-desc">{{ desc }}</p>
    </div>
    <div class="ph-actions">
      <slot name="actions" />
    </div>
    <div class="ph-glow" />
  </div>
</template>

<style scoped>
.glass-page-header {
  position: relative;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  margin-bottom: 24px;
  padding: 24px 28px;
  background: rgba(255, 255, 255, 0.03);
  backdrop-filter: blur(20px);
  border: 1px solid rgba(255, 255, 255, 0.06);
  border-radius: 16px;
  box-shadow: 0 8px 32px rgba(0, 0, 0, 0.2);
  overflow: hidden;
}

.ph-content {
  position: relative;
  z-index: 1;
}

.ph-title {
  margin: 0;
  font-size: 20px;
  font-weight: 800;
  color: #f1f5f9;
  letter-spacing: -0.01em;
}

.ph-desc {
  margin: 6px 0 0;
  font-size: 13px;
  color: #94a3b8;
}

.ph-actions {
  position: relative;
  z-index: 1;
  flex-shrink: 0;
}

.ph-glow {
  position: absolute;
  top: -50%;
  right: -10%;
  width: 300px;
  height: 300px;
  background: radial-gradient(circle, rgba(6, 182, 212, 0.1) 0%, transparent 70%);
  pointer-events: none;
}

@media (max-width: 768px) {
  .glass-page-header {
    flex-direction: column;
    align-items: flex-start;
    padding: 18px 20px;
  }
  .ph-actions {
    width: 100%;
    display: flex;
    justify-content: flex-end;
  }
}
</style>
