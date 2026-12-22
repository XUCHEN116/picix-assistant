<script setup>
import { computed } from "vue";
import { toEpochSec } from "../api";

const props = defineProps({
  status: { type: Object, default: null },
  config: { type: Object, default: null },
  loading: { type: Boolean, default: false },
});
const emit = defineEmits(["go-history"]);

const acceptCodes = computed(() => props.config?.accept_task_codes || []);
const tasks = computed(() =>
  (props.status?.tasks || []).filter((t) => acceptCodes.value.includes(t.code))
);

function prog(t) {
  const p = t.progress && typeof t.progress === "object" ? t.progress : null;
  const claimed = !!p || typeof t.progress === "number";
  const curRaw = p ? p.progress : typeof t.progress === "number" ? t.progress : 0;
  const cur = Number(curRaw ?? 0);
  const tgt = Number((p ? p.target : null) ?? t.progressTarget ?? t.target ?? 0);
  const finishedAt = toEpochSec(p?.finishedAt ?? t.finishedAt);
  const done = p?.status === "COMPLETED" || !!finishedAt || (tgt > 0 && cur >= tgt);
  const active = claimed && !done && (p?.status === "ACTIVE" || !p?.status);
  return {
    cur: Number.isNaN(cur) ? 0 : cur,
    tgt: Number.isNaN(tgt) ? 0 : tgt,
    claimed,
    finishedAt,
    done,
    active,
    pct: tgt > 0 ? Math.min(100, (cur / tgt) * 100) : 0,
  };
}

function statusBadge(p) {
  if (p.done) return { cls: "ok", text: "已完成" };
  if (!p.claimed) return { cls: "muted", text: "未领取" };
  if (p.active) return { cls: "warn", text: "进行中" };
  return { cls: "muted", text: "已过期" };
}

function rel(sec) {
  const d = sec - Math.floor(Date.now() / 1000);
  const a = Math.abs(d);
  const f = (n, u) => (d >= 0 ? `${n} ${u}后` : `${n} ${u}前`);
  if (a < 3600) return f(Math.max(1, Math.round(a / 60)), "分钟");
  if (a < 86400) return f(Math.round(a / 3600), "小时");
  return f(Math.round(a / 86400), "天");
}

function hint(t) {
  const p = prog(t);
  if (p.done) return p.finishedAt ? `完成于 ${rel(p.finishedAt)}` : "";
  const raw = t.progress && typeof t.progress === "object" ? t.progress : null;
  let dl = toEpochSec(raw?.periodEndsAt ?? t.periodEndsAt ?? raw?.cycleEndAt ?? t.cycleEndAt);
  if (!dl && t.periodType !== "DAILY") {
    dl = toEpochSec(props.status?.minimum_consumption?.nextSettlementAt);
  }
  if (!dl && t.periodType === "DAILY") {
    const e = new Date();
    e.setHours(24, 0, 0, 0);
    dl = Math.floor(e.getTime() / 1000);
  }
  return dl ? `截止于 ${rel(dl)}` : "";
}
</script>
<template>
  <section class="card tasks-card">
    <div class="section-title">
      <h3 class="card-heading">
        <svg class="card-icon" viewBox="0 0 24 24" aria-hidden="true">
          <path d="M9 16.17 4.83 12l-1.42 1.41L9 19 21 7l-1.41-1.41L9 16.17Z" />
        </svg>
        <span>今日任务</span>
      </h3>
      <button type="button" class="btn ghost small" @click="emit('go-history')">查看历史 →</button>
    </div>
    <div v-if="loading && !status" class="skeleton-stack" aria-busy="true">
      <div class="skeleton skeleton-tile"></div>
      <div class="skeleton skeleton-tile"></div>
    </div>
    <div v-else-if="!status" class="empty">暂时无法读取任务进度。</div>
    <div v-else-if="!status.logged_in" class="empty">登录后查看今日任务。</div>
    <div v-else-if="!tasks.length" class="empty">暂无已选任务，可在配置页「总解析」后选择。</div>
    <div v-else class="task-list">
      <article v-for="t in tasks" :key="t.code" class="task-item">
        <div class="task-head">
          <span class="task-name">{{ t.name || t.code }}</span>
          <span class="muted task-num num">{{ prog(t).cur }} / {{ prog(t).tgt }}</span>
          <span class="badge" :class="statusBadge(prog(t)).cls">{{ statusBadge(prog(t)).text }}</span>
        </div>
        <div class="progress">
          <div :class="{ done: prog(t).done }" :style="{ width: prog(t).pct + '%' }"></div>
        </div>
        <div v-if="hint(t)" class="task-hint muted num">{{ hint(t) }}</div>
      </article>
    </div>
  </section>
</template>
<style scoped>
.task-list { display: flex; flex-direction: column; gap: var(--space-3); }
.task-item {
  padding: var(--space-3);
  background: var(--color-surface-raised);
  border: var(--border-width-thin) solid var(--color-border-subtle);
  border-radius: var(--radius-md);
  box-shadow: var(--card-highlight);
}
.task-head { display: flex; align-items: center; gap: var(--space-2); min-width: 0; }
.task-name {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-weight: var(--weight-semibold);
}
.task-num { margin-left: auto; white-space: nowrap; }
.task-item .progress { margin-top: var(--space-2); }
.task-hint { margin-top: var(--space-1); font-size: var(--font-xs); }
</style>
