<script setup>
import { ref } from "vue";
import { api, countConfirmedUnlocks, fmtTime, getPoints, STATUS_LABEL } from "../api";

const props = defineProps({
  status: { type: Object, default: null },
  tgStatus: { type: Object, default: () => ({ linked: false }) },
  loading: { type: Boolean, default: false },
  refreshing: { type: Boolean, default: false },
  stale: { type: Boolean, default: false },
});
const emit = defineEmits(["refresh", "run", "run-force", "go-config"]);
const running = ref(false);
const error = ref("");
const result = ref(null);

async function runNow(force = false) {
  if (force && !window.confirm("强制完整执行将忽略今日跳过判定并推送结果，确定？")) return;
  error.value = "";
  result.value = null;
  running.value = true;
  try {
    result.value = await api("/run", { method: "POST", body: { force } });
    emit(force ? "run-force" : "run");
  } catch (e) {
    error.value = e.message;
  } finally {
    running.value = false;
  }
}
</script>

<template>
  <section class="status-header card" :class="{ 'is-hero': status?.logged_in }">
    <div v-if="loading && !status" class="hero-skeleton" aria-busy="true">
      <div class="skeleton skeleton-pill"></div>
      <div class="skeleton skeleton-kpi"></div>
      <div class="skeleton skeleton-line short"></div>
    </div>
    <div v-else-if="!status" class="status-login">
      <div>
        <strong>暂时无法连接后端状态接口</strong>
        <p class="muted">请检查服务是否已启动，或稍后点击重试。</p>
      </div>
      <button type="button" class="btn primary" :disabled="refreshing" @click="emit('refresh')">
        {{ refreshing ? "重试中…" : "重新加载" }}
      </button>
    </div>
    <div v-else-if="!status.logged_in" class="status-login">
      <div>
        <strong>登录 Picix 后开始管理任务</strong>
        <p class="muted">连接账号即可查看积分、资源包、最低消费与今日任务进度。</p>
      </div>
      <button type="button" class="btn primary" @click="emit('go-config')">前往配置</button>
    </div>
    <template v-else>
      <div class="status-header-main">
        <div class="hero-left">
          <div class="points-block">
            <span class="points-label muted">当前积分</span>
            <span class="points num"><b>{{ getPoints(status.user_config) ?? "-" }}</b><small>PTS</small></span>
          </div>
          <div class="badge-group">
            <span class="badge" :class="tgStatus.linked ? 'ok' : 'muted'">TG {{ tgStatus.linked ? "已连接" : "未连接" }}</span>
            <span v-if="status.session_invalid" class="badge warn">Picix 会话已失效</span>
            <span v-else class="badge ok">Picix 已登录</span>
            <span v-if="stale" class="badge muted">同步中</span>
          </div>
        </div>
        <div class="hero-right">
          <div class="next-run-pill num">
            <svg class="pill-icon" viewBox="0 0 24 24" aria-hidden="true">
              <path d="M12 2a10 10 0 1 0 10 10A10 10 0 0 0 12 2Zm1 11h-4V7h2v4h2v2Z" />
            </svg>
            <span>下次运行：{{ fmtTime(status.next_run) }}</span>
          </div>
          <div class="status-actions">
            <button type="button" class="btn ghost small" :disabled="refreshing || running" @click="emit('refresh')">
              {{ refreshing ? "刷新中…" : "刷新" }}
            </button>
            <button type="button" class="btn primary small" :disabled="running" @click="runNow(false)">
              {{ running ? "执行中…" : "立即执行" }}
            </button>
            <button type="button" class="btn danger small" :disabled="running" @click="runNow(true)">强制执行</button>
          </div>
        </div>
      </div>
      <div v-if="status.api_error" class="alert warn api-error-row" role="alert">
        <span>{{ status.api_error }}</span>
        <button type="button" class="btn small" @click="emit('go-config')">前往配置</button>
      </div>
      <div v-else-if="status.session_invalid" class="alert warn api-error-row" role="alert">
        <span>Picix 会话已失效，请前往配置页重新登录。</span>
        <button type="button" class="btn small" @click="emit('go-config')">前往配置</button>
      </div>
      <div v-if="error" class="alert err" role="alert">{{ error }}</div>
      <div
        v-if="result"
        class="alert num"
        :class="result.status === 'failed' ? 'err' : result.status === 'partial' ? 'warn' : 'ok'"
        role="status"
      >
        执行结果：{{ STATUS_LABEL[result.status] || result.status }} · 解锁 {{ countConfirmedUnlocks(result) }} · 领取 {{ result.accepted?.length || 0 }}
      </div>
    </template>
  </section>
</template>

<style scoped>
.status-header {
  position: relative;
  overflow: hidden;
  margin-bottom: var(--space-4);
}
.status-header.is-hero {
  background:
    radial-gradient(36rem 12rem at 0% 0%, rgba(114, 152, 232, 0.14), transparent 60%),
    radial-gradient(28rem 12rem at 100% 0%, rgba(98, 181, 216, 0.1), transparent 60%),
    var(--color-surface);
  border-color: var(--color-border);
}
.status-header.is-hero::before {
  content: "";
  position: absolute;
  inset-block-start: 0;
  inset-inline: 0;
  height: 0.125rem;
  background: linear-gradient(90deg var(--in-oklch), var(--color-accent), var(--color-accent-strong), transparent);
}
.hero-skeleton {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
}
.skeleton-kpi {
  width: 9rem;
  height: 2.25rem;
}
.status-header-main,
.status-login {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-4);
}
.hero-left {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
  min-width: 0;
}
.points-block {
  display: flex;
  flex-direction: column;
  gap: 0.125rem;
}
.points-label {
  font-size: var(--font-xs);
  letter-spacing: 0.04em;
}
.points {
  display: inline-flex;
  align-items: baseline;
  gap: var(--space-2);
}
.points b {
  font-size: clamp(1.75rem, 1.35rem + 1.2vw, 2.25rem);
  font-weight: var(--weight-bold);
  line-height: 1.1;
  background: linear-gradient(125deg var(--in-oklch), var(--color-text), var(--color-accent-strong));
  -webkit-background-clip: text;
  background-clip: text;
  color: transparent;
}
.points small {
  color: var(--color-text-muted);
  font-size: var(--font-xs);
  font-weight: var(--weight-semibold);
  letter-spacing: 0.06em;
}
.badge-group {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  flex-wrap: wrap;
}
.hero-right {
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  gap: var(--space-3);
}
.next-run-pill {
  display: inline-flex;
  align-items: center;
  gap: var(--space-1);
  padding: var(--space-1) var(--space-3);
  color: var(--color-text-secondary);
  font-size: var(--font-xs);
  background: var(--color-field);
  border: var(--border-width-thin) solid var(--color-border-subtle);
  border-radius: var(--radius-pill);
}
.pill-icon {
  width: 0.875rem;
  height: 0.875rem;
  fill: var(--color-accent-strong);
  flex-shrink: 0;
}
.status-actions {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  flex-wrap: wrap;
  justify-content: flex-end;
}
.status-login p {
  margin: var(--space-1) 0 0;
}
.api-error-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-3);
  flex-wrap: wrap;
}
@media (max-width: 45rem) {
  .status-header-main,
  .status-login {
    align-items: flex-start;
    flex-direction: column;
  }
  .hero-right {
    align-items: flex-start;
    width: 100%;
  }
  .status-actions {
    justify-content: flex-start;
  }
}
</style>
