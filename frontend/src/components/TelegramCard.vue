<script setup>
import { computed, onUnmounted, ref, watch } from "vue";
import { api } from "../api";

const props = defineProps({
  tgStatus: { type: Object, default: null },
  config: { type: Object, default: null },
});
const emit = defineEmits(["changed"]);

const tg = ref({ configured: false, linked: false, auto_enabled: false, account: null });
const form = ref({ tg_api_id: "", tg_api_hash: "", tg_auto_login: false });
const qr = ref(null);
const starting = ref(false);
const savingTg = ref(false);
const tgSaved = ref(false);
const disconnecting = ref(false);
const showHash = ref(false);
const error = ref("");
const twoFaPassword = ref("");
const passwordSubmitting = ref(false);

const botChatIdManual = ref("");
const botToken = ref("");
const botChatId = ref(0);
const botChatTitle = ref("");
const botSaved = ref(false);
const botSaving = ref(false);
const botFetching = ref(false);

let pollTimer = null;
let botTimer = null;
let tgTimer = null;
let unmounted = false;
let scanSeq = 0;
let tgSnap = null;
let botSnap = null;

function curTgSnap() {
  return JSON.stringify({
    tg_api_id: Number(form.value.tg_api_id) || 0,
    tg_api_hash: String(form.value.tg_api_hash || "").trim(),
    tg_auto_login: !!form.value.tg_auto_login,
  });
}

function curBotSnap() {
  return JSON.stringify({
    bot_token: botToken.value.trim(),
    bot_chat_id_manual: botChatIdManual.value.trim(),
  });
}

function applyCfg(cfg, forceTg = false, forceBot = false) {
  if (!cfg) return;
  if (forceTg || tgSnap === null || curTgSnap() === tgSnap) {
    form.value = {
      tg_api_id: cfg.tg_api_id || "",
      tg_api_hash: cfg.tg_api_hash || "",
      tg_auto_login: !!cfg.tg_auto_login,
    };
    tgSnap = curTgSnap();
  }
  if (forceBot || botSnap === null || curBotSnap() === botSnap) {
    botToken.value = cfg.bot_token || "";
    botChatId.value = cfg.bot_chat_id || 0;
    botChatIdManual.value = cfg.bot_chat_id ? String(cfg.bot_chat_id) : "";
    botSnap = curBotSnap();
  }
}

const qrDataUri = computed(() =>
  qr.value?.qr_svg ? "data:image/svg+xml;utf8," + encodeURIComponent(qr.value.qr_svg) : ""
);

watch(
  () => props.tgStatus,
  (val) => {
    if (val) tg.value = val;
  },
  { immediate: true }
);

watch(
  () => props.config,
  (cfg) => applyCfg(cfg),
  { immediate: true }
);

async function load(forceTg = false, forceBot = false) {
  try {
    const [statusResp, cfg] = await Promise.all([api("/tg/status"), api("/config")]);
    tg.value = statusResp;
    applyCfg(cfg, forceTg, forceBot);
  } catch (e) {
    error.value = e.message;
  }
}

async function saveTgSettings() {
  error.value = "";
  tgSaved.value = false;
  savingTg.value = true;
  try {
    await api("/config", {
      method: "PUT",
      body: {
        tg_api_id: Number(form.value.tg_api_id) || 0,
        tg_api_hash: String(form.value.tg_api_hash || "").trim(),
        tg_auto_login: !!form.value.tg_auto_login,
      },
    });
    tgSnap = curTgSnap();
    tgSaved.value = true;
    clearTimeout(tgTimer);
    tgTimer = setTimeout(() => (tgSaved.value = false), 2500);
    await load(true, false);
    emit("changed");
  } catch (e) {
    error.value = e.message;
  } finally {
    savingTg.value = false;
  }
}

async function saveConnect() {
  const seq = ++scanSeq;
  error.value = "";
  starting.value = true;
  qr.value = null;
  twoFaPassword.value = "";
  clearTimeout(pollTimer);
  try {
    await api("/config", {
      method: "PUT",
      body: {
        tg_api_id: Number(form.value.tg_api_id) || 0,
        tg_api_hash: String(form.value.tg_api_hash || "").trim(),
        tg_auto_login: !!form.value.tg_auto_login,
      },
    });
    tgSnap = curTgSnap();
    if (unmounted || seq !== scanSeq) return;
    const started = await api("/tg/qr/start", { method: "POST" });
    if (unmounted || seq !== scanSeq) return;
    qr.value = started;
    if (qr.value.status === "authorized") {
      await load(true, false);
      emit("changed");
    } else if (qr.value.status === "waiting") {
      schedulePoll(seq);
    }
  } catch (e) {
    if (unmounted || seq !== scanSeq) return;
    error.value = e.message;
  } finally {
    if (seq === scanSeq) starting.value = false;
  }
}

