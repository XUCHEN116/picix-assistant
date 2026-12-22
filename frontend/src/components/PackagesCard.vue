<script setup>
import { onMounted, ref, watch } from "vue";
import { api, fmtEpoch, toEpochSec } from "../api";

const props = defineProps({
  status: { type: Object, default: null },
  loadingParent: { type: Boolean, default: false },
});
const packages = ref([]);
const traffic = ref(null);
const purchases = ref([]);
const loading = ref(false);
const msg = ref(null);

function fmtBytes(n) {
  if (n == null || n === "") return "-";
  const v = Number(n);
  if (Number.isNaN(v)) return String(n);
  const units = ["B", "KB", "MB", "GB", "TB", "PB"];
  let x = v;
  let u = 0;
  while (Math.abs(x) >= 1024 && u < units.length - 1) {
    x /= 1024;
    u++;
  }
  return `${x.toFixed(x >= 100 || u === 0 ? 0 : 1)} ${units[u]}`;
}

function isBytePackage(p) {
  return Number(p.unitBytes) > 0;
}

function pkgPct(p) {
  const total = Number(p.total || 0);
  if (total <= 0) return 0;
  const remain = Math.max(0, total - Number(p.used || 0));
  return Math.min(100, (remain / total) * 100);
}

function pkgQuotaText(p) {
  const total = Number(p.total || 0);
  const used = Number(p.used || 0);
  if (total <= 0) return "剩余 - / -";
  const remain = Math.max(0, total - used);
  if (isBytePackage(p)) {
    const unit = Number(p.unitBytes);
    return `剩余 ${fmtBytes(remain * unit)} / ${fmtBytes(total * unit)}`;
  }
  return `剩余 ${remain} 次 / ${total} 次`;
}

function pkgExpired(p) {
  const sec = toEpochSec(p.expiredAt);
  return sec != null && sec * 1000 <= Date.now();
}

function purchaseStatus(s) {
  return (
    { success: { label: "成功", cls: "ok" }, failed: { label: "失败", cls: "err" } }[s] || {
      label: "结果未知",
      cls: "warn",
    }
  );
}

function trafficEntries() {
  const t = traffic.value;
  if (!t) return [];
  return [
    ["totalRemainingBytes", "可用流量"],
    ["totalUsedBytes", "已用流量"],
    ["canStream", "可串流"],
  ]
    .filter(([k]) => t[k] != null)
    .map(([key, label]) => ({
      key,
      label,
      val: key === "canStream" ? (t[key] ? "是" : "否") : fmtBytes(t[key]),
    }));
}

let loadSeq = 0;

async function load(force = false) {
  if (!props.status?.logged_in) return;
  const seq = ++loadSeq;
  loading.value = true;
  msg.value = null;
  const pkgPath = force ? "/mall/packages?refresh=1" : "/mall/packages";
  try {
    const [pk, ps] = await Promise.all([api(pkgPath), api("/mall/purchases")]);
    if (seq !== loadSeq) return;
    packages.value = Array.isArray(pk?.items) ? pk.items : [];
    traffic.value = pk?.traffic || null;
    purchases.value = Array.isArray(ps) ? ps : [];
  } catch (e) {
    if (seq !== loadSeq) return;
    msg.value = e.message;
  } finally {
    if (seq === loadSeq) loading.value = false;
  }
}

