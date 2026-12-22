<script setup>
import { computed } from "vue";
import { fmtEpoch } from "../api";

const props = defineProps({
  status: { type: Object, default: null },
  loading: { type: Boolean, default: false },
});

const mc = computed(() => props.status?.minimum_consumption || null);
const mcDue = computed(() => (mc.value?.phase || "").toUpperCase() === "DUE");
const shortfall = computed(() => {
  if (!mc.value) return "-";
  const est = mc.value.estimatedShortfall;
  if (typeof est === "number" && est > 0) return est;
  return Math.max(0, (mc.value.minimumPoints || 0) - (mc.value.spentPoints || 0));
});
const pct = computed(() => {
  if (!mc.value) return 0;
  return Math.min(100, ((mc.value.spentPoints || 0) / (mc.value.minimumPoints || 1)) * 100);
});
</script>
<template>
  <section class="card consumption-card">
    <div class="section-title">
      <h3 class="card-heading">
        <svg class="card-icon" viewBox="0 0 24 24" aria-hidden="true">
          <path d="M12 2a10 10 0 1 0 10 10A10 10 0 0 0 12 2Zm1 15h-2v-1.1a3.2 3.2 0 0 1-2.5-2.6l1.9-.3a1.4 1.4 0 0 0 1.6 1.2c.9 0 1.5-.4 1.5-1s-.4-.9-1.7-1.2c-2-.5-3-1.2-3-2.8a2.7 2.7 0 0 1 2.2-2.7V5h2v1.1a2.9 2.9 0 0 1 2.2 2.2l-1.9.4a1.3 1.3 0 0 0-1.4-1c-.8 0-1.3.4-1.3.9s.4.8 1.8 1.1c2 .5 2.9 1.2 2.9 2.9a2.8 2.8 0 0 1-2.3 2.8Z" />
        </svg>
        <span>最低消费预估</span>
      </h3>
      <span v-if="mcDue" class="badge err">结算期临近</span>
      <span v-else-if="mc && shortfall === 0" class="badge ok">已达标</span>
    </div>
    <div v-if="loading && !status" class="skeleton-stack" aria-busy="true">
      <div class="skeleton skeleton-line"></div>
      <div class="skeleton skeleton-line short"></div>
    </div>
    <div v-else-if="!status" class="empty">暂时无法读取最低消费数据。</div>
    <div v-else-if="!status.logged_in" class="empty">登录后查看最低消费预估。</div>
    <div v-else-if="!mc" class="empty">暂无最低消费数据</div>
    <template v-else>
      <div class="consumption-meta">
        <span>距标准还差 <b class="num shortfall-num">{{ shortfall }}</b> 分</span>
        <span class="muted num">当前 {{ mc.spentPoints ?? 0 }} / {{ mc.minimumPoints ?? 0 }}（{{ Math.round(pct) }}%）</span>
      </div>
      <div class="progress">
        <div :class="{ done: shortfall === 0 }" :style="{ width: pct + '%' }"></div>
      </div>
      <div class="muted consumption-time num">结算时间：{{ mc.nextSettlementAt ? fmtEpoch(mc.nextSettlementAt) : "-" }}</div>
    </template>
  </section>
</template>
<style scoped>
.consumption-meta {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--space-3);
  margin-bottom: var(--space-2);
  flex-wrap: wrap;
}
.shortfall-num {
  color: var(--color-accent-strong);
  font-size: var(--font-lg);
}
.consumption-time {
  margin-top: var(--space-2);
}
</style>