function schedulePoll(seq) {
  if (unmounted || seq !== scanSeq) return;
  clearTimeout(pollTimer);
  pollTimer = setTimeout(() => pollQr(seq), 2000);
}

async function pollQr(seq) {
  if (
    unmounted ||
    seq !== scanSeq ||
    !qr.value ||
    !["waiting", "waiting_password"].includes(qr.value.status)
  ) {
    return;
  }
  try {
    const r = await api("/tg/qr/poll", { method: "POST" });
    if (unmounted || seq !== scanSeq) return;
    qr.value = r;
    if (r.status === "waiting") {
      schedulePoll(seq);
    } else if (r.status === "authorized") {
      twoFaPassword.value = "";
      await load();
      emit("changed");
    }
  } catch (e) {
    if (unmounted || seq !== scanSeq) return;
    error.value = e.message;
  }
}

async function cancelScan() {
  scanSeq += 1;
  clearTimeout(pollTimer);
  qr.value = null;
  twoFaPassword.value = "";
  try {
    await api("/tg/qr/cancel", { method: "POST" });
  } catch {
    /* 忽略 */
  }
}

async function submitPassword() {
  if (!twoFaPassword.value) return;
  const seq = scanSeq;
  passwordSubmitting.value = true;
  error.value = "";
  const pwd = twoFaPassword.value;
  try {
    const res = await api("/tg/qr/password", { method: "POST", body: { password: pwd } });
    if (unmounted || seq !== scanSeq) return;
    qr.value = res;
    twoFaPassword.value = "";
    await load();
    emit("changed");
  } catch (e) {
    if (unmounted || seq !== scanSeq) return;
    twoFaPassword.value = "";
    error.value = e.message;
    try {
      const synced = await api("/tg/qr/poll", { method: "POST" });
      if (!unmounted && seq === scanSeq && synced && synced.status !== "waiting_password") {
        qr.value = synced;
      }
    } catch {
      /* 忽略同步失败 */
    }
  } finally {
    if (seq === scanSeq) passwordSubmitting.value = false;
  }
}

async function saveBot() {
  error.value = "";
  botSaved.value = false;
  const manual = botChatIdManual.value.trim();
  if (manual && !/^-?\d+$/.test(manual)) {
    error.value = "chat_id 必须是纯整数（群组/频道通常以 -100 开头）";
    return false;
  }
  const chatId = manual ? Number(manual) : 0;
  botSaving.value = true;
  try {
    await api("/config", {
      method: "PUT",
      body: { bot_token: botToken.value.trim(), bot_chat_id: chatId },
    });
    botChatId.value = chatId;
    botChatIdManual.value = chatId ? String(chatId) : "";
    botToken.value = botToken.value.trim();
    botSnap = curBotSnap();
    if (!chatId) botChatTitle.value = "";
    botSaved.value = true;
    clearTimeout(botTimer);
    botTimer = setTimeout(() => (botSaved.value = false), 2500);
    emit("changed");
    return true;
  } catch (e) {
    error.value = e.message;
    return false;
  } finally {
    botSaving.value = false;
  }
}

async function fetchChatId() {
  botFetching.value = true;
  error.value = "";
  try {
    const token = botToken.value.trim();
    if (token) {
      await api("/config", { method: "PUT", body: { bot_token: token } });
    }
    const r = await api("/tg/bot/chat_id");
    botChatId.value = r.chat_id;
    botChatTitle.value = r.title ? `（${r.title}）` : "";
    botChatIdManual.value = String(r.chat_id);
    await saveBot();
  } catch (e) {
    error.value = e.message;
  } finally {
    botFetching.value = false;
  }
}

const testingNotify = ref(false);
async function testNotify() {
  testingNotify.value = true;
  error.value = "";
  try {
    await api("/notify/test", { method: "POST" });
    window.alert("测试推送已发送，请在 Bot 推送目标（chat_id 对应的对话）中查看。");
  } catch (e) {
    error.value = e.message;
  } finally {
    testingNotify.value = false;
  }
}

