<script setup>
import { onMounted, onUnmounted, ref } from "vue";
import ConfigView from "./components/ConfigView.vue";
import HistoryView from "./components/HistoryView.vue";
import PackagesCard from "./components/PackagesCard.vue";
import TasksCard from "./components/TasksCard.vue";
import ConsumptionCard from "./components/ConsumptionCard.vue";
import StatusHeader from "./components/StatusHeader.vue";
import { api, apiWithMeta, countConfirmedUnlocks, fmtTime, STATUS_LABEL } from "./api";

const tab = ref("status");
const status = ref(null);
const config = ref(null);
const tgStatus = ref({ linked: false });
const loadingStatus = ref(true);
const refreshing = ref(false);
const statusStale = ref(false);
const statusError = ref("");
const historyRef = ref(null);
const packagesRef = ref(null);
let loadSeq = 0;
let staleTimer = null;

async function loadAll(force = false, opts = {}) {
  const seq = ++loadSeq;
  clearTimeout(staleTimer);
  staleTimer = null;
  if (force && !opts.quiet) refreshing.value = true;
  else if (!status.value) loadingStatus.value = true;
  statusError.value = "";
  const statusPath = force ? "/status?refresh=1" : "/status";
  try {
    const [picixRes, cfg, telegram] = await Promise.all([
      apiWithMeta(statusPath),
      api("/config"),
      api("/tg/status"),
    ]);
    if (seq !== loadSeq) return;
    status.value = picixRes.data;
    statusStale.value = picixRes.cache === "stale";
    config.value = cfg;
    tgStatus.value = telegram;
    if (picixRes.cache === "stale" && !force && !opts.fromRevalidate) {
      staleTimer = setTimeout(() => {
        if (loadSeq === seq) {
          loadAll(true, { fromRevalidate: true, quiet: true });
        }
      }, 150);
    }
  } catch (e) {
    if (seq !== loadSeq) return;
    statusError.value = e.message;
  } finally {
    if (seq === loadSeq) {
      loadingStatus.value = false;
      refreshing.value = false;
    }
  }
}

async function refreshAll() {
  await Promise.all([loadAll(true), packagesRef.value?.load(true)]);
}

async function retryLoad() {
  const jobs = [loadAll(true), packagesRef.value?.load(true)];
  if (tab.value === "history") jobs.push(historyRef.value?.load());
  await Promise.all(jobs);
}

async function onChanged(kind = "config") {
  await loadAll(false);
  historyRef.value?.invalidate();
  if (kind === "run") {
    packagesRef.value?.load(true);
  }
}

function todayRuns() {
  const runs = status.value?.last_runs || [];
  const now = new Date();
  return runs.filter((r) => {
    const d = new Date((r.started_at || 0) * 1000);
    return (
      d.getFullYear() === now.getFullYear() &&
      d.getMonth() === now.getMonth() &&
      d.getDate() === now.getDate()
    );
  });
}

function runSummary(r) {
  const d = r.detail || {};
  const unlocks = countConfirmedUnlocks(d);
  const errors = Array.isArray(d.errors) ? d.errors.filter(Boolean) : [];
  const parts = [];
  if (unlocks) parts.push(`解锁 ${unlocks}`);
  if (errors.length) parts.push(errors[0].slice(0, 36));
  return parts.join(" · ") || (r.status === "skipped" ? "已跳过" : "-");
}