defineExpose({ load });
onMounted(() => load(false));
watch(
  () => props.status?.logged_in,
  (v) => {
    if (v) {
      load(false);
    } else {
      loadSeq += 1;
      packages.value = [];
      traffic.value = null;
      purchases.value = [];
      msg.value = null;
      loading.value = false;
    }
  }
);
</script>
<template>
  <section class="card packages-card">
    <div class="section-title">
      <h3 class="card-heading">
        <svg class="card-icon" viewBox="0 0 24 24" aria-hidden="true">
          <path d="M21 8.5 12 3 3 8.5v7L12 21l9-5.5v-7ZM12 5.3l6.6 4L12 13.3l-6.6-4L12 5.3ZM5 11l6 3.6v4.1L5 15V11Zm14 4-6 3.7v-4.1l6-3.6V15Z" />
        </svg>
        <span>资源包</span>
      </h3>
      <div v-if="status?.logged_in" class="traffic-badges">
        <span v-for="e in trafficEntries()" :key="e.key" class="badge plain num">{{ e.label }} {{ e.val }}</span>
      </div>
      <button type="button" class="btn ghost small" :disabled="loading || !status?.logged_in" @click="load(true)">
        {{ loading ? "刷新中…" : "刷新" }}
      </button>
    </div>
    <div v-if="loadingParent && !status" class="skeleton-stack" aria-busy="true">
      <div class="skeleton skeleton-tile"></div>
    </div>
    <div v-else-if="!status" class="empty">暂时无法读取资源包。</div>
    <div v-else-if="!status.logged_in" class="empty">登录后查看资源包。</div>
    <template v-else>
      <div v-if="msg" class="alert err" role="alert">{{ msg }}</div>
      <div v-else-if="loading && !packages.length" class="skeleton-stack" aria-busy="true">
        <div class="skeleton skeleton-tile"></div>
      </div>
      <div v-else-if="!packages.length" class="empty">暂无资源包</div>
      <div v-else class="package-list">
        <article v-for="(p, i) in packages" :key="i" class="package-item">
          <div class="package-head">
            <strong>{{ p.name || p.goodName || `#${p.id ?? p.goodId ?? i}` }}</strong>
            <span v-if="pkgExpired(p)" class="badge err">已过期</span>
            <span v-else class="badge ok num">{{ Math.round(pkgPct(p)) }}%</span>
          </div>
          <div class="package-meta">
            <span class="num pkg-quota">{{ pkgQuotaText(p) }}</span>
            <span class="muted num">{{ p.expiredAt ? fmtEpoch(p.expiredAt) : "永久有效" }}</span>
          </div>
          <div class="progress">
            <div :class="{ warning: pkgPct(p) < 20 && !pkgExpired(p), expired: pkgExpired(p) }" :style="{ width: pkgPct(p) + '%' }"></div>
          </div>
        </article>
      </div>
      <details v-if="purchases.length" class="purchase-details">
        <summary>自动购买记录（{{ purchases.length }}）</summary>
        <div v-for="p in purchases.slice(0, 10)" :key="p.id" class="purchase-row">
          <span>{{ p.good_name || `#${p.good_id}` }}</span>
          <span class="badge" :class="purchaseStatus(p.status).cls">{{ purchaseStatus(p.status).label }}</span>
          <span class="muted purchase-note">{{ p.error || p.order_code || "" }}</span>
        </div>
      </details>
    </template>
  </section>
</template>
<style scoped>
.section-title { flex-wrap: wrap; }
.traffic-badges { display: flex; flex: 1; flex-wrap: wrap; gap: var(--space-1); justify-content: flex-end; }
.traffic-badges .badge { min-height: var(--size-badge-min); padding: 0.125rem var(--space-2); font-size: var(--font-xs); }
.package-list { display: flex; flex-direction: column; gap: var(--space-3); }
.package-item {
  padding: var(--space-3);
  background: var(--color-surface-raised);
  border: var(--border-width-thin) solid var(--color-border-subtle);
  border-radius: var(--radius-md);
  box-shadow: var(--card-highlight);
}
.package-head, .package-meta {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-3);
  flex-wrap: wrap;
}
.package-meta { margin: var(--space-2) 0; font-size: var(--font-sm); }
.pkg-quota { color: var(--color-text-secondary); font-weight: var(--weight-medium); }
.package-item .progress > div.warning { background: linear-gradient(90deg var(--in-oklab), var(--color-warning), var(--color-danger)); }
.package-item .progress > div.expired { background: var(--color-danger); }
.purchase-details {
  margin-top: var(--space-3);
  border-top: var(--border-width-thin) solid var(--color-border-subtle);
  padding-top: var(--space-3);
}
.purchase-row {
  display: grid;
  grid-template-columns: 1fr auto minmax(0, 1fr);
  gap: var(--space-2);
  align-items: center;
  padding-top: var(--space-2);
  font-size: var(--font-sm);
}
.purchase-note {
  text-align: end;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
</style>