async function disconnect() {
  if (!window.confirm("断开并终止 Telegram 会话？TG 里将无法再自动确认登录。")) return;
  scanSeq += 1;
  clearTimeout(pollTimer);
  qr.value = null;
  twoFaPassword.value = "";
  disconnecting.value = true;
  try {
    await api("/tg/logout", { method: "POST" });
    await load();
    emit("changed");
  } catch (e) {
    error.value = e.message;
  } finally {
    disconnecting.value = false;
  }
}

onUnmounted(() => {
  unmounted = true;
  clearTimeout(pollTimer);
  clearTimeout(botTimer);
  clearTimeout(tgTimer);
});
</script>

<template>
  <div class="card">
    <h3><span class="sec-badge num">01</span>Telegram 连接</h3>
    <p class="muted tg-intro">
      连接后 Picix 登录可全自动完成（向 @vStreamingBot 发送确认消息）。
      api_id / api_hash 在
      <a class="inline-link" href="https://my.telegram.org" target="_blank" rel="noopener">my.telegram.org</a>
      → API development tools 一次性免费申请。
    </p>

    <div class="row tg-status-row">
      <span v-if="tg.linked" class="badge ok">
        已连接{{ tg.account?.name ? `：${tg.account.name}` : "" }}{{ tg.account?.username ? `（@${tg.account.username}）` : "" }}
      </span>
      <span v-else class="badge plain">未连接（不连接也可手动点 t.me 链接完成登录）</span>
      <span v-if="tg.auto_enabled" class="badge plain">自动确认已开启</span>
    </div>

    <div class="notify-box">
      <div class="row notify-row">
        <div class="field notify-label">
          <label for="tg-bot-token">Bot 推送（唯一推送通道；在 @BotFather 用 /newbot 创建后粘贴 token）</label>
          <div class="hash-wrap">
            <input
              id="tg-bot-token"
              class="bot-token"
              v-model="botToken"
              type="password"
              placeholder="123456789:AAF…"
              autocomplete="off"
            />
            <input
              id="tg-bot-chat-id"
              class="bot-chat-id"
              v-model="botChatIdManual"
              type="text"
              aria-label="Bot 推送目标 chat_id"
              placeholder="chat_id（可选手动填：私聊=@userinfobot；群组/频道 -100 开头）"
              autocomplete="off"
              spellcheck="false"
            />
            <button type="button" class="btn small hash-toggle" :disabled="botFetching || botSaving" @click="fetchChatId">
              {{ botFetching ? "获取中…" : "自动获取" }}
            </button>
            <button type="button" class="btn small primary hash-toggle" :disabled="botSaving || botFetching" @click="saveBot">
              {{ botSaving ? "保存中…" : "保存" }}
            </button>
          </div>
        </div>
        <span v-if="botSaved" class="badge ok" role="status">已保存</span>
      </div>
      <p class="muted tg-chat-help num">
        chat_id: {{ botChatId || "未设置" }}{{ botChatTitle }}
        <template v-if="!botChatId">
          —— 「自动获取」需先给你的 bot 发条消息；或直接手动填 chat_id。
        </template>
      </p>
    </div>

    <details class="tg-config-details" :open="!tg.linked">
      <summary>连接参数（api_id / api_hash）</summary>
      <div class="grid tg-fields">
        <label class="field" for="tg-api-id">
          <span>api_id</span>
          <input id="tg-api-id" v-model="form.tg_api_id" type="number" placeholder="1234567" />
        </label>
        <div class="field">
          <label for="tg-api-hash">api_hash</label>
          <div class="hash-wrap">
            <input
              id="tg-api-hash"
              v-model="form.tg_api_hash"
              :type="showHash ? 'text' : 'password'"
              placeholder="0123456789abcdef…"
              autocomplete="off"
            />
            <button
              type="button"
              class="btn small hash-toggle"
              :aria-pressed="showHash"
              @click="showHash = !showHash"
            >
              {{ showHash ? "隐藏" : "显示" }}
            </button>
          </div>
        </div>
      </div>
      <label class="tg-auto-login">
        <input v-model="form.tg_auto_login" type="checkbox" />
        <span>自动确认：Picix 登录时自动发送 TG 消息（需已连接）</span>
      </label>
      <div class="row tg-save-row">
        <button type="button" class="btn small" :disabled="savingTg" @click="saveTgSettings">
          {{ savingTg ? "保存中…" : "保存连接设置" }}
        </button>
        <span v-if="tgSaved" class="badge ok" role="status">已保存</span>
      </div>
      <p class="muted tg-note">
        注意：开启后请勿与浏览器同时登录使用站点（会互顶会话）。
      </p>
    </details>

    <div class="action-area">
      <div class="row">
        <button type="button" class="btn primary" :disabled="starting" @click="saveConnect">
          {{ starting ? "生成二维码…" : tg.linked ? "重新扫码连接" : "保存并扫码连接" }}
        </button>
        <button v-if="qr && qr.status === 'waiting'" type="button" class="btn small" @click="cancelScan">取消扫码</button>
        <button type="button" class="btn small danger" :disabled="disconnecting" @click="disconnect">
          {{ disconnecting ? "断开中…" : "断开会话" }}
        </button>
        <button type="button" class="btn small" :disabled="testingNotify" @click="testNotify">
          {{ testingNotify ? "发送中…" : "发送测试推送" }}
        </button>
      </div>
    </div>

    <div v-if="qr && qr.status === 'waiting' && qrDataUri" class="qr-wrap">
      <img :src="qrDataUri" alt="Telegram 登录二维码" class="qr-image" />
      <p class="muted">用 Telegram App「设置 → 设备 → 链接桌面设备」扫描；二维码约每 30 秒自动轮换</p>
    </div>
    <div v-if="qr && qr.status === 'authorized'" class="alert ok" role="status">扫码成功，Telegram 会话已建立</div>
    <form v-if="qr && qr.status === 'waiting_password'" class="alert info pw-form" @submit.prevent="submitPassword">
      <label for="tg-2fa-pwd">Telegram 已开启两步验证，请输入账号密码：</label>
      <div class="hash-wrap pw-row">
        <input
          id="tg-2fa-pwd"
          v-model="twoFaPassword"
          type="password"
          autocomplete="current-password"
          placeholder="两步验证密码"
          required
        />
        <button type="submit" class="btn small primary hash-toggle" :disabled="passwordSubmitting">
          {{ passwordSubmitting ? "验证中…" : "提交" }}
        </button>
        <button type="button" class="btn small hash-toggle" :disabled="passwordSubmitting" @click="cancelScan">
          取消
        </button>
      </div>
    </form>
    <div v-if="qr && qr.error && qr.status !== 'waiting_password'" class="alert err" role="alert">{{ qr.error }}</div>
    <div v-if="error" class="alert err" role="alert">{{ error }}</div>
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
.tg-status-row { margin-bottom: var(--space-3); }
.notify-box {
  margin-bottom: var(--space-3);
  padding: var(--space-3);
  background: var(--color-surface-raised);
  border: var(--border-width-thin) solid var(--color-border-subtle);
  border-radius: var(--radius-md);
  box-shadow: var(--card-highlight);
}
.tg-config-details {
  margin-bottom: var(--space-3);
  padding: var(--space-3);
  background: var(--color-surface-raised);
  border: var(--border-width-thin) solid var(--color-border-subtle);
  border-radius: var(--radius-md);
}
.action-area { margin-top: var(--space-3); }
.hash-wrap { display: flex; align-items: stretch; gap: var(--space-2); }
.hash-wrap input { flex: 1; min-width: 0; }
.hash-toggle { flex-shrink: 0; white-space: nowrap; }
.tg-intro { margin-top: 0; max-width: var(--size-copy-max); }
.inline-link { color: var(--color-accent-strong); }
.notify-label { flex: 1; min-width: 0; margin: 0; }
.bot-token { flex: 1; }
.bot-chat-id { flex: 1.4; }
.tg-chat-help { margin: var(--space-2) 0 0; }
.tg-fields { grid-template-columns: repeat(auto-fit, minmax(var(--size-grid-min), 1fr)); margin-top: var(--space-3); }
.tg-auto-login { display: flex; gap: var(--space-2); align-items: center; margin: var(--space-2) 0 var(--space-3); }
.tg-auto-login input { width: auto; }
.tg-save-row { margin-bottom: var(--space-2); }
.tg-note { margin: 0; }
.qr-wrap { margin-top: var(--space-3); text-align: center; }
.qr-image { width: var(--size-qr); height: var(--size-qr); padding: var(--space-2); background: var(--color-qr-background); border-radius: var(--radius-md); }
.pw-form { flex-direction: column; align-items: stretch; }
.pw-form label { display: block; margin-bottom: var(--space-1); }
.pw-row { flex-wrap: wrap; }

@media (max-width: 36rem) {
  .notify-label { flex-basis: 100%; }
  .hash-wrap { flex-wrap: wrap; }
  .bot-token,
  .bot-chat-id { flex: 1 1 100%; }
  .notify-row > .badge { margin-top: calc(var(--space-1) * -1); }
}
</style>