onMounted(() => loadAll(false));
onUnmounted(() => clearTimeout(staleTimer));
</script>
<template>
  <div class="app-shell">
    <header class="topbar">
      <div class="topbar-inner">
        <div class="brand">
          <span class="logo-wrap">
            <img src="/picix-icon.png" alt="picix" class="logo" />
          </span>
          <h1>picix-assistant</h1>
          <span v-if="status?.version" class="ver num">v{{ status.version }}</span>
        </div>
        <nav class="segmented-nav" aria-label="主导航">
          <button
            type="button"
            class="tab"
            :class="{ active: tab === 'status' }"
            :aria-current="tab === 'status' ? 'page' : undefined"
            @click="tab = 'status'"
          >
            <svg class="tab-icon" viewBox="0 0 24 24" aria-hidden="true">
              <path d="M4 13h6V4H4v9Zm0 7h6v-5H4v5Zm10 0h6V11h-6v9Zm0-16v5h6V4h-6Z" />
            </svg>
            <span>状态</span>
          </button>
          <button
            type="button"
            class="tab"
            :class="{ active: tab === 'config' }"
            :aria-current="tab === 'config' ? 'page' : undefined"
            @click="tab = 'config'"
          >
            <svg class="tab-icon" viewBox="0 0 24 24" aria-hidden="true">
              <path d="M12 8.5a3.5 3.5 0 1 0 0 7 3.5 3.5 0 0 0 0-7Zm8.94 2.5-.02-.04-2.01-.32a6.9 6.9 0 0 0-.69-1.66l1.19-1.66a1 1 0 0 0-.11-1.29l-1.33-1.33a1 1 0 0 0-1.29-.11l-1.66 1.19a6.9 6.9 0 0 0-1.66-.69l-.32-2.01A1 1 0 0 0 12.06 2h-2.12a1 1 0 0 0-.98.8l-.32 2.01a6.9 6.9 0 0 0-1.66.69L5.32 4.31a1 1 0 0 0-1.29.11L2.7 5.75a1 1 0 0 0-.11 1.29L3.78 8.7a6.9 6.9 0 0 0-.69 1.66l-2.01.32A1 1 0 0 0 .28 11.66v2.12a1 1 0 0 0 .8.98l2.01.32c.16.58.39 1.14.69 1.66l-1.19 1.66a1 1 0 0 0 .11 1.29l1.33 1.33a1 1 0 0 0 1.29.11l1.66-1.19c.52.3 1.08.53 1.66.69l.32 2.01a1 1 0 0 0 .98.8h2.12a1 1 0 0 0 .98-.8l.32-2.01a6.9 6.9 0 0 0 1.66-.69l1.66 1.19a1 1 0 0 0 1.29-.11l1.33-1.33a1 1 0 0 0 .11-1.29l-1.19-1.66c.3-.52.53-1.08.69-1.66l2.01-.32a1 1 0 0 0 .8-.98v-2.12a1 1 0 0 0-.8-.98Z" />
            </svg>
            <span>配置</span>
          </button>
          <button
            type="button"
            class="tab"
            :class="{ active: tab === 'history' }"
            :aria-current="tab === 'history' ? 'page' : undefined"
            @click="tab = 'history'"
          >
            <svg class="tab-icon" viewBox="0 0 24 24" aria-hidden="true">
              <path d="M12 4a8 8 0 1 1-7.45 5.08H2l3.2 3.2 3.2-3.2H6.74A6 6 0 1 0 12 6a5.9 5.9 0 0 0-3.19.93L7.4 5.52A7.94 7.94 0 0 1 12 4Zm-1 4v5l4.2 2.5.8-1.3-3.5-2.1V8H11Z" />
            </svg>
            <span>历史</span>
          </button>
        </nav>
      </div>
    </header>

    <div class="container">
      <div v-if="statusError" class="alert err status-error-banner" role="alert">
        <div class="status-error-text">
          <svg class="inline-icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 2 1 21h22L12 2Zm1 14h-2v2h2v-2Zm0-6h-2v4h2v-4Z" /></svg>
          <span>{{ statusError }}</span>
        </div>
        <button
          type="button"
          class="btn small"
          :disabled="loadingStatus || refreshing"
          @click="retryLoad"
        >
          {{ loadingStatus || refreshing ? "重试中…" : "重试" }}
        </button>
      </div>

      <main v-show="tab === 'status'" class="view-pane">
        <StatusHeader
          :status="status"
          :tg-status="tgStatus"
          :loading="loadingStatus"
          :refreshing="refreshing"
          :stale="statusStale"
          @refresh="refreshAll"
          @run="onChanged('run')"
          @run-force="onChanged('run')"
          @go-config="tab = 'config'"
        />
        <div class="status-grid">
          <TasksCard :status="status" :config="config" :loading="loadingStatus" @go-history="tab = 'history'" />
          <PackagesCard ref="packagesRef" :status="status" :loading-parent="loadingStatus" />
        </div>
        <ConsumptionCard :status="status" :loading="loadingStatus" />
        <section class="card runs-card">
          <div class="section-title">
            <h3 class="card-heading">
              <svg class="card-icon" viewBox="0 0 24 24" aria-hidden="true">
                <path d="M19 4h-1V2h-2v2H8V2H6v2H5a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2V6a2 2 0 0 0-2-2Zm0 16H5V10h14v10Zm0-12H5V6h14v2Z" />
              </svg>
              <span>今日运行记录</span>
            </h3>
            <button type="button" class="btn ghost small" @click="tab = 'history'">查看全部历史 →</button>
          </div>
          <div v-if="loadingStatus && !status" class="skeleton-stack" aria-busy="true">
            <div class="skeleton skeleton-line"></div>
            <div class="skeleton skeleton-line short"></div>
          </div>
          <div v-else-if="!status" class="empty">暂时无法读取运行记录。</div>
          <div v-else-if="!todayRuns().length" class="empty">今天还没有运行记录。</div>
          <div v-else class="run-list">
            <div v-for="r in todayRuns()" :key="r.id" class="run-row">
              <time class="muted num run-time">{{ fmtTime(r.started_at * 1000) }}</time>
              <span
                class="badge"
                :class="r.status === 'success' ? 'ok' : r.status === 'failed' ? 'err' : r.status === 'partial' ? 'warn' : 'muted'"
              >
                {{ STATUS_LABEL[r.status] || r.status }}
              </span>
              <span class="run-summary">{{ runSummary(r) }}</span>
            </div>
          </div>
        </section>
      </main>

      <main v-show="tab === 'config'" class="view-pane config-page">
        <ConfigView
          :active="tab === 'config'"
          :status="status"
          :config="config"
          :tg-status="tgStatus"
          :loading-status="loadingStatus"
          @changed="onChanged"
        />
      </main>

      <main v-show="tab === 'history'" class="view-pane">
        <HistoryView ref="historyRef" :active="tab === 'history'" />
      </main>
    </div>
  </div>
