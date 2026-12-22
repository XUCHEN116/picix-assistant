<script setup>
import { computed, ref, watch } from "vue";
import { api, countConfirmedUnlocks, STATUS_LABEL, TRIGGER_LABEL } from "../api";

const props = defineProps({
  active: { type: Boolean, default: false },
});

const runs = ref([]);
const loading = ref(false);
const loaded = ref(false);
const error = ref("");

async function load() {
  loading.value = true;
  error.value = "";
  try {
    runs.value = await api("/runs?limit=50");
    loaded.value = true;
  } catch (e) {
    error.value = e.message;
  } finally {
    loading.value = false;
  }
}

watch(
  () => props.active,
  (isActive) => {
    if (isActive && !loaded.value && !loading.value) {
      load();
    }
  },
  { immediate: true }
);

function statusBadge(s) {
  return s === "success" ? "ok" : s === "partial" ? "warn" : s === "failed" ? "err" : "muted";
}

function runTs(r) {
  return r.finished_at || r.started_at || 0;
}

function dayLabel(sec) {
  if (!sec) return "未知日期";
  const d = new Date(sec * 1000);
  const now = new Date();
  const startOf = (dt) => new Date(dt.getFullYear(), dt.getMonth(), dt.getDate()).getTime();
  const diffDays = Math.round((startOf(now) - startOf(d)) / 86400000);
  if (diffDays === 0) return "今天";
  if (diffDays === 1) return "昨天";
  return `${d.getMonth() + 1}-${d.getDate()}`;
}

function timeOfDay(sec) {
  if (!sec) return "-";
  return new Date(sec * 1000).toLocaleTimeString("zh-CN", { hour12: false });
}

const groups = computed(() => {
  const out = [];
  let cur = null;
  for (const r of runs.value) {
    const label = dayLabel(runTs(r));
    if (!cur || cur.label !== label) {
      cur = { label, items: [] };
      out.push(cur);
    }
    cur.items.push(r);
  }
  return out;
});

function invalidate() {
  loaded.value = false;
  if (props.active && !loading.value) {
    load();
  }
}

defineExpose({ load, invalidate });
</script>

<template>
  <div class="card history-card">
    <div class="section-title history-header">
      <h3 class="card-heading">
        <svg class="card-icon" viewBox="0 0 24 24" aria-hidden="true">
          <path d="M12 4a8 8 0 1 1-7.45 5.08H2l3.2 3.2 3.2-3.2H6.74A6 6 0 1 0 12 6a5.9 5.9 0 0 0-3.19.93L7.4 5.52A7.94 7.94 0 0 1 12 4Zm-1 4v5l4.2 2.5.8-1.3-3.5-2.1V8H11Z" />
        </svg>
        <span>执行历史</span>
      </h3>
      <button type="button" class="btn ghost small" :disabled="loading" @click="load">
        {{ loading ? "刷新中…" : "刷新" }}
      </button>
    </div>
    <div v-if="loading && !runs.length" class="skeleton-stack" aria-busy="true">
      <div class="skeleton skeleton-line"></div>
      <div class="skeleton skeleton-line"></div>
      <div class="skeleton skeleton-line short"></div>
    </div>
    <div v-else-if="error" class="alert err" role="alert">{{ error }}</div>
    <div v-else-if="!runs.length" class="empty">暂无历史</div>
    <div v-else class="history-groups">
      <section v-for="g in groups" :key="g.label" class="history-group">
        <h4 class="history-day">{{ g.label }}</h4>
        <div class="run-list">
          <article v-for="r in g.items" :key="r.id" class="run-item">
            <div class="run-head">
              <time class="muted num">{{ timeOfDay(runTs(r)) }}</time>
              <span class="badge plain">{{ TRIGGER_LABEL[r.trigger] || r.trigger }}</span>
              <span class="badge" :class="statusBadge(r.status)">{{ STATUS_LABEL[r.status] || r.status }}</span>
              <span class="muted num run-summary">
                解锁 {{ countConfirmedUnlocks(r.detail) }} · 领取 {{ r.detail?.accepted?.length || 0 }}
                <template v-if="r.detail?.errors?.length"> · 错误 {{ r.detail.errors.length }}</template>
              </span>
            </div>
            <details class="run-detail">
              <summary class="muted">展开运行明细</summary>
              <div class="run-detail-body">
                <div v-for="(s, i) in r.detail?.steps || []" :key="'s' + i" class="detail-line muted">→ {{ s }}</div>
                <div v-for="(u, i) in r.detail?.unlocks || []" :key="'u' + i" class="detail-line">
                  <span :class="u.ok ? 'mark-ok' : 'mark-err'">{{ u.ok ? "✓" : "✗" }}</span>
                  <span>解锁 movieId={{ u.movieId }} (listId={{ u.listId }})</span>
                  <span v-if="u.error" class="alert err inline-error">{{ u.error }}</span>
                </div>
                <div v-for="(e, i) in r.detail?.errors || []" :key="'e' + i" class="detail-line run-error">⚠ {{ e }}</div>
              </div>
            </details>
          </article>
        </div>
      </section>
    </div>
  </div>
</template>

<style scoped>
.history-groups {
  display: flex;
  flex-direction: column;
  gap: var(--space-5);
}
.history-day {
  margin: 0 0 var(--space-2);
  color: var(--color-accent-strong);
  font-size: var(--font-xs);
  font-weight: var(--weight-semibold);
  letter-spacing: 0.04em;
}
.run-list {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
}
.run-item {
  padding: var(--space-3);
  background: var(--color-surface-raised);
  border: var(--border-width-thin) solid var(--color-border-subtle);
  border-radius: var(--radius-md);
  transition: border-color 0.15s ease;
}
.run-item:hover {
  border-color: var(--color-border);
}
.history-header h3 {
  margin: 0;
}
.inline-error {
  display: inline;
  margin-left: var(--space-2);
  padding: 0.1rem var(--space-2);
  font-size: var(--font-xs);
}
.run-error {
  color: var(--color-danger);
}
.mark-ok {
  color: var(--color-success);
  font-weight: var(--weight-bold);
}
.mark-err {
  color: var(--color-danger);
  font-weight: var(--weight-bold);
}
.run-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--space-2);
}
.run-summary {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
}
.run-detail {
  margin-top: var(--space-2);
}
.run-detail-body {
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
  margin-top: var(--space-2);
  padding: var(--space-2) var(--space-3);
  background: var(--color-field);
  border-left: 0.125rem solid var(--color-accent-border-strong);
  border-radius: 0 var(--radius-sm) var(--radius-sm) 0;
  font-size: var(--font-sm);
}
.detail-line {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--space-2);
}
@media (max-width: 36rem) {
  .run-summary {
    flex-basis: 100%;
  }
}
</style>
