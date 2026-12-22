<script setup>
import { onUnmounted, ref, watch } from "vue";
import { api, fmtEpoch } from "../api";

const props = defineProps({
  status: { type: Object, default: null },
  loading: { type: Boolean, default: false },
});
const emit = defineEmits(["changed"]);

const loggedIn = ref(false);
const loggedAt = ref(null);
const sessionInvalid = ref(false);
const checking = ref(true);
const starting = ref(false);
const loggingOut = ref(false);
const pending = ref(null);
const pollStatus = ref("");
const tgAuto = ref(null);
const error = ref("");
let pollTimer = null;
let unmounted = false;

watch(
  () => [props.status, props.loading],
  ([s, isLoading]) => {
    if (s) {
      loggedIn.value = !!s.logged_in;
      loggedAt.value = s.logged_at || null;
      sessionInvalid.value = !!s.session_invalid;
      checking.value = false;
    } else if (!isLoading) {
      checking.value = false;
    }
  },
  { immediate: true }
);

async function refresh() {
  try {
    const s = await api("/status");
    loggedIn.value = !!s.logged_in;
    loggedAt.value = s.logged_at || null;
    sessionInvalid.value = !!s.session_invalid;
  } catch (e) {
    error.value = e.message;
  } finally {
    checking.value = false;
  }
}

async function start() {
  error.value = "";
  starting.value = true;
  pollStatus.value = "";
  tgAuto.value = null;
  try {
    pending.value = await api("/login/start", { method: "POST" });
    schedulePoll();
  } catch (e) {
    error.value = e.message;
  } finally {
    starting.value = false;
  }
}

function schedulePoll() {
  if (unmounted) return;
  clearTimeout(pollTimer);
  pollTimer = setTimeout(poll, 3000);
}

async function poll() {
  if (unmounted || !pending.value) return;
  try {
    const r = await api("/login/poll", { method: "POST" });
    if (unmounted) return;
    if (r.status === "confirmed") {
      pending.value = null;
      pollStatus.value = "";
      sessionInvalid.value = false;
      await refresh();
      emit("changed");
    } else if (r.status === "expired") {
      pending.value = null;
      pollStatus.value = "登录码已过期，请重新生成";
    } else if (r.status === "none") {
      pending.value = null;
      pollStatus.value = "登录流程已取消或失效，请重新生成";
    } else if (r.status === "pending") {
      pollStatus.value = `等待 Telegram 确认…（${r.code}）`;
      tgAuto.value = r;
      schedulePoll();
    }
  } catch (e) {
    if (unmounted) return;
    pending.value = null;
    pollStatus.value = "";
    error.value = e.message;
  }
}

async function logout() {
  error.value = "";
  loggingOut.value = true;
  try {
    await api("/logout", { method: "POST" });
    await refresh();
    emit("changed");
  } catch (e) {
    error.value = e.message;
  } finally {
    loggingOut.value = false;
  }
}

onUnmounted(() => {
  unmounted = true;
  clearTimeout(pollTimer);
});
</script>

<template>
  <div class="card">
    <h3><span class="sec-badge num">02</span>Picix 登录</h3>
    <div v-if="checking" class="skeleton-stack" aria-busy="true">
      <div class="skeleton skeleton-pill"></div>
      <div class="skeleton skeleton-line short"></div>
    </div>
    <template v-else>
      <div class="row login-status-row">
        <span class="badge" :class="loggedIn && sessionInvalid ? 'warn' : loggedIn ? 'ok' : 'muted'">
          {{ loggedIn && sessionInvalid ? "会话已失效" : loggedIn ? "已登录" : "未登录" }}
        </span>
        <span v-if="loggedIn" class="muted num">登录时间：{{ fmtEpoch(loggedAt) }}</span>
        <button v-if="loggedIn" type="button" class="btn small danger" :disabled="loggingOut" @click="logout">
          {{ loggingOut ? "退出中…" : "退出登录" }}
        </button>
      </div>
      <div v-if="loggedIn && sessionInvalid" class="alert warn" role="alert">
        当前 Picix 会话已失效，请重新登录。
      </div>
      <div v-if="loggedIn && !sessionInvalid && error" class="alert err" role="alert">{{ error }}</div>
      <div v-if="!loggedIn || sessionInvalid">
        <p class="muted login-intro">
          {{ sessionInvalid ? "点击「重新登录」" : "未登录。点击「开始登录」" }}后，用已注册 Picix 的 Telegram 账号打开生成的链接发送确认消息即可。
        </p>
        <button type="button" class="btn primary" :disabled="starting || !!pending" @click="start">
          {{ starting ? "生成中…" : sessionInvalid ? "重新登录" : "开始登录" }}
        </button>
        <div v-if="error" class="alert err" role="alert">{{ error }}</div>
        <template v-if="pending">
          <div class="alert info">
            <div>登录码：<code>{{ pending.code }}</code></div>
            <div class="login-code-help">
              点击下面的链接（或在 Telegram 中打开 @vStreamingBot），发送
              <code>/login {{ pending.code }}</code>：
            </div>
            <a :href="pending.tg_url" target="_blank" rel="noopener" class="inline-link login-link">{{ pending.tg_url }}</a>
          </div>
          <div v-if="tgAuto && tgAuto.tg_sent" class="alert ok" role="status">已自动向 Telegram 发送确认消息，无需手动操作…</div>
          <div v-else-if="tgAuto && tgAuto.tg_error" class="alert err" role="alert">TG 自动确认失败：{{ tgAuto.tg_error }}，请手动点击上方链接</div>
          <div v-if="pollStatus" class="muted">{{ pollStatus }}</div>
        </template>
        <div v-else-if="pollStatus" class="alert err" role="alert">{{ pollStatus }}</div>
      </div>
    </template>
  </div>
</template>

<style scoped>
.sec-badge {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 1.5rem;
  margin-right: var(--space-2);
  padding: 0.1rem var(--space-1);
  color: var(--color-accent-strong);
  font-size: var(--font-xs);
  font-weight: var(--weight-semibold);
  background: var(--color-accent-muted);
  border: var(--border-width-thin) solid var(--color-accent-border);
  border-radius: var(--radius-sm);
  vertical-align: middle;
}
.login-status-row { margin-bottom: var(--space-3); }
.login-intro { margin-top: 0; }
.login-code-help { margin-top: var(--space-2); }
.inline-link { color: var(--color-accent-strong); }
.login-link { word-break: break-all; }
</style>