</template>
<style scoped>
.app-shell {
  min-height: 100dvh;
}
.topbar {
  position: sticky;
  top: 0;
  z-index: 30;
  width: 100%;
  background: var(--color-surface-glass);
  backdrop-filter: blur(14px);
  -webkit-backdrop-filter: blur(14px);
  border-bottom: var(--border-width-thin) solid var(--color-border-subtle);
  box-shadow: var(--shadow-sm);
}
.topbar-inner {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-4);
  max-width: var(--container-max);
  margin: 0 auto;
  padding: var(--space-3) var(--container-pad-x);
}
.container {
  max-width: var(--container-max);
  margin: 0 auto;
  padding: var(--space-5) var(--container-pad-x) var(--container-pad-bottom);
}
.brand {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  min-width: 0;
}
.logo-wrap {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  padding: var(--space-1);
  background: var(--color-surface-raised);
  border: var(--border-width-thin) solid var(--color-border);
  border-radius: var(--radius-md);
  box-shadow: var(--card-highlight);
}
.logo {
  width: var(--size-logo);
  height: var(--size-logo);
  display: block;
}
.brand h1 {
  margin: 0;
  font-size: clamp(1.05rem, 0.92rem + 0.5vw, 1.25rem);
  font-weight: var(--weight-bold);
  letter-spacing: -0.02em;
  background: linear-gradient(125deg var(--in-oklch), var(--color-accent), var(--color-accent-strong));
  -webkit-background-clip: text;
  background-clip: text;
  color: transparent;
}
.ver {
  padding: 0.125rem var(--space-2);
  color: var(--color-text-muted);
  font-size: var(--font-xs);
  background: var(--color-muted-background);
  border: var(--border-width-thin) solid var(--color-muted-border);
  border-radius: var(--radius-pill);
}
.segmented-nav {
  display: flex;
  align-items: center;
  gap: var(--space-1);
  padding: var(--space-1);
  background: var(--color-field);
  border: var(--border-width-thin) solid var(--color-border-subtle);
  border-radius: var(--radius-pill);
  box-shadow: inset 0 0.0625rem 0.1875rem rgba(0, 0, 0, 0.35);
}
.tab {
  appearance: none;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: var(--space-1);
  padding: var(--space-2) var(--space-4);
  color: var(--color-text-muted);
  font-size: var(--font-md);
  font-weight: var(--weight-medium);
  background: transparent;
  border: var(--border-width-thin) solid transparent;
  border-radius: var(--radius-pill);
  cursor: pointer;
  transition: color 0.16s ease, background-color 0.16s ease, border-color 0.16s ease, box-shadow 0.16s ease;
}
.tab:hover:not(.active) {
  color: var(--color-text-secondary);
}
.tab.active {
  color: var(--color-text);
  font-weight: var(--weight-semibold);
  background: var(--color-surface-raised);
  border-color: var(--color-border);
  box-shadow: var(--shadow-sm), var(--card-highlight);
}
.tab-icon {
  width: 0.95rem;
  height: 0.95rem;
  fill: currentColor;
  flex-shrink: 0;
  opacity: 0.85;
}
.inline-icon {
  width: 1rem;
  height: 1rem;
  fill: currentColor;
  flex-shrink: 0;
}
.status-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--space-4);
  margin-bottom: var(--space-4);
}
.status-grid > .card {
  margin-bottom: 0;
}
.runs-card {
  margin-top: var(--space-4);
}
.run-list {
  display: flex;
  flex-direction: column;
}
.run-row {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  padding: var(--space-2) var(--space-2);
  margin-inline: calc(var(--space-2) * -1);
  border-radius: var(--radius-md);
  border-bottom: var(--border-width-thin) solid var(--color-border-subtle);
  transition: background-color 0.15s ease;
}
.run-row:hover {
  background: var(--color-row-hover);
}
.run-row:last-child {
  border-bottom: 0;
}
.run-time {
  white-space: nowrap;
}
.run-summary {
  min-width: 0;
  color: var(--color-text-secondary);
  overflow: hidden;
  text-overflow: ellipsis;
}
.status-error-banner {
  justify-content: space-between;
  gap: var(--space-3);
  flex-wrap: wrap;
}
.status-error-text {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  min-width: 0;
  flex: 1 1 12rem;
}
.config-page {
  display: flex;
  flex-direction: column;
}
@media (max-width: 45rem) {
  .status-grid {
    grid-template-columns: 1fr;
  }
}
@media (max-width: 32.5rem) {
  .container {
    padding: var(--space-4) var(--space-3) var(--space-7);
  }
  .topbar-inner {
    padding: var(--space-2) var(--space-3);
    flex-wrap: wrap;
    gap: var(--space-2);
  }
  .segmented-nav {
    width: 100%;
  }
  .tab {
    flex: 1;
    padding-inline: var(--space-2);
  }
  .run-row {
    align-items: flex-start;
    flex-wrap: wrap;
  }
}
</style>
